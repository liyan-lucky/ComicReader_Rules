#!/usr/bin/env python3
"""Package the full title index for the 5 MiB limit of existing HarmonyOS clients."""
import argparse
import json
from pathlib import Path

MAX_LEGACY_BYTES = 5 * 1024 * 1024
MIN_BOOKS = 30000


def build(catalog):
    if catalog.get('schema') != 'comic_catalog_v1' or not catalog.get('version'):
        raise ValueError('Unrecognized catalog')
    categories = {}
    seen_ids, seen_titles = set(), set()
    readable = 0
    for key, category in catalog['categories'].items():
        if category.get('id') != key or category.get('count') != len(category['items']):
            raise ValueError(f'Inconsistent category {key}')
        items = []
        for item in category['items']:
            title_key = item['title'].strip().casefold()
            work_id = item['id']
            if not title_key or not work_id or work_id in seen_ids or title_key in seen_titles:
                raise ValueError(f'Invalid or duplicate item in {key}')
            seen_ids.add(work_id)
            seen_titles.add(title_key)
            sources = item['sources']
            has_detail = any(row.get('detailUrl') for row in sources)
            if has_detail:
                # Keep every validated chapter, cover and alternate source intact.
                items.append(item)
                readable += bool(item.get('verifiedChapterCount'))
            else:
                if not any(row.get('searchUrl', '').startswith('online-search://') for row in sources):
                    raise ValueError(f'No reading or title-search route for {work_id}')
                # Older clients already search by title when no detail URL exists.
                # The per-book pseudolink and repeated policy are not required.
                # The category and language still exist on the containing
                # category and catalog; do not repeat them for every title.
                items.append({'id': work_id, 'title': item['title'], 'sources': []})
        categories[key] = {**category, 'items': items}
    count = len(seen_ids)
    if count < MIN_BOOKS or count != catalog.get('totalItems') or len(categories) != catalog.get('categoryCount'):
        raise ValueError(f'Catalog does not meet the {MIN_BOOKS}-title or count-integrity gate: {count}')
    return {**catalog, 'categories': categories}, readable


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    catalog, readable = build(json.loads(args.catalog.read_text(encoding='utf-8-sig')))
    payload = (json.dumps(catalog, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    if len(payload) >= MAX_LEGACY_BYTES:
        raise SystemExit(f'App catalog is {len(payload)} bytes; 5 MiB compatibility ceiling exceeded. Previous release retained.')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(payload)
    print(f'App catalog {catalog["version"]}: {catalog["totalItems"]} unique titles, {readable} verified readable, {len(payload)} bytes')


if __name__ == '__main__':
    main()
