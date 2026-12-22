"""한국투자증권(KIS) 해외주식 실시간호가(HDFSASP0) 프로토콜.

사양은 공식 예제 저장소(github.com/koreainvestment/open-trading-api)를 따른다.

- 미국은 매수·매도 1호가만 무료 실시간으로 제공된다. 2~10호가 열은 있어도 쓰지 않는다.
- 접속키 하나로 등록할 수 있는 실시간 항목은 40건으로 잡는다(공식 예제의 상한).
- 현지 시각(XHMS)은 초 단위라, 같은 초 안의 순서와 지연은 수신 시각으로만 알 수 있다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx

TR_ID = "HDFSASP0"
MAX_SUBSCRIPTIONS = 40
REST_URL = "https://openapi.koreainvestment.com:9443"
WS_URL = "ws://ops.koreainvestment.com:21000/tryitout"

NEW_YORK = ZoneInfo("America/New_York")
PRICE_SCALE = 10_000  # 가격은 0.0001달러 단위 정수로 다룬다

# RSYM SYMB ZDIV XYMD XHMS KYMD KHMS BVOL AVOL BDVL ADVL PBID1 PASK1 VBID1 VASK1 DBID1 DASK1
_LEVEL1_FIELDS = 17


class KisError(RuntimeError):
    """KIS 가 요청을 거절했거나 연결을 쓸 수 없을 때."""


class QuoteFormatError(ValueError):
    """호가 메시지가 사양과 다를 때."""


@dataclass(frozen=True)
class Quote:
    symbol: str
    exchange_at: datetime  # 거래소 현지 시각(초 단위)을 UTC 로 바꾼 값
    bid: int               # 0.0001달러 단위
    ask: int
    bid_size: int
    ask_size: int


@dataclass(frozen=True)
class ControlMessage:
    """구독 응답이나 PINGPONG."""

    tr_id: str
    tr_key: str | None
    ok: bool
    text: str

    @property
    def is_ping(self) -> bool:
        return self.tr_id == "PINGPONG"


async def issue_approval_key(client: httpx.AsyncClient, rest_url: str,
                             app_key: str, app_secret: str) -> str:
    """웹소켓 접속키를 발급한다."""
    res = await client.post(
        f"{rest_url}/oauth2/Approval",
        json={"grant_type": "client_credentials", "appkey": app_key, "secretkey": app_secret},
    )
    if res.status_code != 200:
        raise KisError(f"접속키 발급 실패(HTTP {res.status_code}). 앱키와 시크릿을 확인할 것")
    try:
        return res.json()["approval_key"]
    except (ValueError, KeyError) as e:
        raise KisError("접속키 발급 응답에 approval_key 가 없다") from e


def subscribe_message(approval_key: str, tr_key: str) -> str:
    return json.dumps({
        "header": {"approval_key": approval_key, "custtype": "P", "tr_type": "1",
                   "content-type": "utf-8"},
        "body": {"input": {"tr_id": TR_ID, "tr_key": tr_key}},
    })


def is_data(raw: str) -> bool:
    return raw[:1] in ("0", "1")


def parse_control(raw: str) -> ControlMessage:
    try:
        msg = json.loads(raw)
        header = msg["header"]
        body = msg.get("body") or {}
        text = body.get("msg1", "")
        ok = body.get("rt_cd") == "0" or text == "ALREADY IN SUBSCRIBE"
        return ControlMessage(header["tr_id"], header.get("tr_key"), ok, text)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise QuoteFormatError(f"알 수 없는 제어 메시지: {raw[:200]!r}") from e


def parse_quotes(raw: str) -> list[Quote]:
    """``0|HDFSASP0|건수|필드^필드^...`` 형식의 메시지를 푼다."""
    parts = raw.split("|", 3)
    if len(parts) != 4 or parts[0] != "0" or parts[1] != TR_ID:
        raise QuoteFormatError(f"호가 메시지가 아니다: {raw[:60]!r}")
    fields = parts[3].split("^")
    try:
        count = int(parts[2])
    except ValueError as e:
        raise QuoteFormatError(f"건수가 숫자가 아니다: {parts[2]!r}") from e
    if count < 1 or len(fields) % count or len(fields) // count < _LEVEL1_FIELDS:
        raise QuoteFormatError(f"필드 수가 맞지 않는다: {count}건에 {len(fields)}개")
    width = len(fields) // count
    return [_parse_row(fields[i:i + width]) for i in range(0, len(fields), width)]


def _parse_row(f: list[str]) -> Quote:
    try:
        local = datetime.strptime(f[3] + f[4], "%Y%m%d%H%M%S").replace(tzinfo=NEW_YORK)
        return Quote(
            symbol=f[1],
            exchange_at=local.astimezone(timezone.utc),
            bid=_price(f[11]),
            ask=_price(f[12]),
            bid_size=int(f[13]),
            ask_size=int(f[14]),
        )
    except (ValueError, InvalidOperation) as e:
        raise QuoteFormatError(f"호가 값을 읽을 수 없다: {f[:_LEVEL1_FIELDS]}") from e


def _price(s: str) -> int:
    scaled = Decimal(s) * PRICE_SCALE
    if scaled != scaled.to_integral_value():
        raise ValueError(f"0.0001달러보다 작은 단위의 가격: {s}")
    return int(scaled)
