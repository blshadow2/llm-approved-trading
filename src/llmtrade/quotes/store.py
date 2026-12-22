"""호가 저장소.

호가는 건수가 많아 레코드마다 JSON 과 버전을 붙이는 :mod:`llmtrade.pit` 저장소에 넣지 않고,
미국 동부 날짜별 SQLite 파일에 추가 전용으로 쌓는다. 시점 잠금 원칙은 같다.

- 조회 기준은 **수신 시각**이다. 거래소 시각은 초 단위로 잘려 있어 기준으로 쓰면
  최대 1초 뒤의 호가를 미리 보게 된다.
- 호가는 바뀔 때만 온다. 그래서 새 호가가 없는 구간이 "변화 없음"인지 "수집 중단"인지
  연결 기록(``connections``)으로 구분한다.

원본 메시지는 ``raw/`` 에 따로 남겨, 해석 방식이 바뀌어도 다시 만들 수 있게 한다.
"""

from __future__ import annotations

import gzip
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Iterator

from .kis import NEW_YORK, Quote

_SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    id            INTEGER PRIMARY KEY,
    started_us    INTEGER NOT NULL,
    last_alive_us INTEGER NOT NULL,   -- 마지막으로 메시지(PINGPONG 포함)를 받은 시각
    end_reason    TEXT                -- NULL 이면 수집 중이거나 비정상 종료
);
CREATE TABLE IF NOT EXISTS subscriptions (
    conn_id  INTEGER NOT NULL REFERENCES connections(id),
    symbol   TEXT NOT NULL,
    at_us    INTEGER NOT NULL,
    ok       INTEGER NOT NULL,
    message  TEXT NOT NULL,
    PRIMARY KEY (conn_id, symbol)
);
CREATE TABLE IF NOT EXISTS quotes (
    symbol      TEXT NOT NULL,
    recv_us     INTEGER NOT NULL,
    conn_id     INTEGER NOT NULL REFERENCES connections(id),
    seq         INTEGER NOT NULL,     -- 연결 안에서의 수신 순번
    exchange_s  INTEGER NOT NULL,
    bid_e4      INTEGER NOT NULL,     -- 0.0001달러 단위
    ask_e4      INTEGER NOT NULL,
    bid_size    INTEGER NOT NULL,
    ask_size    INTEGER NOT NULL,
    PRIMARY KEY (symbol, recv_us, conn_id, seq)
) WITHOUT ROWID;
"""

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_US = timedelta(microseconds=1)


def to_us(t: datetime) -> int:
    if t.tzinfo is None:
        raise ValueError("시각에는 시간대가 있어야 한다(naive datetime 금지)")
    return (t - _EPOCH) // _US


def from_us(us: int) -> datetime:
    return _EPOCH + us * _US


@dataclass(frozen=True)
class StoredQuote:
    received_at: datetime
    quote: Quote

    @property
    def spread_bps(self) -> float | None:
        """중간가 대비 스프레드(bp). 한쪽 호가가 비었거나 역전됐으면 None."""
        q = self.quote
        if q.bid <= 0 or q.ask < q.bid:
            return None
        return (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 10_000


@dataclass(frozen=True)
class SymbolSummary:
    symbol: str
    subscribed: bool
    message: str
    quotes: int
    last_received_at: datetime | None
    median_delay_s: float | None
    mean_spread_bps: float | None  # 호가가 유지된 시간으로 가중한 평균


class ConnectionWriter:
    """웹소켓 연결 하나의 기록. 메모리에 모았다가 ``flush`` 때 한 트랜잭션으로 쓴다."""

    def __init__(self, root: Path, started_at: datetime) -> None:
        day = started_at.astimezone(NEW_YORK).date()
        self._us = to_us(started_at)
        self._seq = 0
        self._quotes: list[tuple] = []
        self._raw: list[str] = []
        self._db = sqlite3.connect(_db_path(root, day))
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        with self._db:
            self.conn_id = self._db.execute(
                "INSERT INTO connections (started_us, last_alive_us) VALUES (?, ?)",
                (self._us, self._us),
            ).lastrowid
        raw_dir = root / "raw" / day.isoformat()
        raw_dir.mkdir(parents=True, exist_ok=True)
        self._raw_file = gzip.open(raw_dir / f"conn-{self.conn_id:04d}.tsv.gz", "at",
                                   encoding="utf-8")

    def add_raw(self, received_at: datetime, raw: str) -> None:
        self._us = to_us(received_at)
        self._raw.append(f"{self._us}\t{raw}\n")

    def add_quote(self, received_at: datetime, q: Quote) -> None:
        self._seq += 1
        self._quotes.append((q.symbol, to_us(received_at), self.conn_id, self._seq,
                             int(q.exchange_at.timestamp()), q.bid, q.ask,
                             q.bid_size, q.ask_size))

    def add_subscription(self, at: datetime, symbol: str, ok: bool, message: str) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?,?,?,?)",
                             (self.conn_id, symbol, to_us(at), int(ok), message))

    def flush(self) -> None:
        if not self._raw:
            return
        self._raw_file.writelines(self._raw)
        self._raw_file.flush()
        self._raw.clear()
        with self._db:
            self._db.executemany("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?)", self._quotes)
            self._db.execute("UPDATE connections SET last_alive_us=? WHERE id=?",
                             (self._us, self.conn_id))
        self._quotes.clear()

    def close(self, reason: str) -> None:
        self.flush()
        with self._db:
            self._db.execute("UPDATE connections SET end_reason=? WHERE id=?",
                             (reason, self.conn_id))
        self._raw_file.close()
        self._db.close()


class QuoteStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def open_connection(self, started_at: datetime) -> ConnectionWriter:
        self.root.mkdir(parents=True, exist_ok=True)
        return ConnectionWriter(self.root, started_at)

    def quote_as_of(self, symbol: str, t: datetime) -> StoredQuote | None:
        """``t`` 까지 받은 마지막 호가. 그 뒤 ``t`` 전에 수집이 끊겼으면 None."""
        us = to_us(t)
        with self._read(_day(t)) as db:
            if db is None:
                return None
            row = db.execute(
                """SELECT q.*, c.last_alive_us FROM quotes q
                   JOIN connections c ON c.id = q.conn_id
                   WHERE q.symbol=? AND q.recv_us<=?
                   ORDER BY q.recv_us DESC, q.conn_id DESC, q.seq DESC LIMIT 1""",
                (symbol, us),
            ).fetchone()
        if row is None or row["last_alive_us"] < us:
            return None
        return _stored(row)

    def quotes(self, symbol: str, day: date) -> Iterator[StoredQuote]:
        """미국 동부 날짜 하루의 호가를 받은 순서대로 돌려준다."""
        with self._read(day) as db:
            if db is None:
                return
            for row in db.execute(
                "SELECT * FROM quotes WHERE symbol=? ORDER BY recv_us, conn_id, seq", (symbol,)
            ):
                yield _stored(row)

    def connections(self, day: date) -> list[tuple[datetime, datetime, str | None]]:
        """(시작, 마지막 수신, 종료 사유). 수집 공백을 확인할 때 쓴다."""
        with self._read(day) as db:
            if db is None:
                return []
            return [(from_us(r["started_us"]), from_us(r["last_alive_us"]), r["end_reason"])
                    for r in db.execute("SELECT * FROM connections ORDER BY id")]

    def summary(self, day: date) -> list[SymbolSummary]:
        with self._read(day) as db:
            if db is None:
                return []
            # 종목별 마지막 구독 결과
            subs = db.execute(
                """SELECT symbol, ok, message, MAX(conn_id) FROM subscriptions
                   GROUP BY symbol ORDER BY symbol""").fetchall()
            alive = dict(db.execute("SELECT id, last_alive_us FROM connections").fetchall())
            return [self._summarize(db, s, alive) for s in subs]

    @staticmethod
    def _summarize(db: sqlite3.Connection, sub: sqlite3.Row,
                   alive: dict[int, int]) -> SymbolSummary:
        delays: list[float] = []
        weighted = held = 0.0
        prev: sqlite3.Row | None = None

        def hold(row: sqlite3.Row, until_us: int) -> None:
            nonlocal weighted, held
            bps = _stored(row).spread_bps
            if bps is not None:
                weighted += bps * (until_us - row["recv_us"])
                held += until_us - row["recv_us"]

        for row in db.execute(
            "SELECT * FROM quotes WHERE symbol=? ORDER BY recv_us, conn_id, seq", (sub["symbol"],)
        ):
            delays.append(row["recv_us"] / 1e6 - row["exchange_s"])
            if prev is not None:
                same = prev["conn_id"] == row["conn_id"]
                hold(prev, row["recv_us"] if same else alive[prev["conn_id"]])
            prev = row
        if prev is not None:
            hold(prev, alive[prev["conn_id"]])
        return SymbolSummary(
            symbol=sub["symbol"], subscribed=bool(sub["ok"]), message=sub["message"],
            quotes=len(delays),
            last_received_at=from_us(prev["recv_us"]) if prev is not None else None,
            median_delay_s=median(delays) if delays else None,
            mean_spread_bps=weighted / held if held else None,
        )

    def _read(self, day: date) -> "closing[sqlite3.Connection] | _Missing":
        path = _db_path(self.root, day)
        if not path.exists():
            return _Missing()
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        return closing(db)


class _Missing:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


def _day(t: datetime) -> date:
    return t.astimezone(NEW_YORK).date()


def _db_path(root: Path, day: date) -> Path:
    return root / f"quotes-{day.isoformat()}.sqlite"


def _stored(row: sqlite3.Row) -> StoredQuote:
    return StoredQuote(from_us(row["recv_us"]), Quote(
        symbol=row["symbol"], exchange_at=from_us(row["exchange_s"] * 1_000_000),
        bid=row["bid_e4"], ask=row["ask_e4"],
        bid_size=row["bid_size"], ask_size=row["ask_size"],
    ))
