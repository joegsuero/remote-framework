"""Print the CHANGELOG.md section of one version, for the GitHub release.

    python .github/scripts/release_notes.py 0.5.0

Exits 1 when the section is missing: a release whose notes are empty is a
release nobody can tell apart from the last one.
"""
import re
import sys
from pathlib import Path


def section(text, version):
    match = re.search(rf'^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)',
                      text, re.S | re.M)
    return match.group(1).strip() if match else None


def main(version):
    notes = section(Path('CHANGELOG.md').read_text(encoding='utf-8'), version)
    if not notes:
        sys.exit(f'CHANGELOG.md has no section for {version}')
    print(notes)


if __name__ == '__main__':
    main(sys.argv[1])
