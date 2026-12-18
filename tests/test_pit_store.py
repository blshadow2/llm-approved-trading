from datetime import datetime, timedelta, timezone

import pytest

from llmtrade.pit import LookAheadError, PointInTimeStore

UTC = timezone.utc
T0 = datetime(2026, 1, 28, 19, 0, tzinfo=UTC)  # FOMC 성명서 공개 시각(14:00 ET)


@pytest.fixture
def store():
    s = PointInTimeStore()
    yield s
    s.close()


def test_record_invisible_before_publication(store):
    store.put("fomc_statement", "fomc-2026-01-28", {"text": "..."},
              published_at=T0, collected_at=T0 + timedelta(days=300), source="fed")
    assert store.as_of(T0 - timedelta(seconds=1)).get("fomc_statement", "fomc-2026-01-28") is None
    assert store.as_of(T0).get("fomc_statement", "fomc-2026-01-28") is not None


def test_revision_returns_version_known_at_time(store):
    first = datetime(2026, 2, 11, 13, 30, tzinfo=UTC)
    revised = datetime(2026, 3, 11, 12, 30, tzinfo=UTC)
    store.put("cpi", "2026-01", {"yoy": 2.9}, published_at=first, collected_at=first, source="bls")
    store.put("cpi", "2026-01", {"yoy": 3.0}, published_at=revised, collected_at=revised, source="bls")
    assert store.as_of(first + timedelta(days=1)).get("cpi", "2026-01").payload == {"yoy": 2.9}
    assert store.as_of(revised).get("cpi", "2026-01").payload == {"yoy": 3.0}


def test_new_version_cannot_predate_previous(store):
    store.put("cpi", "k", {}, published_at=T0, collected_at=T0, source="x")
    with pytest.raises(ValueError):
        store.put("cpi", "k", {}, published_at=T0 - timedelta(hours=1), collected_at=T0, source="x")


def test_live_mode_requires_collection(store):
    store.put("news", "a1", {}, published_at=T0, collected_at=T0 + timedelta(minutes=5), source="x")
    t = T0 + timedelta(minutes=1)
    assert store.as_of(t).get("news", "a1") is not None          # 백테스트: 공개 시각 기준
    assert store.as_of(t, live=True).get("news", "a1") is None   # 운영: 손에 있던 것만


def test_view_cannot_move_forward(store):
    view = store.as_of(T0)
    view.at(T0 - timedelta(days=1))
    with pytest.raises(LookAheadError):
        view.at(T0 + timedelta(seconds=1))
    with pytest.raises(LookAheadError):
        view.list("news", since=T0 + timedelta(seconds=1))


def test_list_never_leaks_future(store):
    for i in range(10):
        ts = T0 + timedelta(hours=i)
        store.put("news", f"n{i}", {"i": i}, published_at=ts, collected_at=ts, source="x")
    cutoff = T0 + timedelta(hours=4, minutes=30)
    got = store.as_of(cutoff).list("news")
    assert [r.key for r in got] == ["n0", "n1", "n2", "n3", "n4"]
    assert all(r.published_at <= cutoff for r in got)


def test_naive_datetime_rejected(store):
    with pytest.raises(ValueError):
        store.as_of(datetime(2026, 1, 1))
