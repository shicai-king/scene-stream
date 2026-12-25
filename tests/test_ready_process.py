"""ASGI and manager-side tests only. No performance claims from these fakes."""

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from deploy.handoff import CleanProcess
from longlive.rooms.config import Settings, WorkerConfig
from longlive.rooms.media import ScopeSource


def worker(**changes):
    return WorkerConfig(
        **dict(
            dict(
                id="one",
                backend="scope",
                endpoint="http://w",
                control_endpoint="http://control",
                reuse_clean_process=True,
            ),
            **changes,
        )
    )


def test_only_dedicated_managed_instances_support_handoff():
    assert not WorkerConfig(id="default").reuse_clean_process
    for values in [dict(backend="mock"), dict(launch_mode="external")]:
        with pytest.raises(ValidationError):
            worker(**values)
    for values in [dict(control_endpoint="http://two"), dict(endpoint="http://two")]:
        with pytest.raises(ValidationError):
            Settings(workers=[worker(), worker(id="two", **values)])


def child():
    app = FastAPI()
    calls = []

    async def load():
        calls.append("load")
        return {}

    async def status():
        return {"pipeline_id": "longlive", "status": "loaded", "load_params": {"width": 384}}

    async def offer():
        calls.append("offer")
        await asyncio.sleep(0.01)
        return {"sessionId": "session", "type": "answer", "sdp": "v=0\r\n"}

    app.add_api_route("/api/v1/pipeline/load", load, methods=["POST"])
    app.add_api_route("/api/v1/pipeline/status", status)
    app.add_api_route("/api/v1/webrtc/offer", offer, methods=["POST"])
    guard = CleanProcess(app, generation="new")
    return guard, calls


def client(guard):
    return httpx.AsyncClient(transport=httpx.ASGITransport(guard), base_url="http://w")


async def prepare(http):
    response = await http.post("/api/v1/pipeline/load", headers={"x-longlive-prepare": "new"})
    return response.headers["x-longlive-ticket"]


async def test_only_one_simultaneous_offer_reaches_model():
    guard, calls = child()
    async with client(guard) as http:
        token = await prepare(http)
        confirm = await http.get("/api/v1/pipeline/status", headers={"x-longlive-check": token})
        assert confirm.headers["x-longlive-verified"] == "1"
        results = await asyncio.gather(
            *(
                http.post("/api/v1/webrtc/offer", headers={"x-longlive-claim": token})
                for _ in range(2)
            )
        )
        assert sorted(r.status_code for r in results) == [200, 409]
        assert calls == ["load", "offer"]


@pytest.mark.parametrize("interference", ["other_offer", "load", "other", "websocket"])
async def test_unaccounted_access_revokes_unused_child(interference):
    guard, calls = child()
    async with client(guard) as http:
        token = await prepare(http)
        if interference == "websocket":
            guard.app = AsyncMock()
            await guard({"type": "websocket"}, None, None)
        else:
            url = {
                "other_offer": "/api/v1/webrtc/offer",
                "load": "/api/v1/pipeline/load",
                "other": "/unknown",
            }[interference]
            await http.post(url)
        previous = list(calls)
        response = await http.post("/api/v1/webrtc/offer", headers={"x-longlive-claim": token})
        assert response.status_code == 409 and previous == calls


async def test_old_workers_and_external_processes_cannot_mint_proof():
    guard, _ = child()
    async with client(guard) as http:
        for header in [{}, {"x-longlive-prepare": "wrong"}, {"x-longlive-prepare": "new"}]:
            response = await http.post("/api/v1/pipeline/load", headers=header)
            assert response.is_success and "x-longlive-ticket" not in response.headers


async def prepared_pair(monkeypatch):
    guard, calls = child()
    config = worker(width=384, height=224)
    settings = Settings(workers=[config])
    old = ScopeSource(config, settings, "fish")
    new = ScopeSource(config, settings, "boat")
    for src in (old, new):
        await src.http.aclose()
        src.http = client(guard)
    # Only the supervisor transport is replaced here. Loading, checking
    # and consuming proof use the actual middleware and source code.
    control = {"generation": "new", "resets": 0}

    def route(request):
        if request.url.path == "/control/reset":
            control["resets"] += 1
            return httpx.Response(
                200, json={"generation": control["generation"], "process_replaced": True}
            )
        assert request.url.path == "/healthz"
        return httpx.Response(200, json={"generation": control["generation"], "status": "running"})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(route), **kw)
    )
    assert await old.stop()
    assert old.ready_process is not None and control["resets"] == 1 and calls == ["load"]
    new.ready_process = old.ready_process
    return new, control, calls, guard


async def test_start_skips_only_the_second_load_and_uses_fresh_offer(monkeypatch):
    new, control, calls, _ = await prepared_pair(monkeypatch)
    await new.pc.close()
    new.pc = SimpleNamespace(
        createOffer=AsyncMock(),
        setLocalDescription=AsyncMock(),
        localDescription=SimpleNamespace(type="offer", sdp="current"),
        setRemoteDescription=AsyncMock(),
    )
    new.channel_open.set()
    new.first_frame.set()
    try:
        await new.start(AsyncMock(), AsyncMock())
        assert new.ready_process is None and new.upstream_id == "session"
        assert control["resets"] == 1 and calls == ["load", "offer"]
        assert not new.ownership_uncertain
        assert not await new._claim_headers()
    finally:
        await new.http.aclose()


@pytest.mark.parametrize("failure", ["expired", "changed_settings", "replaced", "used"])
async def test_expiry_and_ambiguous_ownership(monkeypatch, failure):
    new, control, calls, guard = await prepared_pair(monkeypatch)
    if failure == "expired":
        new.ready_process = replace(new.ready_process, prepared_at=time.monotonic() - 121)
    if failure == "changed_settings":
        new.config.width = 512
    if failure == "replaced":
        control["generation"] = "other"
    if failure == "used":
        guard.invalidate()
    if failure in ("used", "replaced"):
        with pytest.raises((RuntimeError, httpx.HTTPStatusError)):
            await new._claim_headers()
        assert new.ownership_uncertain
        assert not await new.stop()
    else:
        assert not await new._claim_headers()
        assert not new.ownership_uncertain
        await new.pc.close()
        await new.http.aclose()
    assert new.ready_process is None and calls == ["load"] and control["resets"] == 1
