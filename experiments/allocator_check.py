"""Query the actual CUDA allocator on the pinned Torch build.

When run directly, check the environment variable names in fresh processes
without exposing GPUs to them. Only record the setting, never addresses or
the full allocator snapshot.
"""

import json
import os
import subprocess
import sys

CUDA_KEY = "PYTORCH_CUDA_ALLOC_CONF"
GENERIC_KEY = "PYTORCH_ALLOC_CONF"
SETTING = "expandable_segments:True"


def enable_expansion():
    # Do this before importing torch. The generic key alone doesn't select
    # expandable CUDA segments on the tested 2.9.1 runtime.
    if (
        os.environ.get(CUDA_KEY, SETTING) != SETTING
        or os.environ.get(GENERIC_KEY, SETTING) != SETTING
    ):
        raise ValueError("Use a fresh child without a conflicting allocator configuration")
    os.environ[CUDA_KEY] = SETTING


def settings():
    import torch

    allocator = torch.cuda.memory._snapshot()["allocator_settings"]
    enabled = allocator["expandable_segments"]
    if type(enabled) is not bool:
        raise ValueError("Unexpected CUDA allocator state")
    return dict(torch=str(torch.__version__), expandable_segments=enabled)


def main():
    if sys.argv[1:] == ["--child"]:
        print(json.dumps(settings()))
        return
    if sys.argv[1:]:
        raise ValueError("No arguments expected")
    clean = {
        **os.environ,
        "CUDA_VISIBLE_DEVICES": "",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for name in (GENERIC_KEY, CUDA_KEY):
        clean.pop(name, None)
    states = {}
    for name in (None, GENERIC_KEY, CUDA_KEY):
        env = {**clean, name: SETTING} if name else clean
        result = subprocess.check_output(
            [sys.executable, "-B", __file__, "--child"], env=env, text=True, timeout=120
        )
        states[name or "default"] = json.loads(result)
    print(json.dumps(states))


if __name__ == "__main__":
    main()
