"""A bounded closed-loop replay. No network listener or default service changes.

Every session has an actual paced, local JPEG receiver via socketpair.
A replacement is a new session. Report where time was spent and which
prompt revisions reached the receiver, not visual/semantic acceptance.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
from dataclasses import asdict, dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import struct
import time

from PIL import Image

from longlive.scheduling import Ready, choose
from scripts.stream_lab.requests_lab import Request

now = time.monotonic
HEADER = struct.Struct("!IIII")
FPS = 20
PERIOD = 1 / FPS


def compress(rgb):
    result = []
    for frame in rgb:
        dst = io.BytesIO()
        Image.fromarray(frame).save(dst, format="JPEG", quality=90)
        result.append(dst.getvalue())
    return result


def native_jpeg(rgb):
    """Same RGB input and JPEG quality, a native CPU encode per frame.

    This backend is provided by the pinned model runtime. Copy the small
    read-only NumPy block once to avoid writable aliases to shared data.
    """
    import torch
    from torchvision.io import encode_jpeg

    frames = torch.from_numpy(rgb.copy()).permute(0, 3, 1, 2)
    return [encode_jpeg(frame, quality=90).numpy().tobytes() for frame in frames]


@dataclass
class Live:
    session: int
    seat: int
    prompt: int
    seed: int
    opened: float = field(default_factory=now)
    revision: int = 0
    adopted: int = -1
    prefetched: int = -1
    position: int = 0
    last: float = 0.0
    sent: int = 0
    next_frame: float = 0.0
    retired: bool = False
    in_flight: int = 0
    frames: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(36))
    warm: asyncio.Event = field(default_factory=asyncio.Event)
    first: asyncio.Event = field(default_factory=asyncio.Event)
    tasks: list = field(default_factory=list)
    receipts: list = field(default_factory=list)
    depths: list = field(default_factory=list)  # bounded by this replay's 180-second cap

    def request(self):
        return Request(self.session, self.seed, self.prompt, self.position, self.revision)

    def deadline(self):
        if not self.sent:
            return self.opened + 2.0
        return self.next_frame + PERIOD * (self.frames.qsize() + self.in_flight)


class Replay:
    def __init__(self, args, worker):
        self.args = args
        self.worker = worker
        self.rooms = {}
        self.history = []
        self.events = []
        self.prices = {}
        self.wake = asyncio.Event()
        self.packing = set()
        self.failures = []
        self.start = None
        self.stop = False
        self.total = 0
        self.examples = {}
        self.sample_at = 0

    async def gpu(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.worker, fn, *args)

    def encode(self, rgb):
        return (native_jpeg if getattr(self.args, "native_jpeg", False) else compress)(rgb)

    def event(self, kind, **values):
        self.events.append(dict(event=kind, t=now(), **values))

    def watch(self, task):
        def done(f):
            if not f.cancelled() and f.exception():
                self.failures.append(f.exception())
                self.wake.set()

        task.add_done_callback(done)
        return task

    async def receive(self, r, reader):
        count = 0
        while True:
            try:
                hdr = await reader.readexactly(HEADER.size)
            except asyncio.IncompleteReadError as e:
                if e.partial or not r.retired:
                    raise
                return
            size, ident, seq, revision = HEADER.unpack(hdr)
            assert ident == r.session and seq == count + 1 and 0 < size <= 2**20
            data = await reader.readexactly(size)
            at = now()
            assert data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"
            if not count:
                with Image.open(io.BytesIO(data)) as first:
                    first.load()
                    assert first.size == (self.args.width, self.args.height)
                r.first.set()
            count += 1
            r.receipts.append((at, revision, size))
            if (
                getattr(self.args, "sample", False)
                and r.seat == 1
                and self.start is not None
                and revision in (0, 1)
            ):
                # Bounded subset of a built-in public teaching scene. Retain
                # the original JPEG bytes, without disk writes during timing.
                if not revision:
                    offset = -1
                else:
                    if not self.sample_at:
                        self.sample_at = count
                    offset = count - self.sample_at
                if offset in (-1, 0, 6, 12, 24, 36, 48, 60, 72, 96, 120):
                    self.examples[offset] = (count, at, data)

    async def send(self, r, writer):
        await r.warm.wait()
        r.next_frame = now()
        try:
            while not r.retired:
                await asyncio.sleep(max(0, r.next_frame - now()))
                revision, body = await r.frames.get()
                if r.retired:
                    return
                at = now()
                r.depths.append((at, r.frames.qsize()))
                r.next_frame = max(r.next_frame, at - 0.015) + PERIOD
                r.sent += 1
                writer.write(HEADER.pack(len(body), r.session, r.sent, revision) + body)
                await asyncio.wait_for(writer.drain(), 1)
                self.wake.set()
        finally:
            writer.close()

    async def attach(self, seat, prompt):
        self.total += 1
        r = Live(self.total, seat, prompt, 42 + seat)
        assert seat not in self.rooms
        a, b = socket.socketpair()
        _, r.tx = await asyncio.open_connection(sock=a)
        reader, r.rx = await asyncio.open_connection(sock=b)
        r.tasks = [
            self.watch(asyncio.create_task(self.send(r, r.tx))),
            self.watch(asyncio.create_task(self.receive(r, reader))),
        ]
        self.rooms[seat] = r
        self.history.append(r)
        self.event("open", session=r.session, seat=seat, prompt=prompt)
        self.wake.set()
        return r

    async def detach(self, r):
        assert r is self.rooms[r.seat]
        r.retired = True
        r.closed = now()
        r.tasks[0].cancel()
        await asyncio.gather(r.tasks[0], return_exceptions=True)
        r.tx.close()
        await asyncio.wait_for(r.tasks[1], 2)
        r.rx.close()
        await asyncio.gather(r.tx.wait_closed(), r.rx.wait_closed(), return_exceptions=True)
        if self.packing:
            await asyncio.gather(*list(self.packing))
        cleaned = await self.gpu(self.engine.reset, r.session)
        if r.position and not cleaned:
            raise RuntimeError("missing occupied slot during cleanup")
        del self.rooms[r.seat]
        self.event("retire", session=r.session, ms=(now() - r.closed) * 1e3, cleaned=cleaned)

    def valid(self, r):
        return not r.retired and self.rooms.get(r.seat) is r

    def update(self, seat, prompt):
        r = self.rooms[seat]
        assert self.valid(r)
        r.revision += 1
        r.prompt = prompt
        self.event("change", session=r.session, revision=r.revision, prompt=prompt)
        self.wake.set()

    def predict(self, rows):
        n = len(rows)
        steady = self.prices.get(n, 0.075 + 0.070 * n)
        if rows[0].position == 0:
            return steady * 2.2
        changes = sum(r.changed for r in rows)
        return steady + (0.075 + 0.055 * changes if changes else 0.0)

    def select(self):
        candidates = [
            r
            for r in self.rooms.values()
            if self.valid(r)
            and r.frames.qsize() + r.in_flight
            <= (24 if self.args.policy == "steady" else min(24, self.args.lead + 3))
        ]
        # A paced send can wake this loop one event before its peers.
        # Let already ready partners join without waiting or overflowing.
        if not any(r.frames.qsize() + r.in_flight <= self.args.lead for r in candidates):
            return []
        # Cohort baseline retains the old age groups. Do not make newly
        # arrived rooms read a preceding room's K/V or position.
        oldest = min(candidates, key=lambda r: (r.deadline(), r.last, r.session))
        if self.args.policy == "serial":
            return [oldest]
        if self.args.policy == "cohort":
            return [r for r in candidates if r.position == oldest.position]
        if self.args.policy == "steady" and oldest.position == 0:
            return [r for r in candidates if r.position == 0]
        offers = [
            Ready(
                r.session,
                (self.args.width, self.args.height),
                r.position,
                r.deadline(),
                r.adopted != r.revision,
                r.last,
            )
            for r in candidates
        ]
        plan = choose(
            offers,
            now(),
            self.predict,
            maximum=self.args.rooms,
            reserve=0.01,
            lookahead=self.args.policy in ("forecast", "steady"),
            split_threshold=PERIOD if self.args.policy == "steady" else None,
        )
        by_key = {r.session: r for r in candidates}
        return [by_key[s] for s in plan.sessions]

    async def publish(self, selected, reqs, frames, block):
        t = now()
        jobs = [asyncio.to_thread(self.encode, frames[r.session]) for r in selected]
        encoded = await asyncio.gather(*jobs)
        block["jpeg_ms"] = (now() - t) * 1000
        for r, req, chunk in zip(selected, reqs, encoded, strict=True):
            r.in_flight -= len(chunk)
            if not self.valid(r):
                self.event("discard", session=r.session, n=len(chunk))
                continue
            assert r.frames.qsize() + len(chunk) <= r.frames.maxsize
            for jpeg in chunk:
                r.frames.put_nowait((req.revision, jpeg))
            r.depths.append((now(), r.frames.qsize()))
            if r.frames.qsize() >= self.args.lead:
                r.warm.set()
            if req.position == 0:
                self.event(
                    "first_block", session=r.session, sha=hashlib.sha256(chunk[0]).hexdigest()
                )
        self.wake.set()

    async def prefetch(self):
        if not self.args.prefetch:
            return False
        selected = [
            r
            for r in self.rooms.values()
            if self.valid(r) and r.position and r.revision > max(r.adopted, r.prefetched)
        ]
        if not selected:
            return False
        requests = [r.request() for r in selected]
        for r in selected:
            r.prefetched = r.revision
        start = now()
        n = await self.gpu(self.engine.prefetch, requests)
        self.event("prefetch", n=n, ms=(now() - start) * 1000)
        return True

    async def dispatch(self):
        while not self.stop:
            if self.failures:
                raise self.failures[0]
            selected = self.select()
            if not selected:
                if await self.prefetch():
                    continue
                self.wake.clear()
                await self.wake.wait()
                continue
            reqs = [r.request() for r in selected]
            start = now()
            queues = [r.frames.qsize() + r.in_flight for r in selected]
            changes = sum(r.revision != r.adopted for r in selected)
            frames, times, swaps = await self.gpu(self.engine.generate, reqs)
            end = now()
            block = dict(
                event="batch",
                t=start,
                ms=(end - start) * 1000,
                stages=times,
                swaps=swaps,
                rooms=[asdict(x) for x in reqs],
                changes=changes,
                queues=queues,
            )
            self.events.append(block)
            for r, req in zip(selected, reqs, strict=True):
                if not self.valid(r):
                    continue
                r.position += 3
                r.last = end
                r.adopted = req.revision
            live = [(r, req) for r, req in zip(selected, reqs, strict=True) if self.valid(r)]
            if not live:
                continue
            for r, _ in live:
                r.in_flight += len(frames[r.session])
            # At most one group on the CPU and one in generation. Drain
            # the preceding job before submitting another to preserve order.
            if self.packing:
                await asyncio.gather(*tuple(self.packing))
            task = self.watch(asyncio.create_task(self.publish(*zip(*live), frames, block)))
            self.packing.add(task)
            task.add_done_callback(self.packing.discard)
            await self.prefetch()
            if not self.args.overlap:
                await task
            if not changes and min(x.position for x in reqs) >= 12:
                n = len(reqs)
                val = end - start if self.args.overlap else now() - start
                self.prices[n] = 0.8 * self.prices.get(n, val) + 0.2 * val

    async def until(self, offset):
        deadline = self.start + offset
        while now() < deadline:
            if self.failures:
                raise self.failures[0]
            await asyncio.sleep(min(0.25, deadline - now()))

    async def calibrate(self, sizes):
        """Prime common batch shapes with disposable streams, before the test clock."""
        for count in sorted(sizes, reverse=True):
            started = now()
            trials = []
            for i in range(7):
                reqs = [Request(-j - 1, 5000 + j, (j + 1) % 6, i * 3) for j in range(count)]
                at = now()
                rgb, _, _ = await self.gpu(self.engine.generate, reqs)
                if i >= 4:
                    if not self.args.overlap:
                        await asyncio.gather(
                            *[asyncio.to_thread(self.encode, v) for v in rgb.values()]
                        )
                    trials.append(now() - at)
                del rgb
            for j in range(count):
                assert await self.gpu(self.engine.reset, -j - 1)
            self.prices[count] = sorted(trials)[1]
            self.event("prime", n=count, elapsed=now() - started, price=self.prices[count])
            print(
                "primed", count, round(now() - started, 3), round(self.prices[count], 3), flush=True
            )

    async def loop(self):
        from engine import Engine
        from scope_model import stats

        a = self.args
        before = now()
        sizes = {1, a.rooms, max(a.rooms - 1, 1)} if a.policy != "serial" else {1}
        # Each recorded GPU batch shape keeps private scratch allocations.
        # A smaller pool can opt out or retain only the full-sized graph.
        graphs = {"common": sizes, "full": {a.rooms}, "off": set()}[a.graphs]
        self.engine = await self.gpu(
            lambda: Engine(
                a.rooms,
                a.width,
                a.height,
                graph_sizes=graphs,
                joint=not a.split_decode,
                fused=a.fused,
                packed=a.packed,
                normalize=a.normalize,
                release_text=a.release_text,
            )
        )
        self.event("loaded", elapsed=now() - before)
        start_seats = list(range(a.rooms))
        try:
            if a.expandable:
                from scripts.stream_lab.allocator_check import settings

                actual = await self.gpu(settings)
                self.event("allocator", **actual)
                print("allocator", json.dumps(actual), flush=True)
                if not actual["expandable_segments"]:
                    raise RuntimeError("CUDA allocator did not enable expandable segments")
            if a.prime:
                await self.calibrate(sizes)
            # Open all initial seats before scheduling the first group.
            for seat in start_seats:
                await self.attach(seat, seat % 6)
            dispatch = self.watch(asyncio.create_task(self.dispatch()))
            for _ in range(600):
                if self.failures:
                    raise self.failures[0]
                if all(r.first.is_set() for r in self.history) and all(
                    r.position >= 15 for r in self.history
                ):
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("startup timed out")
            self.start = now()
            self.event("start", config=vars(a))
            print("playing", a, self.start, flush=True)
            for tick in range(1, 18):
                await self.until(a.seconds * tick / 18)
                if tick in (5, 12) and a.rooms > 1 and not a.fixed:
                    seat = a.rooms - 1
                    await self.detach(self.rooms[seat])
                    await self.attach(seat, 4 if tick == 12 else 2)
                elif tick in (2, 7, 10, 15):
                    # simultaneous switch in all rooms except the last
                    for seat in range(max(1, a.rooms - 1)):
                        self.update(
                            seat, 7 + seat % 3 if self.rooms[seat].prompt == seat % 6 else seat % 6
                        )
                elif tick in (4, 9, 14, 17):
                    self.update(0, 7 if self.rooms[0].prompt == 0 else 0)
                if tick % 3 == 0:
                    print(
                        "elapsed",
                        round(now() - self.start, 2),
                        "sent",
                        [r.sent for r in self.rooms.values()],
                        flush=True,
                    )
            await self.until(a.seconds)
            self.event("finish", planned=self.start + a.seconds)
        finally:
            self.stop = True
            self.wake.set()
            if "dispatch" in locals():
                await asyncio.gather(dispatch, return_exceptions=True)
            try:
                for r in list(self.rooms.values()):
                    await self.detach(r)
            finally:
                await self.gpu(self.engine.close)
        if self.failures:
            raise self.failures[0]
        self.event(
            "end",
            memory=await self.gpu(stats),
            consumed=self.engine.consumed,
            early_releases=self.engine.early_releases,
            discarded=self.engine.discarded,
        )
        out = Path(os.environ["BENCH_DIR"]) / (os.environ["BENCH_LABEL"] + ".json")
        result = dict(
            events=self.events,
            rooms=[
                dict(
                    session=r.session,
                    seat=r.seat,
                    opened=r.opened,
                    closed=r.closed,
                    receipts=r.receipts,
                    depths=r.depths,
                )
                for r in self.history
            ],
        )
        samples = []
        if self.examples:
            directory = out.with_suffix(".examples")
            directory.mkdir(exist_ok=False)
            for offset, (seq, at, data) in sorted(self.examples.items()):
                (directory / (str(offset) + ".jpg")).write_bytes(data)
                samples.append(
                    dict(offset=offset, seq=seq, time=at, sha256=hashlib.sha256(data).hexdigest())
                )
        result["samples"] = samples
        with out.open("x") as f:
            json.dump(result, f, separators=(",", ":"))
        print("finished", len(self.events), flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--rooms", type=int, choices=range(1, 9), required=True)
    p.add_argument("--seconds", type=int, default=180, choices=range(15, 181))
    p.add_argument(
        "--policy", choices=["cohort", "serial", "dynamic", "forecast", "steady"], default="dynamic"
    )
    p.add_argument("--width", type=int, default=384)
    p.add_argument("--height", type=int, default=224)
    p.add_argument("--lead", type=int, choices=range(9, 25), default=18)
    p.add_argument("--prime", action="store_true")
    p.add_argument("--fused", action="store_true")
    p.add_argument("--packed", action="store_true")
    p.add_argument("--normalize", action="store_true")
    p.add_argument("--release-text", action="store_true")
    p.add_argument("--expandable", action="store_true")
    p.add_argument("--prefetch", action="store_true")
    p.add_argument("--overlap", action="store_true")
    p.add_argument("--native-jpeg", action="store_true")
    p.add_argument("--sample", action="store_true")
    p.add_argument("--fixed", action="store_true")
    p.add_argument("--split-decode", action="store_true")
    p.add_argument("--graphs", choices=("common", "full", "off"), default="common")
    args = p.parse_args()
    if args.sample and args.rooms < 3:
        p.error("the sampling scene needs a persistent second room")
    if args.normalize and not args.fused:
        p.error("--normalize requires --fused")
    assert (args.width, args.height) in ((384, 224), (352, 192))
    if args.expandable:
        from scripts.stream_lab.allocator_check import enable_expansion

        enable_expansion()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as worker:
        asyncio.run(Replay(args, worker).loop())


if __name__ == "__main__":
    main()
