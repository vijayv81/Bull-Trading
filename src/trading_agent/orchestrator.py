"""Ties research -> data -> scoring -> notification into one checkpoint run
(plan §2). Each checkpoint is a fresh, self-contained run — state comes from
the file layer (plan §1.2 design principle #1), never from conversation or
session memory. This is what routines/ schedules via `/schedule`; see
routines/trading_checkpoints.md.

By default this module never executes a trade — it stops at notify(), and
approval/execution are separate, deliberately later steps (see
notify.approval_gateway and execute.order_manager, and `trading-agent
approvals` / `execute`). The one exception is execute.auto_pilot.auto_apply(),
gated behind config/risk_limits.yaml -> operational.auto_apply.enabled
(default off in spirit — see CLAUDE.md's "Auto-apply" section) — flipping
that back to false is a one-line revert to the description above being
unconditionally true again.
"""

from __future__ import annotations

from collections import Counter

from typing import Any

import pandas as pd

from trading_agent.config import load_agent_config, load_risk_limits, load_watchlist
from trading_agent.data.alpaca_client import (
    get_market_movers,
    get_market_return_pct,
    get_live_price,
    get_mid_price,
    get_positions,
    get_recent_bars,
)
from trading_agent.execute.auto_pilot import auto_apply
from trading_agent.execute.allocation import rebalance as allocation_rebalance
from trading_agent.execute.protective_stops import sync_stops
from trading_agent.guardrails import (
    allocation_buy_reason,
    allocation_mode,
    earnings_blackout_reason,
    is_allocation_fund,
    market_session_reason,
    RoutineHalted,
    buy_checkpoint_reason,
    core_symbol,
    daily_loss_reason,
    halt_allows_exits,
    is_option_symbol,
    reentry_cooldown_reason,
)
from trading_agent.notify.approval_gateway import (
    notify_checkpoint_halted,
    notify_digest,
    notify_research_degraded,
    notify_research_outage,
    save_recommendation,
)
from trading_agent.research.perplexity_client import perplexity_enabled, research_ticker
from trading_agent.run_log import record_run
from trading_agent.scoring.recommendation_engine import (
    MIN_BARS_FOR_TECHNICAL,
    TREND_FETCH_CALENDAR_DAYS,
    long_term_trend,
    score_candidate,
    technical_score,
)
from trading_agent.data.market_data import get_fundamentals
from trading_agent.guardrails import instrument_reason
from trading_agent.scoring.candidates import select_liquid_candidates, sourcing_cfg
from trading_agent.scoring.entry_quality import assess_entry
from trading_agent.scoring.fundamentals import fundamental_score
from trading_agent.scoring.instruments import OPERATING, blank_check_cfg, blank_check_score, instrument_class
from trading_agent.scoring.timing import timing_check
from trading_agent.scoring.text_signals import catalyst_score, sentiment_score

VALID_CHECKPOINTS = {"pre_open", "market_open", "midday", "pre_close"}

# Below this many actionable (BUY/SELL) candidates, an identical confidence
# across all of them is as likely to be coincidence as a data-quality failure
# — the check below only fires once there's enough of a sample to be sure a
# flat score isn't real.
FLAT_CONFIDENCE_MIN_CANDIDATES = 3


def _flat_confidence_alert(results: list[dict[str, Any]]) -> str | None:
    """Detect a degenerate run: every actionable candidate scoring the exact
    same confidence is never a real signal — sentiment/technical/catalyst
    inputs vary per ticker by construction, so identical confidence across
    several of them means an upstream input silently went constant (e.g. bars
    or research data), not that every ticker is equally attractive. Reported
    rather than trusted: notify_digest() surfaces it and run_checkpoint()
    skips auto_apply for the checkpoint when this fires.
    """
    actionable = [r for r in results if r.get("action") in ("BUY", "SELL")]
    if len(actionable) < FLAT_CONFIDENCE_MIN_CANDIDATES:
        return None
    confidences = {r["confidence"] for r in actionable}
    if len(confidences) > 1:
        return None
    return (
        f"All {len(actionable)} actionable recommendations this checkpoint scored an "
        f"identical confidence ({actionable[0]['confidence']}) — that is not a real signal, "
        f"it means a scoring input (sentiment/technical/catalyst) silently went constant "
        f"for every ticker. Auto-apply was skipped for this checkpoint; treat every "
        f"recommendation below as unverified until the cause is found."
    )


def _above_min_price(movers: list[dict[str, Any]], min_price: float | None) -> list[dict[str, Any]]:
    """Mover entries at or above `min_price`, preserving order (Alpaca
    already returns gainers/losers ranked by % move, and run_checkpoint()
    takes the top 10 of whatever this returns). `min_price` unset/zero
    means no floor — same unset-means-uncapped convention as every
    guardrail cap in this project. A mover with no price at all (shouldn't
    happen from Alpaca's screener, but data is data) is excluded rather
    than assumed to pass, the same conservative default as every other
    "can't verify" case here — this is candidate *sourcing*, not an order
    guardrail, so there's no fail-closed/fail-open distinction to get
    wrong either way: skipping one just means fewer candidates researched.
    """
    if not min_price:
        return movers
    return [m for m in movers if (m.get("price") or 0) >= min_price]


def _held_position_pnl_pct() -> dict[str, float] | None:
    """Every current Alpaca position's unrealized return, as a percent
    (Alpaca's own `unrealized_plpc` is a fraction, e.g. 0.05 = +5%). Used
    both to force continuous monitoring of anything already held (see
    run_checkpoint() below) and to feed score_candidate()'s stop-loss/
    take-profit bias. Best-effort: an unreadable account returns None
    rather than blocking the checkpoint — the existing watchlist/movers
    research still runs either way, this only means a held position drops
    out of monitoring for this one run, same as any other best-effort Alpaca
    read in this module (get_market_movers()). None, not {}, so callers can
    tell "holds nothing" from "couldn't tell": score_candidate() only turns a
    bearish call into HOLD for a ticker *known* not to be held.
    """
    try:
        return {
            p["symbol"]: round(float(p.get("unrealized_plpc") or 0.0) * 100, 2)
            for p in get_positions()
            if p.get("symbol")
        }
    except Exception as exc:  # noqa: BLE001 - one bad read must not block the checkpoint
        print(f"Could not read current positions for continuous monitoring: {exc}")
        return None


def _scoring_reference_price(ticker: str, bars: pd.DataFrame, have_bars: bool) -> tuple[float | None, str | None]:
    """(price, source): the latest IEX trade when it is fresh ("live_trade"),
    else the IEX bid/ask midpoint ("live_mid"), else the last daily close, else
    (None, None) — in which case the stale check skips its price comparison,
    same as for any record without one. The stale check compares against the
    same live price (guardrails._mid_price())."""
    try:
        live, source = get_live_price(ticker)
    except Exception:  # noqa: BLE001 - a missing quote just falls back
        live, source = None, None
    if live:
        return round(live, 6), source
    if have_bars:
        return float(bars["close"].iloc[-1]), "daily_close"
    return None, None


def _score_tickers(
    tickers: list[str],
    checkpoint: str,
    held_pnl: dict[str, float],
    market_return_pct: float | None,
    positions_known: bool = True,
    exits_only: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The research -> bars -> score body for one batch of tickers — shared
    by run_checkpoint()'s two passes (held positions, then watchlist/movers;
    see run_checkpoint() for why the split exists) so it isn't duplicated.

    `exits_only` is the daily-loss-halt pass: a BUY is reported HOLD
    (`halted_no_new_buys`), only exits can come out of it.
    """
    results: list[dict[str, Any]] = []
    failed_tickers: list[dict[str, Any]] = []
    for ticker in tickers:
        try:
            research_unavailable = None
            try:
                research = research_ticker(ticker, checkpoint)
            except Exception as exc:
                # A position you hold is still scored when research fails, on its
                # price bars and P&L alone, so a stop-loss SELL can still fire
                # (position.monitor_held_without_research). 2026-10-16..20: Perplexity
                # 401 and Yahoo rate-limited, nothing was scored for days and the
                # stop-losses on MGLD/TSLA were not being checked. Never a BUY.
                if ticker not in held_pnl or not load_risk_limits().get("position", {}).get(
                    "monitor_held_without_research", True
                ):
                    raise
                research_unavailable = str(exc)[:200]
                research = {"headline_summary": "", "sources": [], "research_source": "none"}

            # TREND_FETCH_CALENDAR_DAYS (~52 weeks) instead of just enough for
            # MIN_BARS_FOR_TECHNICAL's SMA window, so technical_score() and
            # long_term_trend() share one Alpaca bars fetch per ticker rather
            # than needing two.
            bars = pd.DataFrame(get_recent_bars(ticker, lookback_days=TREND_FETCH_CALENDAR_DAYS))
            # Fewer bars than the SMA window means technical_score() would only
            # ever return its neutral 0.5 fallback — that's not a real reading,
            # so score_candidate() must exclude it (None) rather than treat a
            # placeholder as this ticker's actual technical signal.
            have_bars = len(bars) >= MIN_BARS_FOR_TECHNICAL
            tech = technical_score(bars) if have_bars else None
            # The price at scoring time, for guardrails.stale_recommendation_reason()
            # to compare against right before submission. A live bid/ask
            # midpoint, not the last daily close: the daily close is usually
            # yesterday's, so the check was measuring the overnight gap plus
            # the spread (often 10-50% on thin names) instead of the minutes
            # between scoring and submission — most of the week-to-2026-10-02's
            # 44 drift refusals read 10%+ by that measure. Falls back to the
            # daily close only when no quote is available.
            reference_price, reference_price_source = _scoring_reference_price(ticker, bars, have_bars)
            # None below MIN_BARS_FOR_TREND (its own, stricter bar count) —
            # long_term_trend() handles that itself, no extra guard needed here.
            trend = long_term_trend(bars)

            # Fundamentals: an operating company is scored from yfinance's
            # figures; a blank-check unit has none, so its price against the
            # trust value stands in; a warrant/right gets none (and is not
            # bought, below). Missing -> None, dropped from the blend.
            iclass = instrument_class(ticker)
            if iclass == OPERATING:
                try:
                    fundamental = fundamental_score(get_fundamentals(ticker))
                except Exception:  # noqa: BLE001 - a fundamentals outage must not skip the ticker
                    fundamental = None
            else:
                fundamental = blank_check_score(reference_price) if iclass == "blank_check_unit" else None

            headline_text = research.get("headline_summary") or ""
            rec = score_candidate(
                ticker=ticker,
                checkpoint=checkpoint,
                # Keyword-derived from what the research actually said, not
                # from whether the research call merely succeeded — see
                # scoring/text_signals.py. None (excluded, not faked) when
                # the text has no detectable sentiment/catalyst language.
                sentiment=sentiment_score(headline_text),
                technical=tech,
                fundamental=fundamental,  # None (excluded, not neutral) when there is nothing real to score
                catalyst=catalyst_score(headline_text),
                position_pnl_pct=held_pnl.get(ticker),
                reference_price=reference_price,
                long_term_trend_ctx=trend,
                market_return_pct=market_return_pct,
                held=(ticker in held_pnl) if positions_known else None,
            )
            rec["reference_price_source"] = reference_price_source
            rec["instrument_class"] = iclass
            if iclass != OPERATING:
                # Units/warrants: a BUY sizes under their own, lower cap and is never
                # proposed if the execution guardrail would refuse it anyway. A SELL is
                # NOT capped: on 2026-10-12 the 1% cap sold ALISU in three slivers
                # (29, 28 and 7 shares) across three checkpoints while it fell 65%.
                if rec["action"] == "BUY":
                    rec["suggested_size_pct_of_portfolio"] = min(
                        rec.get("suggested_size_pct_of_portfolio") or 0.0,
                        blank_check_cfg()["max_position_pct_of_portfolio"],
                    )
                blocked = instrument_reason(ticker, rec["action"], reference_price) if rec["action"] == "BUY" else None
                if blocked:
                    rec["action"] = "HOLD"
                    rec["blocked_instrument"] = blocked
            # Entry quality (scoring/entry_quality.py): the average daily range and
            # history length go on every recommendation for the audit trail and for
            # the order-time backstop. A BUY a stop-loss cannot protect (too cheap,
            # too wild, or a thin record below the higher confidence bar) becomes
            # HOLD; the rest are sized so a normal day's move costs a bounded share.
            quality = assess_entry(ticker, reference_price, bars, rec.get("confidence"))
            if quality:
                rec["avg_daily_range_pct"] = quality["avg_daily_range_pct"]
                rec["history_bars"] = quality["history_bars"]
                if rec["action"] == "BUY":
                    if quality["blocked"]:
                        rec["action"] = "HOLD"
                        rec["blocked_entry"] = quality["blocked"]
                    elif quality["max_size_pct"] is not None:
                        rec["suggested_size_pct_of_portfolio"] = min(
                            rec.get("suggested_size_pct_of_portfolio") or 0.0, quality["max_size_pct"]
                        )
            # No new BUYs at pre_open (execution.no_new_buys_at_checkpoints): 0 of 6
            # pre_open BUYs were right, -20% on average. Reported HOLD with the reason.
            if rec["action"] == "BUY":
                cp_block = buy_checkpoint_reason(rec)
                if cp_block:
                    rec["action"] = "HOLD"
                    rec["blocked_checkpoint"] = cp_block
            # Re-entry cooldown after an exit (guardrails.reentry_cooldown_reason()):
            # reported HOLD with the reason, so the digest doesn't headline a BUY the
            # order gate would refuse.
            if rec["action"] == "BUY":
                cooldown = reentry_cooldown_reason(ticker, "BUY", reference_price)
                if cooldown:
                    rec["action"] = "HOLD"
                    rec["blocked_reentry"] = cooldown
            # Earnings blackout (guardrails.earnings_blackout_reason()): 6 of 7 stop-outs
            # from 10-16 to 11-18 were bought within days of a report.
            if rec["action"] == "BUY":
                earnings = earnings_blackout_reason(ticker, "BUY")
                if earnings:
                    rec["action"] = "HOLD"
                    rec["blocked_earnings"] = earnings
            # While the satellite is an ETF or the momentum picks, a scored BUY is
            # never placed (guardrails.allocation_buy_reason()); said here, not hidden.
            if rec["action"] == "BUY":
                allocation_block = allocation_buy_reason(rec)
                if allocation_block:
                    rec["action"] = "HOLD"
                    rec["blocked_allocation"] = allocation_block
            if exits_only and rec["action"] == "BUY":
                rec["action"] = "HOLD"
                rec["halted_no_new_buys"] = True
            # Is now a good price, or would waiting do better? (scoring/timing.py)
            # Advisory on the rec; auto_apply() defers a "wait", a human can still override.
            rec["timing"] = timing_check(
                rec["action"],
                reference_price,
                bars,
                stop_loss_hit=(
                    rec.get("position_pnl_pct") is not None
                    and bool(rec.get("stop_loss_pct"))
                    and rec["position_pnl_pct"] <= -rec["stop_loss_pct"]
                ),
                cfg=load_risk_limits().get("execution", {}).get("timing_check"),
            )
            rec["rationale"] = (research.get("headline_summary") or "")[:280]
            rec["sources"] = research.get("sources", [])
            rec["research_source"] = research.get("research_source", "perplexity")
            if research.get("primary_error"):
                rec["research_primary_error"] = research["primary_error"]
            if research_unavailable:
                rec["research_unavailable"] = research_unavailable
                if rec["action"] == "BUY":
                    rec["action"] = "HOLD"
                    rec["blocked_research"] = "No research available; a BUY is never made without it."
                # A non-blank rationale, so the digest shows an exit made this way.
                rec["rationale"] = (
                    "Research unavailable; scored on price data and position P&L only "
                    "(exits only, no BUY)."
                )

            save_recommendation(rec)
            results.append(rec)
        except Exception as exc:  # noqa: BLE001 - one ticker's failure must not kill the checkpoint
            failed_tickers.append({"ticker": ticker, "error": str(exc)})
            print(f"SKIPPED {ticker}: research/scoring failed — {exc}")
    return results, failed_tickers


def run_checkpoint(checkpoint: str, extra_tickers: list[str] | None = None) -> list[dict[str, Any]]:
    """Run one checkpoint and record that it ran (run_log.record_run), whatever
    happened: the validation scorecard counts these to find a missed run."""
    if checkpoint not in VALID_CHECKPOINTS:
        raise ValueError(f"Unknown checkpoint {checkpoint!r} — expected one of {VALID_CHECKPOINTS}")

    # Holidays and half-days: all four checkpoints ran on Thanksgiving 2026-11-26
    # with the market closed, and pre_close (15:45) comes after a 13:00 early close.
    closed = market_session_reason(checkpoint)
    if closed:
        print(f"SKIPPED: {closed}")
        record_run(checkpoint, "skipped", reason=closed)
        return []

    summary: dict[str, Any] = {}
    try:
        results = _run_open_checkpoint(checkpoint, extra_tickers, summary)
    except RoutineHalted as exc:
        record_run(checkpoint, "halted", reason=str(exc))
        raise
    except Exception as exc:
        record_run(checkpoint, "error", reason=str(exc)[:300])
        raise
    record_run(checkpoint, "ran", **summary)
    return results


def _run_open_checkpoint(
    checkpoint: str, extra_tickers: list[str] | None, summary: dict[str, Any]
) -> list[dict[str, Any]]:
    # Halt before spending any research budget: past the daily loss cap there is
    # nothing this checkpoint should be proposing.
    halt = daily_loss_reason()
    exits_only = False
    if halt:
        # A halt used to be silent: nothing researched, nothing saved, no email.
        # Tell the user the run didn't happen — and never let that notification
        # mask the halt itself.
        exits_only = halt_allows_exits()
        try:
            notify_checkpoint_halted(checkpoint, halt, exits_only=exits_only)
        except Exception as exc:  # noqa: BLE001
            print(f"Could not announce the {checkpoint} halt: {exc}")
        if not exits_only:
            raise RoutineHalted(halt)
        # Past the loss cap nothing NEW is researched or bought, but what is held
        # is still scored and may be sold (portfolio.halt_allows_exits): on
        # 2026-10-09 three checkpoints did nothing while FVNNU kept falling.
        print(f"HALTED for new entries: {halt} Monitoring held positions for exits only.")

    positions = _held_position_pnl_pct()
    positions_known = positions is not None
    held_pnl = positions or {}
    # Read once per checkpoint (not once per ticker) and handed to every held
    # position's scoring call for score_candidate()'s market-regime stop-loss
    # dampening. Best-effort, same tolerance as every other Alpaca read here:
    # an unreadable benchmark degrades to "no regime context" (None), never
    # blocks the checkpoint.
    market_return_pct = get_market_return_pct("SPY")

    watchlist_tickers = set(load_watchlist()) | set(extra_tickers or [])
    # With the satellite run by execute/allocation.py (an ETF, or monthly momentum
    # picks), no new stock is researched for a BUY here: only what is already held
    # outside the allocation is scored, so its stop-loss can still fire.
    mode = allocation_mode()
    movers = get_market_movers() if mode == "signals" else {}
    # Movers only *seed* candidates (plan §4) — they go through the exact same
    # research, scoring, and (if enabled) auto_apply path as the core
    # watchlist. A mover isn't inherently more or less trusted than a
    # watchlist ticker; nothing here treats it specially. Both gainers AND
    # losers — get_market_movers() has always fetched both, but only
    # gainers were ever used here, so the candidate universe was 100% biased
    # toward names already up (compounding the momentum-chasing risk
    # MOMENTUM_CAP exists to bound, not counteracting it) and the same
    # narrow slice of tickers dominated day after day. Per user instruction
    # 2026-09-30 ("ensure assessment is done broadly"). A loser goes through
    # the exact same scoring as a gainer — nothing here assumes a falling
    # price means a buy OR a sell, `technical_score()` still decides that.
    #
    # Filtered by position.candidate_min_price BEFORE taking the top 10 of
    # each (not after — filtering post-slice would just shrink the list on
    # a penny-stock-heavy day instead of reaching past them for real
    # candidates). This is a liquidity floor on *new* candidate sourcing
    # only — see below for why held positions are deliberately exempt.
    #
    # Since 2026-10-21 (candidate_sourcing.mode: liquid, scoring/candidates.py) new
    # candidates come from a liquid large-cap universe plus the movers, screened
    # on price, dollar volume and daily range before any research is spent. The
    # raw movers were almost all names the entry filter refuses, so the active
    # slice made no BUY in ~200 recommendations. `mode: movers` is the revert.
    sourcing = sourcing_cfg(load_agent_config())
    if mode != "signals":
        watchlist_tickers = set()
    elif sourcing["mode"] == "liquid":
        if not exits_only:
            exclude = set(watchlist_tickers) | set(held_pnl) | ({core_symbol()} - {None})
            watchlist_tickers |= set(select_liquid_candidates(movers, exclude, sourcing))
    else:
        min_price = load_risk_limits().get("position", {}).get("candidate_min_price")
        gainers = _above_min_price(movers.get("gainers", []), min_price)
        losers = _above_min_price(movers.get("losers", []), min_price)
        watchlist_tickers |= {m["symbol"] for m in gainers[:10] if "symbol" in m}
        watchlist_tickers |= {m["symbol"] for m in losers[:10] if "symbol" in m}
    # Never research, score, or propose an options contract, whatever the source.
    watchlist_tickers = {t for t in watchlist_tickers if not is_option_symbol(t)}

    # Continuous monitoring: anything currently held is scored every
    # checkpoint regardless of watchlist/movers status, so a position bought
    # today (possibly not on the watchlist at all) never silently drops out
    # of scoring the moment it stops being a "mover" — without this, no
    # future checkpoint would ever propose a SELL for it again.
    #
    # Scored in its OWN, earlier pass — and auto_apply() called on it
    # immediately, before the (usually larger) watchlist/movers batch is
    # even researched — so a stop-loss/take-profit exit gets the freshest
    # possible price/technical re-check by the time execute.order_manager's
    # stale_recommendation_reason() looks at it. Under the old single-pass,
    # single-auto_apply-call design, a held position researched early in a
    # long ticker loop could sit for several minutes before auto_apply ever
    # got to it, and by then the market had often already moved past
    # execution.max_price_drift_pct — confirmed live 2026-09-29, where every
    # stop-loss-triggered SELL that checkpoint was refused. Held positions
    # are removed from the watchlist/movers batch so nothing is scored twice.
    held_tickers = {t for t in held_pnl if not is_option_symbol(t)}
    watchlist_tickers -= held_tickers
    # The core index holding is never researched, scored or sold by the active
    # (satellite) pass; execute/core_holding.py tops it up on its own.
    core = core_symbol()
    if core:
        watchlist_tickers.discard(core)
        held_tickers.discard(core)
    # The satellite ETF is the allocation's too; the momentum picks are exited by
    # their broker-side stops and the monthly rebalance, never by the score.
    held_tickers = {t for t in held_tickers if not is_allocation_fund(t)}
    if mode == "momentum":
        held_tickers = set()
    if exits_only:
        watchlist_tickers = set()

    results: list[dict[str, Any]] = []
    failed_tickers: list[dict[str, Any]] = []
    auto_results: list[dict[str, Any]] = []
    data_quality_alerts: list[str] = []

    for batch in (held_tickers, watchlist_tickers):
        if not batch:
            continue
        batch_results, batch_failed = _score_tickers(
            sorted(batch), checkpoint, held_pnl, market_return_pct, positions_known, exits_only
        )
        results.extend(batch_results)
        failed_tickers.extend(batch_failed)

        alert = _flat_confidence_alert(batch_results)
        if alert:
            print(f"DATA QUALITY ALERT: {alert}")
            data_quality_alerts.append(alert)
            continue  # a flat score never reaches auto_apply for this batch
        auto_results.extend(auto_apply(batch_results, checkpoint))

    # Research outage: most tickers could not be researched. Said out loud, like a
    # halt: on 2026-10-16..20 the runs just recorded "0 recommendations".
    research_failed = len(failed_tickers) + sum(1 for r in results if r.get("research_unavailable"))
    attempted = len(results) + len(failed_tickers)
    threshold = load_agent_config().get("notifications", {}).get("research_outage_threshold_pct", 50)
    if attempted >= 3 and research_failed / attempted * 100 >= threshold:
        errors = [f["error"] for f in failed_tickers] + [
            r["research_unavailable"] for r in results if r.get("research_unavailable")
        ]
        print(f"RESEARCH OUTAGE: {research_failed} of {attempted} tickers could not be researched.")
        try:
            notify_research_outage(checkpoint, research_failed, attempted, errors)
        except Exception as exc:  # noqa: BLE001
            print(f"Could not announce the research outage: {exc}")
    elif results and perplexity_enabled():
        # Degraded, not down: the fallbacks answered, but Perplexity did not for most
        # tickers. 2026-10-22 ran all day on Yahoo headlines with Perplexity returning
        # 401, and nothing said so because no ticker actually failed. Not reported
        # while Perplexity is switched off on purpose (research.perplexity_enabled).
        fallback = [r for r in results if r.get("research_source") not in (None, "perplexity")]
        if len(results) >= 3 and len(fallback) / len(results) * 100 >= threshold:
            sources = dict(Counter(r.get("research_source") for r in fallback))
            primary = [r["research_primary_error"] for r in fallback if r.get("research_primary_error")]
            print(f"RESEARCH DEGRADED: {len(fallback)} of {len(results)} tickers researched without Perplexity {sources}.")
            try:
                notify_research_degraded(checkpoint, len(fallback), len(results), sources, primary)
            except Exception as exc:  # noqa: BLE001
                print(f"Could not announce degraded research: {exc}")

    # Target allocation (execute/allocation.py) at core.checkpoint: the core, the
    # satellite ETF or momentum picks, and selling what is outside the target. It
    # still runs while entries are halted, since its sells are exits; its BUYs wait.
    # Then the momentum picks' broker-side stops are brought in line.
    try:
        auto_results.extend(allocation_rebalance(checkpoint))
    except Exception as exc:  # noqa: BLE001
        print(f"Allocation rebalance failed: {exc}")
    try:
        for change in sync_stops():
            print(f"Protective stop {change.get('ticker')}: {change.get('status')} {change.get('reason') or change.get('stop_price', '')}")
    except Exception as exc:  # noqa: BLE001
        print(f"Protective stop sync failed: {exc}")

    notify_digest(
        results,
        checkpoint,
        auto_results=auto_results,
        failed_tickers=failed_tickers,
        data_quality_alert=" | ".join(data_quality_alerts) or None,
    )
    summary.update(
        recommendations=len(results),
        failed_tickers=len(failed_tickers),
        exits_only=exits_only,
        orders=dict(Counter(str(r.get("status")) for r in auto_results)),
    )
    return results
