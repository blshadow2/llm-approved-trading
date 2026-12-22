import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import websockets

from llmtrade.quotes import Quote, QuoteStore
from llmtrade.quotes.collector import Collector, Config, session_window
from llmtrade.quotes.kis import NEW_YORK, QuoteFormatError, parse_control, parse_quotes

UTC = timezone.utc
T0 = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)  # 10:00 ET
SEC = timedelta(seconds=1)


def row(symbol="SPY", bid="680.1200", ask="680.1300", local="20261222^100000", extra=0):
    head = f"DAMS{symbol}^{symbol}^4^{local}^20261223^000000^500^700^0^0^{bid}^{ask}^300^400^0^0"
    return head + "^0" * extra


# --- 메시지 해석 ---------------------------------------------------------------

@pytest.mark.parametrize("extra", [0, 54])  # 1호가만 / 공식 예제의 10호가 열 전체(71개)
def test_parse_level1(extra):
    [q] = parse_quotes(f"0|HDFSASP0|001|{row(extra=extra)}")
    assert q == Quote("SPY", T0, 6801200, 6801300, 300, 400)


def test_parse_multiple_records():
    got = parse_quotes(f"0|HDFSASP0|002|{row()}^{row('XLK')}")
    assert [q.symbol for q in got] == ["SPY", "XLK"]


@pytest.mark.parametrize("raw", [
    "0|HDFSASP0|001|a^b",
    "0|HDFSCNT0|001|" + row(),
    "0|HDFSASP0|002|" + row(),
    "0|HDFSASP0|001|" + row(bid=""),
    "0|HDFSASP0|001|" + row(bid="1.00001"),
])
def test_malformed_quote_rejected(raw):
    with pytest.raises(QuoteFormatError):
        parse_quotes(raw)


def test_parse_control():
    assert parse_control('{"header":{"tr_id":"PINGPONG","datetime":"x"}}').is_ping
    bad = parse_control(json.dumps({"header": {"tr_id": "HDFSASP0", "tr_key": "DAMSSPY"},
                                    "body": {"rt_cd": "1", "msg1": "invalid approval"}}))
    assert not bad.ok and bad.tr_key == "DAMSSPY"


# --- 수집 구간 -----------------------------------------------------------------

def et(*args):
    return datetime(*args, tzinfo=NEW_YORK)


@pytest.mark.parametrize("now, start", [
    (et(2026, 12, 22, 8, 0), et(2026, 12, 22, 9, 25)),
    (et(2026, 12, 22, 12, 0), et(2026, 12, 22, 9, 25)),
    (et(2026, 12, 22, 16, 5), et(2026, 12, 23, 9, 25)),
    (et(2026, 12, 18, 17, 0), et(2026, 12, 21, 9, 25)),  # 금요일 → 월요일
    (et(2026, 3, 6, 17, 0), et(2026, 3, 9, 9, 25)),      # 서머타임 시작을 건너는 주말
])
def test_session_window(now, start):
    assert session_window(now.astimezone(UTC))[0] == start


def test_symbol_limit():
    with pytest.raises(ValueError):
        Config("k", "s", symbols={f"S{i}": "NAS" for i in range(41)})
    assert "s3cret" not in repr(Config("k", "s3cret"))


# --- 저장과 시점 조회 -----------------------------------------------------------

def quote(bid, ask, at=T0, symbol="SPY"):
    return Quote(symbol, at, bid, ask, 1, 1)


def write(store, start, items, last=None):
    """items: (수신 시각, Quote). last: 마지막 PINGPONG 시각."""
    w = store.open_connection(start)
    w.add_subscription(start, "SPY", True, "SUBSCRIBE SUCCESS")
    for t, q in items:
        w.add_raw(t, "x")
        w.add_quote(t, q)
    if last is not None:
        w.add_raw(last, "ping")
    w.close("test")


def test_as_of_uses_receive_time(tmp_path):
    store = QuoteStore(tmp_path)
    recv = T0 + timedelta(milliseconds=700)  # 거래소 시각은 초 단위로 잘려 T0
    write(store, T0 - SEC, [(recv, quote(100, 102))], last=T0 + 10 * SEC)
    assert store.quote_as_of("SPY", T0 + timedelta(milliseconds=500)) is None
    assert store.quote_as_of("SPY", recv).quote.bid == 100
    assert store.quote_as_of("SPY", T0 + 10 * SEC).quote.bid == 100  # 변화 없음은 유효
    assert store.quote_as_of("XLK", T0 + SEC) is None


def test_as_of_does_not_bridge_outage(tmp_path):
    store = QuoteStore(tmp_path)
    write(store, T0, [(T0, quote(100, 102))], last=T0 + 5 * SEC)
    write(store, T0 + 60 * SEC, [(T0 + 70 * SEC, quote(200, 202))])
    assert store.quote_as_of("SPY", T0 + 5 * SEC) is not None
    assert store.quote_as_of("SPY", T0 + 30 * SEC) is None
    assert store.quote_as_of("SPY", T0 + 65 * SEC) is None  # 재접속했지만 새 호가 전
    assert store.quote_as_of("SPY", T0 + 70 * SEC).quote.bid == 200


def test_summary_weights_spread_by_time_and_skips_outage(tmp_path):
    store = QuoteStore(tmp_path)
    write(store, T0, [
        (T0, quote(9999, 10001)),            # 2bp, 9초 유지
        (T0 + 9 * SEC, quote(9995, 10005)),  # 10bp, 1초 유지 후 끊김
    ], last=T0 + 10 * SEC)
    write(store, T0 + 1000 * SEC, [(T0 + 1000 * SEC, quote(0, 10005))])  # 매수호가 없음
    [s] = store.summary(T0.astimezone(NEW_YORK).date())
    assert s.quotes == 3
    assert s.mean_spread_bps == pytest.approx((2 * 9 + 10 * 1) / 10)


# --- 가짜 KIS 서버로 수집기 전체 실행 ---------------------------------------------

class FakeKis:
    """접속키 발급(HTTP)과 실시간 호가(웹소켓)를 흉내 낸다."""

    def __init__(self, *, reject=(), drop_first=False, silent=False):
        self.reject, self.drop_first, self.silent = reject, drop_first, silent
        self.connections = 0
        self.pongs = 0
        self.approval_body = None

    async def __aenter__(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                fake.approval_body = json.loads(
                    self.rfile.read(int(self.headers["content-length"])))
                body = b'{"approval_key":"fake-approval"}'
                self.send_response(200 if self.path == "/oauth2/Approval" else 404)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self._http = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        self._ws = await websockets.serve(self._serve, "127.0.0.1", 0, ping_interval=None)
        self.rest_url = f"http://127.0.0.1:{self._http.server_port}"
        self.ws_url = f"ws://127.0.0.1:{self._ws.sockets[0].getsockname()[1]}/tryitout"
        return self

    async def __aexit__(self, *exc):
        self._ws.close()
        await self._ws.wait_closed()
        self._http.shutdown()
        self._http.server_close()

    async def _serve(self, ws):
        self.connections += 1
        n = self.connections
        async for text in ws:
            if self.silent:
                continue
            msg = json.loads(text)
            assert msg["header"]["approval_key"] == "fake-approval"
            key = msg["body"]["input"]["tr_key"]
            symbol = key[4:]
            ok = symbol not in self.reject
            await ws.send(json.dumps({
                "header": {"tr_id": "HDFSASP0", "tr_key": key, "encrypt": "N"},
                "body": {"rt_cd": "0" if ok else "1",
                         "msg1": "SUBSCRIBE SUCCESS" if ok else "NOT FOUND"}}))
            if not ok:
                continue
            now = datetime.now(NEW_YORK).strftime("%Y%m%d^%H%M%S")
            await ws.send(f"0|HDFSASP0|001|{row(symbol, local=now)}")
            ping = '{"header":{"tr_id":"PINGPONG","datetime":"20261222100000"}}'
            await ws.send(ping)
            if self.drop_first and n == 1:
                await ws.close()
                return

    def config(self, **kw):
        return Config("key", "secret", rest_url=self.rest_url, ws_url=self.ws_url,
                      ignore_hours=True, **kw)


async def run_until(collector, condition, timeout=15):
    task = asyncio.create_task(collector.run())
    try:
        async with asyncio.timeout(timeout):
            while not condition():
                assert not task.done(), task.exception()
                await asyncio.sleep(0.05)
    finally:
        collector.stop()
        await task


def today():
    return datetime.now(NEW_YORK).date()


def subscribed(store):
    try:
        return store.summary(today())
    except sqlite3.OperationalError:  # 다른 프로세스가 테이블을 만드는 중
        return []


def test_collects_all_symbols_and_reports_rejection(tmp_path):
    async def scenario():
        async with FakeKis(reject={"XLK"}) as fake:
            store = QuoteStore(tmp_path)
            await run_until(Collector(fake.config(), store),
                            lambda: sum(s.quotes for s in store.summary(today())) >= 11)
            assert fake.approval_body == {"grant_type": "client_credentials",
                                          "appkey": "key", "secretkey": "secret"}
        by_symbol = {s.symbol: s for s in store.summary(today())}
        assert len(by_symbol) == 12
        assert not by_symbol["XLK"].subscribed and by_symbol["XLK"].quotes == 0
        assert by_symbol["SPY"].quotes == 1 and by_symbol["SPY"].median_delay_s < 5
        assert store.connections(today())[0][2] == "중지 요청"
    asyncio.run(scenario())


def test_reconnects_and_resubscribes(tmp_path):
    async def scenario():
        async with FakeKis(drop_first=True) as fake:
            store = QuoteStore(tmp_path)
            await run_until(Collector(fake.config(symbols={"SPY": "AMS"}), store),
                            lambda: len(list(store.quotes("SPY", today()))) >= 2)
            assert fake.connections == 2
            assert "ConnectionClosed" in store.connections(today())[0][2]
    asyncio.run(scenario())


def test_silent_connection_is_replaced(tmp_path):
    async def scenario():
        async with FakeKis(silent=True) as fake:
            cfg = fake.config(symbols={"SPY": "AMS"}, idle_timeout=timedelta(seconds=1))
            await run_until(Collector(cfg, QuoteStore(tmp_path)), lambda: fake.connections >= 2)
    asyncio.run(scenario())


def test_all_rejected_backs_off_and_retries(tmp_path):
    async def scenario():
        async with FakeKis(reject={"SPY"}) as fake:
            store = QuoteStore(tmp_path)
            await run_until(Collector(fake.config(symbols={"SPY": "AMS"}), store),
                            lambda: fake.connections >= 2)
            assert "모든 구독이 거절" in store.connections(today())[0][2]
    asyncio.run(scenario())


def test_cli_collect_flushes_on_sigterm(tmp_path):
    async def scenario():
        async with FakeKis() as fake:
            env = os.environ | {"KIS_APP_KEY": "key", "KIS_APP_SECRET": "s3cret",
                                "KIS_REST_URL": fake.rest_url, "KIS_WS_URL": fake.ws_url,
                                "QUOTES_DIR": str(tmp_path)}
            proc = subprocess.Popen(
                [sys.executable, "-m", "llmtrade.quotes", "collect", "--ignore-hours",
                 "--symbols", "SPY:AMS,AAPL:NAS"],
                env=env, stderr=subprocess.PIPE, text=True)
            store = QuoteStore(tmp_path)
            deadline = time.monotonic() + 15
            while len(subscribed(store)) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            proc.send_signal(signal.SIGTERM)
            _, err = await asyncio.to_thread(proc.communicate, timeout=10)
        assert proc.returncode == 0, err
        assert "s3cret" not in err and "fake-approval" not in err
        assert len(list(store.quotes("AAPL", today()))) == 1
        out = subprocess.run([sys.executable, "-m", "llmtrade.quotes", "status"], env=env,
                             capture_output=True, text=True, check=True).stdout
        assert "SPY" in out and "중지 요청" in out
        raw = list((tmp_path / "raw").rglob("*.tsv.gz"))
        assert len(raw) == 1
    asyncio.run(scenario())
