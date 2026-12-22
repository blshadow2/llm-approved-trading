# llm-approved-trading

LLM이 거시 발표와 기사로 업종 방향을 작성하고, 사람이 검토·승인한 계획 안에서만
지표 기반 알고리즘이 S&P 500 종목을 1~2거래일 단기 매매하는 시스템.

- 구축 계획: https://claude.ai/artifact/VqAZ2iZX1ZPRrqMwUDFotn
- 연구 설계: [docs/research-design.md](docs/research-design.md)
- 단계: 0 기반 구축 → 1a 업종 ETF 11개+SPY 백테스트 → 1b S&P 500 확장 → 2 승인형 모의주문 → 3 소액 실집행
- 표본: 2019–2022 학습, 2023 선택, 2024 보정, 2025 최종 검증(시세는 2018년부터)

## 현재 들어 있는 것 (0단계 1차)

| 모듈 | 내용 |
| --- | --- |
| `llmtrade.pit` | 시점 잠금 저장소. 모든 레코드에 공개·수집 시각과 버전, `as_of(t)` 뷰는 t 이후 정보를 돌려주지 않음 |
| `llmtrade.plan.schema` | 실험 1 투자계획 양식(거시 판단, 11개 업종 방향, 인용, 운영 정보)과 검증 |
| `llmtrade.events.fomc` | Fed 일정 페이지에서 정례 FOMC 회의와 성명서·기자회견 시각 추출 |
| `llmtrade.quotes` | KIS 실시간 1호가 수집 서버와 시점 조회. 실행 방법은 [docs/quote-collector.md](docs/quote-collector.md) |
| `schemas/investment_plan.schema.json` | LLM 구조화 출력에 쓰는 JSON Schema(테스트가 최신 여부 확인) |

## 개발

```bash
uv venv && uv pip install -e '.[dev]'
pytest

docker compose --profile test run --rm --build test   # 도커에서 테스트
```

실제 주문이나 계좌 연결 코드는 없다. 실험 설정은 탐색 전에 `docs/preregistration/` 에 기록한다.
