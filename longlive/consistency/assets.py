"""Pin the observer and the downloader to one file manifest."""

from hashlib import file_digest
import json
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[2] / "configs/clip.sha256.json"
CLIP, = json.loads(MANIFEST.read_text(encoding="utf-8"))["repositories"]
DEFAULT_CLIP = Path("models") / CLIP["repo_id"].split("/")[-1]


def verify_clip(path: Path) -> None:
    expected = {item["path"]: item for item in CLIP["files"]}
    if not path.is_dir() or {item.name for item in path.iterdir()} != expected.keys():
        raise ValueError(f"Expected the seven pinned CLIP files in {path}")
    for name, spec in expected.items():
        asset = path / name
        if not asset.is_file() or asset.stat().st_size != spec["size"]:
            raise ValueError(f"CLIP file size mismatch: {name}")
        with asset.open("rb") as handle:
            if file_digest(handle, "sha256").hexdigest() != spec["sha256"]:
                raise ValueError(f"CLIP checksum mismatch: {name}")
