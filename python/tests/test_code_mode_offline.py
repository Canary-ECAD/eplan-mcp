"""Offline tests for sandboxed code mode (`eplan_run_code`)."""

import asyncio
import types

import pytest

from code_mode import CodeModeLimits, run_code
from tool_annotations import annotate
from tool_registry import ToolRegistry


def _make_demo_registry():
    state = {"strips": {"-X1": ["1", "2"], "-X2": ["1"]}, "updates": []}

    def list_strips():
        """List terminal strips."""
        return {"success": True, "strips": list(state["strips"].keys())}

    def get_strip(strip: str):
        """Get terminals of a strip."""
        if strip not in state["strips"]:
            return {"success": False, "error": f"unknown strip {strip}"}
        return {"success": True, "strip": strip, "terminals": list(state["strips"][strip])}

    def set_terminal(strip: str, terminal: str, level: int = 1):
        """Set terminal level on a strip."""
        state["updates"].append((strip, terminal, level))
        return {"success": True, "strip": strip, "terminal": terminal, "level": level}

    def delete_strip(strip: str):
        """Delete a strip destructively."""
        state["strips"].pop(strip, None)
        return {"success": True, "deleted": strip}

    ns = types.SimpleNamespace(
        list_strips=list_strips,
        get_strip=get_strip,
        set_terminal=set_terminal,
        delete_strip=delete_strip,
    )
    reg = ToolRegistry()
    flags = {
        "eplan_list_strips": "read",
        "eplan_get_strip": "read",
        "eplan_set_terminal": "project",
        "eplan_delete_strip": "project destructive",
    }
    for attr in ("list_strips", "get_strip", "set_terminal", "delete_strip"):
        tname = "eplan_" + attr
        ann, meta = annotate(tname, getattr(ns, attr), table=flags)
        reg.add(tname, ns, attr, prefix="eplan_", published=False, annotations=ann, meta=meta)
    return reg, state


def test_read_branch_write_workflow_and_alias():
    reg, state = _make_demo_registry()
    code = """
updated = 0
for s in eplan.list_strips()["strips"]:
    info = eplan.eplan_get_strip(strip=s)
    for t in info["terminals"]:
        eplan.set_terminal(strip=s, terminal=t, level=2)
        updated += 1
print("done", updated)
result = {"updated": updated}
"""
    res = run_code(reg, code, acknowledge_risks=["changesProject"])
    assert res["success"] is True, res
    assert res["result"] == {"updated": 3}
    assert res["logs"] == ["done 3"]
    assert res["calls"] == 6
    assert state["updates"] == [("-X1", "1", 2), ("-X1", "2", 2), ("-X2", "1", 2)]


def test_200_calls_in_one_program():
    reg, state = _make_demo_registry()
    code = """
for i in range(200):
    eplan.set_terminal(strip="-X1", terminal=str(i + 1), level=1)
result = {"count": 200}
"""
    res = run_code(reg, code, acknowledge_risks=["changesProject"])
    assert res["success"] is True, res
    assert res["calls"] == 200
    assert len(state["updates"]) == 200


def test_dry_run_executes_reads_and_plans_validated_mutations():
    reg, state = _make_demo_registry()
    code = """
strips = eplan.list_strips()["strips"]
for s in strips:
    eplan.set_terminal(strip=s, terminal="1", level="3")
result = {"strips": len(strips)}
"""
    res = run_code(reg, code, dry_run=True)
    assert res["success"] is True, res
    assert res["dry_run"] is True
    assert res["planned_count"] == 2
    assert res["planned_calls"][0]["tool"] == "eplan_set_terminal"
    assert res["planned_calls"][0]["arguments"] == {"strip": "-X1", "terminal": "1", "level": 3}
    assert state["updates"] == [], "dry_run must never execute mutating tools"
    assert res["executed_tools"] == ["eplan_list_strips"]

    bad = run_code(reg, 'eplan.set_terminal(strip="-X1", bogus=1)', dry_run=True)
    assert bad["success"] is False
    assert "Unknown argument" in bad["error"]


def test_missing_risk_acknowledgement_refused_even_inside_try_except():
    reg, state = _make_demo_registry()
    code = """
try:
    eplan.delete_strip(strip="-X1")
except Exception:
    print("swallowed")
result = "bypassed"
"""
    res = run_code(reg, code, acknowledge_risks=["changesProject"])
    assert res["success"] is False
    assert res.get("refused") is True
    assert "destructive" in res.get("missing_acknowledgements", [])
    assert "-X1" in state["strips"]


@pytest.mark.parametrize("snippet", [
    "import os",
    "from pathlib import Path",
    "open('/etc/passwd')",
    "().__class__.__bases__[0].__subclasses__()",
    "eplan.eplan_run_code(code='1+1')",
    "eplan.eplan_tools_call(name='eplan_status')",
    "class Hack: pass",
])
def test_sandbox_blocks_imports_dunders_and_reentrancy(snippet):
    reg, _ = _make_demo_registry()
    res = run_code(reg, snippet, acknowledge_risks=["changesProject", "destructive"])
    assert res["success"] is False


def test_budgets_stop_infinite_loops_recursion_calls_logs_and_result():
    reg, _ = _make_demo_registry()
    limits = CodeModeLimits(max_steps=300, max_calls=5, max_recursion=10, max_log_bytes=16, max_result_bytes=32)

    loop_res = run_code(reg, "while True:\n    pass", limits=limits)
    assert loop_res["success"] is False and loop_res.get("budget_exceeded") is True

    rec_res = run_code(reg, "def f(n):\n    return f(n + 1)\nf(0)", limits=limits)
    assert rec_res["success"] is False and rec_res.get("budget_exceeded") is True

    calls_res = run_code(
        reg,
        "for i in range(10):\n    eplan.list_strips()",
        limits=limits,
    )
    assert calls_res["success"] is False and calls_res.get("budget_exceeded") is True
    assert calls_res["calls"] == 5

    log_res = run_code(reg, "print('0123456789')\nprint('abcdefghij')\nresult = 'ok'", limits=limits)
    assert log_res["success"] is True
    assert sum(len(s.encode("utf-8")) for s in log_res["logs"]) <= 16

    size_res = run_code(reg, "result = 'x' * 100", limits=limits)
    assert size_res["success"] is False and size_res.get("budget_exceeded") is True


def test_server_publishes_eplan_run_code_in_full_and_discovery_modes(monkeypatch):
    import server

    monkeypatch.delenv("EPLAN_MCP_ENABLE_TOOLS", raising=False)
    for mode in ("full", "discovery"):
        app, reg, _ = server.build_app(mode)
        tools = asyncio.run(app.list_tools())
        names = {t.name for t in tools}
        assert "eplan_run_code" in names, f"missing in {mode} mode"
        assert "eplan_run_code" in reg
        # Opt-in tools disabled by default are not reachable from code mode.
        res = run_code(reg, "eplan.eplan_ui_drive(action='click')", acknowledge_risks=["changesProject", "changesEplan", "destructive", "openWorld"])
        assert res["success"] is False and res.get("refused") is True

    # eplan_tools_describe includes code_mode_call signature.
    _, disc_reg, _ = server.build_app("discovery")
    desc = disc_reg.describe(["eplan_export_pdf_project"])
    assert desc["success"] is True
    assert desc["tools"][0]["code_mode_call"].startswith("eplan.export_pdf_project(")
