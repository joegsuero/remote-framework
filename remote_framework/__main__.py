"""``python -m remote_framework`` -- the same CLI, without needing it on PATH.

Console scripts land in a bin directory that CI images and containers do not
always have on the path. This costs three lines and removes that failure mode.
"""

import sys

from .cli import main

if __name__ == '__main__':
    sys.exit(main())
