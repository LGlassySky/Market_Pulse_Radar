from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from simulator import replay_plan


SIGNAL_DAY = date(2026, 6, 1)
LONG = {
    "direction": "LONG",
    "entry_low": 99,
    "entry_high": 101,
    "stop_loss": 95,
    "take_profit": 113,
    "reward_risk": 2.0,
    "holding_days": 2,
    "entry_wait_sessions": 2,
}
SHORT = {
    **LONG,
    "direction": "SHORT",
    "stop_loss": 105,
    "take_profit": 87,
}


def bar(offset, open=100, high=102, low=99, close=101):
    return SimpleNamespace(
        day=SIGNAL_DAY + timedelta(days=offset), open=open, high=high, low=low, close=close, volume=100
    )


def test_signal_session_excluded_and_time_exit_follows_trading_sessions():
    history = [
        bar(-1, high=125, low=70),
        bar(0, high=125, low=70),
        bar(1),
        bar(3, close=102),
        bar(4, high=104, close=104),
        bar(7, high=105, close=105),
    ]
    sessions = [item.day for item in history]

    result = replay_plan(LONG, history, SIGNAL_DAY, sessions=sessions)

    assert result["status"] == "SETTLED"
    assert result["exit_reason"] == "TIME_EXIT"
    assert result["entry_day"] == "2026-06-02"
    assert result["exit_day"] == "2026-06-05"
    assert result["return_pct"] == 4.0
    assert result["marks"] == {
        "T+1": {"day": "2026-06-04", "close": 102, "return_pct": 2.0},
        "T+3": {"day": "2026-06-08", "close": 105, "return_pct": 5.0},
        "T+5": None,
    }


@pytest.mark.parametrize(
    ("plan", "opening", "maximum", "minimum", "close", "expected", "reason"),
    [
        (LONG, 94, 116, 93, 110, 94, "STOP_LOSS"),
        (LONG, 115, 117, 92, 100, 115, "TAKE_PROFIT"),
        (SHORT, 107, 109, 85, 101, 107, "STOP_LOSS"),
        (SHORT, 84, 110, 83, 101, 84, "TAKE_PROFIT"),
        (LONG, 101, 115, 99, 110, 113, "TAKE_PROFIT"),
        (SHORT, 100, 104, 84, 94, 87, "TAKE_PROFIT"),
        (LONG, 101, 111, 94, 100, 95, "STOP_LOSS"),
        (SHORT, 100, 106, 92, 102, 105, "STOP_LOSS"),
    ],
)
def test_exit_at_open_for_gaps_or_threshold_for_intraday_hits(
    plan, opening, maximum, minimum, close, expected, reason
):
    result = replay_plan(plan, [bar(1), bar(2, opening, maximum, minimum, close)], SIGNAL_DAY)

    assert result["status"] == "SETTLED"
    assert result["exit_price"] == expected
    assert result["exit_reason"] == reason


@pytest.mark.parametrize(
    "bars",
    [
        [bar(1, high=114, low=94)],
        [bar(1, open=104, high=114, low=100, close=109)],
        [bar(1, open=94, high=100, low=92, close=99)],
        [bar(1), bar(2, high=114, low=94)],
    ],
)
def test_daily_bar_with_unresolved_sequence_is_ambiguous(bars):
    result = replay_plan(LONG, bars, SIGNAL_DAY)

    assert result["status"] == "AMBIGUOUS"
    assert result["exit_reason"] == "INTRADAY_SEQUENCE_UNKNOWN"
    assert result["exit_price"] is None
    assert result["return_pct"] is None


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (LONG, 101),
        (SHORT, 100),
    ],
)
def test_intraday_entry_uses_worst_price_in_traded_overlap(plan, expected):
    result = replay_plan(plan, [bar(1, 103, 104, 100, 102)], SIGNAL_DAY)

    assert result["status"] == "OPEN"
    assert result["entry_price"] == expected


def test_entry_window_expiry_and_partial_histories():
    missed = [bar(offset, 105, 107, 103, 104) for offset in (1, 2, 4)]

    pending = replay_plan(LONG, missed[:1], SIGNAL_DAY)
    expired = replay_plan(LONG, [*missed[:2], bar(4)], SIGNAL_DAY)

    assert pending["status"] == "PENDING"
    assert expired["status"] == "EXPIRED"
    assert expired["entry_price"] is None
    assert replay_plan(LONG, [], SIGNAL_DAY, sessions=[])["status"] == "PENDING"
    assert replay_plan({"direction": "WATCH"}, [], SIGNAL_DAY)["status"] == "WATCH"


def test_explicit_gap_blocks_following_hits_and_unobserved_time_exit():
    sessions = [SIGNAL_DAY + timedelta(days=offset) for offset in (1, 2, 3)]
    history = [bar(1), bar(3, high=114)]
    result = replay_plan(LONG, history, SIGNAL_DAY, sessions=sessions)

    assert result["status"] == "DATA_GAP"
    assert result["missing_day"] == "2026-06-03"
    assert result["entry_day"] == "2026-06-02"
    assert result["exit_day"] is None
    assert result["marks"]["T+1"] is None
    assert result["missing_mark_days"] == {"T+1": "2026-06-03"}


def test_missing_later_mark_does_not_invalidate_settlement():
    sessions = [SIGNAL_DAY + timedelta(days=offset) for offset in range(1, 7)]
    history = [bar(1, high=114), bar(3), bar(4), bar(5), bar(6)]
    result = replay_plan(LONG, history, SIGNAL_DAY, sessions=sessions)

    assert result["status"] == "SETTLED"
    assert result["exit_reason"] == "TAKE_PROFIT"
    assert result["marks"]["T+1"] is None
    assert result["missing_mark_days"] == {"T+1": "2026-06-03"}
    assert result["marks"]["T+3"]["day"] == "2026-06-05"


@pytest.mark.parametrize(
    ("history", "sessions"),
    [
        ([bar(1), bar(1)], None),
        ([bar(2), bar(1)], None),
        ([bar(1, high=99)], None),
        ([bar(1, close=float("nan"))], None),
        ([bar(1)], [bar(2).day, bar(1).day]),
    ],
)
def test_malformed_bars_or_dates_rejected(history, sessions):
    with pytest.raises(ValueError):
        replay_plan(LONG, history, SIGNAL_DAY, sessions=sessions)


@pytest.mark.parametrize(
    "overrides",
    [
        {"entry_high": 94},
        {"stop_loss": 102},
        {"take_profit": 109},
        {"reward_risk": 2.5},
        {"entry_wait_sessions": 0},
        {"holding_days": 0},
    ],
)
def test_invalid_plan_rejected(overrides):
    with pytest.raises(ValueError):
        replay_plan({**LONG, **overrides}, [], SIGNAL_DAY)


@pytest.mark.parametrize(
    ("plan", "exit_bar", "exit_reason", "exit_price"),
    [
        (LONG, bar(1, 104, 116, 100, 115), "TAKE_PROFIT", 113),
        (LONG, bar(1, 104, 108, 93, 94), "STOP_LOSS", 95),
        (SHORT, bar(1, 97, 100, 85, 86), "TAKE_PROFIT", 87),
        (SHORT, bar(1, 97, 107, 94, 106), "STOP_LOSS", 105),
    ],
)
def test_only_one_exit_threshold_beyond_close_proves_exit_after_entry(
    plan, exit_bar, exit_reason, exit_price
):
    result = replay_plan(plan, [exit_bar], SIGNAL_DAY)

    assert result["status"] == "SETTLED"
    assert result["exit_reason"] == exit_reason
    assert result["exit_price"] == exit_price
