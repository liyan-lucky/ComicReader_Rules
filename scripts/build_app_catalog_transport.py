#!/usr/bin/env python3
"""Package the full title index for the 5 MiB limit of existing HarmonyOS clients."""
import argparse
import json
from pathlib import Path

MAX_LEGACY_BYTES = 5 * 1024 * 1024 - 64 * 1024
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
                # Preserve all reading metadata here; the transport budget is handled separately.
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


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def pack(catalog, previous=None, byte_limit=MAX_LEGACY_BYTES):
    payload = encoded(catalog) + b'\n'
    if len(payload) < byte_limit:
        return payload, 0
    old_bindings = {(row['id'], source.get('detailUrl')) for category in (previous or {}).get('categories', {}).values()
                    for row in category['items'] for source in row['sources'] if source.get('chapters')}
    pending = []
    categories = {}
    for key, category in catalog['categories'].items():
        rows = []
        for row in category['items']:
            sources = []
            for rank, source in enumerate(row['sources']):
                bare = dict(source)
                chapters = bare.pop('chapters', None)
                if chapters:
                    old = (row['id'], source.get('detailUrl')) in old_bindings
                    pending.append((not old, rank, row['id'], bare, chapters))
                sources.append(bare)
            rows.append({**row, 'sources': sources})
        categories[key] = {**category, 'items': rows}
    compact = {**catalog, 'categories': categories, 'deferredChapterManifests': len(pending)}
    used = len(encoded(compact)) + 1
    skipped = 0
    for _, _, _, source, chapters in sorted(pending, key=lambda entry: entry[:3]):
        cost = len(b',"chapters":') + len(encoded(chapters))
        if used + cost < byte_limit:
            source['chapters'] = chapters
            used += cost
        else:
            skipped += 1
    compact['deferredChapterManifests'] = skipped
    return encoded(compact) + b'\n', skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    catalog, readable = build(json.loads(args.catalog.read_text(encoding='utf-8-sig')))
    previous = json.loads(args.output.read_text(encoding='utf-8-sig')) if args.output.exists() else None
    payload, skipped = pack(catalog, previous)
    if len(payload) >= MAX_LEGACY_BYTES:
        raise SystemExit(f'App catalog is {len(payload)} bytes; 5 MiB compatibility ceiling exceeded. Previous release retained.')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(payload)
    print(f'App catalog {catalog["version"]}: {catalog["totalItems"]} unique titles, {readable} verified links, '
          f'{len(payload)} bytes, {skipped} chapter manifests only in the full catalog')


if __name__ == '__main__':
    main()
