"""Issuer-verified ETF exposures, screened option candidates, and futures suggestions."""

from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path

from market_providers import (
    INDEX_CODES,
    SSE_ETF_OPTIONS,
    TIMEZONES,
    fetch_future_quote,
    market_identity,
    option_sources,
    quote_stale,
)


WATCHLIST = Path(__file__).resolve().with_name("watchlist.json")
SPREAD_LIMIT = 0.20
MAX_MONEYNESS_DISTANCE = 0.08
MIN_OPEN_INTEREST = 50
MIN_VOLUME = 1
MAX_CANDIDATES = 5
DEFAULT_HIGH_IV = 0.60
INDEX_EXPOSURES = {
    "SPX.US": "SPY.US",
    "IXIC.US": "QQQ.US",
    "HSI.HK": "02800.HK",
    "HSTECH.HK": "03033.HK",
    "000300.SH": "510300.SH",
    "000016.SH": "510050.SH",
    "000905.SH": "510500.SH",
    "000688.SH": "588000.SH",
}
TIER_ORDER = {"micro": 0, "mini": 1, "standard": 2}


def load_watchlist(path: Path = WATCHLIST) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _screen_options(rows, option_type, reference, now, min_dte, max_dte, target_dte, high_iv_threshold, market='US'):
    candidates = []
    for row in rows:
        expiry, stamp = row["expiry"], row["timestamp"]
        bid, ask = _number(row["bid"]), _number(row["ask"])
        strike = _number(row["strike"])
        volume = _number(row["volume"])
        open_interest = _number(row["open_interest"])
        dte = (expiry - now.date()).days
        if not row["symbol"] or not min_dte <= dte <= max_dte:
            continue
        if bid is None or ask is None or bid <= 0 or ask < bid or strike is None or strike <= 0:
            continue
        if volume is None or volume < MIN_VOLUME or open_interest is None or open_interest < MIN_OPEN_INTEREST:
            continue
        delay = row.get("delay_minutes_min", 0)
        if not isinstance(stamp, datetime) or stamp != stamp or stamp.tzinfo is None:
            continue
        if quote_stale(market, stamp, now - timedelta(minutes=delay)):
            continue
        mid = (bid + ask) / 2
        relative_spread = (ask - bid) / mid
        money_distance = abs(strike - reference) / reference
        if relative_spread > SPREAD_LIMIT or money_distance > MAX_MONEYNESS_DISTANCE:
            continue
        iv = _number(row["implied_volatility"])
        if iv is not None and iv <= 0:
            iv = None
        contract_size = row.get("contract_size")
        if contract_size is None and market == "US":
            contract_size = 100
        contract_notional = (
            round(mid * float(contract_size), 2)
            if _number(contract_size) and _number(contract_size) > 0 else None
        )
        candidates.append((
            (abs(dte - target_dte), money_distance, relative_spread, -open_interest),
            {
                "symbol": row["symbol"], "type": option_type, "expiry": expiry.isoformat(),
                "dte": dte, "strike": strike, "bid": bid, "ask": ask, "mid": mid,
                "spread_pct": round(relative_spread * 100, 4), "volume": int(volume),
                "open_interest": int(open_interest), "source_time": stamp.isoformat(),
                "time_basis": row["time_basis"], "implied_volatility": iv,
                "high_iv": iv is not None and iv >= high_iv_threshold,
                **({"contract_notional": contract_notional} if contract_notional is not None else {}),
                **{key: row[key] for key in (
                    "source_url", "contract_id", "contract_size", "currency", "price_unit",
                    "bid_size", "ask_size", "delay_minutes_min", "open_interest_basis",
                ) if key in row},
            },
        ))
    return [item for _, item in sorted(candidates, key=lambda pair: pair[0])[:MAX_CANDIDATES]]


def _option_strategy_advice(canonical: str, direction: str, holding_days, options: dict, proxy_symbol: str | None) -> dict | None:
    if direction not in ("LONG", "SHORT"):
        return None
    right_label = "认购 (Call)" if direction == "LONG" else "认沽 (Put)"
    spread_label = "牛市看涨价差 (Bull Call Spread)" if direction == "LONG" else "熊市看跌价差 (Bear Put Spread)"
    items = options.get("items") or []
    dte_window = options.get("dte_window") or {}
    if items:
        top = items[0]
        high_iv = any(item.get("high_iv") for item in items)
        strategy = spread_label if high_iv else f"单腿买入平值/轻度虚值 {right_label}"
        cost_note = (
            f"首推合约单张参考权利金约 {top['contract_notional']:g} {top.get('currency') or ('USD' if canonical.endswith('.US') else '')}".strip()
            if top.get("contract_notional") is not None else ""
        )
        summary = (
            f"当前隐含波动率偏高，优先考虑 {spread_label} 抵消波动率回落 (IV Crush) 风险，或改用同基准多倍 ETF。"
            if high_iv else
            f"建议优先选择到期日在 {dte_window.get('minimum', 14)}–{dte_window.get('maximum', 30)} 天的 {right_label}（约持有期 2–3 倍以缓释 Theta 衰减），单笔权利金敞口建议控制在账户 2%–5% 内。"
        )
        return {
            "strategy": strategy,
            "mode": "vertical_spread" if high_iv else "long_single_leg",
            "preferred_symbol": top["symbol"],
            "estimated_max_loss_per_contract": top.get("contract_notional"),
            "summary": " ".join(part for part in (summary, cost_note) if part),
        }
    if proxy_symbol and proxy_symbol != canonical:
        return {
            "strategy": f"可通过代理 ETF ({proxy_symbol}) 查看 {right_label} 期权链",
            "mode": "proxy_etf_option",
            "proxy_symbol": proxy_symbol,
            "summary": f"{canonical} 为基准指数，可用流动性代理 {proxy_symbol} 重新研判以筛选真实期权盘口，或直接参考下方股指期货合约。",
        }
    return None


def _build_futures(
    canonical: str,
    reference_symbol: str,
    direction: str,
    holding_days,
    watchlist: dict,
    *,
    proxy: str | None = None,
    fetch_quotes: bool = False,
) -> dict:
    matched = [
        item for item in watchlist.get("futures", [])
        if canonical in item.get("matches", ()) or reference_symbol in item.get("matches", ())
    ]
    matched.sort(key=lambda row: (TIER_ORDER.get(row.get("tier", "standard"), 9), row["symbol"]))
    action_map = {
        "LONG": ("BUY_TO_OPEN", "做多开仓"),
        "SHORT": ("SELL_TO_OPEN", "做空开仓"),
        "WATCH": ("WATCH", "观望"),
    }
    action_code, action_label = action_map[direction]
    items = []
    for row in matched:
        entry = {
            **{k: v for k, v in row.items() if k != "matches"},
            "action": action_code,
            "action_label": action_label,
        }
        if fetch_quotes and direction in ("LONG", "SHORT") and row.get("quote_symbol"):
            quote = fetch_future_quote(row["quote_symbol"], proxy=proxy)
            if quote:
                entry["quote"] = quote
        items.append(entry)

    if not items:
        return {
            "status": "unavailable",
            "items": [],
            "strategy_advice": None,
            "note": "该标的暂无匹配的股指或宏观期货合约。",
        }

    if direction == "WATCH":
        return {
            "status": "watch_only",
            "items": items,
            "strategy_advice": None,
            "note": "当前为观望信号，仅列出关联期货品种供盘面跟踪。",
        }

    preferred = items[0]
    days = holding_days if isinstance(holding_days, int) and holding_days > 0 else 5
    horizon_note = (
        "短线脉冲周期优先采用微型/小型合约严设硬止损，避免滑点放大。"
        if days <= 3 else
        "多日波段持有须重点防范隔夜跳空、维持保证金追缴及主力合约移仓换月成本，建议控制实际杠杆在 2–3 倍以内。"
    )
    return {
        "status": "available",
        "items": items,
        "strategy_advice": {
            "action": action_code,
            "action_label": action_label,
            "preferred_symbol": preferred["symbol"],
            "preferred_label": preferred["label"],
            "summary": f"建议方向：{action_label}（优先参考低敞口合约 {preferred['symbol']} · {preferred['label']}，{preferred['multiplier']}）。{horizon_note}",
            "risk_notice": "期货为保证金杠杆合约，亏损可能超过初始保证金，请务必按标的技术止损位换算期货止损点位。",
        },
        "note": None,
    }


def tool_candidates(
    symbol: str,
    direction: str,
    reference_price: float,
    holding_days: int,
    *,
    proxy: str | None = None,
    fetch_futures_quotes: bool = False,
) -> dict:
    """Find defined daily exposures, screened options, and matched futures contracts."""
    canonical, market, _ = market_identity(symbol)
    direction = direction.strip().upper()
    sign = {"LONG": 1, "SHORT": -1, "WATCH": 0}.get(direction)
    if sign is None:
        raise ValueError("direction must be LONG, SHORT, or WATCH")
    watchlist = load_watchlist()
    reference_symbol = INDEX_EXPOSURES.get(canonical, canonical)
    etfs = [
        item for item in watchlist["etfs"]
        if item["underlying"] == reference_symbol and item["multiple"] * sign > 0
    ]
    futures = _build_futures(
        canonical, reference_symbol, direction, holding_days, watchlist,
        proxy=proxy, fetch_quotes=fetch_futures_quotes,
    )
    result = {"symbol": canonical, "direction": direction, "etfs": etfs, "futures": futures}
    catalog = [
        entry for entry in watchlist["derivatives_catalog"]
        if canonical in entry["matches"]
        or (market == "HK" and canonical not in INDEX_CODES and "HK_STOCKS" in entry["matches"])
    ]
    options = {
        "source": None, "status": "unavailable", "items": [], "error": None,
        "attempts": [], "catalog": catalog,
    }
    result["options"] = options
    if canonical in INDEX_CODES or (market == "CN" and canonical not in SSE_ETF_OPTIONS):
        options["error"] = "No verified option-chain provider for this benchmark or product"
        advice = _option_strategy_advice(canonical, direction, holding_days, options, reference_symbol)
        if advice:
            options["strategy_advice"] = advice
        return result
    if sign == 0:
        options["error"] = "Watch signals have no option side"
        return result
    reference_price = _number(reference_price)
    if reference_price is None or reference_price <= 0:
        raise ValueError("A positive underlying price is required")
    if type(holding_days) is not int or not 1 <= holding_days <= 30:
        raise ValueError("holding_days must be an integer from 1 to 30")

    now = datetime.now(TIMEZONES[market])
    min_dte = max(14, 2 * holding_days)
    max_dte = max(21, 3 * holding_days)
    target_dte = max(21, round(2.5 * holding_days))
    high_iv_threshold = _number(os.environ.get("RADAR_HIGH_IV_THRESHOLD"))
    if high_iv_threshold is None or high_iv_threshold <= 0:
        high_iv_threshold = DEFAULT_HIGH_IV
    options["high_iv_threshold"] = high_iv_threshold
    options["dte_window"] = {"minimum": min_dte, "maximum": max_dte, "target": target_dte, "unit": "calendar_days"}
    option_type = "CALL" if sign == 1 else "PUT"
    providers = option_sources(
        canonical, option_type, reference_price, now.date() + timedelta(days=min_dte),
        now.date() + timedelta(days=max_dte), now.date() + timedelta(days=target_dte), proxy,
    )
    for source, rows, error in providers:
        if error:
            options["attempts"].append({"source": source, "status": "unavailable", "error": error})
            continue
        options["source"] = source
        items = _screen_options(
            rows, option_type, reference_price, now, min_dte, max_dte, target_dte, high_iv_threshold, market,
        )
        options["attempts"].append({"source": source, "status": "available" if items else "no_match"})
        if items:
            options.update(status="available", items=items)
            if any(item["high_iv"] for item in items):
                options["alternatives_note"] = (
                    "绝对隐含波动率达到标记阈值。垂直价差可抵消部分净权利金，"
                    "同时限制收益上限。也可查看同基准的日目标 ETF。"
                )
            advice = _option_strategy_advice(canonical, direction, holding_days, options, reference_symbol)
            if advice:
                options["strategy_advice"] = advice
            return result
        options["status"] = "no_match"
    options["error"] = (
        "No contracts passed the DTE, spread, freshness and liquidity filters"
        if options["status"] == "no_match" else "No option-chain provider was available"
    )
    return result
