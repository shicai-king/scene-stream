"""Conditional reuse for exactly one freshly loaded local Scope process.

This is project middleware, not a Scope API. Runs on one ASGI event loop
in the supervised child. No filesystem state survives a process restart.
Only requests marked by an opted-in manager use the conditional protocol.
"""

from __future__ import annotations

import secrets


class CleanProcess:
    def __init__(self, app, *, generation: str):
        self.app = app
        self.generation = generation.encode("ascii")
        self.virgin = True
        self.ticket = None
        self.loaded = False

    def invalidate(self):
        self.virgin = False
        self.ticket = None
        self.loaded = False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            self.invalidate()
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        action = (scope["method"], scope["path"])
        prepare = headers.get(b"x-longlive-prepare")
        claim = headers.get(b"x-longlive-claim")
        inspect = headers.get(b"x-longlive-check")
        if inspect is not None:
            if (
                action != ("GET", "/api/v1/pipeline/status")
                or not self.loaded
                or self.ticket is None
                or not secrets.compare_digest(inspect, self.ticket)
            ):
                await send({"type": "http.response.start", "status": 409, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return

            async def confirm(message):
                if message["type"] == "http.response.start" and self.ticket == inspect:
                    message = dict(
                        message,
                        headers=[*message.get("headers", []), (b"x-longlive-verified", b"1")],
                    )
                await send(message)

            return await self.app(scope, receive, confirm)
        # Mutation happens before the first await. Competing offers cannot
        # both submit the same single-use ticket to the model.
        if claim is not None:
            allowed = (
                action == ("POST", "/api/v1/webrtc/offer")
                and self.loaded
                and self.ticket is not None
                and secrets.compare_digest(claim, self.ticket)
            )
            self.invalidate()
            if not allowed:
                await send({"type": "http.response.start", "status": 409, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        elif (
            action == ("POST", "/api/v1/pipeline/load")
            and self.virgin
            and prepare is not None
            and secrets.compare_digest(prepare, self.generation)
        ):
            self.virgin = False
            key = secrets.token_hex(24).encode("ascii")
            self.ticket = key

            async def respond(message):
                if (
                    message["type"] == "http.response.start"
                    and self.ticket == key
                    and 200 <= message["status"] < 300
                ):
                    self.loaded = True
                    message = dict(
                        message, headers=[*message.get("headers", []), (b"x-longlive-ticket", key)]
                    )
                await send(message)

            return await self.app(scope, receive, respond)
        elif action not in {("GET", "/health"), ("GET", "/api/v1/pipeline/status")}:
            # Any unaccounted operation revokes the handoff. Health checks
            # alone never mint or restore a ticket.
            self.invalidate()
        return await self.app(scope, receive, send)
