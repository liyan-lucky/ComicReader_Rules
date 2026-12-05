"""Compare readable source data without counting rejected-only audit churn."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path


def signature(document):
    signatures = {}
    for key in ('selected', 'verifiedCandidates'):
        contents = [hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True,
                   separators=(',', ':')).encode()).digest() for row in document.get(key, [])]
        signatures[key] = sorted(contents)
    return signatures


def main(path):
    previous = json.loads(subprocess.check_output(['git', 'show', f'HEAD:{path}']).decode('utf-8-sig'))
    current = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    print('true' if signature(previous) != signature(current) else 'false')


if __name__ == '__main__':
    main(sys.argv[1])
