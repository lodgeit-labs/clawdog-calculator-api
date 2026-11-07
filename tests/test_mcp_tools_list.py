"""MCP ``tools/list`` protocol shape gate.

Asserts that the calculator registry surfaces correctly through the
``/mcp`` endpoint as MCP tools, with valid JSON Schema input refs and
the calc-URI embedded as a custom ``_calc_uri`` extension.

Phase 4 mut-2026-05-29-mc08 Option-A PR 2.

Lesson honours:
- #40 — production-bundle test exercises the LIVE deploy in
  ``test_production_bundle.py``; this test stays hermetic and asserts
  the MCP protocol shape against the FastAPI app's in-process surface
- #36 — bridge-layer logic asserted independent of route-handler
- #31 — n=2 calculators today (FBT + depreciation); test asserts exactly
  that count, not generalising beyond
"""
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def mcp_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Return a TestClient with the app's full router stack mounted."""
    # The autouse `_clawdog_rate_table_root_env` fixture from conftest sets the
    # hermetic rate-table root; the /mcp routes don't consume it but the
    # FastAPI app's other routes do, and `from api.main import app` triggers
    # registry init.
    from api.main import app

    return TestClient(app)


def _jsonrpc_call(
    client: TestClient,
    method: str,
    params: dict[str, Any] | None = None,
    request_id: int = 1,
) -> dict[str, Any]:
    """Helper: POST a JSON-RPC envelope to ``/mcp`` and parse the response."""
    envelope: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": method,
        "id": request_id,
    }
    if params is not None:
        envelope["params"] = params
    resp = client.post("/mcp", json=envelope)
    assert resp.status_code == 200, (
        f"unexpected status {resp.status_code}; body={resp.text}"
    )
    return resp.json()


def test_tools_list_envelope_shape(mcp_client: TestClient) -> None:
    """``tools/list`` returns a valid JSON-RPC 2.0 envelope."""
    body = _jsonrpc_call(mcp_client, "tools/list")
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 1
    assert "result" in body
    assert "error" not in body


def test_tools_list_surfaces_twenty_six_calculators(mcp_client: TestClient) -> None:
    """The 26 calculators registered today surface as 26 MCP tools.

    Per Lesson #31, we assert exactly the count of registered calculators
    rather than ">= 1" or similar generalised assertion. If a twenty-third
    calculator is registered, this assertion fails — the failure is a
    *signal*, not a defect (it requires explicit update of the canonical
    count + acknowledgement that the tools/list surface has grown).

    History:
    - Phase 3a (n=1): fbt-car-operating-cost only.
    - Phase 3c.3.B (n=2): + depreciation-at (mc39-2026-08-29 rung 5: URN retired per Fable amendment 2 §A2.3).
    - mut-2026-05-31-mc15 Wave A (n=10): + 8 Phase 2a–2e originals.
    - mut-2026-05-31-mc17 Wave B (n=14): + 4 Phase 2f–2i single-method.
    - mut-2026-05-31-mc19 Wave C (n=20): + 6 Phase 2j–2k + Car-SF.
    - mut-2026-08-24-mc20 Phase D (n=21): + div7a-at (constellation third calc engine).
    - mc02-2026-09-04 (n=22): + depreciation-range (Fable D5 sibling of
      /at/; RATIFIED mc11-2026-08-31 §2 Ask 1).
    - 2026-09-21 (n=23): + hp-schedule (module hp, pure-Decimal amortisation;
      clawdog/hp-schedule-engine).
    - 2026-10-21 (n=26): + 3 tax-depreciation calculators (decline-in-value,
      low-value-pool, small-business-pool; module tax-depreciation; paired
      gateway half of tax-depreciation-calculator#1).
    """
    body = _jsonrpc_call(mcp_client, "tools/list")
    tools = body["result"]["tools"]
    assert isinstance(tools, list)
    assert len(tools) == 26, (
        f"expected 26 calculators registered (FBT car-OC + depreciation-at + "
        f"8 Wave A + 4 Wave B + 6 Wave C + Div7A + depreciation-range + "
        f"hp-schedule + 3 tax-depreciation); got {len(tools)}; tools={tools}"
    )

    names = {tool["name"] for tool in tools}
    expected_names = {
        "fbt-car-operating-cost",
        "depreciation-at",
        # Wave A (mut-2026-05-31-mc15)
        "fbt-loan",
        "fbt-debt-waiver",
        "fbt-expense-payment",
        "fbt-expense-payment-in-house",
        "fbt-property",
        "fbt-property-in-house",
        "fbt-residual",
        "fbt-residual-in-house",
        # Wave B (mut-2026-05-31-mc17)
        "fbt-housing",
        "fbt-lafha",
        "fbt-board",
        "fbt-tebe",
        # Wave C (mut-2026-05-31-mc19)
        "fbt-car-parking-actual",
        "fbt-car-parking-statutory-228",
        "fbt-car-parking-register-12wk",
        "fbt-meal-entertainment-50-50",
        "fbt-meal-entertainment-register-12wk",
        "fbt-car-statutory-formula",
        # Phase D (mut-2026-08-24-mc20)
        "div7a-at",
        # mc02-2026-09-04 Fable D5
        "depreciation-range",
        # 2026-09-21 module hp
        "hp-schedule",
        # 2026-10-21 module tax-depreciation
        "tax-depreciation-decline-in-value",
        "tax-depreciation-low-value-pool",
        "tax-depreciation-small-business-pool",
    }
    assert names == expected_names, f"tool name set mismatch: {names ^ expected_names}"


# Backward-compat aliases for any external test discovery referencing prior names.
test_tools_list_surfaces_two_calculators = test_tools_list_surfaces_twenty_six_calculators
test_tools_list_surfaces_ten_calculators = test_tools_list_surfaces_twenty_six_calculators
test_tools_list_surfaces_fourteen_calculators = test_tools_list_surfaces_twenty_six_calculators
test_tools_list_surfaces_twenty_calculators = test_tools_list_surfaces_twenty_six_calculators
test_tools_list_surfaces_twenty_one_calculators = test_tools_list_surfaces_twenty_six_calculators
test_tools_list_surfaces_twenty_two_calculators = test_tools_list_surfaces_twenty_six_calculators
test_tools_list_surfaces_twenty_three_calculators = test_tools_list_surfaces_twenty_six_calculators


def test_tools_list_input_schemas_resolve(mcp_client: TestClient) -> None:
    """Every tool entry carries a resolvable JSON Schema for ``inputSchema``.

    The schema's ``type``, ``properties``, and ``required`` fields are
    structural-completeness markers. We don't assert specific property
    names (those drift with calculator-side schema evolution); we assert
    the JSON Schema shape is well-formed.
    """
    body = _jsonrpc_call(mcp_client, "tools/list")
    tools = body["result"]["tools"]

    for tool in tools:
        assert "name" in tool
        assert "description" in tool
        assert "inputSchema" in tool
        assert "_calc_uri" in tool, (
            f"tool {tool['name']} missing _calc_uri extension"
        )

        schema = tool["inputSchema"]
        assert schema.get("type") == "object", (
            f"tool {tool['name']} inputSchema.type != 'object'"
        )
        assert "properties" in schema
        # period_uri MUST be advertised so MCP clients know to pass it.
        assert "period_uri" in schema["properties"], (
            f"tool {tool['name']} missing period_uri in inputSchema.properties"
        )
        assert "period_uri" in schema.get("required", []), (
            f"tool {tool['name']} period_uri not in required list"
        )


def test_tools_call_unknown_tool_returns_jsonrpc_error(
    mcp_client: TestClient,
) -> None:
    """``tools/call`` with an unknown tool name returns a structured
    JSON-RPC error with code -32001 (tool not found), NOT a 5xx HTML."""
    body = _jsonrpc_call(
        mcp_client,
        "tools/call",
        params={"name": "not-a-real-tool", "arguments": {}},
    )
    assert "error" in body
    assert body["error"]["code"] == -32001
    assert "available" in body["error"]["data"]


def test_tools_call_missing_period_uri_uses_default_period(
    mcp_client: TestClient,
) -> None:
    """``tools/call`` with a registered tool but missing period_uri falls back
    to the calculator's default period (``meta["supported_periods"][0]``) and
    computes a real result.

    D77 (Fable [CALC] 2026-11-08): tools/call now runs the calculator in process
    instead of returning a rest_redirect pointer. The default-period fallback
    still applies; the engine is mocked so the call reaches 200 and the widget
    _dispatch (if mapped) targets the default period fy2026.
    """
    # Empty arguments → the body fails gateway validation, but the point under
    # test is the default-period FALLBACK: tools/call still resolves the
    # calculator and dispatches against the default period fy2026 (it does NOT
    # return invalid_params for a missing period_uri). The widget _dispatch
    # names the resolved default period.
    body = _jsonrpc_call(
        mcp_client,
        "tools/call",
        params={"name": "fbt-car-operating-cost", "arguments": {}},
    )
    assert "result" in body, f"expected success envelope; got {body}"
    result = body["result"]
    # Not a missing-period invalid_params and not a tool-not-found: the call was
    # dispatched. The widget _dispatch confirms the default period was used.
    assert "_dispatch" in result, result
    assert result["_dispatch"]["period_uri"] == "urn:sbrm:period:fbt:fy2026"
    assert result["_dispatch"]["calc_uri"] == (
        "urn:sbrm:calculator:fbt:car-operating-cost"
    )


def test_method_not_found_returns_jsonrpc_error(mcp_client: TestClient) -> None:
    """An unsupported method returns JSON-RPC error code -32601."""
    body = _jsonrpc_call(mcp_client, "completions/complete")
    assert body["error"]["code"] == -32601


def test_invalid_jsonrpc_envelope_returns_400(mcp_client: TestClient) -> None:
    """A malformed envelope (missing ``jsonrpc=2.0``) returns HTTP 400 with
    structured JSON-RPC error body."""
    resp = mcp_client.post(
        "/mcp", json={"method": "tools/list", "id": 1}
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["code"] == -32600


def test_notification_request_returns_204(mcp_client: TestClient) -> None:
    """A notification-style request (no ``id`` field) returns 204 No Content
    per JSON-RPC § 4.1.
    """
    resp = mcp_client.post(
        "/mcp", json={"jsonrpc": "2.0", "method": "tools/list"}
    )
    assert resp.status_code == 204
