#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Launcher for SDR Desktop Client (GUI, --headless, or ctl)."""

import sys
from sdrclient.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
