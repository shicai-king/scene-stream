"""A private browser surface for a single A/B experiment, served on a Unix socket."""

import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, Response
import uvicorn

from longlive.serving.device import Device
from longlive.serving.local import prepare_run, trusted
from longlive.consistency.assets import DEFAULT_CLIP
from longlive.consistency.policy import EXAMPLES
from demo.compare.session import Session, Viewer


PAGE = Path(__file__).with_name("index.html")


class ComparisonDevice(Device):
    worker_module = "demo.compare.worker"


def create_app(session):
    @asynccontextmanager
    async def lifespan(app):
        yield
        if session.task:
            session.stopping.set()
            await session.task

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/")
    async def page(request: Request):
        if not trusted(request.headers.get("host", "")):
            return Response(status_code=403)
        return FileResponse(
            PAGE,
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                    "img-src 'self' data: blob:; connect-src 'self' ws://127.0.0.1:* "
                    "ws://localhost:*; frame-ancestors 'none'; base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    @app.websocket("/pair")
    async def pair(ws: WebSocket):
        if not trusted(ws.headers.get("host", ""), ws.headers.get("origin", "")):
            await ws.close(code=1008)
            return
        if len(session.viewers) >= 4:
            await ws.close(code=1013)
            return
        await ws.accept()
        await ws.send_json({"kind": "catalog", "examples": EXAMPLES})
        viewer = Viewer()
        session.viewers.add(viewer)
        session.broadcast()
        if session.frame:
            viewer.set_frame(session.frame)

        async def receive():
            while True:
                try:
                    answer = await session.command(await ws.receive_json())
                except ValueError as exc:
                    answer = {"kind": "error", "message": str(exc)[:120]}
                viewer.controls.put_nowait(answer)
                viewer.wake.set()

        tasks = [asyncio.create_task(receive()), asyncio.create_task(viewer.send(ws))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            session.viewers.discard(viewer)
            session.broadcast()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--devices", required=True, type=int, nargs="+")
    parser.add_argument("--clip", type=Path, default=DEFAULT_CLIP)
    args = parser.parse_args()
    run_dir = prepare_run(args.devices, args.clip, web=PAGE)
    service = create_app(Session(ComparisonDevice(args.devices, run_dir, args.clip)))
    uvicorn.run(
        service,
        uds=str(run_dir / "stream.sock"),
        access_log=False,
        proxy_headers=False,
        ws_per_message_deflate=False,
        ws_max_size=8192,
        ws_max_queue=8,
        timeout_graceful_shutdown=12,
        log_level="warning",
    )
