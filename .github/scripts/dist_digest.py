"""Print one line per file in a dist/ directory: its name and a digest of what it holds.

    python .github/scripts/dist_digest.py dist/

The release jobs cannot hand files to each other (the account's artifact
storage is full), so each rebuilds from the tag and compares this output with
the one the verifying job printed. A wheel is reproducible under
SOURCE_DATE_EPOCH, so it is hashed whole. A setuptools sdist is not -- it
stamps the build time into its members -- so it is hashed member by member:
name, mode and bytes, in order, and nothing else.
"""
import hashlib
import sys
import tarfile
from pathlib import Path


def digest(path):
    sha = hashlib.sha256()
    if path.name.endswith('.tar.gz'):
        with tarfile.open(path) as archive:
            for member in sorted(archive.getmembers(), key=lambda m: m.name):
                sha.update(f'{member.name}\0{member.mode:o}\0{member.type!r}\0'.encode())
                if member.isfile():
                    sha.update(archive.extractfile(member).read())
                sha.update(b'\0')
    else:
        sha.update(path.read_bytes())
    return sha.hexdigest()


def main(directory):
    files = sorted(p for p in Path(directory).iterdir() if p.suffix in ('.whl', '.gz'))
    if not files:
        sys.exit(f'nothing to digest in {directory}')
    for path in files:
        print(f'{path.name} {digest(path)}')


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else 'dist')
