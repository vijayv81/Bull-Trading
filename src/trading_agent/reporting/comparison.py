"""Every configured account side by side with SPY: today, and since the current
setup began (`reporting.comparison_since`).

Per user instruction 2026-12-05: the main account runs 80% SPY / 20% MTUM and the
experiment account the same core with the agent's own momentum picks, so this
shows, with real fills, whether the agent's picks beat the ETF. Read-only: each
account is read with its own keys (config/profiles/<name>/agent_config.yaml names
the env vars). "Exclude, don't fake": an account or a return that can't be read
is reported unavailable with the reason, never as 0%.
"""

from __future__ import annotations

from typing import Any

from trading_agent.config import configured_profiles, load_agent_config, load_risk_limits

BENCHMARK = "SPY"


def _label(profile: str) -> str:
    core = load_risk_limits(profile).get("core") or {}
    if not core.get("enabled"):
        return profile
    sat = core.get("satellite") or {}
    mode = sat.get("mode") or "signals"
    sat_pct = 100 - float(core.get("target_pct_of_portfolio", 0))
    what = {
        "etf": str((sat.get("etf") or {}).get("symbol", "ETF")),
        "momentum": "agent momentum picks",
        "signals": "scored stock picks",
    }.get(mode, mode)
    return f"{profile}: {core.get('target_pct_of_portfolio'):g}% {core.get('symbol')} / {sat_pct:g}% {what}"


def _pct(new: float, old: float) -> float | None:
    return round((new / old - 1) * 100, 2) if old else None


def _account_row(profile: str, since: str | None) -> dict[str, Any]:
    from trading_agent.data import alpaca_client

    row: dict[str, Any] = {"profile": profile, "label": _label(profile), "error": None}
    try:
        account = alpaca_client.get_account(profile)
        equity = float(account["equity"])
        row["equity"] = round(equity, 2)
        row["today_pct"] = _pct(equity, float(account.get("last_equity") or 0.0))
        if since:
            history = alpaca_client.get_equity_by_close(profile)
            before = [d for d in history if d < since]
            base = history[max(before)] if before else (history[min(history)] if history else None)
            row["since_pct"] = _pct(equity, base) if base else None
    except Exception as exc:  # noqa: BLE001 - one unreadable account must not sink the summary
        row["error"] = str(exc)[:200]
    return row


def _benchmark_row(day: str, since: str | None) -> dict[str, Any]:
    from trading_agent.data import alpaca_client

    row: dict[str, Any] = {"profile": BENCHMARK, "label": f"{BENCHMARK} (benchmark)", "error": None}
    row["today_pct"] = alpaca_client.get_market_return_pct(BENCHMARK, day=day)
    if since:
        try:
            bars = alpaca_client.get_recent_bars(BENCHMARK, lookback_days=400)
            closes = {alpaca_client._bar_et_date(b): float(b["close"]) for b in bars}
            before = [d for d in closes if d < since]
            latest = max(d for d in closes if d <= day) if any(d <= day for d in closes) else None
            row["since_pct"] = _pct(closes[latest], closes[max(before)]) if before and latest else None
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)[:200]
    return row


def account_comparison(day: str) -> dict[str, Any] | None:
    """None when only one account is configured (nothing to compare)."""
    profiles = configured_profiles()
    if len(profiles) < 2:
        return None
    since = (load_agent_config().get("reporting") or {}).get("comparison_since")
    since = str(since) if since else None
    return {
        "since": since,
        "rows": [_account_row(p, since) for p in profiles] + [_benchmark_row(day, since)],
    }


def comparison_lines(comparison: dict[str, Any]) -> list[str]:
    def fmt(value: float | None) -> str:
        return "unavailable" if value is None else f"{value:+.2f}%"

    since = comparison.get("since")
    lines = ["Accounts vs SPY" + (f" (since the close before {since})" if since else "") + ":"]
    for row in comparison["rows"]:
        if row.get("error") and row.get("today_pct") is None:
            lines.append(f"- {row['label']}: unavailable — {row['error']}")
            continue
        text = f"- {row['label']}: today {fmt(row.get('today_pct'))}"
        if since:
            text += f", since start {fmt(row.get('since_pct'))}"
        lines.append(text)
    return lines
