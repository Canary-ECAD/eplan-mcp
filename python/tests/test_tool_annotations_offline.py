"""Offline tests for the tool contract (tool_annotations.py, tools.json).

Every published tool must say what it does: the four MCP annotations, set
explicitly, and the EPLAN facts under _meta["canary-ecad/eplan"]. Clients
decide from them whether to ask before a call, so a new tool
without them must fail here rather than reach a release.
"""

import asyncio
import json
import os
import subprocess
import sys

import pytest

from tool_annotations import FLAGS, META_KEY, TOOL_FLAGS, annotate, parse_flags

ANNOTATIONS = ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint")
FACTS = ("changesProject", "runsCode", "changesEplan")
SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _tools(mode):
    import server

    app, _, _ = server.build_app(mode)
    return asyncio.run(app.list_tools())


@pytest.fixture(scope="module", params=["full", "discovery"])
def tools(request, monkeypatch_module):
    monkeypatch_module.delenv("EPLAN_MCP_EXTENSIONS", raising=False)
    return _tools(request.param)


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


def test_every_tool_has_all_four_annotations(tools):
    missing = [t.name for t in tools
               if t.annotations is None
               or any(getattr(t.annotations, key) is None for key in ANNOTATIONS)]
    assert missing == [], "add these tools to TOOL_FLAGS in tool_annotations.py"


def test_every_tool_has_the_eplan_facts(tools):
    missing = [t.name for t in tools
               if not isinstance((t.meta or {}).get(META_KEY), dict)
               or any(not isinstance(t.meta[META_KEY].get(k), bool) for k in FACTS)]
    assert missing == []


def test_the_facts_reach_the_wire_as_meta(tools):
    # MCP serialises Tool.meta as "_meta"; that is the key other clients read.
    wire = tools[0].model_dump(by_alias=True, exclude_none=True)
    assert META_KEY in wire["_meta"]


def test_no_tool_in_the_table_is_stale():
    import server
    known = {t.name for t in _tools("full")} | {t.name for t in _tools("discovery")}
    # Library script tools are published only with EPLAN_MCP_SCRIPT_TOOLS=publish; discovery
    # mode indexes them.
    known |= set(server.build_app("discovery")[1].names())
    assert sorted(set(TOOL_FLAGS) - known) == []


def test_every_flag_string_parses():
    for name, flags in TOOL_FLAGS.items():
        assert parse_flags(flags) <= FLAGS, name


def test_read_tools_change_nothing(tools):
    for tool in tools:
        if tool.annotations.read_only_hint:
            facts = tool.meta[META_KEY]
            assert not tool.annotations.destructive_hint, tool.name
            assert not facts["changesProject"], tool.name
            assert not facts["changesEplan"], tool.name
            # runsCode may be true: a read-only script/reflection still runs code.


def test_open_world_tools_are_the_network_and_arbitrary_code_tools(tools):
    # Data Portal / downloads / remote connect, plus catch-alls and add-in /
    # script registration that can execute code able to reach outside EPLAN.
    names = {t.name for t in tools}
    if "eplan_tools_call" in names:
        expected = ["eplan_action_run", "eplan_connect", "eplan_run_code", "eplan_tools_call"]
    else:
        expected = sorted([
            "eplan_action_run", "eplan_addin_build", "eplan_addin_deploy",
            "eplan_addin_update", "eplan_connect",
            "eplan_dataportal_add_to_download_list", "eplan_dataportal_api_catalog",
            "eplan_dataportal_api_download", "eplan_dataportal_api_download_list",
            "eplan_dataportal_api_find_parts", "eplan_dataportal_api_get_part",
            "eplan_dataportal_api_search_parts", "eplan_dataportal_search_count",
            "eplan_execute_custom_script", "eplan_execute_raw_action",
            "eplan_execute_script", "eplan_load_api_module",
            "eplan_lock_unlock_all_objects",
            "eplan_load_api_module_net", "eplan_register_addon",
            "eplan_register_custom_property_editor", "eplan_register_script",
            "eplan_run_code", "eplan_run_project_action", "eplan_script_host_install",
            "eplan_script_run", "eplan_ui_dismiss_watch_start", "eplan_ui_drive",
            "eplan_unregister_addon", "eplan_unregister_script",
        ])
    assert sorted(t.name for t in tools if t.annotations.open_world_hint) == expected

@pytest.mark.parametrize("flags", ["read project", "read destructive", "read eplan", "write"])
def test_contradictory_or_unknown_flags_are_rejected(flags):
    with pytest.raises(ValueError):
        parse_flags(flags)


def test_project_argument_comes_from_the_signature():
    def demo(page: str, project_name: str = None):
        pass

    _, meta = annotate("demo", demo, table={"demo": "project"})
    assert meta[META_KEY] == {"changesProject": True, "runsCode": False,
                              "changesEplan": False, "projectArgument": "project_name"}


def test_an_unknown_tool_gets_conservative_annotations():
    annotations, meta = annotate("eplan_not_a_tool")
    assert annotations.title == "EPLAN Not A Tool"
    assert annotations.read_only_hint is False
    assert annotations.destructive_hint is True
    assert annotations.idempotent_hint is False
    assert annotations.open_world_hint is True
    assert meta[META_KEY] == {"changesProject": True, "runsCode": True,
                              "changesEplan": True}


@pytest.mark.parametrize("name,expected", [
    ("eplan_get_current_project", {"readOnlyHint": True, "destructiveHint": False}),
    ("eplan_export_pdf_project", {"readOnlyHint": False, "destructiveHint": True}),
    ("eplan_renumber_devices", {"readOnlyHint": False, "destructiveHint": False}),
    ("eplan_delete_device_list", {"readOnlyHint": False, "destructiveHint": True}),
])
def test_examples(name, expected):
    annotations, meta = annotate(name)
    assert {k: getattr(annotations, {"readOnlyHint": "read_only_hint", "destructiveHint": "destructive_hint"}[k]) for k in expected} == expected
    assert META_KEY in meta


def test_scripts_and_actions_run_code():
    for name in ("eplan_execute_script", "eplan_action_run", "eplan_execute_raw_action",
                 "eplan_run_project_action", "eplan_register_addon"):
        assert annotate(name)[1][META_KEY]["runsCode"] is True, name


def test_extension_modules_can_state_their_facts(tmp_path, monkeypatch):
    import server

    (tmp_path / "site_tools.py").write_text(
        "__all__ = ['site_read', 'site_write']\n"
        "TOOL_FLAGS = {'site_read': 'read'}\n"
        "def site_read() -> dict:\n    return {}\n"
        "def site_write() -> dict:\n    return {}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EPLAN_MCP_EXTENSIONS", str(tmp_path))
    app, _, _ = server.build_app("full")
    by_name = {t.name: t for t in asyncio.run(app.list_tools())}
    assert by_name["eplan_site_read"].annotations.read_only_hint is True
    # Undeclared extension tools are conservative, never implicitly safe.
    assert by_name["eplan_site_write"].annotations.read_only_hint is False
    assert by_name["eplan_site_write"].annotations.destructive_hint is True
    assert by_name["eplan_site_write"].annotations.open_world_hint is True


def test_tools_json_is_up_to_date():
    result = subprocess.run(
        [sys.executable, os.path.join(SERVER_ROOT, "tools", "dump_tools.py"), "--check"],
        capture_output=True, text=True, env={**os.environ, "EPLAN_MCP_EXTENSIONS": ""},
    )
    assert result.returncode == 0, result.stderr


def test_release_notes_flag_a_tool_that_became_read_only(tmp_path):
    sys.path.insert(0, os.path.join(SERVER_ROOT, "tools"))
    try:
        import release_notes
    finally:
        sys.path.pop(0)
    write = {"name": "eplan_x", "annotations": {"readOnlyHint": False},
             "facts": {"changesProject": True}}
    read = {"name": "eplan_x", "annotations": {"readOnlyHint": True},
            "facts": {"changesProject": False}}
    new = {"name": "eplan_new", "annotations": {"readOnlyHint": True}, "facts": {}}
    text = release_notes.notes({"eplan_x": write, "eplan_gone": write},
                               {"eplan_x": read, "eplan_new": new})
    assert "**Warning:** `eplan_x` used to change something and is now read-only" in text
    assert "### Added" in text and "`eplan_new`" in text
    assert "### Removed" in text and "`eplan_gone`" in text
    assert "**Warning:** `eplan_gone` was removed or renamed" in text
    assert "readOnlyHint false → true" in text
    assert release_notes.notes(None, {"a": new}).startswith("Tool contract: 1 tools")


def test_tools_json_says_what_every_tool_does():
    # From TOOL_FLAGS or the function's own __tool_flags__.
    with open(os.path.join(SERVER_ROOT, "tools.json"), encoding="utf-8") as f:
        published = json.load(f)
    assert [t["name"] for t in published["tools"] if not t["facts"]] == []


def test_a_function_may_carry_its_own_flags_and_the_table_wins():
    def tool(project=None):
        pass
    tool.__tool_flags__ = "project destructive"
    annotations, meta = annotate("eplan_not_in_the_table", tool)
    assert annotations.destructive_hint is True and meta[META_KEY]["changesProject"] is True
    assert meta[META_KEY]["projectArgument"] == "project"
    annotations, _ = annotate("eplan_ping", tool)
    assert annotations.read_only_hint is True
    annotations, meta = annotate("eplan_not_in_the_table", lambda: None)
    assert annotations.read_only_hint is False and meta[META_KEY]["runsCode"] is True
