"""Turning a series into a direction, and reporting how little that direction is worth.

A trend is the last thing computed and the first thing quoted, which is the wrong way round.
Every input to it is a choice made earlier -- which mapping version, which unit, which grain,
whether the unfinished bucket is included -- and this module's job is to run the same
question under all of them and print the set of answers.

The claim being refuted is PROJECT_LOGIC's own aspiration: "this pattern is increasing 3x
over 3 months and affects 4 teams". Three of those four numbers are choices and the fourth
is a ratio with no evidence attached.
"""

from __future__ import annotations

import itertools

from pydantic import BaseModel, ConfigDict

from . import evidence
from .models import Bucket, Direction, RatioClaim, Series

Half = tuple[Bucket, ...]


def halves(series: Series, *, complete_only: bool) -> tuple[Half, Half] | None:
    """The earlier and the later half of the usable buckets, which a trend compares.

    With two buckets that is one against the other, and with three the first against the last:
    of an odd number the middle one is not used. It used to be the first against the last
    always, which by week set two weeks out of ten against each other and ignored the rest.

    `complete_only` drops the unfinished newest bucket, and the ones before it that are still
    missing late recordings. (An old bucket with one late recording stays: dropping it took
    whole months out of the comparison without a word.) That is not a detail: it changes
    which numbers the whole claim rests on, and makes the report silent about the current
    month.
    """
    pool = list(series.buckets)
    while complete_only and pool and not pool[-1].trustworthy:
        pool.pop()
    usable = [b for b in pool if b.exposure.elapsed_days > 0]
    if len(usable) < 2:
        return None
    size = len(usable) // 2
    return tuple(usable[:size]), tuple(usable[-size:])


def trend(series: Series, *, alpha: float, complete_only: bool = True) -> RatioClaim | None:
    pair = halves(series, complete_only=complete_only)
    if pair is None:
        return None
    before, after = pair
    return evidence.claim(
        f"{series.category} {_name(before)}->{_name(after)}",
        count_before=sum(b.count for b in before),
        count_after=sum(b.count for b in after),
        days_before=sum(b.exposure.elapsed_days for b in before),
        days_after=sum(b.exposure.elapsed_days for b in after),
        alpha=alpha,
    )


def _name(half: Half) -> str:
    if len(half) == 1:
        return half[0].label
    return f"{half[0].label}..{half[-1].label}"


class Choice(BaseModel):
    """One combination of settings, and the direction it produces."""

    model_config = ConfigDict(frozen=True)

    mapping_version: str
    unit: str
    grain: str
    complete_only: bool
    direction: Direction
    counts: tuple[int, int] | None
    p_value: float | None

    @property
    def comparable(self) -> bool:
        """Whether a comparison could be formed at all.

        False means the category has fewer than two usable buckets, so there was nothing to
        test. That is NOT the same as UNKNOWN, which means a test ran and found nothing.
        """
        return self.counts is not None

    def label(self) -> str:
        newest = "excluded" if self.complete_only else "INCLUDED"
        return (
            f"{self.mapping_version:9s} {self.unit:7s} {self.grain:6s} newest={newest:8s}"
        )


class Sensitivity(BaseModel):
    """Every combination of the four choices, and the set of directions they produce.

    The number worth reading is `distinct_directions`. One means the finding survives every
    reading of the data. More than one means the report's conclusion was decided by a
    configuration file.
    """

    model_config = ConfigDict(frozen=True)

    category: str
    choices: tuple[Choice, ...]
    unavailable: tuple[str, ...] = ()
    """Mapping versions under which this category does not exist at all.

    Reported rather than skipped. A revision that splits a category DELETES it, so its trend
    line does not go flat or go down -- it stops, and a reader comparing this quarter's report
    with last quarter's finds the row simply missing.
    """

    @property
    def directions(self) -> tuple[Direction, ...]:
        """From the readings that could compare. One that could not has no opinion."""
        asked = self.comparable_choices or self.choices
        return tuple(sorted({c.direction for c in asked}, key=lambda d: d.value))

    @property
    def distinct_directions(self) -> int:
        return len(self.directions)

    @property
    def direction_is_a_choice(self) -> bool:
        return self.distinct_directions > 1

    @property
    def contradictory(self) -> bool:
        """One reading says up and another says down, both with evidence."""
        return {Direction.UP, Direction.DOWN} <= set(self.directions)

    @property
    def comparable_choices(self) -> tuple[Choice, ...]:
        return tuple(c for c in self.choices if c.comparable)

    @property
    def no_comparison_possible(self) -> bool:
        """No reading could form a comparison, so there is no evidence either way.

        Kept apart from `never_established`, where every reading DID run and none reached
        the threshold. Reporting the first as the second claims a test that never happened.
        """
        return not self.comparable_choices

    @property
    def never_established(self) -> bool:
        """Every reading came back UNKNOWN, which is a different failure from disagreeing."""
        return bool(self.comparable_choices) and self.directions == (Direction.UNKNOWN,)

    @property
    def unknown_share(self) -> float:
        if not self.choices:
            return 0.0
        unknown = sum(1 for c in self.choices if c.direction is Direction.UNKNOWN)
        return unknown / len(self.choices)

    def summary(self) -> str:
        head = (
            f"{self.category}: {len(self.choices)} readings of the same escalations produce "
            f"{self.distinct_directions} distinct direction(s) "
            f"{[d.value for d in self.directions]}."
        )
        if self.unavailable:
            head += (
                f" It does not exist at all under {list(self.unavailable)}, so those readings "
                "could not be run -- a revision that splits a category deletes it, and the "
                "trend line stops rather than moving."
            )
        if self.no_comparison_possible:
            return (
                head + " None of those readings could form a comparison at all -- the category "
                "occupies fewer than two usable buckets, so nothing was tested and UNKNOWN "
                "here records an absence of evidence rather than a test that came back empty."
            )
        partly = len(self.comparable_choices)
        if partly and partly < len(self.choices):
            head += (
                f" Only {partly} of them could form a comparison at all: the others have fewer "
                "than two usable buckets, so the settings decide whether the question can even "
                "be ASKED, before any evidence is weighed."
            )
        if self.never_established:
            return (
                head + " Every reading came back UNKNOWN, so there is no direction here to "
                "depend on anything -- which is not the same as the rate being flat."
            )
        if not self.direction_is_a_choice:
            only = self.directions[0].value
            return (
                head
                + f" Every reading says {only}, so this one does not depend on the settings."
            )
        if not self.contradictory:
            found = next(d for d in self.directions if d is not Direction.UNKNOWN)
            count = sum(c.direction is found for c in self.comparable_choices)
            head += (
                f" {count} of {partly} readings say {found.value}; the others lack the evidence "
                "to say anything, and none says the opposite."
            )
        return (
            head
            + " Nothing in the escalations chooses between them, so the direction this "
            "report leads with was decided by configuration, not by what happened."
        )


def sensitivity(
    series_by_choice: dict[tuple[str, str, str, bool], Series],
    *,
    category: str,
    alpha: float,
    unavailable: tuple[str, ...] = (),
) -> Sensitivity:
    """Build the sensitivity table from pre-built series, one per combination."""
    choices: list[Choice] = []
    for (version, unit, grain, complete_only), series in sorted(series_by_choice.items()):
        claim = trend(series, alpha=alpha, complete_only=complete_only)
        choices.append(
            Choice(
                mapping_version=version,
                unit=unit,
                grain=grain,
                complete_only=complete_only,
                direction=claim.direction if claim else Direction.UNKNOWN,
                counts=(claim.count_before, claim.count_after) if claim else None,
                p_value=claim.p_value if claim else None,
            )
        )
    return Sensitivity(
        category=category, choices=tuple(choices), unavailable=unavailable
    )


def combinations(versions: list[str], units: list[str], grains: list[str]) -> list[tuple]:
    return list(itertools.product(versions, units, grains, [True, False]))


def why_a_trend_is_not_an_observation() -> str:
    return (
        "A count over time is not a measurement of the world. It is events x how many got "
        "reported x how the reporter categorised them x when the system heard about it x "
        "whether the category existed for the whole window. Only the first is what anybody "
        "wants to know, and a change in any of the other four produces exactly the same "
        "movement in the line. The data cannot distinguish them, so the honest output is the "
        "set of directions the choices produce rather than the one the settings happened to "
        "select."
    )
