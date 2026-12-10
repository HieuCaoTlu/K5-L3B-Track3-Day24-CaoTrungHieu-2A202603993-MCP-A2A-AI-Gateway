"""AG-UI event ordering, state replay, follow-up chat and error handling (``pytest advanced``).

Runs the real ``solve_case`` against the real mock gateway over HTTP with a one-order world.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from agui_app import App

from evidence_mock.server import EvidenceService, build_app
from evidence_mock.world import WORLD_VERSION, World

KEY = "sk-team-agui_test_key_00000000001"
ORDER = {"order_id": "o1", "customer_id": "c1", "order_status": "delivered",
         "order_delivered_carrier_date": "2018-01-02 00:00:00",
         "order_delivered_customer_date": "2018-01-20 00:00:00",
         "order_estimated_delivery_date": "2018-01-10 00:00:00"}
WORLD = {
    "world_version": WORLD_VERSION,
    "orders": {"o1": ORDER},
    "items": {"o1": [{"item_id": "o1#1", "product_id": "p1", "seller_id": "s1", "price": 10.0,
                      "freight_value": 2.0, "shipping_limit_date": "2018-01-05 00:00:00"}]},
    "payments": {}, "refunds": {}, "sellers": {}, "customers": {}, "products": {},
    "shipments": {"o1": {"shipment_id": "shp1", "order_id": "o1", "carrier_id": "carrier_x",
                         "handed_to_carrier_at": "2018-01-02 00:00:00",
                         "estimated_delivery_date": "2018-01-10 00:00:00",
                         "delivered_at": "2018-01-20 00:00:00"}},
    "policies": {"late_delivery": {"compensation": "freight"}},
    "case_scopes": {"CASE_001": {"order_ids": ["o1"]}},
}


@pytest.fixture()
def app_parts(tmp_path: Path) -> Iterator[tuple[Path, str, EvidenceService]]:
    (tmp_path / "inputs").mkdir()
    case = {"case_id": "CASE_001", "received_at": "2018-01-25T00:00:00Z",
            "referenced_order_ids": ["o1"], "customer_message": "My order arrived late."}
    (tmp_path / "inputs" / "CASE_001.json").write_text(json.dumps(case), encoding="utf-8")
    service = EvidenceService(World(WORLD), tmp_path / "audit.jsonl", seed=1)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        build_app(service, [KEY]), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield tmp_path, f"http://127.0.0.1:{port}/mcp", service
    server.should_exit = True
    thread.join(5)


def _post(app: App, content: str, props: dict[str, Any]) -> list[dict[str, Any]]:
    async def scenario() -> str:
        transport = httpx2.ASGITransport(app=app.asgi())
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/agent", json={
                "threadId": "t1", "runId": "r1", "state": {}, "tools": [], "context": [],
                "forwardedProps": props,
                "messages": [{"id": "m1", "role": "user", "content": content}]})
            return response.text

    body = asyncio.run(scenario())
    return [json.loads(frame[6:]) for frame in body.split("\n\n") if frame.startswith("data: ")]


def _check_order(events: list[dict[str, Any]]) -> None:
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] in ("RUN_FINISHED", "RUN_ERROR")
    assert sum(t in ("RUN_FINISHED", "RUN_ERROR") for t in types) == 1
    calls: dict[str, list[str]] = {}
    texts: dict[str, list[str]] = {}
    steps: list[str] = []
    for event in events:
        kind = event["type"]
        if kind.startswith("TOOL_CALL"):
            calls.setdefault(event["toolCallId"], []).append(kind[10:])
        elif kind.startswith("TEXT_MESSAGE"):
            texts.setdefault(event["messageId"], []).append(kind[13:])
        elif kind == "STEP_STARTED":
            steps.append(event["stepName"])
        elif kind == "STEP_FINISHED":
            assert steps.pop() == event["stepName"]
    assert all(c == ["START", "ARGS", "END", "RESULT"] for c in calls.values())
    assert all(t[0] == "START" and t[-1] == "END" and set(t[1:-1]) == {"CONTENT"}
               for t in texts.values())
    assert not steps


def _replay(events: list[dict[str, Any]]) -> dict[str, Any]:
    state: Any = None
    for event in events:
        if event["type"] == "STATE_SNAPSHOT":
            state = event["snapshot"]
        elif event["type"] == "STATE_DELTA":
            for op in event["delta"]:
                *parents, last = op["path"].strip("/").split("/")
                target = state
                for key in parents:
                    target = target[key]
                if op["op"] == "add" and last == "-":
                    target.append(op["value"])
                else:
                    target[last] = op["value"]
    return state


def test_investigation_state_and_follow_up(app_parts: tuple[Path, str, EvidenceService]) -> None:
    root, url, _ = app_parts
    app = App(root, url, KEY)
    events = _post(app, "investigate", {"case_id": "CASE_001"})
    _check_order(events)
    state = _replay(events)
    assert state["status"] == "done"
    assert state["output"]["case_id"] == "CASE_001"
    assert state["output"]["assessment"]["primary_issue"] == "late_delivery_logistics"
    assert {"case_received", "task_assigned", "handoff", "verification_completed",
            "case_finalized"} <= {e["event_type"] for e in state["timeline"]}
    assert (root / "traces" / "agui-trace.jsonl").is_file()
    assert not (root / "traces" / "trace.jsonl").exists()
    results = [e for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert all("order_status" not in e["content"] for e in results)

    follow_up = _post(app, "hoàn bao nhiêu?", {})
    _check_order(follow_up)
    reply = "".join(e["delta"] for e in follow_up if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "2.0 BRL" in reply


def test_solver_error_ends_with_run_error(app_parts: tuple[Path, str, EvidenceService]) -> None:
    root, url, _ = app_parts

    async def broken(*_: Any) -> dict[str, Any]:
        raise NotImplementedError("not written yet")

    events = _post(App(root, url, KEY, solver=broken), "go", {"case_id": "CASE_001"})
    _check_order(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert "NotImplementedError" in events[-1]["message"]


def test_unknown_case_is_run_error(app_parts: tuple[Path, str, EvidenceService]) -> None:
    root, url, _ = app_parts
    events = _post(App(root, url, KEY), "go", {"case_id": "../secrets"})
    assert events[-1]["type"] == "RUN_ERROR"
