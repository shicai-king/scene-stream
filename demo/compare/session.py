"""One comparison session shared across local tabs, with a fixed, explicit lease."""

import asyncio
from collections import OrderedDict, deque
import json
import re
import struct
from time import monotonic

from longlive.serving.device import DeviceError
from longlive.consistency.policy import EXAMPLES, MODES

MAX_TEXT = 480
LEASE = 600
STAGES = {
    "libraries": "正在准备视频模型的运行环境",
    "clip": "正在加载并试运行看图模型 CLIP",
    "longlive": "正在加载 LongLive 的视频和文字模型",
    "loaded": "正在合并视频模型的权重",
    "merged": "正在准备注意力计算",
    "truncated": "正在加载视频解码器",
    "staged": "正在分配两路独立的画面记忆",
}


def settings(data):
    seed = data.get("seed")
    mode = data.get("mode")
    if type(seed) is not int or not 0 <= seed < 2**31:
        raise ValueError("请填入 0 至 2147483647 的整数种子。")
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError("请选择对照方式。")
    return {"mode": mode, "seed": seed}


def prompt(data):
    value = data.get("text")
    if not isinstance(value, str):
        raise ValueError("请填写画面描述。")
    text = " ".join(value.split())
    if not 1 <= len(text) <= MAX_TEXT or not text.isprintable():
        raise ValueError("请输入 1 到 480 个可显示的字符。")
    return text


def pack(meta, a, b):
    raw = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode()
    return struct.pack("!II", len(raw), len(a)) + raw + a + b


def parse(line):
    item = json.loads(line)
    if item["kind"] == "failure":
        print("child error", item["error"], item["stack"], flush=True)
        raise DeviceError("模型这次运行出错，已结束本次对照。可重新开始。")
    return item


class Viewer:
    """Replace stale packets as a pair. Never build up old video on a slow socket."""

    def __init__(self):
        self.state = None
        self.frame = None
        self.controls = asyncio.Queue(maxsize=16)
        self.wake = asyncio.Event()

    def set_state(self, message):
        self.state = message
        self.wake.set()

    def set_frame(self, packet):
        self.frame = packet
        self.wake.set()

    async def send(self, ws):
        while True:
            await self.wake.wait()
            self.wake.clear()
            async with asyncio.timeout(5):
                if self.state is not None:
                    message, self.state = self.state, None
                    await ws.send_json(message)
                if not self.controls.empty():
                    await ws.send_json(self.controls.get_nowait())
                    if not self.controls.empty():
                        self.wake.set()
                if self.frame is not None:
                    packet, self.frame = self.frame, None
                    await ws.send_bytes(packet)


class Session:
    def __init__(self, device):
        self.device = device
        self.lock = asyncio.Lock()
        self.viewers = set()
        self.commands = OrderedDict()
        self.frames = deque()
        self.events = deque(maxlen=12)
        self.task = None
        self.stopping = asyncio.Event()
        self.epoch = self.revision = 0
        self.config = None
        self.stage = "idle"
        self.message = "等待开始"
        self.deadline = self.load_at = None
        self.mem = self.busy = self.peak = 0
        self.frame = self.current = self.pending = None

    def status(self):
        now = monotonic()
        return dict(
            kind="state",
            stage=self.stage,
            note=self.message,
            epoch=self.epoch,
            config=self.config,
            gpu=self.device.index,
            gib=self.mem,
            busy=self.busy,
            peak=self.peak,
            blocked=self.device.blocked,
            viewers=len(self.viewers),
            lease=max(0, round(self.deadline - now)) if self.deadline else None,
            loading=round(now - self.load_at) if self.load_at else None,
            events=[{k: v for k, v in e.items() if k != "when"} for e in self.events],
        )

    def broadcast(self):
        msg = self.status()
        for viewer in self.viewers:
            viewer.set_state(msg)

    def update(self, stage, message):
        self.stage, self.message = stage, message
        self.broadcast()

    def event(self, text):
        if self.pending:
            self.pending["status"] = "replaced"
        self.revision += 1
        self.pending = dict(
            revision=self.revision,
            text=text,
            label=EXAMPLES.get(text, text),
            when=monotonic(),
            status="queued",
        )
        self.events.appendleft(self.pending)

    def restart(self, cfg, text):
        self.epoch += 1
        self.config = cfg
        self.frames.clear()
        self.frame = None
        for viewer in self.viewers:
            viewer.frame = None
        self.current = self.pending = None
        self.events.clear()
        self.event(text)

    async def command(self, data):
        if not isinstance(data, dict):
            raise ValueError("请刷新重试。")
        token = data.get("id", "")
        if not isinstance(token, str) or not re.fullmatch("[a-zA-Z0-9_-]{8,64}", token):
            raise ValueError("命令缺少编号。")
        async with self.lock:
            if token in self.commands:
                previous, answer = self.commands[token]
                if previous != data:
                    raise ValueError("操作编号有冲突。")
                return answer
            if self.epoch != data.get("epoch"):
                raise ValueError("当前对照已更新，请根据最新状态重试。")
            action = data.get("action")
            if action == "start":
                if self.task or self.device.blocked:
                    raise ValueError("已有一组对照或正在清理。")
                self.restart(settings(data), prompt(data))
                self.load_at = monotonic()
                self.deadline = None
                self.peak = 0
                self.stopping = asyncio.Event()
                self.update("loading", "正在检查空闲显卡")
                self.task = asyncio.create_task(self.run())
            elif action == "stop" and self.task:
                self.stopping.set()
                self.update("stopping", "正在释放两路视频的显存")
            elif self.stage == "live" and not self.stopping.is_set():
                if action == "reset":
                    self.restart(settings(data), prompt(data))
                    self.update("reset", "正在清空两路历史并从相同起点开始")
                elif action == "prompt":
                    text = prompt(data)
                    latest = self.pending or self.current
                    if latest and latest["text"] == text:
                        raise ValueError(
                            "已经使用这段描述。想从头再看一次，请点重新开始。"
                        )
                    self.event(text)
                elif action != "extend":
                    raise ValueError("未知操作。")
                self.deadline = monotonic() + LEASE
            else:
                raise ValueError("当前无法进行这项操作，请查看运行状态。")
            answer = dict(
                kind="ack", id=token, revision=self.revision, epoch=self.epoch
            )
            self.commands[token] = (data, answer)
            if len(self.commands) > 128:
                self.commands.popitem(last=False)
            self.broadcast()
            return answer

    async def guard(self):
        checks = 0
        while not self.stopping.is_set():
            self.mem, self.busy = self.device.sample()
            self.peak = max(self.mem, self.peak)
            if self.deadline and self.deadline <= monotonic():
                return "10 分钟没有收到操作，已自动释放显卡。"
            if checks % 5 == 0:
                self.broadcast()
            checks += 1
            try:
                await asyncio.wait_for(self.stopping.wait(), 0.2)
            except TimeoutError:
                pass
        return "已释放显卡，可以重新开始。"

    async def generate(self):
        reader, writer = self.device.reader, self.device.writer
        async with asyncio.timeout(270):
            while True:
                msg = parse(await reader.readline())
                if msg["kind"] == "ready":
                    break
                self.update("loading", STAGES[msg["step"]])
        self.update("loading", "正在生成两路第一组画面")
        while True:
            # Clear or supersede only at a block boundary. One writer drives
            # both rows. The GPU child always receives the same revision.
            while len(self.frames) > 14:
                await asyncio.sleep(0.006)
            epoch, capacity = self.epoch, len(self.frames)
            if self.pending:
                self.current, self.pending = self.pending, None
                self.current["status"] = "computing"
                self.broadcast()
            event = self.current
            command = dict(
                **self.config,
                epoch=epoch,
                revision=event["revision"],
                text=event["text"],
                buffer=capacity,
            )
            async with asyncio.timeout(35):
                writer.write(json.dumps(command, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
                item = parse(await reader.readline())
                if (
                    item["kind"] != "block"
                    or item["n"] not in (9, 12)
                    or item["epoch"] != epoch
                    or item["revision"] != event["revision"]
                ):
                    raise DeviceError("两路输出标记不一致，已停止播放。")
                batch = []
                for i in range(item["n"]):
                    x, y = struct.unpack("!II", await reader.readexactly(8))
                    if not (0 < x <= 2**20 and 0 < y <= 2**20):
                        raise ValueError("invalid frame length")
                    a, b = await reader.readexactly(x), await reader.readexactly(y)
                    batch.append((event, item, i, a, b))
            if epoch != self.epoch:
                continue
            self.frames.extend(batch)
            assert len(self.frames) <= 26

    async def playback(self):
        due = monotonic()
        while True:
            if not self.frames:
                await asyncio.sleep(0.004)
                continue
            await asyncio.sleep(max(0.0, due - monotonic()))
            if not self.frames:
                continue
            event, block, offset, a, b = self.frames.popleft()
            now = monotonic()
            due = max(now - 0.005, due) + 0.05
            seq = block["seq"] + offset + 1
            if event["status"] == "computing":
                event.update(status="shown", wait=round((now - event["when"]) * 1000))
                if self.stage != "live":
                    self.load_at = None
                    self.deadline = now + LEASE
                    self.update("live", "两路同步生成")
                else:
                    self.broadcast()
            final = offset == block["n"] - 1
            meta = {
                k: block[k]
                for k in (
                    "epoch",
                    "revision",
                    "start",
                    "same",
                    "at",
                    "totals",
                    "ms",
                    "correction_ms",
                    "cost",
                )
            }
            meta.update(
                seq=seq,
                wait=event["wait"],
                label=event["label"],
                age=round((now - event["when"]) * 1000),
                check=block["after"] if final else block["before"],
                # Only expose the verdict once its corresponding frame is on screen.
                left_check=block["left_after"] if final else block["left_before"],
                anchor=block["pin_after"] if final else block["pin_before"],
                check_ms=block["check_ms"] if final else None,
                examined=block["examined"]
                - int(not final and block["check_ms"] is not None),
            )
            self.frame = pack(meta, a, b)
            for viewer in self.viewers:
                viewer.set_frame(self.frame)

    async def run(self):
        tasks = []
        reason = "已释放显卡，可以重新开始。"
        try:
            await self.device.open(self.stopping)
            if not self.stopping.is_set():
                tasks = [
                    asyncio.create_task(fn())
                    for fn in (self.guard, self.playback, self.generate)
                ]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    reason = task.result() or reason
        except DeviceError as exc:
            reason = str(exc)
        except Exception as exc:
            print("session error", type(exc).__name__, flush=True)
            reason = "模型进程中断或超时，可以重新开始。"
        finally:
            self.update("stopping", "正在确认本次对照已退出")
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await self.device.close()
            except Exception as exc:
                print("cleanup error", type(exc).__name__, flush=True)
                self.device.blocked = True
                reason = "还无法确认显卡已释放，暂不能重新启用。"
            self.task = self.current = self.pending = self.frame = None
            self.load_at = self.deadline = self.config = None
            self.mem = self.busy = 0
            self.frames.clear()
            self.events.clear()
            self.commands.clear()
            for viewer in self.viewers:
                viewer.frame = None
            self.update("idle", reason)
