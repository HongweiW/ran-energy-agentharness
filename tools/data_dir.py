"""Where the tools and the catalog read their data files.

Role in the harness: one switch for the whole data set. data/synthetic/
(the generators' output) by default; HARNESS_DATA_DIR selects another
folder with the same file names, e.g. data/ocudu/ written by
ocudu_rsg/build_data.py for the oCUDU topology. Read once at import, so set
it in the environment or in .env (loaded here) before the run starts.
"""
import os
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent


def data_dir() -> Path:
    """HARNESS_DATA_DIR (relative paths from the project root), else data/synthetic."""
    load_dotenv(find_dotenv(usecwd=True), override=False)
    d = os.getenv("HARNESS_DATA_DIR", "").strip()
    if not d:
        return PROJECT_ROOT / "data" / "synthetic"
    p = Path(d)
    return p if p.is_absolute() else PROJECT_ROOT / p


DATA_DIR = data_dir()
