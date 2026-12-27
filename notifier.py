#!/usr/bin/env python3
"""Scheduled Telegram & SMTP telemetry reporting for Overleaf Monitor.

Zero third-party dependencies (stdlib urllib, smtplib, email, sqlite3, zoneinfo).
Can run as:
  1. Background scheduler inside `dashboard.py` (configured via `/notifications` UI)
  2. Standalone CLI / cron job:
       python3 notifier.py --db overleaf_presence.db --dry-run
       python3 notifier.py --db overleaf_presence.db --send-now
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import html
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "schedule": {
        "mode": "daily",          # "daily" | "interval"
        "time": "22:00",          # HH:MM
        "interval_hours": 24,     # 1..168
        "timezone": "Asia/Shanghai",
        "range": "24h",           # 1h | 6h | 24h | 7d | 30d | all
        "skip_if_idle": False,
    },
    "telegram": {
        "enabled": False,
        "bot_token": "",
        "chat_id": "",
        "api_base": "https://api.telegram.org",
    },
    "smtp": {
        "enabled": False,
        "host": "",
        "port": 465,
        "security": "ssl",        # "ssl" | "starttls" | "none"
        "username": "",
        "password": "",
        "from_addr": "",
        "to_addrs": "",
    },
}

VALID_RANGES = ("1h", "6h", "24h", "7d", "30d", "all")
VALID_SECURITIES = ("ssl", "starttls", "none")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


FALLBACK_TZ_OFFSETS = {
    "UTC": 0,
    "Asia/Shanghai": 8,
    "Asia/Hong_Kong": 8,
    "Asia/Taipei": 8,
    "Asia/Singapore": 8,
    "Asia/Tokyo": 9,
    "Asia/Seoul": 9,
    "Europe/London": 0,
    "America/New_York": -5,
    "America/Los_Angeles": -8,
}


def get_tz(tz_name: str | None) -> timezone | ZoneInfo:
    if tz_name:
        clean = tz_name.strip()
        try:
            return ZoneInfo(clean)
        except (ZoneInfoNotFoundError, ValueError):
            pass
        if clean in FALLBACK_TZ_OFFSETS:
            return timezone(timedelta(hours=FALLBACK_TZ_OFFSETS[clean]), name=clean)
        m = re.fullmatch(r"UTC([+-])(\d{1,2})(?::(\d{2}))?", clean, re.I)
        if m:
            sign = 1 if m[1] == "+" else -1
            return timezone(timedelta(hours=sign * int(m[2]), minutes=sign * int(m[3] or 0)), name=clean)
    return datetime.now().astimezone().tzinfo or timezone.utc


def _deep_copy_default() -> dict[str, Any]:
    return json.loads(json.dumps(DEFAULT_CONFIG))


def config_from_env() -> dict[str, Any]:
    cfg = _deep_copy_default()
    if os.environ.get("TG_BOT_TOKEN"):
        cfg["telegram"]["bot_token"] = os.environ["TG_BOT_TOKEN"].strip()
        cfg["telegram"]["enabled"] = True
    if os.environ.get("TG_CHAT_ID"):
        cfg["telegram"]["chat_id"] = os.environ["TG_CHAT_ID"].strip()
    if os.environ.get("TG_API_BASE"):
        cfg["telegram"]["api_base"] = os.environ["TG_API_BASE"].strip().rstrip("/")
    if os.environ.get("SMTP_HOST"):
        cfg["smtp"]["host"] = os.environ["SMTP_HOST"].strip()
        cfg["smtp"]["enabled"] = True
    if os.environ.get("SMTP_PORT", "").isdigit():
        cfg["smtp"]["port"] = int(os.environ["SMTP_PORT"])
    if os.environ.get("SMTP_SECURITY") in VALID_SECURITIES:
        cfg["smtp"]["security"] = os.environ["SMTP_SECURITY"]
    if os.environ.get("SMTP_USER"):
        cfg["smtp"]["username"] = os.environ["SMTP_USER"].strip()
    if os.environ.get("SMTP_PASS"):
        cfg["smtp"]["password"] = os.environ["SMTP_PASS"]
    if os.environ.get("SMTP_FROM"):
        cfg["smtp"]["from_addr"] = os.environ["SMTP_FROM"].strip()
    if os.environ.get("SMTP_TO"):
        cfg["smtp"]["to_addrs"] = os.environ["SMTP_TO"].strip()
    if os.environ.get("REPORT_TIMEZONE"):
        cfg["schedule"]["timezone"] = os.environ["REPORT_TIMEZONE"].strip()
    if os.environ.get("REPORT_RANGE") in VALID_RANGES:
        cfg["schedule"]["range"] = os.environ["REPORT_RANGE"]
    return cfg


def normalize_config(raw: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and merge incoming config, preserving stored secrets when left blank."""
    base = _deep_copy_default()
    if existing:
        for section in ("schedule", "telegram", "smtp"):
            if isinstance(existing.get(section), dict):
                base[section].update(existing[section])
        base["enabled"] = bool(existing.get("enabled", False))

    if "enabled" in raw:
        base["enabled"] = bool(raw["enabled"])

    sched = raw.get("schedule")
    if isinstance(sched, dict):
        mode = str(sched.get("mode", base["schedule"]["mode"]))
        if mode not in ("daily", "interval"):
            raise ValueError("汇报频率模式必须为 daily 或 interval")
        t_str = str(sched.get("time", base["schedule"]["time"])).strip()
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t_str):
            raise ValueError("每日汇报时间格式需为 HH:MM（例如 22:00）")
        try:
            interval_h = int(sched.get("interval_hours", base["schedule"]["interval_hours"]))
        except (TypeError, ValueError) as exc:
            raise ValueError("间隔小时数必须为整数") from exc
        if not 1 <= interval_h <= 168:
            raise ValueError("间隔小时数需在 1 到 168 之间")
        rng = str(sched.get("range", base["schedule"]["range"]))
        if rng not in VALID_RANGES:
            raise ValueError("统计时间范围无效")
        tz_name = str(sched.get("timezone", base["schedule"]["timezone"])).strip() or "Asia/Shanghai"
        if tz_name not in FALLBACK_TZ_OFFSETS and not re.fullmatch(r"UTC([+-]\d{1,2}(?::\d{2})?)?", tz_name, re.I):
            try:
                ZoneInfo(tz_name)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(f"无效时区：{tz_name}") from exc
        base["schedule"] = {
            "mode": mode,
            "time": t_str,
            "interval_hours": interval_h,
            "timezone": tz_name,
            "range": rng,
            "skip_if_idle": bool(sched.get("skip_if_idle", base["schedule"]["skip_if_idle"])),
        }

    tg = raw.get("telegram")
    if isinstance(tg, dict):
        token_in = str(tg.get("bot_token", "")).strip()
        if tg.get("clear_bot_token"):
            token = ""
        elif token_in:
            token = token_in
        else:
            token = base["telegram"]["bot_token"]
        api_base = str(tg.get("api_base", base["telegram"]["api_base"])).strip().rstrip("/")
        if not api_base:
            api_base = "https://api.telegram.org"
        if not api_base.startswith(("https://", "http://")):
            raise ValueError("Telegram API 地址必须以 https:// 或 http:// 开头")
        base["telegram"] = {
            "enabled": bool(tg.get("enabled", base["telegram"]["enabled"])),
            "bot_token": token,
            "chat_id": str(tg.get("chat_id", base["telegram"]["chat_id"])).strip(),
            "api_base": api_base,
        }

    smtp = raw.get("smtp")
    if isinstance(smtp, dict):
        pwd_in = str(smtp.get("password", ""))
        if smtp.get("clear_password"):
            pwd = ""
        elif pwd_in:
            pwd = pwd_in
        else:
            pwd = base["smtp"]["password"]
        try:
            port = int(smtp.get("port", base["smtp"]["port"]))
        except (TypeError, ValueError) as exc:
            raise ValueError("SMTP 端口必须为整数") from exc
        if not 1 <= port <= 65535:
            raise ValueError("SMTP 端口需在 1–65535 之间")
        sec = str(smtp.get("security", base["smtp"]["security"])).lower()
        if sec not in VALID_SECURITIES:
            raise ValueError("SMTP 加密方式必须为 ssl、starttls 或 none")
        base["smtp"] = {
            "enabled": bool(smtp.get("enabled", base["smtp"]["enabled"])),
            "host": str(smtp.get("host", base["smtp"]["host"])).strip(),
            "port": port,
            "security": sec,
            "username": str(smtp.get("username", base["smtp"]["username"])).strip(),
            "password": pwd,
            "from_addr": str(smtp.get("from_addr", base["smtp"]["from_addr"])).strip(),
            "to_addrs": str(smtp.get("to_addrs", base["smtp"]["to_addrs"])).strip(),
        }

    return base


def redact_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a copy safe to expose to the local browser UI (no plaintext secrets)."""
    safe = json.loads(json.dumps(cfg))
    tg_token = safe.get("telegram", {}).pop("bot_token", "")
    safe["telegram"]["has_bot_token"] = bool(tg_token)
    smtp_pwd = safe.get("smtp", {}).pop("password", "")
    safe["smtp"]["has_password"] = bool(smtp_pwd)
    return safe


def _atomic_write_json(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as f:
        tmp_path = Path(f.name)
        try:
            os.chmod(tmp_path, mode)
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)


def compute_next_run(schedule: dict[str, Any], now_utc: datetime | None = None, last_run_utc: datetime | None = None) -> datetime:
    now = now_utc or datetime.now(timezone.utc)
    tz = get_tz(schedule.get("timezone"))
    mode = schedule.get("mode", "daily")
    if mode == "interval":
        hours = max(1, int(schedule.get("interval_hours", 24)))
        anchor = last_run_utc or now
        nxt = anchor + timedelta(hours=hours)
        if nxt <= now:
            nxt = now + timedelta(hours=hours)
        return nxt.astimezone(timezone.utc)

    # Daily at HH:MM in configured timezone
    hh, mm = (int(x) for x in str(schedule.get("time", "22:00")).split(":", 1))
    local_now = now.astimezone(tz)
    candidate = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate <= local_now:
        candidate = candidate + timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def build_report(
    targets: list[tuple[str, Path]],
    range_key: str = "24h",
    tz_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Build structured + Telegram HTML + Email plain/HTML report across one or more SQLite DBs."""
    from dashboard import query_dashboard_data

    tz = get_tz(tz_name)
    now_local = datetime.now(timezone.utc).astimezone(tz)
    now_str = now_local.strftime("%Y-%m-%d %H:%M %Z")

    sections: list[dict[str, Any]] = []
    total_events = 0
    total_online = 0

    for label, db_path in targets:
        data = query_dashboard_data(db_path, range_key=range_key, limit=20)
        kpis = data.get("kpis") or {}
        meta = data.get("meta") or {}
        members = data.get("members") or []
        files = data.get("files") or []
        contrib = data.get("contributions") or {}
        authors = contrib.get("authors") or []

        ev_count = int(kpis.get("presence_events", 0)) + int(kpis.get("cursor_events", 0))
        online_now = int(kpis.get("online_members", 0))
        total_events += ev_count
        total_online += online_now

        active_members = [m for m in members if m.get("event_count", 0) > 0 or m.get("is_online")]
        active_members.sort(key=lambda m: (bool(m.get("is_online")), int(m.get("event_count", 0))), reverse=True)

        sections.append(
            {
                "name": label or (meta.get("project_url") or db_path.stem),
                "project_url": meta.get("project_url"),
                "state": meta.get("monitor_state", "unknown"),
                "online_members": online_now,
                "active_tabs": int(kpis.get("active_tabs", 0)),
                "events": ev_count,
                "presence_events": int(kpis.get("presence_events", 0)),
                "cursor_events": int(kpis.get("cursor_events", 0)),
                "top_file": kpis.get("top_file"),
                "active_members": active_members[:10],
                "files": files[:5],
                "authors": authors[:6],
            }
        )

    subject = f"[Overleaf Monitor] 协作定时汇报 ({range_key}) · 在线 {total_online} 人 · 活动 {total_events} 次"

    # --- Telegram HTML ---
    tg_lines: list[str] = [
        f"📡 <b>Overleaf Monitor 定时汇报</b>",
        f"🕒 {html.escape(now_str)} ｜ 统计窗口：<code>{html.escape(range_key)}</code>",
        f"📊 汇总：当前在线 <b>{total_online}</b> 人 · 活动事件 <b>{total_events}</b> 次",
        "",
    ]
    for sec in sections:
        tg_lines.append(f"📁 <b>{html.escape(sec['name'])}</b>")
        tg_lines.append(
            f"   状态：<code>{html.escape(sec['state'])}</code> ｜ 在线：<b>{sec['online_members']}</b> 人 ｜ 活动：<b>{sec['events']}</b> 次"
        )
        if sec["active_members"]:
            tg_lines.append("   👥 <b>成员动态</b>：")
            for m in sec["active_members"][:6]:
                dot = "🟢" if m.get("is_online") else "⚪"
                mname = html.escape(m.get("display_name") or m.get("email") or str(m.get("member_id", ""))[:8])
                loc = ""
                if m.get("last_file"):
                    ln = f":L{m['last_line']}" if m.get("last_line") is not None else ""
                    loc = f" · <code>{html.escape(m['last_file'])}{ln}</code>"
                tg_lines.append(
                    f"     {dot} {mname}（活跃 {m.get('active_minutes', 0)}m / {m.get('event_count', 0)} 次{loc}）"
                )
        else:
            tg_lines.append("   👥 本时段暂无成员活动")
        if sec["files"]:
            top_files = ", ".join(f"<code>{html.escape(f['file'])}</code>({f['count']})" for f in sec["files"][:3])
            tg_lines.append(f"   🔥 热点文件：{top_files}")
        if sec["authors"]:
            tg_lines.append("   🏆 <b>累计贡献 Top</b>：")
            for a in sec["authors"][:4]:
                aname = html.escape(a.get("author_name") or a.get("author_key") or "Unknown")
                tg_lines.append(
                    f"     • {aname}: <b>{a.get('contribution_pct', 0):.1f}%</b> "
                    f"(+{a.get('lines_added', 0)}/-{a.get('lines_deleted', 0)}, {a.get('commits', 0)} revs)"
                )
        tg_lines.append("")
    telegram_html = "\n".join(tg_lines).strip()

    # --- Plain Text Email ---
    txt_lines: list[str] = [
        "Overleaf Monitor 定时汇报",
        f"时间: {now_str} | 窗口: {range_key}",
        f"汇总: 当前在线 {total_online} 人 | 活动事件 {total_events} 次",
        "=" * 56,
    ]
    for sec in sections:
        txt_lines.append(f"\n项目: {sec['name']} ({sec['state']})")
        txt_lines.append(f"在线: {sec['online_members']} 人 | 活动: {sec['events']} 次 (Presence {sec['presence_events']} / Cursor {sec['cursor_events']})")
        if sec["active_members"]:
            txt_lines.append("成员动态:")
            for m in sec["active_members"][:8]:
                st = "在线" if m.get("is_online") else "离线"
                mname = m.get("display_name") or m.get("email") or str(m.get("member_id", ""))[:8]
                loc = f" @ {m['last_file']}" if m.get("last_file") else ""
                txt_lines.append(f"  - [{st}] {mname}: {m.get('active_minutes', 0)} 分钟, {m.get('event_count', 0)} 次{loc}")
        if sec["authors"]:
            txt_lines.append("累计贡献 Top:")
            for a in sec["authors"][:5]:
                txt_lines.append(
                    f"  - {a.get('author_name')}: {a.get('contribution_pct', 0):.1f}% "
                    f"(+{a.get('lines_added', 0)}/-{a.get('lines_deleted', 0)}, {a.get('commits', 0)} revs)"
                )
    text_body = "\n".join(txt_lines)

    # --- HTML Email ---
    cards_html: list[str] = []
    for sec in sections:
        m_rows = "".join(
            f"<tr>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;'>{'🟢 在线' if m.get('is_online') else '⚪ 离线'}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;font-weight:600;'>{html.escape(m.get('display_name') or m.get('email') or str(m.get('member_id', ''))[:8])}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;'>{m.get('active_minutes', 0)} 分钟 / {m.get('event_count', 0)} 次</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;font-family:monospace;color:#38bdf8;'>{html.escape(m.get('last_file') or '-')}</td>"
            f"</tr>"
            for m in sec["active_members"][:8]
        ) or "<tr><td colspan='4' style='padding:10px;color:#64748b;text-align:center;'>本时段暂无成员活动</td></tr>"

        a_rows = "".join(
            f"<tr>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;font-weight:600;'>{html.escape(a.get('author_name') or 'Unknown')}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;color:#38bdf8;font-weight:700;'>{a.get('contribution_pct', 0):.1f}%</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;font-family:monospace;'><span style='color:#34d399;'>+{a.get('lines_added', 0)}</span> / <span style='color:#fb7185;'>-{a.get('lines_deleted', 0)}</span></td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #1e293b;'>{a.get('commits', 0)} 次</td>"
            f"</tr>"
            for a in sec["authors"][:6]
        )
        contrib_block = (
            f"<h4 style='margin:14px 0 6px;color:#94a3b8;font-size:13px;'>累计贡献排行</h4>"
            f"<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
            f"<thead><tr style='background:#0f172a;color:#94a3b8;text-align:left;'>"
            f"<th style='padding:6px 10px;'>成员</th><th style='padding:6px 10px;'>占比</th><th style='padding:6px 10px;'>增删行</th><th style='padding:6px 10px;'>修订</th>"
            f"</tr></thead><tbody>{a_rows}</tbody></table>"
        ) if a_rows else ""

        cards_html.append(
            f"<div style='background:#121932;border:1px solid #26334d;border-radius:12px;padding:16px;margin-bottom:16px;'>"
            f"<h3 style='margin:0 0 6px;color:#f8fafc;font-size:16px;'>📁 {html.escape(sec['name'])}</h3>"
            f"<div style='color:#94a3b8;font-size:12.5px;margin-bottom:12px;'>"
            f"状态：<strong style='color:#34d399;'>{html.escape(sec['state'])}</strong> ｜ "
            f"当前在线：<strong>{sec['online_members']}</strong> 人 ｜ "
            f"窗口活动：<strong>{sec['events']}</strong> 次（Presence {sec['presence_events']} / Cursor {sec['cursor_events']}）"
            f"</div>"
            f"<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
            f"<thead><tr style='background:#0f172a;color:#94a3b8;text-align:left;'>"
            f"<th style='padding:6px 10px;'>状态</th><th style='padding:6px 10px;'>成员</th><th style='padding:6px 10px;'>活跃度</th><th style='padding:6px 10px;'>最近文件</th>"
            f"</tr></thead><tbody>{m_rows}</tbody></table>"
            f"{contrib_block}"
            f"</div>"
        )

    html_body = (
        "<!doctype html><html><body style='margin:0;padding:20px;background:#0b1020;color:#e2e8f0;"
        "font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,sans-serif;'>"
        "<div style='max-width:720px;margin:0 auto;'>"
        f"<h2 style='margin:0 0 6px;color:#38bdf8;'>Overleaf Monitor · 论文的监视者定时汇报</h2>"
        f"<p style='margin:0 0 18px;color:#94a3b8;font-size:13px;'>生成时间：{html.escape(now_str)} ｜ 统计窗口：{html.escape(range_key)} ｜ 在线 {total_online} 人 · 活动 {total_events} 次</p>"
        f"{''.join(cards_html)}"
        "<p style='color:#64748b;font-size:11.5px;margin-top:20px;'>由本地 Overleaf Monitor 自动发送。</p>"
        "</div></body></html>"
    )

    return {
        "generated_at": utc_now(),
        "range": range_key,
        "total_events": total_events,
        "total_online": total_online,
        "subject": subject,
        "telegram_html": telegram_html,
        "text_body": text_body,
        "html_body": html_body,
        "sections": sections,
    }


def _chunk_text(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in text.splitlines(keepends=True):
        if cur and cur_len + len(line) > limit:
            chunks.append("".join(cur).strip())
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += len(line)
    if cur:
        chunks.append("".join(cur).strip())
    return chunks


def send_telegram(tg_cfg: dict[str, Any], html_text: str, timeout: float = 15.0) -> tuple[bool, str]:
    token = str(tg_cfg.get("bot_token", "")).strip()
    chat_id = str(tg_cfg.get("chat_id", "")).strip()
    api_base = str(tg_cfg.get("api_base") or "https://api.telegram.org").strip().rstrip("/")
    if not token or not chat_id:
        return False, "请先填写 Telegram Bot Token 和 Chat ID"
    url = f"{api_base}/bot{token}/sendMessage"
    for chunk in _chunk_text(html_text):
        payload = json.dumps(
            {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not body.get("ok"):
                    return False, f"Telegram 返回错误：{body.get('description', 'unknown')}"
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:240]
            return False, f"Telegram HTTP {exc.code}: {err_body}"
        except Exception as exc:
            return False, f"Telegram 发送失败：{type(exc).__name__}: {exc}"
    return True, "Telegram 发送成功"


def send_smtp(
    smtp_cfg: dict[str, Any],
    subject: str,
    text_body: str,
    html_body: str,
    timeout: float = 15.0,
) -> tuple[bool, str]:
    host = str(smtp_cfg.get("host", "")).strip()
    port = int(smtp_cfg.get("port") or 465)
    security = str(smtp_cfg.get("security") or "ssl").lower()
    username = str(smtp_cfg.get("username", "")).strip()
    password = str(smtp_cfg.get("password", ""))
    from_addr = str(smtp_cfg.get("from_addr", "")).strip() or username
    raw_to = str(smtp_cfg.get("to_addrs", "")).strip()
    recipients = [addr.strip() for addr in re.split(r"[,;\n]+", raw_to) if addr.strip()]

    if not host or not from_addr or not recipients:
        return False, "请先填写 SMTP 服务器、发件人和收件人邮箱"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    ctx = ssl.create_default_context()
    try:
        if security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)
        with server:
            server.ehlo()
            if security == "starttls":
                server.starttls(context=ctx)
                server.ehlo()
            if username:
                server.login(username, password)
            server.send_message(msg, from_addr=from_addr, to_addrs=recipients)
        return True, f"SMTP 邮件已发送至 {len(recipients)} 个收件人"
    except Exception as exc:
        return False, f"SMTP 发送失败：{type(exc).__name__}: {exc}"


def deliver_report(cfg: dict[str, Any], report: dict[str, Any]) -> tuple[bool, list[str]]:
    """Send report via all enabled channels. Returns (overall_ok, messages)."""
    results: list[str] = []
    any_enabled = False
    all_ok = True

    if cfg.get("telegram", {}).get("enabled"):
        any_enabled = True
        ok, msg = send_telegram(cfg["telegram"], report["telegram_html"])
        results.append(msg)
        if not ok:
            all_ok = False

    if cfg.get("smtp", {}).get("enabled"):
        any_enabled = True
        ok, msg = send_smtp(cfg["smtp"], report["subject"], report["text_body"], report["html_body"])
        results.append(msg)
        if not ok:
            all_ok = False

    if not any_enabled:
        return False, ["未启用任何汇报渠道（请至少开启 Telegram 或 SMTP）"]
    return all_ok, results


class ReportScheduler:
    """Background thread scheduler + config manager for Telegram & SMTP reporting."""

    def __init__(
        self,
        config_path: Path,
        targets_provider: Callable[[], list[tuple[str, Path]]],
    ) -> None:
        self.config_path = config_path
        self.targets_provider = targets_provider
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.config: dict[str, Any] = self._load_config()
        self.last_run_at: str | None = None
        self.last_run_dt: datetime | None = None
        self.last_status: str = "尚未执行"
        self.next_run_dt: datetime | None = self._recompute_next()
        self._thread = threading.Thread(target=self._loop, name="report-scheduler", daemon=True)
        self._thread.start()

    def _load_config(self) -> dict[str, Any]:
        env_cfg = config_from_env()
        if self.config_path.exists():
            try:
                saved = json.loads(self.config_path.read_text(encoding="utf-8"))
                return normalize_config(saved, existing=env_cfg)
            except Exception:
                return env_cfg
        return env_cfg

    def _recompute_next(self) -> datetime | None:
        if not self.config.get("enabled"):
            return None
        if not (self.config["telegram"].get("enabled") or self.config["smtp"].get("enabled")):
            return None
        return compute_next_run(self.config["schedule"], last_run_utc=self.last_run_dt)

    def public_state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "config": redact_config(self.config),
                "status": {
                    "last_run_at": self.last_run_at,
                    "last_status": self.last_status,
                    "next_run_at": (
                        self.next_run_dt.isoformat().replace("+00:00", "Z")
                        if self.next_run_dt
                        else None
                    ),
                },
            }

    def update_config(self, raw: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            merged = normalize_config(raw, existing=self.config)
            _atomic_write_json(self.config_path, merged, mode=0o600)
            self.config = merged
            self.next_run_dt = self._recompute_next()
            return self.public_state()

    def send_now(self, cfg_override: dict[str, Any] | None = None, respect_idle: bool = False) -> tuple[bool, str]:
        with self.lock:
            cfg = normalize_config(cfg_override, existing=self.config) if cfg_override else json.loads(json.dumps(self.config))
        sched = cfg["schedule"]
        targets = self.targets_provider()
        report = build_report(targets, range_key=sched["range"], tz_name=sched["timezone"])
        if respect_idle and sched.get("skip_if_idle") and report["total_events"] == 0:
            msg = f"窗口 {sched['range']} 内无活动，已按设置跳过发送"
            with self.lock:
                self.last_run_dt = datetime.now(timezone.utc)
                self.last_run_at = self.last_run_dt.isoformat().replace("+00:00", "Z")
                self.last_status = msg
                self.next_run_dt = self._recompute_next()
            return True, msg

        ok, details = deliver_report(cfg, report)
        summary = "；".join(details)
        with self.lock:
            self.last_run_dt = datetime.now(timezone.utc)
            self.last_run_at = self.last_run_dt.isoformat().replace("+00:00", "Z")
            self.last_status = summary
            self.next_run_dt = self._recompute_next()
        return ok, summary

    def test_channel(self, channel: str, raw_cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
        with self.lock:
            cfg = normalize_config(raw_cfg, existing=self.config) if raw_cfg else json.loads(json.dumps(self.config))
        now_s = datetime.now(get_tz(cfg["schedule"].get("timezone"))).strftime("%Y-%m-%d %H:%M:%S %Z")
        if channel == "telegram":
            text = (
                "🔔 <b>Overleaf Monitor 测试消息</b>\n"
                f"时间：{html.escape(now_s)}\n"
                "Telegram 定时汇报通道连接正常！"
            )
            return send_telegram(cfg["telegram"], text)
        if channel == "smtp":
            subj = "[Overleaf Monitor] SMTP 邮件测试"
            txt = f"Overleaf Monitor SMTP 测试邮件\n时间：{now_s}\n如果收到此邮件，说明 SMTP 配置正确。"
            h = f"<p><strong>Overleaf Monitor SMTP 测试邮件</strong></p><p>时间：{html.escape(now_s)}</p><p>如果收到此邮件，说明 SMTP 配置正确。</p>"
            return send_smtp(cfg["smtp"], subj, txt, h)
        return False, "未知渠道"

    def preview(self, raw_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            cfg = normalize_config(raw_cfg, existing=self.config) if raw_cfg else json.loads(json.dumps(self.config))
        sched = cfg["schedule"]
        report = build_report(self.targets_provider(), range_key=sched["range"], tz_name=sched["timezone"])
        return {
            "subject": report["subject"],
            "telegram_html": report["telegram_html"],
            "text_body": report["text_body"],
            "total_events": report["total_events"],
            "total_online": report["total_online"],
        }

    def _loop(self) -> None:
        while not self.stop_event.wait(20.0):
            due = False
            with self.lock:
                if self.config.get("enabled") and self.next_run_dt is not None:
                    if datetime.now(timezone.utc) >= self.next_run_dt:
                        due = True
            if due:
                try:
                    self.send_now(respect_idle=True)
                except Exception as exc:
                    with self.lock:
                        self.last_run_dt = datetime.now(timezone.utc)
                        self.last_run_at = self.last_run_dt.isoformat().replace("+00:00", "Z")
                        self.last_status = f"执行异常：{type(exc).__name__}: {exc}"
                        self.next_run_dt = self._recompute_next()

    def stop(self) -> None:
        self.stop_event.set()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("overleaf_presence.db"), help="SQLite DB path")
    parser.add_argument("--project-name", default="", help="Optional display name for single-DB report")
    parser.add_argument("--config", type=Path, default=None, help="Path to notifications.json")
    parser.add_argument("--range", dest="range_key", default=None, choices=list(VALID_RANGES), help="Report range")
    parser.add_argument("--timezone", default=None, help="Timezone name (e.g. Asia/Shanghai)")
    parser.add_argument("--dry-run", action="store_true", help="Print report to stdout without sending")
    parser.add_argument("--send-now", action="store_true", help="Send report immediately via enabled channels")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    cfg = config_from_env()
    cfg_path = args.config or (args.db.parent / ".session" / "notifications.json")
    if cfg_path.exists():
        cfg = normalize_config(json.loads(cfg_path.read_text(encoding="utf-8")), existing=cfg)
    if args.range_key:
        cfg["schedule"]["range"] = args.range_key
    if args.timezone:
        cfg["schedule"]["timezone"] = args.timezone

    label = args.project_name or args.db.stem
    report = build_report([(label, args.db)], range_key=cfg["schedule"]["range"], tz_name=cfg["schedule"]["timezone"])

    if args.dry_run or not args.send_now:
        print(report["text_body"])
        if not args.dry_run:
            print("\n(Dry preview — pass --send-now to deliver via Telegram/SMTP)", file=sys.stderr)
        return

    ok, msgs = deliver_report(cfg, report)
    for m in msgs:
        print(m)
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
