#!/usr/bin/env python3
"""Root entrypoint kept for backwards compatibility.

The real implementation lives in ``scripts/scraper.py``. Run either:
    python scripts/scraper.py
    python main.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))

from scraper import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
