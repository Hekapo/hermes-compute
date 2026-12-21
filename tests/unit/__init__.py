"""Allow unittest discovery in a checkout without installing the package."""
from pathlib import Path
import sys

src = str(Path(__file__).resolve().parents[2] / "src")
if src not in sys.path:
    sys.path.insert(0, src)
