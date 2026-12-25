"""Claim only a specifically allowed, empty GPU and supervise one owned process."""

import asyncio
import os
from pathlib import Path
import socket
import subprocess

CHECKOUT = Path(__file__).resolve().parents[2]
ROOT = Path.cwd()


def model_environment(device_uuid, fd, work_dir, clip):
    cache = work_dir
    env = {
        "PATH": os.environ["PATH"],
        "LANG": "C.UTF-8",
        "PYTHONPATH": ":".join(
            map(str, (CHECKOUT, ROOT / "vendor/scope/src"))
        ),
        "CUDA_VISIBLE_DEVICES": device_uuid,
        "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
        "DAYDREAM_SCOPE_MODELS_DIR": str(ROOT / "models"),
        "OMP_NUM_THREADS": "4",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "4",
        "TOKENIZERS_PARALLELISM": "false",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "DISABLE_SAGEATTENTION": "1",
        "LAB_GIB": "40",
        "PAIR_CLIP": str(clip.resolve()),
        "PAIR_CHANNEL": str(fd),
        "PAIR_PARENT": str(os.getpid()),
    }
    for name, folder in {
        "HOME": "home",
        "TMPDIR": "tmp",
        "HF_HOME": "hf",
        "XDG_CACHE_HOME": "cache",
        "TRITON_CACHE_DIR": "triton",
        "TORCHINDUCTOR_CACHE_DIR": "inductor",
        "DAYDREAM_SCOPE_LOGS_DIR": "logs",
        "DAYDREAM_SCOPE_ASSETS_DIR": "assets",
        "CUDA_CACHE_PATH": "cuda",
    }.items():
        path = cache / folder
        path.mkdir(exist_ok=True, parents=True, mode=0o700)
        env[name] = str(path)
    return env


class DeviceError(Exception):
    pass


class Device:
    worker_module: str

    def __init__(self, allowed, work_dir, clip):
        self.work_dir, self.clip = work_dir, clip
        from longlive.serving import gpu as guard

        self.guard = guard
        self.devices = [(i, *guard.gpu(i)) for i in allowed]
        self.process = None
        self.writer = None
        self.index = None
        self.handle = None
        self.blocked = False

    def idle(self, handle):
        usage, pids = self.guard.read(handle)
        return not pids and usage[0] <= 2 and usage[1] == 0

    async def open(self, stopping):
        if self.blocked or self.process:
            raise DeviceError("上次运行还没确认释放，暂不能开启。")
        free = [d for d in self.devices if self.idle(d[1])]
        if free:
            await asyncio.sleep(1.1)
        if stopping.is_set():
            return
        for index, handle, uid in free:
            if not self.idle(handle):
                continue
            self.index, self.handle = index, handle
            parent, child = socket.socketpair()
            try:
                with child:
                    self.process = subprocess.Popen(
                        [
                            str(ROOT / "runtime/scope-env/bin/python"),
                            "-BP",
                            "-u",
                            "-m",
                            self.worker_module,
                        ],
                        env=model_environment(uid, child.fileno(), self.work_dir, self.clip),
                        pass_fds=(child.fileno(),),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                self.reader, self.writer = await asyncio.open_connection(sock=parent)
            except BaseException:
                parent.close()
                raise
            print("model child started", self.process.pid, "device", index, flush=True)
            return
        raise DeviceError("可用的显卡都有人在用。稍后再点开始，当前没有占卡。")

    def sample(self):
        stats, pids = self.guard.read(self.handle)
        if pids - {self.process.pid}:
            raise DeviceError("另一项任务开始使用这张卡，本次对照已让出显卡。")
        if stats[0] > 40 * 1024:
            raise DeviceError("本次显存占用超过 40 GiB，已停止。")
        return round(stats[0] / 1024, 2), stats[1]

    async def close(self):
        if self.writer:
            self.writer.close()
            self.writer = None
        child = self.process
        if not child:
            return
        self.blocked = True
        if child.poll() is None:
            child.terminate()
            try:
                await asyncio.to_thread(child.wait, 6)
            except subprocess.TimeoutExpired:
                child.kill()
                await asyncio.to_thread(child.wait, 6)
        for _ in range(25):
            usage, pids = self.guard.read(self.handle)
            if child.pid not in pids and (usage[0] <= 2 or pids):
                print(
                    "model child released", child.pid, "device", self.index, flush=True
                )
                self.process = self.handle = self.index = None
                self.blocked = False
                return
            await asyncio.sleep(0.2)
        raise DeviceError("暂时无法确认显卡已完全释放。")
