"""
Sandboxed code mode for EPLAN MCP (`eplan_run_code`).

Runs a short, synchronous Python program inside an ephemeral, zero-capability
AST interpreter against the server's live `ToolRegistry`:

- Zero external dependencies (pure Python stdlib `ast`).
- No imports, filesystem, network, OS, timers, classes, or dunder attribute
  access.
- Every `eplan.<tool>(...)` call is checked through `ToolRegistry`:
  - anti-reentrancy (cannot invoke `eplan_run_code` or discovery meta-tools),
  - opt-in boundary (disabled `EPLAN_MCP_ENABLE_TOOLS` are absent from the
    registry and refused),
  - per-call `acknowledge_risks` enforcement (every tool's classified risk
    tokens must be explicitly acknowledged by the caller),
  - full signature + Pydantic argument validation on every call.
- `dry_run=True` executes read-only tools (`readOnlyHint=True`) so the program
  can inspect the real project and branch on live data, while validating and
  recording mutating calls in `planned_calls` without executing them against
  EPLAN.
- Hard resource budgets (`max_steps`, `max_calls`, `max_recursion`,
  `max_log_bytes`, `max_result_bytes`) and security refusals cannot be
  swallowed by `try/except` inside the script.
"""

import ast
import inspect
import json
import operator
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from tool_annotations import annotations_to_dict, risk_acknowledgements
from tool_contract import validate_exclusive_arguments

__all__ = [
    "CodeModeLimits",
    "CodeModeError",
    "CodeModeRefused",
    "CodeModeBudgetError",
    "FORBIDDEN_TOOLS",
    "make_run_code_tool",
    "render_code_mode_call",
    "run_code",
]

FORBIDDEN_TOOLS = frozenset({
    "eplan_run_code",
    "eplan_tools_search",
    "eplan_tools_describe",
    "eplan_tools_call",
})

_SAFE_TYPES = (bool, int, float, str, list, dict, tuple, set)

_STR_METHODS = frozenset({
    "capitalize", "casefold", "count", "endswith", "find", "index",
    "isalnum", "isalpha", "isascii", "isdecimal", "isdigit", "islower",
    "isnumeric", "isspace", "istitle", "isupper", "join", "ljust", "lower",
    "lstrip", "partition", "removeprefix", "removesuffix", "replace", "rfind",
    "rindex", "rjust", "rpartition", "rsplit", "rstrip", "split", "splitlines",
    "startswith", "strip", "swapcase", "title", "upper", "zfill",
})
_LIST_METHODS = frozenset({
    "append", "clear", "copy", "count", "extend", "index", "insert", "pop",
    "remove", "reverse", "sort",
})
_DICT_METHODS = frozenset({
    "clear", "copy", "get", "items", "keys", "pop", "setdefault", "update",
    "values",
})
_SET_METHODS = frozenset({
    "add", "clear", "copy", "difference", "discard", "intersection",
    "isdisjoint", "issubset", "issuperset", "pop", "remove",
    "symmetric_difference", "union", "update",
})
_TUPLE_METHODS = frozenset({"count", "index"})

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.BitOr: operator.or_,
    ast.BitAnd: operator.and_,
    ast.BitXor: operator.xor,
    ast.LShift: operator.lshift,
    ast.RShift: operator.rshift,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
    ast.Invert: operator.invert,
}
_CMP_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}

_DISALLOWED_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.AsyncFor,
    ast.AsyncWith,
    ast.Await,
    ast.Yield,
    ast.YieldFrom,
    ast.With,
    ast.Global,
    ast.Nonlocal,
    ast.Delete,
)


@dataclass(frozen=True)
class CodeModeLimits:
    max_steps: int = 50_000
    max_calls: int = 500
    max_recursion: int = 32
    max_log_bytes: int = 64 * 1024
    max_result_bytes: int = 256 * 1024
    max_range: int = 50_000
    max_pow_exp: int = 1_000


class CodeModeError(Exception):
    """Base error for code mode execution."""


class CodeModeRefused(CodeModeError):
    """Security, allowlist, or risk-acknowledgement refusal (uncatchable in script)."""

    def __init__(self, message: str, *, tool: Optional[str] = None, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.tool = tool
        self.extra = extra or {}


class CodeModeBudgetError(CodeModeError):
    """Resource budget exceeded (uncatchable in script)."""


class _BreakSignal(Exception):
    pass


class _ContinueSignal(Exception):
    pass


class _ReturnSignal(Exception):
    def __init__(self, value: Any):
        self.value = value


class _UserError(Exception):
    """Catchable runtime error raised by user code or a failing tool."""


class _UserFunction:
    def __init__(self, name: str, args: ast.arguments, body: List[ast.stmt], closure: Dict[str, Any]):
        self.name = name
        self.args = args
        self.body = body
        self.closure = closure


class _LambdaFunction:
    def __init__(self, args: ast.arguments, body: ast.expr, closure: Dict[str, Any]):
        self.args = args
        self.body = body
        self.closure = closure


class _EplanProxy:
    """Frozen host namespace exposed as `eplan` inside the sandbox."""

    def __init__(self, bridge: "_CheckedRegistryBridge"):
        self._bridge = bridge

    def call_tool(self, raw_name: str, kwargs: Dict[str, Any]) -> Any:
        return self._bridge.call(raw_name, kwargs)


class _ToolCallable:
    def __init__(self, proxy: _EplanProxy, name: str):
        self.proxy = proxy
        self.name = name


def render_code_mode_call(tool_name: str, parameters: Sequence[Dict[str, Any]]) -> str:
    """Render `eplan.<short_name>(...)` signature for `eplan_tools_describe`."""
    short = tool_name[len("eplan_"):] if tool_name.startswith("eplan_") else tool_name
    parts: List[str] = []
    for p in parameters:
        pname = p.get("name", "")
        if not pname or pname.startswith("*"):
            continue
        ann = p.get("annotation") or "Any"
        if p.get("required", True):
            parts.append(f"{pname}: {ann}")
        else:
            default = json.dumps(p.get("default"))
            parts.append(f"{pname}: {ann} = {default}")
    return f"eplan.{short}({', '.join(parts)})"


def _parse_risks(acknowledge_risks: Any) -> set[str]:
    if acknowledge_risks is None:
        return set()
    if isinstance(acknowledge_risks, str):
        return {p.strip() for p in acknowledge_risks.split(",") if p.strip()}
    if isinstance(acknowledge_risks, (list, tuple, set)):
        return {str(p).strip() for p in acknowledge_risks if str(p).strip()}
    raise CodeModeRefused("acknowledge_risks must be a list of risk tokens.")


class _CheckedRegistryBridge:
    """Single security, dry-run, and call-budget boundary around ToolRegistry."""

    def __init__(
        self,
        registry: Any,
        *,
        dry_run: bool,
        acknowledged: set[str],
        limits: CodeModeLimits,
    ):
        self.registry = registry
        self.dry_run = dry_run
        self.acknowledged = acknowledged
        self.limits = limits
        self.calls = 0
        self.executed_tools: List[str] = []
        self.planned_calls: List[Dict[str, Any]] = []

    def call(self, raw_name: str, kwargs: Dict[str, Any]) -> Any:
        if self.calls >= self.limits.max_calls:
            raise CodeModeBudgetError(f"Tool call limit exceeded (max {self.limits.max_calls}).")

        resolved = self.registry._alias(raw_name)
        if resolved is None:
            raise CodeModeRefused(
                f"Tool {raw_name!r} is unknown or disabled (check EPLAN_MCP_ENABLE_TOOLS or eplan_tools_search).",
                tool=raw_name,
            )
        if resolved in FORBIDDEN_TOOLS:
            raise CodeModeRefused(
                f"{resolved} cannot be called inside eplan_run_code.",
                tool=resolved,
            )

        entry = self.registry._entries[resolved]
        annotations = entry.get("annotations")
        meta = entry.get("meta") or {}
        required_acks = risk_acknowledgements(annotations, meta)
        is_read_only = bool(getattr(annotations, "read_only_hint", False))

        missing_acks = [t for t in required_acks if t not in self.acknowledged]
        if missing_acks and not self.dry_run:
            raise CodeModeRefused(
                f"{resolved} requires explicit risk acknowledgement(s): {', '.join(missing_acks)}. "
                f"Pass acknowledge_risks={sorted(set(self.acknowledged) | set(required_acks))} to eplan_run_code.",
                tool=resolved,
                extra={
                    "required_acknowledgements": required_acks,
                    "missing_acknowledgements": missing_acks,
                    "annotations": annotations_to_dict(annotations),
                },
            )

        self.calls += 1

        if self.dry_run and not is_read_only:
            coerced = self._validate_for_dry_run(resolved, kwargs)
            self.planned_calls.append({
                "tool": resolved,
                "arguments": coerced,
                "required_acknowledgements": required_acks,
            })
            return {
                "success": True,
                "dry_run": True,
                "planned": True,
                "tool": resolved,
                "arguments": coerced,
            }

        res = self.registry.call(resolved, kwargs, acknowledge_risks=required_acks)
        self.executed_tools.append(resolved)
        if isinstance(res, dict) and res.get("success") is False:
            raise _UserError(f"{resolved} failed: {res.get('error', res)}")
        return res

    def _validate_for_dry_run(self, resolved: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        func = self.registry.resolve(resolved)
        if func is None:
            raise CodeModeRefused(f"Tool {resolved!r} is no longer available.", tool=resolved)
        sig = self.registry._signature(resolved, func)
        if sig is not None:
            variadic = (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
            accepts_extra = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            valid = [p.name for p in sig.parameters.values() if p.kind not in variadic]
            if not accepts_extra:
                unknown = [k for k in kwargs if k not in valid]
                if unknown:
                    raise _UserError(f"Unknown argument(s) for {resolved}: {', '.join(sorted(unknown))}.")
            required = [
                p.name for p in sig.parameters.values()
                if p.default is inspect.Parameter.empty and p.kind not in variadic
            ]
            missing = [r for r in required if r not in kwargs]
            if missing:
                raise _UserError(f"Missing required argument(s) for {resolved}: {', '.join(missing)}.")
        try:
            coerced = self.registry._coerce_arguments(self.registry._metadata(resolved, func), dict(kwargs))
        except Exception as e:
            raise _UserError(f"Argument validation failed for {resolved}: {e}") from e
        exclusive_error = validate_exclusive_arguments(resolved, coerced)
        if exclusive_error:
            raise _UserError(exclusive_error)
        return coerced


def _validate_ast(tree: ast.AST) -> None:
    """Reject disallowed syntax before executing a single instruction."""
    for node in ast.walk(tree):
        if isinstance(node, _DISALLOWED_NODES):
            raise CodeModeRefused(f"{type(node).__name__} is not allowed in eplan_run_code.")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise CodeModeRefused(f"Private/dunder attribute access ({node.attr!r}) is forbidden in eplan_run_code.")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise CodeModeRefused(f"Dunder name ({node.id!r}) is forbidden in eplan_run_code.")


class _Evaluator:
    def __init__(self, proxy: _EplanProxy, limits: CodeModeLimits):
        self.proxy = proxy
        self.limits = limits
        self.steps = 0
        self.depth = 0
        self.logs: List[str] = []
        self._log_bytes = 0
        self.builtins = self._make_builtins()

    def _tick(self) -> None:
        self.steps += 1
        if self.steps > self.limits.max_steps:
            raise CodeModeBudgetError(f"Step limit exceeded (max {self.limits.max_steps}).")

    def _safe_print(self, *args: Any, sep: str = " ") -> None:
        line = sep.join(str(a) for a in args)
        encoded = line.encode("utf-8")
        remaining = self.limits.max_log_bytes - self._log_bytes
        if remaining <= 0:
            return
        if len(encoded) > remaining:
            line = encoded[:remaining].decode("utf-8", errors="ignore")
            encoded = line.encode("utf-8")
        self._log_bytes += len(encoded)
        self.logs.append(line)

    def _safe_range(self, *args: Any) -> range:
        r = range(*args)
        if len(r) > self.limits.max_range:
            raise CodeModeBudgetError(f"range() size {len(r)} exceeds limit {self.limits.max_range}.")
        return r

    def _safe_isinstance(self, obj: Any, typ: Any) -> bool:
        if isinstance(typ, tuple):
            if not all(t in _SAFE_TYPES for t in typ):
                raise CodeModeRefused("isinstance() only allows primitive types in eplan_run_code.")
            return isinstance(obj, typ)
        if typ not in _SAFE_TYPES:
            raise CodeModeRefused("isinstance() only allows primitive types in eplan_run_code.")
        return isinstance(obj, typ)

    def _make_builtins(self) -> Dict[str, Any]:
        return {
            "len": len,
            "range": self._safe_range,
            "enumerate": enumerate,
            "zip": zip,
            "sorted": sorted,
            "reversed": reversed,
            "min": min,
            "max": max,
            "sum": sum,
            "abs": abs,
            "round": round,
            "int": int,
            "float": float,
            "str": str,
            "bool": bool,
            "list": list,
            "dict": dict,
            "set": set,
            "tuple": tuple,
            "any": any,
            "all": all,
            "isinstance": self._safe_isinstance,
            "print": self._safe_print,
            "True": True,
            "False": False,
            "None": None,
            "eplan": self.proxy,
        }

    def run(self, tree: ast.Module) -> Any:
        env: Dict[str, Any] = {}
        last_expr: Any = None
        for stmt in tree.body:
            if isinstance(stmt, ast.Expr):
                last_expr = self._eval_expr(stmt.value, env)
            else:
                self._exec_stmt(stmt, env)
        return env["result"] if "result" in env else last_expr

    def _exec_block(self, stmts: Sequence[ast.stmt], env: Dict[str, Any]) -> None:
        for stmt in stmts:
            self._exec_stmt(stmt, env)

    def _exec_stmt(self, stmt: ast.stmt, env: Dict[str, Any]) -> None:
        self._tick()
        if isinstance(stmt, ast.Pass):
            return
        if isinstance(stmt, ast.Expr):
            self._eval_expr(stmt.value, env)
            return
        if isinstance(stmt, ast.Assign):
            val = self._eval_expr(stmt.value, env)
            for target in stmt.targets:
                self._assign(target, val, env)
            return
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                val = self._eval_expr(stmt.value, env)
                self._assign(stmt.target, val, env)
            return
        if isinstance(stmt, ast.AugAssign):
            cur = self._eval_expr(stmt.target, env)
            rhs = self._eval_expr(stmt.value, env)
            val = self._apply_binop(stmt.op, cur, rhs)
            self._assign(stmt.target, val, env)
            return
        if isinstance(stmt, ast.If):
            if self._eval_expr(stmt.test, env):
                self._exec_block(stmt.body, env)
            else:
                self._exec_block(stmt.orelse, env)
            return
        if isinstance(stmt, ast.For):
            iterable = self._eval_expr(stmt.iter, env)
            broke = False
            for item in iterable:
                self._tick()
                self._assign(stmt.target, item, env)
                try:
                    self._exec_block(stmt.body, env)
                except _ContinueSignal:
                    continue
                except _BreakSignal:
                    broke = True
                    break
            if not broke and stmt.orelse:
                self._exec_block(stmt.orelse, env)
            return
        if isinstance(stmt, ast.While):
            broke = False
            while self._eval_expr(stmt.test, env):
                self._tick()
                try:
                    self._exec_block(stmt.body, env)
                except _ContinueSignal:
                    continue
                except _BreakSignal:
                    broke = True
                    break
            if not broke and stmt.orelse:
                self._exec_block(stmt.orelse, env)
            return
        if isinstance(stmt, ast.Break):
            raise _BreakSignal()
        if isinstance(stmt, ast.Continue):
            raise _ContinueSignal()
        if isinstance(stmt, ast.Return):
            val = self._eval_expr(stmt.value, env) if stmt.value is not None else None
            raise _ReturnSignal(val)
        if isinstance(stmt, ast.FunctionDef):
            if stmt.decorator_list:
                raise CodeModeRefused("Decorators are not allowed in eplan_run_code.")
            env[stmt.name] = _UserFunction(stmt.name, stmt.args, stmt.body, env)
            return
        if isinstance(stmt, ast.Try):
            try:
                self._exec_block(stmt.body, env)
            except (CodeModeRefused, CodeModeBudgetError):
                raise
            except _UserError as exc:
                handled = False
                for handler in stmt.handlers:
                    if handler.name:
                        env[handler.name] = str(exc)
                    self._exec_block(handler.body, env)
                    handled = True
                    break
                if not handled:
                    raise
            except Exception as exc:
                handled = False
                for handler in stmt.handlers:
                    if handler.name:
                        env[handler.name] = str(exc)
                    self._exec_block(handler.body, env)
                    handled = True
                    break
                if not handled:
                    raise _UserError(str(exc)) from exc
            else:
                if stmt.orelse:
                    self._exec_block(stmt.orelse, env)
            finally:
                if stmt.finalbody:
                    self._exec_block(stmt.finalbody, env)
            return
        if isinstance(stmt, ast.Raise):
            msg = str(self._eval_expr(stmt.exc, env)) if stmt.exc is not None else "raised error"
            raise _UserError(msg)
        if isinstance(stmt, ast.Assert):
            if not self._eval_expr(stmt.test, env):
                msg = str(self._eval_expr(stmt.msg, env)) if stmt.msg is not None else "assertion failed"
                raise _UserError(msg)
            return
        raise CodeModeRefused(f"Unsupported statement: {type(stmt).__name__}.")

    def _assign(self, target: ast.AST, value: Any, env: Dict[str, Any]) -> None:
        if isinstance(target, ast.Name):
            if target.id == "eplan":
                raise CodeModeRefused("Cannot overwrite the 'eplan' host object.")
            env[target.id] = value
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            vals = list(value)
            if len(vals) != len(target.elts):
                raise _UserError(f"Cannot unpack {len(vals)} values into {len(target.elts)} targets.")
            for elt, v in zip(target.elts, vals):
                self._assign(elt, v, env)
            return
        if isinstance(target, ast.Subscript):
            container = self._eval_expr(target.value, env)
            key = self._eval_slice(target.slice, env)
            if not isinstance(container, (list, dict)):
                raise _UserError("Subscript assignment is only allowed on lists and dicts.")
            container[key] = value
            return
        raise CodeModeRefused(f"Unsupported assignment target: {type(target).__name__}.")

    def _apply_binop(self, op: ast.operator, left: Any, right: Any) -> Any:
        if isinstance(op, ast.Pow) and isinstance(right, (int, float)) and abs(right) > self.limits.max_pow_exp:
            raise CodeModeBudgetError(f"Exponent {right} exceeds limit {self.limits.max_pow_exp}.")
        if isinstance(op, ast.Mult) and isinstance(left, (str, list, tuple)) and isinstance(right, int):
            if len(left) * max(right, 0) > self.limits.max_result_bytes:
                raise CodeModeBudgetError("Sequence repetition exceeds size limit.")
        if isinstance(op, ast.Mult) and isinstance(right, (str, list, tuple)) and isinstance(left, int):
            if len(right) * max(left, 0) > self.limits.max_result_bytes:
                raise CodeModeBudgetError("Sequence repetition exceeds size limit.")
        fn = _BIN_OPS.get(type(op))
        if fn is None:
            raise CodeModeRefused(f"Unsupported operator: {type(op).__name__}.")
        return fn(left, right)

    def _eval_slice(self, node: ast.AST, env: Dict[str, Any]) -> Any:
        if isinstance(node, ast.Slice):
            lo = self._eval_expr(node.lower, env) if node.lower is not None else None
            hi = self._eval_expr(node.upper, env) if node.upper is not None else None
            step = self._eval_expr(node.step, env) if node.step is not None else None
            return slice(lo, hi, step)
        return self._eval_expr(node, env)

    def _eval_expr(self, node: ast.expr, env: Dict[str, Any]) -> Any:
        self._tick()
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id in self.builtins:
                return self.builtins[node.id]
            raise _UserError(f"Name {node.id!r} is not defined.")
        if isinstance(node, ast.List):
            return [self._eval_expr(e, env) for e in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self._eval_expr(e, env) for e in node.elts)
        if isinstance(node, ast.Set):
            return {self._eval_expr(e, env) for e in node.elts}
        if isinstance(node, ast.Dict):
            out: Dict[Any, Any] = {}
            for k, v in zip(node.keys, node.values):
                if k is None:
                    mapping = self._eval_expr(v, env)
                    if not isinstance(mapping, dict):
                        raise _UserError("Dict unpacking requires a dict.")
                    out.update(mapping)
                else:
                    out[self._eval_expr(k, env)] = self._eval_expr(v, env)
            return out
        if isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                if isinstance(v, ast.FormattedValue):
                    val = self._eval_expr(v.value, env)
                    fmt = self._eval_expr(v.format_spec, env) if v.format_spec is not None else ""
                    parts.append(format(val, fmt))
                else:
                    parts.append(str(self._eval_expr(v, env)))
            return "".join(parts)
        if isinstance(node, ast.BinOp):
            return self._apply_binop(node.op, self._eval_expr(node.left, env), self._eval_expr(node.right, env))
        if isinstance(node, ast.UnaryOp):
            fn = _UNARY_OPS.get(type(node.op))
            if fn is None:
                raise CodeModeRefused(f"Unsupported unary operator: {type(node.op).__name__}.")
            return fn(self._eval_expr(node.operand, env))
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                val = True
                for v in node.values:
                    val = self._eval_expr(v, env)
                    if not val:
                        return val
                return val
            val = False
            for v in node.values:
                val = self._eval_expr(v, env)
                if val:
                    return val
            return val
        if isinstance(node, ast.Compare):
            left = self._eval_expr(node.left, env)
            for op, comp in zip(node.ops, node.comparators):
                right = self._eval_expr(comp, env)
                fn = _CMP_OPS.get(type(op))
                if fn is None:
                    raise CodeModeRefused(f"Unsupported comparison: {type(op).__name__}.")
                if not fn(left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return self._eval_expr(node.body, env) if self._eval_expr(node.test, env) else self._eval_expr(node.orelse, env)
        if isinstance(node, ast.Subscript):
            container = self._eval_expr(node.value, env)
            key = self._eval_slice(node.slice, env)
            return container[key]
        if isinstance(node, ast.Attribute):
            obj = self._eval_expr(node.value, env)
            return self._resolve_attr(obj, node.attr)
        if isinstance(node, ast.Call):
            return self._eval_call(node, env)
        if isinstance(node, ast.ListComp):
            return self._eval_comp(node.generators, lambda e: self._eval_expr(node.elt, e), env)
        if isinstance(node, ast.SetComp):
            return set(self._eval_comp(node.generators, lambda e: self._eval_expr(node.elt, e), env))
        if isinstance(node, ast.GeneratorExp):
            return self._eval_comp(node.generators, lambda e: self._eval_expr(node.elt, e), env)
        if isinstance(node, ast.DictComp):
            pairs = self._eval_comp(
                node.generators,
                lambda e: (self._eval_expr(node.key, e), self._eval_expr(node.value, e)),
                env,
            )
            return dict(pairs)
        if isinstance(node, ast.Lambda):
            return _LambdaFunction(node.args, node.body, env)
        raise CodeModeRefused(f"Unsupported expression: {type(node).__name__}.")

    def _eval_comp(self, generators: List[ast.comprehension], emit, env: Dict[str, Any]) -> List[Any]:
        out: List[Any] = []

        def walk(idx: int, local: Dict[str, Any]) -> None:
            if idx == len(generators):
                out.append(emit(local))
                return
            gen = generators[idx]
            for item in self._eval_expr(gen.iter, local):
                self._tick()
                nxt = dict(local)
                self._assign(gen.target, item, nxt)
                if all(self._eval_expr(cond, nxt) for cond in gen.ifs):
                    walk(idx + 1, nxt)

        walk(0, dict(env))
        return out

    def _resolve_attr(self, obj: Any, attr: str) -> Any:
        if attr.startswith("_"):
            raise CodeModeRefused(f"Attribute {attr!r} is forbidden in eplan_run_code.")
        if isinstance(obj, _EplanProxy):
            return _ToolCallable(obj, attr)
        if isinstance(obj, str) and attr in _STR_METHODS:
            return getattr(obj, attr)
        if isinstance(obj, list) and attr in _LIST_METHODS:
            return getattr(obj, attr)
        if isinstance(obj, dict) and attr in _DICT_METHODS:
            return getattr(obj, attr)
        if isinstance(obj, set) and attr in _SET_METHODS:
            return getattr(obj, attr)
        if isinstance(obj, tuple) and attr in _TUPLE_METHODS:
            return getattr(obj, attr)
        raise CodeModeRefused(f"Attribute {attr!r} on {type(obj).__name__} is not allowed in eplan_run_code.")

    def _eval_call(self, node: ast.Call, env: Dict[str, Any]) -> Any:
        callee = self._eval_expr(node.func, env)
        pos_args: List[Any] = []
        for a in node.args:
            if isinstance(a, ast.Starred):
                pos_args.extend(self._eval_expr(a.value, env))
            else:
                pos_args.append(self._eval_expr(a, env))
        kw_args: Dict[str, Any] = {}
        for kw in node.keywords:
            if kw.arg is None:
                mapping = self._eval_expr(kw.value, env)
                if not isinstance(mapping, dict):
                    raise _UserError("**kwargs unpacking requires a dict.")
                kw_args.update(mapping)
            else:
                kw_args[kw.arg] = self._eval_expr(kw.value, env)

        if isinstance(callee, _ToolCallable):
            if pos_args:
                if len(pos_args) == 1 and isinstance(pos_args[0], dict) and not kw_args:
                    kw_args = dict(pos_args[0])
                else:
                    raise _UserError(f"eplan.{callee.name}() takes keyword arguments (or a single dict).")
            return callee.proxy.call_tool(callee.name, kw_args)

        if isinstance(callee, (_UserFunction, _LambdaFunction)):
            return self._call_user_fn(callee, pos_args, kw_args)

        if callable(callee):
            return callee(*pos_args, **kw_args)

        raise _UserError(f"Object of type {type(callee).__name__} is not callable.")

    def _call_user_fn(self, fn: Any, pos_args: List[Any], kw_args: Dict[str, Any]) -> Any:
        if self.depth >= self.limits.max_recursion:
            raise CodeModeBudgetError(f"Recursion limit exceeded (max {self.limits.max_recursion}).")
        self.depth += 1
        try:
            local = dict(fn.closure)
            arg_names = [a.arg for a in fn.args.args]
            defaults = fn.args.defaults
            n_req = len(arg_names) - len(defaults)
            if len(pos_args) > len(arg_names):
                raise _UserError(f"Too many positional arguments (expected at most {len(arg_names)}).")
            for name, val in zip(arg_names, pos_args):
                local[name] = val
            for k, v in kw_args.items():
                if k not in arg_names:
                    raise _UserError(f"Unexpected keyword argument {k!r}.")
                if k in local and k in arg_names[:len(pos_args)]:
                    raise _UserError(f"Multiple values for argument {k!r}.")
                local[k] = v
            for idx, name in enumerate(arg_names):
                if name not in local:
                    if idx >= n_req:
                        local[name] = self._eval_expr(defaults[idx - n_req], fn.closure)
                    else:
                        raise _UserError(f"Missing required argument {name!r}.")
            if isinstance(fn, _LambdaFunction):
                return self._eval_expr(fn.body, local)
            try:
                self._exec_block(fn.body, local)
            except _ReturnSignal as ret:
                return ret.value
            return None
        finally:
            self.depth -= 1


def _to_json_safe(value: Any, max_bytes: int) -> Any:
    try:
        serialized = json.dumps(value, default=str)
    except (TypeError, ValueError) as e:
        raise CodeModeError(f"Result cannot be serialized to JSON: {e}") from e
    if len(serialized.encode("utf-8")) > max_bytes:
        raise CodeModeBudgetError(f"Result size exceeds limit ({max_bytes} bytes).")
    return json.loads(serialized)


def run_code(
    registry: Any,
    code: str,
    dry_run: bool = False,
    acknowledge_risks: Optional[Sequence[str]] = None,
    limits: Optional[CodeModeLimits] = None,
) -> Dict[str, Any]:
    """Execute a sandboxed Python program against `registry`."""
    limits = limits or CodeModeLimits()
    if not isinstance(code, str) or not code.strip():
        return {"success": False, "error": "code must be a non-empty Python program."}

    try:
        acknowledged = _parse_risks(acknowledge_risks)
        tree = ast.parse(code, mode="exec")
        _validate_ast(tree)
    except SyntaxError as e:
        return {"success": False, "error": f"Python syntax error at line {e.lineno}: {e.msg}"}
    except CodeModeRefused as e:
        out: Dict[str, Any] = {"success": False, "refused": True, "error": str(e)}
        if e.tool:
            out["tool"] = e.tool
        out.update(e.extra)
        return out

    bridge = _CheckedRegistryBridge(
        registry,
        dry_run=bool(dry_run),
        acknowledged=acknowledged,
        limits=limits,
    )
    evaluator = _Evaluator(_EplanProxy(bridge), limits)

    try:
        raw_result = evaluator.run(tree)
        result = _to_json_safe(raw_result, limits.max_result_bytes)
    except CodeModeRefused as e:
        out = {
            "success": False,
            "refused": True,
            "error": str(e),
            "logs": evaluator.logs,
            "calls": bridge.calls,
            "executed_tools": bridge.executed_tools,
        }
        if e.tool:
            out["tool"] = e.tool
        out.update(e.extra)
        return out
    except CodeModeBudgetError as e:
        return {
            "success": False,
            "budget_exceeded": True,
            "error": str(e),
            "logs": evaluator.logs,
            "calls": bridge.calls,
            "executed_tools": bridge.executed_tools,
        }
    except (_UserError, CodeModeError) as e:
        return {
            "success": False,
            "error": str(e),
            "logs": evaluator.logs,
            "calls": bridge.calls,
            "executed_tools": bridge.executed_tools,
        }
    except Exception as e:
        return {
            "success": False,
            "error": f"Runtime error: {e}",
            "logs": evaluator.logs,
            "calls": bridge.calls,
            "executed_tools": bridge.executed_tools,
        }

    reply: Dict[str, Any] = {
        "success": True,
        "dry_run": bool(dry_run),
        "result": result,
        "logs": evaluator.logs,
        "calls": bridge.calls,
        "executed_tools": bridge.executed_tools,
    }
    if dry_run:
        reply["planned_calls"] = bridge.planned_calls
        reply["planned_count"] = len(bridge.planned_calls)
    return reply


def make_run_code_tool(registry: Any):
    """Build the `eplan_run_code` MCP tool bound to `registry`."""

    def run_code_tool(
        code: str,
        dry_run: bool = False,
        acknowledge_risks: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Run a sandboxed Python program against EPLAN MCP tools (`eplan.<tool>(...)`).

        Preferred for AI agents running multi-step workflows, loops, bulk updates,
        or read-then-branch logic so intermediate EPLAN data stays inside the server
        instead of passing through model context.

        Args:
            code: Synchronous Python program calling `eplan.<tool_name>(...)` (with
                or without the `eplan_` prefix). Assign to `result` or end with an
                expression to return JSON; `print(...)` is captured in `logs`.
                No imports, files, network, or dunder access.
            dry_run: When True, read-only tools execute normally against EPLAN while
                mutating tools are validated and recorded in `planned_calls` without
                executing.
            acknowledge_risks: Risk tokens required by any mutating tools called by
                the program (e.g. `["changesProject"]`, `["changesProject", "destructive"]`).
                Every call inside the program is checked against these tokens.
        """
        return run_code(
            registry,
            code=code,
            dry_run=dry_run,
            acknowledge_risks=acknowledge_risks,
        )

    run_code_tool.__name__ = "eplan_run_code"
    return run_code_tool
