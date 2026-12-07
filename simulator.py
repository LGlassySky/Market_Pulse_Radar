"""Replay a validated signal against completed daily bars."""

from collections.abc import Sequence
from datetime import date
import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from market_history import Bar


MARK_OFFSETS = (1, 3, 5)


def _validate_plan(plan: dict) -> None:
    if plan.get("direction") not in ("LONG", "SHORT"):
        raise ValueError("Replay direction must be LONG, SHORT, or WATCH")
    for name in ("entry_wait_sessions", "holding_days"):
        if type(plan.get(name)) is not int or plan[name] < 1:
            raise ValueError(f"{name} must be a positive integer")
    for name in ("entry_low", "entry_high", "stop_loss", "take_profit", "reward_risk"):
        value = plan.get(name)
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be a finite positive number")

    low, high = plan["entry_low"], plan["entry_high"]
    stop, target = plan["stop_loss"], plan["take_profit"]
    if plan["direction"] == "LONG" and stop < low <= high < target:
        reward_risk = (target - high) / (high - stop)
    elif plan["direction"] == "SHORT" and target < low <= high < stop:
        reward_risk = (low - target) / (stop - low)
    else:
        raise ValueError("Entry zone, take profit, and stop loss are inconsistent")
    if reward_risk < 1.5 - 1e-9 or plan["reward_risk"] < 1.5:
        raise ValueError("Worst-fill reward/risk must be at least 1.5")
    if not math.isclose(reward_risk, plan["reward_risk"], abs_tol=0.0050001):
        raise ValueError("Recorded reward/risk differs from worst-fill reward/risk")


def _validate_days(days: Sequence[date], label: str) -> None:
    if any(type(day) is not date for day in days):
        raise ValueError(f"{label} must contain dates")
    if any(current <= previous for previous, current in zip(days, days[1:])):
        raise ValueError(f"{label} must be in strictly increasing order")


def _validate_bars(bars: Sequence["Bar"]) -> None:
    _validate_days([bar.day for bar in bars], "Bar dates")
    for bar in bars:
        prices = (bar.open, bar.high, bar.low, bar.close)
        if any(type(price) not in (int, float) or not math.isfinite(price) or price <= 0 for price in prices):
            raise ValueError(f"Invalid OHLC on {bar.day}")
        if not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
            raise ValueError(f"Inconsistent OHLC on {bar.day}")


def _enter(plan: dict, bar: "Bar") -> tuple[float | None, bool]:
    entry_low, entry_high = plan["entry_low"], plan["entry_high"]
    if entry_low <= bar.open <= entry_high:
        return bar.open, True
    lower = max(bar.low, entry_low)
    upper = min(bar.high, entry_high)
    if lower > upper:
        return None, False

    # Without a time-ordered tape, use the least favorable price available in the overlap.
    return (upper if plan["direction"] == "LONG" else lower), False


def _exit_in_bar(plan: dict, bar: "Bar", intraday_entry: bool) -> tuple[str | None, float | None]:
    stop, target = plan["stop_loss"], plan["take_profit"]

    if plan["direction"] == "LONG":
        open_at_stop, open_at_target = bar.open <= stop, bar.open >= target
        touched_stop, touched_target = bar.low <= stop, bar.high >= target
        closed_at_stop, closed_at_target = bar.close <= stop, bar.close >= target
    else:
        open_at_stop, open_at_target = bar.open >= stop, bar.open <= target
        touched_stop, touched_target = bar.high >= stop, bar.low <= target
        closed_at_stop, closed_at_target = bar.close >= stop, bar.close <= target

    if not intraday_entry:
        if open_at_stop:
            return "STOP_LOSS", bar.open
        if open_at_target:
            return "TAKE_PROFIT", bar.open

    if touched_stop and touched_target:
        return "INTRADAY_SEQUENCE_UNKNOWN", None
    if intraday_entry and (
        (touched_stop and not closed_at_stop) or (touched_target and not closed_at_target)
    ):
        return "INTRADAY_SEQUENCE_UNKNOWN", None
    if touched_stop:
        return "STOP_LOSS", stop
    if touched_target:
        return "TAKE_PROFIT", target
    return None, None


def _return_pct(direction: str, entry: float, exit_price: float) -> float:
    sign = 1 if direction == "LONG" else -1
    return round(sign * (exit_price - entry) / entry * 100, 8)


def replay_plan(
    plan: dict,
    bars: Sequence["Bar"],
    signal_day: date,
    *,
    sessions: Sequence[date] | None = None,
) -> dict:
    """Return a deterministic daily-bar simulation.

    The signal session is excluded. Entry is T+0; time exit happens at the
    close of T+holding_days. Explicit sessions represent elapsed, expected
    sessions through the replay cutoff. Without them, only observed bar dates
    are counted, so missing sessions cannot be detected.
    """
    result = {
        "status": "PENDING",
        "exit_reason": None,
        "entry_day": None,
        "entry_price": None,
        "exit_day": None,
        "exit_price": None,
        "return_pct": None,
        "missing_day": None,
        "missing_mark_days": {},
        "marks": {f"T+{offset}": None for offset in MARK_OFFSETS},
        "calendar_source": "supplied" if sessions is not None else "observed_bars",
    }
    if plan.get("direction") == "WATCH":
        result["status"] = "WATCH"
        return result

    if type(signal_day) is not date:
        raise ValueError("signal_day must be a date")
    _validate_plan(plan)
    _validate_bars(bars)
    if sessions is not None:
        _validate_days(sessions, "Session dates")
    else:
        sessions = [bar.day for bar in bars]

    replay_days = [day for day in sessions if day > signal_day]
    bars_by_day = {bar.day: bar for bar in bars}
    entry_index, entry = None, None

    for index, day in enumerate(replay_days):
        bar = bars_by_day.get(day)
        if bar is None:
            result.update(status="DATA_GAP", missing_day=day.isoformat())
            break

        intraday_entry = False
        if entry_index is None:
            entry, entered_at_open = _enter(plan, bar)
            if entry is None:
                if index + 1 == plan["entry_wait_sessions"]:
                    result.update(status="EXPIRED", exit_reason="ENTRY_WINDOW_EXPIRED")
                    break
                continue

            entry_index = index
            intraday_entry = not entered_at_open
            result.update(status="OPEN", entry_day=day.isoformat(), entry_price=entry)

        exit_reason, exit_price = _exit_in_bar(plan, bar, intraday_entry)
        if exit_reason == "INTRADAY_SEQUENCE_UNKNOWN":
            result.update(status="AMBIGUOUS", exit_reason=exit_reason, exit_day=day.isoformat())
            break

        if exit_reason is None and index - entry_index == plan["holding_days"]:
            exit_reason, exit_price = "TIME_EXIT", bar.close
        if exit_price is not None:
            result.update(
                status="SETTLED",
                exit_reason=exit_reason,
                exit_day=day.isoformat(),
                exit_price=exit_price,
                return_pct=_return_pct(plan["direction"], entry, exit_price),
            )
            break

    if entry_index is not None:
        for offset in MARK_OFFSETS:
            mark_index = entry_index + offset
            if mark_index >= len(replay_days):
                continue
            mark_day = replay_days[mark_index]
            bar = bars_by_day.get(mark_day)
            if bar is None:
                result["missing_mark_days"][f"T+{offset}"] = mark_day.isoformat()
                continue
            result["marks"][f"T+{offset}"] = {
                "day": bar.day.isoformat(),
                "close": bar.close,
                "return_pct": _return_pct(plan["direction"], entry, bar.close),
            }
    return result
