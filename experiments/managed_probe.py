"""Single-process check of the opt-in offer with the actual Scope model.

Only the supervisor identity is a local fixture. No reset RPC, HTTP port,
DMX, external services, default workers, persistent state or user content.
Use a brand new guarded process, never an existing deployment.
"""

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import uuid

import aioice.ice
import httpx
from PIL import Image

from longlive.rooms import media
from longlive.rooms.config import Settings, WorkerConfig

now = time.monotonic


async def main():
    # Restrict both peer transports to this process's host. Route HTTP
    # requests directly through the pinned app's ASGI interface.
    aioice.ice.get_host_addresses = lambda *args, **kw: ["127.0.0.1"]
    identity = uuid.uuid4().hex
    os.environ["LONGLIVE_CHILD_GENERATION"] = identity
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
    import scope_bootstrap
    from scope.server import app as server
    from scope.server.pipeline_manager import PipelineManager
    from scope.server.webrtc import WebRTCManager
    from scope.server.tempo_sync import TempoSync
    from scope.server.livepeer import LivepeerConnection
    from longlive.inference.scope_model import constrain
    from longlive.prompts import PROMPTS

    constrain()
    assert scope_bootstrap.app is server.app
    server.pipeline_manager = PipelineManager()
    server.webrtc_manager = WebRTCManager()
    server.tempo_sync = TempoSync()
    server.livepeer = LivepeerConnection()
    config = WorkerConfig(
        id="local",
        backend="scope",
        launch_mode="managed",
        endpoint="http://local.invalid",
        control_endpoint="http://owner.invalid",
        width=384,
        height=224,
        seed=43,
        reuse_clean_process=True,
    )
    settings = Settings(workers=[config], first_frame_timeout_s=55, pipeline_ready_timeout_s=120)
    old = media.ScopeSource(config, settings, PROMPTS[1])
    new = media.ScopeSource(config, settings, PROMPTS[1])

    def owner(request):
        assert request.method == "GET" and request.url.path == "/healthz"
        return httpx.Response(200, json={"status": "running", "generation": identity})

    original = media.httpx
    controls = SimpleNamespace(
        AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(owner), **kw),
        HTTPError=httpx.HTTPError,
    )
    calls = []

    async def track(request):
        if request.method == "POST":
            calls.append((request.url.path, "x-longlive-claim" in request.headers))

    for instance in (old, new):
        await instance.http.aclose()
        instance.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app),
            base_url=config.endpoint,
            event_hooks={"request": [track]},
        )
    receipts = []
    errors = []

    async def on_frame(jpeg, meta):
        if not receipts:
            with Image.open(io.BytesIO(jpeg)) as first:
                first.load()
                assert first.size == (384, 224)
        receipts.append(now())

    async def on_error(error):
        errors.append(error)
        print("media error", str(error)[:250], flush=True)

    try:
        old.generation = identity
        start = now()
        await old.load_pipeline(prepare=True)
        ready = now()
        assert old.ready_process, "no ticket from the managed worker"
        print("prepared", ready - start, flush=True)
        new.ready_process, old.ready_process = old.ready_process, None
        media.httpx = controls
        offered = now()
        await new.start(on_frame, on_error)
        assert new.ready_process is None and new.upstream_id
        assert calls == [("/api/v1/pipeline/load", False), ("/api/v1/webrtc/offer", True)]
        print("first", receipts[0] - offered, flush=True)
        await asyncio.sleep(1)
        begin = now()
        await asyncio.sleep(30)
        arrivals = [t for t in receipts if begin <= t < begin + 30]
        assert len(arrivals) > 1 and not errors
        report = dict(
            load_s=ready - start,
            offer_to_jpeg_s=receipts[0] - offered,
            seconds=30,
            received=len(arrivals),
            fps=len(arrivals) / 30,
            gap_ms=1000 * max(b - a for a, b in zip([begin] + arrivals, arrivals + [begin + 30])),
            posts=calls,
            supervisor="local identity fixture",
        )
        print("managed", json.dumps(report), flush=True)
    finally:
        media.httpx = original
        await old.close_peer()
        await new.close_peer()
        if new.upstream_id:
            await new.http.delete("/api/v1/webrtc/offer/" + new.upstream_id)
        await old.http.aclose()
        await new.http.aclose()
        await server.webrtc_manager.stop()


if __name__ == "__main__":
    asyncio.run(main())
