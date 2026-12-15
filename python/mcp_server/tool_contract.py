"""Shared MCP tool-result and input-schema contract.

The EPLAN wrappers historically return dictionaries (or, for the core tools, a
JSON string) with a ``success`` field.  MCP clients also need the protocol
level facts: ``structuredContent``, an ``outputSchema`` and ``isError``.  This
module is the one place that translates between those two contracts so full
mode, discovery mode, extensions and library-script tools behave identically.

It also strengthens a small, deliberately conservative set of input schemas.
The wrappers themselves are not rewritten: server.py publishes a proxy whose
signature carries the stronger annotations, and tool_registry.py uses the same
proxy when it describes or coerces a hidden tool.  That keeps the published
schema, discovery description and actual validation in agreement.
"""

from __future__ import annotations

import functools
import inspect
import json
import math
from typing import Annotated, Any, Callable, Literal, Union, get_args, get_origin

from mcp.types import CallToolResult, TextContent
from pydantic import ConfigDict, Field, create_model

__all__ = [
    "OUTPUT_SCHEMA",
    "call_tool_result",
    "is_error_payload",
    "normalize_result",
    "strict_arg_model",
    "strengthened_function",
    "validate_exclusive_arguments",
]

# Every tool returns one JSON object.  The object is intentionally open: the
# 288 wrappers have different payloads, but they share the success/error
# envelope.  Publishing a closed schema per wrapper would either be wrong or
# require maintaining a second hand-written contract for every tool.
OUTPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": True,
    "properties": {
        "success": {"type": "boolean"},
        "error": {"type": ["string", "null"]},
        "message": {"type": ["string", "null"]},
    },
}


def _jsonable(value: Any) -> Any:
    """Return a JSON-serialisable copy, preserving ordinary tool payloads."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    # Pydantic models and similar objects occasionally appear in extension
    # results.  Prefer their own JSON representation over repr().
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _jsonable(model_dump(mode="json"))
        except Exception:
            pass
    return repr(value)


def normalize_result(result: Any) -> dict[str, Any]:
    """Normalise any wrapper return value to the shared object envelope.

    Existing dictionaries are preserved.  A missing ``success`` is filled in
    from the other unambiguous failure markers (``ok: false`` or a non-empty
    ``error``); otherwise the call is a success.  JSON strings from the core
    tools are decoded instead of being nested as quoted text.
    """
    if isinstance(result, CallToolResult):
        if isinstance(result.structured_content, dict):
            return _jsonable(result.structured_content)
        for block in result.content or []:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                return normalize_result(text)
        return {"success": not bool(result.is_error)}

    if isinstance(result, str):
        text = result.strip()
        if text:
            try:
                decoded = json.loads(text)
            except ValueError:
                return {"success": True, "result": result}
            if isinstance(decoded, dict):
                return normalize_result(decoded)
            return {"success": True, "result": _jsonable(decoded)}
        return {"success": True, "result": result}

    if isinstance(result, dict):
        payload = _jsonable(result)
    elif result is None:
        payload = {"success": True}
    else:
        payload = {"success": True, "result": _jsonable(result)}

    if "success" not in payload:
        if payload.get("ok") is False:
            payload["success"] = False
        elif payload.get("error"):
            payload["success"] = False
        else:
            payload["success"] = True
    return payload


def is_error_payload(payload: dict[str, Any]) -> bool:
    """Whether a normalised payload represents a failed tool call."""
    if payload.get("success") is False or payload.get("ok") is False:
        return True
    # A payload can carry a non-fatal warning in ``error`` alongside an
    # explicit success.  Without that explicit success, an error is a failure.
    return bool(payload.get("error")) and payload.get("success") is not True


def call_tool_result(result: Any) -> CallToolResult:
    """Build the MCP result: JSON text for compatibility + structured data."""
    if isinstance(result, CallToolResult) and isinstance(result.structured_content, dict):
        payload = normalize_result(result)
        # Preserve any non-text blocks an extension deliberately returned,
        # while making the structured payload and isError coherent.
        content = list(result.content or [])
        if not any(isinstance(block, TextContent) for block in content):
            content.insert(0, TextContent(
                type="text",
                text=json.dumps(payload, indent=2, ensure_ascii=False),
            ))
        return CallToolResult(
            content=content,
            structured_content=payload,
            is_error=bool(result.is_error) or is_error_payload(payload),
            meta=result.meta,
        )

    payload = normalize_result(result)
    return CallToolResult(
        content=[TextContent(
            type="text",
            text=json.dumps(payload, indent=2, ensure_ascii=False),
        )],
        structured_content=payload,
        is_error=is_error_payload(payload),
    )


# ---------------------------------------------------------------------------
# Input-schema strengthening
# ---------------------------------------------------------------------------

def _literal(*values: Any):
    return Literal[values]  # type: ignore[valid-type]


# Exact tool/parameter enums that are already validated or documented by the
# wrapper.  Keeping them here avoids editing hundreds of function signatures
# while still publishing the constraint to MCP clients.
_ENUM_OVERRIDES: dict[tuple[str, str], Any] = {
    ("eplan_export_pdf_project", "black_white"): _literal(0, 1, 2, 3),
    ("eplan_export_pdf_pages", "black_white"): _literal(0, 1, 2, 3),
    ("eplan_open_project", "open_mode"): _literal("Standard", "ReadOnly", "Exclusive"),
    ("eplan_run_project_action", "open_mode"): _literal("Standard", "ReadOnly", "Exclusive"),
    ("eplan_script_run", "runtime"): _literal("auto", "addin", "bootstrap", "offline"),
    ("eplan_select_device", "mode"): _literal("selectDevice", "updateDevice"),
    ("eplan_dataportal_api_catalog", "kind"): _literal(
        "manufacturers", "eplan_catalog", "eclass_catalog", "data_types",
        "standards", "suggestions", "statistics",
    ),
    ("eplan_dataportal_api_download", "kind"): _literal("e3d", "dxf", "commercial_data"),
    ("eplan_live_objects_read", "kind"): _literal("function", "connection", "page", "macrobox"),
    ("eplan_live_objects_edit", "kind"): _literal("function", "connection", "page", "macrobox"),
    ("eplan_live_place_plc_point", "kind"): _literal("DI", "DO", "PS+", "PS-", "CPS+", "CPS-"),
    ("eplan_live_place_tnode", "branch_direction"): _literal("Up", "Down", "Left", "Right"),
    ("eplan_api_describe", "members"): _literal(
        "all", "methods", "properties", "constructors", "fields",
    ),
    ("eplan_get_system_messages", "min_level"): _literal(
        "Message", "Warning", "Error", "FatalError",
    ),
    ("eplan_profile_suggest", "category"): _literal(
        "symbols", "tags", "pages", "geometry", "parts",
    ),
    ("eplan_ui_drive", "op"): _literal(
        "list_windows", "wait_window", "dump", "set", "type", "click", "read",
        "grid", "dismiss_watch", "main_window", "keys", "right_click",
    ),
}

# DXF/DWG export targets use the same two documented values wherever the
# parameter is called ``target`` on an export tool.
_EXPORT_TARGET_TOOLS = {
    "eplan_export_dwg_pages",
    "eplan_export_dwg_project",
    "eplan_export_dxf_pages",
    "eplan_export_dxf_project",
    "eplan_export_dxfdwg_pages_scheme",
    "eplan_export_dxfdwg_project_scheme",
}

# Inclusive numeric ranges by parameter name.  These are intentionally broad:
# they reject values that cannot be meaningful (negative limits/timeouts,
# absurd waits) without second-guessing legitimate EPLAN work.
_RANGE_BY_NAME: dict[str, tuple[float, float]] = {
    "limit": (0, 100_000),
    "page_limit": (0, 100_000),
    "max_messages": (0, 100_000),
    "max_pages": (0, 100_000),
    "offset": (0, 10_000_000),
    "start_index": (1, 10_000_000),
    "index": (0, 10_000_000),
    "property_index": (0, 10_000_000),
    "variant_nr": (0, 10_000),
    "copies": (1, 1_000),
    "image_width": (1, 100_000),
    "samples": (1, 100_000),
    "timeout_seconds": (0.001, 86_400),
    "timeout_s": (0.001, 86_400),
    "stop_timeout_seconds": (0, 86_400),
    "wait_seconds": (0, 86_400),
    "budget_seconds": (0.001, 86_400),
    "zoom_level": (1, 3_500),
}


def _is_optional(annotation: Any) -> bool:
    origin = get_origin(annotation)
    return origin is Union and type(None) in get_args(annotation)


def _with_optional(annotation: Any, parameter: inspect.Parameter) -> Any:
    if parameter.default is None and not _is_optional(annotation):
        return Union[annotation, None]  # type: ignore[valid-type]
    return annotation


def _strengthened_annotation(tool_name: str, parameter: inspect.Parameter) -> Any:
    annotation = parameter.annotation
    if annotation is inspect.Parameter.empty:
        annotation = Any

    override = _ENUM_OVERRIDES.get((tool_name, parameter.name))
    if override is None and parameter.name == "target" and tool_name in _EXPORT_TARGET_TOOLS:
        override = _literal("Disk", "FromSettings")
    if override is not None:
        return _with_optional(override, parameter)

    # Only constrain plain int/float parameters.  Complex annotations keep
    # their existing schema; guessing at them could break extension tools.
    if annotation in (int, float) and parameter.name in _RANGE_BY_NAME:
        low, high = _RANGE_BY_NAME[parameter.name]
        if annotation is int:
            low, high = math.ceil(low), math.floor(high)
        constrained = Annotated[annotation, Field(ge=low, le=high)]  # type: ignore[valid-type]
        return _with_optional(constrained, parameter)

    return _with_optional(annotation, parameter)


def strengthened_function(tool_name: str, func: Callable[..., Any]) -> Callable[..., Any]:
    """Return a proxy with the strengthened signature, calling ``func``.

    The proxy is used for schema generation and argument coercion only; the
    original function remains the implementation and keeps its docstring,
    flags and module identity.
    """
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return func

    parameters = []
    annotations: dict[str, Any] = {}
    for parameter in signature.parameters.values():
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL,
                              inspect.Parameter.VAR_KEYWORD):
            parameters.append(parameter)
            continue
        annotation = _strengthened_annotation(tool_name, parameter)
        annotations[parameter.name] = annotation
        parameters.append(parameter.replace(annotation=annotation))

    @functools.wraps(func)
    def proxy(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    proxy.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=parameters,
        return_annotation=Annotated[CallToolResult, dict[str, Any]],
    )
    proxy.__annotations__ = annotations | {
        "return": Annotated[CallToolResult, dict[str, Any]],
    }
    proxy.__doc__ = func.__doc__ or ""
    return proxy


# Mutually exclusive / exactly-one argument groups that JSON Schema cannot
# express cleanly for these flat tool signatures.  ``exactly_one`` groups must
# have one truthy value; ``at_most_one`` groups may have zero or one.
_EXACTLY_ONE: dict[str, tuple[tuple[str, ...], ...]] = {
    "eplan_script_run": (("code", "script"),),
    "eplan_register_addon": (("addon_path", "install_file"),),
    "eplan_unregister_addon": (("addon_path", "install_file"),),
    "eplan_load_api_module_net": (
        ("register", "register_module", "unregister", "unregister_internal"),
    ),
    "eplan_upgrade_projects": (("project_path", "folder_path"),),
}

_AT_MOST_ONE: dict[str, tuple[tuple[str, ...], ...]] = {}


def validate_exclusive_arguments(tool_name: str, arguments: dict[str, Any]) -> str | None:
    """Return an error message if an exclusivity rule is violated."""
    for group in _EXACTLY_ONE.get(tool_name, ()):  # pragma: no branch - tiny table
        chosen = [name for name in group if arguments.get(name)]
        if len(chosen) != 1:
            return (
                f"{tool_name} needs exactly one of {', '.join(group)}; "
                f"got {', '.join(chosen) if chosen else 'none'}."
            )
    for group in _AT_MOST_ONE.get(tool_name, ()):
        chosen = [name for name in group if arguments.get(name) not in (None, "")]
        if len(chosen) > 1:
            return (
                f"{tool_name} accepts at most one of {', '.join(group)}; "
                f"got {', '.join(chosen)}."
            )
    return None


def strict_arg_model(arg_model):
    """Rebuild an SDK argument model so unknown arguments are rejected.

    MCPServer/Pydantic otherwise silently drop a typo'd argument, turning a
    model mistake into a different EPLAN action.  Discovery already rejected
    unknown keys; full mode must do the same.  The rebuilt model subclasses
    the SDK model, preserving coercion and ``model_dump_one_level``.
    """
    fields = {name: (field.annotation, field)
              for name, field in arg_model.model_fields.items()}
    return create_model(
        arg_model.__name__,
        __base__=arg_model,
        __config__=ConfigDict(extra="forbid", arbitrary_types_allowed=True),
        **fields,
    )
