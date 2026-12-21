# Bull-Trading

Automated daily-cadence trading research + paper-trading agent. Research via
Perplexity, execution/testing via Alpaca Paper Trading, file-based memory,
GitHub for versioning. Built from the implementation plan dated 2026-09-20
(the plan's section numbers, e.g. "§8", are referenced throughout the code).

**Not a trading bot.** It proposes; it never executes without a human
approval record on disk, with deliberate, config-gated exceptions that write
their own decision record and then pass every guardrail: auto-apply
(`operational.auto_apply`) and the target allocation (`core`: the index core plus
the satellite, see "The 80/20 allocation"). The allocation's momentum picks also
carry a stop order resting at the broker, an exit placed without a decision
record (see the same section). Nothing here is investment advice.

## Two research paths, one data layer

1. **Automated pipeline** (`orchestrator.py` + `research/`, `scoring/`,
   `notify/`, `execute/`, `reporting/`) — cron-scheduled checkpoints that call
   Perplexity and Alpaca directly. This is the primary implementation of the
   plan.
2. **Interactive Claude agent** (`agents/`, Claude Agent SDK) — ad hoc
   `trading-agent chat "..."` sessions for exploratory research. Kept from
   the original scaffold; writes into the same `data/recommendations/` file
   layer via `notify.approval_gateway.save_recommendation()` so both paths
   are auditable from one place.

## Capabilities are skills

The four capabilities the scheduled routines use live in `.claude/skills/`, not
as steps duplicated across four routine prompts:

| Skill | Capability | Wraps |
|---|---|---|
| `trading-research` | Run a checkpoint, surface candidates | `trading-agent checkpoint` |
| `trading-trade` | Human approval, then gated execution | `trading-agent approvals` / `execute` |
| `trading-journal` | Record decision reasoning, measure outcomes | `trading-agent journal` |
| `trading-report` | Daily/weekly reports, weight proposals, snapshot commit | `trading-agent report` / `propose-weights` |

Each carries the refusal handling and the human-in-the-loop rules, so routines
invoke the skill rather than the CLI directly — a bare `trading-agent` call
carries none of that.

**Refinement loop:** each skill reads its own `FEEDBACK.md` at the start of a
run and appends corrections the user gives mid-run. Those entries outrank the
skill's generic guidance, and because they're tracked in git a bad refinement
shows up in a diff and can be reverted. Corrections that would loosen the
approval gate itself are explicitly *not* recorded this way — that's a reviewed
change to this file and the code, never a line in a feedback file that silently
changes how unattended runs behave.

## Layout

```
.claude/skills/          the four capability skills above, each with SKILL.md + FEEDBACK.md
config/                  watchlist.yaml, risk_limits.yaml (kill switch lives here), agent_config.yaml
src/trading_agent/
  config.py               YAML config + require_env() — the ONLY way credentials are read
  utils.py                shared date-partitioned file-layer helpers
  scheduling.py            reference only (not load-bearing) — see routines/trading_checkpoints.md's "Cloud cron schedules are DST-aware"
  orchestrator.py          run_checkpoint(): research -> data -> score -> notify
  research/                perplexity_client.py
  data/                    alpaca_client.py (primary), market_data.py (yfinance, backtest-only)
  journal.py              decision reasoning + outcome measurement + performance aggregation (plan §6.3)
  scoring/                 recommendation_engine.py — confidence formula (plan §6)
  notify/                  approval_gateway.py — hard requirement gate (plan §8); senders.py — email/SMS over Resend's HTTPS API (plan §12)
  execute/                 order_manager.py — approval + kill-switch gated Alpaca submission; auto_pilot.py — opt-in auto-apply (see below);
                           allocation.py — the target allocation, 80% SPY + satellite (see "The 80/20 allocation");
                           protective_stops.py — broker-side stops for the momentum picks;
                           core_holding.py — the original core top-up (satellite.mode: signals)
  reporting/               comparison.py — every account vs SPY in the daily summary;
                           report_builder.py — daily/weekly markdown reports + realized/unrealized P&L,
                           plus the Saturday weekly learning review (see below)
  agents/                  interactive Claude Agent SDK research (see above)
  backtest/                engine.py — backtest_moving_average() (standalone SMA-crossover
                           comparison, from the original scaffold) + backtest_strategy()
                           (walks the real technical_score()/score_candidate() formula)
routines/                 trading_checkpoints.md — spec for the 4 scheduled routines (/schedule);
                          weekly_learning_review.md — spec for the 5th, Saturday-only routine
scripts/check_no_secrets.py   pre-commit credential scanner (plan §7.1 backstop)
data/                     raw+processed are gitignored; recommendations/approvals/trades/performance ARE tracked (audit trail)
config/profiles/<name>/   overrides for a second paper account (TRADING_PROFILE=<name>); its data and reports live in profiles/<name>/
```

## Credential policy (hard requirement, plan §7.1)

No secret is ever read from or written to a file — not `.env`, not any
`config/*.yaml`, not logs, not `data/`. Every client (`perplexity_client.py`,
`alpaca_client.py`) calls `config.require_env("SOME_VAR")`, which reads
straight from the process environment and fails fast if unset. Config files
may name the *variable*, never the value (see `config/agent_config.yaml ->
credentials`). There is **no `.env.example`** in this project by design —
that's a deliberate change from the original scaffold once this plan's
credential policy was implemented.

Required env vars: `PERPLEXITY_API_KEY`, `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`.
The experiment account (`TRADING_PROFILE=experiment`) reads its own Alpaca keys from
`APCA_EXPERIMENT_API_KEY_ID` / `APCA_EXPERIMENT_API_SECRET_KEY`, named in
`config/profiles/experiment/agent_config.yaml`; `alpaca_client` takes the names from
`agent_config.yaml -> credentials` for whichever profile is running.
(`GITHUB_TOKEN` is named in config for a future git-push helper; nothing
currently reads it.)

Optional, only needed when `config/agent_config.yaml -> notifications.channel`
includes `email` or `sms` (`notify/senders.py`, plan §12): `RESEND_API_KEY` —
required the same fail-fast way as the three above once that channel is
enabled. Sent over Resend's HTTPS API deliberately, not SMTP: this project
runs in a cloud sandbox whose network only proxies HTTPS egress, and a raw
SMTP socket (port 587/465) times out at connect() there — confirmed directly,
not a theoretical concern. `RESEND_FROM_ADDRESS` is optional (defaults to
Resend's no-setup sandbox sender, `onboarding@resend.dev`) — but that sandbox
sender can only send to the *account's own verified email* (confirmed live:
`"You can only send testing emails to your own email address... verify a
domain to send to other recipients"`), which is why `channel` ships without
`sms` by default: a carrier's SMS gateway address is never that address. Once
`RESEND_FROM_ADDRESS` is on a domain verified at resend.com/domains, add
`sms` back — nothing else changes. `NOTIFY_EMAIL_ADDRESS` (the email destination) and
`SMS_GATEWAY_ADDRESS` (a phone's carrier email-to-SMS address, e.g.
`<number>@tmomail.net`) are destinations, not secrets, but get the same
treatment — never in a file — and are soft-optional: unset simply means that
channel silently sends nothing rather than failing. Test the whole path with
`trading-agent notify-test`.

`trading-agent daily-summary` (gated by `notifications.daily_summary_enabled`,
default `true`) sends one end-of-day email/SMS, separate from the
per-checkpoint digests: today's journaled reasoning + outcomes as "findings,"
and the account's own return today (`reporting/report_builder.py`'s
`_portfolio_return_pct()`, the same equity-vs-prior-close measure
`daily_loss_reason()` uses) against `BENCHMARK_SYMBOL` (`"SPY"` by default)
over the same window. Either return being unavailable (Alpaca unreachable, or
insufficient benchmark bars) is reported as unavailable, never guessed at or
silently shown as 0%.

**Detailed and richly styled**, per user instruction 2026-09-30 ("should be
detailed and capture everything done during the day ... richer font n
colors"): `build_daily_summary()` now also includes a per-checkpoint
BUY/SELL/HOLD breakdown, approvals split human vs. auto, every trade
executed, and — new — **every auto-apply attempt regardless of outcome**,
not just the successes `data/trades/<date>/orders_submitted.json` already
recorded. `execute/auto_pilot.py:_persist_attempt()` writes each candidate's
submitted/refused/skipped/error result to
`data/trades/<date>/auto_apply_attempts_<checkpoint>.json` as it happens —
previously that information only ever lived in `auto_apply()`'s return
value for that one checkpoint's `notify_digest()` call, then was gone, so a
day of nothing-but-refusals was indistinguishable after the fact from a day
nothing was attempted. The email itself gets a richly styled HTML rendering
(`notify/html.py`'s `stat_card`/`chip`/`signed_pct` helpers — colored
positive/negative figures, section headers, status pills) alongside the
same (now longer) plain-text body; SMS is unchanged, a carrier gateway has
no use for either the extra detail or the color.

**Learning & optimization**, per user instruction 2026-10-01 ("I want email
to include what optimization or learning occurred during the day and if
they were incorporated and also possible outcomes with this learning"):
`build_daily_summary()` (`reporting/report_builder.py`) now also surfaces
`recommendation_engine.propose_weight_adjustments()`'s current output
(`optimization_proposals`), the per-signal hit rates it's computed from
(`_signal_type_hit_rates()`, reading `data/performance/strategy_metrics.json
-> by_signal_type`), the scoring weights actually in effect right now
(`load_agent_config()['scoring_weights']`), and a new qualitative
`learning_outcome` note (`_learning_outcome_note()`) describing what
incorporating the proposal would plausibly change — deliberately framed as a
directional, non-numeric description ("would lean more on X and less on
Y"), never a projected return, consistent with this project's "not
investment advice" line at the top of this file. Because
`propose_weight_adjustments()` **never writes config itself** (see "What's
not built yet" / the plan §6.3 rule it's named after), "incorporated" can
only ever mean a human read the proposal and deliberately edited
`config/agent_config.yaml -> scoring_weights` — so rather than claim a
proposal was or wasn't incorporated, the email instead shows the weights
*currently in effect* side by side with the proposal, plus an explicit line
every time: proposals are never applied automatically. No proposal yet
(too little journaled history for `propose_weight_adjustments()` to say
anything) reports exactly that, not a fabricated finding.

**The daily proposal goes through a PR the user merges**, per user instruction
2026-10-05 ("apply the daily learning recommendation ... and modify the daily
email to include a clickable link to approve/merge the changes"). At
the 4:30pm `post_close` wrap-up, `trading-agent optimizations propose` turns the same per-signal
hit rates the email shows into a saved, applicable option (the scoring-weight
shift only — the refusal and expiry options need the weekly review's 30-day
evidence), with the same minimum-evidence bar as the weekly review. For each
option that needs one, the routine applies it **on its own branch**
(`optimization/<id>`), pushes, opens a PR it **never merges**, and records the
PR with `trading-agent optimizations record-pr <id> <url>`. `daily-summary`
then shows, for every open option that has a recorded PR, the exact config
change, why, the effect, and a button to that PR. Merging is the approval;
closing the PR leaves the weights alone. The routine's end-of-day snapshot
commit still self-merges as before; only this config-change PR waits for you.
See `.claude/skills/trading-report/SKILL.md` for the exact commands.

**The link must not go missing** (2026-10-08: the day's recommendation was to
cut `sentiment`'s weight, and the email printed "consider reducing its weight"
with no PR). Two causes, both fixed. (1) A 7-day cooldown after the 10-05
weight change silently stopped the option being created, so there was nothing
to open a PR for while the email still showed the advice. It is now a
**caution, not a block**: a weight proposal within `WEIGHT_CAUTION_DAYS` (7) of
the last applied weight change is still offered, carrying a "Heads-up: weights
were last changed on <date> ..." line in the PR/email (and the weekly review's
`Risk:` line) for the user to weigh. (2) A proposal identical to one still
awaiting review was skipped, with no link, even though that earlier PR was
still open. PR URLs are now remembered per option
(`data/optimizations/<day>/prs.json`, `record_pr()`), so the email keeps
linking an unmerged PR for `PR_REMINDER_DAYS` (7) after it was proposed; a
merged one drops out on its own (the config moved, so the option is no longer
open). An identical pending option that never got a PR is handed back for one
rather than duplicated. When the email shows a proposal but no PR exists, it
says "No pull request is open for this proposal yet" instead of staying silent.

**Opening balance, closing balance and net difference come first**, per user
instruction 2026-10-08 ("on the daily and weekly summary, include opening
trading balance, closing balance and net difference at the very top").
`reporting/balances.py:window_balances()` gives them for a window of ET days:
"balance" is account equity (cash + positions at market), the same measure the
daily-loss guardrail and the portfolio return use. Opening is the equity at the
close of the last session before the window; closing is the equity at the
window's last close, or the live equity when the window includes today,
labelled "as of HH:MM ET" (a summary sent before the 4:00pm close isn't final).
The block heads the daily summary, the Friday weekly report and the Saturday
learning review — ahead of the portfolio-vs-SPY return and, in the learning
email, ahead of the PR link. History comes from Alpaca's daily equity series
(`alpaca_client.get_equity_by_close()`), whose points are stamped 00:00 UTC —
8pm ET the evening *before* the stamped date, so the point stamped 10-07 is
Tuesday 10-06's close — and are re-dated by ET session. A window that starts
before the account existed (the 30-day review) opens at the account's first
recorded balance and says so; an unreachable Alpaca reports "unavailable",
never $0.

**Net result on every executed SELL**, per user instruction 2026-10-08 ("the
summary email (both daily and weekly) must include the net increase or
decrease for all sell orders executed"). `reporting/sell_results.py` walks
Alpaca's filled orders (`alpaca_client.get_filled_orders()`, the account's
whole fill history) oldest first with an average-cost basis per symbol — a BUY
updates the running average, a SELL realizes (fill price − average cost) ×
qty — and the daily summary, the Friday weekly report and the Saturday
learning review each list every SELL that filled in their window (ET calendar
days) with its fill price, average cost, net $ and %, auto/human source, and a
total labelled "net increase"/"net decrease". It deliberately does **not** use
`data/trades/` for fills: those records are written at submission as
`pending_new` with no fill price and never updated, which is why the weekly
"Realized P&L" read $0.00 with every order "pending" until now (the walk was
checked against Alpaca's own open positions: quantities and average costs
match). The weekly report's and review's `realized_pnl` now comes from the
same fills, with the old trade-file calculation kept only as the fallback when
Alpaca can't be read. "Exclude, don't fake": a SELL with no earlier fill to
establish a cost basis is listed but kept out of the total and counted; sells
not yet filled are counted and excluded; an unreachable Alpaca says
"unavailable", never $0.

**The daily summary is generated after the close**, per user instruction
2026-10-08 ("move the daily summary to be generated after market closes, so
return and outcomes recorded are final for the day. Schedule it at 4.30 pm
et"). It used to go out from the `pre_close` run (15:45, finishing ~15:55),
five minutes before the close, so the day's return, the SPY comparison and the
journal outcomes were all intraday. The whole end-of-day wrap-up — marking
outcomes, the daily report, `optimizations propose`, `daily-summary`, the
pending-approvals reminder, the Friday weekly report, and the snapshot commit —
now runs in a separate **`post_close` routine at 16:30 ET** on weekdays
(`routines/trading_checkpoints.md`); `pre_close` is a plain checkpoint. Making
"final" true needed three code changes, not just a schedule:
- **Outcomes are priced at the close.** `journal._measurement_price()` uses the
  day's closing daily bar once the session is over (`price_basis: "close"` on
  the outcome), because an after-hours quote can be stale or very wide on a thin
  ticker; it falls back to the quote mid only with no bar (`"quote_mid"`).
- **The SPY comparison is the same session.** `get_market_return_pct(day=...)`
  returns that session's close against the previous one, and None if either bar
  is missing. Before, "the latest bar" at 3:55pm could be the previous session's
  move, set against today's portfolio return.
- **The portfolio return is the day's.** For an earlier day it comes from the
  recorded closes (`window_balances()`); for today, live equity vs. the prior
  close, which after 4:00pm is the closing equity (Alpaca marks positions at the
  last trade, so a thin name with extended-hours prints can differ slightly from
  the official 8pm ET history point).
`_as_of_note()` now says "Figures as of HH:MM ET, after the 4:00pm ET close"; a
run before 16:00 (an ad hoc run) still says "before the 4:00pm ET close, so
today's return and outcomes are not final". `post_close` starts from a fresh
clone of `main`, so it sees what each checkpoint merged — if a checkpoint's
persist PR failed, that checkpoint is missing from the summary.

`trading-agent weekly-report` builds `reporting/report_builder.py`'s weekly
markdown rollup (`reports/weekly/<year>-W<week>.md`) *and* emails/SMS it —
`build_weekly_report()` itself only ever wrote the file; nothing sent it
anywhere before `notify_weekly_report()`. No separate scheduled trigger for
this: the `trading-report` skill runs it from the `post_close` wrap-up on
Fridays only (the last routine of the trading week, after the final close),
reusing the existing Mon-Fri `post_close` schedule rather than adding a new
automation object for a once-a-week job. Its "Proposed model/config improvements" section lists
each still-open optimization option (`optimizations.open_options()`: not yet
applied or dismissed, and still valid against today's config) with
clickable Apply/Dismiss links to the Optimization Ticket page, per user
instruction 2026-10-02. The email carries an HTML rendering of the markdown
(`_markdown_to_html()`) so those links are clickable, not raw `[text](url)`.

## Human-approval notifications (plan §8/§12)

Two, deliberately different in cadence (plus a third for the case where the
checkpoint itself doesn't run — see "Halted checkpoints" below):

1. **Immediate, per checkpoint** — `notify_digest()` (`notify/approval_gateway.py`),
   called from `orchestrator.run_checkpoint()` right after scoring. Every time
   a checkpoint produces an actionable (BUY/SELL) recommendation, the
   configured email/SMS channel gets it the same run — there's no delay
   between "a recommendation needing a decision exists" and "a human is told."
2. **Daily reminder for anything still undecided** — `trading-agent approvals
   remind` (`notify.approval_gateway.notify_pending_reminder()` /
   `pending_approvals_today()`), run once from the `post_close` `trading-report`
   wrap-up. Sweeps all 4 checkpoints' recommendations for the day, not just
   `pre_close`'s own, and reports two groups: still within the approval
   window (genuinely actionable right now) and expired with no decision ever
   recorded (no longer approvable — shown so nothing silently vanishes from
   view rather than filtered out, since the default 2-hour window means a
   `pre_open` recommendation is routinely already expired by the time this
   runs). Silent (sends nothing) when nothing's outstanding — this is a nudge,
   not a daily status ping.

`notify_digest()` also caps how many actionable recommendations it *headlines*
at `risk_limits.yaml -> portfolio.max_new_proposals_per_checkpoint`, ranked by
confidence, so a mover-heavy checkpoint surfacing a dozen actionable calls
doesn't read like a dozen equally-urgent texts (the subject line notes
`(top N of total)`). This is a display cap only — every recommendation is
still written to `data/recommendations/` regardless; unset/zero means no cap.

**Crisp and actionable-only**, per user instruction 2026-09-30: `notify_digest()`
now only ever shows actionable (BUY/SELL) items, drops any recommendation with
a blank `rationale` (a research call that technically succeeded but produced
no usable summary — "no analysis info" is skipped, not shown as an empty
entry), and never mentions `failed_tickers` (research errors — not actionable,
already visible in that checkpoint session's own console output) in the
email/SMS body at all. A checkpoint with nothing actionable, nothing
auto-applied, and no data-quality alert now sends **nothing**, on either
channel — same "silence is fine on a quiet run" convention
`notify_pending_reminder()` already used. The email also carries a
mobile-friendly HTML rendering (`notify/html.py` — inline styles only, no
external CSS/webfonts, so it renders consistently in Gmail/Apple Mail on a
phone) alongside the plain-text body `senders.send_email()` already sent;
plain text remains the fallback for clients that strip HTML.

**Halted checkpoints send an email**, per user instruction 2026-10-05
(after `market_open` ended in about a minute that day with nothing saved and
nothing sent). Every notification above is silent on a quiet run, so a
checkpoint that halted before researching anything — `run_checkpoint()`
raising `RoutineHalted`, today only `guardrails.daily_loss_reason()` (the 2%
daily loss cap, or its fail-closed "Cannot verify ... refusing to proceed
blind" variant when Alpaca can't be read) — looked exactly like "nothing
actionable." `notify_checkpoint_halted()` now emails (and SMS, if enabled) "the
<checkpoint> checkpoint HALTED and did not run", with the reason and what
that means, and writes `data/recommendations/<day>/halt_<checkpoint>.json`
(committed by the snapshot, never read as recommendations). The daily summary
lists the day's halts under "Halted checkpoints". Gated by
`notifications.checkpoint_halt_enabled` (default `true`; `false` is the
one-line revert, the record is written either way). A failing notification
or record write never masks the halt itself — `run_checkpoint()` still
raises `RoutineHalted`. Not covered: a checkpoint that dies on an unexpected
exception or a cloud session that ends early (the 10-05 `market_open` cause is
unknown); those still leave no trace.

## Weekly learning review (new routine, Saturdays)

Per user instruction 2026-10-02 ("set up a weekly learning routine that
will evaluate all trades, portfolio status, trade orders not placed and
opportunities lost. This should feed and optimize for following week runs.
Email should be sent out based on analysis, what recommendations were made
and why. Set this job to run every Saturday 6am"): a fifth scheduled
routine — see `routines/weekly_learning_review.md` for the full spec and
how it's set up — distinct from the four weekday checkpoints and from the
Friday `post_close` weekly report, firing once a week on Saturday morning
when the market's closed.

**Rolling 30-day analysis window**, per (the same day's) follow-up user
instruction ("look broader into last 30 rolling days to ensure analysis and
predictions are more accurate"): the routine still *fires* weekly
(Saturdays), but `build_weekly_learning_review(as_of, lookback_days)`
analyzes `lookback_days` rolling calendar days ending at `as_of` (default:
today) — not the 7-day Monday-start calendar week `build_weekly_report()`
uses. `lookback_days` defaults to `agent_config.yaml -> reporting.
weekly_learning_review_lookback_days` (30) when not passed explicitly, via
the new `reporting:` top-level config section (distinct from `scoring_weights`/
`notifications` — these are report-shape parameters, not scoring or risk
ones). The point of widening it: a single light week was too thin a sample
for the refusal-category and missed-opportunity patterns below to mean
much — 30 rolling days gives them more to work with without changing how
often the email actually goes out. `trading-agent weekly-learning-review
--as-of YYYY-MM-DD --lookback-days N` overrides either for an ad hoc run;
the review's own `window_start`/`window_end`/`lookback_days` fields (and
the email subject/report header) always say exactly what window produced
the numbers, so this is never silently inconsistent with a shorter/longer
run.

`reporting/report_builder.py:build_weekly_learning_review()` /
`notify/approval_gateway.py:notify_weekly_learning_review()`
(`trading-agent weekly-learning-review`) cover, over that window:

- **Trades evaluated** — realized P&L (confirmed fills) over the window and
  a live unrealized P&L snapshot, reusing `_realized_pnl()`/`_unrealized_pnl()`
  from `build_weekly_report()`.
- **Portfolio status** — a live equity/cash/buying-power snapshot plus open
  position count, as of when the routine runs.
- **Trade orders not placed, and why** — unlike every other report here,
  this one also looks at actionable (BUY/SELL) recommendations with NO
  trade behind them at all, split by why: never decided (expired with no
  human response — these never even reached `data/journal/`, so the
  improvement loop never learned anything from them), approved but never
  submitted (a human recorded an approval but never ran `trading-agent
  execute` — approval and execution are deliberately separate steps, see
  `.claude/skills/trading-trade`), human-rejected, and auto-apply-refused
  (`execute/auto_pilot.py`'s persisted attempt log), broken down by which
  guardrail refused it (`_categorize_refusal()` matches each attempt's
  refusal string against the fixed phrases `guardrails.py` actually raises).
  Three accuracy rules, all from checking the first live run (2026-10-02)
  against the raw data: (1) an `approve` decision tagged `terms.source:
  "auto"` with no trade and no attempt record is its own bucket,
  `auto_outcome_unlogged` — `auto_apply()` records its approval *before*
  submitting, so these are auto-apply attempts from before
  `_persist_attempt()` existed, never a human who forgot to run `execute`
  (the first run blamed 32 of them on the human; all 74 approvals in that
  window were auto). (2) Attempt-log counts (status totals, refusal
  breakdown, the stale-refusal note) are always labeled with how much of
  the window the log actually covers (`attempt_log_span`, e.g. "3 of the
  last 30 days, since 2026-09-30") — logging started mid-history, so those
  counts can cover far less than the 30 days the rest of the report does.
  (3) A checkpoint re-run the same day appends a duplicate recommendation;
  each (day, checkpoint, ticker) is counted once, so "executed" can never
  exceed the actual trade count.
- **Opportunities lost or avoided** — a hindsight price check
  (`_missed_opportunity_counterfactuals()`) on a sample of those unexecuted
  calls (deduped by ticker, highest confidence first, capped at
  `MAX_MISSED_OPPORTUNITY_LOOKUPS` live quote lookups): current price vs.
  the recommendation's own `reference_price`, reusing the same comparison
  `journal.mark_outcomes()` does for a decided-and-journaled call.
  Deliberately two-sided — `would_have_helped` is reported both ways, not
  just the cases that make skipping a trade look like a mistake, same
  honesty the earlier 2026-09 stale-recommendation counterfactual chat
  analysis insisted on (a modest, non-uniform result, not every blocked
  trade a missed win). A candidate with no reference price or no live quote
  is excluded, not guessed at — same "exclude, don't fake" convention as
  every scoring component in this project.
- **Signal performance + weight proposals** — the exact same
  `recommendation_engine.propose_weight_adjustments()` output
  `trading-agent propose-weights` already prints, plus the scoring weights
  actually in effect right now. "Feed and optimize for following week runs"
  means exactly what it means everywhere else in this codebase (plan
  §6.3): surfaced for a human to read and decide on. **This routine never
  writes `config/agent_config.yaml` or `config/risk_limits.yaml`** — same
  hard rule as every other proposal mechanism here. `propose_weight_adjustments()`
  (and `_learning_outcome_note()`, which mirrors it) only compares signals
  with at least `MIN_OUTCOMES_PER_SIGNAL_FOR_PROPOSAL` (10) measured
  outcomes each, and says "not enough outcome history" otherwise — the first
  live run proposed cutting `sentiment`'s weight on 3 outcomes per signal,
  where one call moves a hit rate 33 points. This applies to the daily
  summary's proposals too, since both read the same function.
- **Other observations** (`_config_tuning_notes()`) — qualitative,
  data-grounded notes citing the window's actual counts (e.g. "N of M
  auto-apply refusals over the last 30 days were stale-recommendation
  blocks — current `execution.max_price_drift_pct` is X%"), never a config
  change applied by this function.

Writes `reports/learning/<window_end>.md` (tracked in git, same as
`reports/weekly/` and `reports/daily/` — dated by the window's end rather
than an ISO week number, since the window is no longer Monday-aligned) and
emails/SMS's it in one step, with a styled HTML rendering alongside the
plain-text body, same convention as the daily summary. Gated independently
by `notifications.weekly_learning_review_enabled` (default `true`) —
`false` keeps every other notification unaffected, no code change needed.

**The report goes through a PR the user merges**, per user instruction
2026-10-03 ("pr should be included as clickable link in email with details
so I can review and approve"; the first scheduled run, 2026-10-03, had
silently produced nothing at all). The scheduled routine runs
`weekly-learning-review --no-send` (writes the report + options, snapshots
the review under gitignored `data/processed/`), commits, pushes and opens a
PR but **never merges it**, then runs `weekly-learning-review --send-saved
--pr-url <url>`, which emails that exact snapshot with a "Review & approve
this report" button leading the email. Merging is what puts the options file
on `main`, so an Apply click stays pending until then. The routine must say
"WEEKLY LEARNING REVIEW DID NOT RUN" on its first line if it can't start
(see `routines/weekly_learning_review.md`). Plain `weekly-learning-review`
(no flags) still builds and emails in one step for interactive use.

**One-click optimization options**, per user instruction 2026-10-02 ("the
email to have a clickable optimization options for incorporating into the
agent ... right now it seems passive"). This is a deliberate exception to
"proposals are never applied automatically" above. A config change still
only happens on a human's explicit click, but a scheduled routine, not the
human, then carries it out. How it stays bounded:

- `optimizations.py:build_options()` turns the review's findings into exact
  config changes, each gated by a minimum-evidence bar: shift 0.05 of
  scoring weight from a weak signal to a strong one (10+ outcomes per
  signal, >15pt hit-rate gap); raise `execution.max_price_drift_pct` by 1
  (10+ logged refusals, 50%+ stale); lengthen
  `operational.approval_expiry_hours` by 1 (10+ recommendations expired
  undecided). Each is saved to `data/optimizations/<date>/options.json`
  and flagged `loosens_guardrail` when it does.
- The email leads with them. Each gets Apply/Dismiss buttons linking to the
  Optimization Ticket page (`notifications.optimization_ticket_artifact_url`).
  A non-loosening option is one click. A loosening one is labeled "Review &
  apply (loosens a guardrail)", and the page keeps Apply disabled until the
  viewer ticks an explicit acknowledgment. The click lands in the page's own
  database; null URL turns buttons off and the email shows the apply
  command instead. Links carry only a short anchor,
  `#<option_id>.<apply|dismiss>[.loosens]`: the viewer only forwards a
  plain anchor to the page, and a first version that packed the whole
  option into a ~900-character fragment arrived empty. The Saturday routine
  loads each week's options into the page's `options/` collection so it can
  show the full change. Without that the page still works from the anchor,
  showing the option id and pointing back to the email.
- `trading-research`'s "Apply clicked optimizations first" step pulls clicks
  in at the start of every checkpoint and runs `trading-agent optimizations
  apply|dismiss`, then commits `config/` + `data/optimizations/` like any
  other snapshot.
- `apply_option()` is where the limits live, in code, not config: only
  settings in `CLICKABLE_SETTINGS`, each within fixed bounds; the option is
  re-read from `data/optimizations/`, never from the click payload; refused
  if the config moved since it was proposed; weights must still sum to 1.0;
  a loosening option is refused without `--acknowledge-loosening`, which the
  routine passes only when the click recorded the acknowledgment. YAML is
  edited in place, comments intact, and every apply/dismiss is logged to
  `data/optimizations/`. The kill switch, `allow_live_trading`,
  `auto_apply.enabled`, the options/short bans, and the position and loss
  caps are not in `CLICKABLE_SETTINGS` and can never change this way.
- `trading-agent optimizations list|apply|dismiss` does the same by hand.

## Approval + execution (hard requirement, plan §8)

`execute/order_manager.py:submit_approved_order()` is the only sanctioned
path to an Alpaca order in this codebase. It refuses unless, in order:
1. `config/risk_limits.yaml -> operational.trading_enabled` is `true` (kill switch).
2. A `data/approvals/<date>/decisions_<checkpoint>.json` record exists for
   that ticker+checkpoint with `decision: approve`.
3. That approval hasn't expired (`approval_expiry_hours`).
4. The requested qty matches the approved qty within 1%.

**Orders are DAY limit orders, not market orders**, per user instruction
2026-10-10 (after FVNNU, 2026-10-09: auto-apply sized 136 shares off a ~$16.14
pre-market midpoint at 8:53am ET; the market order sat until the 9:30 open and
filled at **$149.96**, about -$17k, a -19.6% day that tripped the 2% loss halt
for the rest of the day). `guardrails.entry_limit_price()` runs in
`submit_approved_order()` just before the size cap: a BUY's limit is
`ask * (1 + execution.limit_slippage_pct/100)` (1%), so the fill can never cost
more than that, and the 5% position cap is evaluated at the limit price. A BUY
is also refused on a one-sided quote or a bid/ask spread wider than
`execution.max_spread_pct` (5%), and fails closed when the quote can't be read.
Consequence to know about: a gap above the limit means the order simply doesn't
fill (it expires at the close) rather than filling at any price. SELLs stay
market orders (`limit_orders_for_sells: false`) because an exit that doesn't
fill leaves the loss open. `execution.order_type: market` is the one-line
revert. Not covered: the quote used for sizing and the spread check can itself
be stale pre-market; the limit bounds the damage, it doesn't make that quote
good.

**Which quote, since 2026-10-22.** This Alpaca data plan's real-time quote is
IEX only, one exchange whose book is often far wider than the market's: on
10-22 IEX showed AMD at $486.59/$529.39 (8.4%) and TXN at 11.8% while the
consolidated (SIP) quote showed 0.03% and 1.0%, and both BUYs, the only real
signals that week, were refused. Real-time SIP is refused on this plan; the
15-minute-delayed SIP quote and the IEX last trade are not. So the spread is
judged on the **delayed consolidated quote** (`execution.spread_quote_feed:
delayed_sip`; `iex` reverts; falls back to IEX if the delayed quote can't be
read), and the BUY limit, the sizing price and the stale-check price use the
**IEX last trade when it is under 15 minutes old**
(`alpaca_client.get_live_price()`, `reference_price_source: "live_trade"`),
else the IEX ask/midpoint as before, else the delayed ask. A limit is a cap: the
order fills at the best available price up to it. A thin name is still refused:
MGLD's consolidated spread was 16.4%.

The one other order path is `execute/protective_stops.py`: a GTC stop SELL for a
momentum pick, sized to the shares held (it can never open a short), placed via
`alpaca_client.submit_stop_order()`. It is an exit resting at the broker, so it has
no approval record; each placement is logged to `data/trades/<day>/protective_stops.json`.

`allow_live_trading` in the same file is a second, independent guard —
`data/alpaca_client.py:trading_client()` refuses to even construct a client
if it's `true`; flipping it is deliberately not sufficient on its own.

## Auto-apply (opt-in exception to the human-approval requirement)

**Read this before changing anything below it.** The line at the top of this
file — "it never executes without a human approval record on disk" — has one
deliberate, config-gated exception: `execute/auto_pilot.py:auto_apply()`,
wired into `orchestrator.run_checkpoint()`. It exists because a paper-trading
account was explicitly set up to run unattended; it does not relax anything
about how an order actually gets checked, and every toggle below is a
one-line revert with no code change.

**How it stays honest about what it is:**
- Off unless `risk_limits.yaml -> operational.auto_apply.enabled` is `true`.
  `false` is the complete revert — `run_checkpoint()` then behaves exactly as
  the rest of this document describes, unconditionally.
- When on, it picks the highest-confidence actionable (BUY/SELL) recommendations
  from *this* checkpoint, up to `max_trades_per_day` **shared across all 4
  checkpoints for the day** (re-read from `data/trades/` fresh each call, not
  reset per checkpoint) — 5 by default. It walks the whole confidence-ranked
  list until that many orders are actually *submitted*: a refused or skipped
  candidate no longer uses up a slot a lower-ranked one could have filled
  (previously only the top N were ever tried). A BUY on a symbol whose held
  market value is already at `max_position_pct_of_portfolio`
  (`_symbols_at_position_cap()`) is dropped before any attempt — it can't
  place even one share, and was refused every checkpoint (MGLD/AIFF, week
  to 2026-10-02). Best-effort: an unreadable account means no pre-filter,
  and `position_size_reason()` still refuses at submission.
- Candidates the daily cap kept it from trying are logged, not dropped
  (2026-10-05 review): once the day's orders were used up, `auto_apply()`
  returned before touching a single candidate and left no trace — five
  `pre_open` SELLs filled the cap that day, and `pre_close`'s three BUYs
  (IREN, PDSB, SDEV, 85–100 confidence) looked in every report like calls
  that were simply never picked. `_record_capped()` writes each untried
  BUY/SELL (ranked, one per ticker) to the attempt log with status
  `capped` and a reason naming the cap, both when the cap was already used
  up on entry and when it's reached partway down the ranked list. Persisted
  only: the return value, and so the per-checkpoint digest, is unchanged.
  `capped` is neither a refusal (no guardrail judged it, so it isn't in the
  refusal breakdown) nor a size skip. The daily summary collapses them to one
  row per checkpoint; the weekly review counts them separately, runs the
  hindsight check on them ("auto-capped: daily trade limit"), and — because
  they now have an attempt record — no longer files them under "never
  decided", which had inflated the evidence for lengthening
  `approval_expiry_hours`.
- It writes its own `data/approvals/` decision — tagged `terms.source: "auto"`
  — then calls the exact same `submit_approved_order()` a human's approval
  would. Every guardrail still runs: `trading_enabled`, the options ban, the
  5% position cap, the no-short-sale rule, the daily-loss halt. This module
  adds no new bypass; it only automates who clicks approve.
- Every submitted order is tagged `source: "auto"` in `data/trades/`, next to
  `"human"` for everything else — the audit trail never blurs the two.
  `list_pending()` correctly stops showing a ticker once auto-applied, same
  as it would for a human decision, because it *is* a decision, just not a
  human's.
- Qty comes from `suggested_size_pct_of_portfolio` (see below), converted to
  whole shares at the current quote — never rounds up. For a SELL, that qty
  is additionally capped at what's actually held
  (`auto_pilot._held_qty()`) — `suggested_size_pct_of_portfolio` is a
  fresh-position-sizing target with no idea how much of the ticker exists,
  so uncapped it almost always exceeded a real holding and got refused by
  `short_sale_reason()` as an attempted short. That silently defeated the
  continuous-position-monitoring stop-loss/take-profit SELLs below —
  confirmed live 2026-09-28, where GRMLW/ABLVW/APUS all correctly scored
  SELL on a stop-loss breach and every auto-apply attempt on them was
  refused, so the losses just kept compounding. A BUY is unaffected — held
  qty is irrelevant to opening or adding to a position, only to closing one.
- One candidate failing (a guardrail refusal, an Alpaca error) is recorded as
  that candidate's own outcome and never stops the rest, and never raises
  into `run_checkpoint()` — a broken auto-apply run must not also break
  research/scoring/notification for the checkpoint.
- Every submitted trade is also journaled (`journal.record_entry()`, the same
  call the human `trading-agent journal` path makes), tagged with the
  recommendation's own component scores and, when present, its sell-pressure
  reasoning. Auto-apply used to bypass this entirely — `historical_hitrate()`
  and `propose_weight_adjustments()` learn from `data/journal/`, and with
  auto-apply doing most of the actual trading, skipping the journal meant the
  learning loop was blind to most of what the system does. A journal write
  failure is caught and logged, never turned into a submission error — the
  order already went through; only the audit note failed.

Turning `enabled` back to `false` is sufficient and complete: nothing else
needs to change, and no auto-approved history is rewritten or hidden by it.

**Confidence-scaled position sizing** (`recommendation_engine._suggested_size_pct()`,
gated by `position.confidence_scaled_sizing`, default `true`): a
just-over-the-floor call sizes at `min_position_pct_of_portfolio` (the
floor), scaling linearly up to `max_position_pct_of_portfolio` (the cap) at
confidence 100 — this feeds both auto-apply's qty and the
`suggested_size_pct_of_portfolio` a human sees when deciding their own qty.
The floor is `min_confidence_to_buy` for a BUY, `min_confidence_to_notify`
for a SELL (see "Minimum confidence to buy" below) — a BUY can never score
below its bar, so sizing it from that bar (not the lower notify threshold)
is what actually spans floor-to-cap instead of compressing every real BUY
into the top sliver of the range. `false` reverts to the original flat
behavior: always exactly the cap for any actionable recommendation,
confidence-blind.

## The 80/20 allocation, the experiment account and the 2026-12-05 fixes

Per user instruction 2026-12-05 ("80/20 with MTUM, implement 1-6", after a review
of the account against SPY). The account was -27.7% since 9/17 against SPY -3.1%,
all of it before the 10-16 fixes; since then it beat SPY (-0.95% vs -3.15% to
12-03), but only because it held ~38% cash with a defensive tilt (it captured ~41%
of SPY's moves both ways), and its picks trailed simple low-volatility ETFs. A
2017-2026 test on survivorship-free ETFs found nothing that beat SPY in every
12-month window; 80% SPY / 20% MTUM beat it in 7 of 10 years with a worst
12-month lag of 4.7 points, where the old 35/35/30 split lagged it in 76% of
12-month windows. Nothing here can guarantee beating SPY.

**Target allocation** (`execute/allocation.py`, `risk_limits.yaml -> core`). At
`core.checkpoint` (pre_close) it sells holdings outside the target, waits for those
fills, then buys toward target from cash on hand (never margin): the core (SPY,
80%, band 3) first, then the satellite. Every order goes through
`submit_approved_order()` with a decision tagged `source: "allocation"` (bucket
`allocation`), so every guardrail applies; the technical re-check is skipped
(bought to a target or on rank, not on a signal). It never trims a fund over
target. A daily-loss halt lets its sells run and holds its BUYs. The satellite,
`core.satellite.mode`:
- `etf` (main account): MTUM at 20% (cap 22%). The account holds no individual
  stocks: the first pre_close run sells the ones held and buys SPY and MTUM in one
  go (`max_order_pct_of_portfolio: 80`). A scored BUY is refused
  (`guardrails.allocation_buy_reason()`, HOLD with `blocked_allocation` at scoring),
  and the checkpoints research nothing new: only stocks still held outside the
  allocation are scored, for their stop-loss.
- `momentum` (experiment account): once a month (the first run in a new ET month,
  `data/allocation/momentum_state.json`) the 54-name liquid universe is ranked on
  12-1 momentum from adjusted bars; the top 5 are held at 4% each and a held pick
  stays while it ranks in the top 10. Between rebalances a stopped-out slot stays in
  cash. Research is a veto, not the buyer: a candidate is skipped for the earnings
  blackout, a failing entry-quality reading, the re-entry cooldown, or bearish
  headlines (sentiment <= 0.25 on at least 2 keyword hits). Each pick gets a GTC
  stop at the broker 12% under its entry (`execute/protective_stops.py`, synced
  every run, cancelled before a sale). 12%, not the scored strategy's 4%: on
  monthly-held picks a 4% stop was the worst setting tested (147 stop-outs, about 9
  points a year below no stop); 12% kept most of the return and trimmed the worst
  drawdown.
- `signals`: the original scored stock-picking; only the core is topped up
  (`core_holding.core_rebalance()`). This is the revert, with the old numbers
  (midday, 35/5/10/40/35).

**Experiment account** (`TRADING_PROFILE=experiment`, `config.py`). A second paper
account runs the same core with `mode: momentum`, so the agent's picks are measured
against MTUM with real fills. `config/profiles/experiment/*.yaml` is merged over the
base config (its own keys, `auto_apply` off, `max_daily_trades: 8`); its data and
reports live in `profiles/experiment/`; `data/reference/` (Yahoo cache) is shared.
It runs as step 2 of the main `pre_close` routine, which has the repository attached
(a separate 15:55 routine could not push; `routines/trading_checkpoints.md`). Its emails are prefixed
`[experiment]`, and the main daily summary lists every account against SPY, today
and since `reporting.comparison_since` (`reporting/comparison.py`; an unreadable
account says unavailable).

**The fixes that came with it**, each a one-line revert:
- **Split-adjusted bars** (`alpaca_client.BAR_ADJUSTMENT = Adjustment.ALL`). Raw bars
  showed the 4-for-1 splits of QUAL and MTUM on 11-05 as a -76% crash to the
  technical score, the 52-week trend, the timing check and the entry-quality range.
  `get_closing_price()` stays raw: it is compared with prices recorded on the day.
- **BUYs only at pre_close** (`no_new_buys_at_checkpoints: [pre_open, market_open,
  midday]`). About 75% of SPY's 2017-2026 return came overnight; since 10-16 the
  account's market_open BUYs trailed SPY by 0.9 pt over 10 days, pre_close BUYs beat
  it by 1.3 (16 and 10 trades).
- **Earnings blackout** (`execution.earnings_blackout`, `guardrails.earnings_blackout_reason()`):
  no new BUY from 5 trading days before to 2 after a report, at scoring and at the
  order gate. 6 of the 7 stop-outs from 10-16 to 11-18 were bought around a report.
  Dates from Yahoo (`market_data.get_earnings_dates()`, cached 7 days in
  `data/reference/`); an unknown date does not block. Funds are exempt.
- **Closed markets** (`execution.skip_closed_sessions`, `guardrails.market_session_reason()`):
  a checkpoint skips a holiday (all four ran on Thanksgiving 11-26) and, on a
  half-day, anything after the early close; `daily-summary` skips a holiday. Reads
  Alpaca's calendar; fails open when it can't (a holiday run only places orders the
  market rejects).
- `trading-agent allocation status` shows current vs target; `allocation stops`
  syncs the broker stops by hand.

**Limits, stated plainly:** the 80/20 split and MTUM's edge come from one decade
dominated by US large-cap tech, and MTUM's edge over SPY was small (15.0% vs 14.5% a
year) with sharp reversals possible; the momentum picks' backtest used today's
54-name list, so its absolute returns are inflated by hindsight; the research veto
rests on a keyword lexicon whose sentiment was right 35% of the time; the account
now takes ~100% of SPY's down days, so the 2% halt will trip on a large index drop;
paper trading only.

## Go-live validation (late January 2027)

Per user instruction 2026-12-06 ("something sooner to start in late Jan"). Seven
weeks can't show which strategy earns more (a true +2.2%/yr edge looks negative
over 33 trading days about 36% of the time), so the choice rests on the ten-year
evidence and the go-live rule was fixed before any result,
`agent_config.yaml -> validation`: on 2027-01-22 go live with the main account's
80% SPY / 20% MTUM if every check passes and the last 20 trading days were clean;
fallback 100% SPY; the agent-picks account is not a candidate before 2027-12-07.

- `reporting/validation.py` / `trading-agent validation` builds the weekly
  scorecard for every account: scheduled runs, orders filled, fill price vs the
  quote midpoint (10 bps), unexpected orders, allocation errors, holdings vs the
  recipe, broker-side stops, emails delivered, and the main account's tracking
  error against 0.8 SPY + 0.2 MTUM (1%/yr). Returns are shown with a 90% interval
  and never decide. The tracking error compares price returns on both sides (2026-12-21):
  split-adjusted fund closes, and dividend cash (`alpaca_client.get_dividend_cash()`)
  taken out of the account's return on its pay day. Alpaca drops a dividend from
  equity on the ex-date and pays it weeks later, so against total-return closes
  SPY's 12-18 ex-date read as tracking error and failed the 12-19 scorecard
  (1.69%/yr; 0.31% measured this way). `routines/validation_scorecard.md` has the full table. It
  replaced the weekly learning review on the Saturday trigger.
- **Run log** (`run_log.record_run()`): every `run_checkpoint()` records
  `ran|skipped|halted|error` in `data/runs/<day>/checkpoint_<name>.json`, so a
  missed run is visible; a quiet allocation run otherwise leaves no file at all.
- **Send log** (`senders._send_logged()`): every email/SMS attempt, success or
  failure, goes to `data/notifications/<day>/sent.json` (channel, subject, error;
  never the body).
- Both logs are committed with the checkpoint and post_close snapshots.
- Once the first 80/20 rebalance is verified, the main account's pre_open,
  market_open and midday checkpoints have nothing left to do and are turned off
  (their scheduled tasks disabled, not deleted); `pre_close` and `post_close`
  remain. Re-enabling them is all a revert to `satellite.mode: signals` needs.

## Fundamentals, blank-check units and warrants (scoring/fundamentals.py, instruments.py)

Per user instruction 2026-10-10 ("fundamental and hit rate ... should be
sourced ... what protection can be used for blank check units"). Before this,
`fundamental` was hard-wired to `None` for every ticker.

- **Operating companies:** `fundamental_score()` scales yfinance's profit margin,
  revenue growth, ROE, debt/equity and P/E linearly between the floors/ceilings
  in `agent_config.yaml -> fundamentals.ranges` and averages them. `None` (the
  component is dropped and the weights renormalised) under `min_revenue` /
  `min_market_cap` or with fewer than `min_metrics` readings: yfinance reports
  junk on shells (a 390% ROE on a blank check). `get_fundamentals()` is keyless,
  cached in-process, and a lookup failure never skips the ticker.
- **Hit rate:** `historical_hitrate()` now needs `HITRATE_MIN_OUTCOMES` (5)
  measured outcomes for that ticker. It used to return the rate from 1-2 trades
  (0, 0.5 or 1.0) at a 10% weight. It is the project's own track record, not
  something sourced online, so it stays blank for tickers it has not traded.
- **Instrument class** comes from the symbol alone (`instrument_class()`): a
  5-letter symbol ending U is a blank-check unit, W or R a warrant/right.
  `position.instrument_overrides: {SYM: operating}` fixes a misclassification.
- **Blank-check units** have no operations, so their "fundamental" is the price
  against the trust value (`blank_check.trust_value`, $10): 0.65 at or below the
  trust, sliding to 0.10 at `max_premium_to_trust_pct` (15%) over it.
- **Protections** (`risk_limits.yaml -> blank_check`), at scoring *and* at order
  submission (`guardrails.instrument_reason()`, with `entry_limit_price()` and
  the position cap): a BUY of a **warrant/right** is refused (option-like; this
  project bans options); a BUY of a unit more than 15% over its trust value is
  refused; units size under their own 1% cap instead of 5%. At scoring such a BUY
  becomes `HOLD` with `blocked_instrument` set. SELLs are never blocked, so an
  existing holding can always be exited. Fails closed if a unit's price is
  unreadable. `instrument_class` is recorded on every recommendation.
- **Replay of 2026-10-09 pre_open:** both BUYs (FVNNU, ALISU) are blocked and
  would have scored 72 and 79, under the 85 bar.
- **Limits, stated plainly:** a legitimately announced deal can put a unit well
  above $10 (raise `max_premium_to_trust_pct` or override the symbol); the trust
  value is a flat $10, not the SPAC's actual per-share trust; the common shares
  of a SPAC (4-letter symbols) are not recognised, only the unit/warrant/right.

## Exits are never held back; entries a stop-loss cannot protect are refused

Per user instruction 2026-10-10, after the week of 2026-10-05 realized **-$5.9k**
on 18 sells. The sells were not the loss; they closed it late. Seven names bought
9/25-9/28 (sub-$3 stocks and warrants: GRMLW, DAICW, ABLVW, SOAR, INLF, APUS,
AIFF) had stop-loss SELLs recommended from 9/28-9/29. Until 10/5 the stale-price
check refused them (fixed by #42), and from 10/6 to 10/8 the 5-orders-a-day cap
queued them a day at a time, so they sold at -17% to -48% against a 4% stop. At
the first signal the same names would have lost roughly $1.9k instead of $4.9k.
Three changes, each a one-line revert in `risk_limits.yaml`:

1. **Exits are exempt from the order caps** (`portfolio.exits_exempt_from_daily_trade_cap`,
   default `true`). A SELL only ever reduces a long (`short_sale_reason()`), and the
   caps limit new risk. `daily_trade_count_reason(side)` returns None for a SELL
   and counts only entries; `auto_apply()` tries exits first, never caps them, and
   does not count them toward `max_trades_per_day`. BUYs still stop at the cap and
   the rest are logged `capped`.
2. **The daily-loss halt stops entries, not exits** (`portfolio.halt_allows_exits`,
   default `true`). Past the 2% cap `run_checkpoint()` no longer raises
   `RoutineHalted`: it announces the halt (the email says "exits only"), scores
   only the positions already held (a BUY signal on one is reported `HOLD` with
   `halted_no_new_buys`), and runs auto-apply so a stop-loss SELL can still go out.
   `submit_approved_order()` skips `daily_loss_reason()` for a SELL only; a BUY is
   still refused. On 2026-10-09 three checkpoints did nothing while FVNNU kept
   falling. `false` restores the full stop and the `RoutineHalted`.
3. **Entry quality** (`scoring/entry_quality.py`, `risk_limits.yaml -> entry_quality`,
   `enabled: false` is the revert). A 4% stop only protects a name that moves less
   than 4% between checks; these moved 10-67% a day and gapped 4-20% overnight.
   Measured on the bars already fetched (20-day average of (high-low)/close):
   - a BUY is refused under **$2**, or when the average daily range is over **8%**;
   - a name priced under **$5** or with under **200** daily bars needs confidence
     **92**, not 85;
   - the rest are sized so a normal day's move costs at most **0.30%** of the
     portfolio (`size% <= 0.30 * 100 / range%`; a 7.5% range caps the size at 4%).
   At scoring a failing BUY becomes `HOLD` with `blocked_entry`; the same rule runs
   again at order submission (`guardrails.entry_quality_reason()`, from the
   `reference_price`, `avg_daily_range_pct` and `history_bars` on the
   recommendation; a record without those fields skips the rule, so scoring is the
   main enforcement). SELLs are never blocked. `avg_daily_range_pct` and
   `history_bars` are on every recommendation.

   Replay on the BUYs on record since 9/25: 8 of 10 blocked (DAICW, INLF, SOAR, AIXI,
   VCIG, PFAI, ALISU, FVNNU); MGLD and TSLA, both currently in profit, pass.
   **Limits, stated plainly:** exits still fill as market orders at the open, so an
   overnight gap is still taken at the gap; the thresholds come from one bad week
   and one set of names, so they are a judgment, not a fit; the 92 bar is only as
   good as the confidence score, whose technical and sentiment components hit 45%
   and 28% over the outcomes recorded so far.

## Exit sizing, no pre_open BUYs, and the core holding (2026-10-12)

(The 35/35/30 core-and-satellite split below was replaced on 2026-12-05 by the
80/20 target allocation; see "The 80/20 allocation". `core.satellite.mode: signals`
with the old numbers restores it.)

Per user instruction 2026-10-12, after the 10-12 session (-3.4% against SPY -0.1%,
the account -26.5% since 9/17 against SPY +2.0%, and 91% in cash). Three changes.

1. **A stop-loss exit sells the whole position** (`auto_pilot.is_stop_loss_exit()`:
   a SELL with `position_pnl_pct <= -stop_loss_pct`; `qty_for_recommendation()` returns
   everything held and needs no price). Before, a SELL was sized like a fresh
   position, and the blank-check 1% cap applied to SELLs too, so ALISU sold as 29, 28
   and 7 shares at $17.21, $13.24 and $12.50 over three checkpoints, and INLF in three
   tranches over three days the week before. The unit cap in `_score_tickers()` now
   applies to a BUY only. A take-profit trim or a fresh bearish call on a position not
   down to its stop keeps its suggested size.
2. **No new BUYs at pre_open** (`execution.no_new_buys_at_checkpoints: [pre_open]`,
   empty list reverts). Of the journaled outcomes, every BUY measured from pre_open lost
   (0 of 6 right, -20% on average); they are priced off a thin pre-market quote and fill
   at the open. At scoring the BUY becomes `HOLD` with `blocked_checkpoint`;
   `guardrails.buy_checkpoint_reason()` refuses it again at order submission. SELLs are
   never blocked. The evidence is small (n=6) and the pre_close/midday sample is 3.
3. **Core holding and satellite** (`risk_limits.yaml -> core`, `enabled: false` reverts).
   The active strategy has not shown an edge: technical 40% right live, BUYs 22% right,
   and `trading-agent backtest`-style runs of the real scorer over 3 years trailed
   buy-and-hold on 10 of 11 liquid names (SPY 1.8% vs 21.7% CAGR). So most of the account
   sits in `core.symbol` (SPY) and the active strategy is the capped "satellite":
   - `execute/core_holding.py:core_rebalance()` runs from `run_checkpoint()` at
     `core.checkpoint` (midday) only, never while entries are halted. It buys toward
     `target_pct_of_portfolio` (35) when the core is at least `rebalance_band_pct` (5)
     under, at most `max_order_pct_of_portfolio` (10) a day, so it builds over days. BUY
     only: it never sells the core, has no stop-loss, and a trim is left to a human.
   - It goes through `submit_approved_order()` like any order: a decision on disk tagged
     `source: "core"` (checkpoint bucket `core`), the kill switch, daily-loss halt (a halt
     means the core waits), daily order count, DAY limit price and spread check, stale-price
     check. The technical-direction re-check is skipped for the core only (it is bought to
     hold, not on a signal).
   - The core symbol gets its own per-position cap (`max_position_pct_of_portfolio: 40`)
     and is exempt from the sector cap (an index fund is not a sector bet). It is left out
     of the satellite pass entirely: never researched, scored or sold by auto-apply.
   - **Satellite cap:** `guardrails.satellite_exposure_reason()` refuses a BUY that would take
     every non-core position past `satellite_max_pct_of_portfolio` (35). Fails closed.
     Split (set by the user 2026-10-12): 35% core, up to 35% satellite, the rest (30% or more) cash.
   - Attempts are logged to the attempt log and appear in the checkpoint digest and daily
     summary under the core symbol with `source: "core"`.
   **Limits, stated plainly:** the core makes the account track the index, including its
   down days (a -5.7% SPY day at 35% core trips the 2% halt on its own, which then stops new buying);
   the 35/35/30 split and the ramp are a judgment, not a fit; the first tranches buy at
   whatever SPY costs that day; paper trading only.

## Research outages and liquid candidate sourcing (2026-10-21)

Per user instruction 2026-10-21. From 2026-10-16 to 10-20 Perplexity returned
401 and Yahoo rate-limited this server (HTTP 429 on its cookie endpoint), so
every ticker failed research, every run recorded "0 recommendations", nothing
said why, and the stop-losses on the positions held (MGLD, TSLA) were not being
checked. The week before, about 200 recommendations from the raw movers produced
no BUY at all, because the entry filter refuses almost every mover.

- **Yahoo without the rate limit** (`data/market_data.py`): headlines come from
  Yahoo's public RSS feed (no cookie, not rate-limited when the cookie endpoints
  were), then Alpaca's news API (`alpaca_client.get_news_headlines()`, existing
  Alpaca keys, no new credential). Sector and fundamentals (yfinance `.info`,
  cookie-based) are cached in the **tracked** file
  `data/reference/yahoo_reference.json` (sector 30 days, fundamentals 7) so a
  fresh routine clone doesn't look every ticker up again, calls are spaced
  `YAHOO_MIN_INTERVAL_S` apart and retried once after a back-off on "too many
  requests", and a failed lookup falls back to the stale cached value. The
  routines commit `data/reference/` with their snapshot.
- **Held positions are monitored without research**
  (`position.monitor_held_without_research`, default `true`): a held ticker whose
  research fails is still scored on bars and P&L (sentiment and catalyst `None`),
  carries `research_unavailable`, a non-blank rationale saying so, and is
  `HOLD` with `blocked_research` if it would have been a BUY. Exits only.
- **Research outage alert** (`notify_research_outage()`): when at least
  `notifications.research_outage_threshold_pct` (50%) of a checkpoint's tickers
  (3 or more) fail research, an email/SMS names the count and up to three distinct
  errors, a record goes to `data/recommendations/<day>/research_outage_<checkpoint>.json`,
  and the daily summary lists it under "Research outages".
  `notifications.research_outage_alert_enabled: false` turns the email off.
- **Degraded research notice** (`notify_research_degraded()`, 2026-10-22): when
  research *ran* but at least the same 50% of tickers were answered by the headline
  fallbacks instead of Perplexity, the checkpoint writes
  `research_degraded_<checkpoint>.json` and emails **once a day** (the first such
  checkpoint) with the Perplexity error, which each fallback result now carries as
  `primary_error` (`research_primary_error` on the recommendation). The daily
  summary lists every degraded checkpoint under "Research quality". 10-22 ran
  entirely on Yahoo headlines with Perplexity returning 401 and nothing said so,
  because no ticker failed outright. An outage is reported as an outage, not also
  as degraded. `notifications.research_degraded_alert_enabled: false` turns the
  email off.
- **Perplexity switched off** (2026-11-01, per user instruction: "disable them
  temporarily via config for future runs until manually reenabled").
  `agent_config.yaml -> research.perplexity_enabled: false`: `research_ticker()`
  no longer calls Perplexity at all and goes straight to Yahoo RSS, then Alpaca
  news; each result's `primary_error` says "Perplexity disabled in config". The
  daily "research degraded" notice is not sent while it is off on purpose; the
  outage alert still fires if the fallbacks fail too. Every call had returned 401
  since 2026-10-16. **Re-enable** by setting it back to `true` once a working
  `PERPLEXITY_API_KEY` is in the environment; nothing else changes.
- **Liquid candidate sourcing** (`scoring/candidates.py`,
  `agent_config.yaml -> candidate_sourcing`, `mode: movers` reverts). New
  candidates come from a curated list of ~54 liquid large caps plus the day's
  movers, screened on daily bars (one multi-symbol Alpaca request) before any
  research: price at least $10, 20-day average dollar volume at least $50M,
  average daily range at most 8%, enough history for the technical score. The
  survivors are ranked by technical score and the top 10 are researched; the
  watchlist, held positions and the core symbol are excluded from the screen
  and added separately. On 2026-10-21 55 of 94 symbols passed, but only 1 of the
  day's 40 movers. It decides what gets looked at, not what gets bought: every
  name still goes through research, scoring, the entry filter and the guardrails,
  and the ranking signal has been right 40% of the time.

## Sector-cap fixes and the re-entry cooldown (2026-10-30)

Per user instruction 2026-10-30, after the week to 10-29 (the active slice's first
profitable week: +$600 realized on four take-profit sells).

- **Sector cap (two bugs).** AAPL, CVX and V were refused 5+ times as
  "Unclassified sector over 30%". (1) Yahoo had returned them once without a
  sector (a partial `.info` response), and `get_sector()` cached that "no sector"
  for 30 days. Now an empty sector is cached only when Yahoo says the symbol is a
  fund (`quoteType` ETF/MUTUALFUND/INDEX, e.g. SPY); for a stock it is treated as a
  failed lookup, not cached, and retried next time (a stale real sector is kept
  meanwhile). The four cached empties were cleared from
  `data/reference/yahoo_reference.json`. (2) The SPY core (34% of the account, no
  sector) was counted in the "Unclassified" bucket, which alone put that bucket
  over the cap. The core's value is now left out of every sector's total in
  `sector_concentration_reason()`, not only exempt from its own check.
- **Re-entry cooldown** (`guardrails.reentry_cooldown_reason()`,
  `execution.reentry_cooldown_days: 3`, `0` turns it off): no BUY of a ticker for 3
  trading days after it was sold, unless the price is back below that sale's fill
  (`reentry_below_exit_allowed: true`). AMD was taken profit on at $559.11 on
  10-27, bought back at $562.96 that afternoon and at $568.85 on 10-29, and was
  $527 that evening. Replayed on the real fills, both re-buys are refused. Checked at
  scoring (the BUY becomes `HOLD` with `blocked_reentry`) and again in
  `submit_approved_order()`. Reads Alpaca's fills, so it fails closed when they
  can't be read; weekdays count as trading days (holidays are not excluded).

## Timing check: is now the right price, or better to wait? (scoring/timing.py)

Per user instruction 2026-10-10 ("before deciding to BUY or SELL ... review the
price based on last 1 week, 1 month and determine if it is better to wait").
`timing_check()` runs in `_score_tickers()` on the bars it already fetched and
puts a `timing` block on every recommendation (verdict `proceed`/`wait`, 1-week
and 1-month avg/low/high, where the price sits in the month's range, a target
price and the potential improvement %). A mean-reversion rule, not a forecast:
a **BUY** waits when the price is in the top 20% of its 1-month range *and* at
least `min_improvement_pct` (3%) above its 1-week average; a **SELL** waits
when it is in the bottom 20% *and* that far below the weekly average (selling
the low of the range). **Stop-loss exits are never deferred**
(`defer_stop_loss_exits: false`) — waiting for a bounce is what a stop-loss
exists to override. Under 21 bars of history means no opinion, not a guess.

Enforcement is deliberately in **auto-apply only**: a "wait" candidate is logged
as a `deferred` attempt (counted in the daily summary and the weekly review,
which also runs the hindsight check on it, so we can see whether waiting
actually paid) and re-scored fresh at the next checkpoint. A human approving by
hand sees "WAIT: ..." in the digest and can override. It is not an order
guardrail (no refusal at `submit_approved_order()`), and it is not in the
backtest. `execution.timing_check.enabled: false` is the one-line revert.

## Portfolio guardrails (hard requirement)

`guardrails.py` holds nine checks. Each returns a refusal reason or `None`;
callers turn that into `RoutineHalted` (orchestrator) or `OrderRefused`
(order_manager). They are enforced at *both* boundaries — a rule that only
applies at execution time would let the routine spend a day proposing trades
it can never place.

1. **Max 5% of portfolio per position** — `position_size_reason()`, checked
   before any BUY. Counts the existing position in the same symbol, so
   repeated partial buys can't stack past the cap one approval at a time.
   Cap: `risk_limits.yaml -> position.max_position_pct_of_portfolio`.
2. **2% daily loss halts the routine's NEW risk** — `daily_loss_reason()`, measured as
   Alpaca `equity` vs. `last_equity` (prior close), so it resets each trading
   day with no state on disk. Past the cap, `run_checkpoint()` halts *before*
   spending research budget, and order submission refuses every BUY for the
   rest of the day. **Exits are exempt** (`portfolio.halt_allows_exits`, see
   "Exits are never held back" below): a halted checkpoint still scores what is
   held and may SELL it. Cap: `risk_limits.yaml -> portfolio.max_daily_drawdown_pct`.
3. **No options, ever** — `is_option_symbol()` matches OCC contract symbols
   (`AAPL240119C00150000`). There is deliberately **no config key** for this:
   like `allow_live_trading`, lifting it takes a reviewed code change. Enforced
   in `order_manager` *and* again in `alpaca_client.submit_market_order()`, so
   it holds even for a caller that bypasses the gate. Option symbols are also
   filtered out of the candidate set in `orchestrator.run_checkpoint()`.
4. **No short positions, ever** — `short_sale_reason()`, checked before any
   SELL. A SELL is only ever a reduction of an existing long here; refuses
   outright if there's no existing position, or if the requested qty exceeds
   what's held (that remainder would open a short). The 5% cap in
   `position_size_reason()` applies to BUY alone, so without this check a
   SELL recommendation on a ticker you don't hold would open unbounded short
   exposure with no guardrail on it at all — there is deliberately no config
   key to allow shorting, same as the options ban.
5. **Max concurrent positions** — `position_count_reason()`, checked before
   any BUY that would open a symbol not already held. Closes a real gap: the
   5% cap is *per position*, so nothing previously stopped many individual
   BUYs — each legitimately under 5% on its own — from collectively consuming
   the whole account (confirmed live: a `pre_open` run where every
   recommendation shared one flat, wrong confidence score, see below, drove
   auto-apply toward exactly that). Adding to a symbol you already hold isn't
   a *new* position, so it isn't counted here — `position_size_reason()`
   already bounds that case. Cap: `risk_limits.yaml ->
   position.max_concurrent_positions`; unset/zero means no cap (fails open on
   a config that was never set, not on missing account data — see below).
6. **Max daily trade count, every source combined** — `daily_trade_count_reason()`,
   checked before any order. A SELL is exempt, neither counted nor refused
   (`portfolio.exits_exempt_from_daily_trade_cap`, see "Exits are never held
   back" below). Counts
   `data/trades/<today>/orders_submitted.json`, which every submitted order
   is already appended to, so there's nothing extra to keep in sync. Distinct
   from `operational.auto_apply.max_trades_per_day` (below): that one only
   paces auto_apply's own trades and never sees a human's; this is the real
   ceiling on the day's total order count regardless of who approved it. Cap:
   `risk_limits.yaml -> portfolio.max_daily_trades`; unset/zero means no cap.
7. **Stale recommendation re-check, right before submission** —
   `stale_recommendation_reason()`, checked before any order (BUY or SELL,
   human or auto) — the only guardrail that isn't itself an execution-time
   version of a proposal-time rule; there is no equivalent check at
   proposal time because the whole point is *what changed since then*. Two
   independent sub-checks: (a) current quote vs. the recommendation's own
   `reference_price` (the price `technical_score()` was actually computed
   from), refused past `execution.max_price_drift_pct`; (b) a fresh
   `technical_score()` recomputed from current bars, refused if the
   direction it implies no longer agrees with the recommendation's
   `action`. Either catches the same failure mode: a recommendation can sit
   for up to `operational.approval_expiry_hours` waiting on a human, and
   the market doesn't wait with it. `execution.reverify_technical: false`
   is a one-line revert to price-drift-only checking; an unset/missing
   `reference_price` (an older record, or an ad hoc one from
   `agents/tools.py`) skips the price check rather than failing — nothing
   to compare against, not a breach.
   **Mid to mid, and exits exempt** (2026-10-02 performance review): the
   check used to compare the live *ask* against the last *daily close*,
   which is usually yesterday's, so the "drift" was the overnight gap plus
   the spread (10–50%+ on thin names), not the minutes since scoring.
   `orchestrator._scoring_reference_price()` now records the live bid/ask
   midpoint at scoring time (`data/alpaca_client.get_mid_price()`, tagged
   `reference_price_source: "live_mid"`), falling back to the daily close
   (`"daily_close"`) only when no quote is available, and the check compares
   the current midpoint against it. Position sizing still prices at the ask.
   SELLs skip both sub-checks entirely when `execution.
   exempt_exits_from_stale_check` is `true` (default): a SELL here can only
   reduce an existing long, so selling late still lowers risk, and refusing
   it only kept the loss open (34 refused SELLs of the account's worst
   losers that week). BUYs are still fully checked; `false` is the one-line
   revert.
8. **Max sector concentration** — `sector_concentration_reason()`, checked
   before any BUY. Closes a gap the per-position and position-count caps
   both miss: several different positions can each individually pass those
   checks while the account is entirely one sector's risk. Sector comes from
   `data/market_data.py:get_sector()` (yfinance, free/keyless, same
   credential-policy reasoning as the news fallback), via
   `guardrails._sector_bucket()`, which folds every symbol yfinance can't
   classify (ETFs, warrants, some foreign/newer listings) into one synthetic
   `"Unclassified"` sector rather than exempting it — several individually-
   unclassified symbols used to each skip this check while collectively
   growing past the cap (confirmed live 2026-09-29: three unclassified
   warrants alone made up over 8% of the portfolio, invisible to this
   guardrail). Cap: `risk_limits.yaml -> portfolio.max_sector_concentration_pct`
   (30%, raised from 25% per user instruction 2026-09-29); unset/zero means
   no cap. The core index holding is left out of every sector total, and a
   stock's missing sector is not cached (see "Sector-cap fixes" above).
9. **Minimum confidence to buy** — `min_confidence_reason()`, checked before
   any BUY (never a SELL — see "Minimum confidence to buy" below). Backstop
   for the same bar `recommendation_engine.score_candidate()` already
   enforces at scoring time (a BUY below the bar is scored `HOLD`, never
   `BUY`), so this should be unreachable via the normal checkpoint ->
   approval -> execute path — it only catches a BUY assembled outside that
   path (an ad hoc one from `agents/tools.py`, or an older record predating
   this bar). Cap: `risk_limits.yaml -> position.min_confidence_to_buy`
   (85, per user instruction 2026-09-30); fails closed if the recommendation
   has no `confidence` field at all.

Since 2026-12-05 the order gate also runs `allocation_buy_reason()` (no scored BUY
while the satellite is an ETF or momentum picks) and `earnings_blackout_reason()`,
and `run_checkpoint()` first checks `market_session_reason()`; see "The 80/20
allocation". The earnings and calendar checks read third-party data and deliberately
fail open, unlike the account checks below.

These **fail closed**: if Alpaca account state can't be read, the
account-dependent checks report a breach rather than assume the portfolio is
healthy. A guardrail that passes when it can't see anything isn't a
guardrail — every check here, sector concentration included, fails closed on
genuinely unreadable account/quote data; only the sector *label* itself is a
best-effort classification (unknown lands in `"Unclassified"`, not an
exemption).

## Research data quality (hard requirement)

Two related production fixes, both from the same incident (a `pre_open` run
where all 15 recommendations came back with an identical, wrong confidence of
72 and one auto-applied BUY blew past the per-position cap):

- **No recommendation is ever scored on missing research.**
  `research.perplexity_client.research_ticker()` tries Perplexity first; if
  that call fails outright or synthesizes nothing usable (no text, no
  sources), it falls back to `data/market_data.py`'s
  `fetch_news_headlines()` — free, keyless Yahoo Finance headlines, tagged
  `research_source: "yahoo_finance_fallback"` on the recommendation so the
  audit trail never confuses a fallback run with a real Perplexity one. Since
  2026-10-21 the Yahoo headlines come from its public RSS feed (yfinance's
  `Ticker.news` needs a cookie endpoint that rate-limits this server), and
  Alpaca's news API, on the existing Alpaca keys, is a further fallback
  (`"alpaca_news_fallback"`); see "Research outages" below. If
  *both* sources come back empty, `research_ticker()` raises rather than
  returning a placeholder, and `orchestrator.run_checkpoint()`'s existing
  per-ticker try/except skips that ticker entirely (into `failed_tickers`) —
  analysis without real research data is refused, not guessed at. **One
  exception (2026-10-21): a position already held** is still scored on its
  price bars and P&L when research fails, so a stop-loss SELL can fire; it is
  never a BUY (see "Research outages" below). (Google was
  considered as a second fallback and deliberately left out: it would need a
  new API credential under the policy above, a reviewed decision, not
  something to wire in silently.)
- **A flat confidence score across many tickers is a data-quality failure,
  reported and blocked, never trusted.** The 72-for-everyone incident traced
  to `technical_score()` silently returning its neutral 0.5 fallback for
  every ticker — `get_recent_bars()`'s old 60-day default yielded fewer
  trading days than the 50-day SMA needs, so the "not enough history" branch
  fired every single time, for every ticker, without error. Two fixes:
  `get_recent_bars()`'s default is now 120 days (safe margin above 50 trading
  days), and — belt and suspenders — `score_candidate()` now takes
  `technical: float | None` and excludes it from the weighted sum (like
  `fundamental`/`historical_hitrate` already do) whenever there isn't enough
  bar history, rather than ever treating "not enough data" as a real neutral
  reading again. Because `technical` is the formula's only directional input,
  a missing one also now forces `action = "HOLD"` — no more guessing BUY from
  a placeholder. On top of that, `orchestrator.run_checkpoint()` checks after
  scoring whether ≥3 actionable (BUY/SELL) candidates share one identical
  confidence value; if so it's reported (`DATA QUALITY ALERT`, unconditional
  on console, headlined in the email/SMS digest via
  `notify_digest(data_quality_alert=...)`) and **auto-apply is skipped
  entirely for that checkpoint** — a flat score never reaches an order.

## Text-derived signals (sentiment/catalyst)

`sentiment` and `catalyst` used to be crude proxies — essentially "did
research return any sources at all" — not derived from what the research
text actually said, so two tickers with opposite news could still get near-
identical scores on these components. `scoring/text_signals.py` replaces both
with real keyword-lexicon scoring over the research's own headline/summary
text (`sentiment_score()`: bullish-vs-bearish term ratio;
`catalyst_score()`: hits against a catalyst-term lexicon, capped at 1.0).
Deliberately not a paid/credentialed NLP or sentiment API — that would be a
new vendor under the credential policy above, a reviewed decision. Either
function returns `None` when no keywords match, same "exclude, don't fake"
convention as every other component: `score_candidate()` drops it from the
weighted sum and renormalizes rather than scoring a silent 0.5.

## Momentum cap (recommendation_engine.py)

`technical_score()`'s momentum term used to be unbounded, so an
already-extended move fed the same signal that rewards a fresh breakout —
scoring reasons to chase a rally that's already run, not just to catch one
starting. `MOMENTUM_CAP` (0.10) clamps the 5-day momentum term before it
factors into the score, so a stock that's already moved far keeps
contributing at the cap rather than an ever-larger, cumulative momentum
number swamping the SMA-crossover trend term.

## Long-term trend signal: 30-day vs. 52-week average (recommendation_engine.py)

Per user instruction 2026-09-30 ("history of last 30 days vs 52 wk avg and
latest price ... should be included in the assessment"): `long_term_trend(bars)`
reports where the latest close sits versus its own 30-day and ~52-week
(`TREND_LOOKBACK_TRADING_DAYS`, 252 trading days) averages —
`{latest_price, avg_30d, avg_52wk, pct_vs_30d, pct_vs_52wk, bullish}`, where
`bullish` is `latest_price > avg_52wk`. `None` below `MIN_BARS_FOR_TREND`
(200, ~40 weeks) rather than computing a "52-week average" from a few
months of data — same "exclude, don't fake" convention as every other
component here, which also means most of the thinly-traded micro-cap/warrant
tickers this project has struggled with (recently listed, so no real
52-week track record) simply report no long-term trend at all, by design.

Folded directly into `technical_score()` (not a new weighted confidence
component — it shares that function's `bars` parameter, so it costs no
extra Alpaca call): averaged with `pct_vs_30d`, capped at `TREND_CAP` (0.15,
same saturating-cap pattern as `MOMENTUM_CAP`) so an extreme move doesn't
swamp the SMA-crossover/momentum terms it's blended with.
`orchestrator.run_checkpoint()` now fetches `TREND_FETCH_CALENDAR_DAYS`
(370) days of bars per ticker instead of just enough for the 50-day SMA, so
`technical_score()` and `long_term_trend()` share one fetch. The `bullish`
flag also feeds "Market-regime stop-loss dampening" below — recorded on
every recommendation as `long_term_trend` (`None` for a ticker without
enough history) for audit visibility.

## Minimum confidence to buy (recommendation_engine.py, guardrails.py)

Per user instruction 2026-09-30 ("consider any stock purchase only if
confidence level is at least 85%"): a bullish call only becomes `action:
"BUY"` at `risk_limits.yaml -> position.min_confidence_to_buy` (85, a
materially higher bar than `min_confidence_to_notify`'s 50). Below it,
`score_candidate()` reports `HOLD` — not "BUY at low confidence" — so a
human reviewing recommendations never sees a purchase idea this project
itself wouldn't act on; `guardrails.min_confidence_reason()` is the
execution-time backstop (guardrail #9 above). `_suggested_size_pct()`'s
confidence-scaled sizing floor for a BUY is this same bar (not
`min_confidence_to_notify`), so a real BUY's suggested size actually spans
floor-to-cap instead of being compressed into the top sliver of the range.

This bar applies to BUY only. A fresh bearish call, and a stop-loss/
take-profit-forced SELL, are both still gated by the existing (lower)
`min_confidence_to_notify` / `sell_pressure` logic exactly as before —
raising the bar on buying more is not raising the bar on cutting a loss;
those would be exactly backwards.

## Backtest parity (backtest/engine.py)

`backtest_moving_average()` (kept, from the original scaffold) only ever
validated a standalone SMA-crossover reimplementation — never the actual
deployed confidence formula or guardrails, so a passing backtest said nothing
about whether the live strategy was sound. `backtest_strategy()` instead
walks the real `technical_score()`/`score_candidate()` functions bar-by-bar
against historical data, simulating a single position (BUY opens it, SELL
closes it) and feeding simulated cost-basis P&L back in as
`position_pnl_pct`, the same input the live stop-loss/take-profit bias uses.
Returns CAGR/Sharpe/max-drawdown plus a buy-and-hold baseline. Its `note`
field discloses what it *can't* validate: `sentiment`/`catalyst`/
`fundamental`/`historical_hitrate` are always `None` here, since there's no
historical archive of research text to derive them from — only `technical`
(and, on a held position, the P&L-driven sell-pressure bias) is exercised.
`trading-agent backtest` prints both functions' results side by side.

## Broader candidate sourcing: losers, not just gainers

`data.alpaca_client.get_market_movers()` has always fetched both `gainers`
and `losers` from Alpaca's screener, but `orchestrator.run_checkpoint()`
only ever added the top-10 *gainers* to the research universe — the
candidate set was 100% biased toward names already up, compounding the
momentum-chasing risk `MOMENTUM_CAP` exists to bound rather than
counteracting it, and (combined with the static 5-ticker `watchlist.yaml`
and continuous position monitoring below) the same narrow slice of tickers
dominated day after day. Per user instruction 2026-09-30 ("ensure
assessment is done broadly"): the top-10 *losers* now seed candidates too,
through the exact same research/scoring/auto-apply path as everything
else — nothing here assumes a falling price means a buy or a sell,
`technical_score()` still decides that per ticker, same as always.

**Liquidity floor on new candidates**, per user instruction 2026-10-01: a
week's worth of live data showed APUS/ABLVW/GRMLW/DAICW/INLF/SOAR —
sub-$1 (several sub-$0.05) movers-turned-held-positions — were
simultaneously the account's biggest losers and the names most likely to
trip `stale_recommendation_reason()`'s 3% drift check (confirmed live: 24
of 49 logged auto-apply attempts that week were refused for exactly that,
because these specific tickers routinely move double digits in the
minutes between scoring and submission). `orchestrator._above_min_price()`
filters gainers/losers to `risk_limits.yaml -> position.candidate_min_price`
(1.0 by default) *before* taking the top 10 of each — filtering after the
slice would just shrink an already-penny-heavy list instead of reaching
past it for real candidates. A mover with no price at all is excluded
rather than assumed to pass (candidate sourcing, not an order guardrail,
so there's no fail-closed/fail-open question to get wrong either way — only
fewer candidates researched). Unset/zero means no floor.

Deliberately narrow in scope: this never touches `watchlist.yaml` (your
own curated list — a penny stock you add there yourself is a deliberate
choice, not something to filter) or anything already held (continuous
position monitoring below must keep scoring a held position regardless of
price, or a stop-loss SELL could never even be proposed for it). This fix
stops *new* junk candidates from entering the pipeline; it does nothing by
itself to help exit a penny stock already held — that's a separate,
not-yet-built problem (see the 2026-09-30/10-01 performance review:
severity-based auto-apply SELL prioritization; the exit-side staleness
exemption is now built — see guardrail #7's "Mid to mid, and exits
exempt").

## Continuous position monitoring (plan §6)

Every checkpoint's research universe used to be exactly `watchlist.yaml` +
that run's top-10 gainer movers — a ticker bought today but never added to
the watchlist would drop out of scoring the moment it stopped being a
"mover," and no future checkpoint would ever propose a SELL for it again.
Fixed: `orchestrator._held_position_pnl_pct()` reads every current Alpaca
position at the start of `run_checkpoint()` and adds all of them to the
ticker set unconditionally, so anything you hold gets researched and scored
every checkpoint regardless of watchlist/movers status. A read failure
degrades to "no positions known" for that one run (same best-effort
tolerance as `get_market_movers()`) rather than blocking the checkpoint.

Each held ticker's live unrealized return (Alpaca's `unrealized_plpc`, as a
percent) is also passed into `score_candidate()` as `position_pnl_pct`,
which biases — never overrides — the action toward SELL via
`position_sell_pressure()`: both a stop-loss breach (cut losses) *and* a
take-profit breach (lock in gains) push toward SELL, for opposite reasons,
so this is a tent shape (0 well within range, 0.5 right at either
threshold, capping at 1.0 twice as far past it), not a simple bullish/
bearish scale. The bias multiplies into the technical signal used for
direction (`technical * (1 - sell_pressure)`) — a strongly bullish technical
read can still hold the line at BUY against a mild breach; a weak-to-moderate
one flips to SELL under the same pressure. `short_sale_reason()` already
bounds a SELL to what's actually held, so this can never manufacture a
short. Gated by `risk_limits.yaml -> position.mandatory_stop_loss` (a config
key that existed before but was never read anywhere) — `false` is the
one-line revert to pure-technical direction, unconditionally, same
convention as `auto_apply.enabled`. Thresholds:
`position.stop_loss_pct`/`take_profit_pct` (default 4.0/8.0) — previously
hardcoded into every recommendation's `stop_loss_pct`/`take_profit_pct`
fields with nothing ever reading them back; now those same config values
both label the recommendation *and* actually drive `sell_pressure`.
`position_pnl_pct` and `sell_pressure` are recorded on every recommendation
(`None`/`0.0` for a ticker that isn't currently held) for audit visibility
into *why* a SELL fired — a fresh bearish technical read and a stop-loss-
triggered one look identical in `action` alone otherwise.

**No SELL on a ticker not held** (2026-10-02 performance review):
`run_checkpoint()` passes `held` to `score_candidate()` — `True`/`False`
from the positions read, `None` when that read failed. A bearish call on a
ticker that isn't held is reported `HOLD` with `bearish_not_held: true`,
since a SELL here only ever reduces an existing long and could never
execute (16 auto-apply attempts that week, HIMS 7 times, skipped at qty 0
while still showing up in the email as actionable). `None` keeps the SELL
rather than guess from a failed read; `short_sale_reason()` still bounds it.

Auto-apply treats a stop-loss/take-profit-biased SELL exactly like any other
recommendation — no special human-only gate — since every guardrail
(kill switch, short-sale ban, daily-loss halt, daily trade cap) already
applies unchanged regardless of what produced the `action`.

**Bug fix:** the stop-loss/take-profit bias used to be gated behind
`confidence >= min_confidence_to_notify`, so a held position with a severe
stop-loss breach but low blended confidence reported `HOLD` instead of
`SELL` — defeating the point of a stop-loss. `score_candidate()` now forces
`SELL` whenever `sell_pressure > 0` and the pressure-adjusted technical read
is bearish, independent of the notify threshold; the threshold still gates
whether a *fresh* (non-position) signal counts as actionable enough to
surface.

**Market-regime stop-loss dampening**, per user instruction 2026-09-30
("stock with promising increase should not be sold on losses ... due to
entire market having a downward trend"): a stop-loss breach — never a
take-profit one, locking in gains isn't something a market dip should block
— has its `sell_pressure` *dampened* (multiplied by
`position.market_regime_dampening_factor`, default 0.4 — not zeroed) when
BOTH the broader market is genuinely down (`orchestrator.run_checkpoint()`
reads `data.alpaca_client.get_market_return_pct("SPY")` once per checkpoint,
at or below `-position.market_regime_down_threshold_pct`, default 1.0) AND
the position's own long-term trend is still bullish (`long_term_trend()`
above, `bullish: true`). Deliberately narrow: it never fires without both a
down market and an *established* (200+ bar) uptrend, so a speculative name
with no real price history — most of the micro-cap/warrant tickers this
project has struggled with — gets no protection, same as it gets none from
`long_term_trend()` itself. Dampened rather than suppressed outright, since
a broad-market day doesn't fully rule out real stock-specific weakness
either. Recorded on every recommendation as `regime_dampened` (bool) and
`market_return_pct` for audit visibility. Gated by
`position.market_regime_stop_loss_dampening` (default `true`) — `false` is
the one-line revert, same convention as `mandatory_stop_loss`.

**Reacting faster on exits**, per user instruction 2026-09-30 ("make this
work more dynamically and react quicker"): `run_checkpoint()` now scores
held positions in their own, earlier pass — and calls `execute.auto_pilot.
auto_apply()` on that batch immediately — *before* the (usually larger)
watchlist/movers batch is even researched, instead of one combined pass
with a single `auto_apply()` call at the very end. Confirmed live
2026-09-29: every stop-loss-triggered SELL that day was refused, almost
certainly by `stale_recommendation_reason()`'s price-drift/technical-
reversal check — a held position researched early in a long, sequential
per-ticker research loop could sit for several minutes before `auto_apply()`
ever got to it, and by then a volatile micro-cap/warrant's price had often
already moved past `execution.max_price_drift_pct`. Scoring and executing
on held positions first minimizes that gap for exactly the case where
staleness matters most. `auto_apply()`'s daily cap (`operational.auto_apply.
max_trades_per_day`) is shared correctly across the two calls — it always
re-reads `data/trades/` fresh, so nothing double-counts.

## What's not built yet

- ~~The last hop of the improvement loop~~ (plan §6.3, build sequence phase 8) —
  built: `journal.aggregate_performance()` (`trading-agent journal aggregate`)
  rolls outcome-marked `data/journal/` entries up into
  `data/performance/strategy_metrics.json` — a full recompute every call, not
  an incremental merge. `by_ticker` is straight from each entry's own outcome;
  `by_signal_type` looks the entry's ticker+checkpoint back up in that day's
  `data/recommendations/` for `component_scores`, and credits a component when
  its own bullish/bearish lean agreed with which way the price actually moved,
  independent of the blended action. `historical_hitrate()` and
  `propose_weight_adjustments()` now read real numbers instead of nothing —
  but with an empty `data/journal/` so far (no checkpoint has run for real
  yet), both are still waiting on enough history to say anything.
- ~~Real P&L in the weekly report~~ — built: `build_weekly_report()` now adds
  a `## P&L` section. Realized P&L (`_realized_pnl()`) walks the week's
  `data/trades/` fills in submission order, average-cost basis per symbol —
  only orders with a confirmed fill (`filled_qty`/`filled_avg_price`) count;
  this project doesn't poll Alpaca for fill confirmation after submission, so
  an order recorded before it fills is excluded and reported separately as a
  pending-fill count rather than guessed at. Unrealized P&L (`_unrealized_pnl()`)
  is a live snapshot straight from Alpaca's own per-position figures — no
  reconstruction needed there.
- ~~A real notification channel~~ — built and confirmed live: `email` in
  `config/agent_config.yaml -> notifications.channel` sends real mail via
  Resend's HTTPS API (not SMTP, which times out in this project's cloud
  sandbox), one consolidated message per checkpoint (`notify_digest()`) rather
  than one per ticker. `sms` (a carrier email-to-SMS gateway, same mechanism)
  is implemented but not in the default channel list — Resend's no-setup
  sandbox sender can only send to the account's own verified email, so it
  403s on an SMS gateway address until `RESEND_FROM_ADDRESS` is on a verified
  domain (see the credential policy section above). `trading-agent
  notify-test` fires a one-off message through whatever's configured. Slack
  and push are still just the docstring's aspiration, not built.
- ~~A fundamentals source~~ — built 2026-10-10, see "Fundamentals, blank-check units and warrants" above.

## Running

```
pip install -e ".[dev]"
# Set PERPLEXITY_API_KEY, APCA_API_KEY_ID, APCA_API_SECRET_KEY in your shell — never in a file.

trading-agent checkpoint pre_open
trading-agent approvals list pre_open
trading-agent approvals approve TSLA pre_open --qty 10
trading-agent execute TSLA pre_open 10       # still refuses unless trading_enabled: true
trading-agent report daily
pytest
```
