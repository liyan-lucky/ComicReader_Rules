"""Compare discovery and reading outcomes without writing catalog or rule data."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

import audit_category_sources as engine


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


def diy_candidates(session, title, endpoint):
    response = session.get(endpoint, params={'q': f'{title} 漫画', 'format': 'json',
                                            'language': 'zh-CN'}, timeout=12)
    response.raise_for_status()
    payload = response.json()
    candidates = [row['url'] for row in payload.get('results', [])
                  if row.get('url', '').startswith('https://')
                  and not engine.search_blocked(row['url'])
                  and not engine.BAD_PATH.search(row['url'])
                  and engine.same_title(title, row.get('title', ''), 'zh-Hans')]
    failed = bool(payload.get('unresponsive_engines')) and not payload.get('results')
    return list(dict.fromkeys(candidates)), failed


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
            result['github'] = probe(session, item, candidates)
        except engine.SearchUnavailable:
            result['github'] = {'unavailable': True}
        published = [source['detailUrl'] for source in item['sources'] if source.get('detailUrl')]
        result['published'] = probe(session, item, published)
        endpoint = os.getenv('DIY_SEARCH_URL')
        if endpoint:
            try:
                candidates, failed = diy_candidates(session, item['title'], endpoint)
                result['diy'] = {'unavailable': True} if failed else probe(session, item, candidates)
            except (requests.RequestException, ValueError):
                result['diy'] = {'unavailable': True}
    print(result, flush=True)
    return result


def main():
    catalog = json.loads(Path('catalog/catalog.zh-Hans.json').read_text(encoding='utf-8-sig'))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(verify, samples(catalog)))
    summary = {}
    for name in ('github', 'published', 'diy'):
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
    if not summary.get('github', {}).get('candidates'):
        raise SystemExit('No sample title returned a candidate from the production search.')


if __name__ == '__main__':
    main()
