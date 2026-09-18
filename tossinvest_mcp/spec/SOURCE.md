# 스펙 출처 및 버전 고정(pin)

`openapi.json`과 `overview.md`는 토스증권이 공식 배포하는 **권위 있는 원본**을 그대로 vendor 한 것이다.
직접 생성/가공하지 않으며, `openapi.json` 한 개가 **REST 문서이자 MCP 툴 생성 엔진**이다.
이 `SOURCE.md`는 프로젝트에서 관리하는 출처·호환성 기록이다.

## 런타임 null 허용 호환성

2026-09-18의 실제 읽기 검증에서 `SINGLE` 조건주문 응답의 `second: null`이
OpenAPI 3.1 출력 검증에서 거부되는 것을 확인했다. v1.2.17의 해당 속성은 `allOf`에
레거시 `nullable: true`를 사용한다. `load_spec()`는 원본 파일을 바꾸지 않고 메모리에서
기존 제약 전체와 null의 `anyOf`로 변환한다. 대상은 component schema이며 현재 발견된
선언은 `ConditionalOrderCreateRequest`, `ConditionalOrderModifyRequest`,
`ConditionalOrderDetailResponse`의 `second` 세 곳이다. 설명·필수값·비-null 제약을 유지하고
예제와 기본값 데이터는 변환하지 않는다. 기존 계좌 헤더 보정 이외의 다른 원본 내용은 유지한다.

## 고정 버전

- **토스증권 Open API `v1.2.17`** (OpenAPI `3.1.0`)
- 33 paths / 36 operations / 90 schemas, server `https://openapi.tossinvest.com`
- 원본 재취득·검증일: **2026-09-17**. 검색 엔진의 문서 캐시가 아닌 canonical URL 직접 응답 기준.
- 읽기 전용 MCP 도구 32개(REST 조회 29 + 계산형 분석 3). 거래 활성화 시 주문 변경 6개를 더해 38개.
  인증 operation은 도구로 노출하지 않는다.

원본과 동봉 파일의 SHA-256 일치를 확인했다:

| 파일 | SHA-256 |
|------|---------|
| `openapi.json` | `791082da4cb379117ed9fdc29a45bd42746f7a1aec368da1e9f4e1f3bfbff5b4` |
| `overview.md` | `d0f63ff1a8e7ff24b762ab465f1a46ebba207689012fa815ef0d5009b564f44f` |

## 파일과 원본 URL 매핑

| 파일 | 원본 URL | 용도 |
|------|----------|------|
| `openapi.json` | https://openapi.tossinvest.com/openapi-docs/latest/openapi.json | canonical REST 스펙. `FastMCP.from_openapi()` 입력 + 레퍼런스 |
| `overview.md` | https://openapi.tossinvest.com/openapi-docs/overview.md | 인증 흐름 / rate-limit 티어 / 에러 카탈로그 / 웹소켓 연동 안내 |

사람이 읽는 상세 레퍼런스(자동 생성본)는 vendor 하지 않고 링크로 대체한다:
- API/모델 레퍼런스 인덱스: https://openapi.tossinvest.com/openapi-docs/latest/api-reference/README.md
- 인터랙티브 문서(SPA): https://developers.tossinvest.com/docs
- 실시간 웹소켓의 별도 AsyncAPI 3.0 스펙: https://openapi.tossinvest.com/openapi-docs/latest/asyncapi.json

**지원 범위**: 이 MCP 서버는 REST API와 계산형 분석 도구를 제공한다. 원본 개요에 웹소켓 안내가
있더라도 실시간 구독·연결 유지·이벤트 스트리밍이 구현된 것은 아니다. AsyncAPI는 REST 도구
생성 입력에 포함하지 않는다. 개요의 목록·요약보다 구체적인 REST 계약은 `openapi.json`을 따른다.

## v1.2.5 → v1.2.17 호환성 검토

27 → 33 paths, 30 → 36 operations, 72 → 90 schemas. 삭제된 경로는 없다.
설명·예제를 제외한 기존 operation 구조는 유지되며, 기존 스키마의 구조 변경은
`OrderCreateRequest` 수량 주문의 `timeInForce` enum에 `OPG`가 추가된 것이다.

| 변경 | 프로젝트 반영 |
|------|---------------|
| 마켓별 전체 종목 조회 `listStocks` | `market`·`status`·`securityType`·`commonShare` 필터를 포함해 REST 도구 자동 생성 |
| 국내 수급 조회 5종 | `getStockInvestorTrading`, `getStockProgramTrades`, `getStockShortSelling`, `getStockCreditTrades`, `getStockSecuritiesLending` 자동 생성. `count`·`until` 페이지네이션과 잠정치/null 응답 검증 |
| 국내 시가단일가 `timeInForce=OPG` | 생성 도구 입력 스키마에 반영. 거래 기본 비활성 및 변경 도구 6개 게이팅 유지 |
| 국내 영문·숫자 종목코드(예: `0101N0`) | 분석 도구 설명 수정. 숫자가 섞인 모호한 티커는 종목 정보의 통화로 미국 여부를 확인하고, 실패 시 갭 휴리스틱으로 폴백 |
| 분봉 timestamp는 종료 시각, 일봉은 현지 자정 | 분봉 세션 선택을 `start < timestamp <= end`로 보정. `session_start`는 첫 분봉의 실제 시작 시각을 반환하며, 세션 완전성·VWAP·경계에서의 자동 세션 선택을 회귀 검증 |
| 소수점 수량/금액 주문 마감은 정규장 종료 1시간 전 | 주문 설명 및 에러 예제를 원본 그대로 갱신 |
| 수수료율은 소수 비율(`0.00015` = 0.015%) | 스키마 설명·예제의 잘못된 백분율 안내 갱신 |
| Rate Limits 및 에러 안내 | 신규 `STOCK_ALL`·`STOCK_TRADING_TREND`, 변경된 시세/차트/주문 한도, `token-revoked`, 반대 방향 대기 주문 오류의 409 안내를 동봉 문서에 반영 |

## 갱신 방법

토스가 스펙을 올리면 아래로 재취득하고, **diff를 리뷰한 뒤 커밋**한다(런타임 자동 fetch 금지):

```bash
uv run python scripts/refresh_spec.py
uv run pytest -m "not e2e"
uv run ruff check .
uv run ruff format --check .
uv run pyright
```

버전이 바뀌면 이 문서의 버전·개수·검증일·해시와 계약 회귀 테스트도 함께 갱신할 것.
실거래 검증은 자동으로 수행하지 않는다.
