"""Serve the standard LongLive rooms app on a private Unix socket."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Literal

import uvicorn
from pydantic import model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from longlive.rooms.app import create_app
from longlive.rooms.config import RoomConfig, Settings, WorkerConfig
from longlive.rooms.manager import RoomManager
from longlive.serving.pool import Pool, SharedDevice
from longlive.serving.worker import WIDTH, HEIGHT, RATE
from longlive.consistency.assets import DEFAULT_CLIP
from longlive.serving.local import prepare_run, trusted
from longlive.prompts import PROMPTS


class SharedSlot(WorkerConfig):
    """Explicit opt-in via a dedicated source factory, never a default Scope slot."""

    backend: Literal["shared"] = "shared"

    @model_validator(mode="after")
    def validate_backend(self):
        if self.endpoint or self.control_endpoint or self.reuse_clean_process:
            raise ValueError("a local slot cannot address an external worker")
        return self


class SharedSettings(Settings):
    workers: list[SharedSlot]


class SharedRooms(RoomManager):
    upstream_transport = "local-socketpair"

    def __init__(self, settings, pool):
        self.pool = pool
        super().__init__(settings, pool.factory)

    async def startup(self):
        await self.pool.start(self)
        try:
            await super().startup()
        except BaseException:
            await self.pool.close()
            raise

    async def shutdown(self):
        try:
            await super().shutdown()
        finally:
            await self.pool.close()


def demo_settings(run_dir: Path | None = None):
    return SharedSettings(
        workers=[
            SharedSlot(id=f"stream-{seed}", width=WIDTH, height=HEIGHT, seed=seed)
            for seed in (42, 43)
        ],
        rooms=[
            RoomConfig(
                id="reef",
                name="珊瑚礁里的小丑鱼",
                initial_prompt=PROMPTS[1],
                color="#0f9389",
            ),
            RoomConfig(
                id="forest",
                name="雪松林里的红狐",
                initial_prompt=PROMPTS[0],
                color="#d57d32",
            ),
        ],
        static_dir=str(Path.cwd() / "dist"),
        allowed_origins=[],
        prompt_interval_s=0.12,
        media_fps=RATE,
        jpeg_quality=90,
        max_viewers_per_room=8,
        room_store_path=str(run_dir / "rooms.json") if run_dir else None,
    )


def application(gpu, run_dir: Path, clip: Path):
    settings = demo_settings(run_dir)
    manager = SharedRooms(settings, Pool(SharedDevice([gpu], run_dir, clip)))
    app = create_app(settings, manager)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def local_only(request, call_next):
        if not trusted(request.headers.get("host", ""), request.headers.get("origin")):
            return Response(status_code=403)
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clip", type=Path, default=DEFAULT_CLIP)
    parser.add_argument("--gpu", type=int, required=True)
    args = parser.parse_args()
    run_dir = prepare_run([args.gpu], args.clip, web=Path("dist/index.html"))
    uvicorn.run(
        application(args.gpu, run_dir, args.clip),
        uds=str(run_dir / "stream.sock"),
        access_log=False,
        proxy_headers=False,
        ws_per_message_deflate=False,
    )
