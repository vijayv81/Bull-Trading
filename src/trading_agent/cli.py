"""Command-line entrypoint: trading-agent <command>.

Command groups map onto the plan's modules:
  account                   -> data/alpaca_client.py (read-only connectivity check)
  ingest / backtest        -> data/market_data.py, backtest/engine.py (yfinance, historical)
  research / screen        -> research/perplexity_client.py
  checkpoint                -> orchestrator.py (research -> data -> score -> notify)
  approvals                 -> notify/approval_gateway.py (hard requirement: human in the loop,
                               except execute/auto_pilot.py when operational.auto_apply is on)
  execute                   -> execute/order_manager.py (approval + kill-switch gated)
  report / daily-summary /
    weekly-report /
    weekly-learning-review   -> reporting/report_builder.py, notify/approval_gateway.py
  propose-weights           -> scoring/recommendation_engine.py (never auto-applies)
  optimizations             -> optimizations.py (applies a clicked option, within fixed bounds)
  allocation                -> execute/allocation.py, execute/protective_stops.py (core + satellite)
  validation                -> reporting/validation.py (weekly go-live scorecard)
  notify-test / cron-status -> notify/senders.py, scheduling.py
  chat                      -> agents/orchestrator.py (interactive Claude Agent SDK research)
"""

from __future__ import annotations

import argparse
import asyncio

from trading_agent.backtest.engine import backtest_moving_average, backtest_strategy
from trading_agent.config import load_watchlist
from trading_agent.data.market_data import fetch_watchlist, load_cached_price_history


def cmd_account(args: argparse.Namespace) -> None:
    """Read-only Alpaca paper-account connectivity check — not part of the
    plan's pipeline, just a fast way to confirm credentials and the paper
    endpoint are reachable before trusting a scheduled run to them."""
    from trading_agent.data.alpaca_client import get_account

    account = get_account()
    print(f"Alpaca paper account {account.get('account_number')} ({account.get('status')})")
    print(f"  Equity:        {float(account['equity']):,.2f}")
    print(f"  Last close:    {float(account['last_equity']):,.2f}")
    print(f"  Cash:          {float(account['cash']):,.2f}")
    print(f"  Buying power:  {float(account['buying_power']):,.2f}")


def cmd_ingest(args: argparse.Namespace) -> None:
    tickers = args.tickers or load_watchlist()
    data = fetch_watchlist(tickers, period=args.period)
    for ticker, df in data.items():
        print(f"{ticker}: cached {len(df)} rows")


def cmd_backtest(args: argparse.Namespace) -> None:
    tickers = args.tickers or load_watchlist()
    for ticker in tickers:
        df = load_cached_price_history(ticker)
        print(f"{ticker} [moving_average, standalone comparison]: {backtest_moving_average(df)}")
        print(f"{ticker} [strategy, the actual live formula]: {backtest_strategy(df)}")


def cmd_chat(args: argparse.Namespace) -> None:
    from trading_agent.agents.orchestrator import run_research

    for message in asyncio.run(run_research(args.prompt)):
        print(message)


def cmd_research(args: argparse.Namespace) -> None:
    from trading_agent.research.perplexity_client import research_ticker

    print(research_ticker(args.ticker.upper(), args.checkpoint, force_refresh=args.refresh))


def cmd_screen(args: argparse.Namespace) -> None:
    from trading_agent.research.perplexity_client import screen_market

    print(screen_market())


def cmd_checkpoint(args: argparse.Namespace) -> None:
    from trading_agent.guardrails import RoutineHalted
    from trading_agent.orchestrator import run_checkpoint

    try:
        recs = run_checkpoint(args.name, extra_tickers=args.tickers)
    except RoutineHalted as exc:
        print(f"HALTED: {exc}")
        return
    for rec in recs:
        print(f"{rec['ticker']}: {rec['action']} (confidence {rec['confidence']})")


def cmd_approvals_list(args: argparse.Namespace) -> None:
    from trading_agent.notify.approval_gateway import list_pending

    for rec in list_pending(args.checkpoint):
        source = rec.get("research_source", "perplexity")
        source_note = f" [source: {source}]" if source != "perplexity" else ""
        print(
            f"{rec['ticker']}: {rec['action']} (confidence {rec['confidence']}) — "
            f"{rec.get('rationale', '')}{source_note}"
        )


def cmd_approvals_remind(args: argparse.Namespace) -> None:
    from trading_agent.notify.approval_gateway import notify_pending_reminder, pending_approvals_today

    pending = pending_approvals_today()
    if not pending:
        print("Nothing pending across today's checkpoints — no reminder sent.")
        return
    notify_pending_reminder()
    still_actionable = [r for r in pending if not r["expired"]]
    expired = [r for r in pending if r["expired"]]
    print(f"Reminder sent: {len(still_actionable)} still pending, {len(expired)} expired with no decision.")
    for rec in pending:
        status = "EXPIRED" if rec["expired"] else "pending"
        print(f"  {rec['ticker']} [{rec['checkpoint']}]: {rec['action']} (confidence {rec['confidence']}) — {status}")


def cmd_approvals_decide(args: argparse.Namespace) -> None:
    from trading_agent.notify.approval_gateway import record_decision

    terms = {"qty": args.qty} if args.qty else None
    record_decision(args.ticker.upper(), args.checkpoint, args.decision, terms)
    print(f"Recorded {args.decision} for {args.ticker.upper()} @ {args.checkpoint}")


def cmd_execute(args: argparse.Namespace) -> None:
    from trading_agent.execute.order_manager import OrderRefused, submit_approved_order

    recs = {r["ticker"]: r for r in _all_recs_today(args.checkpoint)}
    rec = recs.get(args.ticker.upper())
    if rec is None:
        print(f"No recommendation found for {args.ticker.upper()} @ {args.checkpoint} today.")
        return
    try:
        order = submit_approved_order(rec, args.qty)
        print(f"Submitted: {order}")
    except OrderRefused as exc:
        print(f"Refused: {exc}")


def _all_recs_today(checkpoint: str) -> list[dict]:
    from trading_agent.config import RECOMMENDATIONS_DIR
    from trading_agent.utils import load_json_list, today

    return load_json_list(RECOMMENDATIONS_DIR / today() / f"recs_{checkpoint}.json")


def cmd_journal_record(args: argparse.Namespace) -> None:
    from trading_agent.journal import record_entry

    entry = record_entry(
        args.ticker,
        args.checkpoint,
        decision=args.decision,
        reasoning=args.reasoning,
        action=args.action,
        confidence=args.confidence,
    )
    price = entry["reference_price"]
    print(
        f"Journaled {entry['decision']} for {entry['ticker']} @ {entry['checkpoint']}"
        + (f" (reference price {price:.2f})" if price else " (no quote available to measure from)")
    )


def cmd_journal_outcomes(args: argparse.Namespace) -> None:
    from trading_agent.journal import mark_outcomes

    updated = mark_outcomes(args.day)
    if not updated:
        print("No entries needed marking.")
        return
    for entry in updated:
        outcome = entry["outcome"]
        verdict = outcome["directionally_correct"]
        label = {True: "correct", False: "wrong", None: "no direction"}[verdict]
        print(f"{entry['ticker']}: {outcome['pct_change']:+.2f}% — {label}")


def cmd_journal_show(args: argparse.Namespace) -> None:
    from trading_agent.journal import load_entries

    entries = load_entries(args.day)
    if not entries:
        print("No journal entries.")
        return
    for entry in entries:
        outcome = entry.get("outcome")
        result = f"{outcome['pct_change']:+.2f}%" if outcome else "pending"
        print(
            f"{entry['ticker']} [{entry['checkpoint']}] {entry['decision']} "
            f"({result}) — {entry['reasoning']}"
        )


def cmd_journal_aggregate(args: argparse.Namespace) -> None:
    from trading_agent.journal import aggregate_performance

    metrics = aggregate_performance()
    n_tickers = len(metrics["by_ticker"])
    n_signals = len(metrics["by_signal_type"])
    if n_tickers == 0:
        print("No outcome-marked journal entries yet — nothing to aggregate.")
        return
    print(f"Aggregated {n_tickers} ticker(s), {n_signals} signal type(s) into data/performance/strategy_metrics.json")
    for signal, stats in sorted(metrics["by_signal_type"].items()):
        print(f"  {signal}: {stats['hit_rate']:.0%} over {stats['n']} call(s)")


def cmd_report(args: argparse.Namespace) -> None:
    from trading_agent.reporting.report_builder import build_daily_report, build_weekly_report

    if args.period == "daily":
        print(f"Wrote {build_daily_report(args.day)}")
    else:
        print(f"Wrote {build_weekly_report(args.week_start)}")


def cmd_report_daily_summary(args: argparse.Namespace) -> None:
    from trading_agent.guardrails import market_session_reason
    from trading_agent.notify.approval_gateway import notify_daily_summary
    from trading_agent.reporting.report_builder import build_daily_summary

    closed = None if args.day else market_session_reason("pre_open")  # pre_open: only a full-day closure
    if closed:
        print(f"No daily summary: {closed}")
        return

    summary = build_daily_summary(args.day)
    notify_daily_summary(summary, pr_url=args.pr_url)

    portfolio_pct = summary["portfolio_return_pct"]
    benchmark_pct = summary["benchmark_return_pct"]
    if portfolio_pct is not None and benchmark_pct is not None:
        print(
            f"{summary['day']}: portfolio {portfolio_pct:+.2f}% vs "
            f"{summary['benchmark_symbol']} {benchmark_pct:+.2f}% "
            f"({summary['outperformance_pct']:+.2f} pts)"
        )
    else:
        print(f"{summary['day']}: return data unavailable (portfolio={portfolio_pct}, benchmark={benchmark_pct})")
    print(f"{len(summary['journal_entries'])} journaled decision(s) with an outcome today.")


def cmd_weekly_report(args: argparse.Namespace) -> None:
    from trading_agent.notify.approval_gateway import notify_weekly_report
    from trading_agent.reporting.report_builder import build_weekly_report

    path = build_weekly_report(args.week_start)
    notify_weekly_report(path)
    print(f"Wrote and sent {path}")


def _learning_snapshot_path(window_end: str):
    from trading_agent.config import PROCESSED_DATA_DIR

    return PROCESSED_DATA_DIR / f"learning_review_{window_end}.json"


def cmd_weekly_learning_review(args: argparse.Namespace) -> None:
    import json

    from trading_agent.notify.approval_gateway import notify_weekly_learning_review
    from trading_agent.reporting.report_builder import build_weekly_learning_review
    from trading_agent.utils import today

    if args.send_saved:
        # Second phase of the scheduled routine: the report is already
        # committed and its PR open, so email exactly what was committed
        # (not a fresh recompute with different live quotes), with the PR link.
        path = _learning_snapshot_path(args.as_of or today())
        if not path.exists():
            raise SystemExit(f"No saved review at {path} — run with --no-send first.")
        review = json.loads(path.read_text())
        notify_weekly_learning_review(review, pr_url=args.pr_url)
        print(f"Sent saved review {review['report_path']}")
        return

    review = build_weekly_learning_review(args.as_of, args.lookback_days)
    if args.no_send:
        path = _learning_snapshot_path(review["window_end"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(review, default=str))
        print(f"Wrote {review['report_path']} (not sent; snapshot at {path})")
    else:
        notify_weekly_learning_review(review, pr_url=args.pr_url)
        print(f"Wrote and sent {review['report_path']}")
    print(
        f"Last {review['lookback_days']} days ({review['window_start']} to {review['window_end']}): "
        f"{review['trades_count']} trades, {review['executed_count']}/{review['actionable_count']} "
        f"actionable recs executed, {len(review['never_decided'])} never decided, "
        f"{len(review['approved_not_executed'])} approved-not-executed, "
        f"{review['auto_apply_attempts_by_status'].get('refused', 0)} auto-apply refusals."
    )


def cmd_optimizations_list(args: argparse.Namespace) -> None:
    from trading_agent.optimizations import pending_options

    pending = pending_options()
    if not pending:
        print("No pending optimization options.")
        return
    for option in pending:
        flag = " [loosens a guardrail]" if option.get("loosens_guardrail") else ""
        print(f"{option['id']}  (proposed {option['proposed_on']}){flag}")
        print(f"  {option['title']}")
        for c in option["changes"]:
            print(f"    {c['file']}: {c['path']} {c['from']} -> {c['to']}")


def cmd_optimizations_propose(args: argparse.Namespace) -> None:
    from trading_agent.optimizations import options_awaiting_review, propose_daily
    from trading_agent.reporting.report_builder import _signal_type_hit_rates
    from trading_agent.utils import today

    day = args.day or today()
    needs_pr = propose_daily(day, _signal_type_hit_rates())
    waiting = options_awaiting_review(day)
    for option in needs_pr:
        print(f"{option['id']}  {option['title']}")
        for c in option["changes"]:
            print(f"    {c['file']}: {c['path']} {c['from']} -> {c['to']}")
        if option.get("risk"):
            print(f"    Heads-up: {option['risk']}")
    needs_ids = {o["id"] for o in needs_pr}
    for option in waiting:
        if option["id"] not in needs_ids:
            print(f"Already awaiting review: {option['id']}  {option['pr_url']}")
    if not needs_pr and not waiting:
        print("No new daily option (not enough evidence for a weight shift).")


def cmd_optimizations_record_pr(args: argparse.Namespace) -> None:
    from trading_agent.optimizations import OptimizationRefused, record_pr

    try:
        record = record_pr(args.option_id, args.pr_url)
    except OptimizationRefused as exc:
        print(f"Refused: {exc}")
        raise SystemExit(1) from exc
    print(f"Recorded {record['pr_url']} for {record['option_id']}")


def cmd_optimizations_decide(args: argparse.Namespace) -> None:
    from trading_agent.optimizations import OptimizationRefused, apply_option, dismiss_option

    try:
        if args.decision == "apply":
            record = apply_option(
                args.option_id,
                decided_by=args.decided_by,
                acknowledged_loosening=args.acknowledge_loosening,
            )
            for c in record["changes"]:
                print(f"Applied {c['file']}: {c['path']} {c['from']} -> {c['to']}")
        else:
            dismiss_option(args.option_id, decided_by=args.decided_by)
            print(f"Dismissed {args.option_id}")
    except OptimizationRefused as exc:
        print(f"Refused: {exc}")
        raise SystemExit(1) from exc


def cmd_propose_weights(args: argparse.Namespace) -> None:
    from trading_agent.scoring.recommendation_engine import propose_weight_adjustments

    for line in propose_weight_adjustments():
        print(f"- {line}")


def cmd_notify_test(args: argparse.Namespace) -> None:
    from trading_agent.notify.approval_gateway import notification_channels
    from trading_agent.notify.senders import send_email, send_sms

    channels = notification_channels()
    if "email" in channels:
        try:
            sent = send_email("[Bull-Trading] Test notification", "This is a test of the email channel.")
            print("email: sent" if sent else "email: skipped (NOTIFY_EMAIL_ADDRESS not set)")
        except Exception as exc:  # noqa: BLE001
            print(f"email: failed — {exc}")
    else:
        print("email: not in notifications.channel, skipped")

    if "sms" in channels:
        try:
            sent = send_sms("Bull-Trading: test notification")
            print("sms: sent" if sent else "sms: skipped (SMS_GATEWAY_ADDRESS not set)")
        except Exception as exc:  # noqa: BLE001
            print(f"sms: failed — {exc}")
    else:
        print("sms: not in notifications.channel, skipped")


def cmd_validation(args: argparse.Namespace) -> None:
    from trading_agent.reporting.validation import build_scorecard, write_scorecard

    card = build_scorecard(args.as_of)
    path = write_scorecard(card)
    print(f"{card['verdict']}: {card['clean_streak']}/{card['clean_needed']} clean trading days, "
          f"review {card['review_date']}. Wrote {path}")
    for account in card["accounts"]:
        for check in account["checks"]:
            print(f"  [{account['profile']}] {check['name']}: {check['status']} — {check['detail']}")
    if not args.no_send:
        from trading_agent.notify.approval_gateway import notify_validation_scorecard

        notify_validation_scorecard(card, path)


def cmd_allocation_status(args: argparse.Namespace) -> None:
    from trading_agent.execute.allocation import status

    info = status()
    print(f"Satellite mode: {info['mode']}. Equity {info['equity']:,.2f}, cash {info['cash_pct']:.1f}%.")
    for row in info["rows"]:
        target = "-" if row["target_pct"] is None else f"{row['target_pct']:.1f}%"
        print(f"  {row['symbol']:6} {row['pct']:5.1f}%  target {target}")
    state = info.get("momentum_state") or {}
    if state:
        print(f"Momentum picks for {state.get('month')}: {', '.join(state.get('picks') or []) or 'none'}")
        for symbol, reason in (state.get("vetoes") or {}).items():
            print(f"  vetoed {symbol}: {reason}")


def cmd_allocation_stops(args: argparse.Namespace) -> None:
    from trading_agent.execute.protective_stops import sync_stops

    changes = sync_stops()
    if not changes:
        print("Protective stops already match the momentum picks held (or the satellite is not momentum).")
    for change in changes:
        print(f"  {change.get('ticker')}: {change.get('status')} {change.get('stop_price') or change.get('reason') or ''}")


def cmd_cron_status(args: argparse.Namespace) -> None:
    import datetime as dt

    from trading_agent.scheduling import all_checkpoint_crons_utc, is_dst_active

    on = dt.date.fromisoformat(args.date) if args.date else None
    label = "EDT (UTC-4)" if is_dst_active(on) else "EST (UTC-5)"
    print(f"US Eastern is {label} on {on or dt.datetime.now().date()}. Correct UTC cron expressions:")
    for name, cron in all_checkpoint_crons_utc(on).items():
        print(f"  {name}: {cron}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trading-agent")
    sub = parser.add_subparsers(dest="command", required=True)

    account = sub.add_parser("account", help="Read-only Alpaca paper-account connectivity check.")
    account.set_defaults(func=cmd_account)

    ingest = sub.add_parser("ingest", help="Fetch and cache long-history price data (yfinance) for backtesting.")
    ingest.add_argument("tickers", nargs="*")
    ingest.add_argument("--period", default="1y")
    ingest.set_defaults(func=cmd_ingest)

    backtest = sub.add_parser(
        "backtest", help="Backtest on cached data: the standalone crossover, and the actual live scoring formula."
    )
    backtest.add_argument("tickers", nargs="*")
    backtest.set_defaults(func=cmd_backtest)

    chat = sub.add_parser("chat", help="Interactive Claude Agent SDK research session.")
    chat.add_argument("prompt")
    chat.set_defaults(func=cmd_chat)

    research = sub.add_parser("research", help="Ad hoc Perplexity research for one ticker.")
    research.add_argument("ticker")
    research.add_argument("--checkpoint", default="adhoc")
    research.add_argument("--refresh", action="store_true", help="Bypass the 30-minute cache.")
    research.set_defaults(func=cmd_research)

    screen = sub.add_parser("screen", help="Broad Perplexity market screen for candidate tickers.")
    screen.set_defaults(func=cmd_screen)

    checkpoint = sub.add_parser("checkpoint", help="Run a full checkpoint: research -> data -> score -> notify.")
    checkpoint.add_argument("name", choices=["pre_open", "market_open", "midday", "pre_close"])
    checkpoint.add_argument("--tickers", nargs="*", help="Extra tickers beyond the watchlist.")
    checkpoint.set_defaults(func=cmd_checkpoint)

    approvals = sub.add_parser("approvals", help="Review and decide on pending recommendations.")
    approvals_sub = approvals.add_subparsers(dest="approvals_command", required=True)

    approvals_list = approvals_sub.add_parser("list", help="List recommendations awaiting a decision.")
    approvals_list.add_argument("checkpoint", choices=["pre_open", "market_open", "midday", "pre_close", "adhoc"])
    approvals_list.set_defaults(func=cmd_approvals_list)

    approvals_approve = approvals_sub.add_parser("approve")
    approvals_approve.add_argument("ticker")
    approvals_approve.add_argument("checkpoint")
    approvals_approve.add_argument("--qty", type=float)
    approvals_approve.set_defaults(func=cmd_approvals_decide, decision="approve")

    approvals_reject = approvals_sub.add_parser("reject")
    approvals_reject.add_argument("ticker")
    approvals_reject.add_argument("checkpoint")
    approvals_reject.add_argument("--qty", type=float)
    approvals_reject.set_defaults(func=cmd_approvals_decide, decision="reject")

    approvals_remind = approvals_sub.add_parser(
        "remind",
        help="Email/SMS a reminder for every still-pending, non-expired recommendation across today's checkpoints.",
    )
    approvals_remind.set_defaults(func=cmd_approvals_remind)

    execute = sub.add_parser("execute", help="Submit an approved recommendation as a paper order (gated).")
    execute.add_argument("ticker")
    execute.add_argument("checkpoint")
    execute.add_argument("qty", type=float)
    execute.set_defaults(func=cmd_execute)

    notify_test = sub.add_parser(
        "notify-test", help="Fire a test message through every channel in notifications.channel."
    )
    notify_test.set_defaults(func=cmd_notify_test)

    journal = sub.add_parser("journal", help="Record decision reasoning and measure how calls turned out.")
    journal_sub = journal.add_subparsers(dest="journal_command", required=True)

    journal_record = journal_sub.add_parser("record", help="Journal why a decision was made.")
    journal_record.add_argument("ticker")
    journal_record.add_argument("checkpoint")
    journal_record.add_argument("--decision", required=True, choices=["approve", "reject"])
    journal_record.add_argument("--reasoning", required=True, help="The decision rationale, in your own words.")
    journal_record.add_argument("--action", choices=["BUY", "SELL", "HOLD"])
    journal_record.add_argument("--confidence", type=float)
    journal_record.set_defaults(func=cmd_journal_record)

    journal_outcomes = journal_sub.add_parser("outcomes", help="Measure unmarked entries against current prices.")
    journal_outcomes.add_argument("--day", help="YYYY-MM-DD, defaults to today.")
    journal_outcomes.set_defaults(func=cmd_journal_outcomes)

    journal_show = journal_sub.add_parser("show", help="List journal entries and their outcomes.")
    journal_show.add_argument("--day", help="YYYY-MM-DD, defaults to today.")
    journal_show.set_defaults(func=cmd_journal_show)

    journal_aggregate = journal_sub.add_parser(
        "aggregate",
        help="Roll all outcome-marked entries into data/performance/strategy_metrics.json.",
    )
    journal_aggregate.set_defaults(func=cmd_journal_aggregate)

    report = sub.add_parser("report", help="Build a daily or weekly markdown report.")
    report.add_argument("period", choices=["daily", "weekly"])
    report.add_argument("--day", help="YYYY-MM-DD, defaults to today.")
    report.add_argument("--week-start", help="YYYY-MM-DD Monday, defaults to this week.")
    report.set_defaults(func=cmd_report)

    daily_summary = sub.add_parser(
        "daily-summary",
        help="Email/SMS today's learnings + benchmark (SPY) comparison (notifications.daily_summary_enabled).",
    )
    daily_summary.add_argument("--day", help="YYYY-MM-DD, defaults to today.")
    daily_summary.add_argument(
        "--pr-url",
        help="Link to the PR carrying today's proposed config change; adds a 'review & merge' section.",
    )
    daily_summary.set_defaults(func=cmd_report_daily_summary)

    weekly_report = sub.add_parser(
        "weekly-report", help="Build the weekly markdown report and email/SMS it."
    )
    weekly_report.add_argument("--week-start", help="YYYY-MM-DD Monday, defaults to this week.")
    weekly_report.set_defaults(func=cmd_weekly_report)

    weekly_learning_review = sub.add_parser(
        "weekly-learning-review",
        help=(
            "Build + email/SMS the rolling trades/portfolio/missed-opportunity retrospective "
            "(notifications.weekly_learning_review_enabled)."
        ),
    )
    weekly_learning_review.add_argument("--as-of", help="YYYY-MM-DD, end of the lookback window, defaults to today.")
    weekly_learning_review.add_argument(
        "--lookback-days",
        type=int,
        help="Rolling window size, defaults to reporting.weekly_learning_review_lookback_days (30).",
    )
    weekly_learning_review.add_argument(
        "--no-send",
        action="store_true",
        help="Write the report and options but don't email; saves a snapshot for --send-saved.",
    )
    weekly_learning_review.add_argument(
        "--send-saved",
        action="store_true",
        help="Email the snapshot saved by --no-send (for --as-of, default today) instead of recomputing.",
    )
    weekly_learning_review.add_argument(
        "--pr-url", help="Link to the PR carrying the report + options; leads the email as a review link."
    )
    weekly_learning_review.set_defaults(func=cmd_weekly_learning_review)

    optimizations = sub.add_parser(
        "optimizations", help="List, apply, or dismiss the weekly review's one-click config options."
    )
    optimizations_sub = optimizations.add_subparsers(dest="optimizations_command", required=True)
    optimizations_sub.add_parser("list", help="Options not yet applied or dismissed.").set_defaults(
        func=cmd_optimizations_list
    )
    propose = optimizations_sub.add_parser(
        "propose",
        help="Save today's learning proposal (a scoring-weight shift) as an applicable option, if the evidence clears the bar.",
    )
    propose.add_argument("--day", help="YYYY-MM-DD, defaults to today.")
    propose.set_defaults(func=cmd_optimizations_propose)
    record_pr_cmd = optimizations_sub.add_parser(
        "record-pr",
        help="Remember the PR opened for an option, so the daily email keeps linking it until it's merged.",
    )
    record_pr_cmd.add_argument("option_id")
    record_pr_cmd.add_argument("pr_url")
    record_pr_cmd.set_defaults(func=cmd_optimizations_record_pr)
    for decision in ("apply", "dismiss"):
        decide = optimizations_sub.add_parser(decision)
        decide.add_argument("option_id")
        decide.add_argument(
            "--decided-by", default="cli", help="Recorded in the audit log, e.g. email-link for a clicked option."
        )
        if decision == "apply":
            decide.add_argument(
                "--acknowledge-loosening",
                action="store_true",
                help="Required for an option that loosens a guardrail (the ticket page's checkbox).",
            )
        decide.set_defaults(func=cmd_optimizations_decide, decision=decision, acknowledge_loosening=False)

    validation = sub.add_parser(
        "validation", help="Weekly go-live scorecard: every account checked against agent_config.yaml -> validation."
    )
    validation.add_argument("--as-of", help="YYYY-MM-DD (ET), defaults to today.")
    validation.add_argument("--no-send", action="store_true", help="Write the report without emailing it.")
    validation.set_defaults(func=cmd_validation)

    allocation = sub.add_parser("allocation", help="The core + satellite target allocation (execute/allocation.py).")
    allocation_sub = allocation.add_subparsers(dest="allocation_command", required=True)
    allocation_sub.add_parser("status", help="Read-only: current vs target share of each holding.").set_defaults(
        func=cmd_allocation_status
    )
    allocation_sub.add_parser(
        "stops", help="Bring the momentum picks' broker-side stop orders in line with what is held."
    ).set_defaults(func=cmd_allocation_stops)

    propose = sub.add_parser("propose-weights", help="Print (never apply) proposed scoring-weight changes.")
    propose.set_defaults(func=cmd_propose_weights)

    cron_status = sub.add_parser(
        "cron-status",
        help="Print DST-correct UTC cron expressions for the four checkpoints (routine schedules are UTC-only).",
    )
    cron_status.add_argument("--date", help="YYYY-MM-DD (US/Eastern) to check, defaults to today.")
    cron_status.set_defaults(func=cmd_cron_status)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
