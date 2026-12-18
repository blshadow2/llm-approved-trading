import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from llmtrade.plan.schema import (
    InvestmentPlan, Sector, export_json_schema, unknown_citations,
)

UTC = timezone.utc
CUT = datetime(2026, 1, 28, 19, 5, tzinfo=UTC)


def claim(src="stmt-1"):
    return {"text": "근거", "citations": [{"source_id": src, "locator": "p1"}]}


def plan_dict(**over):
    macro = {k: claim() for k in ["current_decision", "policy_path", "inflation",
                                  "growth", "employment", "surprise_vs_expectations"]}
    sectors = [{"sector": s.value, "direction": "neutral", "transmission": "경로",
                "revision_conditions": "조건"} for s in Sector]
    sectors[0] = {**sectors[0], "direction": "overweight", "supporting": [claim("news-9")]}
    d = {
        "plan_id": "p1", "event_id": "fomc-2026-01-28", "method": "llm_direct",
        "model": "claude-opus-5-5", "prompt_version": "v0",
        "macro": macro, "sectors": sectors,
        "operational": {"input_cutoff": CUT.isoformat(),
                        "entry_valid_until": (CUT + timedelta(days=1)).isoformat(),
                        "max_holding_trading_days": 2},
    }
    d.update(over)
    return d


def test_valid_plan_and_directions():
    p = InvestmentPlan.model_validate(plan_dict())
    d = p.directions()
    assert d[Sector.ENERGY] == 1 and sum(abs(v) for v in d.values()) == 1


def test_missing_sector_rejected():
    d = plan_dict()
    d["sectors"] = d["sectors"][1:]
    with pytest.raises(ValidationError, match="빠진 업종"):
        InvestmentPlan.model_validate(d)


def test_overweight_without_support_rejected():
    d = plan_dict()
    d["sectors"][0]["supporting"] = []
    with pytest.raises(ValidationError, match="근거"):
        InvestmentPlan.model_validate(d)


def test_holding_limit_enforced():
    d = plan_dict()
    d["operational"]["max_holding_trading_days"] = 3
    with pytest.raises(ValidationError):
        InvestmentPlan.model_validate(d)


def test_llm_method_requires_model_version():
    with pytest.raises(ValidationError, match="prompt_version"):
        InvestmentPlan.model_validate(plan_dict(prompt_version=None))


def test_claim_without_citation_rejected():
    d = plan_dict()
    d["macro"]["growth"] = {"text": "근거 없음", "citations": []}
    with pytest.raises(ValidationError):
        InvestmentPlan.model_validate(d)


def test_unknown_citations():
    p = InvestmentPlan.model_validate(plan_dict())
    bad = unknown_citations(p, {"stmt-1"})
    assert [c.source_id for c in bad] == ["news-9"]


def test_committed_json_schema_is_current(tmp_path):
    out = tmp_path / "s.json"
    export_json_schema(out)
    committed = json.loads(open("schemas/investment_plan.schema.json", encoding="utf-8").read())
    assert json.loads(out.read_text(encoding="utf-8")) == committed
