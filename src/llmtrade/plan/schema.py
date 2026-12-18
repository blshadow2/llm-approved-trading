"""투자계획 스키마(실험 1의 출력 양식).

연구 설계 문서의 '입력과 출력' 표를 그대로 옮긴다.

- 거시 판단: 현재 결정, 향후 정책 경로, 물가·성장·고용 해석, 시장 예상 대비 변화
- 업종 방향: 11개 GICS 업종 각각에 확대·중립·축소와 근거
- 판단 근거: 원문·기사 ID와 위치, 정책→업종 경로, 반대 근거, 판단 수정 조건
- 운영 정보: 입력 기준시각, 신규 진입 유효기간, 최대 보유 2거래일, 직전 계획 버전
"""

from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_HOLDING_TRADING_DAYS = 2


class Sector(str, Enum):
    """GICS 11개 업종."""

    ENERGY = "energy"
    MATERIALS = "materials"
    INDUSTRIALS = "industrials"
    CONSUMER_DISCRETIONARY = "consumer_discretionary"
    CONSUMER_STAPLES = "consumer_staples"
    HEALTH_CARE = "health_care"
    FINANCIALS = "financials"
    INFORMATION_TECHNOLOGY = "information_technology"
    COMMUNICATION_SERVICES = "communication_services"
    UTILITIES = "utilities"
    REAL_ESTATE = "real_estate"


class Direction(str, Enum):
    """벤치마크 업종 비중 대비 방향. 계산식의 d_s 값으로 변환된다."""

    OVERWEIGHT = "overweight"   # 확대, d_s = +1
    NEUTRAL = "neutral"         # 중립, d_s = 0
    UNDERWEIGHT = "underweight"  # 축소, d_s = -1

    @property
    def sign(self) -> int:
        return {"overweight": 1, "neutral": 0, "underweight": -1}[self.value]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Citation(_Strict):
    """입력 자료의 특정 위치를 가리키는 인용."""

    source_id: str = Field(description="시점 잠금 저장소의 레코드 키(발표 원문, 기사 등)")
    locator: str = Field(description="문단 번호나 문장 범위 등 원문 안의 위치")
    quote: str | None = Field(default=None, description="인용한 원문 구절(검증용)")


class Claim(_Strict):
    text: str = Field(min_length=1)
    citations: list[Citation] = Field(min_length=1, description="근거 없는 주장은 허용하지 않는다")


class MacroView(_Strict):
    current_decision: Claim
    policy_path: Claim
    inflation: Claim
    growth: Claim
    employment: Claim
    surprise_vs_expectations: Claim = Field(
        description="발표 전 컨센서스 대비 변화. 컨센서스가 없으면 '확인 불가'로 쓰고 그 사실을 인용"
    )


class SectorView(_Strict):
    sector: Sector
    direction: Direction
    transmission: str = Field(min_length=1, description="정책에서 업종으로 이어지는 경로")
    supporting: list[Claim] = Field(default_factory=list)
    counter_evidence: list[Claim] = Field(default_factory=list)
    revision_conditions: str = Field(min_length=1, description="판단을 바꿀 조건")

    @model_validator(mode="after")
    def _non_neutral_needs_support(self) -> "SectorView":
        if self.direction is not Direction.NEUTRAL and not self.supporting:
            raise ValueError(f"{self.sector.value}: 확대·축소에는 근거가 하나 이상 필요하다")
        return self


class Operational(_Strict):
    input_cutoff: datetime = Field(description="입력 자료 기준시각")
    entry_valid_until: datetime = Field(description="권고 신규 진입 유효기간 끝")
    max_holding_trading_days: int = Field(ge=1, le=MAX_HOLDING_TRADING_DAYS)
    previous_plan_version: str | None = None

    @field_validator("input_cutoff", "entry_valid_until")
    @classmethod
    def _tz_aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("시각에는 시간대가 있어야 한다")
        return v

    @model_validator(mode="after")
    def _order(self) -> "Operational":
        if self.entry_valid_until <= self.input_cutoff:
            raise ValueError("진입 유효기간은 입력 기준시각 이후여야 한다")
        return self


class AuthoringMethod(str, Enum):
    """실험 1의 비교 조건."""

    RULE_BASELINE = "rule_baseline"
    LLM_DIRECT = "llm_direct"
    LLM_EXTRACT_THEN_WRITE = "llm_extract_then_write"
    HUMAN = "human"


class InvestmentPlan(_Strict):
    plan_id: str
    event_id: str = Field(description="예: fomc-2026-12-09")
    method: AuthoringMethod
    model: str | None = Field(default=None, description="LLM 모델 ID(LLM 조건에서 필수)")
    prompt_version: str | None = None
    macro: MacroView
    sectors: list[SectorView]
    operational: Operational

    @model_validator(mode="after")
    def _checks(self) -> "InvestmentPlan":
        seen = [s.sector for s in self.sectors]
        missing = set(Sector) - set(seen)
        dupes = {s for s in seen if seen.count(s) > 1}
        if missing:
            raise ValueError(f"빠진 업종: {sorted(s.value for s in missing)}")
        if dupes:
            raise ValueError(f"중복 업종: {sorted(s.value for s in dupes)}")
        if self.method in (AuthoringMethod.LLM_DIRECT, AuthoringMethod.LLM_EXTRACT_THEN_WRITE):
            if not self.model or not self.prompt_version:
                raise ValueError("LLM 조건은 model 과 prompt_version 을 기록해야 한다")
        return self

    def directions(self) -> dict[Sector, int]:
        """비중 계산기에 넘길 d_s."""
        return {s.sector: s.direction.sign for s in self.sectors}

    def citations(self) -> list[Citation]:
        claims: list[Claim] = [
            self.macro.current_decision, self.macro.policy_path, self.macro.inflation,
            self.macro.growth, self.macro.employment, self.macro.surprise_vs_expectations,
        ]
        for s in self.sectors:
            claims += [*s.supporting, *s.counter_evidence]
        return [c for claim in claims for c in claim.citations]


def unknown_citations(plan: InvestmentPlan, known_source_ids: set[str]) -> list[Citation]:
    """입력 묶음에 없는 자료를 인용한 항목(사실·인용 검증의 첫 단계)."""
    return [c for c in plan.citations() if c.source_id not in known_source_ids]


def export_json_schema(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(InvestmentPlan.model_json_schema(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
