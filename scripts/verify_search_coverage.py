"""Compare discovery and reading outcomes without writing catalog or rule data."""
import json
import os
from collections import Counter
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


def inspect_detail(session, item, url):
    """Report a bounded verdict without persisting URLs or raw exception messages."""
    if urlparse(url).scheme != 'https' or engine.host(url) in engine.BLOCKED_DOMAINS:
        return 'disallowed'
    soup = BeautifulSoup(engine.fetch(session, url, retries=1), 'lxml')
    title_matches = engine.same_title(item['title'], engine.page_title(soup), item['language'])
    if not title_matches:
        return 'title_mismatch'
    chapters = engine.catalog_chapters(session, soup, url)
    if not chapters or not engine.chapter_order_audit(chapters)['complete']:
        return 'empty_directory' if not chapters else 'chapter_order_or_gap'
    # Crawl one real chapter from the middle of the visible chapter list.
    _, chapter_url = chapters[len(chapters) // 2]
    body = engine.fetch(session, chapter_url, referer=url, retries=1)
    urls = engine.images(body, chapter_url)
    if len(urls) < engine.MIN_IMAGES:
        return 'too_few_panels'
    check = engine.reader.prove(session,chapter_url,urls)
    if check['imageProof']:
        return 'readable'
    restricted = ('image_http_401','image_http_403','image_http_429')
    return 'image_restricted' if any(e in restricted for e in check.get('imageErrors',())) else 'image_proof_failed'


def probe(session, item, candidates, cache=None):
    # Reuse evidence only within one query. Published bindings do not count as
    # discovery unless the same URL is independently returned by a live path.
    if cache is None:
        cache={}
    attempts=[]
    for url in engine.diverse_urls(candidates, 3):
        if url not in cache:
            try:
                cache[url]=inspect_detail(session,item,url)
            except requests.HTTPError as error:
                cache[url]='http_'+str(error.response.status_code) if error.response is not None else 'http_error'
            except (requests.RequestException, ValueError, OSError):
                cache[url]='fetch_or_parse_error'
        attempts.append({'host':engine.host(url),'outcome':cache[url]})
        if cache[url]=='readable':
            break
    statuses={r['outcome'] for r in attempts}
    chapters=bool(statuses & {'readable','too_few_panels','image_restricted','image_proof_failed'})
    return {'candidates':len(candidates),'titleMatched':chapters or bool(statuses & {'empty_directory','chapter_order_or_gap'}),
            'hasChapters':chapters,'sampleReadable':'readable' in statuses,'attempts':attempts}


def verify(item, known_titles=None, listings=None):
    result = {'title': item['title'], 'category': item['category']}
    evidence = {}
    with requests.Session() as session:
        session.headers.update({'User-Agent': engine.UA, 'Accept-Language': 'zh-CN,zh;q=0.9'})
        try:
            candidates = engine.search(session, item['title'], 8)
            result['public_api'] = probe(session, item, candidates, evidence)
        except engine.SearchUnavailable:
            result['public_api'] = {'unavailable': True}
        published = [source['detailUrl'] for source in item['sources'] if source.get('detailUrl')]
        result['published'] = probe(session, item, published, evidence)
        previously_verified = [row['detailUrl'] for row in (known_titles or {}).get(title_key(item['title']), ())]
        hints=(listings or {}).get(title_key(item['title']),[])
        direct=list(previously_verified[:1])
        direct.extend(url for url in hints[:2] if url not in direct)
        try:
            more = github_search_fallback.search(session,item['title'],item['language'],previously_verified)
        except (engine.SearchUnavailable, requests.RequestException, ValueError):
            more=[]
        direct.extend(url for url in more if url not in direct)
        result['github_fallback'] = probe(session, item, direct, evidence)
        for web in (False, True):
            name = 'diy_web' if web else 'diy_publisher'
            try:
                candidates = engine.search_diy(session, item['title'], item['language'], 8, web=web, strict=True)
                result[name] = probe(session, item, candidates, evidence)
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
    outcomes=Counter(attempt['outcome'] for row in results for path in LIVE_PATHS
                     for attempt in row[path].get('attempts',[]))
    report = {'catalogVersion': catalog['version'], 'sampleCount': len(results), 'summary': summary,
              'liveAttemptsByOutcome':dict(outcomes),
              'upstream': upstream, 'gate': gate, 'results': results}
    Path('search-coverage.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a', encoding='utf-8') as stream:
            stream.write(f"Sample: {len(results)} distinct titles\n\n")
            stream.write(f"Live-path candidate outcomes (not distinct books): {dict(outcomes)}\n\n")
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
