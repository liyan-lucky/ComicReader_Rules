"""Compare discovery and reading outcomes without writing catalog or rule data."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

import audit_category_sources as engine
import github_search_fallback
from source_hints import load_hints
from publish_online_title_catalog import index_verified_titles, load_verified_sources, title_key

LIVE_PATHS = ('public_api', 'github_fallback', 'diy_publisher', 'diy_web')


def quality_gate(results, upstream):
    readable = sum(any(row.get(name, {}).get('sampleReadable') for name in LIVE_PATHS) for row in results)
    minimum = max(1, (len(results) + 3) // 4)
    errors = []
    if len(results) < 50:
        errors.append(f'Sample too small: {len(results)}/50 titles.')
    if readable < minimum:
        errors.append(f'Readable live-search coverage too low: {readable}/{len(results)} (minimum {minimum}).')
    for name, result in upstream.items():
        if result != 'success':
            errors.append(f'Upstream {name}: {result}.')
    return {'passed': not errors, 'liveReadable': readable, 'minimumReadable': minimum, 'errors': errors}


def samples(catalog):
    seen = set()
    for category in catalog['categories'].values():
        items = category.get('items', [])
        if not items:
            continue
        direct = next((i for i in items if any(s.get('detailUrl') for s in i['sources'])), items[0])
        titles_only = [i for i in items if not any(s.get('detailUrl') for s in i['sources'])]
        for item in [direct, *[titles_only[len(titles_only) * n // 4] for n in (1, 2, 3) if titles_only]]:
            if item['id'] not in seen:
                seen.add(item['id'])
                yield item


def probe(session, item, candidates):
    matched = with_chapters = readable = False
    for url in candidates[:3]:
        try:
            if urlparse(url).scheme != 'https' or engine.host(url) in engine.BLOCKED_DOMAINS:
                continue
            soup = BeautifulSoup(engine.fetch(session, url, retries=1), 'lxml')
            title_matches = engine.same_title(item['title'], engine.page_title(soup), item['language'])
            matched |= title_matches
            if not title_matches:
                continue
            chapters = engine.catalog_chapters(session, soup, url)
            if not chapters or not engine.chapter_order_audit(chapters)['complete']:
                continue
            with_chapters = True
            # Crawl one real chapter from the middle of the visible chapter list.
            _, chapter_url = chapters[len(chapters) // 2]
            body = engine.fetch(session, chapter_url, referer=url, retries=1)
            urls = engine.images(body, chapter_url)
            if len(urls) >= engine.MIN_IMAGES and engine.reader.prove(session,chapter_url,urls)['imageProof']:
                readable = True
                break
        except (requests.RequestException, ValueError, OSError):
            continue
    return {'candidates': len(candidates), 'titleMatched': matched,
            'hasChapters': with_chapters, 'sampleReadable': readable}


def verify(item, known_titles=None, listings=None):
    result = {'title': item['title'], 'category': item['category']}
    with requests.Session() as session:
        session.headers.update({'User-Agent': engine.UA, 'Accept-Language': 'zh-CN,zh;q=0.9'})
        try:
            candidates = engine.search(session, item['title'], 8)
            result['public_api'] = probe(session, item, candidates)
        except engine.SearchUnavailable:
            result['public_api'] = {'unavailable': True}
        published = [source['detailUrl'] for source in item['sources'] if source.get('detailUrl')]
        result['published'] = probe(session, item, published)
        previously_verified = [row['detailUrl'] for row in (known_titles or {}).get(title_key(item['title']), ())]
        hints=(listings or {}).get(title_key(item['title']),[])
        direct=list(hints[:2])
        try:
            more = github_search_fallback.search(session,item['title'],item['language'],previously_verified)
        except (engine.SearchUnavailable, requests.RequestException, ValueError):
            more=[]
        direct.extend(url for url in more if url not in direct)
        result['github_fallback'] = probe(session, item, direct[:3])
        for web in (False, True):
            name = 'diy_web' if web else 'diy_publisher'
            try:
                candidates = engine.search_diy(session, item['title'], item['language'], 8, web=web, strict=True)
                result[name] = probe(session, item, candidates)
            except engine.SearchUnavailable:
                result[name] = {'unavailable': True}
    print(result, flush=True)
    return result


def main():
    catalog = json.loads(Path('catalog/catalog.zh-Hans.json').read_text(encoding='utf-8-sig'))
    known = index_verified_titles(load_verified_sources(Path('generated/v3/best_sources.zh-Hans.json')))
    hints=load_hints()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda item: verify(item, known, hints), samples(catalog)))
    summary = {}
    for name in ('public_api', 'published', 'github_fallback', 'diy_publisher', 'diy_web'):
        values = [row[name] for row in results if name in row]
        if values:
            summary[name] = {key: sum(bool(item.get(key)) for item in values)
                             for key in ('candidates', 'titleMatched', 'hasChapters', 'sampleReadable', 'unavailable')}
    upstream = json.loads(os.getenv('UPSTREAM_RESULTS') or '{}')
    gate = quality_gate(results, upstream)
    report = {'catalogVersion': catalog['version'], 'sampleCount': len(results), 'summary': summary,
              'upstream': upstream, 'gate': gate, 'results': results}
    Path('search-coverage.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a', encoding='utf-8') as stream:
            stream.write(f"Sample: {len(results)} distinct titles\n\n")
            for name, counts in summary.items():
                stream.write(f"- {name}: {counts}\n")
            stream.write(f"\nReadable from live search: {gate['liveReadable']}/{len(results)}.\n")
            for name, result in upstream.items():
                stream.write(f'- Upstream {name}: {result}\n')
    if not gate['passed']:
        for error in gate['errors']:
            print(f'::error::{error}', flush=True)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
