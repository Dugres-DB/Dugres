#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Reject known obsolete implementation claims in active project guides."""
import argparse
from pathlib import Path
import re

STALE = [
    r'\bVelox (?:is not|isn.t|has not been) (?:integrated|linked)\b',
    r'\bcurrent vexd links (?:only )?a custom evaluator\b',
    r'\bwith no Velox target\b',
    r'\bcurrent custom evaluator does not satisfy\b',
    r'\bpgTAP is not installed/run\b',
]
HISTORICAL = {'docs/verification.md'}


def check(root):
    files = [root / name for name in ('README.md', 'CONTRIBUTING.md', 'SECURITY.md', 'CHANGELOG.md')]
    files += sorted((root / 'docs').rglob('*.md'))
    errors = []
    for path in files:
        if not path.is_file():
            continue
        name = path.relative_to(root).as_posix()
        text = path.read_text().replace('`', '')
        if name in HISTORICAL:
            if 'Historical evidence' not in text[:1200]:
                errors.append(name + ': historical exclusion needs its explicit scope banner')
            continue
        for pattern in STALE:
            for match in re.finditer(pattern, text, flags=re.IGNORECASE):
                line = text.count('\n', 0, match.start()) + 1
                errors.append(f'{name}:{line}: obsolete active implementation claim: {match.group()}')
    if errors:
        raise ValueError('\n'.join(errors))
    return len([path for path in files if path.is_file()])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args()
    print(f'PASS: active documentation stale-claim guard ({check(args.root)} files)')
