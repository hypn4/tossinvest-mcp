# 토스증권 MCP

[![PyPI](https://img.shields.io/pypi/v/tossinvest-mcp)](https://pypi.org/project/tossinvest-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/tossinvest-mcp)](https://pypi.org/project/tossinvest-mcp/)
[![License](https://img.shields.io/github/license/hypn4/tossinvest-mcp)](LICENSE)
[![CI](https://github.com/hypn4/tossinvest-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/hypn4/tossinvest-mcp/actions/workflows/ci.yml)

토스증권 Open API를 [MCP](https://modelcontextprotocol.io) 도구로 노출하는 서버입니다.
Claude 같은 AI 에이전트가 국내·미국 주식의 시세/보유 종목/주문/기술적 분석을 도구로 사용할 수 있습니다.

> **English**: MCP server exposing the Toss Securities (토스증권) Open API as tools for Claude and other AI agents. Covers Korean and US stock quotes, market-wide stock lists, Korean investor/program/short-selling/credit/lending trends, holdings, order execution, conditional orders (SINGLE/OCO/OTO), market rankings, index indicators, and a session-aware technical-analysis dashboard (MACD/RSI/Bollinger/VWAP). Read-only by default; opt-in trading. (Korean docs below.)

> **실거래 경고**: 주문 실행 툴은 실제 주문/실자금을 발생시킵니다.
> 기본값은 **읽기 전용**이며, `TOSS_ENABLE_TRADING=true`일 때만 주문 실행 툴이 켜집니다.

## 할 수 있는 일

- **시세**: 현재가, 호가, 체결 내역, 캔들 차트, 상/하한가
- **종목/시장**: 마켓별 전체 종목 목록(상태·유형·보통주 필터), 종목 정보, 매수 유의사항, 환율, 국내/해외 장 운영시간
- **국내 수급**: 투자자별 매매동향, 프로그램매매, 공매도, 신용거래, 대차거래 시계열
- **랭킹/지표**: 거래대금/거래량/등락률 랭킹, 시장 지표(국내 지수·국채 시세/캔들/투자자별 매매대금)
- **기술적 분석**: 지표 대시보드(이동평균/MACD/RSI/볼린저밴드/ATR/OBV/MFI 등), 장중 VWAP, 호재/악재 데이터 신호
- **계좌/조회**: 계좌 목록, 보유 종목, 주문·조건주문 내역, 매수 가능 금액, 매도 가능 수량, 수수료
- **주문 실행** *(거래 활성화 시)*: 주문 생성/정정/취소, 조건주문 등록/수정/취소 (단일·OCO·OTO)
- **워크플로 프롬프트**: 포트폴리오 분석, 차트 분석, 매수 전 체크리스트 등 바로 쓰는 분석 템플릿

## API 지원 범위

2026-09-17에 확인한 토스증권 Open API **v1.2.17**을 고정해 사용합니다.
읽기 전용 도구는 **32개**, 거래 활성화 시 **38개**입니다. 런타임에 사양을 자동 교체하지 않습니다.
원본 URL·검증 해시·버전별 변경점은 [`spec/SOURCE.md`](tossinvest_mcp/spec/SOURCE.md)에 기록합니다.

이 서버는 **REST API와 계산형 분석**을 지원합니다. 토스증권의 별도 AsyncAPI 기반
WebSocket 실시간 구독·이벤트 스트리밍은 아직 구현하지 않았습니다.

## 빠른 시작

1. [토스증권 OpenAPI 콘솔](https://developers.tossinvest.com/docs)에서 `client_id`/`client_secret` 발급
2. 설정 후 실행:

```bash
cp .env.example .env   # 발급받은 키 입력
uv sync
uv run tossinvest-mcp
```

설정할 수 있는 모든 값은 [`.env.example`](.env.example)에 정리되어 있습니다.

## Claude Code에 등록

### 추천: `uvx` (설치/클론 없이 어디서나)

`uvx`로 바로 실행할 수 있습니다. 자격증명은 `--env`로 전달하므로 `.env` 파일이 필요 없습니다:

```bash
claude mcp add tossinvest \
  --env TOSS_CLIENT_ID=발급받은_CLIENT_ID \
  --env TOSS_CLIENT_SECRET=발급받은_CLIENT_SECRET \
  -- uvx tossinvest-mcp
```

주문 실행까지 쓰려면 `--env TOSS_ENABLE_TRADING=true`를 추가하세요.

### 로컬 체크아웃 (개발용)

저장소를 클론해 수정하며 쓸 때. 자격증명은 `.env`로 설정합니다:

```bash
claude mcp add tossinvest -- uv --directory /path/to/tossinvest-mcp run tossinvest-mcp
```

## 거래 활성화

기본은 안전하게 **읽기 전용**입니다. 주문 실행까지 쓰려면 `.env`에 추가하세요:

```bash
TOSS_ENABLE_TRADING=true
```

AI가 직접 실주문을 낼 수 있으니 신뢰할 수 있는 환경에서만 켜세요.

## 계산값과 입력 검증

MFI의 숫자와 해석용 상태를 구분합니다. TA-Lib 0.6.4의 계산 규칙에 맞춰 해당 기간의
상승·하락 자금흐름 합계가 1 미만이면 `mfi=0`을 반환하지만, 이 경우는 하락 우위를 의미하지
않으므로 `mfi_state=null`로 두고 `mfi_note`에 상태 판정을 생략한 이유를 표시합니다.
거래량이 0이거나 전형가격이 변하지 않는 기간도 여기에 해당합니다. 실제로 하락 자금흐름만
존재하는 기간의 `mfi=0`과는 구분합니다. 기간보다 봉이 부족하면 기존처럼 `mfi=null`입니다.

캔들 OHLCV에는 유한한 숫자만 허용합니다. `NaN`, 무한대, 숫자 변환 오버플로, 불리언 및
음수 거래량을 포함한 응답은 분석에 사용하지 않으며, 요청을 오류로 종료하고 기존 캐시를
보존합니다. 숫자가 아닌 문자열도 거부합니다. 명시적으로 결측인 OHLCV(`null` 또는 키 없음)
행을 제외하는 기존 동작은 유지하지만, 같은 행의 다른 필드에 비정상 숫자가 있으면 거부합니다.

가격 0 자체는 제거하거나 다른 값으로 바꾸지 않습니다. 등락률의 기준 가격이 0이면
해당 `change.pct_1bar` 또는 `change.pct_period`를 `null`로 반환하고,
`pct_1bar_note` / `pct_period_note`로 이유를 알립니다. 기준 가격이 양수이고 현재 가격만
0이면 정상적으로 `-100%`입니다. 비교할 봉이 부족한 경우도 계산 불가 사유를 구분합니다.

캔들 시각은 명시적인 시간대(`Z` 또는 `±HH:MM`)가 있는 날짜·시간만 허용합니다.
소수초는 최대 6자리까지 지원하며, 시간대 누락·잘못된 날짜·윤초·더 높은 정밀도는
임의 보정이나 잘림 없이 오류로 반환합니다. OHLCV가 결측인 행의 시각도 검증합니다.
시각 비교·중복 제거·SQLite 키는 고정 정밀도의 UTC 식별자를 사용하지만, 응답의
`timestamp`는 원본 표기를 유지하므로 현지 자정 일봉의 거래일이 UTC 날짜로 바뀌지 않습니다.
같은 순간의 중복 행은 입력의 마지막 행을 사용합니다. 직접 계산도 같은 정렬·중복 제거를 적용합니다.

기존 캔들 DB는 열 때 전체 이전을 하나의 SQLite 트랜잭션으로 수행합니다. 원본 시각을
보존하면서 UTC 키를 추가하며, 같은 순간의 중복 데이터는 더 최근 `fetched_at`을 우선합니다.
수집 시각까지 같지만 값이 충돌하거나 잘못된 행이 있으면 이전을 중단하고 원본 테이블을 보존합니다.
이전 중 오류·중단도 롤백하며 인메모리로 폴백할 수 있습니다. **공유 DB를 업그레이드할 때는
이전 버전 서버를 먼저 종료하고, 모든 프로세스를 같은 새 버전으로 맞추세요.**

같은 숫자·시각 검증을 직접 계산, 메모리/SQLite 저장 및 SQLite 복원에도 적용합니다. 이전 버전이
저장한 비정상 값이 발견되면 경고를 남기고 해당 연결의 영속 캐시를 비활성화한 뒤 인메모리로
전환합니다. 손상된 파일은 자동 삭제하거나 덮어쓰지 않습니다. 정상 API 응답을 다시 받으면
분석을 재개할 수 있습니다. 호가·체결 신호의 비정상 숫자는 기존 결측 처리 경로로 보냅니다.

## 세션 분석 기준

`analyze_indicators(interval="1m")`와 `intraday_vwap`의 `session="auto"`는
**최신 분봉이 속한 세션**을 선택합니다. `day/pre/regular/after`를 명시하면
**현재 시각 이전에 시작한 가장 최근 해당 세션**을 선택하며, 그 세션에 봉이 없으면
이전 날짜 데이터로 대체하지 않습니다. `active_session`과 `in_progress`는 실제 현재 시각과
해당 날짜의 세션 구간으로 판단합니다. 데이터가 지연돼도 과거 세션을 진행 중으로 표시하지 않습니다.

`day/pre/regular/after`는 US 전용입니다. 국내 종목에 지정하거나 캘린더 조회·해석에 실패하면
다른 세션으로 대체하지 않고 오류를 반환합니다. 세션은 확인됐지만 봉이 없는 경우에는 정상적인
빈 결과를 반환합니다.

`auto`에서만 국내 종목이나 캘린더 조회 실패 시 30분 초과 분봉 간격을 세션 경계로 추정합니다.
거래가 드문 종목의 장중 공백도 경계가 될 수 있으며, 거래소 캘린더에 의한 완전한 판정은 아닙니다.
두 분봉 분석 도구의 `session_resolution`은 `calendar`(캘린더로 확인),
`gap_heuristic`(간격으로 추정), `no_data`(봉이 없어 자동 선택 불가)로 결과의 근거를 구분합니다.

캔들은 시각별로 중복 제거·정렬합니다. 최신 봉 시각이 이미 캐시된 확정 봉보다 늦지 않은 응답은
지연 스냅샷으로 무시하며, 그 응답의 과거 페이지 커서도 사용하지 않습니다.
겹치는 확정 봉 중 하나라도 OHLC가 변경되면 재조정 범위를 알 수 없으므로 별도 스냅샷을 재구성합니다.
거래량만 정정된 경우에는 가격 시리즈를 유지하고 정정값을 저장합니다.
동일 종목·봉 단위의 조회는 직렬화하되 다른 종목은 병렬 조회할 수 있습니다. 필요한 과거 페이지를
모두 수집한 뒤 한 번에 캐시에 반영하므로 조회 실패·취소가 부분 결과를 남기지 않습니다.

캐시 사용 여부와 관계없이 캔들 페이지의 `candles` 배열과 `nextBefore` 형식을 검증합니다.
잘못된 응답을 빈 마지막 페이지로 해석하지 않습니다. 페이지가 비어 있거나 결측 OHLCV만 있어도
다음 커서가 있으면 조회를 이어가며, 원시 행 수가 아닌 유효한 고유 봉 수를 기준으로 수집합니다.
과거 페이지는 앞서 받은 페이지보다 오래된 봉만 추가하므로 겹치는 행이 최신 값을 덮어쓰지 않습니다.
필요한 데이터가 남았는데 커서가 반복되거나 조회 한도(최신 페이지 1회 + 추가 10회)에 도달하면
오류로 종료하고 기존 캐시를 보존합니다. 반대로 다음 커서가 없는 정상적인 마지막 페이지는
봉 수가 요청보다 적더라도 정상 결과로 반환합니다.

SQLite를 공유하는 프로세스는 저장 직전에 조회 시작 시점의 원본과 현재 저장값을 비교합니다.
다른 프로세스가 갱신했으면 오래된 결과를 폐기하고 새로 조회하며, 3회 연속 충돌하면 오류를 반환합니다.
비교·교체는 하나의 SQLite 트랜잭션이고 HTTP를 기다리는 동안 데이터베이스 잠금을 잡지 않습니다.
디스크에서 복원한 시리즈도 메모리의 최대 보관 수 제한을 따릅니다. 손상·저장 오류 시에는
영속 연결을 닫고 인메모리 모드로 전환합니다. 공유 파일은 같은 버전의 서버끼리 로컬 디스크에서 사용하세요.

서버 시작 때마다 자체 HTTP 클라이언트를 새로 만들고 종료 시 SQLite와 함께 닫습니다.
동일 서버 객체를 재시작해도 도구들이 새 클라이언트를 사용하며, 서버 조립만으로는 연결을 만들지 않습니다.
`build_server(client=...)`로 외부 클라이언트를 주입한 경우에는 호출자가 해당 클라이언트를 닫아야 합니다.

## REST 요청 재시도

응답 헤더뿐 아니라 JSON 본문 수신까지 한 번의 시도로 처리합니다. GET/HEAD/OPTIONS의
네트워크·본문 수신 오류와 5xx는 설정된 횟수까지 재시도하지만, 주문 POST의 불확실한 실패는
재전송하지 않습니다. 429는 요청 거절로 처리해 모든 메서드에 재시도를 허용합니다.
재시도 전에는 이전 응답을 닫으며, 요청 취소는 재시도하지 않고 그대로 전파합니다.

유효한 `Retry-After`의 초 또는 HTTP-date 값을 우선 적용합니다. 30초 상한은 자체 지수 백오프에만
적용되며 서버가 지정한 대기를 줄이지 않습니다. 잘못된 헤더는 자체 백오프로 처리합니다.
`TOSS_REQUEST_TIMEOUT`은 각 HTTP I/O의 타임아웃이며 재시도 대기를 포함한 전체 실행 기한은 아닙니다.
긴 서버 지정 대기 중에도 호출을 취소할 수 있습니다. 이 전송 계층은 본문을 버퍼링하는 REST 전용이며
WebSocket이나 무한 스트림에는 사용하지 않습니다.

## 여러 MCP 서버에서 동일한 자격증명 사용

토스증권은 클라이언트당 유효한 access token을 하나만 허용하므로, 별도 서버가 각각
토큰을 발급하면 서로의 토큰이 무효화될 수 있습니다. 기본 인메모리 인증은 단일 서버용입니다.
같은 컴퓨터에서 여러 MCP 프로세스를 사용할 때는 **모든 프로세스에 동일한 절대 경로**를 지정하세요:

```dotenv
TOSS_TOKEN_CACHE_PATH=~/.cache/tossinvest/oauth-tokens.db
```

`~`는 사용자 홈으로 확장됩니다. 이 옵션은 SQLite로 토큰과 재발급 잠금을 공유하고,
401 응답에도 다른 프로세스가 이미 갱신한 토큰을 먼저 재사용합니다. 잠금 대기는 HTTP 요청
타임아웃을 기준으로 제한되며, 캐시 손상·권한 오류·잠금 실패 시 별도 토큰을 발급하지 않고 오류를 반환합니다.

**보안:** access token은 이 파일에 **평문 저장**됩니다. client secret은 저장하지 않습니다.
POSIX에서는 사용자 소유의 전용 파일(새 파일은 `0600`)만 허용하며, 다른 사용자가 쓸 수 있는
디렉터리와 심볼릭 링크는 거부합니다. Windows에서는 사용자 전용 디렉터리의 ACL을 직접 확인하세요.
신뢰할 수 있는 로컬 파일시스템만 사용하고, 네트워크 드라이브·클라우드 동기화·Git에는 보관하지 마세요.
기본값은 미설정이며 디스크에 토큰을 저장하지 않습니다. 기존 `.env`는 자동 변경하지 않습니다.

다른 컴퓨터 또는 이 캐시를 사용하지 않는 프로그램에서 같은 키를 재발급하는 상황은 조정하지 못합니다.
키를 교체할 때는 같은 키를 사용하는 서버를 모두 함께 갱신하세요.
캔들·캘린더 캐시인 `TOSS_CACHE_DB_PATH`와는 별도 파일을 사용하세요.

## 스펙 갱신과 테스트

```bash
# 공식 문서와 차이만 확인: 같으면 0, 다르면 1. 파일은 변경하지 않음.
uv run python scripts/refresh_spec.py --check

# 두 문서를 모두 다운로드하고 기본 구조·참조를 검증한 뒤 교체.
uv run python scripts/refresh_spec.py

# 기본 실행은 E2E를 건너뛰고 실제 HTTP 전송을 차단합니다.
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run pyright

# 실계좌 읽기 전용 E2E: 명시적 허용과 자격증명이 모두 필요합니다.
uv run pytest --run-e2e -m e2e
```

`-m e2e`만으로는 실계좌 테스트가 실행되지 않습니다. `--run-e2e`가 있어도 `e2e` 마커가 없는
일반 테스트의 실제 HTTP 전송은 계속 차단됩니다. E2E는 주문을 실행하지 않지만 토큰 발급·계좌 조회는
수행하므로, 실행 중인 서버와 같은 자격증명을 사용할 때는 토큰 공유 설정도 확인하세요.
CI는 Ubuntu·macOS·Windows에서 Python 3.12·3.13·3.14의 9가지 조합으로 기본 테스트를 실행하며,
`ResourceWarning`과 `PytestUnraisableExceptionWarning`을 실패로 처리합니다.

CI는 재사용 가능한 워크플로입니다. `v*` 태그 배포는 그 태그의 동일 커밋에서
9개 조합의 검증을 먼저 실행하고, 모두 성공해야 배포용 빌드 → PyPI 배포 → GitHub Release로
진행합니다. 과거 `main`의 성공 결과를 대신 사용하지 않습니다. 검증 작업은 읽기 권한만 가지며,
PyPI OIDC 권한은 검증·빌드를 통과한 배포 작업에만 부여합니다.

스펙 갱신 도중 파일 교체가 실패하면 원본 복원을 시도합니다. 복원도 실패하면 복구 파일을 남기고
그 경로를 오류로 알려줍니다. 여러 파일을 한 번에 교체하는 트랜잭션은 아니므로 전원 장애·SIGKILL에는
완전한 원자성을 보장하지 않으며, 갱신 스크립트를 동시에 실행하지 마세요.
갱신 후에는 diff를 검토하고 `tossinvest_mcp/spec/SOURCE.md`의 버전·검증일·해시도 갱신하세요.

## 라이선스

[`Apache-2.0`](LICENSE)

[`NOTICE`](NOTICE)
