"""Target allocation: the core index fund plus the satellite, rebalanced once a
day at `core.checkpoint` (pre_close).

Per user instruction 2026-12-05 ("80/20 with MTUM"). A ten-year test of the
alternatives (2017-2026, survivorship-free ETFs) found nothing that beat SPY in
every 12-month window; 80% SPY / 20% MTUM beat it in 7 of 10 years with a worst
12-month lag of 4.7 points, while the 35/35/30 split it replaces lagged SPY in
76% of 12-month windows. The satellite (`core.satellite.mode`) is one of:

- etf: a fixed share in one ETF (MTUM). The account buys no individual stocks.
- momentum: the agent's own picks. Once a month (the first run in a new month),
  the liquid universe (candidate_sourcing.universe) is ranked on 12-1 month
  momentum from split-adjusted bars; the top `top_n` are held at equal weight,
  and a held pick is kept while it still ranks within `keep_rank`. Research is a
  veto, not the buyer: a candidate is skipped for an earnings report within the
  blackout, a failing entry-quality reading, the re-entry cooldown, or bearish
  headlines. Each pick then gets a GTC stop at the broker
  (execute/protective_stops.py).
- signals: the original scored stock-picking; this module only tops up the core
  (execute/core_holding.py), exactly as before.

How it stays inside the project's rules:
- Every order goes through execute.order_manager.submit_approved_order() with a
  decision on disk tagged `source: "allocation"` (bucket `allocation`), so the
  kill switch, the daily-loss halt (BUYs wait), the position caps, the satellite
  cap, the sector cap, the daily order count, the DAY limit price and spread
  check and the stale-price check all apply.
- Sells first (holdings outside the target, picks that dropped out), then BUYs
  sized from cash actually on hand, never margin.
- It never trims the core or the ETF: a fund over its target is left alone.
- Never raises into run_checkpoint(); a failure is that attempt's own result.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from trading_agent.config import DATA_DIR, load_agent_config, load_risk_limits
from trading_agent.execute.auto_pilot import _persist_attempt
from trading_agent.execute.core_holding import core_rebalance
from trading_agent.execute.order_manager import OrderRefused, submit_approved_order
from trading_agent.guardrails import (
    allocation_mode,
    core_cfg,
    core_symbol,
    daily_loss_reason,
    earnings_blackout_reason,
    reentry_cooldown_reason,
    satellite_cfg,
)
from trading_agent.notify.approval_gateway import record_decision

ALLOCATION_CHECKPOINT = "allocation"  # decision bucket, like core_holding's "core"
SOURCE = "allocation"
FILL_WAIT_S = 60
FILL_POLL_S = 3
STATE_PATH = DATA_DIR / "allocation" / "momentum_state.json"


def _et_month() -> str:
    return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m")


def _load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def _save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, default=str))


def momentum_ranking(universe: list[str], lookback: int = 252, skip: int = 21) -> list[tuple[str, float]]:
    """(symbol, 12-1 momentum) best first: the close `skip` sessions ago against the
    close `lookback` sessions ago, from split- and dividend-adjusted daily bars.
    Symbols without enough history are left out, not guessed."""
    from trading_agent.data.alpaca_client import get_recent_bars_multi

    bars = get_recent_bars_multi(universe, lookback_days=int(lookback * 1.6))
    scores = []
    for symbol, rows in bars.items():
        closes = [float(r["close"]) for r in rows if r.get("close")]
        if len(closes) <= lookback:
            continue
        start, end = closes[-1 - lookback], closes[-1 - skip]
        if start > 0:
            scores.append((symbol.upper(), end / start - 1))
    return sorted(scores, key=lambda item: item[1], reverse=True)


def _veto(symbol: str, mcfg: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Why a momentum candidate is skipped (None = buy it), plus the entry-quality
    fields its recommendation carries for the order-time backstop."""
    import pandas as pd

    from trading_agent.data.alpaca_client import get_recent_bars
    from trading_agent.scoring.entry_quality import assess_entry

    reason = earnings_blackout_reason(symbol, "BUY")
    if reason:
        return reason, {}
    fields: dict[str, Any] = {}
    bars = pd.DataFrame(get_recent_bars(symbol))
    price = float(bars["close"].iloc[-1]) if len(bars) else None
    quality = assess_entry(symbol, price, bars, 100)
    if quality:
        fields = {"avg_daily_range_pct": quality["avg_daily_range_pct"], "history_bars": quality["history_bars"]}
        if quality["blocked"]:
            return quality["blocked"], fields
    reason = reentry_cooldown_reason(symbol, "BUY", price)
    if reason:
        return reason, fields
    floor = mcfg.get("research_veto_sentiment_at_or_below")
    if floor is not None:
        try:
            from trading_agent.research.perplexity_client import research_ticker
            from trading_agent.scoring.text_signals import sentiment_score

            from trading_agent.scoring.text_signals import _BEARISH_TERMS, _BULLISH_TERMS, _count_hits

            research = research_ticker(symbol, ALLOCATION_CHECKPOINT)
            text = research.get("headline_summary") or ""
            sentiment = sentiment_score(text)
            hits = _count_hits(text, _BEARISH_TERMS) + _count_hits(text, _BULLISH_TERMS)
            fields["research_sentiment"] = sentiment
            # One stray keyword scores 0.0 on its own; a veto needs a few to go on.
            enough = hits >= int(mcfg.get("research_veto_min_keyword_hits", 2))
            if sentiment is not None and enough and sentiment <= float(floor):
                return (f"{symbol}'s recent headlines read bearish (sentiment {sentiment:.2f}, "
                        f"veto at {floor}).", fields)
        except Exception as exc:  # noqa: BLE001 - no research is not bad news
            fields["research_unavailable"] = str(exc)[:200]
    return None, fields


def momentum_targets(held: dict[str, dict[str, Any]], equity: float) -> tuple[dict[str, float], dict[str, Any]]:
    """{symbol: target % of portfolio} for the momentum picks, and a note of what
    happened. Between monthly rebalances the target is simply the picks still
    held (a stopped-out slot stays in cash until the next month, as in the
    backtest); on a rebalance day dropped-out picks lose their target."""
    mcfg = dict(satellite_cfg().get("momentum") or {})
    top_n = int(mcfg.get("top_n", 5))
    per_pick = float(mcfg.get("pct_of_portfolio", 20.0)) / top_n
    core = core_symbol()
    picks_held = [s for s in held if s != core]
    state = _load_state()
    month = _et_month()
    if state.get("month") == month:
        return {s: per_pick for s in picks_held}, {"rebalanced": False, "month": month}
    # The record lives in git and can go missing (2026-12-07: the run traded but
    # could not push). The account's own fills are the second source: a pick bought
    # this month means this month's rebalance already happened.
    if not state and picks_held and _picks_bought_this_month(core):
        _save_state({"month": month, "picks": picks_held, "inferred_from_fills": True,
                     "at": datetime.now(ZoneInfo("America/New_York")).isoformat()})
        return {s: per_pick for s in picks_held}, {"rebalanced": False, "month": month,
                                                   "inferred_from_fills": True}

    universe = [str(s).upper() for s in (load_agent_config().get("candidate_sourcing") or {}).get("universe") or []]
    ranking = momentum_ranking(universe, int(mcfg.get("lookback_sessions", 252)), int(mcfg.get("skip_sessions", 21)))
    rank = {symbol: i for i, (symbol, _) in enumerate(ranking)}
    keep_rank = int(mcfg.get("keep_rank", 10))
    kept = [s for s in picks_held if rank.get(s, 10**6) < keep_rank]
    chosen, vetoes, entry_fields = list(kept), {}, {}
    for symbol, _ in ranking:
        if len(chosen) >= top_n:
            break
        if symbol in chosen or symbol == core:
            continue
        reason, fields = _veto(symbol, mcfg)
        if reason:
            vetoes[symbol] = reason
            continue
        chosen.append(symbol)
        entry_fields[symbol] = fields
    note = {
        "rebalanced": True,
        "month": month,
        "kept": kept,
        "dropped": [s for s in picks_held if s not in kept],
        "new": [s for s in chosen if s not in kept],
        "vetoes": vetoes,
        "top_ranked": [(s, round(m * 100, 1)) for s, m in ranking[: top_n * 3]],
        "entry_fields": entry_fields,
    }
    _save_state({**note, "picks": chosen, "at": datetime.now(ZoneInfo("America/New_York")).isoformat()})
    return {s: per_pick for s in chosen}, note


def _picks_bought_this_month(core: str | None) -> bool:
    """Did this account buy anything other than the core since the 1st of this ET
    month? Read from Alpaca's fills; False when they can't be read."""
    from trading_agent.data.alpaca_client import get_filled_orders

    now = datetime.now(ZoneInfo("America/New_York"))
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    try:
        fills = get_filled_orders(since=start)
    except Exception:  # noqa: BLE001 - unknown means re-rank, as before
        return False
    return any(str(f.get("side", "")).lower().endswith("buy") and str(f.get("symbol", "")).upper() != core
               for f in fills)


def _price_for(symbol: str) -> tuple[float, float, float]:
    """(sizing price, bid, ask): the fresh IEX last trade when there is one, else
    the ask, matching what entry_limit_price() will set the limit from."""
    from trading_agent.data.alpaca_client import get_latest_quote, get_live_price

    quote = get_latest_quote(symbol)
    ask, bid = float(quote.get("ask_price") or 0.0), float(quote.get("bid_price") or 0.0)
    price = ask or bid
    try:
        live, source = get_live_price(symbol)
        if live and source == "live_trade":
            price = float(live)
    except Exception:  # noqa: BLE001
        pass
    return price, bid, ask


def _await_fill(order: dict[str, Any]) -> str:
    """Poll a just-submitted order until it fills or FILL_WAIT_S passes; its last status."""
    from trading_agent.data.alpaca_client import get_order

    status = str(order.get("status") or "")
    deadline = time.monotonic() + FILL_WAIT_S
    while "filled" not in status or "partially" in status:
        if time.monotonic() >= deadline or any(s in status for s in ("canceled", "rejected", "expired")):
            break
        time.sleep(FILL_POLL_S)
        try:
            status = str(get_order(str(order["id"])).get("status") or "")
        except Exception:  # noqa: BLE001
            break
    return status


def _order(symbol: str, side: str, qty: float, reason: str, checkpoint: str,
           extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """One allocation order through the approval gate; the attempt record."""
    try:
        try:
            _, bid, ask = _price_for(symbol)
        except Exception:  # noqa: BLE001 - a SELL needs no price; a BUY's limit check fails closed anyway
            if side != "SELL":
                raise
            bid = ask = 0.0
        rec = {
            "ticker": symbol,
            "checkpoint": ALLOCATION_CHECKPOINT,
            "action": side,
            "confidence": 100,
            "allocation": True,
            "core": symbol == core_symbol(),
            "reference_price": round((ask + bid) / 2, 6) if ask and bid else (ask or bid or None),
            "reference_price_source": "live_mid" if ask and bid else "quote",
            "rationale": reason,
            **(extra or {}),
        }
        record_decision(symbol, ALLOCATION_CHECKPOINT, "approve", {"qty": qty, "source": SOURCE})
        order = submit_approved_order(rec, qty, source=SOURCE)
        result = {"ticker": symbol, "action": side, "status": "submitted", "qty": qty, "order": order,
                  "source": SOURCE, "reason": reason}
    except OrderRefused as exc:
        result = {"ticker": symbol, "action": side, "status": "refused", "reason": str(exc), "source": SOURCE}
    except Exception as exc:  # noqa: BLE001 - one order must never break the rebalance
        result = {"ticker": symbol, "action": side, "status": "error", "reason": str(exc), "source": SOURCE}
    _persist_attempt(result, checkpoint)
    return result


def _cancel_open_orders(symbol: str) -> None:
    """Resting orders (a protective stop) reserve the shares; a SELL needs them back."""
    from trading_agent.data.alpaca_client import cancel_order, get_open_orders

    for order in get_open_orders(symbol):
        cancel_order(str(order["id"]))


def rebalance(checkpoint: str) -> list[dict[str, Any]]:
    """Bring the account to its target allocation. Returns the attempt records
    (empty when off or not this checkpoint)."""
    cfg = core_cfg()
    if not cfg or checkpoint != cfg.get("checkpoint", "midday"):
        return []
    mode = allocation_mode()
    if mode == "signals":
        return core_rebalance(checkpoint)

    from trading_agent.data.alpaca_client import get_account, get_positions

    results: list[dict[str, Any]] = []
    try:
        account = get_account()
        equity = float(account["equity"])
        held = {str(p["symbol"]).upper(): p for p in get_positions()}
    except Exception as exc:  # noqa: BLE001
        result = {"ticker": "*", "status": "error", "reason": f"Cannot read the account: {exc}", "source": SOURCE}
        _persist_attempt(result, checkpoint)
        return [result]

    core = core_symbol()
    sat = satellite_cfg()
    targets: dict[str, float] = {core: float(cfg["target_pct_of_portfolio"])}
    note: dict[str, Any] = {}
    if mode == "etf":
        etf = sat.get("etf") or {}
        targets[str(etf["symbol"]).upper()] = float(etf["target_pct_of_portfolio"])
    else:
        try:
            picks, note = momentum_targets(held, equity)
            targets.update(picks)
        except Exception as exc:  # noqa: BLE001 - no ranking means no new picks today, nothing sold
            note = {"error": f"Momentum ranking failed: {exc}"}
            targets.update({s: 0.0 for s in held if s != core})
            print(note["error"])

    # 1. Sell what is outside the target: the old individual stocks in etf mode,
    #    picks that dropped out on a momentum rebalance day.
    sold_orders = []
    for symbol, position in sorted(held.items()):
        if symbol in targets:
            continue
        qty = float(position.get("qty") or 0.0)
        if qty <= 0:
            continue
        try:
            _cancel_open_orders(symbol)
        except Exception as exc:  # noqa: BLE001
            print(f"Could not cancel open orders for {symbol}: {exc}")
        why = (f"Not part of the target allocation ({mode} satellite): selling all {qty:g} shares."
               if mode == "etf" else f"Dropped out of the momentum picks: selling all {qty:g} shares.")
        result = _order(symbol, "SELL", qty, why, checkpoint)
        results.append(result)
        if result["status"] == "submitted":
            sold_orders.append(result)
    for result in sold_orders:
        result["fill_status"] = _await_fill(result["order"])

    # 2. Buy toward target from the cash actually on hand. A daily-loss halt means wait.
    if daily_loss_reason():
        return results
    try:
        account = get_account()
        equity = float(account["equity"])
        cash = float(account.get("cash") or 0.0)
        held = {str(p["symbol"]).upper(): p for p in get_positions()}
    except Exception as exc:  # noqa: BLE001
        result = {"ticker": "*", "status": "error", "reason": f"Cannot re-read the account: {exc}", "source": SOURCE}
        _persist_attempt(result, checkpoint)
        return results + [result]
    slippage = float(load_risk_limits().get("execution", {}).get("limit_slippage_pct", 1.0)) / 100
    cash_left = cash
    bought: list[dict[str, Any]] = []
    entry_fields = (note.get("entry_fields") or {}) if isinstance(note, dict) else {}
    for symbol, target in sorted(targets.items(), key=lambda kv: (kv[0] != core, -kv[1])):
        if target <= 0:
            continue
        current = abs(float((held.get(symbol) or {}).get("market_value") or 0.0))
        current_pct = current / equity * 100 if equity > 0 else 0.0
        is_pick = mode == "momentum" and symbol != core
        if is_pick and symbol in held:
            continue  # picks are bought once, not topped up
        band = float(cfg.get("rebalance_band_pct", 5.0)) if symbol == core else float(sat.get("rebalance_band_pct", 2.0))
        gap = target - current_pct
        if not is_pick and gap < band:
            continue
        max_order = float(cfg.get("max_order_pct_of_portfolio", gap))
        try:
            price, _, _ = _price_for(symbol)
        except Exception as exc:  # noqa: BLE001
            result = {"ticker": symbol, "action": "BUY", "status": "error", "source": SOURCE,
                      "reason": f"No quote for {symbol}: {exc}"}
            _persist_attempt(result, checkpoint)
            results.append(result)
            continue
        limit_est = price * (1 + slippage)
        dollars = min(min(gap, max_order) / 100 * equity, max(cash_left, 0.0))
        qty = int(dollars // limit_est) if limit_est > 0 else 0
        if qty <= 0:
            result = {"ticker": symbol, "action": "BUY", "status": "skipped", "source": SOURCE,
                      "reason": f"{symbol} is {gap:.1f} points under target but the cash on hand buys 0 shares."}
            _persist_attempt(result, checkpoint)
            results.append(result)
            continue
        why = (f"Target allocation: {symbol} is {current_pct:.1f}% of the portfolio against a {target:g}% target."
               if not is_pick else f"Momentum pick for {note.get('month')}: equal weight {target:g}% of the portfolio.")
        result = _order(symbol, "BUY", qty, why, checkpoint, entry_fields.get(symbol))
        results.append(result)
        if result["status"] == "submitted":
            cash_left -= qty * limit_est
            bought.append(result)
    # The broker-side stops are placed right after this returns, from the positions
    # held. On 2026-12-07 the stop sync ran a second before CVX's buy filled, so CVX
    # went the night without one: wait for the buys to fill first.
    for result in bought:
        result["fill_status"] = _await_fill(result["order"])
    if note:
        for result in results:
            result.setdefault("allocation_note", {k: v for k, v in note.items() if k != "entry_fields"})
            break
    return results


def status() -> dict[str, Any]:
    """Read-only: each target's current and target share, cash, and the momentum
    state. For `trading-agent allocation status`."""
    from trading_agent.data.alpaca_client import get_account, get_positions

    cfg = core_cfg()
    mode = allocation_mode() if cfg else "off"
    account = get_account()
    equity = float(account["equity"])
    held = {str(p["symbol"]).upper(): abs(float(p.get("market_value") or 0.0)) for p in get_positions()}
    targets: dict[str, float] = {}
    if cfg:
        targets[core_symbol()] = float(cfg["target_pct_of_portfolio"])
        if mode == "etf":
            etf = satellite_cfg().get("etf") or {}
            targets[str(etf["symbol"]).upper()] = float(etf["target_pct_of_portfolio"])
        elif mode == "momentum":
            mcfg = satellite_cfg().get("momentum") or {}
            per_pick = float(mcfg.get("pct_of_portfolio", 20.0)) / int(mcfg.get("top_n", 5))
            targets.update({s: per_pick for s in (_load_state().get("picks") or [])})
    rows = [
        {"symbol": s, "pct": held.get(s, 0.0) / equity * 100 if equity else 0.0, "target_pct": targets.get(s)}
        for s in sorted(set(held) | set(targets))
    ]
    return {
        "mode": mode,
        "equity": equity,
        "cash_pct": float(account.get("cash") or 0.0) / equity * 100 if equity else 0.0,
        "rows": rows,
        "momentum_state": _load_state() if mode == "momentum" else None,
    }
