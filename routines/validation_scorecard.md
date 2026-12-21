# Routine: weekly go-live validation scorecard (Saturdays, 05:58 ET)

Per user instruction 2026-12-06 ("I want something sooner to start in late Jan").
It replaces the weekly learning review on the same Saturday trigger
(`CRON_TZ=America/New_York 58 5 * * 6`).

## Why a fixed rule, not returns

Seven weeks of returns can't choose a strategy: a true +2.2%/yr edge still
looks negative over 33 trading days about 36% of the time. So the go-live rule
was written down before any result (`config/agent_config.yaml -> validation`)
and the scorecard checks whether the accounts *run* the way it needs. Returns
are shown with a 90% interval and labelled "not a decision input".

**The rule.** On `review_date` (2027-01-22), go live with `live_candidate` (the
main account, 80% SPY / 20% MTUM) if every check passes and the last
`min_consecutive_clean_days` (20) trading days were clean. If it can't pass in
time, the fallback is 100% SPY. The agent-picks account is not a candidate before
`experiment_eligible_from` (2027-12-07).

## What each check reads

| Check | Passes when | Source |
|---|---|---|
| Scheduled runs | every `required_checkpoints` run recorded each trading day; a holiday or early close shows a skip, never a run | `data/runs/<day>/checkpoint_<name>.json` (run_log.record_run) |
| Orders filled | every order this project submitted filled (a DAY order still working today is not a failure) | `data/trades/<day>/orders_submitted.json` + Alpaca's order history |
| Fill price vs quote | average fill within `max_avg_slippage_bps` (10) of the quote midpoint at submission | the same |
| Unexpected orders | no order at Alpaca this project didn't record (including the broker stops) | the same + `protective_stops.json` |
| Allocation errors | no allocation attempt errored (a guardrail refusal is a warning) | `auto_apply_attempts_*.json` |
| Holdings vs recipe | now: core and satellite within their bands, no stray stocks, cash under `max_cash_pct` (momentum: plus empty pick slots) | Alpaca positions |
| Broker-side stops | every momentum pick has a stop for the shares held | Alpaca open orders |
| Emails delivered | a daily summary went out every trading day, no send failed | `data/notifications/<day>/sent.json` (senders) |
| Tracks its recipe | the main account's daily return vs 0.8 SPY + 0.2 MTUM, tracking error under `max_tracking_error_pct` (1%/yr), both on price returns: dividend cash is taken out of the account's return on its pay day | Alpaca equity history, dividend activities + split-adjusted closes |

A failing run, order, error or email marks that day unclean; the clean-day count
is the unbroken run of clean trading days up to the latest one. Verdicts: READY
(all pass, 20+ clean days), ON TRACK, AT RISK (20 clean days no longer reachable
by the review), ATTENTION (a check failing now).

## The run

1. Get a push-authorized checkout (`add_repo`, as every routine does).
2. `trading-agent validation` writes `reports/validation/<date>.md` and emails it
   (subject "Go-live scorecard — <date>: <VERDICT>"). It reads both accounts and
   places no orders.
3. Commit `reports/validation/`, push, open a PR and merge it: a report only, no
   config change, so it does not wait for review (the learning-review PRs that
   waited piled up unread for weeks).
4. The completion message gives the verdict, the clean-day count, every failing
   check with its items, and the PR.
