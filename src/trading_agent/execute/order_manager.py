"""Order submission — strictly gated behind the kill switch and an approval
record whose terms match exactly (plan §8, hard requirement).

submit_approved_order() is the ONLY sanctioned path from a recommendation to
a live Alpaca call in this project. Nothing else in the codebase should call
data.alpaca_client.submit_market_order()/submit_limit_order() directly.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from trading_agent.config import TRADES_DIR, load_risk_limits
from trading_agent.data.alpaca_client import submit_limit_order, submit_market_order
from trading_agent.guardrails import (
    allocation_buy_reason,
    daily_loss_reason,
    earnings_blackout_reason,
    daily_trade_count_reason,
    buy_checkpoint_reason,
    entry_quality_reason,
    halt_allows_exits,
    entry_limit_price,
    instrument_reason,
    min_confidence_reason,
    options_reason,
    position_count_reason,
    position_size_reason,
    reentry_cooldown_reason,
    satellite_exposure_reason,
    sector_concentration_reason,
    short_sale_reason,
    stale_recommendation_reason,
)
from trading_agent.notify.approval_gateway import get_decision, is_expired
from trading_agent.utils import append_json, day_dir

SIZE_TOLERANCE_PCT = 1.0  # approved qty vs. requested qty must match within this %


class OrderRefused(Exception):
    """Raised whenever an order is NOT submitted — the expected outcome most
    of the time this module runs. Callers should treat this as normal control
    flow, not a bug."""


def submit_approved_order(rec: dict[str, Any], qty: float, source: str = "human") -> dict[str, Any]:
    """`source` only tags the persisted trade record (plan §12 auto-apply
    extension) — it changes nothing about the gate itself. Every check below
    runs identically whether a human or execute.auto_pilot wrote the approval
    decision this reads."""
    risk = load_risk_limits()["operational"]
    if not risk.get("trading_enabled", False):
        raise OrderRefused("Kill switch is off (config/risk_limits.yaml: trading_enabled=false).")

    # Absolute and free to check, so it comes before anything that touches the network.
    breach = options_reason(rec["ticker"])
    if breach:
        raise OrderRefused(breach)

    # Also free — a pure config/rec-field comparison, no network. Backstop for
    # the min_confidence_to_buy bar score_candidate() already enforces at
    # scoring time; see guardrails.min_confidence_reason()'s docstring.
    breach = min_confidence_reason(rec["ticker"], rec["action"], rec.get("confidence"))
    if breach:
        raise OrderRefused(breach)

    # Local file read, no network — cheap enough to check this early too.
    breach = entry_quality_reason(rec)
    if breach:
        raise OrderRefused(breach)

    breach = buy_checkpoint_reason(rec)
    if breach:
        raise OrderRefused(breach)

    # Config only: while the satellite is an ETF or the momentum picks, a scored
    # recommendation is never bought (risk_limits.yaml -> core.satellite.mode).
    breach = allocation_buy_reason(rec)
    if breach:
        raise OrderRefused(breach)

    breach = daily_trade_count_reason(rec["action"])
    if breach:
        raise OrderRefused(breach)

    decision = get_decision(rec["ticker"], rec["checkpoint"])
    if decision is None:
        raise OrderRefused(f"No approval record for {rec['ticker']} @ {rec['checkpoint']}.")
    if decision["decision"] != "approve":
        raise OrderRefused(
            f"Latest decision for {rec['ticker']} was '{decision['decision']}', not approve."
        )
    if is_expired(decision["timestamp"]):
        raise OrderRefused(f"Approval for {rec['ticker']} has expired.")

    breach = earnings_blackout_reason(rec["ticker"], rec["action"])
    if breach:
        raise OrderRefused(breach)

    approved_qty = decision.get("terms", {}).get("qty", qty)
    if approved_qty:
        drift_pct = abs(approved_qty - qty) / max(approved_qty, 1e-9) * 100
        if drift_pct > SIZE_TOLERANCE_PCT:
            raise OrderRefused(
                f"Requested qty {qty} does not match approved qty {approved_qty} "
                f"within {SIZE_TOLERANCE_PCT}% tolerance."
            )

    # Account-state guardrails last: they cost API calls, and an order that fails
    # the cheaper checks above never needs them. Staleness first among them — if
    # the market has already moved past the recommendation, the risk-cap checks
    # below would be evaluating an intent that's no longer actually held.
    breach = stale_recommendation_reason(rec)
    if breach:
        raise OrderRefused(breach)

    # The daily-loss halt stops new risk. A SELL only reduces an existing long
    # (short_sale_reason() below guarantees that), and on 2026-10-09 the halt
    # kept every checkpoint from selling while FVNNU fell further. A SELL is
    # exempt when portfolio.halt_allows_exits is on; a BUY never is.
    if not (rec["action"].upper() == "SELL" and halt_allows_exits()):
        breach = daily_loss_reason()
        if breach:
            raise OrderRefused(breach)

    # Limit price (and the spread check) before the size cap: the cap is
    # evaluated at the limit, the most the fill can cost.
    breach, limit_price = entry_limit_price(rec["ticker"], rec["action"])
    if breach:
        raise OrderRefused(breach)

    breach = instrument_reason(rec["ticker"], rec["action"], limit_price)
    if breach:
        raise OrderRefused(breach)

    breach = reentry_cooldown_reason(rec["ticker"], rec["action"])
    if breach:
        raise OrderRefused(breach)

    breach = position_size_reason(rec["ticker"], rec["action"], qty, price=limit_price)
    if breach:
        raise OrderRefused(breach)

    breach = satellite_exposure_reason(rec["ticker"], rec["action"], qty, limit_price)
    if breach:
        raise OrderRefused(breach)

    breach = position_count_reason(rec["ticker"], rec["action"])
    if breach:
        raise OrderRefused(breach)

    breach = sector_concentration_reason(rec["ticker"], rec["action"], qty)
    if breach:
        raise OrderRefused(breach)

    breach = short_sale_reason(rec["ticker"], rec["action"], qty)
    if breach:
        raise OrderRefused(breach)

    if limit_price:
        order = submit_limit_order(rec["ticker"], rec["action"], qty, limit_price)
    else:
        order = submit_market_order(rec["ticker"], rec["action"], qty)

    path = day_dir(TRADES_DIR) / "orders_submitted.json"
    append_json(
        path,
        {
            "recommendation": rec,
            "order": order,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
            "source": source,
        },
    )
    return order
