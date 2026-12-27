"""Put the repo root on the import path, so bare `pytest` works as in CI."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
