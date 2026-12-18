"""정례 FOMC 일정 수집기.

Fed FOMC 일정 페이지(https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)
에서 연도별 회의 일정을 읽어 이벤트 목록을 만든다. 성명서는 회의 마지막 날
미 동부시간 14:00, 기자회견은 14:30에 시작한다고 가정하고 두 시각을 따로 기록한다
(연구 설계: 성명서와 기자회견의 공개 시각을 구분).

정례가 아닌 회의(``unscheduled``)와 서면 결의(notation vote)는 제외한다.

일정 페이지에는 최근 약 5년과 다음 해만 있다(2026-12-18 확인: 2021~2027).
그 이전 연도는 연도별 역사 자료 페이지에서 따로 수집해야 한다(다음 작업).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Callable
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

CALENDAR_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
ET = ZoneInfo("America/New_York")
STATEMENT_TIME = time(14, 0)
PRESS_CONFERENCE_TIME = time(14, 30)

_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], start=1)}
_YEAR_RE = re.compile(r"(\d{4})\s+FOMC Meetings", re.I)
_DAYS_RE = re.compile(r"(\d{1,2})(?:\s*-\s*(\d{1,2}))?")


@dataclass(frozen=True)
class FomcMeeting:
    start: date
    end: date
    has_projections: bool  # 일정표의 별표(*): 경제전망(SEP) 공개 회의

    @property
    def event_id(self) -> str:
        return f"fomc-{self.end.isoformat()}"

    @property
    def statement_at(self) -> datetime:
        return datetime.combine(self.end, STATEMENT_TIME, ET)

    @property
    def press_conference_at(self) -> datetime:
        return datetime.combine(self.end, PRESS_CONFERENCE_TIME, ET)


def _month_index(token: str) -> int:
    key = token.strip().lower().rstrip(".")
    for name, idx in _MONTHS.items():
        if len(key) >= 3 and name.startswith(key):  # 'Apr', 'Sept' 같은 약칭
            return idx
    raise ValueError(f"알 수 없는 월: {token!r}")


def parse_meeting(year: int, month_text: str, date_text: str) -> FomcMeeting | None:
    """'January' + '28-29*' 같은 한 행을 회의로 바꾼다. 정례가 아니면 None."""
    raw = " ".join(date_text.split())
    if "unscheduled" in raw.lower() or "notation" in raw.lower():
        return None
    m = _DAYS_RE.search(raw)
    if m is None:
        raise ValueError(f"날짜를 읽을 수 없다: {date_text!r}")
    d1, d2 = int(m.group(1)), int(m.group(2) or m.group(1))
    months = [_month_index(t) for t in re.split(r"[/\-]", month_text) if t.strip()]
    m_start, m_end = months[0], months[-1]
    start = date(year, m_start, d1)
    end_year = year + 1 if m_end < m_start else year
    end = date(end_year, m_end, d2)
    if end < start:
        raise ValueError(f"끝 날짜가 시작보다 이르다: {month_text} {date_text}")
    return FomcMeeting(start=start, end=end, has_projections="*" in raw)


def parse_calendar(html: str) -> list[FomcMeeting]:
    soup = BeautifulSoup(html, "html.parser")
    meetings: list[FomcMeeting] = []
    for panel in soup.select("div.panel"):
        heading = panel.find(string=_YEAR_RE)
        if heading is None:
            continue
        year = int(_YEAR_RE.search(heading).group(1))
        for row in panel.select("div.fomc-meeting"):
            month_el = row.select_one(".fomc-meeting__month")
            date_el = row.select_one(".fomc-meeting__date")
            if month_el is None or date_el is None:
                continue
            mt = parse_meeting(year, month_el.get_text(" ", strip=True),
                               date_el.get_text(" ", strip=True))
            if mt is not None:
                meetings.append(mt)
    return sorted(set(meetings), key=lambda x: x.start)


def fetch_calendar(get: Callable[[str], str] | None = None) -> list[FomcMeeting]:
    if get is None:
        import httpx

        def get(url: str) -> str:  # noqa: F811
            r = httpx.get(url, timeout=30, follow_redirects=True,
                          headers={"User-Agent": "llmtrade-research/0.1"})
            r.raise_for_status()
            return r.text
    return parse_calendar(get(CALENDAR_URL))
