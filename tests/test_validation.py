"""The go-live validation scorecard, the run log and the send log (user
instruction 2026-12-06: a live account in late January, chosen by a rule
fixed in advance, not by seven weeks of returns)."""

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from trading_agent import orchestrator as orch
from trading_agent import run_log
from trading_agent.reporting import validation as v
from trading_agent.data.alpaca_client import get_dividend_cash as real_get_dividend_cash

ET = ZoneInfo("America/New_York")
FULL = lambda d: (datetime.fromisoformat(f"{d}T09:30").replace(tzinfo=ET),  # noqa: E731
                  datetime.fromisoformat(f"{d}T16:00").replace(tzinfo=ET))
HALF = lambda d: (FULL(d)[0], datetime.fromisoformat(f"{d}T13:00").replace(tzinfo=ET))  # noqa: E731


def _limits(mode="etf"):
    return lambda *a: {"core": {
        "enabled": True, "symbol": "SPY", "target_pct_of_portfolio": 80.0, "rebalance_band_pct": 3.0,
        "satellite": {"mode": mode, "rebalance_band_pct": 2.0,
                      "etf": {"symbol": "MTUM", "target_pct_of_portfolio": 20.0},
                      "momentum": {"pct_of_portfolio": 20.0, "top_n": 5}}}}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(v, "profile_root", lambda profile: tmp_path / profile)
    monkeypatch.setattr(v, "load_risk_limits", _limits())

    def write(profile, *parts, payload):
        path = tmp_path / profile / "data"
        for part in parts:
            path = path / part
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload))

    return write


NOW = datetime(2026, 12, 28, 18, 0, tzinfo=ET)  # a Monday evening


# --- scheduled runs ----------------------------------------------------------------


def test_every_trading_day_needs_a_recorded_run(data):
    sessions = {"2026-12-23": FULL("2026-12-23"), "2026-12-24": HALF("2026-12-24"), "2026-12-28": FULL("2026-12-28")}
    data("main", "runs", "2026-12-23", "checkpoint_pre_close.json", payload=[{"status": "ran"}])
    data("main", "runs", "2026-12-24", "checkpoint_pre_close.json", payload=[{"status": "skipped"}])
    days = ["2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28"]
    check = v.check_runs("main", days, sessions, ["pre_close"], NOW)
    assert check["status"] == v.FAIL
    assert check["items"] == ["2026-12-28 pre_close: no run recorded"]  # 12-24 half-day and 12-25 holiday are fine
    assert check["bad_days"] == {"2026-12-28"}


def test_a_run_on_a_closed_day_or_after_an_early_close_fails(data):
    sessions = {"2026-12-24": HALF("2026-12-24")}
    data("main", "runs", "2026-12-24", "checkpoint_pre_close.json", payload=[{"status": "ran"}])
    data("main", "runs", "2026-12-25", "checkpoint_pre_close.json", payload=[{"status": "ran"}])
    check = v.check_runs("main", ["2026-12-24", "2026-12-25"], sessions, ["pre_close"], NOW)
    assert check["status"] == v.FAIL and len(check["items"]) == 2


def test_a_run_not_due_yet_and_a_halt_both_count_as_fine(data):
    sessions = {"2026-12-28": FULL("2026-12-28"), "2026-12-29": FULL("2026-12-29")}
    data("main", "runs", "2026-12-28", "checkpoint_pre_close.json", payload=[{"status": "halted"}])
    check = v.check_runs("main", ["2026-12-28", "2026-12-29"], sessions, ["pre_close"], NOW)
    assert check["status"] == v.PASS


def test_an_errored_run_fails(data):
    sessions = {"2026-12-28": FULL("2026-12-28")}
    data("main", "runs", "2026-12-28", "checkpoint_pre_close.json", payload=[{"status": "error", "reason": "boom"}])
    assert v.check_runs("main", ["2026-12-28"], sessions, ["pre_close"], NOW)["status"] == v.FAIL


# --- orders ------------------------------------------------------------------------


def test_orders_fill_slippage_and_unexpected(data):
    data("main", "trades", "2026-12-07", "orders_submitted.json", payload=[
        {"order": {"id": "a"}, "source": "allocation", "recommendation": {"ticker": "SPY", "action": "BUY", "reference_price": 600.0}},
        {"order": {"id": "b"}, "source": "allocation", "recommendation": {"ticker": "PG", "action": "SELL", "reference_price": 150.0}},
        {"order": {"id": "c"}, "source": "allocation", "recommendation": {"ticker": "MTUM", "action": "BUY", "reference_price": 250.0}},
    ])
    data("main", "trades", "2026-12-07", "protective_stops.json", payload=[{"order_id": "s"}])
    orders = [
        {"id": "a", "status": "filled", "side": "buy", "filled_avg_price": "600.30"},   # +5 bps
        {"id": "b", "status": "filled", "side": "sell", "filled_avg_price": "149.85"},  # sold 10 bps under
        {"id": "c", "status": "expired", "side": "buy"},
        {"id": "s", "status": "new", "side": "sell", "type": "stop"},
        {"id": "x", "status": "filled", "side": "buy", "symbol": "TSLA", "qty": "3", "type": "market",
         "submitted_at": "2026-12-08T15:00:00Z"},
    ]
    fills, slip, unexpected = v.check_orders("main", ["2026-12-07", "2026-12-08"], orders, 10.0, "2026-12-09")
    assert fills["status"] == v.FAIL and "MTUM: expired" in fills["items"][0]
    assert slip["status"] == v.PASS and "+7.5 bps" in slip["detail"]
    assert unexpected["status"] == v.FAIL and "TSLA" in unexpected["items"][0]


def test_an_order_still_working_today_is_not_a_failure(data):
    data("main", "trades", "2026-12-09", "orders_submitted.json", payload=[
        {"order": {"id": "a"}, "recommendation": {"ticker": "SPY", "action": "BUY"}}])
    fills, _, _ = v.check_orders("main", ["2026-12-09"], [{"id": "a", "status": "accepted"}], 10.0, "2026-12-09")
    assert fills["status"] == v.PASS and "1 still working today" in fills["detail"]
    fills, _, _ = v.check_orders("main", ["2026-12-09"], [{"id": "a", "status": "expired"}], 10.0, "2026-12-10")
    assert fills["status"] == v.FAIL  # the next day, an unfilled DAY order has expired


def test_slippage_over_the_limit_fails(data):
    data("main", "trades", "2026-12-07", "orders_submitted.json", payload=[
        {"order": {"id": "a"}, "recommendation": {"ticker": "SPY", "action": "BUY", "reference_price": 600.0}}])
    _, slip, _ = v.check_orders("main", ["2026-12-07"], [{"id": "a", "status": "filled", "side": "buy",
                                                           "filled_avg_price": "601.2"}], 10.0, "2026-12-08")
    assert slip["status"] == v.FAIL  # +20 bps


def test_allocation_errors_fail_and_refusals_warn(data):
    data("main", "trades", "2026-12-07", "auto_apply_attempts_pre_close.json", payload=[
        {"source": "allocation", "status": "refused", "ticker": "SPY", "reason": "down 2.1% today"}])
    assert v.check_attempts("main", ["2026-12-07"])["status"] == v.WARN
    data("main", "trades", "2026-12-08", "auto_apply_attempts_pre_close.json", payload=[
        {"source": "allocation", "status": "error", "ticker": "MTUM", "reason": "no quote"}])
    check = v.check_attempts("main", ["2026-12-07", "2026-12-08"])
    assert check["status"] == v.FAIL and check["bad_days"] == {"2026-12-08"}


# --- holdings and stops ---------------------------------------------------------------


def _pos(symbol, value, qty=1):
    return {"symbol": symbol, "market_value": value, "qty": qty}


def test_holdings_match_the_etf_recipe(data):
    account = {"equity": 100_000, "cash": 1_000}
    ok = v.check_holdings("main", account, [_pos("SPY", 79_500), _pos("MTUM", 19_500)], 5.0)
    assert ok["status"] == v.PASS
    bad = v.check_holdings("main", {"equity": 100_000, "cash": 20_000},
                           [_pos("SPY", 60_000), _pos("MTUM", 15_000), _pos("PG", 5_000)], 5.0)
    assert bad["status"] == v.FAIL
    assert any("PG" in i for i in bad["items"]) and any("cash" in i for i in bad["items"])
    assert v.check_holdings("main", account, [], 5.0)["status"] == v.NA


def test_momentum_cash_allows_for_empty_pick_slots(data, monkeypatch):
    monkeypatch.setattr(v, "load_risk_limits", _limits("momentum"))
    positions = [_pos("SPY", 80_000)] + [_pos(s, 4_000) for s in "ABC"]  # two slots stopped out
    assert v.check_holdings("experiment", {"equity": 100_000, "cash": 8_000}, positions, 5.0)["status"] == v.PASS
    assert v.check_holdings("experiment", {"equity": 100_000, "cash": 16_000}, positions, 5.0)["status"] == v.FAIL


def test_every_pick_needs_its_stop(data, monkeypatch):
    monkeypatch.setattr(v, "load_risk_limits", _limits("momentum"))
    positions = [_pos("SPY", 80_000, 130), _pos("NVDA", 4_000, 20), _pos("AMD", 4_000, 10)]
    orders = [{"symbol": "NVDA", "type": "stop", "side": "sell", "qty": "20"}]
    check = v.check_stops("experiment", positions, orders)
    assert check["status"] == v.FAIL and check["items"] == ["AMD: 10 held, stop qty none"]
    monkeypatch.setattr(v, "load_risk_limits", _limits("etf"))
    assert v.check_stops("main", positions, orders)["status"] == v.NA


# --- emails ---------------------------------------------------------------------------


def test_a_daily_summary_is_needed_every_trading_day(data, monkeypatch):
    monkeypatch.setattr(v, "load_agent_config", lambda *a: {"notifications": {"daily_summary_enabled": True}})
    sessions = {"2026-12-23": FULL("2026-12-23"), "2026-12-28": FULL("2026-12-28")}
    data("main", "notifications", "2026-12-23", "sent.json",
         payload=[{"ok": True, "subject": "[Bull-Trading] Daily summary — 2026-12-23"}])
    before_due = NOW.replace(hour=17, minute=0)
    check = v.check_notifications("main", ["2026-12-23", "2026-12-28"], sessions, before_due)
    assert check["status"] == v.PASS  # 12-28's summary isn't due until 17:15
    data("main", "notifications", "2026-12-28", "sent.json", payload=[{"ok": False, "subject": "x", "error": "403"}])
    check = v.check_notifications("main", ["2026-12-23", "2026-12-28"], sessions, NOW)
    assert check["status"] == v.FAIL and check["bad_days"] == {"2026-12-28"}


# --- tracking ---------------------------------------------------------------------------


def test_tracking_error_against_the_recipe(data, monkeypatch):
    days = [f"2026-12-{d:02d}" for d in (7, 8, 9, 10, 11, 14, 15)]
    spy = {d: 0.01 * (1 if i % 2 else -1) for i, d in enumerate(days)}
    mtum = {d: 0.02 * (1 if i % 2 else -1) for i, d in enumerate(days)}
    monkeypatch.setattr(v, "_close_returns", lambda s, price_only=False: spy if s == "SPY" else mtum)
    equity, value = {}, 100_000.0
    for i, d in enumerate(days):
        if i:
            value *= 1 + 0.8 * spy[d] + 0.2 * mtum[d]
        equity[d] = value
    check = v.check_tracking("main", equity, "2026-12-07", 1.0)
    assert check["status"] == v.PASS and "0.00%/yr" in check["detail"]
    equity[days[3]] *= 1.02  # a day the account did something the recipe didn't
    assert v.check_tracking("main", equity, "2026-12-07", 1.0)["status"] == v.FAIL


def _price_only_recipe(monkeypatch):
    """SPY and MTUM price returns around their December ex-dates; asserts the check
    asks for price-only bars."""
    days = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21"]
    spy = dict(zip(days, [0.0026, -0.0111, -0.0127, 0.0110, 0.0330, 0.0115, 0.0042]))
    mtum = dict(zip(days, [-0.0025, -0.0099, -0.0112, 0.0273, 0.0389, 0.0070, -0.0065]))

    def close_returns(symbol, price_only=False):
        assert price_only, "the recipe must be measured on price returns, like the account"
        return spy if symbol == "SPY" else mtum

    monkeypatch.setattr(v, "_close_returns", close_returns)
    equity, value = {}, 72_000.0
    for i, d in enumerate(days):
        if i:
            value *= 1 + 0.8 * spy[d] + 0.2 * mtum[d]
        equity[d] = value
    return days, equity


def test_ex_dividend_days_are_not_tracking_error(data, monkeypatch):
    # 12-15 (MTUM) and 12-18 (SPY) went ex-dividend: the account dropped with the
    # price, and the old total-return comparison read that as a 1.69%/yr FAIL.
    days, equity = _price_only_recipe(monkeypatch)
    check = v.check_tracking("main", equity, "2026-12-11", 1.0, {})
    assert check["status"] == v.PASS and "0.00%/yr" in check["detail"]
    assert "(price returns)" in check["detail"]


def test_dividend_cash_is_left_out_on_its_pay_day(data, monkeypatch):
    days, equity = _price_only_recipe(monkeypatch)
    for d in days[days.index("2026-12-16"):]:
        equity[d] += 90.0  # the COST dividend that arrived as cash on 12-16
    te = lambda check: float(re.search(r"tracking error ([0-9.]+)%/yr", check["detail"]).group(1))  # noqa: E731
    with_cash = v.check_tracking("main", equity, "2026-12-11", 1.0, {"2026-12-16": 90.0})
    # Only the idle $90 itself is left (it sits in cash while the market moves).
    assert with_cash["status"] == v.PASS and te(with_cash) < 0.1
    assert "$90.00 of dividends paid in the window left out" in with_cash["detail"]
    unread = v.check_tracking("main", equity, "2026-12-11", 1.0, None)
    assert "dividend payments unreadable" in unread["detail"] and te(unread) > 0.5


def test_get_dividend_cash_nets_withholding_and_pages(monkeypatch):
    from trading_agent.data import alpaca_client as ac

    pages = [
        [{"id": f"a{i}", "date": "2026-12-01", "net_amount": "1"} for i in range(ac.DIVIDEND_PAGE_SIZE - 1)]
        + [{"id": "last", "date": "2026-12-16", "net_amount": "90"}],
        [{"id": "b1", "date": "2026-12-16", "net_amount": "-13.5"},  # withholding offsets it
         {"id": "b2", "date": "2027-01-30", "net_amount": "187.63"}],
    ]
    calls = []

    class Client:
        def get(self, path, params):
            calls.append((path, dict(params)))
            return pages[len(calls) - 1]

    monkeypatch.setattr(ac, "_client_for", lambda profile: Client())
    out = real_get_dividend_cash("main", "2026-12-07")
    assert out == {"2026-12-16": 76.5, "2027-01-30": 187.63}  # 12-01 is before `since`
    assert calls[0][0] == "/account/activities" and calls[0][1]["after"] == "2026-12-07"
    assert calls[1][1]["page_token"] == "last"


# --- the verdict --------------------------------------------------------------------------


def _scorecard(monkeypatch, failing=False, bad=frozenset(), sessions_left=10):
    from trading_agent.data import alpaca_client as ac

    days = v._weekdays("2026-12-07", "2026-12-28")
    sessions = {d: FULL(d) for d in days if d != "2026-12-25"}
    sessions.update({f"2027-01-{d:02d}": FULL(f"2027-01-{d:02d}") for d in range(4, 4 + sessions_left)})
    monkeypatch.setattr(v, "validation_cfg", lambda: {"start": "2026-12-07", "review_date": "2027-01-22",
                                                      "live_candidate": "main", "min_consecutive_clean_days": 20,
                                                      "fallback": "100% SPY", "experiment_eligible_from": "2027-12-07"})
    monkeypatch.setattr(v, "configured_profiles", lambda: ["main"])
    monkeypatch.setattr(ac, "get_trading_sessions", lambda a, b: sessions)
    for name in ("get_account", "get_positions_for", "get_orders_since", "get_open_orders_for", "get_equity_by_close"):
        monkeypatch.setattr(ac, name, lambda *a, **k: {} if "account" in name or "equity" in name else [])
    check = v._check("Scheduled runs", v.FAIL if failing else v.PASS, "", bad_days=set(bad))
    monkeypatch.setattr(v, "check_runs", lambda *a: check)
    for name in ("check_attempts", "check_holdings", "check_stops", "check_notifications", "check_tracking"):
        monkeypatch.setattr(v, name, lambda *a: v._check(name, v.PASS, ""))
    monkeypatch.setattr(v, "check_orders", lambda *a: (v._check("o", v.PASS, ""),) * 3)
    monkeypatch.setattr(v, "performance", lambda *a: {"days": 0})
    return v.build_scorecard("2026-12-28", now=NOW)


def test_verdicts(monkeypatch):
    card = _scorecard(monkeypatch)
    assert card["verdict"] == "ON TRACK" and card["clean_streak"] == 15  # 12-07..12-28 less 12-25
    assert _scorecard(monkeypatch, failing=True)["verdict"] == "ATTENTION"
    late = _scorecard(monkeypatch, bad={"2026-12-28"}, sessions_left=3)
    assert late["clean_streak"] == 0 and late["verdict"] == "AT RISK"


def test_the_markdown_states_the_rule_and_never_decides_on_returns(monkeypatch):
    monkeypatch.setattr(v, "_label", lambda p: p)
    text = v.scorecard_markdown(_scorecard(monkeypatch))
    assert "Verdict: ON TRACK" in text and "15 of 20" in text and "never decide" in text


# --- run log and send log -----------------------------------------------------------------


def test_every_checkpoint_exit_is_recorded(monkeypatch, tmp_path):
    runs = []
    monkeypatch.setattr(orch, "record_run", lambda cp, status, **k: runs.append((cp, status)))
    monkeypatch.setattr(orch, "market_session_reason", lambda cp: "closed today")
    orch.run_checkpoint("midday")
    monkeypatch.setattr(orch, "market_session_reason", lambda cp: None)
    monkeypatch.setattr(orch, "_run_open_checkpoint", lambda cp, t, s: s.update(recommendations=2) or [1, 2])
    assert orch.run_checkpoint("midday") == [1, 2]

    def halt(*a):
        raise orch.RoutineHalted("down 2.5%")

    monkeypatch.setattr(orch, "_run_open_checkpoint", halt)
    with pytest.raises(orch.RoutineHalted):
        orch.run_checkpoint("midday")

    def boom(*a):
        raise RuntimeError("bug")

    monkeypatch.setattr(orch, "_run_open_checkpoint", boom)
    with pytest.raises(RuntimeError):
        orch.run_checkpoint("midday")
    assert runs == [("midday", "skipped"), ("midday", "ran"), ("midday", "halted"), ("midday", "error")]


def test_the_run_log_writes_a_record(tmp_path, monkeypatch):
    monkeypatch.setattr(run_log, "RUNS_DIR", tmp_path)
    run_log.record_run("pre_close", "ran", recommendations=0)
    record = json.loads(next(tmp_path.rglob("checkpoint_pre_close.json")).read_text())[0]
    assert record["status"] == "ran" and record["checkpoint"] == "pre_close"


def test_each_send_is_logged_success_or_failure(tmp_path, monkeypatch):
    from trading_agent.notify import senders

    monkeypatch.setattr(senders, "NOTIFICATIONS_DIR", tmp_path)
    monkeypatch.setenv("NOTIFY_EMAIL_ADDRESS", "someone@example.com")
    monkeypatch.setattr(senders, "_send_via_resend", lambda *a, **k: None)
    senders._send_logged("email", "someone@example.com", "Daily summary", "body")

    def fail(*a, **k):
        raise RuntimeError("403 Forbidden")

    monkeypatch.setattr(senders, "_send_via_resend", fail)
    with pytest.raises(RuntimeError):
        senders._send_logged("email", "someone@example.com", "Digest", "body")
    log = json.loads(next(tmp_path.rglob("sent.json")).read_text())
    assert [(e["subject"], e["ok"]) for e in log] == [("Daily summary", True), ("Digest", False)]
    assert "body" not in json.dumps(log)  # never the message itself


def test_days_before_a_log_existed_are_not_failures(data):
    sessions = {d: FULL(d) for d in ("2026-12-07", "2026-12-08", "2026-12-09")}
    days = list(sessions)
    assert v.check_runs("main", days, sessions, ["pre_close"], NOW)["status"] == v.NA
    data("main", "runs", "2026-12-08", "checkpoint_pre_close.json", payload=[{"status": "ran"}])
    data("main", "runs", "2026-12-09", "checkpoint_pre_close.json", payload=[{"status": "ran"}])
    check = v.check_runs("main", days, sessions, ["pre_close"], NOW)
    assert check["status"] == v.PASS and "since 2026-12-08" in check["detail"]  # 12-07 predates the log
