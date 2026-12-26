"""Статистика пользователей: кто открывал бота и мини-апп.

Хранит только служебные данные Telegram (id, username, имя) и факт
активности по дням. Используется владельцем через кнопку «Статистика».
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DB_PATH = Path(os.getenv("DB_PATH", "fitbot.db"))
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_users (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT DEFAULT '',
    first_name TEXT DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_activity (
    day         TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    bot_visits  INTEGER NOT NULL DEFAULT 0,
    app_opens   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, user_id)
);
CREATE INDEX IF NOT EXISTS idx_daily_activity_day ON daily_activity(day);
"""

# Не пишем в базу на каждое сообщение: одного касания в день достаточно.
_SEEN: dict = {}


def _now() -> datetime:
    return datetime.now(TIMEZONE).replace(microsecond=0)


def _fmt(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def _open() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _touch_sync(user_id: int, username: str, first_name: str, kind: str) -> None:
    now = _now()
    day = now.strftime("%Y-%m-%d")
    conn = _open()
    try:
        conn.execute(
            """
            INSERT INTO bot_users (user_id, username, first_name, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_seen = excluded.last_seen
            """,
            (user_id, username or "", first_name or "", _fmt(now), _fmt(now)),
        )
        column = "app_opens" if kind == "app" else "bot_visits"
        conn.execute(
            f"""
            INSERT INTO daily_activity (day, user_id, bot_visits, app_opens)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(day, user_id) DO UPDATE SET
                {column} = MAX({column}, excluded.{column})
            """,
            (day, user_id, 1 if kind != "app" else 0, 1 if kind == "app" else 0),
        )
        conn.commit()
    finally:
        conn.close()


async def touch_bot(user_id: int, username: str = "", first_name: str = "") -> None:
    await _touch(user_id, username, first_name, "bot")


async def touch_app(user_id: int, username: str = "", first_name: str = "") -> None:
    await _touch(user_id, username, first_name, "app")


async def _touch(user_id: int, username: str, first_name: str, kind: str) -> None:
    if not user_id:
        return
    day = _now().strftime("%Y-%m-%d")
    key = (user_id, kind)
    if _SEEN.get(key) == day:
        return
    _SEEN[key] = day
    if len(_SEEN) > 5000:
        _SEEN.clear()
        _SEEN[key] = day
    try:
        await asyncio.to_thread(_touch_sync, user_id, username, first_name, kind)
    except Exception:  # noqa: BLE001 — статистика не должна ломать бота
        logger.exception("Не удалось записать статистику пользователя %s", user_id)


def _count(conn: sqlite3.Connection, sql: str, params=()) -> int:
    try:
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except sqlite3.Error:
        return 0


async def stats_text() -> str:
    return await asyncio.to_thread(_stats_text_sync)


def _stats_text_sync() -> str:
    now = _now()
    today = now.strftime("%Y-%m-%d")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    month_ago = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    conn = _open()
    try:
        total = _count(conn, "SELECT COUNT(*) FROM bot_users")
        # Старые профили и подписки появились до запуска аналитики — учитываем их,
        # иначе «всего в боте» показывает 0 при реальных пользователях.
        total = max(
            total,
            _count(conn, "SELECT COUNT(DISTINCT user_id) FROM profiles"),
            _count(conn, "SELECT COUNT(DISTINCT user_id) FROM subscriptions"),
        )
        bot_users = _count(conn, "SELECT COUNT(*) FROM bot_users b WHERE EXISTS (SELECT 1 FROM daily_activity d WHERE d.user_id=b.user_id AND d.bot_visits > 0)")
        new_today = _count(conn, "SELECT COUNT(*) FROM bot_users WHERE substr(first_seen,1,10)=?", (today,))
        new_week = _count(conn, "SELECT COUNT(*) FROM bot_users WHERE substr(first_seen,1,10)>=?", (week_ago,))
        new_month = _count(conn, "SELECT COUNT(*) FROM bot_users WHERE substr(first_seen,1,10)>=?", (month_ago,))
        active_today = _count(conn, "SELECT COUNT(*) FROM daily_activity WHERE day=? AND (bot_visits>0 OR app_opens>0)", (today,))
        active_week = _count(conn, "SELECT COUNT(DISTINCT user_id) FROM daily_activity WHERE day>=? AND (bot_visits>0 OR app_opens>0)", (week_ago,))
        active_month = _count(conn, "SELECT COUNT(DISTINCT user_id) FROM daily_activity WHERE day>=? AND (bot_visits>0 OR app_opens>0)", (month_ago,))
        app_today = _count(conn, "SELECT COUNT(*) FROM daily_activity WHERE day=? AND app_opens>0", (today,))
        app_week = _count(conn, "SELECT COUNT(DISTINCT user_id) FROM daily_activity WHERE day>=? AND app_opens>0", (week_ago,))
        app_month = _count(conn, "SELECT COUNT(DISTINCT user_id) FROM daily_activity WHERE day>=? AND app_opens>0", (month_ago,))

        profiles = _count(conn, "SELECT COUNT(*) FROM profiles")
        workouts = _count(conn, "SELECT COUNT(*) FROM workouts")
        workout_users = _count(conn, "SELECT COUNT(DISTINCT user_id) FROM workouts")
        meals = _count(conn, "SELECT COUNT(*) FROM meals")
        meal_users = _count(conn, "SELECT COUNT(DISTINCT user_id) FROM meals")
        weights = _count(conn, "SELECT COUNT(*) FROM weight_log")
        weight_users = _count(conn, "SELECT COUNT(DISTINCT user_id) FROM weight_log")
        subs_total = _count(conn, "SELECT COUNT(*) FROM subscriptions")
        paid_active = _count(conn, "SELECT COUNT(*) FROM subscriptions WHERE paid_until IS NOT NULL AND paid_until > ?", (now_iso,))
        trial_active = _count(conn, "SELECT COUNT(*) FROM subscriptions WHERE paid_until IS NULL AND trial_ends_at IS NOT NULL AND trial_ends_at > ?", (now_iso,))
        payments = _count(conn, "SELECT COUNT(*) FROM payments")
        payments_sum = _count(conn, "SELECT COALESCE(SUM(amount),0) FROM payments")

        days = []
        for index in range(6, -1, -1):
            day = (now - timedelta(days=index)).strftime("%Y-%m-%d")
            row = conn.execute(
                "SELECT COUNT(DISTINCT user_id), COALESCE(SUM(app_opens),0) FROM daily_activity WHERE day=? AND (bot_visits>0 OR app_opens>0)",
                (day,),
            ).fetchone()
            days.append((day[8:10] + "." + day[5:7], int(row[0] or 0), int(row[1] or 0)))

        recent = conn.execute(
            "SELECT user_id, username, first_name, last_seen FROM bot_users ORDER BY last_seen DESC LIMIT 10"
        ).fetchall()
    finally:
        conn.close()

    lines = [
        "📊 <b>Статистика пользователей</b>",
        "",
        f"👥 Всего в боте: <b>{total}</b> (открывали бота: {bot_users})",
        f"🆕 Новые: сегодня <b>{new_today}</b> · 7 дней {new_week} · 30 дней {new_month}",
        f"🔥 Активные: сегодня <b>{active_today}</b> · 7 дней {active_week} · 30 дней {active_month}",
        f"📱 Мини-апп: сегодня <b>{app_today}</b> · 7 дней {app_week} · 30 дней {app_month}",
        "",
        "<b>Пользуются функциями</b>",
        f"📋 Анкеты: {profiles}",
        f"🏋️ Тренировки: {workouts} (пользователей {workout_users})",
        f"🍽 Приёмы пищи: {meals} (пользователей {meal_users})",
        f"⚖️ Взвешивания: {weights} (пользователей {weight_users})",
        "",
        "<b>Подписки</b>",
        f"Активных платных: {paid_active} · пробных: {trial_active} · всего записей: {subs_total}",
        f"Платежей: {payments} на сумму {payments_sum} ⭐",
        "",
        "<b>Активность за 7 дней</b>",
    ]
    for label, active, apps in days:
        lines.append(f"{label}: 👤 {active} · 📱 {apps}")
    if recent:
        lines.extend(["", "<b>Последние пользователи</b>"])
        for row in recent:
            who = f"@{row['username']}" if row["username"] else (row["first_name"] or "—")
            who = html.escape(who)
            lines.append(f"• {who} · <code>{row['user_id']}</code> · {row['last_seen'][:16].replace('T', ' ')}")
    return "\n".join(lines)
