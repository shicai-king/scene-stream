"""Private, per-launch work directories for local inference and A/B comparison."""

import os
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import urlsplit

from longlive.consistency.assets import verify_clip


def trusted(host, origin=None):
    try:
        parts = urlsplit("http://" + host)
        valid = (
            parts.hostname in {"127.0.0.1", "localhost"}
            and parts.port
            and not (
                parts.username
                or parts.password
                or parts.path
                or parts.query
                or parts.fragment
            )
        )
        return bool(valid and (origin is None or origin == "http://" + host))
    except (TypeError, ValueError):
        return False


def prepare_run(devices: list[int], clip: Path, *, web: Path) -> Path:
    if (not __debug__ or not devices or any(i < 0 for i in devices)
            or len(set(devices)) != len(devices)):
        raise SystemExit("Specify distinct nonnegative physical GPU indices")
    if not web.is_file():
        raise SystemExit(f"Missing {web}. Build the demo first.")
    for target in ("runtime/scope-env/bin/python", "vendor/scope/src", "models"):
        if not Path(target).exists():
            raise SystemExit(f"Missing {target}. Run from the prepared repository root.")
    verify_clip(clip)
    os.umask(0o077)
    cache = Path.cwd() / "cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    run_dir = Path(mkdtemp(prefix="stream-", dir=cache))
    if len(os.fsencode(run_dir / "stream.sock")) >= 108:
        run_dir.rmdir()
        raise SystemExit("The Unix socket path is too long. Choose a shorter checkout path.")
    print(f"SOCKET={run_dir / 'stream.sock'}", flush=True)
    return run_dir
