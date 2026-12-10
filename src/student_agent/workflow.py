"""Coordinator + specialist agents + verifier for the Day 24 complaint cases (rules only).

The customer message only decides *which specialists to ask*; every conclusion comes from MCP
evidence and from the policy returned by ``get_policy``. Tool failures are not caught here:
``GatewayError`` reaches the CLI, which writes the ``insufficient_evidence`` fallback.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

Evidence = dict[str, Any]

# Tool -> the only agent allowed to call it. The coordinator and verifier call nothing.
TOOL_OWNER = {
    "get_order": "order-agent",
    "get_order_items": "order-agent",
    "get_payments": "payment-agent",
    "get_refunds": "refund-agent",
    "get_shipment": "shipment-agent",
    "get_policy": "policy-agent",
}

# Claim keywords, checked in this order (a refund question also mentions "canceled").
CLAIM_PATTERNS = (
    ("delivery", r"late|promised date|never received"),
    ("payment", r"twice|same charge|double charge|more than|does not match|payment"),
)

CONFIDENT = 0.95
CONFIDENT_WITH_CONFLICT = 0.9
UNSURE = 0.6
INSUFFICIENT = 0.4


def classify_claim(message: str) -> str:
    text = message.lower()
    for claim, pattern in CLAIM_PATTERNS:
        if re.search(pattern, text):
            return claim
    return "other"


def _money(value: float) -> float:
    return round(float(value), 2)


@dataclass
class Investigation:
    """Evidence of one case; a new instance per case, so refs never cross cases."""

    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    # evidence key ("get_order", "get_policy:refund", ...) -> envelope
    evidence: dict[str, Evidence] = field(default_factory=dict)

    @property
    def case_id(self) -> str:
        return self.case["case_id"]

    def emit(self, event_type: str, actor: str, **extra: Any) -> None:
        self.trace.emit(case_id=self.case_id, event_type=event_type, actor=actor, **extra)

    async def delegate(self, agent: str, task: str, tools: dict[str, dict[str, str]]) -> None:
        """Coordinator assigns a task; the agent calls its own tools and hands back."""
        self.emit("task_assigned", "coordinator", target=agent, decision_code=task)
        for tool, arguments in tools.items():
            if TOOL_OWNER[tool] != agent:
                raise ValueError(f"{agent} is not allowed to call {tool}")
            envelope = await self.gateway.call(tool, case_id=self.case_id, **arguments)
            topic = arguments.get("topic")
            self.evidence[f"{tool}:{topic}" if topic else tool] = envelope
            self.emit("tool_result_consumed", agent, tool_name=tool,
                      evidence_refs=[envelope["evidence_ref"]])
        self.emit("handoff", agent, target="coordinator", decision_code=f"{task}_DONE")

    def data(self, tool: str) -> dict[str, Any]:
        return self.evidence[tool]["data"] if tool in self.evidence else {}

    def rows(self, tool: str, key: str) -> list[dict[str, Any]]:
        return self.data(tool).get(key, [])


@dataclass
class Verdict:
    issue: str
    status: str
    cause: str
    actions: list[str]
    policy_topic: str | None
    cites: list[str]  # tools whose evidence supports the conclusion
    parties: list[tuple[str, str | None]] = field(default_factory=list)
    refunds: list[tuple[str, float, str]] = field(default_factory=list)  # reason, amount, entity
    confidence: float = CONFIDENT


def insufficient(cites: list[str], cause: str) -> Verdict:
    return Verdict("insufficient_evidence", "needs_investigation", cause,
                   ["ESCALATE_TO_MANUAL_REVIEW"], None, cites,
                   parties=[("unknown", None)], confidence=INSUFFICIENT)


def judge_terminated_order(inv: Investigation, order: dict[str, Any]) -> Verdict:
    """Canceled / unavailable order: an existing refund wins over a new one."""
    order_id = order["order_id"]
    captured = _money(sum(p["payment_value"] for p in inv.rows("get_payments", "payments")
                          if p["status"] == "captured"))
    refunds = inv.rows("get_refunds", "refunds")
    failed = [r for r in refunds if r["status"] == "failed"]
    pending = [r for r in refunds if r["status"] == "pending"]
    if failed:
        return Verdict(
            "refund_failed", "action_required", "REFUND_PROCESSING_FAILED", ["REISSUE_REFUND"],
            "refund_sla", ["get_refunds"], parties=[("payment_provider", None)],
            refunds=[("FAILED_REFUND_REISSUE", r["amount"], r["refund_id"]) for r in failed])
    if pending:
        # Naive ISO comparison: "2018-03-01T10:00:00Z" -> "2018-03-01 10:00:00".
        received = inv.case["received_at"].replace("T", " ").rstrip("Z")
        if all(received <= r["expected_by"] for r in pending):
            return Verdict("refund_pending", "no_action", "REFUND_IN_PROGRESS_WITHIN_SLA",
                           ["INFORM_EXPECTED_REFUND_DATE"], "refund_sla", ["get_refunds"])
        return Verdict("refund_pending", "needs_investigation", "REFUND_OVERDUE",
                       ["ESCALATE_TO_MANUAL_REVIEW"], "refund_sla", ["get_refunds"],
                       parties=[("payment_provider", None)], confidence=UNSURE)
    if captured <= 0:
        return insufficient(["get_order", "get_payments"], "NO_CAPTURED_PAYMENT")
    unavailable = order["order_status"] == "unavailable"
    cites = ["get_order", "get_payments"] + (["get_order_items"] if unavailable else [])
    sellers = sorted({i["seller_id"] for i in inv.rows("get_order_items", "items")})
    party = ("seller", sellers[0]) if unavailable and len(sellers) == 1 else ("platform", None)
    return Verdict(
        "unavailable_order_paid" if unavailable else "canceled_order_paid", "action_required",
        "ORDER_UNAVAILABLE_AFTER_PAYMENT" if unavailable else "ORDER_CANCELED_AFTER_PAYMENT",
        ["REFUND_FULL_PAYMENT"], "refund", cites, parties=[party],
        refunds=[("CAPTURED_PAYMENT_REFUND", captured, order_id)])


def judge_payments(inv: Investigation) -> Verdict:
    payments = [p for p in inv.rows("get_payments", "payments") if p["status"] == "captured"]
    items = inv.rows("get_order_items", "items")
    if not payments or not items:
        return insufficient(["get_payments", "get_order_items"], "PAYMENT_DATA_MISSING")
    price = _money(sum(i["price"] + i["freight_value"] for i in items))
    paid = _money(sum(p["payment_value"] for p in payments))
    seen: set[tuple[str, float]] = set()
    duplicates = []
    for payment in payments:
        key = (payment["authorization_id"], payment["payment_value"])
        if key in seen:
            duplicates.append(payment)
        seen.add(key)
    if duplicates:
        return Verdict(
            "duplicate_charge", "action_required", "DUPLICATE_CAPTURE",
            ["REFUND_DUPLICATE_CAPTURE"], "payments", ["get_payments"],
            parties=[("payment_provider", None)],
            refunds=[("DUPLICATE_CAPTURE_REFUND", p["payment_value"], p["payment_reference"])
                     for p in duplicates])
    cites = ["get_payments", "get_order_items"]
    excess = _money(paid - price)
    if excess > 0:
        return Verdict(
            "payment_mismatch", "action_required", "CAPTURE_EXCEEDS_ORDER_TOTAL",
            ["REFUND_OVERCHARGE"], "payments", cites, parties=[("platform", None)],
            refunds=[("OVERCHARGE_REFUND", excess, payments[-1]["payment_reference"])])
    if len(payments) > 1 and excess == 0:
        return Verdict("valid_split_payment", "no_action", "VALID_SPLIT_PAYMENT",
                       ["EXPLAIN_PAYMENT_BREAKDOWN"], "payments", cites)
    return Verdict("unsupported_claim", "no_action", "PAYMENT_MATCHES_ORDER_TOTAL",
                   ["EXPLAIN_FINDINGS_TO_CUSTOMER"], "payments", cites)


def judge_delivery(inv: Investigation) -> Verdict:
    shipment = inv.data("get_shipment")
    items = inv.rows("get_order_items", "items")
    delivered = shipment.get("delivered_at")
    estimated = shipment.get("estimated_delivery_date")
    if not delivered or not estimated:
        return insufficient(["get_order", "get_shipment"], "DELIVERY_NOT_CONFIRMED")
    if delivered[:10] <= estimated[:10]:  # late is judged by calendar day
        return Verdict("unsupported_claim", "no_action", "DELIVERED_ON_TIME",
                       ["EXPLAIN_FINDINGS_TO_CUSTOMER"], "late_delivery",
                       ["get_order", "get_shipment"])
    handed = shipment.get("handed_to_carrier_at")
    if not items or not handed:
        return insufficient(["get_order", "get_shipment"], "HANDOVER_DATA_MISSING")
    limit = max(i["shipping_limit_date"] for i in items)
    freight = _money(sum(i["freight_value"] for i in items))
    cites = ["get_order", "get_order_items", "get_shipment"]
    refunds = [("LATE_DELIVERY_FREIGHT_REFUND", freight, shipment["order_id"])]
    if handed > limit:  # handover is judged to the second
        late_sellers = sorted({i["seller_id"] for i in items if handed > i["shipping_limit_date"]})
        return Verdict("late_delivery_seller", "action_required", "SELLER_HANDOVER_AFTER_LIMIT",
                       ["REFUND_FREIGHT"], "late_delivery", cites,
                       parties=[("seller", s) for s in late_sellers][:5], refunds=refunds)
    return Verdict("late_delivery_logistics", "action_required", "CARRIER_DELIVERY_DELAY",
                   ["REFUND_FREIGHT"], "late_delivery", cites,
                   parties=[("logistics_provider", shipment.get("carrier_id"))], refunds=refunds)


def delivery_conflicts(inv: Investigation) -> list[dict[str, Any]]:
    order, shipment = inv.data("get_order"), inv.data("get_shipment")
    pairs = (("delivered_at", "order_delivered_customer_date"),
             ("handed_to_carrier_at", "order_delivered_carrier_date"),
             ("estimated_delivery_date", "order_estimated_delivery_date"))
    return [
        {"field": name, "sources": ["order", "shipment"], "selected_source": "shipment",
         "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"}
        for name, order_name in pairs
        if shipment.get(name) and order.get(order_name) and shipment[name] != order[order_name]
    ]


def build_output(
    inv: Investigation, verdict: Verdict, conflicts: list[dict[str, Any]]
) -> dict[str, Any]:
    cites = list(verdict.cites)
    if verdict.policy_topic:
        cites.append(f"get_policy:{verdict.policy_topic}")
    if conflicts:
        cites.append("get_policy:data_sources")
    items = inv.rows("get_order_items", "items")
    shipment_id = inv.data("get_shipment").get("shipment_id")
    found = inv.data("get_order").get("found", True)
    lines = [{"reason_code": reason, "amount_brl": _money(amount), "entity_id": entity}
             for reason, amount, entity in verdict.refunds if amount > 0]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": inv.case_id,
        "assessment": {"primary_issue": verdict.issue, "case_status": verdict.status,
                       "confidence": verdict.confidence},
        "affected_entities": {
            "order_ids": [inv.data("get_order")["order_id"]] if found else [],
            "item_ids": [i["item_id"] for i in items][:20],
            "seller_ids": sorted({i["seller_id"] for i in items})[:20],
            "payment_references": [p["payment_reference"]
                                   for p in inv.rows("get_payments", "payments")][:20],
            "shipment_ids": [shipment_id] if shipment_id else [],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": verdict.cause, "rank": 1}],
            "responsible_parties": [{"party_type": t, "party_id": i} for t, i in verdict.parties],
        },
        "evidence_refs": [inv.evidence[key]["evidence_ref"] for key in cites],
        "data_conflicts": conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(line["amount_brl"] for line in lines)),
            "refund_lines": lines,
        },
        "resolution_actions": verdict.actions,
    }


def verify(inv: Investigation, output: dict[str, Any]) -> list[str]:
    """Invariants that must hold before finalizing; returns the codes of the broken ones."""
    problems = []
    assessment, money = output["assessment"], output["financial_resolution"]
    total = money["recommended_refund_brl"]
    if _money(sum(line["amount_brl"] for line in money["refund_lines"])) != total:
        problems.append("REFUND_SUM")
    if (assessment["case_status"] == "action_required") != (total > 0):
        problems.append("STATUS_REFUND")
    own_refs = {e["evidence_ref"] for e in inv.evidence.values()}
    if not output["evidence_refs"] or not set(output["evidence_refs"]) <= own_refs:
        problems.append("FOREIGN_REF")
    if not set(output["affected_entities"]["order_ids"]) <= set(inv.case["referenced_order_ids"]):
        problems.append("ENTITY_SCOPE")
    captured = _money(sum(p["payment_value"] for p in inv.rows("get_payments", "payments")))
    if inv.rows("get_payments", "payments") and total > captured:
        problems.append("REFUND_ABOVE_CAPTURED")
    if assessment["primary_issue"] == "insufficient_evidence" and (
            total or assessment["confidence"] > 0.5):
        problems.append("INSUFFICIENT_OVERCONFIDENT")
    return problems


async def investigate(inv: Investigation) -> tuple[Verdict, list[dict[str, Any]]]:
    order_ids = inv.case.get("referenced_order_ids") or []
    claim = classify_claim(inv.case.get("customer_message", ""))
    by_order = {"order_id": order_ids[0]}

    await inv.delegate("order-agent", "LOOKUP_ORDER", {"get_order": by_order})
    order = inv.data("get_order")
    if order.get("found") is False:
        return insufficient(["get_order"], "ORDER_NOT_FOUND"), []

    await inv.delegate("order-agent", "LOOKUP_ITEMS", {"get_order_items": by_order})
    if order["order_status"] in ("canceled", "unavailable"):
        await inv.delegate("payment-agent", "CHECK_CAPTURES", {"get_payments": by_order})
        await inv.delegate("refund-agent", "CHECK_REFUNDS", {"get_refunds": by_order})
        return judge_terminated_order(inv, order), []
    if claim == "payment":
        await inv.delegate("payment-agent", "CHECK_CAPTURES", {"get_payments": by_order})
        return judge_payments(inv), []
    if claim == "delivery":
        await inv.delegate("shipment-agent", "CHECK_DELIVERY", {"get_shipment": by_order})
        conflicts = delivery_conflicts(inv)
        if conflicts:
            await inv.delegate("policy-agent", "RESOLVE_SOURCE_CONFLICT",
                               {"get_policy": {"topic": "data_sources"}})
        return judge_delivery(inv), conflicts
    return insufficient(["get_order"], "CLAIM_NOT_UNDERSTOOD"), []


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    inv = Investigation(case, gateway, trace)
    if not case.get("referenced_order_ids"):
        trace.emit(case_id=inv.case_id, event_type="verification_completed", actor="verifier",
                   decision_code="NO_ORDER_REFERENCE")
        return insufficient_evidence_output(inv.case_id, reason="NO_ORDER_REFERENCE")

    verdict, conflicts = await investigate(inv)
    if verdict.policy_topic:
        topic = verdict.policy_topic
        await inv.delegate("policy-agent", "APPLY_POLICY", {"get_policy": {"topic": topic}})
        inv.emit("policy_decided", "policy-agent", decision_code=verdict.cause,
                 evidence_refs=[inv.evidence[f"get_policy:{topic}"]["evidence_ref"]])
    if conflicts and verdict.confidence == CONFIDENT:
        verdict.confidence = CONFIDENT_WITH_CONFLICT

    output = build_output(inv, verdict, conflicts)
    problems = verify(inv, output)
    inv.emit("task_assigned", "coordinator", target="verifier", decision_code="VERIFY_DRAFT")
    if problems:  # downgrade instead of patching numbers
        output = insufficient_evidence_output(
            inv.case_id, reason="VERIFIER_REJECTED",
            evidence_refs=[e["evidence_ref"] for e in inv.evidence.values()])
    inv.emit("verification_completed", "verifier",
             decision_code="_".join(problems)[:80] if problems else "PASS",
             evidence_refs=output["evidence_refs"][:20])
    return output
