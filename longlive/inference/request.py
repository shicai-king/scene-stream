"""One immutable command passed to the model executor."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Request:
    session: int
    seed: int
    prompt: int | str
    position: int
    revision: int = 0
