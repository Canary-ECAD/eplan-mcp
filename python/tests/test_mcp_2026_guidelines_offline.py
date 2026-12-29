"""MCP 2026-07-28 / SDK 2.x conformance tests (offline, no EPLAN)."""

import asyncio
import importlib.metadata
import json
import os

import pytest
from starlette.testclient import TestClient

import server
from http_transport import HttpConfig, build_http_app, http_config_from_env
from tool_contract import OUTPUT_SCHEMA

TOKEN = "test-token-that-is-long-enough-123456"


@pytest.fixture(scope="module")
def discovery():
    os.environ["EPLAN_MCP_EXTENSIONS"] = ""
    return server.build_app("discovery")


def _modern_headers(method, token=None):
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": method,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _modern_body(method, params=None):
    params = dict(params or {})
    params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"},
    }
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def test_sdk_is_2x_and_server_metadata_is_explicit(discovery):
    version = importlib.metadata.version("mcp")
    assert 2 <= int(version.split(".")[0]) < 3
    app, _, _ = discovery
    assert app.name == "eplan-mcp"
    assert app.title == "EPLAN MCP Server"
    assert app.description
    assert app.version == server.SERVER_VERSION
    assert app.website_url == "https://covaga.dev"


def test_tools_list_has_titles_annotations_and_output_schema(discovery):
    app, _, _ = discovery
    tools = asyncio.run(app.list_tools())
    assert len(tools) == 17
    for tool in tools:
        assert tool.title, tool.name
        assert tool.annotations is not None, tool.name
        assert tool.annotations.title == tool.title, tool.name
        assert tool.input_schema.get("additionalProperties") is False, tool.name
        assert tool.output_schema == OUTPUT_SCHEMA, tool.name
        wire = tool.model_dump(by_alias=True, exclude_none=True)
        assert wire["title"] == tool.title
        assert wire["outputSchema"] == OUTPUT_SCHEMA
        assert "_meta" in wire


def test_success_and_business_failure_results_are_structured(discovery):
    app, _, _ = discovery

    ok = asyncio.run(app.call_tool("eplan_action_catalog", {"search": "backup", "limit": 1}))
    assert ok.is_error is False
    assert ok.structured_content["success"] is True
    assert json.loads(ok.content[0].text) == ok.structured_content

    bad = asyncio.run(app.call_tool("eplan_tools_describe", {"names": "no_such_tool_xyz"}))
    assert bad.is_error is True
    assert bad.structured_content["success"] is False
    assert json.loads(bad.content[0].text)["success"] is False


def test_unknown_and_out_of_range_arguments_are_rejected(discovery):
    app, _, _ = discovery
    with pytest.raises(Exception) as unknown:
        asyncio.run(app.call_tool("eplan_action_catalog", {"no_such_argument": 1}))
    assert "Extra inputs are not permitted" in str(unknown.value)

    with pytest.raises(Exception) as ranged:
        asyncio.run(app.call_tool("eplan_action_catalog", {"limit": -1}))
    assert "greater than or equal to 0" in str(ranged.value)


def test_discovery_search_and_describe_expose_safety_and_schemas(discovery):
    _, registry, _ = discovery
    row = next(
        t for t in registry.search("export_pdf_project")["tools"]
        if t["name"] == "eplan_export_pdf_project"
    )
    assert row["title"] == "EPLAN Export PDF Project"
    assert row["annotations"]["destructiveHint"] is True
    assert row["annotations"]["readOnlyHint"] is False
    assert row["facts"]["changesProject"] is False
    assert row["required_acknowledgements"] == ["destructive"]
    assert "inputSchema" not in row  # search stays compact

    described = registry.describe("eplan_export_pdf_project")["tools"][0]
    assert described["annotations"] == row["annotations"]
    assert described["facts"] == row["facts"]
    assert described["required_acknowledgements"] == ["destructive"]
    assert described["inputSchema"]["additionalProperties"] is False
    assert described["inputSchema"]["properties"]["black_white"]["enum"] == [0, 1, 2, 3]
    zoom = described["inputSchema"]["properties"]["zoom_level"]["anyOf"][0]
    assert zoom["minimum"] == 1 and zoom["maximum"] == 3500
    assert described["outputSchema"] == OUTPUT_SCHEMA


def test_discovery_call_requires_acknowledgement_and_propagates_failure(discovery, monkeypatch):
    app, registry, _ = discovery
    refused = asyncio.run(app.call_tool(
        "eplan_tools_call",
        {"name": "eplan_export_pdf_project", "arguments": {"export_file": "C:/out.pdf"}},
    ))
    assert refused.is_error is True
    assert refused.structured_content["missing_acknowledgements"] == ["destructive"]

    import api.actions as actions

    def fake_export(export_file: str) -> dict:
        return {"success": False, "error": "no project"}

    monkeypatch.setattr(actions, "export_pdf_project", fake_export)
    failed = asyncio.run(app.call_tool(
        "eplan_tools_call",
        {
            "name": "eplan_export_pdf_project",
            "arguments": {"export_file": "C:/out.pdf"},
            "acknowledge_risks": ["destructive"],
        },
    ))
    assert failed.is_error is True
    assert failed.structured_content == {"success": False, "error": "no project"}
    assert registry.call("eplan_tools_call", {}, ["changesProject"])["success"] is False


def test_resources_have_titles(discovery):
    app, _, _ = discovery
    resources = asyncio.run(app.list_resources())
    templates = asyncio.run(app.list_resource_templates())
    assert resources and all(r.title and r.name for r in resources)
    assert templates and all(r.title and r.name for r in templates)


def test_http_config_refuses_unsafe_binds():
    with pytest.raises(ValueError, match="without authentication"):
        http_config_from_env({"MCP_HOST": "192.168.1.20", "MCP_PORT": "8321"})
    with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
        http_config_from_env({
            "MCP_HOST": "0.0.0.0",
            "MCP_PORT": "8321",
            "EPLAN_MCP_HTTP_TOKEN": TOKEN,
        })
    with pytest.raises(ValueError, match="at least 24"):
        http_config_from_env({
            "MCP_HOST": "127.0.0.1",
            "EPLAN_MCP_HTTP_TOKEN": "short",
        })
    loopback = http_config_from_env({"MCP_HOST": "127.0.0.1", "MCP_PORT": "8321"})
    assert loopback.token is None
    assert "127.0.0.1:*" in loopback.allowed_hosts


def test_http_modern_discover_auth_host_and_origin():
    config = HttpConfig(host="127.0.0.1", port=8321, token=TOKEN)
    app, _, _ = server.build_app("discovery", http_config=config)
    http_app = build_http_app(app, config)
    with TestClient(http_app, base_url="http://127.0.0.1:8321") as client:
        no_auth = client.post(
            "/mcp", headers=_modern_headers("server/discover"),
            json=_modern_body("server/discover"),
        )
        assert no_auth.status_code == 401

        bad_token = client.post(
            "/mcp", headers=_modern_headers("server/discover", "wrong-token-wrong-token-123"),
            json=_modern_body("server/discover"),
        )
        assert bad_token.status_code == 401

        ok = client.post(
            "/mcp", headers=_modern_headers("server/discover", TOKEN),
            json=_modern_body("server/discover"),
        )
        assert ok.status_code == 200, ok.text
        result = ok.json()["result"]
        assert result["supportedVersions"] == ["2026-07-28"]
        assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "eplan-mcp"
        assert result["ttlMs"] == 300_000
        assert result["cacheScope"] == "private"

        bad_host = client.post(
            "/mcp",
            headers={**_modern_headers("server/discover", TOKEN), "Host": "evil.example"},
            json=_modern_body("server/discover"),
        )
        assert bad_host.status_code == 421

        bad_origin = client.post(
            "/mcp",
            headers={**_modern_headers("server/discover", TOKEN),
                     "Origin": "https://evil.example"},
            json=_modern_body("server/discover"),
        )
        assert bad_origin.status_code == 403


def test_http_legacy_initialize_and_tools_list(discovery):
    app, _, _ = discovery
    config = HttpConfig(host="127.0.0.1", port=8321)
    http_app = build_http_app(app, config)
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    with TestClient(http_app, base_url="http://127.0.0.1:8321") as client:
        init = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest-legacy", "version": "1"},
            },
        })
        assert init.status_code == 200, init.text
        assert "2025-11-25" in init.text
        session = init.headers["mcp-session-id"]
        legacy_headers = {
            **headers,
            "Mcp-Session-Id": session,
            "MCP-Protocol-Version": "2025-11-25",
        }
        notified = client.post("/mcp", headers=legacy_headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })
        assert notified.status_code in (200, 202)
        listed = client.post("/mcp", headers=legacy_headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
        })
        assert listed.status_code == 200, listed.text
        assert "eplan_tools_call" in listed.text
        assert "outputSchema" in listed.text


def test_http_rate_limit():
    from mcp.server import MCPServer

    small = MCPServer("rate-test", version="1")

    @small.tool()
    def ping() -> dict:
        return {"success": True}

    config = HttpConfig(host="127.0.0.1", port=8321, rate_limit_per_minute=2)
    with TestClient(build_http_app(small, config),
                    base_url="http://127.0.0.1:8321") as client:
        statuses = []
        for _ in range(3):
            response = client.post(
                "/mcp", headers=_modern_headers("server/discover"),
                json=_modern_body("server/discover"),
            )
            statuses.append(response.status_code)
        assert statuses == [200, 200, 429]


def test_server_json_is_an_honest_local_install_draft():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(root, "server.json"), encoding="utf-8") as f:
        data = json.load(f)
    assert data["name"] == "io.github.canary-ecad/eplan-mcp"
    assert len(data["description"]) <= 100
    assert data["version"] == server.SERVER_VERSION
    assert data["repository"]["url"] == "https://github.com/Canary-ECAD/eplan-mcp"
    # No public package or remote endpoint exists yet; do not invent one.
    assert "packages" not in data
    assert "remotes" not in data
    assert data["_meta"]["io.github.canary-ecad/local-install"]["draft"] is True
