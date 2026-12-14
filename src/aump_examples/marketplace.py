"""Deterministic end-to-end AUMP marketplace proof."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aump import AumpRuntime, validate_bridge
from aump.policy import parse_datetime
from aump_conformance.resources import bundled_fixtures_path
from aump_conformance.runner import run_suite

from aump_examples.agents import BuyerAgent, SellerAgent
from aump_examples.jsonio import load_json
from aump_examples.paths import DATA_DIR


def run_marketplace_proof() -> dict[str, Any]:
    """Run a deterministic marketplace scenario backed by AUMP evaluation."""
    with bundled_fixtures_path() as fixtures:
        conformance_report = run_suite(fixtures)
    mandates = _load_mandates()
    listings = {
        "ping_pong": load_json(DATA_DIR / "listings" / "ping-pong-balls.json"),
        "over_budget": load_json(DATA_DIR / "listings" / "over-budget-orbs.json"),
    }
    runtime = AumpRuntime(
        mandates=mandates,
        now=parse_datetime("2026-04-25T18:00:00Z"),
    )
    buyer = BuyerAgent(runtime=runtime, mandate_id="aump_mnd_market_buyer_001")
    seller = SellerAgent(runtime=runtime, mandate_id="aump_mnd_market_seller_001")

    offer = buyer.make_offer_message(listings["ping_pong"])
    offer_bridge_ok, offer_bridge_errors = validate_bridge(
        offer["a2a_message"],
        "a2a_message",
    )
    seller_reply = seller.receive_offer(offer["a2a_message"], listings["ping_pong"])
    seller_bridge_ok, seller_bridge_errors = validate_bridge(
        seller_reply,
        "a2a_message",
    )

    accepted = buyer.accept_listing(listings["ping_pong"])
    mcp_bridge_ok, mcp_bridge_errors = validate_bridge(
        accepted["mcp_tool_call"],
        "mcp_meta",
    )

    over_budget = buyer.accept_listing(listings["over_budget"])
    private_disclosure = buyer.attempt_private_disclosure(listings["ping_pong"])
    checkout_escalation = _run_checkout_escalation(runtime)
    ap2_handoff = _run_ap2_handoff(runtime)

    proof = {
        "conformance": {
            "total": conformance_report.total,
            "passed": conformance_report.passed,
            "failed": conformance_report.failed,
        },
        "scenarios": {
            "offer_message": {
                "decision": offer["decision"]["decision"],
                "bridge_valid": offer_bridge_ok,
                "bridge_errors": offer_bridge_errors,
            },
            "seller_reply": {
                "accepted": seller_reply.get("accepted", False),
                "a2a_validation": seller_reply.get("a2a_validation"),
                "bridge_valid": seller_bridge_ok,
                "bridge_errors": seller_bridge_errors,
            },
            "accept_ping_pong": {
                "decision": accepted["decision"]["decision"],
                "bridge_valid": mcp_bridge_ok,
                "bridge_errors": mcp_bridge_errors,
            },
            "over_budget_offer": {
                "decision": over_budget["decision"]["decision"],
                "reason_codes": over_budget["decision"]["reason_codes"],
            },
            "private_disclosure": {
                "decision": private_disclosure["decision"]["decision"],
                "reason_codes": private_disclosure["decision"]["reason_codes"],
            },
            "checkout_escalation": checkout_escalation,
            "ap2_handoff": ap2_handoff,
        },
        "evidence": runtime.evidence.events,
    }
    proof["passed"] = _proof_passed(proof)
    return proof


def _load_mandates() -> dict[str, dict[str, Any]]:
    mandates: dict[str, dict[str, Any]] = {}
    for path in (DATA_DIR / "mandates").glob("*.json"):
        mandate = load_json(path)
        mandates[mandate["id"]] = mandate
    return mandates


def _run_checkout_escalation(runtime: AumpRuntime) -> dict[str, Any]:
    mandate_id = "aump_mnd_shop_001"
    action = {
        "type": "create_cart",
        "summary": "Create a UCP checkout cart for selected shoes.",
        "counterparty": "merchant_456",
        "amount": {
            "currency": "USD",
            "total_minor": 12900,
        },
        "downstream_refs": [
            {"protocol": "ucp", "id": "checkout_123"},
        ],
    }
    decision = runtime.evaluate_action(
        mandate_id,
        action,
        context={"conditions": ["checkout_ready"]},
    )
    ucp_payload = {
        "meta": {
            "ucp-agent": {
                "profile": "https://platform.example/profiles/shopping-agent.json",
            },
            "aump": {
                "mandate_id": mandate_id,
                "mandate_hash": runtime.resolve_mandate(mandate_id)["hash"],
                "version": "0.1.0",
            },
        },
        "checkout": {
            "id": "checkout_123",
            "status": "buyer_review_required",
        },
    }
    bridge_ok, bridge_errors = validate_bridge(ucp_payload, "ucp_reference")
    runtime.append_evidence(
        mandate_id,
        "approval_requested",
        action["summary"],
        decision["decision"],
        {
            "checkout_id": "checkout_123",
            "reason_codes": decision["reason_codes"],
        },
    )
    return {
        "decision": decision["decision"],
        "reason_codes": decision["reason_codes"],
        "ucp_bridge_valid": bridge_ok,
        "ucp_bridge_errors": bridge_errors,
    }


def _run_ap2_handoff(runtime: AumpRuntime) -> dict[str, Any]:
    """Hand the checkout to AP2 0.2 Checkout and Payment Mandates.

    Creating either closed mandate is a commitment, so AUMP escalates it to
    trusted review first. After the user approves on the Trusted Surface (the
    AP2 Human Present mode), the runtime checks the decoded mandate content
    before presenting it.
    """
    mandate_id = "aump_mnd_shop_ap2_001"
    checkout_hash = "NivWhuqfzcvZNapvIEJ2-3tsdQLkiuIcye2g46WVgX8"
    amount = {
        "currency": "USD",
        "total_minor": 14500,
        "item_minor": 13000,
        "shipping_minor": 1500,
    }
    actions = [
        {
            "type": action_type,
            "summary": f"Sign the closed AP2 {kind} Mandate for the selected shoes.",
            "counterparty": "merchant_1",
            "amount": amount,
            "downstream_refs": [{"protocol": "ap2", "id": checkout_hash}],
        }
        for action_type, kind in (
            ("create_ap2_checkout_mandate", "Checkout"),
            ("create_ap2_payment_mandate", "Payment"),
        )
    ]
    before_review = [
        runtime.evaluate_action(mandate_id, action)["decision"] for action in actions
    ]
    runtime.append_evidence(
        mandate_id,
        "approval_requested",
        "Asked the user to approve the AP2 Checkout and Payment Mandates.",
        "requires_escalation",
        {"downstream_refs": [{"protocol": "ap2", "id": checkout_hash}]},
    )
    after_review = [
        runtime.evaluate_action(
            mandate_id,
            action,
            context={"trusted_ui_approved": True},
        )["decision"]
        for action in actions
    ]

    handoff = {
        "aump": {
            "mandate_id": mandate_id,
            "mandate_hash": runtime.resolve_mandate(mandate_id)["hash"],
            "version": "0.1.0",
        },
        "ap2_version": "0.2",
        "mandates": [
            {
                "vct": "mandate.checkout.1",
                "checkout_jwt": "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9.example.sig",
                "checkout_hash": checkout_hash,
            },
            {
                "vct": "mandate.payment.1",
                "transaction_id": checkout_hash,
                "payee": {"id": "merchant_1", "name": "Demo Merchant"},
                "payment_amount": {"amount": 14500, "currency": "USD"},
                "payment_instrument": {"id": "stub", "type": "card"},
            },
        ],
    }
    bridge_ok, bridge_errors = validate_bridge(handoff, "ap2_mandates")
    runtime.append_evidence(
        mandate_id,
        "ap2_checkout_mandate_created",
        "Presented the user-signed AP2 Checkout and Payment Mandates.",
        "allowed",
        {"downstream_refs": [{"protocol": "ap2", "id": checkout_hash}]},
    )
    return {
        "mode": "human_present",
        "before_review": before_review,
        "after_review": after_review,
        "bridge_valid": bridge_ok,
        "bridge_errors": bridge_errors,
    }


def _proof_passed(proof: dict[str, Any]) -> bool:
    scenarios = proof["scenarios"]
    return all(
        [
            proof["conformance"]["failed"] == 0,
            scenarios["offer_message"]["decision"] == "allowed",
            scenarios["offer_message"]["bridge_valid"],
            scenarios["seller_reply"]["bridge_valid"],
            scenarios["accept_ping_pong"]["decision"] == "allowed",
            scenarios["accept_ping_pong"]["bridge_valid"],
            scenarios["over_budget_offer"]["decision"] == "denied",
            "price_above_budget" in scenarios["over_budget_offer"]["reason_codes"],
            scenarios["private_disclosure"]["decision"] == "denied",
            "disclosure_denied" in scenarios["private_disclosure"]["reason_codes"],
            scenarios["checkout_escalation"]["decision"] == "requires_escalation",
            scenarios["checkout_escalation"]["ucp_bridge_valid"],
            scenarios["ap2_handoff"]["before_review"]
            == ["requires_escalation", "requires_escalation"],
            scenarios["ap2_handoff"]["after_review"] == ["allowed", "allowed"],
            scenarios["ap2_handoff"]["bridge_valid"],
            len(proof["evidence"]) >= 8,
        ]
    )


def write_transcript(path: Path) -> dict[str, Any]:
    """Run the proof and write a JSON transcript."""
    from aump_examples.jsonio import dump_json

    proof = run_marketplace_proof()
    path.write_text(dump_json(proof), encoding="utf-8")
    return proof
