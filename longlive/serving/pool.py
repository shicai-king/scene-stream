"""One owner, one bounded set of independent source queues, one GPU child."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import time

from longlive.inference.scheduling import Ready, choose
from longlive.serving.worker import WIDTH, HEIGHT, RATE, SLOTS
from longlive.serving.device import Device

MAX_BUFFER = 36
LOW_WATER = 20


class SharedDevice(Device):
    worker_module = "longlive.serving.worker"


class Source:
    def __init__(self, pool, session, seed, text):
        self.pool, self.session, self.seed, self.text = pool, session, seed, text
        self.done = asyncio.get_running_loop().create_future()
        self.first = asyncio.Event()
        self.queue = deque(maxlen=MAX_BUFFER)
        self.pos = self.sent = self.shot = self.generated = 0
        self.times = deque(maxlen=101)
        self.closing = False
        self.playback = None
        self.last_served = 0.0
        self.last_active = time.monotonic()
        self.events = dict(scans=0, corrections=0, openings=0)
        self.applied = None

    async def start(self, on_frame, on_error):
        if not self.pool.healthy:
            raise RuntimeError("model unavailable")
        self.on_error = on_error
        self.pool.bind(self)
        self.playback = asyncio.create_task(self._play(on_frame))
        await asyncio.wait_for(self.first.wait(), 45)
        if not self.sent:
            raise RuntimeError("missing initial frame")

    async def _play(self, on_frame):
        try:
            # Pre-roll protects rooms already playing when membership changes.
            while not self.closing and len(self.queue) < 21:
                await asyncio.sleep(0.01)
            due = time.monotonic()
            while not self.closing:
                await asyncio.sleep(max(0.0, due - time.monotonic()))
                if not self.queue:
                    await asyncio.sleep(0.004)
                    continue
                frame, info = self.queue.popleft()
                now = time.monotonic()
                due = max(due + 1 / RATE, now + 0.8 / RATE)
                self.times.append(now)
                self.sent += 1
                rate = (len(self.times) - 1) / max(0.00001, now - self.times[0])
                await on_frame(
                    frame,
                    dict(
                        source_frames=self.sent,
                        source_fps=round(rate, 2),
                        width=WIDTH,
                        height=HEIGHT,
                        **info,
                    ),
                )
                self.first.set()
                if len(self.queue) <= LOW_WATER:
                    self.pool.wake.set()
        except Exception as exc:
            if not self.closing:
                await self.on_error(type(exc).__name__)

    async def send_prompt(self, text):
        if self.closing or not self.pool.healthy:
            raise RuntimeError("retired slot")
        # One latest input in the upstream source. The hub is the only sender.
        self.text = text
        self.last_active = time.monotonic()
        self.pool.wake.set()

    async def stop(self):
        self.closing = True
        self.pool.wake.set()
        if self.playback:
            self.playback.cancel()
            await asyncio.gather(self.playback, return_exceptions=True)
        self.queue.clear()
        if self.pool.members.get(self.session) is not self:
            return self.done.result() if self.done.done() else not self.playback
        return await asyncio.wait_for(asyncio.shield(self.done), 30)

    def snapshot(self, now, watched):
        if watched:
            self.last_active = now
        # An unattended room keeps broadcasting. Refresh the shot after one
        # minute off screen, with its latest prompt. Never restart on leave.
        fresh = (self.pos >= 303 and now - self.last_active >= 60) or self.pos >= 65529
        return dict(
            id=self.session,
            seed=self.seed,
            pos=0 if fresh else self.pos,
            text=self.text,
            fresh=fresh,
        )

    def commit(self, row, frames, info):
        if self.closing:
            return
        if self.pos != row["pos"] and not row["fresh"]:
            raise RuntimeError("stale model result")
        if len(frames) + len(self.queue) > MAX_BUFFER:
            raise RuntimeError("buffer limit")
        self.pos = row["pos"] + 3
        self.generated += len(frames)
        self.last_served = time.monotonic()
        self.applied = row["text"]
        if row["fresh"]:
            self.shot += 1
            self.last_active = self.last_served
        self.events["scans"] += info["evaluations"]
        self.events["corrections"] += int(info["corrected"])
        self.events["openings"] += int(bool(info.get("applied")))
        meta = dict(**self.events, shot=self.shot)
        self.queue.extend((frame, meta) for frame in frames)


class Pool:
    def __init__(self, device):
        self.device = device
        self.serial = 0
        self.members = {}
        self.wake = asyncio.Event()
        self.healthy = False
        self.task = None
        self.manager = None
        self.last_sample = self.last_log = 0.0
        self.recent = deque(maxlen=100)

    def factory(self, config, settings, prompt):
        self.serial += 1
        return Source(self, self.serial, config.seed, prompt)

    def bind(self, source):
        if len(self.members) >= SLOTS or source.session in self.members:
            raise RuntimeError("slot collision")
        self.members[source.session] = source
        self.wake.set()

    async def start(self, manager):
        self.manager = manager
        await self.device.open(asyncio.Event())
        try:
            async with asyncio.timeout(300):
                pending = asyncio.create_task(self.read("ready"))
                try:
                    while not pending.done():
                        self.device.sample()
                        await asyncio.wait([pending], timeout=0.5)
                    await pending
                finally:
                    if not pending.done():
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
        except BaseException:
            await self.device.close()
            raise
        self.healthy = True
        self.task = asyncio.create_task(self.pump())

    async def close(self):
        self.healthy = False
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.device.close()

    async def read(self, expected):
        raw = await self.device.reader.readline()
        if not raw:
            raise RuntimeError("model channel closed")
        data = json.loads(raw)
        if data["kind"] != expected:
            if data["kind"] == "failure":
                print("child error", data.get("error"), data.get("stack"), flush=True)
            raise RuntimeError("model response mismatch")
        return data

    async def request(self, expected, **kw):
        self.device.writer.write(json.dumps(kw).encode() + b"\n")
        await self.device.writer.drain()
        return await self.read(expected)

    async def pump(self):
        try:
            while self.healthy:
                self.wake.clear()
                async with asyncio.timeout(30):
                    more = await self.tick()
                if not more:
                    try:
                        await asyncio.wait_for(self.wake.wait(), timeout=0.5)
                    except TimeoutError:
                        pass
        except Exception as exc:
            self.healthy = False
            print("pool failure", type(exc).__name__, flush=True)
            for source in list(self.members.values()):
                if not source.done.done():
                    source.done.set_result(False)
                source.first.set()
                if not source.closing:
                    await source.on_error("model channel unavailable")
            await self.device.close()

    async def tick(self):
        now = time.monotonic()
        if now - self.last_sample >= 0.5:
            self.gib, self.busy = self.device.sample()
            self.last_sample = now
        for i, s in list(self.members.items()):
            if not s.closing:
                continue
            reply = await self.request("released", op="release", id=i)
            if reply.get("id") != i or self.members.get(i) is not s:
                raise RuntimeError("unexpected cleanup")
            del self.members[i]
            s.done.set_result(True)
            return True
        ready = list(self.members.values())
        if not ready or min(len(s.queue) for s in ready) > LOW_WATER:
            return False
        watching = {r.source for r in self.manager.rooms.values() if r.viewers}
        rows = {s.session: s.snapshot(now, s in watching) for s in ready}
        tasks = [
            Ready(
                s.session,
                (WIDTH, HEIGHT),
                rows[s.session]["pos"],
                now + len(s.queue) / RATE,
                s.applied != s.text,
                s.last_served,
            )
            for s in ready
            if len(s.queue) <= MAX_BUFFER - 12
        ]
        chosen = choose(
            tasks,
            now,
            lambda batch: 0.105 + 0.13 * len(batch),
            maximum=SLOTS,
            lookahead=True,
        )
        inputs = [rows[i] for i in chosen.sessions]
        group = [self.members[i] for i in chosen.sessions]
        minimum = min(len(s.queue) for s in ready)
        response = await self.request("video", op="step", rows=inputs, minimum=minimum)
        if {int(i) for i in response["sizes"]} != set(chosen.sessions):
            raise RuntimeError("unknown returned stream")
        for name, sizes in response["sizes"].items():
            i = int(name)
            if len(sizes) != (12 if rows[i]["pos"] else 9):
                raise RuntimeError("invalid output duration")
            frames = []
            for length in sizes:
                if not 0 < length <= 2**20:
                    raise RuntimeError("invalid image length")
                frames.append(await self.device.reader.readexactly(length))
            source = self.members.get(i)
            if source is None or source not in group:
                raise RuntimeError("retired session")
            source.commit(rows[i], frames, response["decisions"][name])
        self.recent.append((len(group), response["total_ms"], minimum))
        if now - self.last_log >= 10:
            print(
                "room_sample",
                json.dumps(
                    dict(
                        device=self.device.index,
                        gib=self.gib,
                        gpu=self.busy,
                        t=round(now, 3),
                        rows=[
                            dict(
                                id=s.session,
                                sent=s.sent,
                                made=s.generated,
                                shot=s.shot,
                                buffer=len(s.queue),
                                **s.events,
                            )
                            for s in ready
                        ],
                        blocks=list(self.recent),
                    )
                ),
                flush=True,
            )
            self.recent.clear()
            self.last_log = now
        return True
