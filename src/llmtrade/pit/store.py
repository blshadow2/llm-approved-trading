"""시점 잠금(point-in-time) 저장소.

모든 레코드는 세 시각을 가진다.

- ``published_at``: 시장에 처음 공개된 시각(발표, 기사 발행, 공시 접수, 시세 관측).
- ``collected_at``: 이 시스템이 수집한 시각(감사용).
- ``version``: 같은 키의 개정 순번(예: CPI 수정치, 기사 정정).

백테스트는 ``as_of(t)`` 로 얻은 :class:`AsOfView` 만 쓰도록 한다. 뷰는
``published_at <= t`` 인 버전만 돌려주며, 같은 키에 여러 버전이 있으면
``t`` 시점에 공개돼 있던 가장 최신 버전을 준다. 운영(live) 모드에서는
``collected_at <= t`` 도 함께 요구해, 실제로 손에 있던 자료만 쓰게 한다.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    dataset       TEXT NOT NULL,
    key           TEXT NOT NULL,
    version       INTEGER NOT NULL,
    published_at  TEXT NOT NULL,
    collected_at  TEXT NOT NULL,
    source        TEXT NOT NULL,
    payload       TEXT NOT NULL,
    PRIMARY KEY (dataset, key, version)
);
CREATE INDEX IF NOT EXISTS ix_records_pub ON records (dataset, published_at);
"""


class LookAheadError(RuntimeError):
    """뷰의 기준시각보다 미래의 정보를 요청했을 때."""


def _utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        raise ValueError("시각에는 시간대가 있어야 한다(naive datetime 금지)")
    return ts.astimezone(timezone.utc)


def _iso(ts: datetime) -> str:
    # 고정 폭 ISO 문자열이라 사전순 비교 = 시간순 비교
    return _utc(ts).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Record:
    dataset: str
    key: str
    version: int
    published_at: datetime
    collected_at: datetime
    source: str
    payload: dict[str, Any]


class PointInTimeStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self._db = sqlite3.connect(str(path))
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def put(
        self,
        dataset: str,
        key: str,
        payload: dict[str, Any],
        *,
        published_at: datetime,
        collected_at: datetime,
        source: str,
    ) -> Record:
        """새 버전을 추가한다. 기존 버전은 덮어쓰지 않는다(추가 전용)."""
        pub, col = _iso(published_at), _iso(collected_at)
        cur = self._db.execute(
            "SELECT MAX(version), MAX(published_at) FROM records WHERE dataset=? AND key=?",
            (dataset, key),
        )
        last_version, last_pub = cur.fetchone()
        if last_pub is not None and pub < last_pub:
            raise ValueError(
                f"{dataset}/{key}: 새 버전의 공개 시각({pub})이 이전 버전({last_pub})보다 빠르다"
            )
        version = 1 if last_version is None else last_version + 1
        with self._db:
            self._db.execute(
                "INSERT INTO records VALUES (?,?,?,?,?,?,?)",
                (dataset, key, version, pub, col, source,
                 json.dumps(payload, ensure_ascii=False, sort_keys=True)),
            )
        return Record(dataset, key, version, _parse(pub), _parse(col), source, payload)

    def as_of(self, t: datetime, *, live: bool = False) -> "AsOfView":
        return AsOfView(self, _utc(t), live=live)

    # 내부 조회. 반드시 AsOfView 를 거쳐 호출된다.
    def _query(self, dataset: str, cutoff: str, live: bool, key: str | None,
               since: str | None) -> Iterator[Record]:
        cond = ["dataset = ?", "published_at <= ?"]
        args: list[Any] = [dataset, cutoff]
        if live:
            cond.append("collected_at <= ?")
            args.append(cutoff)
        if key is not None:
            cond.append("key = ?")
            args.append(key)
        where = " AND ".join(cond)
        # 키마다 기준시각 이전에 공개된 최신 버전 하나
        sql = f"""
            SELECT r.* FROM records r
            JOIN (SELECT key, MAX(version) v FROM records WHERE {where} GROUP BY key) m
              ON r.key = m.key AND r.version = m.v AND r.dataset = ?
        """
        args2 = [*args, dataset]
        if since is not None:
            sql += " WHERE r.published_at > ?"
            args2.append(since)
        sql += " ORDER BY r.published_at, r.key"
        for row in self._db.execute(sql, args2):
            ds, k, v, pub, col, src, payload = row
            yield Record(ds, k, v, _parse(pub), _parse(col), src, json.loads(payload))


class AsOfView:
    """기준시각 ``t`` 에 알 수 있던 정보만 보여 주는 읽기 전용 뷰."""

    def __init__(self, store: PointInTimeStore, t: datetime, *, live: bool) -> None:
        self._store = store
        self.t = t
        self.live = live
        self._cutoff = _iso(t)

    def get(self, dataset: str, key: str) -> Record | None:
        for rec in self._store._query(dataset, self._cutoff, self.live, key, None):
            return rec
        return None

    def list(self, dataset: str, *, since: datetime | None = None) -> list[Record]:
        s = None
        if since is not None:
            if _utc(since) > self.t:
                raise LookAheadError(f"since({since}) 가 기준시각({self.t}) 이후다")
            s = _iso(since)
        return list(self._store._query(dataset, self._cutoff, self.live, None, s))

    def at(self, t: datetime) -> "AsOfView":
        """더 이른 시각의 뷰만 만들 수 있다. 미래로 옮기면 오류."""
        if _utc(t) > self.t:
            raise LookAheadError(f"{t} 는 기준시각 {self.t} 이후다")
        return AsOfView(self._store, _utc(t), live=self.live)
