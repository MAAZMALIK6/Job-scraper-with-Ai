"""Backward-compatible entry point for legacy command usage.

Allows running:
    python job_scraper/scraper.py

while the real implementation lives at repository root in scraper.py.
"""

from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

runpy.run_path(str(ROOT / "scraper.py"), run_name="__main__")
