"""AG-UI web app: live investigation timeline (runs the real ``solve_case``) plus follow-up chat.

``solve_case`` is not modified: its gateway and trace writer are wrapped by observers that push
events to a queue, and the SSE generator drains that queue. No LLM; chat answers come only from
the finished output.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from ag_ui import core
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import GatewayError, ResilientGateway
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

REPO_ROOT = Path(__file__).resolve().parents[2]
HTML_PATH = Path(__file__).with_name("index.html")
CASE_IN_TEXT = re.compile(r"\b[A-Z0-9]+_[A-Z0-9_]*\d{3}\b")

Emit = Callable[[core.BaseEvent], None]


def _delta(op: str, path: str, value: Any) -> core.StateDeltaEvent:
    return core.StateDeltaEvent(delta=[{"op": op, "path": path, "value": value}])


def _text(text: str) -> list[core.BaseEvent]:
    message_id = f"msg_{uuid.uuid4().hex}"
    return [core.TextMessageStartEvent(message_id=message_id, role="assistant"),
            core.TextMessageContentEvent(message_id=message_id, delta=text),
            core.TextMessageEndEvent(message_id=message_id)]


def _cause(error: BaseException) -> BaseException:
    """The MCP client wraps solver errors in exception groups: report the real one."""
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return error


class ObservingGateway:
    """Same ``call`` interface as ResilientGateway; emits TOOL_CALL_* around each call."""

    def __init__(self, inner: ResilientGateway, emit: Emit) -> None:
        self._inner = inner
        self._emit = emit

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id = f"call_{uuid.uuid4().hex}"
        self._emit(core.ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        self._emit(core.ToolCallArgsEvent(
            tool_call_id=call_id, delta=json.dumps({"case_id": case_id, **arguments})))
        self._emit(core.ToolCallEndEvent(tool_call_id=call_id))
        retries = self._inner.stats.retries
        summary: dict[str, Any] = {"error": "unknown"}
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
            # Only a summary reaches the browser, never the customer data itself.
            summary = {"evidence_ref": evidence["evidence_ref"], "domain": evidence["domain"],
                       "found": evidence["data"].get("found", True)}
            return evidence
        except GatewayError as exc:
            summary = {"error": str(exc.kind)}
            raise
        finally:
            summary["retries"] = self._inner.stats.retries - retries
            self._emit(core.ToolCallResultEvent(
                message_id=f"msg_{uuid.uuid4().hex}", tool_call_id=call_id,
                content=json.dumps(summary), role="tool"))


class ObservingTrace:
    """Writes the trace as usual, then mirrors each event as STEP_* and STATE_DELTA."""

    def __init__(self, inner: TraceWriter, emit: Emit) -> None:
        self._inner = inner
        self._emit = emit

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        kind = event["event_type"]
        if kind == "task_assigned":
            self._emit(core.StepStartedEvent(step_name=event["target"]))
        shown = {k: event.get(k) for k in
                 ("event_type", "actor", "target", "decision_code", "tool_name", "occurred_at")}
        self._emit(_delta("add", "/timeline/-", shown))
        if kind in ("handoff", "verification_completed"):
            self._emit(core.StepFinishedEvent(step_name=event["actor"]))
        return event


def answer(question: str, output: dict[str, Any]) -> str:
    """Rule-based follow-up answers that only read the finished output."""
    text = question.lower()
    money = output["financial_resolution"]
    parties = output["root_cause_analysis"]["responsible_parties"]
    if re.search(r"hoàn|bao nhiêu|refund|how much", text):
        lines = "; ".join(f"{x['reason_code']} {x['amount_brl']} BRL"
                          for x in money["refund_lines"]) or "không có dòng hoàn tiền"
        return f"Đề xuất hoàn {money['recommended_refund_brl']} BRL ({lines})."
    if re.search(r"trách nhiệm|lỗi của ai|responsib|who", text):
        names = ", ".join(f"{p['party_type']} {p['party_id'] or ''}".strip() for p in parties)
        return f"Bên chịu trách nhiệm: {names or 'không bên nào'}."
    if re.search(r"bằng chứng|evidence|proof", text):
        return "Evidence đã trích: " + (", ".join(output["evidence_refs"]) or "không có")
    verdict = output["assessment"]
    return (f"{output['case_id']}: {verdict['primary_issue']}, {verdict['case_status']}, "
            f"confidence {verdict['confidence']}. Hỏi thêm về tiền hoàn, trách nhiệm "
            "hoặc bằng chứng.")


class App:
    def __init__(self, root: Path, endpoint: str, api_key: str,
                 solver: Callable[..., Any] = solve_case) -> None:
        self.root = root
        self.endpoint = endpoint
        self.api_key = api_key
        self.solver = solver
        self.contracts = Contracts(REPO_ROOT / "contracts" / "schemas")
        self.threads: dict[str, dict[str, Any]] = {}  # thread_id -> finished output

    def load_case(self, case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"invalid case_id {case_id!r}")
        path = self.root / "inputs" / f"{case_id}.json"
        if not path.is_file():
            raise ValueError(f"unknown case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    async def investigate(self, case_id: str, emit: Emit) -> dict[str, Any]:
        case = self.load_case(case_id)
        # Separate file: the demo must never mix into the submission trace.
        writer = TraceWriter(self.root / "traces" / "agui-trace.jsonl", self.contracts)
        trace = ObservingTrace(writer, emit)
        async with connect_gateway(self.endpoint, self.api_key, self.contracts) as raw:
            gateway = ObservingGateway(ResilientGateway(raw), emit)
            trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
            output = await self.solver(case, gateway, trace)
            self.contracts.validate_output(output, case_id)
            trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
        return output

    async def events(self, run: core.RunAgentInput) -> AsyncIterator[core.BaseEvent]:
        yield core.RunStartedEvent(thread_id=run.thread_id, run_id=run.run_id)
        question = next((m.content for m in reversed(run.messages)
                         if m.role == "user" and isinstance(m.content, str)), "")
        requested = (run.forwarded_props or {}).get("case_id")
        if not requested:
            found = CASE_IN_TEXT.search(question)
            requested = found.group(0) if found else None
        if not requested:  # follow-up chat
            output = self.threads.get(run.thread_id)
            reply = answer(question, output) if output else "Hãy chọn một case_id để điều tra."
            for event in _text(reply):
                yield event
            yield core.RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id)
            return

        self.threads.pop(run.thread_id, None)
        yield core.StateSnapshotEvent(snapshot={
            "status": "running", "case_id": requested, "timeline": [], "output": None})
        queue: asyncio.Queue[core.BaseEvent | None] = asyncio.Queue()
        task = asyncio.create_task(self.investigate(requested, queue.put_nowait))
        task.add_done_callback(lambda _: queue.put_nowait(None))
        try:
            while (event := await queue.get()) is not None:
                yield event
            error = task.exception()
            if error is not None:
                cause = _cause(error)
                yield core.RunErrorEvent(message=f"{type(cause).__name__}: {cause}"[:300])
                return
            output = self.threads[run.thread_id] = task.result()
            yield _delta("replace", "/output", output)
            yield _delta("replace", "/status", "done")
            for event in _text(answer("", output)):
                yield event
            yield core.RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id)
        finally:
            task.cancel()  # browser closed the tab: stop calling the gateway

    async def agent(self, request: Request) -> StreamingResponse | JSONResponse:
        try:
            run = core.RunAgentInput.model_validate(await request.json())
        except ValueError as exc:
            return JSONResponse({"error": str(exc)[:300]}, status_code=422)
        encoder = EventEncoder()

        async def stream() -> AsyncIterator[str]:
            async for event in self.events(run):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type=encoder.get_content_type())

    def asgi(self) -> Starlette:
        async def index(_: Request) -> FileResponse:
            return FileResponse(HTML_PATH)

        return Starlette(routes=[Route("/", index),
                                 Route("/agent", self.agent, methods=["POST"])])


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="AG-UI demo for solve_case")
    parser.add_argument("--port", default=8010, type=int)
    args = parser.parse_args()
    settings = Settings.load(REPO_ROOT)
    app = App(REPO_ROOT, settings.mcp_endpoint, settings.team_api_key)
    uvicorn.run(app.asgi(), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
