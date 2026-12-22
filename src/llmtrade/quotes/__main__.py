"""명령줄 실행: ``python -m llmtrade.quotes collect`` / ``status``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
from datetime import date, datetime

from .collector import DEFAULT_SYMBOLS, Collector, Config
from .kis import NEW_YORK, REST_URL, WS_URL
from .store import QuoteStore


def _symbols(text: str) -> dict[str, str]:
    """``SPY:AMS,AAPL:NAS`` 형식."""
    result = {}
    for item in text.split(","):
        symbol, sep, exchange = item.strip().partition(":")
        if not symbol or exchange not in ("NAS", "NYS", "AMS"):
            raise argparse.ArgumentTypeError(f"종목:거래소(NAS, NYS, AMS) 형식이 아니다: {item!r}")
        result[symbol] = exchange
    return result


async def _collect(args: argparse.Namespace) -> None:
    try:
        key, secret = os.environ["KIS_APP_KEY"], os.environ["KIS_APP_SECRET"]
    except KeyError as e:
        raise SystemExit(f"환경 변수 {e.args[0]} 가 필요하다(.env.example 참고)") from None
    collector = Collector(Config(
        app_key=key, app_secret=secret, symbols=args.symbols, ignore_hours=args.ignore_hours,
        rest_url=os.environ.get("KIS_REST_URL", REST_URL),
        ws_url=os.environ.get("KIS_WS_URL", WS_URL),
    ), QuoteStore(args.data))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, collector.stop)
    await collector.run()


def _status(args: argparse.Namespace) -> None:
    store = QuoteStore(args.data)
    day = args.date or datetime.now(NEW_YORK).date()
    connections = store.connections(day)
    if not connections:
        print(f"{day}: 수집 기록 없음")
        return
    print(f"{day} (미국 동부) 연결 {len(connections)}회")
    for start, last, reason in connections:
        print(f"  {_et(start)} ~ {_et(last)}  {reason or '수집 중이거나 비정상 종료'}")
    print(f"{'종목':<6}{'호가 수':>10}{'마지막':>12}{'지연 중앙값':>12}{'평균 스프레드':>14}")
    for s in store.summary(day):
        last = _et(s.last_received_at) if s.last_received_at else "-"
        delay = f"{s.median_delay_s:.1f}초" if s.median_delay_s is not None else "-"
        spread = f"{s.mean_spread_bps:.2f}bp" if s.mean_spread_bps is not None else "-"
        note = "" if s.subscribed else f"  구독 거절: {s.message}"
        print(f"{s.symbol:<6}{s.quotes:>10}{last:>12}{delay:>12}{spread:>14}{note}")


def _et(t: datetime) -> str:
    return t.astimezone(NEW_YORK).strftime("%H:%M:%S")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m llmtrade.quotes")
    parser.add_argument("--data", default=os.environ.get("QUOTES_DIR", "data/quotes"))
    sub = parser.add_subparsers(dest="command", required=True)
    collect = sub.add_parser("collect", help="호가 수집(중지할 때까지 실행)")
    collect.add_argument("--symbols", type=_symbols, default=dict(DEFAULT_SYMBOLS),
                         help="예: SPY:AMS,AAPL:NAS (기본: 업종 ETF 11개와 SPY)")
    collect.add_argument("--ignore-hours", action="store_true",
                         help="정규장 시간이 아니어도 바로 접속(연결 확인용)")
    status = sub.add_parser("status", help="하루치 수집 결과 확인")
    status.add_argument("--date", type=date.fromisoformat, help="미국 동부 날짜(기본: 오늘)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.command == "collect":
        asyncio.run(_collect(args))
    else:
        _status(args)


if __name__ == "__main__":
    main()
