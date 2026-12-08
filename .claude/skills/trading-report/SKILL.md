---
name: trading-report
description: Builds the daily and weekly markdown reports, the Saturday weekly learning review (trades, portfolio status, orders not placed, missed opportunities), surfaces proposed scoring-weight changes, and commits the day's audit snapshot to git. Use this in the 4:30pm post_close wrap-up, on the Saturday weekly-learning-review routine, whenever the user asks for a daily or weekly summary, when they ask how the week went, when they want the strategy weights reviewed, or when they ask you to commit the day's data. Use it even for loose phrasings like "wrap up the day" or "what happened this week?"
---

# Daily and weekly reporting

The close-out capability: turn the day's records into something readable, and
get it into git next to the data it describes.

## Before you start

Read `FEEDBACK.md` in this skill's directory — the user's standing preferences
on what belongs in a report and what's noise.

## Build the report

```bash
trading-agent report daily                    # today
trading-agent report daily --day YYYY-MM-DD
trading-agent report weekly                   # current week
trading-agent report weekly --week-start YYYY-MM-DD
```

Daily lands in `reports/daily/<date>.md`, weekly in
`reports/weekly/<year>-W<week>.md`.

## Send the daily summary

In the 4:30pm `post_close` routine (after the close, so the day's return, the
closing balance and the marked outcomes are final), after `trading-journal` has
marked outcomes and aggregated
performance, also send the end-of-day email/SMS:

```bash
trading-agent daily-summary                   # today
trading-agent daily-summary --day YYYY-MM-DD
```

**Before sending it, propose the day's learning as a PR (post_close, daily).**
The email's learning section links a "review & merge" PR for the day's
recommendation, so the PR has to exist first:

```bash
trading-agent optimizations propose
```

It prints one of three things per option:

- `<id>  <title>` plus the config change — **open a PR for it** (below). This is
  either a new option or an earlier one whose PR step never completed.
- `Already awaiting review: <id>  <url>` — its PR is already open and unmerged;
  nothing to do, the email links it.
- `No new daily option ...` — not enough evidence for a weight shift; skip to
  `daily-summary` below.

A recommendation right after another weight change is still proposed, with a
`Heads-up:` line saying the weights were changed on a given date — that is for
the user to weigh, not a reason to skip the PR. Never merge the PR — the user's
merge is the approval, and this is the one PR the routine does not self-merge.
For each `<id>` that needs one (`<day>` is the id's date prefix):

```bash
git switch -c optimization/<id>                 # takes the uncommitted options file along
trading-agent optimizations apply <id> --decided-by daily-pr
git add config/ data/optimizations/
git commit -m "Apply <id> (daily learning proposal)"
git push -u origin optimization/<id>
# open a PR against main from optimization/<id>; body = the option's title, why, effect, heads-up and each config change
git switch <the branch you were on>             # config goes back to main's values
git checkout optimization/<id> -- data/optimizations/<day>/options.json
trading-agent optimizations record-pr <id> <the PR's URL>
trading-agent daily-summary
```

`record-pr` is what makes the email link the PR — today and on every later day
until it's merged — so don't skip it. Restore only `options.json`, not the whole
directory: `applied.json` would make the option look already applied. The
snapshot commit below includes `data/optimizations/` so the options and the
recorded PR URLs reach `main`. If the apply is refused, or the push or PR
fails, say so plainly and send the plain `daily-summary` instead — the email
then states that no PR is open for the proposal, and the next day's `propose`
offers it again.

`daily-summary` is separate from `report daily` above — it's the "learnings + how we did
vs. SPY today" email, not a markdown file. It's gated by
`notifications.daily_summary_enabled`; if the user's turned that off, running
it is a silent no-op, so check the config before telling them it didn't send.

## Send the pending-approvals reminder

Also in `post_close`, after the daily summary: nudge for anything still
lacking a human decision.

```bash
trading-agent approvals remind
```

The immediate per-checkpoint email (`notify_digest()`, already fired at
`pre_open`/`market_open`/`midday`/`pre_close` when a recommendation was
first made) is not this — this is the once-a-day follow-up for whatever
that immediate email didn't get a response to. It's a no-op (nothing sent)
when nothing's pending, so a quiet day stays quiet. Report in one line
whether it found anything and, if so, how many are still within the
approval window vs. expired with no decision ever recorded.

## Send the weekly report (Fridays only)

Also in `post_close`, after the pending-approvals reminder: if today (US/Eastern)
is a Friday, also build and send the weekly report — `post_close` is the last
routine of the trading week, after the final close, so the week's closing balance
and sell results are final.
On any other weekday, skip this step entirely; there's no separate weekly
trigger, this is the only place it runs.

```bash
trading-agent weekly-report
```

This builds `reports/weekly/<year>-W<week>.md` (same as `report weekly`
above) *and* emails/SMS it in one step — the full markdown by email, just
the `## Summary` section by SMS (carrier gateways truncate anything longer).
It's silent (nothing sent) only if the channel config itself has neither
email nor sms — otherwise it always sends, unlike the pending-approvals
reminder, since a weekly close-out is expected weekly, not conditional on
something being outstanding.

## Say what the numbers aren't

The weekly report's `## P&L` section has two different kinds of number in it,
and they answer different questions — don't blur them together when relaying
it. **Realized P&L** is scoped to the week and only counts orders with a
confirmed fill; a pending-fill count means some of that week's trades aren't
in the total yet, not that the total is final. **Unrealized P&L** is a live
snapshot of open positions *as of right now*, not as of any day in the week —
don't present it as "how the week's positions are doing," since it also
reflects positions opened before the week started, or after it ended if you
run the report late.

The activity counts (recommendations, approvals, rejections, expiries, trades)
are still just activity, not performance — a summary that leads with "12
recommendations, 4 approved" invites the user to read it as performance on its
own, so pair it with the P&L section rather than reporting it alone.

The daily summary's portfolio-vs-SPY comparison is a third, different basis
again: equity-vs-prior-close for *both* legs, the same simple measure
`daily_loss_reason()` uses — not the weekly report's realized/unrealized P&L
accounting. Don't quote the two together as if they're the same number
measured twice; they answer "did today go well" and "what has this week's
trading actually made or lost," respectively.

The "Guardrail / Incident Notes" section in the daily report is currently always
empty — decision values are only ever `approve` or `reject`, so nothing can land
there. Don't present its emptiness as "no incidents"; it isn't evidence of
anything yet.

## Send the weekly learning review (Saturdays, its own routine)

Separate from everything above: `routines/weekly_learning_review.md`
describes a fifth scheduled routine, distinct from the four weekday
checkpoints and from the Friday `post_close` weekly report, that fires once
a week on Saturday morning when the market's closed.

```bash
trading-agent weekly-learning-review                    # last 30 rolling days ending today
trading-agent weekly-learning-review --as-of YYYY-MM-DD --lookback-days N
```

Rolling window, not a calendar week: it analyzes `lookback_days` days
ending at `as_of` (defaults: `reporting.weekly_learning_review_lookback_days`
in `agent_config.yaml`, 30, and today) — wider on purpose than the weekly
cadence it fires on, so a single light week doesn't starve its patterns of
data. On the normal Saturday routine, run it with no flags.

This builds `reports/learning/<window_end>.md` and emails/SMS's it in one
step — trades evaluated, a live portfolio-status snapshot, every actionable
recommendation that did NOT result in a trade over the window and why
(never decided, approved-but-never-submitted, human-rejected, or
auto-refused by a specific guardrail), a two-sided hindsight price check on
those unexecuted calls ("would have helped" and "avoided correctly" both
reported, not just the former), and the same `propose_weight_adjustments()`
output `propose-weights` below already surfaces. Gated by
`notifications.weekly_learning_review_enabled` (default `true`),
independent of `daily_summary_enabled`.

If you're invoked specifically for this Saturday routine, follow
`routines/weekly_learning_review.md` end to end (push-authorized checkout
first, `--no-send`, commit/push, open a PR, then email with `--send-saved
--pr-url` — **never merge it**: the PR link in the email is how the user
reviews and approves it) rather than treating it as an extra step tacked
onto a weekday `post_close` run — it's its own routine with its own
schedule. This is the one routine that does NOT self-merge, unlike the
snapshot commits below.

## Review proposed weight changes

```bash
trading-agent propose-weights
```

This only prints. It never writes `config/agent_config.yaml`, and neither should
you — a strategy change belongs in a commit the user made deliberately, with a
message saying why. Present the proposal, explain what it's inferring from, and
leave the decision with them.

Until the journal has real outcome history, expect this to report that there's
nothing to propose. That's correct, not broken.

## Commit the snapshot

The report and the data behind it should land in the same commit, so a report in
git history can always be traced to the records that produced it (plan §7).

```bash
git add reports/ data/recommendations/ data/approvals/ data/trades/ data/journal/ data/optimizations/ data/reference/ data/runs/ data/notifications/
git status                                    # confirm before committing
git commit -m "Daily snapshot <date>: <n> recommendations, <n> approved"
```

Review `git status` output before committing rather than trusting a broad `git
add` — `data/raw/` and `data/processed/` are gitignored because they're bulky
and may contain raw API responses, and you want to notice immediately if
something unexpected is staged.

**A human is present in this conversation (interactive use):** ask before
pushing. Committing locally is easily undone; a push is visible to anyone
with access to the repo, and the user may want to look at the day's records
first.

**No human is present (a scheduled routine, per its prompt saying so
explicitly):** push, open a PR against `main`, and merge it yourself —
there's no one to ask, and a commit that only exists in this session's local
checkout or on an unreviewed branch nobody ever merges is indistinguishable
from the audit trail never having been written at all. This mirrors step 0's
`add_repo(access="push")` — that step exists specifically so this one can
complete unattended. Use a plain, factual PR title/body (e.g. "Daily
snapshot 2026-09-25: 6 recommendations, 2 approved") — this is data landing
in git, not a change under review. If the push, PR, or merge fails, say so
plainly in your summary rather than silently dropping it; the commit is
still safe locally for a later run or the user to pick up.

## Capturing feedback

When the user tells you what they actually want out of a report — "I don't care
about expiry counts", "always show me the week's rejects", "don't commit until I
look at it" — append it to `FEEDBACK.md` in the format that file describes, and
confirm what you recorded in one line.
