"""Broker-side stop orders for the momentum picks (core.satellite.mode: momentum).

Per user instruction 2026-12-05. A stop checked four times a day fills late:
from 10-16 to 11-18 the account's stop-loss exits averaged -5.7% against a -4%
stop, and $432 of $1,350 of those losses came after the stop was already
breached. A GTC stop SELL resting at Alpaca fires when the price trades through
it, between checkpoints and overnight. An overnight gap still fills at the gap.

The stop is `momentum.stop_loss_pct` (12%) under the position's average entry,
not the 4% the scored strategy uses: on monthly-held momentum picks a 4% stop
was the worst setting tested (2017-2026, 147 stop-outs, about 9 points a year
below no stop), while 12% kept most of the return and trimmed the worst drawdown.

How it stays inside the project's rules:
- SELL only, for exactly the shares held, so it can never open a short; the
  options ban is enforced again in alpaca_client.submit_stop_order().
- It is an exit, which this project never holds back (CLAUDE.md "Exits are never
  held back"); there is no approval record because a stop is placed long before
  it fires. Each placement and cancellation is logged to
  data/trades/<day>/protective_stops.json.
- Only the momentum picks get one: never the core or a fund.
- Sync is idempotent: one stop per held pick at the right qty and price; a stop
  for something no longer held is cancelled. Failures are logged, never raised.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from trading_agent.config import TRADES_DIR
from trading_agent.guardrails import allocation_mode, is_allocation_fund, satellite_cfg
from trading_agent.utils import append_json, day_dir

PRICE_TOLERANCE_PCT = 0.5


def _log(entry: dict[str, Any]) -> None:
    try:
        append_json(day_dir(TRADES_DIR) / "protective_stops.json",
                    {**entry, "at": datetime.now(timezone.utc).isoformat()})
    except Exception as exc:  # noqa: BLE001
        print(f"Could not log protective stop for {entry.get('ticker')}: {exc}")


def stop_price_for(avg_entry: float, stop_loss_pct: float) -> float:
    return round(avg_entry * (1 - stop_loss_pct / 100), 2)


def _is_stop_sell(order: dict[str, Any]) -> bool:
    return "stop" in str(order.get("type") or order.get("order_type") or "").lower() and \
        "sell" in str(order.get("side") or "").lower()


def sync_stops() -> list[dict[str, Any]]:
    """Make the resting stops match the momentum picks held. Returns what changed."""
    if allocation_mode() != "momentum":
        return []
    pct = float((satellite_cfg().get("momentum") or {}).get("stop_loss_pct") or 0)
    if pct <= 0:
        return []
    from trading_agent.data.alpaca_client import cancel_order, get_open_orders, get_positions, submit_stop_order

    changes: list[dict[str, Any]] = []
    try:
        positions = {str(p["symbol"]).upper(): p for p in get_positions()}
        stops: dict[str, list[dict[str, Any]]] = {}
        for order in get_open_orders():
            if _is_stop_sell(order):
                stops.setdefault(str(order["symbol"]).upper(), []).append(order)
    except Exception as exc:  # noqa: BLE001
        entry = {"ticker": "*", "status": "error", "reason": f"Cannot read positions/orders: {exc}"}
        _log(entry)
        return [entry]

    for symbol, orders in stops.items():
        if symbol not in positions:
            for order in orders:
                try:
                    cancel_order(str(order["id"]))
                    entry = {"ticker": symbol, "status": "cancelled", "reason": "no longer held"}
                except Exception as exc:  # noqa: BLE001
                    entry = {"ticker": symbol, "status": "error", "reason": f"cancel failed: {exc}"}
                _log(entry)
                changes.append(entry)

    for symbol, position in positions.items():
        if is_allocation_fund(symbol):
            continue
        qty = float(position.get("qty") or 0.0)
        avg_entry = float(position.get("avg_entry_price") or 0.0)
        if qty <= 0 or avg_entry <= 0:
            continue
        want = stop_price_for(avg_entry, pct)
        existing = stops.get(symbol, [])
        good = [
            o for o in existing
            if float(o.get("qty") or 0) == qty
            and abs(float(o.get("stop_price") or 0) - want) / want * 100 <= PRICE_TOLERANCE_PCT
        ]
        if len(good) == 1 and len(existing) == 1:
            continue
        try:
            for order in existing:
                cancel_order(str(order["id"]))
            order = submit_stop_order(symbol, qty, want)
            entry = {"ticker": symbol, "status": "placed", "qty": qty, "stop_price": want,
                     "avg_entry_price": avg_entry, "stop_loss_pct": pct, "order_id": str(order.get("id"))}
        except Exception as exc:  # noqa: BLE001
            entry = {"ticker": symbol, "status": "error", "reason": f"stop placement failed: {exc}"}
        _log(entry)
        changes.append(entry)
    return changes
