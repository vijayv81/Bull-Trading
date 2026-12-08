"""Target allocation (execute/allocation.py), per user instruction 2026-12-05:
80% SPY / 20% MTUM on the main account, the same core with the agent's monthly
momentum picks on the experiment account."""

import pytest

from trading_agent import guardrails as g
from trading_agent import orchestrator as orch
from trading_agent.execute import allocation as al
from trading_agent.guardrails import allocation_mode as real_allocation_mode

SATELLITE = {
    "mode": "etf",
    "rebalance_band_pct": 2.0,
    "etf": {"symbol": "MTUM", "target_pct_of_portfolio": 20.0, "max_position_pct_of_portfolio": 22.0},
    "momentum": {"pct_of_portfolio": 20.0, "top_n": 2, "keep_rank": 3, "lookback_sessions": 5,
                 "skip_sessions": 1, "stop_loss_pct": 12.0, "research_veto_sentiment_at_or_below": None},
}


def _limits(mode="etf", **core_extra):
    core = {
        "enabled": True, "symbol": "SPY", "checkpoint": "pre_close", "target_pct_of_portfolio": 80.0,
        "rebalance_band_pct": 3.0, "max_order_pct_of_portfolio": 80.0, "max_position_pct_of_portfolio": 85.0,
        "satellite_max_pct_of_portfolio": 22.0, "satellite": {**SATELLITE, "mode": mode}, **core_extra,
    }
    return lambda *a: {
        "position": {"max_position_pct_of_portfolio": 5.0},
        "portfolio": {"max_sector_concentration_pct": 30.0},
        "execution": {"limit_slippage_pct": 1.0, "earnings_blackout": {"enabled": True, "days_before": 5,
                                                                     "days_after": 2}},
        "core": core,
    }


class Broker:
    """A fake account: positions, cash, quotes, and the orders placed against it."""

    def __init__(self, equity=100_000.0, cash=100_000.0, positions=None, prices=None):
        self.equity, self.cash = equity, cash
        self.positions = positions or {}
        self.prices = {"SPY": 600.0, "MTUM": 250.0, **(prices or {})}
        self.orders, self.cancelled = [], []

    def account(self, *a):
        return {"equity": self.equity, "cash": self.cash, "last_equity": self.equity}

    def get_positions(self):
        return [{"symbol": s, "qty": q, "market_value": q * self.prices.get(s, 10.0), "avg_entry_price": 1}
                for s, q in self.positions.items()]

    def submit(self, rec, qty, source="human"):
        self.orders.append((rec["action"], rec["ticker"], qty, source, rec))
        if rec["action"] == "SELL":  # fills at once, like a market order at pre_close
            self.cash += qty * self.prices.get(rec["ticker"], 10.0)
            self.positions.pop(rec["ticker"], None)
        return {"id": f"o{len(self.orders)}", "status": "filled" if rec["action"] == "SELL" else "accepted"}


@pytest.fixture
def broker(monkeypatch):
    from trading_agent.data import alpaca_client as ac

    b = Broker()
    monkeypatch.setattr(g, "load_risk_limits", _limits())
    monkeypatch.setattr(g, "allocation_mode", real_allocation_mode)
    monkeypatch.setattr(ac, "get_account", b.account)
    monkeypatch.setattr(ac, "get_positions", b.get_positions)
    monkeypatch.setattr(ac, "get_latest_quote", lambda s: {"ask_price": b.prices[s], "bid_price": b.prices[s]})
    monkeypatch.setattr(ac, "get_live_price", lambda s: (None, None))
    monkeypatch.setattr(ac, "get_order", lambda oid: {"id": oid, "status": "filled"})
    monkeypatch.setattr(ac, "get_open_orders", lambda symbol=None: [])
    monkeypatch.setattr(ac, "cancel_order", lambda oid: b.cancelled.append(oid))
    monkeypatch.setattr(al, "submit_approved_order", b.submit)
    monkeypatch.setattr(al, "daily_loss_reason", lambda: None)
    monkeypatch.setattr(al, "FILL_POLL_S", 0)
    return b


def test_off_or_another_checkpoint_does_nothing(broker, monkeypatch):
    assert al.rebalance("midday") == []
    monkeypatch.setattr(g, "load_risk_limits", lambda *a: {"core": {"enabled": False}})
    assert al.rebalance("pre_close") == []
    assert broker.orders == []


def test_signals_mode_is_the_original_core_top_up(broker, monkeypatch):
    monkeypatch.setattr(g, "load_risk_limits", _limits("signals"))
    monkeypatch.setattr(al, "core_rebalance", lambda cp: [{"ticker": "SPY", "status": "core"}])
    assert al.rebalance("pre_close") == [{"ticker": "SPY", "status": "core"}]


def test_etf_mode_sells_the_stocks_then_buys_spy_and_mtum_from_cash(broker):
    # The main account on 12-04: ~34% SPY, nine stocks, ~32% cash.
    broker.prices.update({"ABBV": 285.0, "PG": 175.0})
    broker.positions = {"SPY": 40, "ABBV": 10, "PG": 20}
    broker.cash = 100_000 - 40 * 600 - 10 * 285 - 20 * 175
    out = al.rebalance("pre_close")

    sells = [(o[1], o[2]) for o in broker.orders if o[0] == "SELL"]
    buys = [(o[1], o[2]) for o in broker.orders if o[0] == "BUY"]
    assert sorted(sells) == [("ABBV", 10), ("PG", 20)]
    assert [b[0] for b in buys] == ["SPY", "MTUM"]  # core first
    spy_qty, mtum_qty = buys[0][1], buys[1][1]
    assert 40 * 600 + spy_qty * 600 <= 80_000 and 40 * 600 + (spy_qty + 1) * 606 > 80_000 * 0.99
    assert mtum_qty * 250 <= 20_000
    assert sum(q * broker.prices[s] * 1.01 for s, q in buys) <= 100_000 - 40 * 600 + 1e-6  # never margin
    assert all(o[3] == "allocation" and o[4]["allocation"] for o in broker.orders)
    assert {r["ticker"]: r["status"] for r in out} == {"ABBV": "submitted", "PG": "submitted",
                                                       "SPY": "submitted", "MTUM": "submitted"}


def test_etf_mode_within_the_band_places_nothing(broker):
    broker.positions = {"SPY": 132, "MTUM": 78}  # 79.2% and 19.5%
    broker.cash = 100_000 - 132 * 600 - 78 * 250
    assert al.rebalance("pre_close") == []


def test_a_halt_still_sells_but_buys_wait(broker, monkeypatch):
    monkeypatch.setattr(al, "daily_loss_reason", lambda: "down 2.1% today")
    broker.positions = {"PG": 20}
    broker.prices["PG"] = 175.0
    al.rebalance("pre_close")
    assert [o[0] for o in broker.orders] == ["SELL"]


def test_a_refused_order_is_recorded_not_raised(broker, monkeypatch):
    from trading_agent.execute.order_manager import OrderRefused

    def refuse(rec, qty, source="human"):
        raise OrderRefused("spread too wide")

    monkeypatch.setattr(al, "submit_approved_order", refuse)
    out = al.rebalance("pre_close")
    assert {r["ticker"]: r["status"] for r in out} == {"SPY": "refused", "MTUM": "refused"}


def test_a_sell_cancels_resting_orders_first(broker, monkeypatch):
    from trading_agent.data import alpaca_client as ac

    monkeypatch.setattr(ac, "get_open_orders", lambda symbol=None: [{"id": f"stop-{symbol}"}])
    broker.positions = {"PG": 20}
    broker.prices["PG"] = 175.0
    al.rebalance("pre_close")
    assert broker.cancelled == ["stop-PG"]


# --- momentum picks -----------------------------------------------------------


def _bars(closes):
    return [{"close": c} for c in closes]


def test_momentum_ranking_is_12_1_best_first_and_skips_short_histories(monkeypatch):
    from trading_agent.data import alpaca_client as ac

    monkeypatch.setattr(ac, "get_recent_bars_multi", lambda syms, lookback_days=0: {
        "AAA": _bars([10, 11, 12, 13, 14, 20, 99]),  # 11 five sessions back -> 20 (the latest, 99, is skipped)
        "BBB": _bars([10, 10, 10, 10, 10, 15, 1]),    # +50%
        "CCC": _bars([10, 9, 8]),                     # too short: left out, not guessed
    })
    ranked = al.momentum_ranking(["AAA", "BBB", "CCC"], lookback=5, skip=1)
    assert [s for s, _ in ranked] == ["AAA", "BBB"]
    assert ranked[0][1] == pytest.approx(20 / 11 - 1)


@pytest.fixture
def momentum(broker, monkeypatch):
    monkeypatch.setattr(g, "load_risk_limits", _limits("momentum"))
    monkeypatch.setattr(al, "load_agent_config", lambda: {"candidate_sourcing": {"universe": ["A", "B", "C", "D"]}})
    monkeypatch.setattr(al, "momentum_ranking", lambda u, lookback, skip: [("A", .5), ("B", .4), ("C", .3), ("D", .2)])
    monkeypatch.setattr(al, "_veto", lambda s, cfg: (None, {"avg_daily_range_pct": 2.0, "history_bars": 300}))
    monkeypatch.setattr(al, "_et_month", lambda: "2026-12")
    broker.prices.update({"A": 100.0, "B": 100.0, "C": 100.0, "D": 100.0})
    return broker


def test_first_run_buys_the_top_picks_at_equal_weight(momentum):
    al.rebalance("pre_close")
    buys = {o[1]: o[2] for o in momentum.orders if o[0] == "BUY"}
    assert set(buys) == {"SPY", "A", "B"}
    assert buys["A"] == 99 and buys["B"] == 99  # 10% each (20% / 2), at the limit price
    rec = next(o[4] for o in momentum.orders if o[1] == "A")
    assert rec["avg_daily_range_pct"] == 2.0  # the entry-quality backstop sees the reading


def test_same_month_keeps_what_is_held_and_buys_nothing_new(momentum):
    al._save_state({"month": "2026-12", "picks": ["A", "B"]})
    momentum.positions = {"SPY": 133, "A": 100}  # B was stopped out mid-month
    momentum.cash = 100_000 - 133 * 600 - 100 * 100
    al.rebalance("pre_close")
    assert momentum.orders == []  # the empty slot waits for next month, as in the backtest


def test_new_month_drops_what_fell_out_and_fills_from_the_ranking(momentum, monkeypatch):
    al._save_state({"month": "2026-11", "picks": ["A", "D"]})
    momentum.positions = {"SPY": 133, "A": 100, "D": 100}
    momentum.cash = 100_000 - 133 * 600 - 200 * 100
    vetoed = {"B": ("B reports earnings on 2026-12-08", {})}
    monkeypatch.setattr(al, "_veto", lambda s, cfg: vetoed.get(s, (None, {})))
    al.rebalance("pre_close")
    assert [(o[0], o[1]) for o in momentum.orders] == [("SELL", "D"), ("BUY", "C")]  # A kept (rank 1 < 3)
    state = al._load_state()
    assert state["month"] == "2026-12" and state["picks"] == ["A", "C"]
    assert "earnings" in state["vetoes"]["B"]


def test_a_failed_ranking_sells_nothing(momentum, monkeypatch):
    def boom(*a):
        raise RuntimeError("bars unavailable")

    monkeypatch.setattr(al, "momentum_ranking", boom)
    momentum.positions = {"SPY": 133, "A": 100}
    momentum.cash = 100_000 - 133 * 600 - 100 * 100
    al.rebalance("pre_close")
    assert momentum.orders == []


def test_veto_uses_earnings_entry_quality_and_research(monkeypatch):
    import pandas as pd

    from trading_agent.data import alpaca_client as ac
    from trading_agent.data import market_data as md
    from trading_agent.research import perplexity_client as pc

    monkeypatch.setattr(g, "load_risk_limits", _limits("momentum"))
    monkeypatch.setattr(md, "get_earnings_dates", lambda t: ["2026-12-09"] if t == "EARN" else None)
    bars = [{"open": 100, "high": 101, "low": 99, "close": 100, "volume": 1e7}] * 260
    monkeypatch.setattr(ac, "get_recent_bars", lambda t, **k: bars)
    monkeypatch.setattr(al, "earnings_blackout_reason", lambda s, side: g.earnings_blackout_reason(s, side, on="2026-12-07"))
    monkeypatch.setattr(pc, "research_ticker", lambda t, cp: {"headline_summary": "downgrade lawsuit plunge miss"})

    reason, _ = al._veto("EARN", {})
    assert "earnings" in reason
    reason, fields = al._veto("OK", {"research_veto_sentiment_at_or_below": 0.25})
    assert "bearish" in reason and fields["research_sentiment"] == 0.0
    monkeypatch.setattr(pc, "research_ticker", lambda t, cp: {"headline_summary": "shares slump in quiet trade"})
    reason, fields = al._veto("OK", {"research_veto_sentiment_at_or_below": 0.25})
    assert reason is None  # a single bearish word is not enough to veto
    reason, fields = al._veto("OK", {"research_veto_sentiment_at_or_below": None})
    assert reason is None and fields["avg_daily_range_pct"] is not None


# --- the checkpoint around it --------------------------------------------------


def test_the_checkpoint_researches_nothing_new_and_leaves_funds_to_the_allocation(monkeypatch):
    monkeypatch.setattr(g, "load_risk_limits", _limits())
    monkeypatch.setattr(g, "allocation_mode", real_allocation_mode)
    monkeypatch.setattr(orch, "allocation_mode", real_allocation_mode)
    monkeypatch.setattr(orch, "daily_loss_reason", lambda: None)
    monkeypatch.setattr(orch, "_held_position_pnl_pct", lambda: {"SPY": 1.0, "MTUM": 2.0, "PG": -1.0})
    monkeypatch.setattr(orch, "get_market_return_pct", lambda s: 0.1)
    monkeypatch.setattr(orch, "load_watchlist", lambda: ["TSLA"])
    monkeypatch.setattr(orch, "get_market_movers", lambda: pytest.fail("no movers in etf mode"))
    scored = []
    monkeypatch.setattr(orch, "_score_tickers", lambda batch, *a, **k: (scored.append(batch) or [], []))
    monkeypatch.setattr(orch, "allocation_rebalance", lambda cp: [{"ticker": "SPY", "status": "submitted"}])
    monkeypatch.setattr(orch, "sync_stops", lambda: [])
    monkeypatch.setattr(orch, "notify_digest", lambda *a, **k: None)
    orch.run_checkpoint("pre_close")
    assert scored == [["PG"]]  # the old stock, for its stop-loss; not SPY, MTUM or the watchlist


def test_a_closed_market_skips_the_checkpoint(monkeypatch):
    monkeypatch.setattr(orch, "market_session_reason", lambda cp: "The market is closed today (2026-11-26)")
    monkeypatch.setattr(orch, "daily_loss_reason", lambda: pytest.fail("nothing runs on a holiday"))
    assert orch.run_checkpoint("midday") == []


def test_buys_are_waited_on_before_the_stops_are_placed(momentum, monkeypatch):
    waited = []
    monkeypatch.setattr(al, "_await_fill", lambda order: waited.append(order["id"]) or "filled")
    out = al.rebalance("pre_close")
    buys = [r for r in out if r.get("action") == "BUY" and r["status"] == "submitted"]
    assert len(buys) == 3 and len(waited) == 3  # SPY and both picks
    assert all(r["fill_status"] == "filled" for r in buys)


def test_a_lost_pick_record_falls_back_to_this_months_fills(momentum, monkeypatch):
    from trading_agent.data import alpaca_client as ac

    momentum.positions = {"SPY": 133, "A": 100, "B": 100}
    momentum.cash = 100_000 - 133 * 600 - 200 * 100
    monkeypatch.setattr(ac, "get_filled_orders", lambda since=None: [{"side": "buy", "symbol": "A"}])
    monkeypatch.setattr(al, "momentum_ranking", lambda *a: pytest.fail("no re-rank: the fills show it was done"))
    al.rebalance("pre_close")
    assert momentum.orders == []
    state = al._load_state()
    assert state["month"] == "2026-12" and state["inferred_from_fills"] and sorted(state["picks"]) == ["A", "B"]


def test_with_no_record_and_no_pick_bought_this_month_it_re_ranks(momentum, monkeypatch):
    from trading_agent.data import alpaca_client as ac

    momentum.positions = {"SPY": 133, "A": 100}
    momentum.cash = 100_000 - 133 * 600 - 100 * 100
    monkeypatch.setattr(ac, "get_filled_orders", lambda since=None: [{"side": "buy", "symbol": "SPY"}])
    al.rebalance("pre_close")
    assert ("BUY", "B") in [(o[0], o[1]) for o in momentum.orders]  # a new month's picks
