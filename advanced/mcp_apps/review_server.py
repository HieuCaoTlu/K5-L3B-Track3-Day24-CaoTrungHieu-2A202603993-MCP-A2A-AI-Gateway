"""MCP Apps server ``case-review``: a human checks the agent's conclusion before submitting.

Read-only on ``outputs/`` and ``traces/``; the only file it writes is ``review/flags.jsonl``.
It never talks to the Evidence Gateway and never creates evidence refs.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
HTML_PATH = Path(__file__).with_name("review.html")
REASON_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UNLINKED = "không liên kết"


class ReviewStore:
    def __init__(self, root: Path) -> None:
        self.outputs = root / "outputs"
        self.trace = root / "traces" / "trace.jsonl"
        self.flags_path = root / "review" / "flags.jsonl"

    @staticmethod
    def check_case_id(case_id: str) -> str:
        """Validated before any path is built, which blocks path traversal."""
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ToolError(f"invalid case_id {case_id!r}")
        return case_id

    def case_ids(self) -> list[str]:
        return sorted(p.stem for p in self.outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def output(self, case_id: str) -> dict[str, Any]:
        path = self.outputs / f"{self.check_case_id(case_id)}.json"
        if not path.is_file():
            raise ToolError(f"no output for {case_id}: run `day24 run` first")
        return json.loads(path.read_text(encoding="utf-8"))

    def review(self, case_id: str) -> dict[str, Any]:
        output = self.output(case_id)
        events = [e for e in _jsonl(self.trace) if e["case_id"] == case_id]
        consumers: dict[str, list[str]] = {}
        for event in events:
            if event["event_type"] == "tool_result_consumed":
                for ref in event.get("evidence_refs", []):
                    consumers.setdefault(ref, []).append(
                        f"{event['actor']} ({event.get('tool_name')})")
        money = output["financial_resolution"]
        return {
            "case_id": case_id,
            "assessment": output["assessment"],
            "recommended_refund_brl": money["recommended_refund_brl"],
            "refund_lines": money["refund_lines"],
            "responsible_parties": output["root_cause_analysis"]["responsible_parties"],
            "data_conflicts": output["data_conflicts"],
            "resolution_actions": output["resolution_actions"],
            "timeline": [{"at": e["occurred_at"], "actor": e["actor"],
                          "event_type": e["event_type"], "target": e.get("target"),
                          "decision_code": e.get("decision_code")} for e in events],
            "evidence": [{"evidence_ref": ref,
                          "consumed_by": ", ".join(consumers.get(ref, [])) or UNLINKED}
                         for ref in output["evidence_refs"]],
            "flags": [f for f in self.flags() if f["case_id"] == case_id],
        }

    def flags(self) -> list[dict[str, str]]:
        return _jsonl(self.flags_path)

    def flag(self, case_id: str, reason_code: str) -> dict[str, Any]:
        self.output(case_id)  # validates the id and that the case exists
        if not REASON_PATTERN.fullmatch(reason_code):
            raise ToolError("reason_code must match ^[A-Z][A-Z0-9_]{2,79}$")
        for row in self.flags():
            if row["case_id"] == case_id and row["reason_code"] == reason_code:
                return {**row, "created": False}
        row = {"case_id": case_id, "reason_code": reason_code,
               "at": datetime.now(UTC).isoformat(timespec="seconds")}
        self.flags_path.parent.mkdir(parents=True, exist_ok=True)
        with self.flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        return {**row, "created": True}


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def build_server(root: Path) -> MCPServer:
    store = ReviewStore(root)
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, description="Show one agent conclusion for human review.")
    def review_case(case_id: str) -> CallToolResult:
        data = store.review(case_id)
        verdict = data["assessment"]
        text = (f"{case_id}: {verdict['primary_issue']} ({verdict['case_status']}, confidence "
                f"{verdict['confidence']}), refund {data['recommended_refund_brl']} BRL, "
                f"{len(data['evidence'])} evidence refs, {len(data['data_conflicts'])} conflicts.")
        return CallToolResult(content=[TextContent(type="text", text=text)],
                              structured_content=data)

    @apps.tool(resource_uri=UI_URI, visibility=["app"],
               description="Flag a case for another look (UI only).")
    def flag_case(case_id: str, reason_code: str) -> dict[str, Any]:
        return store.flag(case_id, reason_code)

    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"), title="Case review")
    server = MCPServer("case-review", extensions=[apps])

    @server.tool(description="List case ids that have an output to review.")
    def list_cases() -> list[str]:
        return store.case_ids()

    @server.tool(description="List cases a reviewer has flagged.")
    def list_flagged() -> list[dict[str, str]]:
        return store.flags()

    return server


def main() -> None:
    import uvicorn
    from starlette.middleware.cors import CORSMiddleware

    parser = argparse.ArgumentParser(description="case-review MCP Apps server")
    parser.add_argument("--root", default=".", type=Path)
    parser.add_argument("--port", default=3001, type=int)
    args = parser.parse_args()
    app = build_server(args.root.resolve()).streamable_http_app(stateless_http=True)
    # A browser host (basic-host) connects directly, so only local origins are allowed.
    app = CORSMiddleware(app, allow_origin_regex=r"http://(localhost|127\.0\.0\.1):\d+",
                         allow_methods=["*"], allow_headers=["*"],
                         expose_headers=["mcp-session-id"])
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
