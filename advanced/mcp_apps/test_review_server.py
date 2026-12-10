"""In-process tests of the case-review MCP Apps server (``pytest advanced``)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import Client
from review_server import UI_URI, build_server

LINKED = "ev_TEST_linked_000000000000001"
UNLINKED_REF = "ev_TEST_unlinked_0000000000002"


def _root(tmp_path: Path) -> Path:
    output = {
        "assessment": {"primary_issue": "duplicate_charge", "case_status": "action_required",
                       "confidence": 0.95},
        "financial_resolution": {"recommended_refund_brl": 10.0, "refund_lines": []},
        "root_cause_analysis": {"responsible_parties": []},
        "data_conflicts": [], "resolution_actions": [], "evidence_refs": [LINKED, UNLINKED_REF],
    }
    (tmp_path / "outputs").mkdir()
    (tmp_path / "outputs" / "CASE_A.json").write_text(json.dumps(output), encoding="utf-8")
    event = {"case_id": "CASE_A", "occurred_at": "2018-01-01T00:00:00Z", "actor": "payment-agent",
             "event_type": "tool_result_consumed", "tool_name": "get_payments",
             "evidence_refs": [LINKED]}
    (tmp_path / "traces").mkdir()
    (tmp_path / "traces" / "trace.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    return tmp_path


def test_app_metadata_and_resource(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Client(build_server(_root(tmp_path))) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
            assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
            assert {"list_cases", "list_flagged"} <= set(tools)
            content = (await client.read_resource(UI_URI)).contents[0]
            assert content.mime_type == "text/html;profile=mcp-app"
            assert "ui/initialize" in content.text and "innerHTML =" not in content.text

    asyncio.run(scenario())


def test_review_finds_unlinked_evidence(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Client(build_server(_root(tmp_path))) as client:
            result = await client.call_tool("review_case", {"case_id": "CASE_A"})
            evidence = {e["evidence_ref"]: e["consumed_by"]
                        for e in result.structured_content["evidence"]}
            assert evidence[LINKED] == "payment-agent (get_payments)"
            assert evidence[UNLINKED_REF] == "không liên kết"
            assert "duplicate_charge" in result.content[0].text

    asyncio.run(scenario())


def test_path_traversal_is_rejected(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Client(build_server(_root(tmp_path))) as client:
            result = await client.call_tool("review_case", {"case_id": "../secrets"})
            assert result.is_error
            assert "invalid case_id" in result.content[0].text

    asyncio.run(scenario())


def test_flag_is_idempotent_and_leaves_outputs_alone(tmp_path: Path) -> None:
    root = _root(tmp_path)
    before = (root / "outputs" / "CASE_A.json").read_bytes()

    async def scenario() -> None:
        async with Client(build_server(root)) as client:
            args = {"case_id": "CASE_A", "reason_code": "CHECK_EVIDENCE"}
            await client.call_tool("flag_case", args)
            await client.call_tool("flag_case", args)
            bad = await client.call_tool("flag_case", {**args, "reason_code": "bad code"})
            assert bad.is_error

    asyncio.run(scenario())
    assert len((root / "review" / "flags.jsonl").read_text().splitlines()) == 1
    assert (root / "outputs" / "CASE_A.json").read_bytes() == before
