"""Portfolio guardrails enforced at both the proposal and the execution boundary.

Each check returns a human-readable refusal reason, or None when the guardrail
is satisfied — callers decide what to do with it. orchestrator.run_checkpoint()
raises RoutineHalted; execute.order_manager.submit_approved_order() raises
OrderRefused. Keeping the checks free of that decision lets the same rule apply
before a recommendation is ever made *and* before an order is ever sent.

Fail-closed: when account state can't be read, the account-dependent checks
report a breach rather than assuming the portfolio is healthy. A guardrail that
silently passes when it cannot see anything is not a guardrail.

Alpaca lookups are imported lazily inside the helpers below so that this module
stays importable without credentials (and so data/alpaca_client.py can import
is_option_symbol from here without a circular import).
"""

from __future__ import annotations

import re
from typing import Any

from trading_agent.config import TRADES_DIR, load_risk_limits
from trading_agent.utils import load_json_list, today

# OCC contract symbol: root + YYMMDD + C/P + 8-digit strike, e.g. AAPL240119C00150000.
# Anchored, so ordinary equity tickers can never match.
OPTION_SYMBOL = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")


class RoutineHalted(Exception):
    """Raised when a guardrail stops the checkpoint routine for the day."""


def is_option_symbol(symbol: str) -> bool:
    """True for OCC-style option contract symbols.

    Deliberately has no config escape hatch — "no options, ever" is a code-level
    ban in the same spirit as allow_live_trading, so it cannot be undone by
    editing a YAML file.
    """
    return bool(OPTION_SYMBOL.match(symbol.strip().upper()))


def options_reason(symbol: str) -> str | None:
    if is_option_symbol(symbol):
        return (
            f"{symbol} is an options contract — this project never trades options. "
            "Hard-coded ban in guardrails.is_option_symbol; there is no config override."
        )
    return None


def min_confidence_reason(symbol: str, action: str, confidence: float | None) -> str | None:
    """Execution-time backstop for the min_confidence_to_buy bar
    recommendation_engine.score_candidate() already enforces at scoring
    time (a BUY below the bar is scored HOLD, never BUY, so this should be
    unreachable via the normal checkpoint -> approval -> execute path) —
    same belt-and-suspenders reasoning as MIN_BARS_FOR_TECHNICAL's
    technical=None forcing HOLD. It only catches a BUY assembled outside
    that path (an ad hoc one from agents/tools.py, or an older record from
    before this bar existed).

    Only ever applies to BUY: a SELL — including a stop-loss/take-profit
    exit, which can legitimately fire at low confidence, see
    score_candidate()'s "below the notify threshold" branch — is never
    gated by this. Requiring high conviction to buy more is not the same
    as requiring it to cut a loss; those would be exactly backwards.

    A BUY with no `confidence` field at all (should never happen from
    score_candidate(), which always sets one) fails closed — nothing to
    compare against, same as any other guardrail here facing data it can't
    read, rather than silently letting an un-scored BUY through.
    """
    if action.upper() != "BUY":
        return None
    if confidence is None:
        return f"Cannot verify {symbol}'s confidence before buying — refusing to proceed blind."
    min_confidence = load_risk_limits().get("position", {}).get("min_confidence_to_buy", 85)
    if confidence < min_confidence:
        return (
            f"{symbol} confidence {confidence} is below the {min_confidence}% bar required "
            "to buy (risk_limits.yaml -> position.min_confidence_to_buy)."
        )
    return None


def entry_quality_reason(rec: dict[str, Any]) -> str | None:
    """Execution-time backstop for scoring/entry_quality.py, BUY only: refuse a
    name a 4% stop-loss cannot protect (under the price floor, or an average
    daily range over the limit) and a thin-record name below the higher
    confidence bar. Reads only the fields scoring put on the recommendation
    (`reference_price`, `avg_daily_range_pct`, `history_bars`), so it costs no
    call. A field that is missing (an older record, or an ad hoc one from
    agents/tools.py) skips just that rule rather than refusing, the same
    convention as the stale check's reference_price; scoring is the primary
    enforcement, this catches a record that carries the numbers."""
    if str(rec.get("action", "")).upper() != "BUY":
        return None
    from trading_agent.scoring.entry_quality import breach_reason, entry_quality_cfg

    cfg = entry_quality_cfg()
    if not cfg.get("enabled", True):
        return None
    return breach_reason(
        rec["ticker"],
        rec.get("reference_price"),
        rec.get("avg_daily_range_pct"),
        rec.get("history_bars"),
        rec.get("confidence"),
        cfg,
    )


def _account() -> dict[str, Any]:
    from trading_agent.data.alpaca_client import get_account

    return get_account()


def _positions() -> list[dict[str, Any]]:
    from trading_agent.data.alpaca_client import get_positions

    return get_positions()


def _reference_price(symbol: str) -> float:
    """A realistic price for sizing checks: the fresh IEX last trade when there
    is one, else the ask (a BUY's fill), else the bid."""
    from trading_agent.data.alpaca_client import get_latest_quote, get_live_price

    price, source = get_live_price(symbol)
    if price and source == "live_trade":
        return float(price)
    quote = get_latest_quote(symbol)
    for key in ("ask_price", "bid_price"):
        value = quote.get(key)
        if value:
            return float(value)
    raise ValueError(f"No usable quote price for {symbol}")


def _mid_price(symbol: str) -> float:
    """Where the price is right now: the fresh IEX last trade, else the IEX
    bid/ask midpoint (alpaca_client.get_live_price())."""
    from trading_agent.data.alpaca_client import get_live_price

    price, _ = get_live_price(symbol)
    if not price:
        raise ValueError(f"No usable quote price for {symbol}")
    return price


def daily_loss_reason() -> str | None:
    """Breach reason once today's drawdown reaches portfolio.max_daily_drawdown_pct.

    Measured as Alpaca's `equity` against `last_equity` (the prior close), so the
    window resets with each trading day without needing any state on disk.
    """
    cap = load_risk_limits()["portfolio"]["max_daily_drawdown_pct"]
    try:
        account = _account()
        equity = float(account["equity"])
        last_equity = float(account["last_equity"])
    except Exception as exc:
        return f"Cannot verify the {cap}% daily loss cap ({exc}) — refusing to proceed blind."

    if last_equity <= 0:
        return f"Cannot verify the {cap}% daily loss cap: prior-close equity is {last_equity}."

    change_pct = (equity - last_equity) / last_equity * 100
    if change_pct <= -cap:
        return (
            f"Daily loss {change_pct:.2f}% has reached the {cap}% cap — halted for the day "
            f"(equity {equity:,.2f} vs {last_equity:,.2f} at prior close)."
        )
    return None


def short_sale_reason(symbol: str, side: str, qty: float) -> str | None:
    """Breach reason when a SELL would open or increase a short position.

    SELL is only ever meant to reduce an existing long here — the 5% cap in
    position_size_reason() applies to BUY alone, so a SELL that isn't capped
    at the existing holding would open unbounded short exposure with no
    guardrail bounding it at all. Fails closed: an unreadable position looks
    like a breach, not a pass.
    """
    if side.upper() != "SELL":
        return None

    try:
        held = _existing_position_qty(symbol)
    except Exception as exc:
        return f"Cannot verify existing {symbol} holdings before a SELL ({exc}) — refusing to proceed blind."

    if held <= 0:
        return (
            f"SELL {qty} {symbol} refused: no existing long position to reduce (held: {held}). "
            "This project never opens short positions."
        )
    if qty > held:
        return (
            f"SELL {qty} {symbol} refused: only {held} shares held — selling {qty} would open "
            "a short for the remainder. This project never opens short positions."
        )
    return None


def entry_limit_price(symbol: str, side: str) -> tuple[str | None, float | None]:
    """(refusal reason, limit price) for the order about to be sent.

    `(None, None)` means "send a market order" (`execution.order_type: market`,
    or a SELL while `limit_orders_for_sells` is false). Otherwise a DAY limit
    bounds the fill: a market order submitted before the open sits until the
    open and fills at whatever the first print is — FVNNU 2026-10-09 was sent
    at 8:53am ET against a ~$16 quote and filled at $149.96 (-$17k).

    A BUY also refuses outright on a one-sided quote or a spread wider than
    `execution.max_spread_pct`: a wide or missing side means the quote isn't
    a price anyone can rely on. Fails closed when the quote can't be read.
    BUY limit = (fresh IEX last trade, else IEX ask) * (1 + limit_slippage_pct/100);
    the spread is judged on the delayed consolidated quote (see below). SELL
    limit = bid * (1 - limit_slippage_pct/100).
    """
    cfg = load_risk_limits().get("execution", {}) or {}
    is_buy = side.upper() == "BUY"
    if cfg.get("order_type", "limit") != "limit":
        return None, None
    if not is_buy and not cfg.get("limit_orders_for_sells", False):
        return None, None

    try:
        from trading_agent.data.alpaca_client import get_latest_quote

        quote = get_latest_quote(symbol)
        bid = float(quote.get("bid_price") or 0.0)
        ask = float(quote.get("ask_price") or 0.0)
    except Exception as exc:
        return f"Cannot price a limit order for {symbol} ({exc}) — refusing to proceed blind.", None

    slip = float(cfg.get("limit_slippage_pct", 1.0)) / 100
    if is_buy:
        # The spread is judged on the consolidated (SIP) quote, 15 minutes delayed,
        # not IEX's real-time book: on 2026-10-22 IEX showed AMD at an 8.4% spread
        # and TXN at 11.8% while the market's were 0.03% and 1.0%, and both BUYs
        # were refused. A stock's normal spread doesn't change in 15 minutes, and a
        # genuinely thin name is still thin there. execution.spread_quote_feed: iex
        # reverts; an unreadable delayed quote falls back to IEX.
        s_bid, s_ask, feed = bid, ask, "IEX"
        if cfg.get("spread_quote_feed", "delayed_sip") == "delayed_sip":
            try:
                from trading_agent.data.alpaca_client import get_delayed_quote

                dq = get_delayed_quote(symbol)
                d_bid, d_ask = float(dq.get("bid_price") or 0.0), float(dq.get("ask_price") or 0.0)
                if d_bid > 0 and d_ask > 0:
                    s_bid, s_ask, feed = d_bid, d_ask, "consolidated, 15-min delayed"
            except Exception:  # noqa: BLE001 - fall back to the IEX quote
                pass
        if s_bid <= 0 or s_ask <= 0:
            return f"{symbol} has a one-sided quote (bid {s_bid}, ask {s_ask}) — refusing to buy against it.", None
        max_spread = float(cfg.get("max_spread_pct", 5.0) or 0)
        spread_pct = (s_ask - s_bid) / ((s_ask + s_bid) / 2) * 100
        if max_spread and spread_pct > max_spread:
            return (
                f"{symbol} bid/ask spread is {spread_pct:.1f}% (bid {s_bid}, ask {s_ask}, {feed} quote), "
                f"over the {max_spread}% cap — too thin to buy safely.",
                None,
            )
        # The limit is set off the latest IEX trade when it is fresh (a price
        # someone actually paid), else the IEX ask as before, else the delayed
        # consolidated ask. It is a cap: the order fills at the best price
        # available up to it.
        base = ask or (s_ask if feed != "IEX" else 0.0)
        try:
            from trading_agent.data.alpaca_client import get_live_price

            live, source = get_live_price(symbol)
            if live and source == "live_trade":
                base = live
        except Exception:  # noqa: BLE001
            pass
        if base <= 0:
            return f"{symbol} has no usable price to set a limit — refusing to buy.", None
        price = base * (1 + slip)
    else:
        if bid <= 0:
            return f"{symbol} has no bid — cannot price a sell limit.", None
        price = bid * (1 - slip)
    return None, round(price, 2 if price >= 1 else 4)


def instrument_reason(symbol: str, side: str, price: float | None = None) -> str | None:
    """Breach reason for a BUY of a blank-check unit or a warrant/right
    (scoring/instruments.py). Warrants and rights are option-like and are not
    bought (`blank_check.block_warrants_and_rights`); a unit priced more than
    `blank_check.max_premium_to_trust_pct` over its trust value is priced on a
    deal that may not happen. SELLs are never blocked: they only reduce what
    is held. `price` is the order's limit price or the scoring reference
    price; absent, the live midpoint is read, and an unreadable one refuses
    (fails closed)."""
    if side.upper() != "BUY":
        return None
    from trading_agent.scoring.instruments import (
        BLANK_CHECK_UNIT,
        WARRANT_OR_RIGHT,
        blank_check_cfg,
        instrument_class,
        trust_premium_pct,
    )

    kind = instrument_class(symbol)
    cfg = blank_check_cfg()
    if kind == WARRANT_OR_RIGHT and cfg["block_warrants_and_rights"]:
        return f"{symbol} is a warrant/right — option-like, and this project does not buy those."
    if kind == BLANK_CHECK_UNIT:
        try:
            px = price or _mid_price(symbol)
        except Exception as exc:
            return f"Cannot verify {symbol}'s price against its trust value ({exc}) — refusing to proceed blind."
        premium = trust_premium_pct(px, cfg)
        if premium > cfg["max_premium_to_trust_pct"]:
            return (
                f"{symbol} is a blank-check unit at ${px:.2f}, {premium:.0f}% over its "
                f"${cfg['trust_value']:.2f} trust value (cap {cfg['max_premium_to_trust_pct']:.0f}%) — "
                "priced on a deal that may not happen."
            )
    return None


def position_size_reason(
    symbol: str, side: str, qty: float, price: float | None = None
) -> str | None:
    """Breach reason when a BUY would push the position past the per-position cap.

    Counts any existing position in the same symbol, so repeated partial buys
    cannot stack past the cap one approval at a time. Short-sale exposure is
    guarded separately by short_sale_reason() — a SELL never reaches this cap
    check at all.

    `price` is the order's limit price when it has one: that is the worst
    case the fill can cost, so the cap is checked against it rather than the
    quote.
    """
    if side.upper() != "BUY":
        return None

    cap = load_risk_limits()["position"]["max_position_pct_of_portfolio"]
    from trading_agent.scoring.instruments import OPERATING, blank_check_cfg, instrument_class

    if is_core(symbol):  # the index holding has its own, higher cap (core.max_position_pct_of_portfolio)
        cap = core_cfg().get("max_position_pct_of_portfolio", cap)
    elif satellite_etf_symbol() == symbol.upper():  # so does the satellite ETF (core.satellite.etf)
        cap = (satellite_cfg().get("etf") or {}).get("max_position_pct_of_portfolio", cap)
    elif instrument_class(symbol) != OPERATING:  # units/warrants get their own, lower cap
        cap = min(cap, blank_check_cfg()["max_position_pct_of_portfolio"])
    try:
        equity = float(_account()["equity"])
        price = price or _reference_price(symbol)
        existing = _existing_position_value(symbol)
    except Exception as exc:
        return f"Cannot verify the {cap}% per-position cap ({exc}) — refusing to proceed blind."

    if equity <= 0:
        return f"Cannot verify the {cap}% per-position cap: account equity is {equity}."

    projected = existing + qty * price
    pct = projected / equity * 100
    if pct > cap:
        return (
            f"{symbol} would reach {pct:.2f}% of the {equity:,.2f} portfolio "
            f"({projected:,.2f} incl. {existing:,.2f} already held), over the {cap}% cap."
        )
    return None


def core_cfg() -> dict[str, Any]:
    """risk_limits.yaml -> core, or {} when the core holding is off."""
    cfg = load_risk_limits().get("core") or {}
    return cfg if cfg.get("enabled") and cfg.get("symbol") else {}


def core_symbol() -> str | None:
    """The core index holding's symbol (upper-case), or None when it is off."""
    cfg = core_cfg()
    return str(cfg["symbol"]).upper() if cfg else None


def is_core(symbol: str) -> bool:
    return core_symbol() == symbol.upper()


# How the non-core slice is run (risk_limits.yaml -> core.satellite.mode):
#   etf      - one diversified ETF (MTUM) at a fixed share; the agent buys no stocks.
#   momentum - the agent's own monthly 12-1 momentum picks from the liquid universe,
#              with research, earnings and entry-quality vetoes and broker-side stops.
#   signals  - the original behaviour: the scored recommendations, bought by auto-apply.
# No satellite block means "signals". Both etf and momentum are run by
# execute/allocation.py at core.checkpoint, never by auto-apply.
SATELLITE_MODES = ("etf", "momentum", "signals")


def satellite_cfg() -> dict[str, Any]:
    """core.satellite, or {} when the core is off or no satellite is configured."""
    return dict(core_cfg().get("satellite") or {})


def allocation_mode() -> str:
    mode = str(satellite_cfg().get("mode") or "signals").lower()
    if mode not in SATELLITE_MODES:
        raise ValueError(f"core.satellite.mode must be one of {SATELLITE_MODES}, not {mode!r}")
    return mode


def satellite_etf_symbol() -> str | None:
    etf = satellite_cfg().get("etf") or {}
    return str(etf["symbol"]).upper() if allocation_mode() == "etf" and etf.get("symbol") else None


def is_allocation_fund(symbol: str) -> bool:
    """The core index fund or the satellite ETF: diversified funds the allocation
    holds on purpose, never scored, never a sector bet, with their own caps."""
    return is_core(symbol) or satellite_etf_symbol() == symbol.upper()


def allocation_buy_reason(rec: dict[str, Any]) -> str | None:
    """While the satellite is an ETF or the momentum picks, every BUY comes from
    execute/allocation.py (its recommendations carry `allocation: True`). A BUY
    from the scored recommendations, auto or by hand, is refused: in etf mode the
    account holds no individual stocks by design, and in momentum mode the picks
    are chosen by rank, not by the confidence score. `core.satellite.mode:
    signals` restores scored BUYs."""
    if str(rec.get("action", "")).upper() != "BUY" or rec.get("allocation") or rec.get("core"):
        return None
    mode = allocation_mode()
    if mode == "signals" or is_allocation_fund(str(rec.get("ticker", ""))):
        return None
    return (
        f"New BUYs of individual stocks come only from the allocation (risk_limits.yaml -> "
        f"core.satellite.mode: {mode}); a scored recommendation is not bought. "
        "Set the mode to `signals` to buy on the score again."
    )


def earnings_blackout_reason(symbol: str, side: str, on: str | None = None) -> str | None:
    """Refuse a BUY within execution.earnings_blackout.days_before trading days
    before, or days_after trading days after, an earnings report. 6 of the 7
    stop-outs from 10-16 to 11-18 were bought within days of one (PLTR and XOM
    held through it; CVX, PFE, MSFT and LLY bought just after).

    BUY only. Funds have no earnings report. An unknown date does not block: the
    dates come from Yahoo (data/market_data.get_earnings_dates), best effort like
    the sector label, and a Yahoo outage must not stop every BUY."""
    cfg = load_risk_limits().get("execution", {}).get("earnings_blackout") or {}
    if side.upper() != "BUY" or not cfg.get("enabled") or is_allocation_fund(symbol):
        return None
    import numpy as np

    from trading_agent.data.market_data import get_earnings_dates

    dates = get_earnings_dates(symbol)
    if not dates:
        return None
    day = on or today()
    before, after = int(cfg.get("days_before", 5)), int(cfg.get("days_after", 2))
    for report in dates:
        gap = int(np.busday_count(day, report)) if report >= day else -int(np.busday_count(report, day))
        if -after <= gap <= before:
            when = "today" if gap == 0 else (f"in {gap} trading day(s)" if gap > 0 else f"{-gap} trading day(s) ago")
            return (
                f"{symbol} reports earnings on {report} ({when}); no new BUY from {before} trading days "
                f"before to {after} after a report (risk_limits.yaml -> execution.earnings_blackout)."
            )
    return None


CHECKPOINT_CLOCK_ET = {"pre_open": (8, 45), "market_open": (9, 40), "midday": (12, 30), "pre_close": (15, 45)}


def market_session_reason(checkpoint: str, now: Any = None) -> str | None:
    """Why `checkpoint` should not run now: the market is closed today (a weekend
    or holiday; all four checkpoints ran on Thanksgiving 2026-11-26), or it closed
    early and this checkpoint comes after the close (15:45 pre_close on a 13:00
    half-day, as on 11-27 and 12-24).

    Fails OPEN when the calendar can't be read: a holiday run only produces orders
    the market rejects, while a wrongly skipped day misses the stop-loss checks.
    `execution.skip_closed_sessions: false` turns the check off."""
    if not load_risk_limits().get("execution", {}).get("skip_closed_sessions", True):
        return None
    from datetime import datetime
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    now = now or datetime.now(et)
    day = now.strftime("%Y-%m-%d")
    try:
        from trading_agent.data.alpaca_client import get_trading_session

        session = get_trading_session(day)
    except Exception as exc:  # noqa: BLE001
        print(f"Could not read the market calendar ({exc}); running {checkpoint} anyway.")
        return None
    if session is None:
        return f"The market is closed today ({day}), so the {checkpoint} checkpoint does not run."
    _, close = session
    if checkpoint != "pre_open" and now >= close:
        return (
            f"The market closed early today at {close.astimezone(et):%H:%M} ET, before the {checkpoint} "
            "checkpoint, so it does not run."
        )
    return None


def buy_checkpoint_reason(rec: dict[str, Any]) -> str | None:
    """Refuse a NEW BUY at a checkpoint listed in
    execution.no_new_buys_at_checkpoints (pre_open): every BUY measured from
    there lost (0 of 6 right, -20% on average, 2026-10-12 review) because it is
    priced off a thin pre-market quote and fills at the open. BUY only; a rec
    with no checkpoint is not refused."""
    if str(rec.get("action", "")).upper() != "BUY":
        return None
    blocked = load_risk_limits().get("execution", {}).get("no_new_buys_at_checkpoints") or []
    checkpoint = rec.get("checkpoint")
    if checkpoint and checkpoint in blocked:
        return (
            f"New BUYs are not placed at the {checkpoint} checkpoint "
            "(risk_limits.yaml -> execution.no_new_buys_at_checkpoints): its prices come from a thin "
            "pre-market quote and the order fills at the open."
        )
    return None


def satellite_exposure_reason(symbol: str, side: str, qty: float, price: float | None = None) -> str | None:
    """Refuse a BUY that would take everything that is not the core holding past
    core.satellite_max_pct_of_portfolio. Fails closed on unreadable account data.
    The core symbol itself is exempt (it has its own cap in position_size_reason())."""
    cfg = core_cfg()
    if side.upper() != "BUY" or not cfg or is_core(symbol):
        return None
    cap = cfg.get("satellite_max_pct_of_portfolio")
    if not cap:
        return None
    core = core_symbol()
    try:
        equity = float(_account()["equity"])
        price = price or _reference_price(symbol)
        satellite = sum(
            abs(float(p.get("market_value") or 0.0))
            for p in _positions()
            if str(p.get("symbol", "")).upper() != core
        )
    except Exception as exc:
        return f"Cannot verify the {cap}% satellite cap ({exc}) — refusing to proceed blind."
    if equity <= 0:
        return f"Cannot verify the {cap}% satellite cap: account equity is {equity}."
    projected = satellite + qty * price
    pct = projected / equity * 100
    if pct > cap:
        return (
            f"Buying {symbol} would take the active (non-{core}) positions to {pct:.1f}% of the "
            f"{equity:,.2f} portfolio ({projected:,.2f}), over the {cap}% satellite cap "
            "(risk_limits.yaml -> core.satellite_max_pct_of_portfolio)."
        )
    return None


def reentry_cooldown_reason(
    symbol: str, side: str, price: float | None = None, today: "date | None" = None
) -> str | None:
    """Refuse a BUY of a ticker sold within the last `execution.reentry_cooldown_days`
    trading days (3), unless its price is now below that sale's fill price
    (`reentry_below_exit_allowed`, default true). Per user instruction 2026-10-30:
    AMD was sold on a take-profit at $559.11 on 10-27, rebought the same afternoon at
    $562.96 and again on 10-29 at $568.85, and was $527 that evening. The same
    signal that had just been cashed in bought the position straight back, higher.
    BUY only. Reads Alpaca's fills; fails closed if they can't be read. 0 turns it off.
    Weekdays are counted as trading days (holidays are not excluded)."""
    if side.upper() != "BUY":
        return None
    cfg = load_risk_limits().get("execution", {}) or {}
    days = int(cfg.get("reentry_cooldown_days", 0) or 0)
    if days <= 0:
        return None
    import numpy as np
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    try:
        from trading_agent.data.alpaca_client import get_filled_orders

        since = datetime.now(timezone.utc) - timedelta(days=days * 2 + 7)
        sells = [
            o for o in get_filled_orders(since=since)
            if str(o.get("symbol", "")).upper() == symbol.upper() and "sell" in str(o.get("side", "")).lower()
        ]
    except Exception as exc:
        return f"Cannot verify {symbol}'s recent exits for the re-entry cooldown ({exc}) — refusing to proceed blind."
    if not sells:
        return None
    last = sells[-1]
    exit_price = float(last.get("filled_avg_price") or 0.0)
    sold_on = datetime.fromisoformat(str(last["filled_at"]).replace("Z", "+00:00")).astimezone(et).date()
    today = today or datetime.now(et).date()
    elapsed = int(np.busday_count(sold_on, today))
    if elapsed > days:
        return None
    if cfg.get("reentry_below_exit_allowed", True) and exit_price > 0:
        try:
            current = price or _mid_price(symbol)
        except Exception as exc:
            return f"Cannot price {symbol} for the re-entry cooldown ({exc}) — refusing to proceed blind."
        if current < exit_price:
            return None
    return (
        f"{symbol} was sold on {sold_on} at ${exit_price:,.2f}, {elapsed} trading day(s) ago; no BUY "
        f"for {days} trading days after an exit unless the price is back below the exit "
        "(risk_limits.yaml -> execution.reentry_cooldown_days)."
    )


def exits_exempt_from_trade_cap() -> bool:
    """portfolio.exits_exempt_from_daily_trade_cap: SELLs neither count against
    nor are refused by the daily order caps (they only ever reduce a long)."""
    return bool(load_risk_limits().get("portfolio", {}).get("exits_exempt_from_daily_trade_cap", False))


def halt_allows_exits() -> bool:
    """portfolio.halt_allows_exits: past the daily-loss cap a SELL may still go
    out and held positions are still scored; nothing new is bought."""
    return bool(load_risk_limits().get("portfolio", {}).get("halt_allows_exits", False))


def is_exit_order(record: dict[str, Any]) -> bool:
    """True for a record in orders_submitted.json that was a SELL. Reads the
    recommendation's action, then the order's side; a record with neither is
    treated as an entry (it counts), the conservative reading."""
    action = (record.get("recommendation") or {}).get("action")
    if action:
        return str(action).upper() == "SELL"
    side = (record.get("order") or {}).get("side")
    return side is not None and "sell" in str(side).lower()


def _todays_trade_count(entries_only: bool = False) -> int:
    path = TRADES_DIR / today() / "orders_submitted.json"
    records = load_json_list(path)
    if entries_only:
        records = [r for r in records if not is_exit_order(r)]
    return len(records)


def daily_trade_count_reason(side: str | None = None) -> str | None:
    """Breach reason once today's total submitted orders — every source, BUY
    and SELL alike — reach portfolio.max_daily_trades.

    With portfolio.exits_exempt_from_daily_trade_cap on, a SELL (`side`) is never
    refused by this cap and SELLs are not counted toward it: the cap limits new
    risk, and on 2026-10-06/07/08 it held stop-loss exits back a day at a time.

    Distinct from execute.auto_pilot's own `auto_apply.max_trades_per_day`:
    that one paces how many of *auto-apply's own* trades happen today and
    never sees a human's; this is a hard ceiling on the day's order count
    regardless of source, enforced at the same execution boundary as every
    other guardrail (execute.order_manager.submit_approved_order()), so 5
    auto-applied trades plus several more a human approves can't quietly add
    up past the real limit either.

    Counts data/trades/<today>/orders_submitted.json — the same file every
    order is already appended to on submission, so there's no separate
    counter to keep in sync or reset at day boundary; it resets naturally
    because the path is date-partitioned.

    No config key defaults this away silently: a missing/zero
    max_daily_trades is "no cap configured" (None), not always-refuse — same
    convention as position_count_reason().
    """
    cap = load_risk_limits().get("portfolio", {}).get("max_daily_trades")
    if not cap:
        return None

    exempt = exits_exempt_from_trade_cap()
    if exempt and side is not None and side.upper() == "SELL":
        return None

    try:
        count = _todays_trade_count(entries_only=exempt)
    except Exception as exc:
        return f"Cannot verify the {cap}-trade daily cap ({exc}) — refusing to proceed blind."

    if count >= cap:
        return (
            f"Daily trade cap reached: {count} of {cap} orders already submitted today "
            "(counts every source — human and auto-applied alike)."
        )
    return None


def position_count_reason(symbol: str, side: str) -> str | None:
    """Breach reason when a BUY would open a brand-new position past
    position.max_concurrent_positions.

    position_size_reason() bounds any ONE position to 5% of the portfolio,
    but nothing else bounded how many different positions could each sit near
    that cap at once — 10 positions at ~5% each is already half the account,
    20 is all of it, with every individual buy still passing the per-position
    check. This is the aggregate-exposure check that was missing: it counts
    distinct symbols currently held and refuses a BUY that would open a new
    one past the configured cap. Adding to a symbol already held doesn't
    increase that count, so it isn't refused here — position_size_reason()
    is what bounds that case.

    No config key defaults this away silently: a missing/zero
    max_concurrent_positions is treated as "no cap configured" (None) rather
    than always-refuse, matching how the rest of this file only enforces caps
    that are actually set.
    """
    if side.upper() != "BUY":
        return None

    cap = load_risk_limits()["position"].get("max_concurrent_positions")
    if not cap:
        return None

    try:
        held_symbols = {str(p.get("symbol", "")).upper() for p in _positions()}
    except Exception as exc:
        return (
            f"Cannot verify the {cap}-position concurrent-positions cap ({exc}) — "
            "refusing to proceed blind."
        )

    if symbol.upper() in held_symbols:
        return None

    if len(held_symbols) >= cap:
        return (
            f"Opening {symbol} would exceed the {cap}-position concurrent-positions cap "
            f"(already holding {len(held_symbols)}: {', '.join(sorted(held_symbols)) or 'none'})."
        )
    return None


def stale_recommendation_reason(rec: dict[str, Any]) -> str | None:
    """Breach reason when the market has moved since a recommendation was
    scored, checked right before every order submission (auto or human) —
    the only point where it's guaranteed the order is actually about to go
    out. A recommendation can sit for up to
    operational.approval_expiry_hours waiting on a human decision, and even
    auto-apply's own scoring-to-submission gap isn't instantaneous; the
    market doesn't wait with it either way.

    Two independent checks, either one refuses; both fail closed (an
    unreadable quote/bars looks like a breach, not a pass):

    1. **Price drift** — current quote vs. `rec["reference_price"]` (the
       price technical_score() was actually computed from — see
       recommendation_engine.score_candidate()). Refused past
       `execution.max_price_drift_pct`. Skipped (not failed) when the
       recommendation itself has no reference_price — an older record from
       before this field existed, or an ad hoc one from agents/tools.py —
       since there's nothing to compare against.
    2. **Direction re-check** (`execution.reverify_technical`, default
       true) — recomputes technical_score() from fresh bars right now, and
       refuses if the direction it implies (BUY when >= 0.5, else SELL) no
       longer agrees with the recommendation's own `action`. Skipped when
       there still isn't enough bar history to compute one (same
       MIN_BARS_FOR_TECHNICAL threshold used everywhere else).

    Only applies to BUY/SELL — a HOLD never reaches order submission at all.

    Exits are exempt (`execution.exempt_exits_from_stale_check`, default
    true): a SELL here can only reduce an existing long
    (short_sale_reason()), so selling late still lowers risk, and refusing
    it only keeps the loss open. In the week to 2026-10-02, 34 SELLs of the
    account's worst losers were refused this way, every checkpoint. The
    technical re-check also mis-fired on stop-loss SELLs: it recomputes
    technical alone and ignores the sell_pressure that made them SELLs.
    false is the one-line revert.

    The price comparison uses the bid/ask midpoint, not the ask: on thin
    names the ask alone can sit 10-50% above the bid, which read as "the
    price moved" when nothing had.
    """
    action = rec.get("action")
    if action not in ("BUY", "SELL"):
        return None

    symbol = rec["ticker"]
    cfg = load_risk_limits().get("execution", {})
    if action == "SELL" and cfg.get("exempt_exits_from_stale_check", True):
        return None
    max_drift_pct = cfg.get("max_price_drift_pct")
    reference_price = rec.get("reference_price")

    if max_drift_pct and reference_price:
        try:
            current_price = _mid_price(symbol)
        except Exception as exc:
            return f"Cannot verify {symbol}'s current price before submission ({exc}) — refusing to proceed blind."

        drift_pct = abs(current_price - reference_price) / reference_price * 100
        if drift_pct > max_drift_pct:
            return (
                f"{symbol}'s price has moved {drift_pct:.2f}% since this recommendation was scored "
                f"({reference_price:.2f} -> {current_price:.2f}), past the {max_drift_pct}% drift limit — "
                "re-run the checkpoint for a fresh recommendation before approving/executing."
            )

    # Allocation orders (the core, the satellite ETF, the momentum picks) are bought
    # to a target or on rank, not on the technical signal, so it isn't re-checked.
    allocation_order = (rec.get("core") and is_core(symbol)) or rec.get("allocation")
    if cfg.get("reverify_technical", True) and not allocation_order:
        try:
            import pandas as pd

            from trading_agent.data.alpaca_client import get_recent_bars
            from trading_agent.scoring.recommendation_engine import MIN_BARS_FOR_TECHNICAL, technical_score

            bars = pd.DataFrame(get_recent_bars(symbol))
        except Exception as exc:
            return f"Cannot re-verify {symbol}'s technical signal before submission ({exc}) — refusing to proceed blind."

        if len(bars) >= MIN_BARS_FOR_TECHNICAL:
            fresh_action = "BUY" if technical_score(bars) >= 0.5 else "SELL"
            if fresh_action != action:
                return (
                    f"{symbol}'s technical signal has flipped since this recommendation was scored "
                    f"({action} then, {fresh_action} now) — re-run the checkpoint for a fresh read "
                    "before approving/executing."
                )

    return None


UNCLASSIFIED_SECTOR = "Unclassified"


def _sector_bucket(symbol: str) -> str:
    """get_sector(), normalized so every symbol lands in *some* bucket.

    A `None` classification (routine for ETFs like SPY, warrants like
    `GRMLW`/`DAICW`, sometimes newer/foreign listings, or any yfinance lookup
    failure) used to exempt a symbol from sector_concentration_reason()
    entirely. That left a real hole: several individually-unclassified
    symbols could collectively grow past the cap while each one, checked on
    its own, reported "unknown, skip" — confirmed live on 2026-09-29, where
    three unclassified warrants (`DAICW`/`GRMLW`/`ABLVW`) together already
    made up over 8% of the portfolio with no guardrail watching that total.
    Bucketing every unclassified symbol into one `Unclassified` sector closes
    that hole; it's an approximation (an S&P 500 ETF and a SPAC warrant have
    nothing in common risk-wise, but both land here), not a precise
    classification, but it's strictly more protective than exempting them
    outright, and it's what "no domain over cap%" actually requires.
    """
    from trading_agent.data.market_data import get_sector

    return get_sector(symbol) or UNCLASSIFIED_SECTOR


def sector_concentration_reason(symbol: str, side: str, qty: float) -> str | None:
    """Breach reason when a BUY would push one sector's share of the
    portfolio past portfolio.max_sector_concentration_pct — a config key
    declared from the start but never enforced anywhere: the 5% per-position
    cap and the max-concurrent-positions cap each bound one axis (how big
    ONE position gets, how many distinct ones you hold) but neither bounds
    how concentrated those positions are by sector. Ten different tech
    names could each individually pass both those checks while the account
    is entirely one sector's risk.

    Sector comes from data/market_data.py's get_sector() — yfinance's own
    classification, free and keyless, no new vendor (CLAUDE.md §7.1) — via
    _sector_bucket() above, which folds every unclassified symbol into one
    synthetic "Unclassified" bucket rather than exempting it, so that bucket
    is capped like any other sector too. Account-state reads (equity,
    positions, quote) still fail closed exactly as everywhere else in this
    file — only the sector *label* is a best-effort/approximate one, never
    the account data the cap is measured against.
    """
    if side.upper() != "BUY":
        return None
    if is_allocation_fund(symbol):  # a diversified fund is not a sector bet
        return None

    cap = load_risk_limits().get("portfolio", {}).get("max_sector_concentration_pct")
    if not cap:
        return None

    sector = _sector_bucket(symbol)

    try:
        equity = float(_account()["equity"])
        price = _reference_price(symbol)
        positions = _positions()
    except Exception as exc:
        return f"Cannot verify the {cap}% sector concentration cap ({exc}) — refusing to proceed blind."

    if equity <= 0:
        return f"Cannot verify the {cap}% sector concentration cap: account equity is {equity}."

    # The core index holding is not a sector bet, so its value is left out of every
    # sector's total, not only exempt from its own check: at 34% of the account SPY
    # (no sector, so "Unclassified") alone filled that bucket past the 30% cap, and
    # every unclassified name was refused (CVX, V, AAPL, week to 2026-10-29).
    other_sector_value = sum(
        abs(float(p.get("market_value") or 0.0))
        for p in positions
        if str(p.get("symbol", "")).upper() != symbol.upper()
        and not is_allocation_fund(str(p.get("symbol", "")))
        and _sector_bucket(str(p.get("symbol", ""))) == sector
    )
    projected = other_sector_value + _existing_position_value(symbol) + qty * price
    pct = projected / equity * 100
    if pct > cap:
        return (
            f"{symbol} ({sector}) would push that sector to {pct:.2f}% of the {equity:,.2f} "
            f"portfolio, over the {cap}% cap."
        )
    return None


def _existing_position_value(symbol: str) -> float:
    for position in _positions():
        if str(position.get("symbol", "")).upper() == symbol.upper():
            return abs(float(position.get("market_value") or 0.0))
    return 0.0


def _existing_position_qty(symbol: str) -> float:
    for position in _positions():
        if str(position.get("symbol", "")).upper() == symbol.upper():
            return float(position.get("qty") or 0.0)
    return 0.0
