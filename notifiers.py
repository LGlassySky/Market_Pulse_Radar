"""Durable notification delivery for live simulation signals."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import make_msgid
import hmac
import os
import smtplib
import sqlite3
import ssl
from urllib.parse import urlsplit

import httpx


class RetryLater(Exception):
    def __init__(self, seconds):
        self.seconds = seconds


def valid_webhook_token(expected, supplied):
    return bool(expected) and hmac.compare_digest(expected.encode(), supplied.encode())


def _tools_summary(tools):
    if not isinstance(tools, dict):
        return ""
    lines = []
    etfs = tools.get("etfs") or []
    if etfs:
        etf_text = " / ".join(f'{row["symbol"]}({row["multiple"]}x)' for row in etfs[:2])
        lines.append(f"多倍 ETF 参考：{etf_text}")
    options = tools.get("options") or {}
    opt_items = options.get("items") or []
    opt_advice = options.get("strategy_advice") or {}
    if opt_items:
        top = opt_items[0]
        cost = f' · 单张约 {top["contract_notional"]:g}' if top.get("contract_notional") is not None else ""
        strat = f'（{opt_advice["strategy"]}）' if opt_advice.get("strategy") else ""
        lines.append(f'期权首选：{top["symbol"]} ({top["expiry"]}{cost}){strat}')
    elif opt_advice.get("strategy"):
        lines.append(f'期权提示：{opt_advice["strategy"]}')
    futures = tools.get("futures") or {}
    fut_items = futures.get("items") or []
    if futures.get("status") == "available" and fut_items:
        top = fut_items[0]
        quote = top.get("quote") or {}
        price_hint = f' · 现价 {quote["price"]}' if quote.get("price") is not None else ""
        lines.append(
            f'期货参考：{top.get("action_label", "")} {top["symbol"]} ({top["label"]}, {top["multiplier"]}{price_hint})'
        )
    return "\n".join(lines)


def _message(signal):
    plan = signal["plan"]
    title = f'雷达模拟信号 | {signal["symbol"]} {plan["direction"]}'
    description = (
        f'入场区间 {plan["entry_low"]}–{plan["entry_high"]}\n'
        f'止盈 {plan["take_profit"]} · 止损 {plan["stop_loss"]}\n'
        f'最不利入场盈亏比 {plan["reward_risk"]} · 持有 {plan["holding_days"]} 个交易日\n\n'
        f'{plan.get("reason", "")[:500]}'
    )
    tools_text = _tools_summary(signal.get("tools"))
    if tools_text:
        description += f"\n\n{tools_text}"
    if plan.get("evidence_url"):
        description += f'\n\n{plan["evidence_url"]}'
    return title, description


def _send_discord(title, description):
    endpoint = os.environ["RADAR_DISCORD_WEBHOOK"]
    parts = urlsplit(endpoint)
    if (
        parts.scheme != "https" or parts.hostname not in ("discord.com", "discordapp.com")
        or parts.username is not None or parts.port not in (None, 443)
        or not parts.path.startswith("/api/webhooks/")
    ):
        raise ValueError("Discord webhook endpoint is invalid.")
    proxy = os.getenv("RADAR_POLICY_PROXY") or os.getenv("RADAR_MARKET_PROXY") or None
    with httpx.Client(timeout=10, follow_redirects=False, proxy=proxy, trust_env=False) as client:
        response = client.post(endpoint, params={"wait": "true"}, json={
            "allowed_mentions": {"parse": []},
            "embeds": [{"title": title, "description": description,
                        "color": 2571177 if title.endswith("LONG") else 14444636}],
        })
    if response.status_code == 429:
        try:
            seconds = float(response.json().get("retry_after", 60))
        except (ValueError, TypeError, AttributeError):
            seconds = 60
        raise RetryLater(min(3600, max(1, seconds)))
    response.raise_for_status()


def _send_email(title, description):
    host = os.environ["RADAR_SMTP_HOST"]
    sender = os.environ["RADAR_SMTP_FROM"]
    receivers = [value.strip() for value in os.environ["RADAR_SMTP_TO"].split(",") if value.strip()]
    if not receivers:
        raise ValueError("No email recipients are configured.")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(receivers)
    message["Subject"] = title
    message["Message-ID"] = make_msgid()
    message.set_content(description)
    with smtplib.SMTP_SSL(
        host, int(os.getenv("RADAR_SMTP_PORT", "465")), timeout=10, context=ssl.create_default_context()
    ) as connection:
        if user := os.getenv("RADAR_SMTP_USER"):
            connection.login(user, os.environ["RADAR_SMTP_PASSWORD"])
        connection.send_message(message)


def notification_settings():
    return {
        "mode": os.getenv("RADAR_NOTIFY_MODE", "dry-run"),
        "discord_configured": bool(os.getenv("RADAR_DISCORD_WEBHOOK")),
        "email_configured": all(os.getenv(name) for name in
                                ("RADAR_SMTP_HOST", "RADAR_SMTP_FROM", "RADAR_SMTP_TO")),
    }


def dispatch_notifications(db, signals, now=None):
    """Use one delivery per signal/channel. Hold uncertain deliveries for investigation."""
    now = now or datetime.now(UTC)
    current_time = now.isoformat()
    settings = notification_settings()
    mode = settings["mode"]
    outcomes = []
    if mode not in ("live", "dry-run"):
        return outcomes
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db, timeout=15)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS notification_deliveries (
                signal_id INTEGER NOT NULL,
                channel TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                next_attempt_at TEXT,
                detail TEXT,
                PRIMARY KEY (signal_id, channel, mode)
            )
        """)
    for signal in signals:
        plan = signal["plan"]
        if (
            signal["origin"] != "live" or plan["direction"] not in ("LONG", "SHORT")
            or now - datetime.fromisoformat(signal["created_at"]) > timedelta(hours=24)
        ):
            continue
        channels = [("discord", _send_discord)]
        if plan["reward_risk"] >= 2:
            channels.append(("email", _send_email))
        for channel, deliver in channels:
            if mode == "live" and not settings[f"{channel}_configured"]:
                continue
            key = (signal["id"], channel, mode)
            with closing(sqlite3.connect(db, timeout=15)) as connection:
                with connection:
                    claimed = connection.execute("""
                        INSERT INTO notification_deliveries
                            (signal_id, channel, mode, status, updated_at) VALUES (?, ?, ?, 'sending', ?)
                        ON CONFLICT (signal_id, channel, mode) DO UPDATE SET
                            status='sending', updated_at=excluded.updated_at
                        WHERE status='retry' AND next_attempt_at <= excluded.updated_at
                    """, (*key, current_time)).rowcount
                if not claimed:
                    continue
                next_attempt = None
                detail = None
                status = "dry_run"
                if mode == "live":
                    try:
                        deliver(*_message(signal))
                        status = "sent"
                    except RetryLater as error:
                        status = "retry"
                        next_attempt = (now + timedelta(seconds=error.seconds)).isoformat()
                        detail = "Rate limited"
                    except httpx.HTTPStatusError as error:
                        status = "failed"
                        detail = f"HTTP {error.response.status_code}"
                    except (httpx.RequestError, OSError, smtplib.SMTPException) as error:
                        status = "uncertain"
                        detail = type(error).__name__
                    except (KeyError, ValueError):
                        status = "failed"
                        detail = "Invalid delivery configuration"
                with connection:
                    connection.execute("""
                        UPDATE notification_deliveries
                        SET status=?, updated_at=?, next_attempt_at=?, detail=?
                        WHERE signal_id=? AND channel=? AND mode=?
                    """, (status, current_time, next_attempt, detail, *key))
                outcomes.append({"signal_id": signal["id"], "channel": channel, "status": status,
                                 "error": detail})
    return outcomes
