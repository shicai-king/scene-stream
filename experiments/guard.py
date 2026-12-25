"""Guard a single isolated experiment. Signal only our own model process."""

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import subprocess
import time

HERE = Path(__file__).resolve().parent
ROOT = Path.cwd()


def stats(pid):
    try:
        return {
            k: int(v.split()[0]) / 1024
            for k, v in (
                s.split(":", 1)
                for s in Path(f"/proc/{pid}/status").read_text().splitlines()
            )
            if k in ["VmRSS", "VmHWM"]
        }
    except (FileNotFoundError, ProcessLookupError):
        return {}


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gpu", help="physical GPU index")
    parser.add_argument("label", help="unique output directory name")
    parser.add_argument("script", help="experiment file name, e.g. latency.py")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    ns = parser.parse_args()
    devices, label, script, argv = ns.gpu, ns.label, ns.script, ns.arguments
    if (
        not label.replace("_", "").replace("-", "").isalnum()
        or len(label) > 60
        or script
        not in {
            "probe.py",
            "benchmark.py",
            "compare.py",
            "managed_probe.py",
            "switch_study.py",
            "anchor_study.py",
            "switch_ablation.py",
            "latency.py",
        }
        or not devices.isdigit()
        or not 8 <= float(os.environ.get("LAB_GIB", 0)) <= 80
        or not __debug__
    ):
        raise ValueError("bad run arguments or LAB_GIB")
    os.umask(0o077)
    ids = [int(i) for i in devices.split(",")]
    assert len(ids) == len(set(ids))
    from longlive.serving.gpu import gpu, read

    pairs = [gpu(i) for i in ids]

    def check():
        for i, (d, uid) in zip(ids, pairs):
            m, pids = read(d)
            if m[0] > 2 or m[1] > 0 or pids:
                sys.exit(f"GPU {i} not idle. Skipping this run.")

    outputs = HERE.parent / "cache" / "stream-lab" / "out"
    outputs.mkdir(exist_ok=True, parents=True)
    work = outputs.parent / "work" / label
    work.mkdir(exist_ok=False, parents=True)
    subdirs = dict(
        HOME="home",
        XDG_CACHE_HOME="cache",
        TRITON_CACHE_DIR="triton",
        TORCHINDUCTOR_CACHE_DIR="inductor",
        HF_HOME="hf",
        TMPDIR="tmp",
        DAYDREAM_SCOPE_LOGS_DIR="logs",
        DAYDREAM_SCOPE_ASSETS_DIR="assets",
        CUDA_CACHE_PATH="cudacache",
    )
    env = os.environ.copy()
    for key, d in subdirs.items():
        (work / d).mkdir()
        env[key] = str(work / d)
    env.update(
        CUDA_VISIBLE_DEVICES=",".join(uid for _, uid in pairs),
        CUDA_DEVICE_ORDER="PCI_BUS_ID",
        DAYDREAM_SCOPE_MODELS_DIR=str(ROOT / "models"),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=f"{ROOT}/vendor/scope/src:{HERE.parent}",
        OMP_NUM_THREADS="4",
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="4",
        TOKENIZERS_PARALLELISM="false",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        DISABLE_SAGEATTENTION="1",
        BENCH_LABEL=label,
        BENCH_DIR=str(outputs),
        BENCH_WORK=str(work),
    )
    check()
    time.sleep(1.1)
    check()
    with (outputs / (label + ".metrics")).open("x", buffering=1) as f:
        start = time.monotonic()
        env.pop("PYTHONOPTIMIZE", None)
        p = subprocess.Popen(
            [
                str(ROOT / "runtime/scope-env/bin/python"),
                "-u",
                "-m",
                "experiments." + Path(script).stem,
                *argv,
            ],
            env=env,
        )
        print("Starting", label, "on", ids, "child", p.pid, "at", start, flush=True)

        def end(*_):
            raise SystemExit(124)

        signal.signal(signal.SIGHUP, end)
        signal.signal(signal.SIGTERM, end)
        signal.signal(signal.SIGINT, end)
        try:
            while p.poll() is None:
                row = {"t": time.monotonic(), "dev": [], **stats(p.pid)}
                for i, (d, _) in zip(ids, pairs):
                    m, pids = read(d)
                    if pids - {p.pid}:
                        sys.exit(
                            f"Foreign process detected on {i}, closing our child only"
                        )
                    row["dev"].append(m)
                f.write(json.dumps(row) + "\n")
                if os.getenv("LAB_GIB") and m[0] > float(os.environ["LAB_GIB"]) * 1024:
                    sys.exit("NVML: budget exceeded, stop own job only")
                if (
                    int((row["t"] - start) * 5) % 150 == 0
                    and __import__("shutil").disk_usage(work).free < 8 * 2**30
                ):
                    sys.exit("Insufficient working space")
                time.sleep(0.20)
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            print(
                "Exited",
                p.returncode,
                "seconds",
                round(time.monotonic() - start, 2),
                flush=True,
            )
            for i, (d, _) in zip(ids, pairs):
                print("Released", i, "MiB still in use", read(d)[0][0])
    sys.exit(p.returncode)


if __name__ == "__main__":
    run()
