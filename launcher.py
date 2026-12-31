"""Entry point of the packaged .exe. From source, use: python -m bridge ui"""

import os
import sys
from pathlib import Path

from bridge.ui import run

# A double-clicked program has no meaningful current folder, so the settings get a fixed place.
default = Path(os.environ["APPDATA"], "AI API Bridge", "config.json")
sys.exit(run(Path(sys.argv[1]) if len(sys.argv) > 1 else default))
