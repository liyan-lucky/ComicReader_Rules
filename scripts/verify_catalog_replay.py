"""Rebuild the title catalog from platform snapshots and gate unexpected changes."""
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from publish_online_title_catalog import title_key

ROOT = Path(__file__).resolve().parents[1]


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def records(catalog):
    return {(key, row['id'], row['title']) for key, category in catalog['categories'].items()
            for row in category['items']}


def evaluate(candidate, rebuilt, previous, minimum=30000, retained_percent=95):
    errors = []
    old_titles = {title_key(row[2]) for row in previous}
    next_titles = {title_key(row[2]) for row in candidate}
    retained = len(old_titles & next_titles)
    if len(next_titles) < minimum:
        errors.append(f'Only {len(next_titles)}/{minimum} independently rebuilt titles')
    if candidate != rebuilt:
        errors.append('Platform snapshot replay does not exactly reproduce the candidate title IDs, titles and categories')
    if old_titles and retained * 100 < len(old_titles) * retained_percent:
        errors.append(f'Prior title retention is {retained}/{len(old_titles)}; minimum is {retained_percent}%')
    # A stable overall total must not hide a missing major category.
    old_counts = Counter(category for category, _, _ in previous)
    new_counts = Counter(category for category, _, _ in candidate)
    for category, old_count in sorted(old_counts.items()):
        if old_count >= 100 and new_counts[category] * 100 < old_count * 85:
            errors.append(f'Category {category} lost over 15% of its prior titles: {old_count} -> {new_counts[category]}')
    return {'passed': not errors, 'candidateTitles': len(next_titles), 'replayedRecords': len(rebuilt),
            'previousTitles': len(old_titles), 'retainedTitles': retained, 'addedTitles': len(next_titles - old_titles),
            'removedTitles': len(old_titles - next_titles), 'removedExamples': sorted(old_titles - next_titles)[:25],
            'errors': errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--platforms', required=True, type=Path)
    parser.add_argument('--candidate', required=True, type=Path)
    parser.add_argument('--sources', type=Path, help='Pinned independently verified sources, for readable overflow')
    parser.add_argument('--previous', type=Path)
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--report', required=True, type=Path)
    args = parser.parse_args()

    def run(script, *argv):
        subprocess.run([sys.executable, str(ROOT / 'scripts' / script), *map(str, argv)], check=True)

    with tempfile.TemporaryDirectory(prefix='comic-catalog-replay-') as name:
        target = Path(name)
        run('aggregate_rough_catalog.py', '--input-dir', args.platforms, '--output-dir', target / 'rough')
        for category in load(ROOT / 'config/catalog_config.json')['categories']:
            key = category['id']
            run('refine_category.py', '--input', target / 'rough' / f'{key}.jsonl', '--category', key,
                '--config', ROOT / 'config/categories' / f'{key}.json', '--output', target / 'parameters' / f'{key}.json')
        run('publish_online_title_catalog.py', '--parameters', target / 'parameters',
            '--sources', args.sources or target / 'no-existing-source-audits.json', '--output', target / 'rebuilt.json',
            '--no-previous-top-up')
        candidate = records(load(args.candidate))
        report = evaluate(candidate, records(load(target / 'rebuilt.json')),
                          records(load(args.previous)) if args.previous and args.previous.exists() else set())
    report['sourceRevision'] = args.source_revision
    report['titleFingerprint'] = hashlib.sha256(json.dumps(sorted(candidate), ensure_ascii=False,
                                                           separators=(',', ':')).encode()).hexdigest()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
