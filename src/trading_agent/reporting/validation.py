"""Weekly go-live validation scorecard, per user instruction 2026-12-06 (a live
account in late January).

Seven weeks of returns can't choose a strategy (a true +2.2%/yr edge still
looks negative over 33 trading days about 36% of the time), so the go-live
rule was fixed in advance (`agent_config.yaml -> validation`) and this checks
whether the accounts *run* the way the rule needs:

- every required checkpoint recorded a run each trading day, and a holiday or
  early close shows a skip (run_log.record_run);
- every allocation order filled, and fills averaged within
  `max_avg_slippage_bps` of the quote midpoint at submission;
- no order at Alpaca that this project didn't record placing;
- no allocation attempt ended in an error;
- holdings are where the recipe puts them now, cash included;
- every momentum pick has its broker-side stop;
- the daily summary went out every trading day and no send failed;
- the main account tracks its own recipe (0.8 SPY + 0.2 MTUM) closely.

Returns against SPY and MTUM are reported with a 90% interval and labelled
"not a decision input". Read-only against both accounts.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trading_agent.config import (
    MAIN_PROFILE,
    configured_profiles,
    load_agent_config,
    load_risk_limits,
    profile_root,
)

ET = ZoneInfo("America/New_York")
PASS, FAIL, WARN, NA = "pass", "fail", "warn", "n/a"
CHECKPOINT_END_ET = {"pre_open": (9, 15), "market_open": (10, 15), "midday": (13, 15), "pre_close": (16, 15)}
DAILY_SUMMARY_DUE_ET = (17, 15)
Z90 = 1.645  # two-sided 90%


def validation_cfg() -> dict[str, Any]:
    return dict(load_agent_config(MAIN_PROFILE).get("validation") or {})


def _data_dir(profile: str) -> Path:
    return profile_root(profile) / "data"


def _load(path: Path) -> list[dict[str, Any]]:
    try:
        return json.loads(path.read_text())
    except Exception:
        return []


def _logged_from(profile: str, folder: str) -> str | None:
    """The first day a log has entries: it started with the scorecard, so a day
    before it is "not logged yet", never a missed run or a missed email."""
    root = _data_dir(profile) / folder
    days = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.exists() else []
    return days[0] if days else None


def _weekdays(start: str, end: str) -> list[str]:
    d, last, out = date.fromisoformat(start), date.fromisoformat(end), []
    while d <= last:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _check(name: str, status: str, detail: str, items: list[str] | None = None,
           bad_days: set[str] | None = None) -> dict[str, Any]:
    return {"name": name, "status": status, "detail": detail, "items": items or [], "bad_days": bad_days or set()}


def _due(day: str, hm: tuple[int, int], now: datetime) -> bool:
    """Has the time a record should exist by passed?"""
    return now >= datetime.combine(date.fromisoformat(day), datetime.min.time(), ET).replace(hour=hm[0], minute=hm[1])


# --- checks ---------------------------------------------------------------------


def check_runs(profile: str, days: list[str], sessions: dict[str, tuple[datetime, datetime]],
               required: list[str], now: datetime) -> dict[str, Any]:
    missing, wrong, bad = [], [], set()
    since = _logged_from(profile, "runs")
    if since is None:
        return _check("Scheduled runs", NA, "no run recorded yet (the run log starts with the scorecard)")
    days = [d for d in days if d >= since]
    for day in days:
        session = sessions.get(day)
        for checkpoint in required:
            records = _load(_data_dir(profile) / "runs" / day / f"checkpoint_{checkpoint}.json")
            statuses = {r.get("status") for r in records}
            early_close = session is not None and session[1].astimezone(ET).hour < 16
            if session is None or (checkpoint == "pre_close" and early_close):
                if "ran" in statuses:
                    wrong.append(f"{day} {checkpoint}: ran while the market was closed")
                    bad.add(day)
                continue
            if not _due(day, CHECKPOINT_END_ET.get(checkpoint, (16, 15)), now):
                continue
            if "error" in statuses and not statuses & {"ran", "halted"}:
                wrong.append(f"{day} {checkpoint}: ended in an error ({records[-1].get('reason', '')[:120]})")
                bad.add(day)
            elif not statuses & {"ran", "halted"}:
                missing.append(f"{day} {checkpoint}: no run recorded")
                bad.add(day)
    items = missing + wrong
    checked = sum(1 for d in days if d in sessions)
    if items:
        return _check("Scheduled runs", FAIL, f"{len(items)} problem(s) across {checked} trading day(s) since "
                      f"{since}", items, bad)
    return _check("Scheduled runs", PASS, f"every required run recorded on {checked} trading day(s) since {since}; "
                  "closed sessions skipped")


def _submissions(profile: str, days: list[str]) -> dict[str, dict[str, Any]]:
    out = {}
    for day in days:
        for entry in _load(_data_dir(profile) / "trades" / day / "orders_submitted.json"):
            order_id = str((entry.get("order") or {}).get("id") or "")
            if order_id:
                out[order_id] = {"day": day, "source": entry.get("source"), "rec": entry.get("recommendation") or {}}
    return out


def _stop_ids(profile: str, days: list[str]) -> set[str]:
    return {str(e.get("order_id")) for day in days
            for e in _load(_data_dir(profile) / "trades" / day / "protective_stops.json") if e.get("order_id")}


def check_orders(profile: str, days: list[str], orders: list[dict[str, Any]], max_bps: float,
                 today: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """(fills, slippage, unexpected orders) for one account."""
    submitted = _submissions(profile, days)
    stops = _stop_ids(profile, days)
    by_id = {str(o["id"]): o for o in orders}

    unexpected = [o for o in orders if str(o["id"]) not in submitted and str(o["id"]) not in stops]
    unexpected_items = [f"{str(o.get('submitted_at'))[:10]} {o.get('side')} {o.get('qty')} {o.get('symbol')} "
                        f"({o.get('type')}, {o.get('status')})" for o in unexpected]
    unexpected_check = (_check("Unexpected orders", FAIL, f"{len(unexpected)} order(s) at Alpaca this project "
                               "did not record placing", unexpected_items,
                               {str(o.get("submitted_at"))[:10] for o in unexpected})
                        if unexpected else _check("Unexpected orders", PASS, "every order at Alpaca was recorded here"))

    unfilled, bps, bad, working = [], [], set(), 0
    for order_id, sub in submitted.items():
        order = by_id.get(order_id)
        status = str((order or {}).get("status") or "missing")
        if "filled" in status and "partially" not in status:
            rec = sub["rec"]
            ref, fill = rec.get("reference_price"), (order or {}).get("filled_avg_price")
            if ref and fill:
                sign = 1 if str(order.get("side", "")).lower().endswith("buy") else -1
                bps.append(sign * (float(fill) - float(ref)) / float(ref) * 1e4)
        elif sub["day"] == today and status in ("new", "accepted", "pending_new", "partially_filled"):
            working += 1  # a DAY order still working today
            continue
        else:
            unfilled.append(f"{sub['day']} {rec_side(sub)} {sub['rec'].get('ticker')}: {status}")
            bad.add(sub["day"])
    if not submitted:
        fills = _check("Orders filled", NA, "no orders submitted yet")
    elif unfilled:
        fills = _check("Orders filled", FAIL, f"{len(unfilled)} of {len(submitted)} order(s) did not fill",
                       unfilled, bad)
    else:
        done = len(submitted) - working
        fills = _check("Orders filled", PASS, f"all {done} completed order(s) filled"
                       + (f"; {working} still working today" if working else ""))

    if not bps:
        slippage = _check("Fill price vs quote", NA, "no filled order with a recorded quote yet")
    else:
        avg = sum(bps) / len(bps)
        status = PASS if avg <= max_bps else FAIL
        slippage = _check("Fill price vs quote", status,
                          f"average {avg:+.1f} bps over {len(bps)} fill(s) (limit {max_bps:g} bps; "
                          "positive = paid more than the midpoint / sold for less)")
    return fills, slippage, unexpected_check


def rec_side(sub: dict[str, Any]) -> str:
    return str(sub["rec"].get("action") or "?")


def check_attempts(profile: str, days: list[str]) -> dict[str, Any]:
    errors, refusals, bad = [], [], set()
    for day in days:
        folder = _data_dir(profile) / "trades" / day
        for path in sorted(folder.glob("auto_apply_attempts_*.json")) if folder.exists() else []:
            for a in _load(path):
                if a.get("source") != "allocation":
                    continue
                line = f"{day} {a.get('action', '')} {a.get('ticker')}: {str(a.get('reason') or '')[:160]}"
                if a.get("status") == "error":
                    errors.append(line)
                    bad.add(day)
                elif a.get("status") == "refused":
                    refusals.append(line)
    if errors:
        return _check("Allocation errors", FAIL, f"{len(errors)} allocation attempt(s) ended in an error",
                      errors + refusals, bad)
    if refusals:
        return _check("Allocation errors", WARN, f"no errors; {len(refusals)} refusal(s) by a guardrail "
                      "(a daily-loss halt or a spread check is the rules working, not a fault)", refusals)
    return _check("Allocation errors", PASS, "no allocation attempt errored or was refused")


def check_holdings(profile: str, account: dict[str, Any], positions: list[dict[str, Any]],
                   max_cash_pct: float) -> dict[str, Any]:
    core = (load_risk_limits(profile).get("core") or {})
    if not core.get("enabled"):
        return _check("Holdings vs recipe", NA, "no allocation configured")
    sat = core.get("satellite") or {}
    mode = sat.get("mode") or "signals"
    equity = float(account.get("equity") or 0.0)
    if equity <= 0 or not positions:
        return _check("Holdings vs recipe", NA, "allocation not built yet")
    weights = {str(p["symbol"]).upper(): abs(float(p.get("market_value") or 0.0)) / equity * 100 for p in positions}
    cash = float(account.get("cash") or 0.0) / equity * 100
    core_sym, core_target = str(core["symbol"]).upper(), float(core["target_pct_of_portfolio"])
    problems = []
    if weights.get(core_sym, 0.0) < core_target - float(core.get("rebalance_band_pct", 5.0)):
        problems.append(f"{core_sym} {weights.get(core_sym, 0.0):.1f}% vs target {core_target:g}%")
    cash_limit = max_cash_pct
    if mode == "etf":
        etf = sat.get("etf") or {}
        sym, target = str(etf["symbol"]).upper(), float(etf["target_pct_of_portfolio"])
        if weights.get(sym, 0.0) < target - float(sat.get("rebalance_band_pct", 2.0)):
            problems.append(f"{sym} {weights.get(sym, 0.0):.1f}% vs target {target:g}%")
        others = sorted(s for s in weights if s not in (core_sym, sym))
        if others:
            problems.append("individual stocks still held: " + ", ".join(others))
    elif mode == "momentum":
        mcfg = sat.get("momentum") or {}
        top_n = int(mcfg.get("top_n", 5))
        picks = [s for s in weights if s != core_sym]
        if len(picks) > top_n:
            problems.append(f"{len(picks)} picks held, more than {top_n}")
        cash_limit += float(mcfg.get("pct_of_portfolio", 20.0)) / top_n * max(top_n - len(picks), 0)
    if cash > cash_limit:
        problems.append(f"cash {cash:.1f}% over {cash_limit:.1f}%")
    shown = ", ".join(f"{s} {w:.1f}%" for s, w in sorted(weights.items(), key=lambda kv: -kv[1]))
    if problems:
        return _check("Holdings vs recipe", FAIL, f"now: {shown}, cash {cash:.1f}%", problems)
    return _check("Holdings vs recipe", PASS, f"now: {shown}, cash {cash:.1f}%")


def check_stops(profile: str, positions: list[dict[str, Any]], open_orders: list[dict[str, Any]]) -> dict[str, Any]:
    core = (load_risk_limits(profile).get("core") or {})
    if ((core.get("satellite") or {}).get("mode")) != "momentum":
        return _check("Broker-side stops", NA, "only the momentum picks carry one")
    core_sym = str(core.get("symbol", "")).upper()
    stops = {}
    for o in open_orders:
        if "stop" in str(o.get("type") or "").lower() and "sell" in str(o.get("side") or "").lower():
            stops.setdefault(str(o["symbol"]).upper(), []).append(float(o.get("qty") or 0))
    missing = []
    for p in positions:
        symbol = str(p["symbol"]).upper()
        if symbol == core_sym:
            continue
        if float(p.get("qty") or 0) not in stops.get(symbol, []):
            missing.append(f"{symbol}: {p.get('qty')} held, stop qty {stops.get(symbol) or 'none'}")
    picks = sum(1 for p in positions if str(p["symbol"]).upper() != core_sym)
    if missing:
        return _check("Broker-side stops", FAIL, f"{len(missing)} of {picks} pick(s) without a matching stop", missing)
    return _check("Broker-side stops", PASS if picks else NA,
                  f"all {picks} pick(s) have a stop resting at Alpaca" if picks else "no picks held yet")


def check_notifications(profile: str, days: list[str], sessions: dict[str, Any], now: datetime) -> dict[str, Any]:
    if not (load_agent_config(profile).get("notifications") or {}).get("daily_summary_enabled", True):
        return _check("Emails delivered", NA, "this account sends no daily summary of its own")
    missing, failed, bad = [], [], set()
    since = _logged_from(profile, "notifications")
    if since is None:
        return _check("Emails delivered", NA, "nothing sent yet (the send log starts with the scorecard)")
    for day in [d for d in days if d >= since]:
        sent = _load(_data_dir(profile) / "notifications" / day / "sent.json")
        failed += [f"{day} {s.get('channel')} '{s.get('subject')}': {s.get('error')}" for s in sent if not s.get("ok")]
        if any(not s.get("ok") for s in sent):
            bad.add(day)
        if day in sessions and _due(day, DAILY_SUMMARY_DUE_ET, now):
            if not any(s.get("ok") and "daily summary" in str(s.get("subject", "")).lower() for s in sent):
                missing.append(f"{day}: no daily summary sent")
                bad.add(day)
    if missing or failed:
        return _check("Emails delivered", FAIL, f"{len(missing)} missing daily summar(ies), {len(failed)} failed send(s)",
                      missing + failed, bad)
    return _check("Emails delivered", PASS, "a daily summary went out every trading day; no send failed")


def _daily_returns(equity: dict[str, float], start: str,
                   income: dict[str, float] | None = None) -> dict[str, float]:
    """Close-to-close returns from `start` on. `income` (cash credited on a day,
    e.g. dividends on their pay date) is taken out of that day's return."""
    days = sorted(d for d in equity)
    income = income or {}
    return {d: (equity[d] - income.get(d, 0.0)) / equity[p] - 1
            for p, d in zip(days, days[1:]) if p >= start and equity[p] > 0}


def _close_returns(symbol: str, price_only: bool = False) -> dict[str, float]:
    """Close-to-close returns. Default: split- and dividend-adjusted (total return).
    `price_only`: split-adjusted only, so a dividend shows as the price drop on the
    ex-date, the way it shows in an account's equity."""
    from alpaca.data.enums import Adjustment

    from trading_agent.data import alpaca_client

    kwargs = {"adjustment": Adjustment.SPLIT} if price_only else {}
    bars = alpaca_client.get_recent_bars(symbol, lookback_days=120, **kwargs)
    closes = {alpaca_client._bar_et_date(b): float(b["close"]) for b in bars}
    days = sorted(closes)
    return {d: closes[d] / closes[p] - 1 for p, d in zip(days, days[1:])}


def check_tracking(profile: str, equity: dict[str, float], start: str, max_te: float,
                   dividends: dict[str, float] | None = None) -> dict[str, Any]:
    """Daily return differences between the account and its recipe, both on price
    returns: the funds' bars are split-adjusted only, and dividend cash is taken out
    of the account's return on the day it is paid. Until 2026-12-21 this set the
    account (which drops by a dividend on the ex-date and gets it back as cash weeks
    later) against total-return bars, so SPY's 12-18 ex-date and MTUM's 12-15 one
    read as 0.28 and 0.07 points of tracking error and failed the check at 1.69%/yr,
    on a day the account matched the price-only recipe within 0.01. `dividends`
    None means the payments could not be read; the check still runs and says so."""
    core = (load_risk_limits(profile).get("core") or {})
    sat = core.get("satellite") or {}
    if sat.get("mode") != "etf":
        return _check("Tracks its recipe", NA, "the picks change monthly, so there is no fixed recipe to track; "
                      "see the returns below")
    weights = {str(core["symbol"]).upper(): float(core["target_pct_of_portfolio"]) / 100,
               str(sat["etf"]["symbol"]).upper(): float(sat["etf"]["target_pct_of_portfolio"]) / 100}
    account = _daily_returns(equity, start, dividends)
    fund = {s: _close_returns(s, price_only=True) for s in weights}
    diffs = [account[d] - sum(w * fund[s][d] for s, w in weights.items())
             for d in sorted(account) if all(d in fund[s] for s in weights)]
    if len(diffs) < 5:
        return _check("Tracks its recipe", NA, f"{len(diffs)} day(s) measured; needs 5")
    mean = sum(diffs) / len(diffs)
    sd = math.sqrt(sum((x - mean) ** 2 for x in diffs) / (len(diffs) - 1))
    te = sd * math.sqrt(252) * 100
    cumulative = (math.prod(1 + x for x in diffs) - 1) * 100
    recipe = " + ".join(f"{w:g} {s}" for s, w in weights.items())
    status = PASS if te <= max_te else FAIL
    paid = sum(v for d, v in (dividends or {}).items() if d in account)
    basis = ("dividend payments unreadable, so any paid in the window count as return"
             if dividends is None else
             f"price returns, ${paid:,.2f} of dividends paid in the window left out" if paid else "price returns")
    return _check("Tracks its recipe", status,
                  f"vs {recipe} over {len(diffs)} day(s): tracking error {te:.2f}%/yr (limit {max_te:g}%), "
                  f"cumulative difference {cumulative:+.2f}% ({basis})")


def performance(profile: str, equity: dict[str, float], live_equity: float | None, start: str) -> dict[str, Any]:
    """Since the close before `start`: the account, SPY, MTUM, and a 90% interval on
    the annualized excess over SPY. Information only, never a decision input."""
    before = [d for d in equity if d < start]
    base = equity[max(before)] if before else None
    out: dict[str, Any] = {"profile": profile}
    if base and live_equity:
        out["account_pct"] = round((live_equity / base - 1) * 100, 2)
    spy = _close_returns("SPY")
    mtum = _close_returns("MTUM")
    span = [d for d in sorted(spy) if d >= start]
    out["spy_pct"] = round((math.prod(1 + spy[d] for d in span) - 1) * 100, 2) if span else None
    out["mtum_pct"] = round((math.prod(1 + mtum.get(d, 0.0) for d in span) - 1) * 100, 2) if span else None
    account = _daily_returns(equity, start)
    excess = [account[d] - spy[d] for d in sorted(account) if d in spy]
    out["days"] = len(excess)
    if len(excess) >= 5:
        mean = sum(excess) / len(excess)
        sd = math.sqrt(sum((x - mean) ** 2 for x in excess) / (len(excess) - 1))
        out["excess_ann_pct"] = round(mean * 252 * 100, 1)
        out["excess_ann_ci_pct"] = round(Z90 * sd * math.sqrt(252) / math.sqrt(len(excess)) * 100, 1)
    return out


# --- the scorecard -----------------------------------------------------------------


def _clean_streak(days: list[str], sessions: dict[str, Any], bad: set[str], now: datetime) -> int:
    streak = 0
    for day in reversed([d for d in days if d in sessions and _due(d, (16, 15), now)]):
        if day in bad:
            break
        streak += 1
    return streak


def build_scorecard(as_of: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    from trading_agent.data import alpaca_client

    cfg = validation_cfg()
    now = (now or datetime.now(ET)).astimezone(ET)
    as_of = as_of or now.strftime("%Y-%m-%d")
    start = str(cfg.get("start") or as_of)
    review = str(cfg.get("review_date") or as_of)
    days = _weekdays(start, as_of)
    sessions = alpaca_client.get_trading_sessions(start, max(review, as_of))
    required = cfg.get("required_checkpoints") or {}

    accounts = []
    all_bad: set[str] = set()
    for profile in configured_profiles():
        checks: list[dict[str, Any]] = []
        perf: dict[str, Any] = {"profile": profile}
        checks.append(check_runs(profile, days, sessions, list(required.get(profile, ["pre_close"])), now))
        try:
            account = alpaca_client.get_account(profile)
            positions = alpaca_client.get_positions_for(profile)
            orders = alpaca_client.get_orders_since(profile, datetime.fromisoformat(start).replace(tzinfo=ET))
            open_orders = alpaca_client.get_open_orders_for(profile)
            equity = alpaca_client.get_equity_by_close(profile)
        except Exception as exc:  # noqa: BLE001 - an unreadable account is itself a failing check
            checks.append(_check("Account readable", FAIL, f"cannot read the account: {str(exc)[:200]}"))
        else:
            checks.extend(check_orders(profile, days, orders, float(cfg.get("max_avg_slippage_bps", 10)), as_of))
            checks.append(check_attempts(profile, days))
            checks.append(check_holdings(profile, account, positions, float(cfg.get("max_cash_pct", 5))))
            checks.append(check_stops(profile, positions, open_orders))
            checks.append(check_notifications(profile, days, sessions, now))
            try:
                try:
                    dividends = alpaca_client.get_dividend_cash(profile, start)
                except Exception as exc:  # noqa: BLE001 - measured without them, and the check says so
                    print(f"Could not read dividend payments for {profile}: {exc}")
                    dividends = None
                checks.append(check_tracking(profile, equity, start, float(cfg.get("max_tracking_error_pct", 1.0)),
                                             dividends))
                perf = performance(profile, equity, float(account.get("equity") or 0.0), start)
            except Exception as exc:  # noqa: BLE001
                checks.append(_check("Tracks its recipe", WARN, f"benchmark bars unavailable: {str(exc)[:160]}"))
        bad = set().union(*(c["bad_days"] for c in checks))
        if profile == cfg.get("live_candidate", MAIN_PROFILE):
            all_bad |= bad
        accounts.append({"profile": profile, "checks": checks, "performance": perf,
                         "failing": [c["name"] for c in checks if c["status"] == FAIL],
                         "clean_streak": _clean_streak(days, sessions, bad, now)})

    candidate = next((a for a in accounts if a["profile"] == cfg.get("live_candidate", MAIN_PROFILE)), accounts[0])
    need = int(cfg.get("min_consecutive_clean_days", 20))
    sessions_left = sum(1 for d in sessions if as_of < d <= review)
    streak = candidate["clean_streak"]
    reachable = streak + sessions_left >= need
    if candidate["failing"]:
        verdict = "ATTENTION"
    elif streak >= need:
        verdict = "READY"
    else:
        verdict = "ON TRACK" if reachable else "AT RISK"
    return {
        "as_of": as_of, "start": start, "review_date": review, "verdict": verdict,
        "live_candidate": candidate["profile"], "fallback": cfg.get("fallback"),
        "experiment_eligible_from": cfg.get("experiment_eligible_from"),
        "clean_streak": streak, "clean_needed": need, "sessions_left": sessions_left, "reachable": reachable,
        "accounts": accounts, "generated_at": datetime.now(timezone.utc).isoformat(),
    }


ICON = {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", NA: "n/a"}


def _label(profile: str) -> str:
    from trading_agent.reporting.comparison import _label as label

    return label(profile)


def scorecard_markdown(card: dict[str, Any]) -> str:
    lines = [
        f"# Go-live validation scorecard — {card['as_of']}",
        "",
        f"**Verdict: {card['verdict']}** for the live candidate ({_label(card['live_candidate'])}).",
        "",
        f"- Clean trading days in a row: **{card['clean_streak']} of {card['clean_needed']}** needed by the "
        f"{card['review_date']} review ({card['sessions_left']} session(s) left"
        + ("" if card["reachable"] else "; no longer reachable by the review date") + ").",
        f"- Failing checks on the candidate: {', '.join(next(a for a in card['accounts'] if a['profile'] == card['live_candidate'])['failing']) or 'none'}.",
        f"- Fallback if the candidate can't pass in time: {card['fallback']}.",
        f"- The agent-picks account is not a live candidate before {card['experiment_eligible_from']}.",
        "",
        "## The rule (fixed 2026-12-06, before any result)",
        "Go live with the candidate on the review date if every check below passes and the last "
        f"{card['clean_needed']} trading days were clean. Returns are reported but never decide it: seven weeks "
        "can't tell a better strategy from luck.",
    ]
    for account in card["accounts"]:
        lines += ["", f"## {_label(account['profile'])}", "", "| Check | Result | Detail |", "|---|---|---|"]
        for c in account["checks"]:
            lines.append(f"| {c['name']} | {ICON[c['status']]} | {c['detail']} |")
        for c in account["checks"]:
            if c["items"]:
                lines += ["", f"{c['name']}:"] + [f"- {item}" for item in c["items"][:15]]
        p = account["performance"]
        lines += ["", "Returns since the close before the start (information only, not a decision input):"]

        def pct(v: Any) -> str:
            return "unavailable" if v is None else f"{v:+.2f}%"

        lines.append(f"- account {pct(p.get('account_pct'))}, SPY {pct(p.get('spy_pct'))}, MTUM {pct(p.get('mtum_pct'))}")
        if p.get("excess_ann_pct") is not None:
            lines.append(f"- annualized excess over SPY {p['excess_ann_pct']:+.1f}% ± {p['excess_ann_ci_pct']:.1f}% "
                         f"(90% interval, {p['days']} days): far too wide to choose on")
        else:
            lines.append(f"- {p.get('days', 0)} day(s) measured; too few for an interval")
    return "\n".join(lines) + "\n"


def write_scorecard(card: dict[str, Any]) -> Path:
    from trading_agent.config import REPORTS_DIR

    out = REPORTS_DIR / "validation"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{card['as_of']}.md"
    path.write_text(scorecard_markdown(card))
    return path
