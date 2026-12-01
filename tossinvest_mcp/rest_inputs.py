"""Validate generated REST tool arguments before authentication or HTTP dispatch."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from jsonschema import Draft202012Validator
from mcp.types import CallToolRequestParams

if TYPE_CHECKING:
    from fastmcp.tools import Tool, ToolResult

ACCOUNT_HEADER = "X-Tossinvest-Account"


class RestInputs(Middleware):
    def __init__(self, default_account: str | None) -> None:
        self._default_account = default_account
        self._validators: dict[str, tuple[Draft202012Validator, bool]] = {}

    def register(self, tool: Tool) -> None:
        schema = tool.parameters
        use_default = (
            self._default_account is not None
            and ACCOUNT_HEADER in schema.get("required", ())
        )
        if use_default:
            # The default is private; advertise optionality, not the account number.
            schema["required"] = [k for k in schema["required"] if k != ACCOUNT_HEADER]
        self._validators[tool.name] = Draft202012Validator(schema), use_default

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        msg = context.message
        registered = self._validators.get(msg.name)
        if registered is not None:
            validator, use_default = registered
            args = msg.arguments or {}
            if use_default and ACCOUNT_HEADER not in args:
                args = {**args, ACCOUNT_HEADER: self._default_account}
                context = context.copy(
                    message=msg.model_copy(update={"arguments": args})
                )
            error = next(validator.iter_errors(args), None)
            if error is not None:
                # jsonschema messages for oneOf/type may echo the entire order payload.
                detail = (
                    error.message if error.validator == "required" else error.validator
                )
                raise ToolError(
                    f"{msg.name}: invalid input at {error.json_path}: {detail}"
                )
        return await call_next(context)
