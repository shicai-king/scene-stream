"""The numeric IDs are part of the replay protocol. Preserve them when editing prompts."""

import json
from pathlib import Path

CATALOG = json.loads(
    (Path(__file__).resolve().parents[1] / "configs/scenes.json").read_text(encoding="utf-8")
)
if [scene["id"] for scene in CATALOG] != list(range(len(CATALOG))):
    raise ValueError("Scene IDs must be consecutive and in replay order")
PROMPTS = [scene["prompt"] for scene in CATALOG]
SCENES = {
    scene["id"]: (scene["name"], scene["clip_caption"])
    for scene in CATALOG if "clip_caption" in scene
}


def prompt_text(prompt: int | str) -> str:
    return prompt if isinstance(prompt, str) else PROMPTS[prompt]
