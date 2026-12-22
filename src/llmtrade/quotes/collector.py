"""호가 수집기. 미국 정규장 시간에 KIS 웹소켓에 붙어 호가를 저장한다."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone

import httpx
import websockets

from . import kis
from .kis import NEW_YORK, KisError, QuoteFormatError
from .store import ConnectionWriter, QuoteStore

log = logging.getLogger(__name__)

# 1차 대상: 업종 ETF 11개와 SPY. 모두 NYSE Arca 상장이라 KIS 의 AMS(아멕스)로
# 가정했다. 코드가 틀리면 구독은 돼도 호가가 오지 않아 경고가 남는다.
DEFAULT_SYMBOLS = {s: "AMS" for s in (
    "SPY", "XLB", "XLC", "XLE", "XLF", "XLI", "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY")}

# 정규장(09:30~16:00) 앞뒤로 5분씩 여유를 둔다. 조기 마감일과 휴장일에는 호가가 오지 않을 뿐이다.
OPEN = time(9, 25)
CLOSE = time(16, 5)

_FLUSH_EVERY = timedelta(seconds=1)
_NO_QUOTE_WARNING = timedelta(minutes=5)
_MAX_BACKOFF = 60.0


@dataclass(frozen=True)
class Config:
    app_key: str = field(repr=False)
    app_secret: str = field(repr=False)
    symbols: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SYMBOLS))  # 종목 → 거래소
    rest_url: str = kis.REST_URL
    ws_url: str = kis.WS_URL
    idle_timeout: timedelta = timedelta(seconds=60)  # PINGPONG 까지 포함해 아무것도 안 오는 시간
    ignore_hours: bool = False

    def __post_init__(self) -> None:
        if not 0 < len(self.symbols) <= kis.MAX_SUBSCRIPTIONS:
            raise ValueError(f"종목은 1~{kis.MAX_SUBSCRIPTIONS}개여야 한다: {len(self.symbols)}개")


def session_window(now: datetime) -> tuple[datetime, datetime]:
    """지금 진행 중이거나 다음에 올 수집 구간(평일 09:25~16:05, 미국 동부)."""
    day = now.astimezone(NEW_YORK).date()
    while True:
        end = datetime.combine(day, CLOSE, NEW_YORK)
        if day.weekday() < 5 and now < end:
            return datetime.combine(day, OPEN, NEW_YORK), end
        day += timedelta(days=1)


class Collector:
    def __init__(self, config: Config, store: QuoteStore) -> None:
        self._config = config
        self._store = store
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            now = _now()
            start, end = self._window(now)
            if now < start:
                log.info("다음 수집 시작: %s", start.isoformat())
                await self._sleep((start - now).total_seconds())
                continue
            try:
                await self._collect_until(end)
                backoff = 1.0
            except (KisError, httpx.HTTPError, websockets.WebSocketException, OSError) as e:
                if _now() - now > timedelta(minutes=1):
                    backoff = 1.0  # 한동안 잘 붙어 있었으면 처음부터 다시 센다
                log.warning("연결 끊김(%s: %s). %.0f초 뒤 재접속", type(e).__name__, e, backoff)
                await self._sleep(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF)

    def _window(self, now: datetime) -> tuple[datetime, datetime]:
        if not self._config.ignore_hours:
            return session_window(now)
        # 날짜별 파일에 맞춰 동부 자정에 연결을 새로 연다
        tomorrow = now.astimezone(NEW_YORK).date() + timedelta(days=1)
        return now, datetime.combine(tomorrow, time(0), NEW_YORK)

    async def _sleep(self, seconds: float) -> None:
        # 한 번에 오래 자면 절전·시계 보정 뒤 깨는 시각이 어긋나므로 1분마다 다시 계산한다
        try:
            await asyncio.wait_for(self._stop.wait(), min(seconds, 60))
        except TimeoutError:
            pass

    async def _collect_until(self, end: datetime) -> None:
        cfg = self._config
        async with httpx.AsyncClient(timeout=10) as client:
            approval_key = await kis.issue_approval_key(
                client, cfg.rest_url, cfg.app_key, cfg.app_secret)
        # KIS 는 자체 PINGPONG 을 쓰므로 라이브러리의 ping 은 끈다(공식 예제와 같음)
        async with websockets.connect(cfg.ws_url, ping_interval=None, max_queue=None) as ws:
            writer = self._store.open_connection(_now())
            # 구독을 보내는 동안에도 받은 호가의 수신 시각이 밀리지 않게 따로 돌린다
            sender = asyncio.create_task(self._subscribe(ws, approval_key))
            reason = "비정상 종료"
            try:
                reason = await self._receive(ws, writer, end)
            except Exception as e:
                reason = f"{type(e).__name__}: {e}"
                raise
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                writer.close(reason)
        log.info("수집 종료: %s", reason)

    async def _subscribe(self, ws: websockets.ClientConnection, approval_key: str) -> None:
        for symbol, exchange in self._config.symbols.items():
            await ws.send(kis.subscribe_message(approval_key, f"D{exchange}{symbol}"))
            await asyncio.sleep(0.1)

    async def _receive(self, ws: websockets.ClientConnection, writer: ConnectionWriter,
                       end: datetime) -> str:
        """구간이 끝나거나 중지 요청이 올 때까지 받는다. 종료 사유를 돌려준다."""
        by_key = {f"D{ex}{sym}": sym for sym, ex in self._config.symbols.items()}
        acks: dict[str, bool] = {}
        unseen = set(self._config.symbols)
        started = last_message = last_flush = _now()
        warned = False
        while True:
            now = _now()
            if self._stop.is_set():
                return "중지 요청"
            if now >= end:
                return "수집 구간 종료"
            if now - last_message > self._config.idle_timeout:
                raise KisError(f"{self._config.idle_timeout.total_seconds():.0f}초 동안 수신 없음")
            if now - last_flush >= _FLUSH_EVERY:
                writer.flush()
                last_flush = now
            if not warned and unseen and now - started > _NO_QUOTE_WARNING:
                warned = True
                log.warning("호가가 한 건도 없는 종목: %s (휴장일이 아니면 거래소 코드 확인)",
                            ", ".join(sorted(unseen)))
            try:
                raw = await asyncio.wait_for(ws.recv(decode=True), 1)
            except TimeoutError:
                continue
            received_at = last_message = _now()
            writer.add_raw(received_at, raw)
            try:
                if kis.is_data(raw):
                    for q in kis.parse_quotes(raw):
                        writer.add_quote(received_at, q)
                        unseen.discard(q.symbol)
                    continue
                msg = kis.parse_control(raw)
            except QuoteFormatError as e:
                log.error("%s", e)  # 원본은 이미 남겼으므로 수집은 계속한다
                continue
            if msg.is_ping:
                await ws.pong(raw)
            elif msg.tr_key in by_key:
                symbol = by_key[msg.tr_key]
                acks[symbol] = msg.ok
                writer.add_subscription(received_at, symbol, msg.ok, msg.text)
                if not msg.ok:
                    log.error("%s 구독 거절: %s", symbol, msg.text)
                if len(acks) == len(by_key):
                    if not any(acks.values()):
                        raise KisError(f"모든 구독이 거절됐다: {msg.text}")
                    log.info("구독 %d/%d건 완료", sum(acks.values()), len(acks))
            else:
                log.warning("KIS 메시지: %s", msg.text)


def _now() -> datetime:
    return datetime.now(timezone.utc)
