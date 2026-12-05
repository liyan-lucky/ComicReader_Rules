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
            chapters = engine.chapters(soup, url)
            if not chapters:
                continue
            with_chapters = True
            # Crawl one real chapter from the middle of the visible chapter list.
            _, chapter_url = chapters[len(chapters) // 2]
            body = engine.fetch(session, chapter_url, referer=url, retries=1)
            if len(engine.images(body, chapter_url)) >= engine.MIN_IMAGES:
                readable = True
                break
        except (requests.RequestException, ValueError):
            continue
    return {'candidates': len(candidates), 'titleMatched': matched,
            'hasChapters': with_chapters, 'sampleReadable': readable}


def verify(item):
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
        direct = github_search_fallback.search(session, item['title'], item['language'])
        result['github_fallback'] = probe(session, item, direct)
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
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(verify, samples(catalog)))
    summary = {}
    for name in ('public_api', 'published', 'github_fallback', 'diy_publisher', 'diy_web'):
        values = [row[name] for row in results if name in row]
        if values:
            summary[name] = {key: sum(bool(item.get(key)) for item in values)
                             for key in ('candidates', 'titleMatched', 'hasChapters', 'sampleReadable', 'unavailable')}
    report = {'catalogVersion': catalog['version'], 'sampleCount': len(results), 'summary': summary, 'results': results}
    Path('search-coverage.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a', encoding='utf-8') as stream:
            stream.write(f"Sample: {len(results)} distinct titles\n\n")
            for name, counts in summary.items():
                stream.write(f"- {name}: {counts}\n")
    if not any(summary.get(name, {}).get('titleMatched')
               for name in ('public_api', 'github_fallback', 'diy_publisher', 'diy_web')):
        raise SystemExit('No live search path found a matching work page in the sample.')


if __name__ == '__main__':
    main()
