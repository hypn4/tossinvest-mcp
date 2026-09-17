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

## 테스트

```bash
uv run pytest -m "not e2e"
```

## 라이선스

[`Apache-2.0`](LICENSE)

[`NOTICE`](NOTICE)
