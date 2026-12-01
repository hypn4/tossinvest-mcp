# 스펙 출처 및 버전 고정(pin)

`openapi.json`과 `overview.md`는 토스증권이 공식 배포한 파일을 예제까지 원본 그대로
보관합니다. `openapi.json`은 REST 참조 문서이자 FastMCP `OpenAPIProvider`의 입력입니다.
이 `SOURCE.md`는 프로젝트의 출처·호환성 기록입니다.

## 원본과 런타임 계약은 어떻게 다른가요?

원본 파일은 재취득할 때만 교체합니다. 다음 호환성 보정은 메모리의 스키마에만
적용하며 공식 예제와 기본값 데이터는 변경하지 않습니다.

- **조건주문의 `null`**: 공식 스펙의 레거시 `nullable: true` 때문에 원래는 `SINGLE` 조건주문의
  `second: null` 응답이 OpenAPI 3.1 출력 검증에서 거부됐습니다. `load_spec()`는
  `ConditionalOrderCreateRequest`, `ConditionalOrderModifyRequest`,
  `ConditionalOrderDetailResponse`의 `second`에 기존 제약 전체와 `null`의 `anyOf`를
  적용합니다. 필수값·enum·비-null 객체 검증은 유지합니다.
- **`createOrder` 입력**: 생성된 `body`의 `oneOf` 분기와 동시 지정 금지 제약을 적용합니다.
  서버는 `quantity`와 `orderAmount` 중 정확히 하나만 허용하고 HTTP 요청 전에 검증합니다.
- **계좌 헤더**: 필수 헤더를 숫자로만 구성된 문자열로 받습니다. 기본 계좌가 있는 서버에서만
  계좌가 필요한 도구의 `X-Tossinvest-Account` 인자를 생략할 수 있습니다. 명시한 값이
  우선하며, 기본 계좌 번호는 도구 스키마에 싣지 않습니다. 자체 관리 클라이언트는
  계좌가 필요한 요청에만 기본값을 적용하며, 외부 주입 클라이언트의 공통 헤더는
  변경하지 않습니다. MCP 요청의 HTTP 헤더를 토스 API로 암묵적으로 전달하지 않습니다.
- **`getStocks` 출력**: 공식 국내 ETF 예제에서 `englishName`이 생략됩니다. 이에 맞춰
  `securityType: "ETF"`인 항목에서만 이 필드의 생략을 허용합니다. 값이 있으면 문자열로,
  ETF가 아닌 항목에서는 기존 필수 문자열로 검증합니다. 다른 필드·도구에는 예외를
  적용하지 않습니다.

REST 입력 검증에는 런타임 의존성인 `jsonschema`를 사용합니다. `strict_input_validation=True`로
정의되지 않은 최상위 인자도 거부합니다. 출력 스키마를 비활성화하거나 응답 데이터를 보정해
예외를 처리하지 않습니다.

## 어떤 버전을 고정했나요?

- **토스증권 Open API `v1.2.31`** (OpenAPI `3.1.0`)
- 40 paths / 43 operations / 109 schemas, server `https://openapi.tossinvest.com`
- 원본 재취득·검증일: **2026-12-01**. 검색 엔진의 문서 캐시가 아닌 canonical URL 직접 응답 기준.
- 읽기 전용 MCP 도구 39개(REST 조회 36 + 계산형 분석 3). 거래 활성화 시 주문 변경 6개를 더해 45개.
  인증 operation은 도구로 노출하지 않는다.

`tossinvest-mcp` [0.6.0](https://pypi.org/project/tossinvest-mcp/0.6.0/)에서 Open API
`v1.2.31` 지원을 추가했다. [README의 실행 안내](../../README.md#새-api를-쓰려면-어떻게-시작하나요)를 참고할 것.

원본과 동봉 파일의 SHA-256 일치를 확인했다:

| 파일 | SHA-256 |
|------|---------|
| `openapi.json` | `3509799db0ab7e85e811728dc98f5e64265891ca3c5631c40f306482d78c4b0c` |
| `overview.md` | `37418a8980dd6a17348ddb3cd737f60944fbfb80419047db5458439229ac2a78` |

## 파일과 원본 URL 매핑

| 파일 | 원본 URL | 용도 |
|------|----------|------|
| `openapi.json` | https://openapi.tossinvest.com/openapi-docs/latest/openapi.json | canonical REST 스펙. FastMCP `OpenAPIProvider` 입력 + 레퍼런스 |
| `overview.md` | https://openapi.tossinvest.com/openapi-docs/overview.md | 인증 흐름 / rate-limit 티어 / 에러 카탈로그 / 웹소켓 연동 안내 |

사람이 읽는 상세 레퍼런스(자동 생성본)는 vendor 하지 않고 링크로 대체한다:
- API/모델 레퍼런스 인덱스: https://openapi.tossinvest.com/openapi-docs/latest/api-reference/README.md
- 인터랙티브 문서(SPA): https://developers.tossinvest.com/docs
- 실시간 웹소켓의 별도 AsyncAPI 3.0 스펙: https://openapi.tossinvest.com/openapi-docs/latest/asyncapi.json

**지원 범위**: 이 MCP 서버는 REST API와 계산형 분석 도구를 제공한다. 원본 개요에 웹소켓 안내가
있더라도 실시간 구독·연결 유지·이벤트 스트리밍이 구현된 것은 아니다. AsyncAPI는 REST 도구
생성 입력에 포함하지 않는다. 개요의 목록·요약보다 구체적인 REST 계약은 `openapi.json`을 따른다.

## v1.2.17 → v1.2.31에서 무엇이 달라졌나?

기존 경로·operation·모델 삭제 없이 GET 7개와 모델 19개가 추가됐다. 새 도구는 거래를 활성화하지 않아도 사용할 수 있다.

| 변경 | 사용 시 유의점 |
|------|---------------|
| 섹터 조회 5종: `listSectors`, `getSector`, `getSectorStocks`, `getSectorEtfs`, `getSectorRankings` | `listSectors`에서 `sectorId`를 확인한다. 구성 주식은 하위 섹터를 포함하지만 관련 ETF는 포함하지 않는다. |
| `getInvestorTradingRankings`: 국내 외국인·기관·개인의 순매수·순매도 상위 종목 | 투자자별 갱신 시점이 달라 각 `rankedAt`을 확인한다. 데이터가 없으면 null일 수 있다. |
| `getTransactions`: 계좌별 매매·입출금·환전·배당 등 거래내역 | `from`·`to`는 결제일(미결제는 예상 결제일) 기준이다. 계좌나 조회 조건을 바꾸면 `cursor` 없이 첫 페이지부터 조회한다. |
| 조건주문 조회 응답 | `ConditionalOrderCondition.orderSide`(`BUY` 또는 `SELL`)가 필수다. `SINGLE`의 `second`는 여전히 null일 수 있다. |
| 조건주문 수정·취소 | 상태가 동시에 바뀌면 `409 already-processing`이 반환될 수 있다. |

공식 개요에는 조건주문 웹소켓 이벤트와 `TRANSACTION`·`SECTOR`·`SECTOR_RANKING` 호출 한도가 추가됐다. 웹소켓은 이 MCP 서버의 지원 범위에 포함되지 않는다.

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
