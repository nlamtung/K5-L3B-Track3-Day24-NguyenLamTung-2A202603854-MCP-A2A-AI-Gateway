from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

# ---------------------------------------------------------------------------
# Pure helpers: date parsing, currency rounding, list deduplication
# ---------------------------------------------------------------------------


def _parse_dt(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(cleaned).replace(tzinfo=None)
    except ValueError:
        return None


def _round_brl(amount: float) -> float:
    return round(max(0.0, float(amount)), 2)


def _unique_preserve(items: list[str], limit: int = 30) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
            if len(out) >= limit:
                break
    return out


# ---------------------------------------------------------------------------
# Trace helper (observable events only; never log prompts, reasoning, or PII)
# ---------------------------------------------------------------------------


class _TraceHelper:
    def __init__(self, trace: TraceWriter, case_id: str) -> None:
        self._trace = trace
        self._case_id = case_id
        self.consumed_refs: set[str] = set()

    def assign(self, target: str, decision_code: str) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def consumed(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> str:
        ref = evidence["evidence_ref"]
        self.consumed_refs.add(ref)
        self._trace.emit(
            case_id=self._case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return ref

    def handoff(
        self,
        actor: str,
        decision_code: str,
        evidence_refs: list[str] | None = None,
    ) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
            evidence_refs=_unique_preserve(evidence_refs or [], 20) or None,
        )

    def policy_decided(self, decision_code: str, evidence_refs: list[str]) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=_unique_preserve(evidence_refs, 20) or None,
        )

    def verification_completed(
        self,
        decision_code: str,
        evidence_refs: list[str],
        attributes: dict[str, str | int | float | bool | None] | None = None,
    ) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=decision_code,
            evidence_refs=_unique_preserve(evidence_refs, 20) or None,
            attributes=attributes,
        )


# ---------------------------------------------------------------------------
# Case-scoped investigation state (never shared across cases)
# ---------------------------------------------------------------------------


@dataclass
class InvestigationContext:
    case: dict[str, Any]
    case_id: str
    order_id: str | None
    claimed_category: str
    order_data: dict[str, Any] | None = None
    items_data: dict[str, Any] | None = None
    payments_data: dict[str, Any] | None = None
    shipment_data: dict[str, Any] | None = None
    refunds_data: dict[str, Any] | None = None
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)
    refs: list[str] = field(default_factory=list)
    data_conflicts: list[dict[str, Any]] = field(default_factory=list)

    def add_ref(self, ref: str) -> None:
        if ref not in self.refs:
            self.refs.append(ref)


# ---------------------------------------------------------------------------
# Coordinator: deterministic complaint classifier & order_id extractor
# ---------------------------------------------------------------------------


def _classify_complaint(message: str) -> str:
    text = message.lower()
    if any(k in text for k in ("twice", "duplicate", "more than one charge", "several payments")):
        return "payment_multi"
    if any(k in text for k in ("charged more", "does not match", "overcharg", "payment")):
        return "payment_mismatch"
    if any(k in text for k in ("haven't received my refund", "refund", "still gone")):
        return "refund_or_canceled"
    if any(k in text for k in ("out of stock", "unavailable")):
        return "unavailable"
    if any(k in text for k in ("canceled", "cancelled")):
        return "canceled"
    if any(
        k in text for k in ("late", "promised date", "never received", "not delivered", "delayed")
    ):
        return "delivery"
    return "general"


def _extract_order_id(case: dict[str, Any]) -> str | None:
    refs = case.get("referenced_order_ids") or []
    if refs:
        return str(refs[0])
    match = re.search(r"\b[0-9a-f]{32}\b", case.get("customer_message", ""))
    return match.group(0) if match else None


# ---------------------------------------------------------------------------
# Specialist Agents (each restricted to its own MCP tool domain)
# ---------------------------------------------------------------------------


async def _run_order_agent(
    ctx: InvestigationContext, gateway: ResilientGateway, tr: _TraceHelper
) -> bool:
    """Order/Item agent: owns get_order, get_order_items."""
    tr.assign("order-agent", "LOOKUP_ORDER")
    if not ctx.order_id:
        tr.handoff("order-agent", "NO_ORDER_ID")
        return False

    order_ev = await gateway.call("get_order", case_id=ctx.case_id, order_id=ctx.order_id)
    order_ref = tr.consumed("order-agent", "get_order", order_ev)
    ctx.add_ref(order_ref)
    ctx.order_data = order_ev["data"]

    if not ctx.order_data.get("found", True):
        tr.handoff("order-agent", "ORDER_NOT_FOUND", [order_ref])
        return False

    items_ev = await gateway.call("get_order_items", case_id=ctx.case_id, order_id=ctx.order_id)
    items_ref = tr.consumed("order-agent", "get_order_items", items_ev)
    ctx.add_ref(items_ref)
    ctx.items_data = items_ev["data"]

    tr.handoff("order-agent", "ORDER_AND_ITEMS_FOUND", [order_ref, items_ref])
    return True


async def _run_payment_agent(
    ctx: InvestigationContext, gateway: ResilientGateway, tr: _TraceHelper
) -> dict[str, Any]:
    """Payment agent: owns get_payments."""
    tr.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await gateway.call("get_payments", case_id=ctx.case_id, order_id=ctx.order_id or "")
    pay_ref = tr.consumed("payment-agent", "get_payments", pay_ev)
    ctx.add_ref(pay_ref)
    ctx.payments_data = pay_ev["data"]

    payments = ctx.payments_data.get("payments") or []
    captured = [p for p in payments if p.get("status") == "captured"]
    captured_total = _round_brl(sum(float(p.get("payment_value", 0.0)) for p in captured))

    items = (ctx.items_data or {}).get("items") or []
    items_price = _round_brl(sum(float(i.get("price", 0.0)) for i in items))
    items_freight = _round_brl(sum(float(i.get("freight_value", 0.0)) for i in items))
    expected_total = _round_brl(items_price + items_freight)

    # Duplicate capture: same (authorization_id, rounded payment_value)
    seen_auth: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in captured:
        auth_id = str(p.get("authorization_id") or "")
        val = _round_brl(float(p.get("payment_value", 0.0)))
        key = (auth_id, val)
        if auth_id and key in seen_auth:
            duplicates.append(p)
        elif auth_id:
            seen_auth[key] = p

    overcharge = _round_brl(captured_total - expected_total) if items else 0.0
    is_split = (
        len(captured) > 1
        and not duplicates
        and bool(items)
        and abs(captured_total - expected_total) <= 0.02
    )

    if duplicates:
        code = "DUPLICATE_CAPTURE_DETECTED"
    elif items and captured_total - expected_total > 0.02:
        code = "PAYMENT_OVERCHARGE_DETECTED"
    elif is_split:
        code = "VALID_SPLIT_PAYMENT"
    else:
        code = "PAYMENT_NORMAL"

    tr.handoff("payment-agent", code, [pay_ref])
    return {
        "ref": pay_ref,
        "captured": captured,
        "captured_total": captured_total,
        "items_price": items_price,
        "items_freight": items_freight,
        "expected_total": expected_total,
        "duplicates": duplicates,
        "overcharge": overcharge,
        "is_split": is_split,
    }


async def _run_refund_agent(
    ctx: InvestigationContext, gateway: ResilientGateway, tr: _TraceHelper
) -> dict[str, Any]:
    """Refund agent: owns get_refunds."""
    tr.assign("refund-agent", "CHECK_REFUNDS")
    ref_ev = await gateway.call("get_refunds", case_id=ctx.case_id, order_id=ctx.order_id or "")
    ref_ref = tr.consumed("refund-agent", "get_refunds", ref_ev)
    ctx.add_ref(ref_ref)
    ctx.refunds_data = ref_ev["data"]

    refunds = ctx.refunds_data.get("refunds") or []
    failed = [r for r in refunds if str(r.get("status") or "").lower() == "failed"]
    pending = [r for r in refunds if str(r.get("status") or "").lower() == "pending"]
    completed = [
        r for r in refunds if str(r.get("status") or "").lower() in ("completed", "succeeded")
    ]

    if failed:
        code = "REFUND_FAILED_FOUND"
    elif pending:
        code = "REFUND_PENDING_FOUND"
    elif completed:
        code = "REFUND_COMPLETED_FOUND"
    else:
        code = "NO_REFUNDS_FOUND"

    tr.handoff("refund-agent", code, [ref_ref])
    return {
        "ref": ref_ref,
        "refunds": refunds,
        "failed": failed,
        "pending": pending,
        "completed": completed,
    }


async def _run_shipment_agent(
    ctx: InvestigationContext, gateway: ResilientGateway, tr: _TraceHelper
) -> dict[str, Any]:
    """Shipment agent: owns get_shipment."""
    tr.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_ev = await gateway.call("get_shipment", case_id=ctx.case_id, order_id=ctx.order_id or "")
    ship_ref = tr.consumed("shipment-agent", "get_shipment", ship_ev)
    ctx.add_ref(ship_ref)
    ctx.shipment_data = ship_ev["data"]

    if not ctx.shipment_data.get("found", True):
        tr.handoff("shipment-agent", "SHIPMENT_NOT_FOUND", [ship_ref])
        return {"ref": ship_ref, "found": False, "is_late": False, "seller_late": False}

    order = ctx.order_data or {}
    items = (ctx.items_data or {}).get("items") or []

    # Check source conflicts between order record and carrier shipment tracking
    order_deliv = order.get("order_delivered_customer_date")
    ship_deliv = ctx.shipment_data.get("delivered_at")
    if order_deliv and ship_deliv and str(order_deliv).strip() != str(ship_deliv).strip():
        ctx.data_conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "POLICY_SHIPMENT_AUTHORITATIVE",
            }
        )

    order_handed = order.get("order_delivered_carrier_date")
    ship_handed = ctx.shipment_data.get("handed_to_carrier_at")
    if order_handed and ship_handed and str(order_handed).strip() != str(ship_handed).strip():
        ctx.data_conflicts.append(
            {
                "field": "handed_to_carrier_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "POLICY_SHIPMENT_AUTHORITATIVE",
            }
        )

    # Authoritative timestamps: shipment tracking takes precedence over order record
    delivered_dt = _parse_dt(ship_deliv or order_deliv)
    estimated_dt = _parse_dt(
        order.get("order_estimated_delivery_date")
        or ctx.shipment_data.get("estimated_delivery_date")
    )
    handed_dt = _parse_dt(ship_handed or order_handed)

    # Late delivery: calendar day comparison only (per policy:late_delivery)
    is_late = bool(delivered_dt and estimated_dt and delivered_dt.date() > estimated_dt.date())

    # Responsibility when late: full timestamp (date AND time) vs latest item shipping_limit_date
    limit_dts = [
        dt for dt in (_parse_dt(i.get("shipping_limit_date")) for i in items) if dt is not None
    ]
    latest_limit_dt = (
        max(limit_dts) if limit_dts else _parse_dt(ctx.shipment_data.get("shipping_limit_date"))
    )
    seller_late = bool(is_late and handed_dt and latest_limit_dt and handed_dt > latest_limit_dt)

    if is_late and seller_late:
        code = "LATE_DELIVERY_SELLER"
    elif is_late:
        code = "LATE_DELIVERY_LOGISTICS"
    elif delivered_dt:
        code = "DELIVERED_ON_TIME"
    else:
        code = "SHIPMENT_IN_TRANSIT"

    tr.handoff("shipment-agent", code, [ship_ref])
    return {
        "ref": ship_ref,
        "found": True,
        "shipment_id": ctx.shipment_data.get("shipment_id"),
        "carrier_id": ctx.shipment_data.get("carrier_id"),
        "status": ctx.shipment_data.get("status"),
        "delivered_dt": delivered_dt,
        "estimated_dt": estimated_dt,
        "handed_dt": handed_dt,
        "latest_limit_dt": latest_limit_dt,
        "is_late": is_late,
        "seller_late": seller_late,
    }


async def _run_policy_agent(
    ctx: InvestigationContext, gateway: ResilientGateway, tr: _TraceHelper, topic: str
) -> str:
    """Policy agent: owns get_policy."""
    if topic in ctx.policies:
        return ""
    tr.assign("policy-agent", f"FETCH_POLICY_{topic.upper()}")
    pol_ev = await gateway.call("get_policy", case_id=ctx.case_id, topic=topic)
    pol_ref = tr.consumed("policy-agent", "get_policy", pol_ev)
    ctx.add_ref(pol_ref)
    ctx.policies[topic] = pol_ev["data"]
    tr.policy_decided(f"POLICY_{topic.upper()}_APPLIED", [pol_ref])
    tr.handoff("policy-agent", f"POLICY_{topic.upper()}_READY", [pol_ref])
    return pol_ref


# ---------------------------------------------------------------------------
# Verifier Agent (no MCP calls; enforces invariants or downgrades output)
# ---------------------------------------------------------------------------


def _run_verifier(
    output: dict[str, Any],
    ctx: InvestigationContext,
    tr: _TraceHelper,
) -> dict[str, Any]:
    """Verify consistency, provenance, entity scope, and financial totals."""
    violations: list[str] = []

    assessment = output["assessment"]
    fin = output["financial_resolution"]
    lines = fin["refund_lines"]
    lines_total = _round_brl(sum(float(line["amount_brl"]) for line in lines))
    rec_refund = _round_brl(float(fin["recommended_refund_brl"]))

    if abs(lines_total - rec_refund) > 0.01:
        violations.append("REFUND_TOTAL_MISMATCH")

    if assessment["case_status"] == "no_action" and (rec_refund > 0 or lines):
        violations.append("NO_ACTION_WITH_REFUND")

    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        violations.append("ACTION_REQUIRED_WITHOUT_ACTIONS")

    if assessment["primary_issue"] == "insufficient_evidence":
        if rec_refund > 0 or lines:
            violations.append("INSUFFICIENT_EVIDENCE_WITH_REFUND")
        if assessment["confidence"] > 0.4:
            violations.append("INSUFFICIENT_EVIDENCE_HIGH_CONFIDENCE")

    if not (0.0 <= float(assessment["confidence"]) <= 1.0):
        violations.append("CONFIDENCE_OUT_OF_BOUNDS")

    # Provenance check: every cited evidence_ref must come from this case's consumed refs
    invalid_refs = [r for r in output["evidence_refs"] if r not in tr.consumed_refs]
    if invalid_refs:
        violations.append("UNCONSUMED_EVIDENCE_REF")

    # Entity scope check: payment_references and shipment_ids must match observed evidence
    known_pay_refs = {
        str(p["payment_reference"])
        for p in ((ctx.payments_data or {}).get("payments") or [])
        if p.get("payment_reference")
    }
    if any(r not in known_pay_refs for r in output["affected_entities"]["payment_references"]):
        violations.append("UNKNOWN_PAYMENT_REFERENCE")

    known_ship_ids = set()
    if ctx.shipment_data and ctx.shipment_data.get("shipment_id"):
        known_ship_ids.add(str(ctx.shipment_data["shipment_id"]))
    if any(s not in known_ship_ids for s in output["affected_entities"]["shipment_ids"]):
        violations.append("UNKNOWN_SHIPMENT_ID")

    if violations:
        reason = violations[0]
        output["assessment"]["case_status"] = "needs_investigation"
        output["assessment"]["confidence"] = min(float(assessment["confidence"]), 0.3)
        output["financial_resolution"]["recommended_refund_brl"] = 0.0
        output["financial_resolution"]["refund_lines"] = []
        output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        output["evidence_refs"] = [r for r in output["evidence_refs"] if r in tr.consumed_refs]
        tr.verification_completed(
            f"DOWNGRADED_{reason}",
            output["evidence_refs"],
            attributes={"violations": len(violations), "downgraded": True},
        )
    else:
        tr.verification_completed(
            "PASS",
            output["evidence_refs"],
            attributes={"primary_issue": assessment["primary_issue"], "downgraded": False},
        )
    return output


# ---------------------------------------------------------------------------
# Main workflow entrypoint: Coordinator orchestrating specialists & verifier
# ---------------------------------------------------------------------------


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Multi-agent coordinator, specialist agents, and verifier workflow."""
    cid = case["case_id"]
    tr = _TraceHelper(trace, cid)
    order_id = _extract_order_id(case)
    claimed = _classify_complaint(case.get("customer_message", ""))
    ctx = InvestigationContext(case=case, case_id=cid, order_id=order_id, claimed_category=claimed)

    # 1. Order/Item agent
    found = await _run_order_agent(ctx, gateway, tr)
    if not found:
        output = {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "case_id": cid,
            "assessment": {
                "primary_issue": "insufficient_evidence",
                "case_status": "needs_investigation",
                "confidence": 0.25,
            },
            "affected_entities": {
                "order_ids": [order_id] if order_id else [],
                "item_ids": [],
                "seller_ids": [],
                "payment_references": [],
                "shipment_ids": [],
            },
            "claim_assessments": [
                {
                    "claim_id": "claim_1",
                    "verdict": "insufficient_evidence",
                    "confidence": 0.25,
                    "evidence_refs": _unique_preserve(ctx.refs),
                }
            ],
            "root_cause_analysis": {
                "ranked_causes": [
                    {
                        "cause_code": "ORDER_NOT_FOUND" if order_id else "MISSING_ORDER_REFERENCE",
                        "rank": 1,
                    }
                ],
                "responsible_parties": [{"party_type": "unknown", "party_id": None}],
            },
            "evidence_refs": _unique_preserve(ctx.refs),
            "data_conflicts": [],
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": 0.0,
                "refund_lines": [],
            },
            "resolution_actions": ["REQUEST_ORDER_VERIFICATION"],
        }
        return _run_verifier(output, ctx, tr)

    order = ctx.order_data or {}
    items = (ctx.items_data or {}).get("items") or []
    order_status = str(order.get("order_status") or "").lower()
    customer_id = order.get("customer_id") or case.get("customer_id")

    # 2. Dispatch domain specialists concurrently
    need_shipment = order_status not in ("canceled", "unavailable") or bool(
        order.get("order_delivered_carrier_date") or order.get("order_delivered_customer_date")
    )

    if need_shipment:
        pay, ref_info, ship = await asyncio.gather(
            _run_payment_agent(ctx, gateway, tr),
            _run_refund_agent(ctx, gateway, tr),
            _run_shipment_agent(ctx, gateway, tr),
        )
    else:
        pay, ref_info = await asyncio.gather(
            _run_payment_agent(ctx, gateway, tr),
            _run_refund_agent(ctx, gateway, tr),
        )
        ship = {"found": False, "is_late": False, "seller_late": False}

    # If any source conflict was detected between order and shipment, consult data_sources policy
    if ctx.data_conflicts:
        await _run_policy_agent(ctx, gateway, tr, "data_sources")

    item_ids = _unique_preserve([str(i["item_id"]) for i in items if i.get("item_id")], 20)
    seller_ids = _unique_preserve([str(i["seller_id"]) for i in items if i.get("seller_id")], 20)
    pay_refs = _unique_preserve(
        [str(p["payment_reference"]) for p in pay["captured"] if p.get("payment_reference")], 20
    )
    shipment_ids = [str(ship["shipment_id"])] if ship.get("shipment_id") else []

    # 3. Synthesize primary_issue, refund, responsibility, and actions from evidence + policy
    primary_issue: str
    case_status: str
    confidence: float
    cause_code: str
    responsible: list[dict[str, Any]]
    refund_lines: list[dict[str, Any]] = []
    actions: list[str]
    claim_verdict: str

    if ref_info["failed"]:
        await _run_policy_agent(ctx, gateway, tr, "refund_sla")
        primary_issue = "refund_failed"
        case_status = "action_required"
        confidence = 0.95
        cause_code = "PAYMENT_PROVIDER_REFUND_FAILED"
        responsible = [{"party_type": "payment_provider", "party_id": None}]
        refund_lines = [
            {
                "reason_code": "REISSUE_FAILED_REFUND",
                "amount_brl": _round_brl(float(r.get("amount", 0.0))),
                "entity_id": r.get("refund_id") or order_id,
            }
            for r in ref_info["failed"]
        ]
        actions = ["REISSUE_REFUND"]
        claim_verdict = "supported"

    elif ref_info["pending"]:
        await _run_policy_agent(ctx, gateway, tr, "refund_sla")
        primary_issue = "refund_pending"
        case_status = "no_action"
        confidence = 0.94
        cause_code = "REFUND_PENDING_WITHIN_SLA"
        responsible = [{"party_type": "platform", "party_id": None}]
        refund_lines = []
        actions = ["INFORM_CUSTOMER_REFUND_EXPECTED_DATE"]
        claim_verdict = "partially_supported"

    elif order_status == "canceled" and pay["captured_total"] > 0:
        await _run_policy_agent(ctx, gateway, tr, "refund")
        primary_issue = "canceled_order_paid"
        case_status = "action_required"
        confidence = 0.95
        cause_code = "CANCELED_ORDER_CAPTURED_PAYMENT"
        responsible = [{"party_type": "platform", "party_id": None}]
        refund_lines = [
            {
                "reason_code": "CANCELED_ORDER_FULL_REFUND",
                "amount_brl": pay["captured_total"],
                "entity_id": order_id,
            }
        ]
        actions = ["ISSUE_FULL_REFUND"]
        claim_verdict = "supported"

    elif order_status == "unavailable" and pay["captured_total"] > 0:
        await _run_policy_agent(ctx, gateway, tr, "refund")
        primary_issue = "unavailable_order_paid"
        case_status = "action_required"
        confidence = 0.95
        cause_code = "UNAVAILABLE_ORDER_CAPTURED_PAYMENT"
        responsible = (
            [{"party_type": "seller", "party_id": s} for s in seller_ids[:5]]
            if seller_ids
            else [{"party_type": "platform", "party_id": None}]
        )
        refund_lines = [
            {
                "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                "amount_brl": pay["captured_total"],
                "entity_id": order_id,
            }
        ]
        actions = ["ISSUE_FULL_REFUND"]
        claim_verdict = "supported"

    elif pay["duplicates"]:
        await _run_policy_agent(ctx, gateway, tr, "payments")
        primary_issue = "duplicate_charge"
        case_status = "action_required"
        confidence = 0.96
        cause_code = "DUPLICATE_PAYMENT_CAPTURE"
        responsible = [{"party_type": "payment_provider", "party_id": None}]
        refund_lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE_REFUND",
                "amount_brl": _round_brl(float(dup.get("payment_value", 0.0))),
                "entity_id": dup.get("payment_reference") or order_id,
            }
            for dup in pay["duplicates"]
        ]
        actions = ["REFUND_DUPLICATE_CAPTURE"]
        claim_verdict = "supported"

    elif pay["overcharge"] > 0.02:
        await _run_policy_agent(ctx, gateway, tr, "payments")
        primary_issue = "payment_mismatch"
        case_status = "action_required"
        confidence = 0.94
        cause_code = "PAYMENT_OVERCHARGE"
        responsible = [{"party_type": "payment_provider", "party_id": None}]
        target_pay = pay_refs[-1] if pay_refs else order_id
        refund_lines = [
            {
                "reason_code": "PAYMENT_OVERCHARGE_REFUND",
                "amount_brl": pay["overcharge"],
                "entity_id": target_pay,
            }
        ]
        actions = ["REFUND_OVERCHARGE_DIFFERENCE"]
        claim_verdict = "supported"

    elif pay["is_split"] and claimed in ("payment_multi", "payment_mismatch", "general"):
        await _run_policy_agent(ctx, gateway, tr, "payments")
        primary_issue = "valid_split_payment"
        case_status = "no_action"
        confidence = 0.95
        cause_code = "VALID_SPLIT_PAYMENT"
        responsible = [{"party_type": "customer", "party_id": customer_id}]
        refund_lines = []
        actions = ["EXPLAIN_VALID_SPLIT_PAYMENT"]
        claim_verdict = "unsupported"

    elif ship.get("is_late"):
        await _run_policy_agent(ctx, gateway, tr, "late_delivery")
        freight = pay["items_freight"]
        if ship.get("seller_late"):
            primary_issue = "late_delivery_seller"
            cause_code = "LATE_SELLER_HANDOFF"
            responsible = (
                [{"party_type": "seller", "party_id": s} for s in seller_ids[:5]]
                if seller_ids
                else [{"party_type": "seller", "party_id": None}]
            )
        else:
            primary_issue = "late_delivery_logistics"
            cause_code = "CARRIER_TRANSIT_DELAY"
            responsible = [{"party_type": "logistics_provider", "party_id": ship.get("carrier_id")}]
        case_status = "action_required"
        confidence = 0.90 if ctx.data_conflicts else 0.95
        refund_lines = (
            [
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": freight,
                    "entity_id": order_id,
                }
            ]
            if freight > 0
            else []
        )
        actions = ["REFUND_FREIGHT_VALUE"]
        claim_verdict = "supported"

    elif pay["is_split"]:
        await _run_policy_agent(ctx, gateway, tr, "payments")
        primary_issue = "valid_split_payment"
        case_status = "no_action"
        confidence = 0.93
        cause_code = "VALID_SPLIT_PAYMENT"
        responsible = [{"party_type": "customer", "party_id": customer_id}]
        refund_lines = []
        actions = ["EXPLAIN_VALID_SPLIT_PAYMENT"]
        claim_verdict = "unsupported"

    else:
        await _run_policy_agent(ctx, gateway, tr, "late_delivery")
        primary_issue = "unsupported_claim"
        case_status = "no_action"
        confidence = 0.90 if ctx.data_conflicts else 0.93
        cause_code = "CLAIM_CONTRADICTED_BY_EVIDENCE"
        responsible = [{"party_type": "customer", "party_id": customer_id}]
        refund_lines = []
        actions = ["DENY_UNSUPPORTED_CLAIM"]
        claim_verdict = "unsupported"

    recommended_refund = _round_brl(sum(line["amount_brl"] for line in refund_lines))
    cited_refs = _unique_preserve(ctx.refs)

    output = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": cid,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": confidence,
        },
        "affected_entities": {
            "order_ids": [order_id] if order_id else [],
            "item_ids": item_ids,
            "seller_ids": seller_ids,
            "payment_references": pay_refs,
            "shipment_ids": shipment_ids,
        },
        "claim_assessments": [
            {
                "claim_id": "claim_1",
                "verdict": claim_verdict,
                "confidence": confidence,
                "evidence_refs": cited_refs,
            }
        ],
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": responsible,
        },
        "evidence_refs": cited_refs,
        "data_conflicts": ctx.data_conflicts[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": recommended_refund,
            "refund_lines": refund_lines,
        },
        "resolution_actions": actions,
    }
    return _run_verifier(output, ctx, tr)
