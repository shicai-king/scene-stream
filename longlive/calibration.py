"""Compare whole measured runs. Never divide total VRAM by one room's peak."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Card(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    name: str = Field(min_length=1)
    total_mib: int = Field(gt=0)
    free_mib: int = Field(ge=0)

    @model_validator(mode="after")
    def valid_memory(self):
        if self.free_mib > self.total_mib:
            raise ValueError("Free memory exceeds device memory")
        return self


class Run(BaseModel):
    """One complete fixed-size cohort, including its own transport and timing."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)
    run: str = Field(min_length=1)
    card: str = Field(min_length=1)
    total_mib: int = Field(gt=0)
    budget_mib: int = Field(gt=0)
    engine: str = Field(min_length=1)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    rooms: int = Field(gt=0)
    viewers_per_room: int = Field(gt=0)
    target_fps: int = Field(gt=0)
    seconds: int = Field(gt=0)
    peak_mib: int = Field(gt=0)
    slowest_fps: float = Field(ge=0)
    longest_gap_ms: float = Field(gt=0)
    changes: int = Field(gt=0)
    changes_seen: int = Field(ge=0)
    change_p95_ms: float = Field(gt=0)

    @model_validator(mode="after")
    def measurements_consistent(self):
        if not self.peak_mib <= self.budget_mib <= self.total_mib:
            raise ValueError("Inconsistent memory limits")
        if self.changes_seen > self.changes:
            raise ValueError("Unmatched change count")
        return self


@dataclass(frozen=True)
class Option:
    run: Run
    margin_mib: int
    verdict: Literal["observed", "retest_card", "retest_budget", "short", "tight", "slow"]


def evaluate(
    run: Run,
    card: Card,
    *,
    budget_mib: int | None = None,
    reserve_mib: int = 1024,
) -> Option:
    """Assess a cold start. 'observed' describes evidence, never reserves a GPU."""
    if type(reserve_mib) is not int or reserve_mib < 0:
        raise ValueError("Invalid reserve")
    if budget_mib is not None and (type(budget_mib) is not int or budget_mib < 0):
        raise ValueError("Invalid budget")
    budget = card.free_mib if budget_mib is None else min(budget_mib, card.free_mib)
    margin = budget - run.peak_mib
    if margin < reserve_mib:
        return Option(run, margin, "tight")
    # Explicit lab targets for video at a fixed frame rate. These are service
    # preferences, not device specifications or a claim about subjective QoE.
    if (run.slowest_fps < 0.975 * run.target_fps or run.longest_gap_ms > 500
            or run.changes_seen < run.changes or run.change_p95_ms > 2500):
        return Option(run, margin, "slow")
    if run.seconds < 180:
        return Option(run, margin, "short")
    if (run.card, run.total_mib) != (card.name, card.total_mib):
        return Option(run, margin, "retest_card")
    # A smaller allocator allowance can change fragmentation and first-load
    # behavior even if the sampled whole-card peak would appear to fit.
    if budget < run.budget_mib:
        return Option(run, margin, "retest_budget")
    return Option(run, margin, "observed")


def ranked(options: list[Option], *, requested_rooms: int | None = None) -> list[Option]:
    """Return only intact cohorts. Never reinterpret an eight-room run as three."""
    priority = ("observed", "retest_budget", "retest_card", "short", "tight", "slow")

    def order(option: Option):
        r = option.run
        return (priority.index(option.verdict), -r.rooms, -r.width * r.height,
                r.longest_gap_ms, -option.margin_mib, r.run)

    return sorted((o for o in options if requested_rooms is None or o.run.rooms == requested_rooms), key=order)
