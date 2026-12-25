"""Durable directory of user-created rooms.

Only directory entries and bounded create retries survive a restart. The
initial prompt is part of the entry. Later prompts and video stay in memory.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import os
from pathlib import Path
import tempfile

from .config import RoomConfig
from .schemas import CreateRoom

STORE_VERSION = 1
MAX_CREATE_KEYS = 4096


class RoomStore:
    def __init__(self, path: str | None, log=None):
        self.path = Path(path) if path else None
        self.log = log
        self.warning: str | None = None
        self._unsupported_version = False

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def load(self) -> tuple[list[RoomConfig], OrderedDict]:
        """Return valid saved rooms and create-key mappings.

        A missing file is normal. A corrupt or unreadable file is reported and
        treated as empty so a bad store cannot stop the room service.
        """
        if self.path is None:
            return [], OrderedDict()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], OrderedDict()
        except (OSError, ValueError) as exc:
            self._warn(f"房间目录读取失败，已按空目录启动：{type(exc).__name__}: {exc}")
            return [], OrderedDict()
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != STORE_VERSION:
            # Never overwrite a newer service's directory with our empty view.
            self._unsupported_version = True
            self._warn("房间目录版本或格式不支持，已按空目录启动")
            return [], OrderedDict()

        rooms: list[RoomConfig] = []
        seen: dict[str, RoomConfig] = {}
        room_entries = data.get("rooms")
        if room_entries is None:
            room_entries = []
        elif not isinstance(room_entries, list):
            self._warn("房间目录 rooms 字段格式无效，已忽略")
            room_entries = []
        for item in room_entries:
            try:
                room = RoomConfig(**(item if isinstance(item, dict) else {}))
            except (TypeError, ValueError):
                self._warn("忽略房间目录中的无效条目")
                continue
            if room.id in seen:
                continue
            seen[room.id] = room
            rooms.append(room)

        keys: OrderedDict = OrderedDict()
        key_entries = data.get("create_keys")
        if key_entries is None:
            key_entries = []
        elif not isinstance(key_entries, list):
            self._warn("房间目录 create_keys 字段格式无效，已忽略")
            key_entries = []
        for item in key_entries:
            try:
                key, body, room_id = item["key"], item["body"], item["room_id"]
                if not isinstance(key, str) or not 1 <= len(key) <= 128 or room_id not in seen:
                    continue
                validated = CreateRoom(**body).model_dump()
            except (KeyError, TypeError, ValueError):
                self._warn("忽略房间目录中的无效创建幂等记录")
                continue
            entry = seen[room_id]
            if validated != {"name": entry.name, "initial_prompt": entry.initial_prompt}:
                self._warn("忽略与房间内容不一致的创建记录")
                continue
            keys[key] = (validated, room_id)
            if len(keys) > MAX_CREATE_KEYS:
                keys.popitem(last=False)
        return rooms, keys

    def save(self, rooms: list[RoomConfig], create_keys: OrderedDict) -> bool:
        if self.path is None:
            return True
        if self._unsupported_version:
            return False
        payload = {
            "version": STORE_VERSION,
            "rooms": [room.model_dump() for room in rooms],
            "create_keys": [{"key": key, "body": body, "room_id": room_id}
                            for key, (body, room_id) in create_keys.items()],
        }
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
            self.warning = None
            return True
        except OSError as exc:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            self._warn(f"房间目录保存失败：{type(exc).__name__}: {exc}")
            return False

    def _warn(self, message: str):
        self.warning = message
        if self.log:
            self.log.emit("room_store_unavailable", path=str(self.path), error=message)
