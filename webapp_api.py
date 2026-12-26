"""Мини-апп: aiohttp-сервер с API и статикой.

Аутентификация — по подписи initData от Telegram (HMAC-SHA256 с токеном бота).
Данные берутся из тех же модулей, что и бот: profiles, planner, calories, diary.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs

import dataclasses
import os
from collections import defaultdict, deque
from datetime import datetime
from zoneinfo import ZoneInfo

from aiohttp import ClientSession, web

import calories
import diary
import exercises
import nutrition
import planner
import profiles
import progress
import analytics
import subscriptions as subs
from config import Settings

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
WEBAPP_DIR = BASE_DIR / "webapp"
MAX_AUTH_AGE = 24 * 60 * 60  # initData живёт сутки

# Ограничение частоты: (сколько запросов, за сколько секунд)
RATE_WRITE = (30, 60)
RATE_READ = (90, 60)
_RATE_BUCKETS: dict = defaultdict(deque)
RATE_CLEANUP_EVERY = 500
_rate_calls = 0


def _rate_key(request: web.Request, kind: str):
    user = request.get("tg_user") or {}
    return (int(user.get("id", 0)) or request.remote, kind)


def _check_rate(request: web.Request, kind: str) -> bool:
    global _rate_calls
    limit, window = RATE_WRITE if kind == "write" else RATE_READ
    key = _rate_key(request, kind)
    now = time.monotonic()
    bucket = _RATE_BUCKETS[key]

    while bucket and now - bucket[0] > window:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)

    _rate_calls += 1
    if _rate_calls % RATE_CLEANUP_EVERY == 0:
        for stale in [k for k, v in _RATE_BUCKETS.items() if not v]:
            _RATE_BUCKETS.pop(stale, None)
    return True


@web.middleware
async def safe_errors(request: web.Request, handler):
    """Битый JSON от клиента — это 400, а не внутренняя ошибка 500."""
    try:
        return await handler(request)
    except json.JSONDecodeError:
        return web.json_response({"error": "bad json"}, status=400)


@web.middleware
async def no_cache(request: web.Request, handler):
    """Статика мини-аппа не кешируется: иначе Telegram держит старый JS."""
    response = await handler(request)
    if request.path.startswith(("/static/", "/media/")) or request.path == "/":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@web.middleware
async def rate_limit(request: web.Request, handler):
    """Простой лимит в памяти: 30 записей и 90 чтений в минуту на пользователя."""
    if request.path.startswith(("/static/", "/media/")) or request.path == "/":
        return await handler(request)

    kind = "write" if request.method in ("POST", "PUT", "PATCH", "DELETE") else "read"
    if not _check_rate(request, kind):
        return web.json_response(
            {"error": "too many requests"},
            status=429,
            headers={"Retry-After": "30"},
        )
    return await handler(request)


def validate_init_data(init_data: str, bot_token: str) -> Optional[dict]:
    """Проверяет подпись initData и возвращает пользователя Telegram."""
    if not init_data:
        return None
    try:
        parsed = parse_qs(init_data, keep_blank_values=True)
    except ValueError:
        return None

    received_hash = (parsed.pop("hash", [None])[0] or "").strip()
    if not received_hash:
        return None

    check_string = "\n".join(f"{key}={values[0]}" for key, values in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        logger.warning("initData с неверной подписью")
        return None

    try:
        auth_date = int(parsed.get("auth_date", ["0"])[0])
    except ValueError:
        return None
    if time.time() - auth_date > MAX_AUTH_AGE:
        logger.warning("initData просрочен")
        return None

    raw_user = parsed.get("user", ["{}"])[0]
    try:
        user = json.loads(raw_user)
    except json.JSONDecodeError:
        return None
    if not isinstance(user, dict) or "id" not in user:
        return None
    return user


def _user_id(request: web.Request) -> Optional[int]:
    user = request.get("tg_user")
    return int(user["id"]) if user else None


@web.middleware
async def telegram_auth(request: web.Request, handler):
    """Пропускает только запросы с валидной подписью initData."""
    if request.path.startswith(("/static/", "/media/")) or request.path in ("/", "/api/health"):
        return await handler(request)

    token = request.app["bot_token"]
    init_data = request.headers.get("X-Init-Data", "")
    user = validate_init_data(init_data, token)
    if user is None:
        return web.json_response({"error": "unauthorized"}, status=401)
    request["tg_user"] = user
    return await handler(request)


def _adjusted_sets(slot, deload: bool, pain: set) -> int:
    """Подходы с учётом разгрузки и болевых групп."""
    sets = slot.sets
    if deload:
        sets = max(2, sets // 2)
    if slot.exercise.group in pain:
        sets = max(2, sets - 1)
    return sets


def _is_owner(request: web.Request, user_id: int) -> bool:
    return bool(user_id) and int(user_id) in set(request.app.get("owner_ids") or [])


async def _has_access(request: web.Request, user_id: int) -> bool:
    """Подписка или владелец бота: админу мини-апп доступен целиком."""
    if _is_owner(request, user_id):
        return True
    return await subs.has_access(user_id)


async def api_overview(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    try:
        tg_user = request.get("tg_user") or {}
        await analytics.touch_app(user_id, tg_user.get("username", ""), tg_user.get("first_name", ""))
    except Exception:  # noqa: BLE001
        logger.debug("Не удалось записать открытие мини-аппа")

    try:
        period = int(request.query.get("period", "30"))
    except ValueError:
        period = 30
    period = max(7, min(180, period))

    profile = await profiles.get(user_id)
    status = await subs.get_status(user_id)
    owner = _is_owner(request, user_id)
    access = status.active or owner
    rows = await diary.items(user_id) if access else []
    diary_history = await diary.history(user_id, period) if access else []

    payload = {
        "access": access,
        "owner": owner,
        "subscription": {
            "kind": "owner" if owner else status.kind,
            "active": access,
            "days_left": 0 if owner else status.days_left,
            "trial_used": status.trial_used,
            "paid_until": status.paid_until.isoformat() if status.paid_until else None,
        },
        "profile": None,
        "plan": None,
        "calories": None,
        "diary": {"totals": diary.totals(rows), "items": rows[-20:]} if access else None,
        "diary_history": diary_history,
        "foods": sorted(food.name for food in diary.FOODS),
        "build": _build_stamp(),
        "progress": None,
        "profile_raw": None,
        "options": {
            "goals": profiles.GOALS,
            "experience": profiles.EXPERIENCE,
            "equipment": profiles.EQUIPMENT,
            "activity": profiles.ACTIVITY,
            "limitations": profiles.LIMITATIONS,
            "days": list(profiles.DAYS_OPTIONS),
            "minutes": list(profiles.MINUTES_OPTIONS),
        },
    }

    if profile is not None:
        payload["profile_raw"] = {
            "height": profile.height, "weight": profile.weight,
            "experience": profile.experience, "days": profile.days,
            "minutes": profile.minutes, "goal": profile.goal,
            "equipment": profile.equipment, "activity": profile.activity,
            "sex": profile.sex, "age": profile.age,
            "limitations": sorted(profile.limits),
            "diet": profile.diet or "none",
            "exclude": [tag for tag in (profile.exclude or "").split(",") if tag],
            "weight_reminder": bool(profile.weight_reminder),
            "created_at": (profile.created_at or "")[:10],
        }
        payload["reminders"] = {"days": profile.weekdays, "time": profile.workout_time}
        payload["weight_reminder"] = bool(profile.weight_reminder)
        payload["profile"] = {
            "height": profile.height,
            "weight": profile.weight,
            "experience": profile.experience_title,
            "days": profile.days,
            "minutes": profile.minutes,
            "goal": profile.goal_title,
            "equipment": profile.equipment_title,
            "activity": profile.activity_title,
            "limitations": profile.limitations_title,
        }
        # План — платная функция
        if access:
            plan = planner.build(profile)
            week = await progress.week_state(user_id, len(plan.days))
            breakdown = await progress.breakdown(user_id)
            pain = {group for group, reasons in breakdown.items() if reasons.get("pain")}
            feels = await progress.feelings(user_id, week["week"])
            weights = {}
            for day_index, day in enumerate(plan.days):
                allow = (
                    not week["deload"]
                    and not week["after_deload"]
                    and day_index not in week.get("partial", [])
                )
                feel = feels.get(day_index)
                for slot in day.slots:
                    slug = slot.exercise.slug
                    if slug in weights:
                        continue
                    sets = await progress.last_sets(user_id, slug)
                    if not sets:
                        start = planner.start_weight(profile.weight, slot.exercise)
                        if start > 0:
                            label = "≈ " + planner.format_weight(start, slot.exercise.equipment)
                            weights[slug] = {"label": label, "reps": None, "value": start}
                        continue
                    allow_group = allow and not breakdown.get(slot.exercise.group, {}).get("pain")
                    top = progress._top_reps(profile.goal)
                    best = max(int(x["reps"]) for x in sets)
                    last_weight = float(sets[-1]["weight"])
                    rule_sets = sets
                    if feel == "easy":
                        rule_sets = [{"weight": last_weight, "reps": top}]
                    elif feel == "normal":
                        rule_sets = [{"weight": last_weight, "reps": min(top, best + 1)}]
                    elif feel == "hard":
                        allow_group = False
                    sessions = await progress.load_streak(
                        user_id, slot.exercise.slug, last_weight,
                        top if last_weight > 0 else best,
                    )
                    if feel == "easy":
                        sessions = max(sessions, progress.PROGRESSION_SESSIONS)
                    step = progress.next_plan(
                        profile.goal, slot.exercise.equipment, rule_sets,
                        allow_increase=allow_group, sessions=sessions,
                    )
                    weights[slug] = {
                        "label": planner.format_weight(step["weight"], slot.exercise.equipment),
                        "reps": None if step["bodyweight"] else step["reps"],
                        "value": step["weight"],
                    }

            payload["week"] = {
                "number": week["week"],
                "done": week["done"],
                "planned": week["planned"],
                "deload": week["deload"],
                "after_deload": week["after_deload"],
                "partial": week["partial"],
                "reasons": week["reasons"],
            }
            if 0 <= profile.day_cursor < len(plan.days):
                payload["next_day"] = profile.day_cursor
            else:
                payload["next_day"] = await progress.next_day_index(user_id, len(plan.days))
            payload["plan"] = {
                "note": plan.note,
                "deload": week["deload"],
                "days": [
                    {
                        "title": day.title,
                        "slots": [
                            {"slug": s.exercise.slug, "name": s.exercise.name_ru,
                             "sets": _adjusted_sets(s, week["deload"], pain),
                             "reps": (weights.get(s.exercise.slug) or {}).get("reps") or s.reps,
                             "timed": s.exercise.timed,
                             "unit": s.exercise.unit,
                             "scheme": planner.sets_phrase(
                                 _adjusted_sets(s, week["deload"], pain),
                                 str((weights.get(s.exercise.slug) or {}).get("reps") or s.reps),
                                 profile.goal,
                                 s.exercise.timed,
                             ),
                             "weight": (weights.get(s.exercise.slug) or {}).get("label"),
                             "weight_value": weights.get(s.exercise.slug, {}).get("value", 0)}
                            for s in day.slots
                        ],
                    }
                    for day in plan.days
                ],
            }
            payload["progress"] = await _progress_payload(user_id, period)
            history = await progress.history_weeks(user_id, max(1, period // 7))
            payload["history"] = history
            payload["details"] = await progress.day_details(user_id, min(30, max(7, period)))
            for item in payload["details"]:
                sets_total = int(item.get("sets_total", 0))
                if sets_total:
                    # Оценка: MET 6, 10 минут разминки + ~2.25 минуты на подход
                    hours = (10 + sets_total * 2.25) / 60
                    item["kcal"] = round(6.0 * profile.weight * hours)
            # Вес — отдельная история: период тренировок (7/30/90) её не обрезает
            payload["weight_log"] = await progress.weight_series(user_id, 365)
            payload["weight_trend"] = await progress.weight_trend(user_id, 365)
            if payload["weight_log"]:
                last_weight = payload["weight_log"][-1]["weight"]
                diff = last_weight - profile.weight
                if abs(diff) >= 2:
                    payload["weight_suggest"] = {
                        "weight": last_weight,
                        "profile_weight": profile.weight,
                        "diff": round(diff, 1),
                    }
        if profile.has_body_data and profile.activity:
            result = calories.compute(profile)
            payload["calories"] = {
                "bmr": result.bmr,
                "tdee": result.tdee,
                "target": result.target,
                "protein": result.protein_g,
                "fat": result.fat_g,
                "carbs": result.carbs_g,
                "floor_applied": result.floor_applied,
            }

    return web.json_response(payload)


async def api_reminders(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    raw_days = data.get("days") or []
    if not isinstance(raw_days, list):
        return web.json_response({"error": "bad days"}, status=400)
    days = sorted({int(d) for d in raw_days if str(d).isdigit() and 1 <= int(d) <= 7})
    time_value = str(data.get("time", "")).strip()
    allowed = {"07:00", "09:00", "12:00", "18:00", "19:00", "21:00"}
    if time_value and time_value not in allowed:
        return web.json_response({"error": "bad time"}, status=400)

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)

    # Нельзя поставить напоминание на сегодняшнее время, которое уже прошло
    now = datetime.now(ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow")))
    if time_value and now.isoweekday() in days and time_value <= now.strftime("%H:%M"):
        return web.json_response(
            {"error": "time in past", "message": "На сегодня это время уже прошло"},
            status=400,
        )

    profile = dataclasses.replace(
        profile,
        workout_days=",".join(str(d) for d in days),
        workout_time=time_value,
    )
    await profiles.save(profile)
    return web.json_response({"ok": True})


async def api_alternatives(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    slug = request.match_info["slug"]
    current = exercises.by_slug(slug)
    profile = await profiles.get(user_id)
    if current is None or profile is None:
        return web.json_response({"error": "not found"}, status=404)

    excluded = planner.excluded_slugs(profile.limits)
    candidates = [
        ex for ex in exercises.by_group(current.group)
        if ex.slug != slug
        # Уровень не фильтруем: подтягивания — та же спина, даже если они сложнее.
        # Проверяем только инвентарь и ограничения.
        and planner._allowed(ex, "advanced", profile.equipment, excluded)
    ]
    candidates.sort(key=lambda ex: (ex.equipment != current.equipment, ex.level != current.level))
    items = [{"slug": ex.slug, "name": ex.name_ru} for ex in candidates][:8]
    return web.json_response({"items": items})


def _build_stamp() -> str:
    try:
        import datetime as _dt
        stamp = (WEBAPP_DIR / "app.js").stat().st_mtime
        return _dt.datetime.fromtimestamp(stamp).strftime("%d.%m %H:%M")
    except OSError:
        return "?"


def _weight_cap(exercise) -> float:
    """Реалистичный предел для снаряда: штанга 300, гантель 60, тренажёр 200."""
    equipment = (exercise.equipment or "").lower()
    if "гантел" in equipment:
        return 60.0
    if "тренажёр" in equipment or "тренажер" in equipment or "блок" in equipment:
        return 200.0
    if "штанг" in equipment:
        return 300.0
    return 60.0


async def api_workout_custom(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    try:
        day_index = int(data.get("day_index", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad day"}, status=400)
    items = data.get("items") or []
    if not isinstance(items, list) or not items or len(items) > 20:
        return web.json_response({"error": "bad items"}, status=400)

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)
    plan = planner.build(profile)
    if day_index < 0 or day_index >= len(plan.days):
        return web.json_response({"error": "bad day"}, status=400)

    if await progress.recent_workout(user_id, day_index, 10):
        return web.json_response(
            {"error": "duplicate", "message": "Эта тренировка уже записана"},
            status=409,
        )

    records = []
    for item in items:
        slug = str(item.get("slug", ""))
        exercise = exercises.by_slug(slug)
        if exercise is None:
            continue
        original = str(item.get("original", "")).strip()
        if original and original != slug:
            source = exercises.by_slug(original)
            if source is None or source.group != exercise.group:
                return web.json_response(
                    {"error": "bad replacement",
                     "message": "Замена должна быть из той же группы мышц"},
                    status=400,
                )
            excluded = planner.excluded_slugs(profile.limits)
            if not planner._allowed(exercise, profile.experience, profile.equipment, excluded):
                return web.json_response(
                    {"error": "not allowed",
                     "message": f"{exercise.name_ru}: не подходит под инвентарь или ограничения"},
                    status=400,
                )
            await progress.add_replacement(user_id, day_index, original, slug)
        try:
            sets = max(1, min(10, int(item.get("sets", 3))))
            limit = 600 if exercise.timed else 50
            reps = max(1, min(limit, int(item.get("reps", 10))))
            weight = max(0.0, float(item.get("weight", 0)))
        except (TypeError, ValueError):
            continue

        reps_list = item.get("repsList")
        if isinstance(reps_list, list) and reps_list:
            try:
                values = [max(1, min(limit, int(value))) for value in reps_list[:10]]
            except (TypeError, ValueError):
                values = [reps] * sets
            if len(values) < sets:
                values += [values[-1]] * (sets - len(values))
            sets = len(values)
        else:
            values = [reps] * sets

        # Если вес не указан для снаряда, подставляем стартовый ориентир:
        # иначе ноль в журнале будет читаться как «свой вес» и прогрессия сломается
        if weight <= 0 and "свой вес" not in (exercise.equipment or "").lower():
            weight = planner.start_weight(profile.weight, exercise)

        cap = _weight_cap(exercise)
        if weight > cap:
            return web.json_response(
                {"error": "too heavy",
                 "message": f"{exercise.name_ru}: максимум {cap:g} кг"},
                status=400,
            )
        for value in values:
            records.append(progress.SetRecord(slug, weight, value))

    if not records:
        return web.json_response({"error": "nothing to save"}, status=400)

    await progress.add_workout(user_id, day_index, plan.days[day_index].title, records)
    profile = dataclasses.replace(profile, day_cursor=(day_index + 1) % len(plan.days))
    await profiles.save(profile)
    return web.json_response({"ok": True, "records": len(records)})


_ERROR_SEEN: dict = {}


async def api_error(request: web.Request) -> web.Response:
    """Клиентские JS-ошибки — владельцу в бота, не чаще раза в минуту с человека."""
    user = request.get("tg_user") or {}
    user_id = int(user.get("id", 0))
    now = time.monotonic()
    if now - _ERROR_SEEN.get(user_id, 0) < 60:
        return web.json_response({"ok": True})
    _ERROR_SEEN[user_id] = now

    data = await request.json()
    logger.warning(
        "JS-ошибка мини-аппа user=%s: %s (%s) UA=%s",
        user_id,
        str(data.get("message", ""))[:300],
        str(data.get("source", ""))[:80],
        str(data.get("ua", ""))[:120],
    )
    text = (
        "⚠️ Ошибка в мини-аппе\n"
        f"Пользователь: {user_id}\n"
        f"Сборка: {str(data.get('build', '?'))[:40]}\n"
        f"Сообщение: {str(data.get('message', ''))[:300]}\n"
        f"Где: {str(data.get('source', ''))[:200]}:{data.get('line', 0)}\n"
        f"UA: {str(data.get('ua', ''))[:200]}"
    )

    token = request.app.get("bot_token")
    owners = request.app.get("owner_ids") or []
    if token and owners:
        try:
            async with ClientSession() as session:
                for owner in owners:
                    await session.post(
                        f"https://api.telegram.org/bot{token}/sendMessage",
                        json={"chat_id": owner, "text": text[:3900]},
                    )
        except Exception:  # noqa: BLE001 — сеть не должна ломать ответ клиенту
            logger.warning("Не удалось отправить JS-ошибку владельцу")
    return web.json_response({"ok": True})


async def api_health(request: web.Request) -> web.Response:
    """Публичная диагностика: жив ли мини-апп и тот ли токен в окружении."""
    token = request.app.get("bot_token") or ""
    fingerprint = hashlib.sha256(token.encode()).hexdigest()[:8] if token else "none"
    return web.json_response({
        "ok": True,
        "build": _build_stamp(),
        "token_fp": fingerprint,
        "time": datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d %H:%M:%S"),
    })


async def api_mealplan(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    try:
        days = int(request.query.get("days", "7"))
    except ValueError:
        days = 7
    days = 7 if days <= 7 else 30

    profile = await profiles.get(user_id)
    if profile is None or not profile.has_body_data or not profile.activity:
        return web.json_response(
            {"error": "no profile", "message": "Заполните пол, возраст, рост, вес и активность"},
            status=400,
        )

    plan = nutrition.build(profile, days)
    return web.json_response({"days": plan})


async def api_mealplan_add(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    day = str(data.get("date", ""))[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return web.json_response({"error": "bad date"}, status=400)

    items = data.get("items") or []
    if not isinstance(items, list) or not items or len(items) > 20:
        return web.json_response({"error": "bad items"}, status=400)

    added, skipped = 0, []
    for item in items:
        food = diary.find_food(str(item.get("name", "")))
        if food is None:
            skipped.append(str(item.get("name", "")))
            continue
        try:
            grams = float(item.get("grams", 0))
        except (TypeError, ValueError):
            continue
        if not 5 <= grams <= 1000:
            continue
        await diary.add(user_id, food, grams, day=day)
        added += 1
    return web.json_response({"added": added, "skipped": skipped})


async def api_weight(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    try:
        weight = float(data.get("weight", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad weight"}, status=400)
    if not 30 <= weight <= 250:
        return web.json_response(
            {"error": "weight range", "message": "Вес должен быть от 30 до 250 кг"},
            status=400,
        )

    await progress.add_weight(user_id, weight)

    # По желанию обновляем вес в анкете — тогда пересчитаются калории
    if data.get("apply"):
        profile = await profiles.get(user_id)
        if profile is not None:
            profile = dataclasses.replace(profile, weight=int(round(weight)))
            await profiles.save(profile)

    return web.json_response({
        "ok": True,
        "weight_log": await progress.weight_series(user_id, 90),
    })


async def api_weight_reminder(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    data = await request.json()
    enabled = bool(data.get("enabled", False))

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)

    profile = dataclasses.replace(profile, weight_reminder=enabled)
    await profiles.save(profile)
    return web.json_response({"ok": True, "enabled": enabled})


async def api_trial(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    try:
        await subs.start_trial(user_id)
    except subs.TrialAlreadyUsed:
        return web.json_response(
            {"error": "trial used", "message": "Пробный период уже был"},
            status=400,
        )
    return web.json_response({"ok": True})


async def api_profile_save(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    data = await request.json()
    existing = await profiles.get(user_id)

    try:
        height = int(data.get("height", 0))
        weight = int(data.get("weight", 0))
        days = int(data.get("days", 0))
        minutes = int(data.get("minutes", 0))
        age = int(data.get("age", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad numbers"}, status=400)

    if not 100 <= height <= 250:
        return web.json_response({"error": "height"}, status=400)
    if not 30 <= weight <= 250:
        return web.json_response({"error": "weight"}, status=400)
    if days not in profiles.DAYS_OPTIONS:
        return web.json_response({"error": "days"}, status=400)
    if minutes not in profiles.MINUTES_OPTIONS:
        return web.json_response({"error": "minutes"}, status=400)
    if age and not 14 <= age <= 90:
        return web.json_response({"error": "age"}, status=400)

    goal = str(data.get("goal", "tone"))
    experience = str(data.get("experience", "novice"))
    equipment = str(data.get("equipment", "gym"))
    if goal not in profiles.GOALS:
        return web.json_response({"error": "goal"}, status=400)
    if experience not in profiles.EXPERIENCE:
        return web.json_response({"error": "experience"}, status=400)
    if equipment not in profiles.EQUIPMENT:
        return web.json_response({"error": "equipment"}, status=400)

    activity = str(data.get("activity", "")) or (existing.activity if existing else "")
    if activity and activity not in profiles.ACTIVITY:
        return web.json_response({"error": "activity"}, status=400)

    sex = str(data.get("sex", "")) or (existing.sex if existing else "")
    if sex and sex not in ("m", "f"):
        return web.json_response({"error": "sex"}, status=400)

    limits = data.get("limitations")
    if isinstance(limits, list):
        limitations = ",".join(str(x) for x in limits if x in profiles.LIMITATIONS)
    else:
        limitations = existing.limitations if existing else ""

    profile = profiles.Profile(
        user_id=user_id, height=height, weight=weight,
        experience=experience, days=days, minutes=minutes,
        goal=goal, equipment=equipment, limitations=limitations,
        sex=sex, age=age, activity=activity,
        workout_days=existing.workout_days if existing else "",
        workout_time=existing.workout_time if existing else "",
        last_reminder=existing.last_reminder if existing else "",
        day_cursor=0,
        diet=str(data.get("diet", existing.diet if existing else "none") or "none"),
        exclude=",".join(
            str(tag) for tag in data.get("exclude", []) if str(tag).strip()
        ) if isinstance(data.get("exclude"), list) else (existing.exclude if existing else ""),
        weight_reminder=bool(
            data.get("weight_reminder", existing.weight_reminder if existing else False)
        ),
    )
    await profiles.save(profile)
    return web.json_response({"ok": True})


async def _progress_payload(user_id: int, period: int = 30) -> dict:
    rows = await progress.history(user_id, 28)
    grouped: dict = {}
    for row in rows:
        grouped.setdefault(row["slug"], []).append(row)

    items = []
    for slug, history in grouped.items():
        ex = exercises.by_slug(slug)
        if ex is None:
            continue
        first = float(history[0]["weight"])
        last = float(history[-1]["weight"])
        items.append({
            "slug": slug, "name": ex.name_ru,
            "first": first, "last": last, "delta": round(last - first, 1),
            "last_date": history[-1]["done_on"],
        })
    items.sort(key=lambda x: x["delta"], reverse=True)

    # Ряды для графиков: по три упражнения с историей
    series = []
    for item in items[:3]:
        if item["last"] <= 0:
            continue
        points = await progress.series(user_id, item["slug"], max(7, period))
        series.append({
            "slug": item["slug"],
            "name": item["name"],
            "points": [
                {"date": p["done_on"], "weight": float(p["weight"])} for p in points
            ],
        })

    # Ряды по упражнениям — только те, что реально выполнялись в тренировках
    series_all = []
    for item in items:
        points = await progress.series(user_id, item["slug"], max(7, period))
        if not points:
            continue
        exercise = exercises.by_slug(item["slug"])
        series_all.append({
            "slug": item["slug"],
            "name": item["name"],
            "unit": exercise.unit if exercise else "раз",
            "last_date": item["last_date"],
            "points": [
                {"date": p["done_on"], "weight": float(p["weight"]), "reps": int(p["reps"])}
                for p in points
            ],
        })
    series_all.sort(key=lambda row: row["name"])

    weak = await progress.weak_groups(user_id)
    breakdown = await progress.breakdown(user_id)
    weeks_limit = max(1, period // 7)
    history = await progress.history_weeks(user_id, weeks_limit)
    weekly = await progress.weekly_volume(user_id, weeks_limit)
    return {
        "count": await progress.count(user_id),
        "experience": history["experience"],
        "streak": history["streak"],
        "items": items[:12],
        "series": series,
        "series_all": series_all,
        "weak_groups": [{"group": group, "count": count} for group, count in weak[:5]],
        "weekly": weekly,
        "breakdown": breakdown,
    }


async def api_progress(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)
    return web.json_response(await _progress_payload(user_id))


async def api_skip(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    try:
        day_index = int(data.get("day_index", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad day"}, status=400)

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)
    plan = planner.build(profile)
    if day_index < 0 or day_index >= len(plan.days):
        return web.json_response({"error": "bad day"}, status=400)

    profile = dataclasses.replace(profile, day_cursor=(day_index + 1) % len(plan.days))
    await profiles.save(profile)
    week = await progress.week_index(user_id)
    await progress.set_check(user_id, week, day_index, 0)
    return web.json_response({"ok": True, "next_day": profile.day_cursor})


async def api_feel(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    feel = str(data.get("feel", ""))
    if feel not in ("easy", "normal", "hard"):
        return web.json_response({"error": "bad feel"}, status=400)
    try:
        day_index = int(data.get("day_index", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad day"}, status=400)

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)
    plan = planner.build(profile)
    if day_index < 0 or day_index >= len(plan.days):
        return web.json_response({"error": "bad day"}, status=400)

    week = await progress.week_index(user_id)
    await progress.set_feel(user_id, week, day_index, feel)
    return web.json_response({"ok": True})


async def api_workout_complete(request: web.Request) -> web.Response:
    """Полное выполнение дня без ввода подходов."""
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    try:
        day_index = int(data.get("day_index", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad day"}, status=400)

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)
    plan = planner.build(profile)
    if day_index < 0 or day_index >= len(plan.days):
        return web.json_response({"error": "bad day"}, status=400)

    if await progress.recent_workout(user_id, day_index, 10):
        return web.json_response(
            {"error": "duplicate", "message": "Эта тренировка уже записана"},
            status=409,
        )

    day = plan.days[day_index]
    week = await progress.week_state(user_id, len(plan.days))
    breakdown = await progress.breakdown(user_id)
    pain = {group for group, reasons in breakdown.items() if reasons.get("pain")}
    allow = (
        not week["deload"]
        and not week["after_deload"]
        and day_index not in week.get("partial", [])
    )
    if week["deload"]:
        allow = False

    records = []
    for slot in day.slots:
        count = max(2, slot.sets // 2) if week["deload"] else slot.sets
        if slot.exercise.group in pain:
            count = max(2, count - 1)
        sets_history = await progress.last_sets(user_id, slot.exercise.slug)
        if sets_history:
            last_weight = float(sets_history[-1]["weight"])
            best = max(int(x["reps"]) for x in sets_history)
            sessions = await progress.load_streak(
                user_id, slot.exercise.slug, last_weight,
                progress._top_reps(profile.goal) if last_weight > 0 else best,
            )
            step = progress.next_plan(
                profile.goal, slot.exercise.equipment, sets_history,
                allow_increase=allow and slot.exercise.group not in pain,
                sessions=sessions,
            )
            weight = step["weight"]
        else:
            weight = planner.start_weight(profile.weight, slot.exercise)
        reps = planner._top_reps(str(slot.reps))
        for _ in range(count):
            records.append(progress.SetRecord(slot.exercise.slug, weight, reps, estimated=True))

    await progress.add_workout(user_id, day_index, day.title, records)
    profile = dataclasses.replace(profile, day_cursor=(day_index + 1) % len(plan.days))
    await profiles.save(profile)
    state = await progress.week_state(user_id, len(plan.days))
    return web.json_response({
        "ok": True,
        "week": {
            "number": state["week"], "done": state["done"],
            "planned": state["planned"], "deload": state["deload"],
        },
    })


async def api_workout_add(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    try:
        day_index = int(data.get("day_index", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad day"}, status=400)
    text = str(data.get("text", ""))
    if len(text) > 2000:
        return web.json_response({"error": "too long"}, status=400)

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)

    plan = planner.build(profile)
    if day_index < 0 or day_index >= len(plan.days):
        return web.json_response({"error": "bad day"}, status=400)
    day = plan.days[day_index]
    allowed = {slot.exercise.slug: slot.exercise for slot in day.slots}

    records, errors, touched = [], [], []
    for line in text.splitlines():
        parsed = progress.parse_line(line)
        if parsed is None:
            if line.strip():
                errors.append(f"«{line.strip()[:24]}»: формат «упражнение 60x8»")
            continue
        name, sets = parsed
        ex = exercises.find_by_name_among(name, allowed)
        if ex is None:
            errors.append(f"«{name}» не найден")
            continue
        if ex.slug not in touched:
            touched.append(ex.slug)
        for weight, reps in sets:
            records.append(progress.SetRecord(ex.slug, weight, reps))

    if not records:
        return web.json_response({"added": 0, "errors": errors})

    await progress.add_workout(user_id, day_index, day.title, records)

    week_state = await progress.week_state(user_id, len(plan.days))
    allow_increase = not week_state["deload"] and not week_state["after_deload"]

    advice = []
    for slug in touched:
        ex = exercises.by_slug(slug)
        sets = await progress.last_sets(user_id, slug)
        last_weight = float(sets[-1]["weight"]) if sets else 0.0
        best = max(int(x["reps"]) for x in sets) if sets else 0
        sessions = await progress.load_streak(
            user_id, slug, last_weight,
            progress._top_reps(profile.goal) if last_weight > 0 else best,
        )
        advice.append({
            "name": ex.name_ru if ex else slug,
            "text": progress.next_advice(
                profile.goal, ex.equipment if ex else "", sets,
                allow_increase=allow_increase, sessions=sessions,
            ),
        })

    return web.json_response({
        "added": len(records), "errors": errors, "advice": advice,
        "progress": await _progress_payload(user_id),
    })


async def api_check(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)

    data = await request.json()
    try:
        day_index = int(data.get("day_index", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad day"}, status=400)
    status = str(data.get("status", "")).strip()
    if status == "partial":
        value = 2
    elif status == "skip":
        value = 0
    elif status == "done":
        value = 1
    else:
        value = 1 if data.get("done") else 0

    profile = await profiles.get(user_id)
    if profile is None:
        return web.json_response({"error": "no profile"}, status=400)
    plan = planner.build(profile)
    if day_index < 0 or day_index >= len(plan.days):
        return web.json_response({"error": "bad day"}, status=400)

    week = await progress.week_index(user_id)
    await progress.set_check(user_id, week, day_index, value)

    slugs = data.get("slugs") or []
    if isinstance(slugs, list) and len(slugs) > 20:
        slugs = slugs[:20]
    reason = str(data.get("reason", "")).strip()[:32]
    if value == 2 and isinstance(slugs, list) and slugs:
        await progress.add_failures(
            user_id, week, day_index,
            [(str(slug), reason or "unknown") for slug in slugs],
        )
    state = await progress.week_state(user_id, len(plan.days))
    return web.json_response({
        "week": {
            "number": state["week"], "done": state["done"], "planned": state["planned"],
            "deload": state["deload"], "after_deload": state["after_deload"],
            "partial": state["partial"], "reasons": state["reasons"],
        }
    })


async def api_exercises(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    access = bool(user_id) and await _has_access(request, user_id)
    groups = []
    for group in exercises.groups():
        items = exercises.by_group(group)
        groups.append({
            "group": group,
            "items": [
                {"slug": e.slug, "name": e.name_ru, "free": e.free,
                 "level": e.level, "locked": not e.free and not access}
                for e in items
            ],
        })
    return web.json_response({"groups": groups})


async def api_exercise(request: web.Request) -> web.Response:
    slug = request.match_info["slug"]
    ex = exercises.by_slug(slug)
    if ex is None:
        return web.json_response({"error": "not found"}, status=404)
    return web.json_response({
        "slug": ex.slug,
        "name": ex.name_ru,
        "group": ex.group,
        "level": ex.level,
        "equipment": ex.equipment,
        "muscles": ex.muscles,
        "cues": ex.cues,
        "mistakes": ex.mistakes,
        "safety": ex.safety,
        "free": ex.free,
        "images": [f"/media/exercises/{ex.slug}/{i}.jpg" for i in range(2)],
    })


async def api_diary_add(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)
    data = await request.json()
    text = str(data.get("text", "")).strip()
    if not text:
        return web.json_response({"error": "empty"}, status=400)
    if len(text) > 1000:
        return web.json_response({"error": "too long"}, status=400)

    import re

    added, errors = 0, []
    for chunk in re.split(r"[,;\n]", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        match = re.match(r"^(.*?)[\s,]*?(\d{1,4})\s*(?:г|гр|грамм)?\.?$", chunk, re.IGNORECASE)
        if not match:
            errors.append(f"«{chunk}»: формат «продукт граммы»")
            continue
        grams = int(match.group(2))
        if not 5 <= grams <= 2000:
            errors.append(f"«{chunk}»: граммы 5–2000")
            continue
        food = diary.find_food(match.group(1))
        if food is None:
            hints = diary.suggest(match.group(1))
            hint_text = f" — похожие: {', '.join(hints)}" if hints else ""
            errors.append(f"«{match.group(1).strip()}» не найден{hint_text}")
            continue
        await diary.add(user_id, food, grams)
        added += 1

    rows = await diary.items(user_id)
    return web.json_response({
        "added": added,
        "errors": errors,
        "diary": {"totals": diary.totals(rows), "items": rows[-20:]},
    })


async def api_diary_clear(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    assert user_id is not None
    if not await _has_access(request, user_id):
        return web.json_response({"error": "subscription required"}, status=403)
    await diary.clear(user_id)
    return web.json_response({"ok": True})


async def index(request: web.Request) -> web.StreamResponse:
    """Отдаём index с версией сборки: ссылки на статику всегда новые."""
    html = (WEBAPP_DIR / "index.html").read_text(encoding="utf-8")
    try:
        build = str(int((WEBAPP_DIR / "app.js").stat().st_mtime))
    except OSError:
        build = "1"
    html = html.replace("__BUILD__", build)
    return web.Response(
        text=html,
        content_type="text/html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


def create_app(settings: Settings) -> web.Application:
    # telegram_auth первым: лимит считается по пользователю из подписи
    app = web.Application(middlewares=[safe_errors, telegram_auth, rate_limit, no_cache])
    app["bot_token"] = settings.telegram_token
    app["owner_ids"] = list(settings.owner_ids)
    app.router.add_get("/", index)
    app.router.add_static("/static/", WEBAPP_DIR, show_index=False)
    # ВАЖНО: корень media, а не media/exercises — иначе /media/exercises/<slug>/0.jpg
    # превращается в media/exercises/exercises/...
    app.router.add_static("/media/", exercises.MEDIA_DIR.parent, show_index=False)
    app.router.add_get("/api/overview", api_overview)
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/exercises", api_exercises)
    app.router.add_get("/api/progress", api_progress)
    app.router.add_post("/api/workouts", api_workout_add)
    app.router.add_post("/api/workouts/complete", api_workout_complete)
    app.router.add_post("/api/feel", api_feel)
    app.router.add_post("/api/skip", api_skip)
    app.router.add_post("/api/profile", api_profile_save)
    app.router.add_post("/api/trial", api_trial)
    app.router.add_get("/api/mealplan", api_mealplan)
    app.router.add_post("/api/mealplan/add", api_mealplan_add)
    app.router.add_post("/api/weight", api_weight)
    app.router.add_post("/api/weight-reminder", api_weight_reminder)
    app.router.add_post("/api/error", api_error)
    app.router.add_post("/api/reminders", api_reminders)
    app.router.add_get("/api/alternatives/{slug}", api_alternatives)
    app.router.add_post("/api/workouts/custom", api_workout_custom)
    app.router.add_post("/api/checks", api_check)
    app.router.add_get("/api/exercise/{slug}", api_exercise)
    app.router.add_post("/api/diary/add", api_diary_add)
    app.router.add_post("/api/diary/clear", api_diary_clear)
    return app


async def start(settings: Settings) -> None:
    """Запускает сервер внутри процесса бота."""
    app = create_app(settings)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=settings.webapp_port)
    await site.start()
    logger.info("Мини-апп слушает порт %s", settings.webapp_port)
