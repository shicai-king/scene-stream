"""Reassemble scored triplets without displaying method, seed, window or room.
Only reads the synthetic paired runs of switch_study.py; no untrusted input.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import statistics

from experiments.switch_study import NAMES, SEEDS, frame_start, picked

WINDOWS = {"early": (2.1, 2.5, 2.9), "late": (4.6, 5, 5.4)}
FIELDS = ("turtle", "sail", "fish", "coral")
SOURCES = {4: "boat", 1: "fish"}


def digest(buf):
    return sha256(buf).hexdigest()


def picture(data, frame, row):
    start = frame["offset"] + sum(frame["sizes"][:row])
    picture = data[start : start + frame["sizes"][row]]
    assert picture.startswith(b"\xff\xd8") and picture.endswith(b"\xff\xd9")
    return picture


def read_trial(directory, source, seed):
    data = (directory / "video.dat").read_bytes()
    trial = json.loads((directory / "run.json").read_text())
    assert (
        trial["seed"] == seed and trial["sources"] == [source] and trial["target"] == 8
    )
    assert trial["no_history_carried"] and tuple(trial["rows"]) == NAMES
    frames = trial["frames"]
    assert frames[-1]["offset"] + sum(frames[-1]["sizes"]) == len(data)
    assert frames[63]["seconds"] <= 0 < frames[64]["seconds"]
    assert frames[-1]["seconds"] > 5.4 and trial["first"] == 82
    actions = trial["activated"]
    assert "0" not in actions and actions["1"] == 82
    assert actions.get("2") in (None, 94, 106, 118)
    for k, b in enumerate(trial["blocks"]):
        assert b["block"] == k
        for i in (1, 2):
            if frame_start(k) < actions.get(str(i), 999):
                assert b["hashes"][0] == b["hashes"][i]
        for r in b["corrected"]:
            assert actions[str(r)] == frame_start(k)
            if r == 2:
                assert b["buffer"] >= 14
                assert trial["blocks"][k - 1]["votes"][0]["match"] is False
    for i, frame in enumerate(frames):
        assert i + 1 == frame["seq"] and len(frame["sizes"]) == 3
        assert not i or frame["seconds"] > frames[i - 1]["seconds"]
        for r in (1, 2):
            if i + 1 < actions.get(str(r), 999):
                assert picture(data, frame, r) == picture(data, frame, 0)
    return trial, data


def extract(raw, folder):
    folder.mkdir(parents=True, exist_ok=True)
    grouped = {}
    entries = []
    for source, label in SOURCES.items():
        for seed in SEEDS:
            trial, wire = read_trial(raw / str(source) / str(seed), source, seed)
            frames, acts = trial["frames"], trial["activated"]
            start = frames[63]
            origin = picture(wire, start, 0)
            (folder / f"{label}-{seed}.jpg").write_bytes(origin)
            for r, mode in enumerate(NAMES):
                at = acts.get(str(r))
                for window, stamps in WINDOWS.items():
                    indices = [picked(frames, delay) for delay in stamps]
                    sub = [frames[n - 1] for n in indices]
                    assert len(set(indices)) == 3
                    jpgs = [picture(wire, frame, r) for frame in sub]
                    key = digest(b"review-v1" + b"".join(jpgs))
                    grouped[key] = jpgs
                    entries.append(
                        dict(
                            source=label,
                            seed=seed,
                            mode=mode,
                            window=window,
                            sample=key,
                            seq=indices,
                            times=[round(x["seconds"], 4) for x in sub],
                            sha=[digest(b) for b in jpgs],
                            origin=digest(origin),
                            first_s=round(frames[81]["seconds"], 4),
                            applied=at,
                            applied_s=round(frames[at - 1]["seconds"], 4)
                            if at
                            else None,
                            votes=[
                                v["predicted"]
                                for b in trial["blocks"]
                                for v in b["votes"]
                                if r == 2
                            ],
                        )
                    )
    # Stable shuffle. A reviewer sees only an anonymous number and three unaltered frames.
    order = sorted(grouped)
    for j, key in enumerate(order, start=1):
        for i, photo in enumerate(grouped[key]):
            (folder / f"{j:03d}-{i}.jpg").write_bytes(photo)
    for e in entries:
        e["id"] = order.index(e.pop("sample")) + 1
    (folder / "index.json").write_text(json.dumps(entries, ensure_ascii=False))
    print("review packets", len(order), "of", len(entries))


def outcome(labels, source):
    # A question mark is insufficient evidence for the corresponding test.
    if len(labels) != 3 or not all(
        len(s) == 4 and set(s) <= {"0", "1", "?"} for s in labels
    ):
        raise ValueError("expected three four-character observations")
    col = 1 if source == "boat" else 2
    votes = dict(
        turtle=[x[0] == "1" for x in labels],
        clear=[x[col] == "0" for x in labels],
        coral=[x[3] == "1" for x in labels],
        remnant=[x[col] == "1" for x in labels],
    )
    votes["both"] = [x and y for x, y in zip(votes["turtle"], votes["clear"])]
    votes["all"] = [x and y for x, y in zip(votes["both"], votes["coral"])]
    return {k: sum(v) >= 2 for k, v in votes.items()}


def merge(entries, votes):
    ids = {e["id"] for e in entries}
    if ids != votes.keys():
        raise ValueError("missing or extra review packet")
    for e in entries:
        e["marks"] = votes[e["id"]]
        e["pass"] = outcome(e["marks"], e["source"])
    summary = []
    for source in SOURCES.values():
        for window in WINDOWS:
            for mode in NAMES:
                rows = [
                    e
                    for e in entries
                    if (e["source"], e["window"], e["mode"]) == (source, window, mode)
                ]
                assert sorted(e["seed"] for e in rows) == list(SEEDS)
                summary.append(
                    dict(
                        source=source,
                        window=window,
                        mode=mode,
                        corrected=sum(x["applied"] is not None for x in rows),
                        **{k: sum(x["pass"][k] for x in rows) for k in rows[0]["pass"]},
                    )
                )
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--raw", type=Path)
    parser.add_argument("--marks", type=Path)
    parser.add_argument("--save", type=Path)
    a = parser.parse_args()
    if a.raw:
        extract(a.raw, a.folder)
    if a.marks:
        entries = json.loads((a.folder / "index.json").read_text())
        votes = {}
        for line in a.marks.read_text().strip().splitlines():
            key, *values = line.split()
            assert int(key) not in votes
            votes[int(key)] = values
        summary = merge(entries, votes)
        if a.save:
            a.save.write_text(
                json.dumps(
                    dict(
                        fields=FIELDS,
                        deadlines_s=WINDOWS,
                        scenes=SOURCES,
                        summary=summary,
                        entries=entries,
                    ),
                    ensure_ascii=False,
                    indent=1,
                )
                + "\n"
            )
        for row in summary:
            print(*row.values())
        print("median first", statistics.median(x["first_s"] for x in entries))
        print(
            "max distance",
            max(
                t - u for e in entries for t, u in zip(WINDOWS[e["window"]], e["times"])
            ),
        )


if __name__ == "__main__":
    main()
