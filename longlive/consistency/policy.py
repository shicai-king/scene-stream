"""Prompt ranking and one-shot eligibility for residual guidance."""

from dataclasses import dataclass

from longlive.prompts import PROMPTS, SCENES

EXAMPLES = {PROMPTS[i]: name for i, (name, _) in SCENES.items()}
MODES = {
    "pin": ("plain", "pin"),
    "pinclip": ("clip", "clip_pin"),
    "observe": ("plain", "clip"),
    "direct": ("plain", "direct"),
    "both": ("direct", "clip"),
}


def candidates(old: str, new: str):
    if old in EXAMPLES and new in EXAMPLES:
        names, texts = zip(*SCENES.values(), strict=True)
        return names, texts, names.index(EXAMPLES[new])
    # Exploratory test for free text. This is a ranking, not an open-set verifier.
    return ("原描述", "新描述"), (old, new), 1


@dataclass
class Check:
    target: int
    pending: bool = False
    used: bool = False
    matched: bool = False
    skipped: bool = False
    count: int = 0
    last: int | None = None

    @property
    def wanted(self):
        return self.count < 3 and not self.used and not self.matched

    def see(self, winner: int):
        if not self.wanted or self.pending:
            raise RuntimeError("observation is stale")
        self.count += 1
        self.last = winner
        self.matched = winner == self.target
        self.pending = not self.matched

    def begin(self, buffer: int):
        """A missed target is actionable on the next block only."""
        if not self.pending:
            return False
        self.pending = False
        if buffer < 14:
            self.skipped = True
            return False
        self.used = True
        return True
