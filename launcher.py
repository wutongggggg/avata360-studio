# -*- coding: utf-8 -*-
"""PyInstaller / simple script entry point."""
import os
import sys

# Allow running from the project root or a frozen bundle.
if not getattr(sys, 'frozen', False):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from avata360.app import main

if __name__ == '__main__':
    main()
