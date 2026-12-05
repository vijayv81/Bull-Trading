"""Guardrails, broker-side stops, profiles and the account comparison that came
with the 80/20 allocation (user instruction 2026-12-05)."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from trading_agent import config as cfg
from trading_agent import guardrails as g
from trading_agent.execute import protective_stops as ps
from trading_agent.guardrails import allocation_mode as real_allocation_mode

ET = ZoneInfo("America/New_York")


def _limits(mode="etf", execution=None):
    return lambda *a: {
        "position": {"max_position_pct_of_portfolio": 5.0},
        "portfolio": {"max_sector_concentration_pct": 30.0},
        "execution": execution or {},
        "core": {
            "enabled": True, "symbol": "SPY", "target_pct_of_portfolio": 80.0,
            "max_position_pct_of_portfolio": 85.0, "satellite_max_pct_of_portfolio": 22.0,
            "satellite": {
                "mode": mode,
                "etf": {"symbol": "MTUM", "target_pct_of_portfolio": 20.0, "max_position_pct_of_portfolio": 22.0},
                "momentum": {"stop_loss_pct": 12.0},
            },
        },
    }


@pytest.fixture(autouse=True)
def real_mode(monkeypatch):
    monkeypatch.setattr(g, "allocation_mode", real_allocation_mode)
    monkeypatch.setattr(g, "load_risk_limits", _limits())


# --- allocation mode -------------------------------------------------------------


def test_etf_mode_refuses_a_scored_stock_buy_but_not_funds_allocation_orders_or_sells():
    assert "allocation" in g.allocation_buy_reason({"ticker": "PG", "action": "BUY"})
    assert g.allocation_buy_reason({"ticker": "PG", "action": "SELL"}) is None
    assert g.allocation_buy_reason({"ticker": "PG", "action": "BUY", "allocation": True}) is None
    assert g.allocation_buy_reason({"ticker": "MTUM", "action": "BUY"}) is None
    assert g.allocation_buy_reason({"ticker": "SPY", "action": "BUY"}) is None


def test_signals_mode_and_no_satellite_restore_scored_buys(monkeypatch):
    monkeypatch.setattr(g, "load_risk_limits", _limits("signals"))
    assert g.allocation_buy_reason({"ticker": "PG", "action": "BUY"}) is None
    monkeypatch.setattr(g, "load_risk_limits", lambda *a: {"core": {"enabled": True, "symbol": "SPY"}})
    assert g.allocation_mode() == "signals"


def test_an_unknown_mode_is_an_error_not_a_guess(monkeypatch):
    monkeypatch.setattr(g, "load_risk_limits", _limits("yolo"))
    with pytest.raises(ValueError):
        g.allocation_mode()


def test_the_satellite_etf_has_its_own_cap_and_is_not_a_sector_bet(monkeypatch):
    monkeypatch.setattr(g, "_account", lambda: {"equity": 100_000})
    monkeypatch.setattr(g, "_existing_position_value", lambda s: 0.0)
    monkeypatch.setattr(g, "_reference_price", lambda s: 100.0)
    assert g.position_size_reason("MTUM", "BUY", 200, price=100.0) is None   # 20% under its 22% cap
    assert "22.0% cap" in g.position_size_reason("MTUM", "BUY", 230, price=100.0)
    assert "5.0% cap" in g.position_size_reason("PG", "BUY", 60, price=100.0)
    assert g.sector_concentration_reason("MTUM", "BUY", 200) is None


# --- earnings blackout -------------------------------------------------------------


@pytest.fixture
def earnings(monkeypatch):
    from trading_agent.data import market_data as md

    monkeypatch.setattr(g, "load_risk_limits", _limits(execution={
        "earnings_blackout": {"enabled": True, "days_before": 5, "days_after": 2}}))
    dates = {"AMD": ["2026-11-03", "2027-02-03"]}
    monkeypatch.setattr(md, "get_earnings_dates", lambda t: dates.get(t))


def test_a_buy_inside_the_window_is_refused(earnings):
    assert "2026-11-03" in g.earnings_blackout_reason("AMD", "BUY", on="2026-10-29")   # 3 trading days before
    assert "today" in g.earnings_blackout_reason("AMD", "BUY", on="2026-11-03")
    assert "ago" in g.earnings_blackout_reason("AMD", "BUY", on="2026-11-05")           # 2 after


def test_outside_the_window_sells_funds_and_unknown_dates_pass(earnings, monkeypatch):
    assert g.earnings_blackout_reason("AMD", "BUY", on="2026-10-26") is None  # 6 trading days before
    assert g.earnings_blackout_reason("AMD", "BUY", on="2026-11-06") is None  # 3 after
    assert g.earnings_blackout_reason("AMD", "SELL", on="2026-11-03") is None
    assert g.earnings_blackout_reason("MTUM", "BUY", on="2026-11-03") is None
    assert g.earnings_blackout_reason("XYZ", "BUY", on="2026-11-03") is None  # no date known: not blocked
    monkeypatch.setattr(g, "load_risk_limits", _limits(execution={"earnings_blackout": {"enabled": False}}))
    assert g.earnings_blackout_reason("AMD", "BUY", on="2026-11-03") is None


# --- market calendar ----------------------------------------------------------------


@pytest.fixture
def calendar(monkeypatch):
    from trading_agent.data import alpaca_client as ac

    sessions = {
        "2026-11-26": None,  # Thanksgiving
        "2026-11-27": (datetime(2026, 11, 27, 9, 30, tzinfo=ET), datetime(2026, 11, 27, 13, 0, tzinfo=ET)),
        "2026-12-07": (datetime(2026, 12, 7, 9, 30, tzinfo=ET), datetime(2026, 12, 7, 16, 0, tzinfo=ET)),
    }
    monkeypatch.setattr(ac, "get_trading_session", lambda day: sessions[day])


def test_a_holiday_skips_every_checkpoint(calendar):
    now = datetime(2026, 11, 26, 8, 45, tzinfo=ET)
    for checkpoint in ("pre_open", "pre_close"):
        assert "closed today" in g.market_session_reason(checkpoint, now)


def test_a_half_day_skips_what_comes_after_the_early_close(calendar):
    assert "13:00" in g.market_session_reason("pre_close", datetime(2026, 11, 27, 15, 45, tzinfo=ET))
    assert g.market_session_reason("midday", datetime(2026, 11, 27, 12, 30, tzinfo=ET)) is None
    assert g.market_session_reason("pre_open", datetime(2026, 11, 27, 8, 45, tzinfo=ET)) is None


def test_a_normal_day_runs_and_an_unreadable_calendar_fails_open(calendar, monkeypatch):
    assert g.market_session_reason("pre_close", datetime(2026, 12, 7, 15, 45, tzinfo=ET)) is None
    from trading_agent.data import alpaca_client as ac

    def down(day):
        raise RuntimeError("calendar unavailable")

    monkeypatch.setattr(ac, "get_trading_session", down)
    assert g.market_session_reason("pre_close", datetime(2026, 11, 26, 15, 45, tzinfo=ET)) is None
    monkeypatch.setattr(g, "load_risk_limits", _limits(execution={"skip_closed_sessions": False}))
    assert g.market_session_reason("pre_close", datetime(2026, 11, 26, 15, 45, tzinfo=ET)) is None


# --- broker-side stops ----------------------------------------------------------------


@pytest.fixture
def stops(monkeypatch):
    from trading_agent.data import alpaca_client as ac

    monkeypatch.setattr(g, "load_risk_limits", _limits("momentum"))
    state = {"positions": [], "orders": [], "placed": [], "cancelled": []}
    monkeypatch.setattr(ac, "get_positions", lambda: state["positions"])
    monkeypatch.setattr(ac, "get_open_orders", lambda symbol=None: state["orders"])
    monkeypatch.setattr(ac, "cancel_order", lambda oid: state["cancelled"].append(oid))
    monkeypatch.setattr(ac, "submit_stop_order", lambda s, q, p: state["placed"].append((s, q, p)) or {"id": "new"})
    return state


def test_a_held_pick_gets_a_stop_12pct_under_entry_and_funds_do_not(stops):
    stops["positions"] = [{"symbol": "NVDA", "qty": "20", "avg_entry_price": "200"},
                          {"symbol": "SPY", "qty": "130", "avg_entry_price": "600"}]
    changes = ps.sync_stops()
    assert stops["placed"] == [("NVDA", 20.0, 176.0)]
    assert changes[0]["status"] == "placed"


def test_a_matching_stop_is_left_alone_and_a_wrong_one_is_replaced(stops):
    stops["positions"] = [{"symbol": "NVDA", "qty": "20", "avg_entry_price": "200"}]
    stops["orders"] = [{"id": "s1", "symbol": "NVDA", "side": "sell", "type": "stop", "qty": "20", "stop_price": "176"}]
    assert ps.sync_stops() == []
    stops["orders"] = [{"id": "s1", "symbol": "NVDA", "side": "sell", "type": "stop", "qty": "15", "stop_price": "176"}]
    ps.sync_stops()
    assert stops["cancelled"] == ["s1"] and stops["placed"] == [("NVDA", 20.0, 176.0)]


def test_a_stop_for_something_no_longer_held_is_cancelled(stops):
    stops["orders"] = [{"id": "s9", "symbol": "AMD", "side": "sell", "type": "stop", "qty": "5", "stop_price": "400"},
                       {"id": "l1", "symbol": "SPY", "side": "buy", "type": "limit", "qty": "5"}]
    ps.sync_stops()
    assert stops["cancelled"] == ["s9"]  # the resting BUY limit is not a stop: untouched


def test_stops_only_exist_in_momentum_mode(stops, monkeypatch):
    monkeypatch.setattr(g, "load_risk_limits", _limits("etf"))
    stops["positions"] = [{"symbol": "PG", "qty": "20", "avg_entry_price": "170"}]
    assert ps.sync_stops() == [] and stops["placed"] == []


# --- profiles ---------------------------------------------------------------------------


def test_a_profile_overlay_is_merged_over_the_base_config(tmp_path, monkeypatch):
    (tmp_path / "profiles" / "exp").mkdir(parents=True)
    (tmp_path / "risk_limits.yaml").write_text("core:\n  symbol: SPY\n  satellite:\n    mode: etf\n    top: 1\n")
    (tmp_path / "profiles" / "exp" / "risk_limits.yaml").write_text("core:\n  satellite:\n    mode: momentum\n")
    (tmp_path / "agent_config.yaml").write_text("credentials:\n  alpaca_key_id_env_var: APCA_API_KEY_ID\n")
    (tmp_path / "profiles" / "exp" / "agent_config.yaml").write_text(
        "credentials:\n  alpaca_key_id_env_var: APCA_EXP_KEY\n  alpaca_secret_key_env_var: APCA_EXP_SECRET\n")
    monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path)
    merged = cfg.load_risk_limits("exp")["core"]
    assert merged == {"symbol": "SPY", "satellite": {"mode": "momentum", "top": 1}}
    assert cfg.load_risk_limits("main")["core"]["satellite"]["mode"] == "etf"
    assert cfg.alpaca_credential_env_vars("exp") == ("APCA_EXP_KEY", "APCA_EXP_SECRET")
    assert cfg.alpaca_credential_env_vars("main") == ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")
    assert cfg.configured_profiles() == ["main", "exp"]


def test_the_real_experiment_profile_runs_momentum_with_its_own_keys():
    assert cfg.load_risk_limits("experiment")["core"]["satellite"]["mode"] == "momentum"
    assert cfg.load_risk_limits("main")["core"]["satellite"]["mode"] == "etf"
    assert cfg.alpaca_credential_env_vars("experiment") == ("APCA_EXPERIMENT_API_KEY_ID", "APCA_EXPERIMENT_API_SECRET_KEY")


def test_a_second_accounts_messages_are_labelled(monkeypatch):
    from trading_agent.notify import senders

    monkeypatch.setattr(cfg, "PROFILE", "experiment")
    assert senders._profile_label("Daily summary") == "[experiment] Daily summary"
    monkeypatch.setattr(cfg, "PROFILE", "main")
    assert senders._profile_label("Daily summary") == "Daily summary"


# --- account comparison -------------------------------------------------------------------


def test_comparison_reports_each_account_and_never_fakes_a_missing_one(monkeypatch):
    from trading_agent.data import alpaca_client as ac
    from trading_agent.reporting import comparison as cmp

    monkeypatch.setattr(cmp, "configured_profiles", lambda: ["main", "experiment"])
    monkeypatch.setattr(cmp, "load_agent_config", lambda: {"reporting": {"comparison_since": "2026-12-07"}})
    monkeypatch.setattr(cmp, "load_risk_limits", _limits())

    def account(profile):
        if profile == "experiment":
            raise RuntimeError("Required environment variable 'APCA_EXPERIMENT_API_KEY_ID' is not set.")
        return {"equity": 101_000.0, "last_equity": 100_000.0}

    monkeypatch.setattr(ac, "get_account", account)
    monkeypatch.setattr(ac, "get_equity_by_close", lambda profile: {"2026-12-04": 100_000.0})
    monkeypatch.setattr(ac, "get_market_return_pct", lambda s, day=None: 0.5)
    monkeypatch.setattr(ac, "get_recent_bars", lambda s, lookback_days=0: [
        {"timestamp": "2026-12-04T05:00:00Z", "close": 600.0}, {"timestamp": "2026-12-08T05:00:00Z", "close": 606.0}])
    result = cmp.account_comparison("2026-12-08")
    lines = cmp.comparison_lines(result)
    assert "main: 80% SPY / 20% MTUM: today +1.00%, since start +1.00%" in lines[1]
    assert "unavailable" in lines[2] and "APCA_EXPERIMENT_API_KEY_ID" in lines[2]
    assert "SPY (benchmark): today +0.50%, since start +1.00%" in lines[3]


def test_no_comparison_with_a_single_account(monkeypatch):
    from trading_agent.reporting import comparison as cmp

    monkeypatch.setattr(cmp, "configured_profiles", lambda: ["main"])
    assert cmp.account_comparison("2026-12-08") is None


# --- split-adjusted bars --------------------------------------------------------------------


def test_scoring_bars_are_adjusted_and_the_closing_price_is_raw(monkeypatch):
    from alpaca.data.enums import Adjustment

    from trading_agent.data import alpaca_client as ac

    seen = []
    monkeypatch.setattr(ac, "get_recent_bars", lambda s, lookback_days=120, adjustment=ac.BAR_ADJUSTMENT: seen.append(adjustment) or [])
    ac.get_closing_price("MTUM", "2026-12-04")
    assert seen == [Adjustment.RAW]
    assert ac.BAR_ADJUSTMENT == Adjustment.ALL
