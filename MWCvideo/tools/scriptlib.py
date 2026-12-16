"""Read script/update_script.md: the YAML blocks are the scenes; prose outside them is notes."""
from __future__ import annotations
import hashlib, os, re
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(os.environ["SCRIPT"]).resolve() if os.environ.get("SCRIPT") else ROOT / "script" / "update_script.md"
TAKE = os.environ.get("TAKE", "")
_OUT = Path(os.environ["OUT_ROOT"]).resolve() if os.environ.get("OUT_ROOT") else ROOT / "out"   # v3: v3/out
OUTD = _OUT / TAKE if TAKE else _OUT
AUDIO = OUTD / "audio"
CLIPS = OUTD / "clips"


def scenes(path: Path = SCRIPT) -> list[dict]:
    """Every ```yaml block in order, as a dict: id, visual, lines [{say, spoken?, do?}]."""
    blocks = re.findall(r"```yaml\n(.*?)```", path.read_text(), re.S)
    out = [yaml.safe_load(b) for b in blocks]
    for sc in out:
        for ln in sc["lines"]:
            ln["say"] = re.sub(r"\s+", " ", ln["say"]).strip()
            ln["spoken"] = re.sub(r"\s+", " ", ln.get("spoken") or ln["say"]).strip()
    return out


def line_id(spoken: str, voice: str, speed: float) -> str:
    """A clip's cache key: the spoken text, the voice and the speed."""
    return hashlib.sha1(f"{voice}|{speed}|{spoken}".encode()).hexdigest()[:12]
