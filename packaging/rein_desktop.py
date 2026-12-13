"""PyInstaller's entry script for rein-desktop (packaging/build_desktop.py). It lives outside the package
so the frozen app imports rein only as ``rein`` (an entry script's folder goes on the import path)."""

import sys

from rein.desktop import main

sys.exit(main())
