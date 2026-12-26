#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Reject drift between active runtime image consumers."""
import argparse
from pathlib import Path
import re


def check(root):
    compose = (root / 'docker-compose.yml').read_text()
    smoke = (root / 'test/runtime_smoke.py').read_text()
    workflow = (root / '.github/workflows/ci.yml').read_text()
    build = (root / 'tools/build.sh').read_text()
    readme = (root / 'README.md').read_text()
    default = re.search(r'image:\s*\$\{DUGRES_IMAGE:-([^}]+)\}', compose)
    if default is None:
        raise ValueError('Compose must select DUGRES_IMAGE with an explicit default')
    image = default.group(1)
    if 'default=os.environ.get("DUGRES_IMAGE", "' + image + '")' not in smoke:
        raise ValueError('Runtime smoke image default differs from Compose')
    if not re.search(r'^  DUGRES_IMAGE:\s*' + re.escape(image) + r'\s*$', workflow, re.MULTILINE):
        raise ValueError('CI image default differs from Compose')
    if 'docker create "$DUGRES_IMAGE"' not in workflow or 'docker tag "$DUGRES_IMAGE" "dugres/db:${GITHUB_SHA}"' not in workflow:
        raise ValueError('CI must extract and commit-tag the selected built runtime image')
    if '${DUGRES_IMAGE:-dugres/db:${DUGRES_VERSION}}' not in build:
        raise ValueError('Runtime build does not honor DUGRES_IMAGE')
    if 'DUGRES_IMAGE=' + image not in readme:
        raise ValueError('README build example differs from the selected image default')
    for name, text in [('Compose', compose), ('smoke', smoke), ('workflow', workflow), ('build', build)]:
        if re.search(r'dugres/(?:db|runtime):[0-9]', text):
            raise ValueError(name + ' contains a stale numbered runtime image')
    return image


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[2])
    arguments = parser.parse_args()
    print('PASS: build, Compose, smoke and CI use DUGRES_IMAGE (' + check(arguments.root) + ')')
