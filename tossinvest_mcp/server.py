"""핀(pin)된 OpenAPI 스펙으로부터 FastMCP 서버를 조립한다.

`spec/openapi.json` 한 개가 문서이자 툴 생성 엔진이다.
`OpenAPIProvider`의 기본 매핑(모든 라우트 -> Tool)을 사용하되,
`/oauth2/token` 은 인증 계층(ClientCredentialsAuth)이 담당하므로 툴에서 제외한다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
from fastmcp import FastMCP
from fastmcp.server.providers.openapi import MCPType, OpenAPIProvider, RouteMap
from fastmcp.tools import Tool
from mcp.types import ToolAnnotations

from tossinvest_mcp.analytics import register_analytics
from tossinvest_mcp.api_errors import UpstreamDiagnosticsMiddleware
from tossinvest_mcp.candle_cache import CandleCache
from tossinvest_mcp.client import build_client
from tossinvest_mcp.config import Settings
from tossinvest_mcp.lifecycle import LifespanTransport
from tossinvest_mcp.prompts import register_prompts
from tossinvest_mcp.rest_inputs import ACCOUNT_HEADER, RestInputs
from tossinvest_mcp.schema_contracts import adapt_tool_schema

if TYPE_CHECKING:
    from fastmcp.utilities.openapi.models import HTTPRoute


def _packaged_spec_path() -> Path:
    """패키지에 포함된 spec/openapi.json 경로(editable/wheel 모두 동작)."""
    return Path(str(files("tossinvest_mcp").joinpath("spec", "openapi.json")))


# 토큰 발급 엔드포인트는 툴로 노출하지 않는다(인증 계층이 처리).
_EXCLUDE_TOKEN = RouteMap(
    methods=["POST"], pattern=r"^/oauth2/token$", mcp_type=MCPType.EXCLUDE
)
# 거래 비활성 시 모든 변경(non-GET) 툴을 제외한다. 메서드 기준이라
# 앞으로 추가되는 어떤 매매 경로도 자동으로 게이팅된다(_annotate_component 와 동일 기준).
_EXCLUDE_TRADING = RouteMap(
    methods=["POST", "PUT", "PATCH", "DELETE"], mcp_type=MCPType.EXCLUDE
)


def _route_maps(*, enable_trading: bool) -> list[RouteMap]:
    maps = [_EXCLUDE_TOKEN]
    if not enable_trading:
        maps.append(_EXCLUDE_TRADING)
    return maps


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _annotate_component(route: HTTPRoute, component: object) -> None:
    """생성된 각 툴에 MCP 행동 힌트를 부여한다(HTTP 메서드 기반, 스펙추적 0).

    주석은 클라이언트가 참고하는 *힌트*(메타데이터 위생)일 뿐 강제 장치가 아니다.
    실제 안전은 `enable_trading=False` 일 때 주문 툴을 아예 노출하지 않음으로 확보된다.
    노출되는 비-GET 툴은 주문(생성/정정/취소)뿐이므로 메서드 판정으로 충분하다.
    """
    if not isinstance(component, Tool):  # 리소스/템플릿이면 스킵(현재는 전부 Tool)
        return
    read_only = route.method.upper() in _READ_METHODS
    component.annotations = ToolAnnotations(
        read_only_hint=read_only,
        destructive_hint=not read_only,  # 주문 POST(생성/정정/취소)는 파괴적
        idempotent_hint=read_only,  # GET 멱등 / 주문 POST 비멱등(이중주문 위험)
        open_world_hint=True,  # 외부 토스 API/시장 상태와 상호작용
    )


def _normalize_nullable_schema(schema: Any) -> None:
    """Translate the vendor's legacy nullable in component Schema Objects only.

    An anyOf wraps ALL original assertions, including $ref/allOf/enum. Merely
    adding a null type beside allOf still rejects null. Schema-valued keywords
    are visited explicitly so examples, defaults and extension data stay intact.
    Mutates only the freshly loaded in-memory document; references stay local.
    """
    if not isinstance(schema, dict):
        return
    for key in (
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
    ):
        children = schema.get(key)
        if isinstance(children, dict):
            for child in children.values():
                _normalize_nullable_schema(child)
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        children = schema.get(key)
        if isinstance(children, list):
            for child in children:
                _normalize_nullable_schema(child)
    for key in (
        "items",
        "additionalProperties",
        "unevaluatedProperties",
        "unevaluatedItems",
        "contains",
        "propertyNames",
        "not",
        "if",
        "then",
        "else",
        "contentSchema",
    ):
        _normalize_nullable_schema(schema.get(key))
    if schema.get("nullable") is not True:
        return
    original = dict(schema)
    del original["nullable"]
    # Keep documentation and reference scopes at their original location.
    metadata = {
        key: original.pop(key)
        for key in (
            "title",
            "description",
            "default",
            "example",
            "examples",
            "deprecated",
            "readOnly",
            "writeOnly",
            "$id",
            "$schema",
            "$anchor",
            "$dynamicAnchor",
            "$defs",
            "definitions",
        )
        if key in original
    }
    schema.clear()
    schema.update(metadata)
    schema["anyOf"] = [original, {"type": "null"}]


def load_spec(path: Path | None = None) -> dict[str, Any]:
    """pin 된 원본은 보존하고 런타임 계좌 헤더·null 허용 표현을 보정한다.

    `X-Tossinvest-Account`(components.parameters.AccountSeq)에 대해:
    1. 필수 헤더를 유지한다. 기본 계좌가 있는 서버만 MCP 인자 생략을 허용한다.
    2. schema 타입을 `integer` -> `string` 으로 보정. HTTP 헤더 값은 항상 문자열이며,
       정수로 두면 FastMCP 가 httpx2 에 int 를 넘겨 `Header value must be str` 로 실패한다.

    OpenAPI 3.1 문서의 component schema에 남은 nullable=true는 JSON Schema의
    anyOf(original, null)로 변환한다. 필수값·enum·비-null 객체 검증은 그대로 유지한다.
    """
    spec_path = path or _packaged_spec_path()
    with spec_path.open(encoding="utf-8") as f:
        spec: dict[str, Any] = json.load(f)

    for schema in spec.get("components", {}).get("schemas", {}).values():
        _normalize_nullable_schema(schema)

    account_seq = spec.get("components", {}).get("parameters", {}).get("AccountSeq")
    if account_seq is not None:
        # Header values are ASCII, and regex "$" alone also accepts a final LF.
        account_seq["schema"] = {"type": "string", "pattern": r"^[0-9]+$(?!\n)"}
    return spec


def build_server(
    settings: Settings | None = None,
    *,
    client: httpx2.AsyncClient | None = None,
) -> FastMCP:
    """FastMCP 서버를 조립해 반환한다.

    토글(enable_trading/validate_output)은 `settings` 에서 읽는다. `settings` 없이
    `client` 만 주입하면 기본값(읽기 전용, 출력검증 on)을 쓰므로 자격증명 없이도
    구성할 수 있어 정적 테스트에 유용하다.
    """
    spec = load_spec()
    if settings is None and client is None:
        settings = Settings()  # type: ignore[call-arg]  # .env/환경변수에서 로드
    managed: LifespanTransport | None = None
    if client is None:
        assert settings is not None
        config = settings
        managed = LifespanTransport(lambda: build_client(config))
        client = httpx2.AsyncClient(
            base_url=config.base_url,
            timeout=config.request_timeout,
            transport=managed,
        )
    http_client = client
    cache: CandleCache | None = None

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        try:
            assert cache is not None
            if managed is not None:
                managed.open()
            await cache.open()
            yield {}
        finally:
            # A cache close failure must not prevent HTTP cleanup. External clients
            # belong to the caller and must remain usable after this server stops.
            try:
                if cache is not None:
                    cache.close()
            finally:
                if managed is not None:
                    await managed.aclose()

    enable_trading = settings.enable_trading if settings else False
    validate_output = settings.validate_output if settings else True

    default_account = http_client.headers.get(ACCOUNT_HEADER)
    if (
        default_account is None
        and settings
        and settings.default_account_seq is not None
    ):
        default_account = str(settings.default_account_seq)
    inputs = RestInputs(default_account)
    generated: list[tuple[HTTPRoute, Tool]] = []

    def collect_tool(route: HTTPRoute, component: object) -> None:
        if isinstance(component, Tool):
            generated.append((route, component))

    provider = OpenAPIProvider(
        openapi_spec=spec,
        client=client,
        route_maps=_route_maps(enable_trading=enable_trading),
        mcp_component_fn=collect_tool,
        forward_client_headers=False,
        validate_output=validate_output,
    )
    mcp = FastMCP(
        name="토스증권 MCP",
        providers=[provider],
        middleware=[inputs, UpstreamDiagnosticsMiddleware()],
        strict_input_validation=True,
        lifespan=lifespan,
    )
    # FastMCP logs and swallows component callback errors. Apply the contracts
    # outside that callback so a schema adaptation failure stops server startup.
    for route, tool in generated:
        _annotate_component(route, tool)
        adapt_tool_schema(route, tool)
        inputs.register(tool)
    cache = CandleCache(db_path=settings.cache_db_path if settings else None)
    try:
        register_prompts(mcp)
        register_analytics(mcp, http_client, cache=cache)
    except BaseException:
        cache.close()
        raise
    return mcp
