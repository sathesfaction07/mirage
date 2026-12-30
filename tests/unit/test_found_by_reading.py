"""Faults found by reading the code and using the program, after the first tests all passed."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from click.testing import CliRunner

from escalation_insight.aggregate import run
from escalation_insight.cli import main
from escalation_insight.config import Settings
from escalation_insight.evidence import claim, power_floor
from escalation_insight.mapping import MappingSet
from escalation_insight.models import Direction, Grain, Unit

HEADER = "ticket_id,case_id,raw_category,opened_at,recorded_at,team,reopen_of\n"


def export(tmp_path, rows, *, as_of="2026-03-31", versions=None, encoding="utf-8", sop=None):
    """`rows` are (label, day opened, day recorded, case) with the last two optional."""
    lines = []
    for index, row in enumerate(rows):
        label, opened, recorded, case = (*row, *[None] * (4 - len(row)))
        case = f"C-{index}" if case is None else case
        lines.append(f"T-{index},{case},{label},{opened},{recorded or opened},team,\n")
    (tmp_path / "tickets.csv").write_text(HEADER + "".join(lines), encoding=encoding)
    versions = versions or {"v2": {"late": "late", "broken": "broken"}}
    (tmp_path / "mappings.json").write_text(json.dumps({
        "as_of": as_of,
        "versions": {k: {"description": "", "categories": v} for k, v in versions.items()},
    }))
    (tmp_path / "sop.json").write_text(json.dumps(sop or {
        "document": "d", "revision": 1, "covers": {}, "questions": {}
    }))
    return tmp_path


def analyse(tmp_path, rows, **kwargs):
    settings = {k: kwargs.pop(k) for k in ("unit", "grain") if k in kwargs}
    return run(Settings(data_dir=export(tmp_path, rows, **kwargs), **settings))


def direction(analysis, category):
    series = next(s for s in analysis.active if s.category == category)
    return analysis.claim(series).direction


def cli(tmp_path, *args):
    return CliRunner().invoke(main, [*args, "--data-dir", str(tmp_path)])


class TestTheWindowIsTheWholeExport:
    ROWS = [("late", "2026-01-10")] * 40 + [("broken", "2026-02-10"), ("broken", "2026-03-10")]

    def test_a_problem_that_stopped_is_a_fall(self, tmp_path):
        assert direction(analyse(tmp_path, self.ROWS), "late") is Direction.DOWN

    def test_a_problem_that_began_is_a_rise(self, tmp_path):
        rows = [("late", "2026-01-10")] + [("broken", "2026-03-10")] * 40
        assert direction(analyse(tmp_path, rows), "broken") is Direction.UP

    def test_steady_weeks_are_not_judged_by_two_of_them(self, tmp_path):
        start = dt.date(2026, 1, 5)
        rows = [("late", (start + dt.timedelta(days=d)).isoformat()) for d in range(84)]
        rows += [("late", "2026-01-06")] * 12  # one bad first week
        found = analyse(tmp_path, rows, as_of="2026-03-29", grain=Grain.WEEK)
        assert direction(found, "late") is Direction.UNKNOWN


class TestTheCutOff:
    def test_what_has_not_happened_is_not_late(self, tmp_path):
        rows = [("late", "2026-01-10"), ("late", "2026-03-05")]
        found = analyse(tmp_path, rows, as_of="2026-02-15")
        assert found.after_the_cut_off == 1 and "1 ticket(s) dated after" in found.headline()
        assert sum(b.late_arrivals for s in found.active for b in s.buckets) == 0
        assert [b.label for b in found.active[0].buckets] == ["2026-01", "2026-02"]

    def test_one_late_ticket_does_not_remove_an_old_month(self, tmp_path):
        rows = [("late", "2026-01-10")] * 40 + [("late", "2026-01-11", "2026-05-01")]
        rows += [("late", "2026-03-10")] * 120
        assert direction(analyse(tmp_path, rows), "late") is Direction.UP

    def test_the_last_day_completes_a_month(self, tmp_path):
        assert analyse(tmp_path, [("late", "2026-03-10")]).censored == ()

    def test_a_revision_of_the_running_month_is_not_history(self, tmp_path):
        versions = {"v1": {"late": "late"}, "v2": {"late": "late", "tardy": "late"}}
        rows = [("late", "2026-01-10"), ("late", "2026-03-10"), ("tardy", "2026-03-11")]
        effect = analyse(tmp_path, rows, versions=versions, as_of="2026-03-20").version_effects[0]
        assert not effect.rewrites_history


class TestCases:
    def test_no_case_number_is_not_one_shared_case(self, tmp_path):
        rows = [("late", "2026-01-10", None, "")] * 5
        assert analyse(tmp_path, rows, unit=Unit.CASE).active[0].total == 5

    def test_an_unknown_first_label_does_not_hide_the_case(self, tmp_path):
        rows = [("???", "2026-01-10", None, "C"), ("late", "2026-01-12", None, "C")]
        assert analyse(tmp_path, rows, unit=Unit.CASE).active[0].total == 1


class TestLargeExports:
    def test_past_the_size_a_float_can_count(self):
        for total in (1_000, 1_001, 1_100, 200_000):
            half = total // 2
            same = claim("c", count_before=half, count_after=total - half, days_before=30,
                         days_after=30, alpha=0.05)
            assert same.p_value == pytest.approx(1.0, abs=1e-6)
        rise = claim("c", count_before=99_000, count_after=101_000, days_before=30,
                     days_after=30, alpha=0.05)
        assert rise.p_value == pytest.approx(7.8e-6, rel=0.05) and rise.direction is Direction.UP

    def test_both_ways_of_working_it_out_agree(self, monkeypatch):
        from escalation_insight import evidence

        plain = evidence.two_sided_p(430, 900, 0.45)
        source = [evidence.math.exp(
            evidence.math.lgamma(901) - evidence.math.lgamma(k + 1) - evidence.math.lgamma(901 - k)
            + k * evidence.math.log(0.45) + (900 - k) * evidence.math.log1p(-0.45)
        ) for k in range(901)]
        other = sum(v for v in source if v <= source[430] * (1 + evidence.TOLERANCE))
        assert other == pytest.approx(plain, rel=1e-8)


class TestWhatIsSaid:
    def test_the_power_is_that_of_the_comparison(self, tmp_path):
        rows = [("late", "2026-01-10")] * 3 + [("late", "2026-02-10")] * 3
        rows += [("late", "2026-03-10")] * 20
        export(tmp_path, rows, as_of="2026-03-12")
        out = " ".join(cli(tmp_path, "evidence").output.split())
        assert "late 2026-01->2026-02: With 6 escalations" in out
        assert str(list(power_floor(total=6, days_before=31, days_after=28).detectable)) in out

    def test_missing_evidence_is_not_the_opposite_answer(self, tmp_path):
        rows = [("late", "2026-01-10", None, "C")] + [("late", "2026-02-10", None, "D")] * 40
        found = analyse(tmp_path, rows, as_of="2026-02-28").sensitivities[0]
        assert set(found.directions) == {Direction.UP, Direction.UNKNOWN}
        assert "none says the opposite" in found.summary() and not found.contradictory

    def test_a_topic_without_escalations_is_ranked_last(self, tmp_path):
        sop = {"document": "d", "revision": 1, "covers": {},
               "questions": {"broken": 9, "late": 0}}
        found = analyse(tmp_path, [("late", "2026-01-10")], sop=sop)
        assert found.ranking.by_rate == ("late", "broken")

    def test_versions_keep_the_order_of_the_file(self, tmp_path):
        versions = {f"v{n}": {"late": "late"} for n in (1, 2, 10)}
        export(tmp_path, [("late", "2026-01-10")], versions=versions)
        assert MappingSet.load(tmp_path / "mappings.json").names == ("v1", "v2", "v10")


class TestReadingTheExport:
    def test_a_spreadsheet_export_with_times(self, tmp_path):
        rows = [("late", "2026-01-10T09:30:00Z"), ("late", "2026-02-10 08:00")]
        assert analyse(tmp_path, rows, encoding="utf-8-sig").active[0].total == 2

    @pytest.mark.parametrize(("change", "said"), [
        (lambda p: (p / "tickets.csv").write_text(HEADER + "T,C,late,10/01/2026,,t,\n"),
         "line 2: '10/01/2026' is not a date"),
        (lambda p: (p / "tickets.csv").write_text("ticket_id\nT\n"), "missing column(s) case_id"),
        (lambda p: (p / "tickets.csv").write_text(HEADER), "has no tickets"),
        (lambda p: (p / "tickets.csv").unlink(), "cannot be read"),
        (lambda p: (p / "mappings.json").write_text("{"), "mappings.json cannot be used"),
        (lambda p: (p / "sop.json").write_text("[]"), "sop.json cannot be used"),
    ])
    def test_a_bad_file_is_one_line(self, tmp_path, change, said):
        change(export(tmp_path, [("late", "2026-01-10")]))
        result = cli(tmp_path, "report")
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
        assert said in result.output

    @pytest.mark.parametrize("option", [
        ("--as-of", "soon"), ("--alpha", "2"), ("--mapping-version", "v9"),
    ])
    def test_a_bad_option_is_one_line(self, tmp_path, option):
        export(tmp_path, [("late", "2026-01-10")])
        result = cli(tmp_path, "report", *option)
        assert result.exit_code and isinstance(result.exception, SystemExit)
