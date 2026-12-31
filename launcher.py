"""Entry point of the packaged .exe. From source, use: python -m bridge ui"""

import sys
from pathlib import Path

from bridge.config import APP_FOLDER
from bridge.ui import run

# A double-clicked program has no meaningful current folder, so the settings get a fixed place.
sys.exit(run(Path(sys.argv[1]) if len(sys.argv) > 1 else APP_FOLDER / "config.json"))
