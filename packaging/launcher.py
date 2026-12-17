"""Entry point frozen by PyInstaller into the desktop app."""

import multiprocessing
import sys

from cpa_tax.desktop import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
