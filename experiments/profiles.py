"""Adapt one-card dynamic runs to the existing read-only capacity checker."""

from __future__ import annotations

from longlive.rooms.calibration import Run


def profiles(data: dict) -> list[Run]:
    """Keep room count, fanout, transport and memory budget tied to each run."""
    if (
        not isinstance(data, dict)
        or data.get("engine") != "shared-stream-local-jpeg"
        or type(data.get("viewers_per_room")) is not int
        or data["viewers_per_room"] != 1
        or not isinstance(data.get("runs"), dict)
    ):
        raise ValueError("需要单卡动态房间的收图记录")
    rows = []
    for key, r in data["runs"].items():
        try:
            cfg = r["config"]
            expected = cfg["rooms"] + 2
            if (
                cfg["fixed"] is not False
                or r["cleanups"] != expected
                or len(r["streams"]) != expected
                or len(r["new_first_ms"]) != 2
                or len(r["prompt_ms"]) + len(r["missed"]) != r["commands"]
                or r["commands"] != cfg["rooms"] * 4
                or type(r["budget_gib"]) is not int
                or r["slowest"] != min(s["fps"] for s in r["streams"])
                or r["longest_ms"] != max(s["longest_ms"] for s in r["streams"])
            ):
                raise ValueError(f"动态运行记录不完整 {key}")
            rows.append(
                Run(
                    run=key,
                    card=data["card"],
                    total_mib=data["total_mib"],
                    budget_mib=r["budget_gib"] * 1024,
                    engine=data["engine"],
                    width=cfg["width"],
                    height=cfg["height"],
                    rooms=cfg["rooms"],
                    viewers_per_room=data["viewers_per_room"],
                    target_fps=data["target_fps"],
                    seconds=cfg["seconds"],
                    peak_mib=r["peak_mib"],
                    slowest_fps=r["slowest"],
                    longest_gap_ms=r["longest_ms"],
                    changes=r["commands"],
                    changes_seen=len(r["prompt_ms"]),
                    change_p95_ms=r["update_p95_ms"],
                )
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"无法读取动态运行记录 {key}") from exc
    return rows
