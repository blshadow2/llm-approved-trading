from datetime import date

import pytest

from llmtrade.events.fomc import parse_calendar, parse_meeting


def test_parse_two_day_meeting_with_projections():
    m = parse_meeting(2026, "March", "17-18*")
    assert (m.start, m.end, m.has_projections) == (date(2026, 3, 17), date(2026, 3, 18), True)
    assert m.event_id == "fomc-2026-03-18"
    assert m.statement_at.hour == 14 and str(m.statement_at.tzinfo) == "America/New_York"


def test_parse_cross_month_meeting():
    m = parse_meeting(2025, "Apr/May", "30-1")
    assert m.start == date(2025, 4, 30) and m.end == date(2025, 5, 1)


def test_unscheduled_skipped():
    assert parse_meeting(2020, "March", "15 (unscheduled)") is None


def test_bad_month_raises():
    with pytest.raises(ValueError):
        parse_meeting(2026, "Smarch", "1-2")


SAMPLE = """
<div class="panel panel-default"><div class="panel-heading"><h4><a>2026 FOMC Meetings</a></h4></div>
 <div class="row fomc-meeting"><div class="fomc-meeting__month"><strong>January</strong></div>
   <div class="fomc-meeting__date">27-28</div></div>
 <div class="row fomc-meeting"><div class="fomc-meeting__month"><strong>March</strong></div>
   <div class="fomc-meeting__date">17-18*</div></div>
</div>
<div class="panel panel-default"><div class="panel-heading"><h4><a>Other</a></h4></div></div>
"""


def test_parse_calendar_structure():
    ms = parse_calendar(SAMPLE)
    assert [m.event_id for m in ms] == ["fomc-2026-01-28", "fomc-2026-03-18"]


def test_real_calendar_rows_2021_2027():
    import json
    from pathlib import Path

    data = json.loads((Path(__file__).parent / "fixtures/fomc_calendar_rows.json").read_text("utf-8"))
    by_year = {}
    for year, rows in data.items():
        if year.startswith("_"):
            continue
        ms = [m for r in rows if (m := parse_meeting(int(year), *r)) is not None]
        by_year[int(year)] = ms
    assert all(len(v) == 8 for v in by_year.values())  # 정례 회의는 연 8회, notation vote 제외
    assert sum(m.has_projections for v in by_year.values() for m in v) == 28  # SEP 회의 연 4회
    oct23 = by_year[2023][6]
    assert (oct23.start, oct23.end) == (date(2023, 10, 31), date(2023, 11, 1))
