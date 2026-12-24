"""Allow `python3 -m torrent_mgr` invocation."""

import sys

from .main import main

if __name__ == "__main__":
    sys.exit(main())
