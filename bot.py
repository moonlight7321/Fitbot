"""Точка входа и хендлеры aiogram 3.x.

Пайплайн одного поста:
1) DeepSeek генерирует три блока: [ПОСТ], [ИДЕЯ ДЛЯ КАРТИНКИ], [ПРОВЕРКА];
2) пост независимо проверяется вторым запросом, при замечаниях — автоисправление;
3) картинка от Pollinations скачивается параллельно с проверкой;
4) результат уходит в чат, откуда пришла команда, плюс кнопка «Опубликовать в канал».

Автопостинг (scheduler.py) использует тот же пайплайн и публикует пост в канал
только если проверка не нашла серьёзных проблем.
"""
from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Union
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    InputMediaPhoto,
    KeyboardButton,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    WebAppInfo,
    BufferedInputFile,
    FSInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    SuccessfulPayment,
)

from ai_client import AIError, DeepSeekClient, check_length, clean_post, parse_sections
from config import Settings, load_settings
from image_gen import fetch_image, log_build_info
from apscheduler.triggers.cron import CronTrigger

from scheduler import create_scheduler, describe_schedule
import analytics
import backup
import calories
import diary
import content as topics
import discovery
import coupons
import exercises
import orders
import progress
import planner
import profiles
import subscriptions as subs
import webapp_api

logger = logging.getLogger(__name__)

router = Router()          # админские команды, закрыты OwnerOnlyMiddleware
pay_router = Router()      # /sub и оплата — для всех пользователей

CAPTION_LIMIT = 1024   # лимит подписи к фото в Telegram
TEXT_LIMIT = 4000      # лимит текстового сообщения
PENDING_LIMIT = 50     # сколько черновиков держим для кнопки «Опубликовать»

@dataclass
class GeneratedContent:
    """Всё, что нужно, чтобы показать и опубликовать один пост."""

    topic: str
    post: str
    image_prompt: str
    review_text: str
    review_ok: bool
    image: Optional[bytes] = None
    notes: List[str] = field(default_factory=list)


class TopicRotation:
    """По очереди выдаёт темы.

    Индекс живёт в памяти: после перезапуска ротация начинается с первой темы.
    Этого достаточно для канала; если понадобится «помнить» позицию между
    рестартами — замените индекс на чтение/запись маленького JSON-файла.
    """

    def __init__(self, topics: List[str]) -> None:
        self._topics = topics
        self._index = 0

    def next_topic(self) -> str:
        topic = self._topics[self._index % len(self._topics)]
        self._index += 1
        return topic


_ALLOWED_COMMANDS = {"start", "help", "sub", "app", "paysupport"}
_ALLOWED_CALLBACK_PREFIXES = ("sub:", "order:")
_redirect_seen: Dict[int, float] = {}


class MiniAppOnlyMiddleware(BaseMiddleware):
    """Пускает только подписку, помощь и приложение.

    План, анкета, дневник, калории, прогресс, напоминания и редактор тренировок
    переехали в мини-апп. Старые команды и кнопки не удалены из кода, но сюда
    не доходят: пользователь получает короткое перенаправление.
    """

    async def __call__(self, handler, event, data):
        # Владелец проходит дальше: иначе его текст для /topic или FSM
        # перехватывался бы этим фильтром до админского роутера.
        owner = getattr(event, "from_user", None)
        if owner:
            try:
                await analytics.touch_bot(
                    owner.id, owner.username or "", owner.first_name or ""
                )
            except Exception:  # noqa: BLE001
                logger.debug("Не удалось записать статистику бота")
        if owner and owner.id in ctx.settings.owner_ids:
            return await handler(event, data)

        # successful_payment приходит обычным сообщением — его нельзя
        # заворачивать в «перейдите в приложение».
        if isinstance(event, Message) and event.successful_payment is not None:
            return await handler(event, data)

        is_callback = isinstance(event, CallbackQuery) or hasattr(event, "data")
        if not is_callback:
            text = (getattr(event, "text", "") or "").strip()
            command = ""
            if text.startswith("/"):
                command = text.split()[0][1:].split("@")[0].lower()
            if command in _ALLOWED_COMMANDS or text in {BTN_SUB, BTN_HELP, BTN_APP}:
                return await handler(event, data)

            user_id = event.from_user.id if event.from_user else 0
            now = time.monotonic()
            if now - _redirect_seen.get(user_id, 0) > 5:
                _redirect_seen[user_id] = now
                markup = None
                if ctx.settings.webapp_url:
                    markup = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="📱 Открыть приложение",
                            web_app=WebAppInfo(url=ctx.settings.webapp_url),
                        )
                    ]])
                try:
                    await event.answer(
                        "План, дневник и прогресс теперь в приложении.",
                        reply_markup=markup,
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("Не удалось ответить перенаправлением")
            return

        callback_data = event.data or ""
        if callback_data.startswith(_ALLOWED_CALLBACK_PREFIXES):
            return await handler(event, data)

        try:
            await event.answer("Это действие теперь в приложении", show_alert=False)
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось ответить на старую кнопку")
        return


class _Context:
    """Глобальный контекст приложения. Заполняется один раз в main()."""

    settings: Settings
    ai: DeepSeekClient
    rotation: TopicRotation
    topics_bank: list
    last_new_topics: list
    state_path: str


ctx = _Context()

# Черновики, ожидающие нажатия кнопки «Опубликовать в канал»
_pending: Dict[str, GeneratedContent] = {}


class OwnerOnlyMiddleware(BaseMiddleware):
    """Пускает дальше только владельца бота.

    Вешается как outer_middleware на message и callback_query, то есть
    срабатывает до фильтров: чужой не сможет ни сгенерировать пост, ни нажать
    кнопку публикации. Автопостинг по расписанию middleware не касается —
    ему и не нужно, он идёт изнутри процесса.
    """

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        owners = ctx.settings.owner_ids

        if user is not None and user.id in owners:
            return await handler(event, data)

        if user is None:
            logger.warning("Доступ запрещён: апдейт без пользователя")
            return None

        # В группах (в том числе в чате обсуждения канала) не отвечаем:
        # иначе после каждого поста бот пишет «это приватный бот» при реплаях.
        chat = getattr(event, "chat", None)
        if chat is None and isinstance(event, CallbackQuery) and event.message is not None:
            chat = event.message.chat
        if chat is not None and chat.type != "private":
            logger.info("Пропуск сообщения в чате %s (тип %s)", chat.id, chat.type)
            return None

        logger.warning("Доступ запрещён: id=%s, %s", user.id, f"@{user.username}" if user.username else "без username")

        if not owners:
            text = (
                "Это приватный бот. Владелец ещё не задал OWNER_ID.\n"
                f"Ваш Telegram id: {user.id} — передайте его владельцу."
            )
        else:
            text = "Это приватный бот. Генерация и публикация доступны только владельцу."

        if isinstance(event, CallbackQuery):
            await event.answer(text[:190], show_alert=True)
        elif isinstance(event, Message):
            await event.answer(text)
        return None


# ---------------------------------------------------------------------------
# История постов: чтобы модель не повторяла недавние формулировки
# ---------------------------------------------------------------------------
_STOPWORDS = {
    "этот", "эта", "это", "эти", "как", "что", "чтобы", "для", "при", "без",
    "или", "если", "так", "все", "ещё", "уже", "только", "можно", "нужно",
    "будет", "есть", "быть", "свой", "свои", "свою", "себя", "тебя", "вас",
    "они", "она", "оно", "мы", "вы", "они", "чем", "тем", "где", "когда",
}


def _post_history_path() -> str:
    db_path = os.path.abspath(os.getenv("DB_PATH", "fitbot.db"))
    return os.path.join(os.path.dirname(db_path), "post_history.json")


def _load_post_history() -> List[Dict]:
    try:
        with open(_post_history_path(), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_post_history(items: List[Dict]) -> None:
    try:
        with open(_post_history_path(), "w", encoding="utf-8") as handle:
            json.dump(items[-150:], handle, ensure_ascii=False)
    except OSError:
        logger.warning("Не удалось сохранить историю постов")


def _words(text: str) -> set:
    return {
        word for word in re.findall(r"[а-яёa-z]{4,}", (text or "").lower())
        if word not in _STOPWORDS
    }


def _similarity(first: str, second: str) -> float:
    left, right = _words(first), _words(second)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


async def generate_content(topic: str, hint: str = "", category: str = "",
                           angle: str = "", repeat: int = 0) -> GeneratedContent:
    """Полный цикл: генерация → проверка объёма → проверка → исправление → картинка."""
    settings, ai = ctx.settings, ctx.ai
    notes: List[str] = []

    history = _load_post_history()
    recent_posts = [item.get("post", "") for item in history[-5:] if item.get("post")]
    same_topic = [item.get("post", "") for item in history if item.get("topic") == topic]
    repeat = len(same_topic)
    if repeat > 0 and not angle:
        angle = topics.ANGLES[repeat % len(topics.ANGLES)]
    avoid = [part[:220] for part in same_topic[-2:] if part] + recent_posts
    raw = await ai.generate_post(topic, hint, avoid, angle, repeat)
    sections = parse_sections(raw)
    post = clean_post(sections["post"])
    if not post:
        raise AIError("DeepSeek не вернул блок [ПОСТ]")

    # --- Похожесть на недавние посты: одна попытка переписать ---
    if recent_posts:
        score = max(_similarity(post, previous) for previous in recent_posts)
        if score >= 0.5:
            logger.info("Пост похож на недавний (%.2f), прошу переписать", score)
            try:
                post = await ai.rewrite_post(
                    post,
                    "Пост слишком похож на предыдущие: те же мысли, примеры и структура. "
                    "Перепиши с другим углом, другими конкретными примерами и другой структурой, "
                    "сохрани тему, призыв и хэштеги.",
                )
                notes.append(f"Пост переписан: совпадение с прошлым {score:.0%}.")
            except AIError as exc:
                logger.warning("Не удалось переписать похожий пост: %s", exc)

    image_prompt = sections["image"].strip()
    model_check = sections["check"].strip()

    # --- Объём: одна автоматическая попытка уложиться в 250–400 символов ---
    length_note = check_length(post, settings.post_min_chars, settings.post_max_chars)
    if length_note:
        logger.info("Длина поста вне нормы (%s), прошу переписать", length_note)
        instruction = (
            f"Сократи пост до {settings.post_min_chars}–{settings.post_max_chars} символов,"
            " сохрани смысл, заголовок, призыв и хэштеги."
            if len(post) > settings.post_max_chars
            else f"Расширь пост до {settings.post_min_chars}–{settings.post_max_chars} символов,"
            " добавь полезную конкретику, сохрани призыв и хэштеги."
        )
        try:
            post = await ai.rewrite_post(post, instruction)
            notes.append("Объём подогнан под 250–400 символов.")
        except AIError as exc:
            logger.warning("Не удалось поправить объём: %s", exc)
            notes.append(f"Объём вне нормы ({length_note}).")

    # Страховка: модель не всегда слушается — режем сами, но по границе предложения
    if len(post) > settings.post_max_chars:
        fitted = _fit_length(post, settings.post_max_chars)
        if fitted != post:
            logger.warning("Пост обрезан до %s символов (было %s)", len(fitted), len(post))
            notes.append(f"Пост обрезан автоматически до {len(fitted)} символов.")
            post = fitted

    # --- Проверка и картинка идут параллельно: экономим время пользователя ---
    review_result, image_result = await asyncio.gather(
        ai.review_post(post),
        fetch_image(image_prompt, settings, category, topic),
        return_exceptions=True,
    )

    review_ok = False
    review_text = model_check or "Модель не прислала блок проверки."
    if isinstance(review_result, AIError):
        logger.warning("Второй запрос (проверка) не удался: %s", review_result)
        notes.append("Автопроверка недоступна — просмотрите пост вручную.")
    elif isinstance(review_result, BaseException):
        logger.error("Неожиданная ошибка проверки: %s", review_result)
        notes.append("Автопроверка упала с ошибкой — нужна ручная проверка.")
    else:
        review_text, review_ok = review_result.raw, review_result.ok

    # --- Серьёзные замечания: одна попытка исправить и перепроверить ---
    if not review_ok:
        try:
            fixed = await ai.rewrite_post(
                post,
                "Исправь пост по замечаниям редактора и убери все проблемы:\n" + review_text,
            )
            second = await ai.review_post(fixed)
            post = fixed
            review_text = f"{review_text}\n\n— После исправления —\n{second.raw}"
            review_ok = second.ok
            notes.append("Пост переписан после замечаний проверки.")
        except AIError as exc:
            logger.warning("Автоисправление не удалось: %s", exc)
            notes.append("Исправить автоматически не вышло — нужна ручная проверка.")

    image: Optional[bytes] = None
    if isinstance(image_result, BaseException):
        logger.error("Неожиданная ошибка загрузки картинки: %s", image_result)
        notes.append("Картинку получить не удалось — пост без изображения.")
    elif image_result is None:
        notes.append("Картинку получить не удалось — пост без изображения.")
    else:
        image = image_result

    final_length = check_length(post, settings.post_min_chars, settings.post_max_chars)
    if final_length:
        notes.append(f"Итоговая длина: {len(post)} символов ({final_length}).")

    # Повтор темы: читатель должен видеть, что это другой разбор, а не тот же пост
    if repeat > 0:
        lowered = post.lower()
        if not any(marker in lowered for marker in ("продолжаем", "другой угол", "часть 2")):
            marked = "Продолжаем тему. " + post
            if len(marked) > settings.post_max_chars:
                marked = _fit_length(marked, settings.post_max_chars)
            post = marked
            notes.append("Добавлена пометка, что это повторное обращение к теме.")

    history.append({
        "topic": topic,
        "post": post[:400],
        "at": datetime.now(ZoneInfo(settings.timezone)).strftime("%Y-%m-%dT%H:%M:%S"),
    })
    _save_post_history(history)

    return GeneratedContent(
        topic=topic,
        post=post,
        image_prompt=image_prompt,
        review_text=review_text,
        review_ok=review_ok,
        image=image,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Отправка и публикация
# ---------------------------------------------------------------------------
def _fit_length(text: str, limit: int) -> str:
    """Аварийная обрезка: пост не должен уходить в канал длиннее лимита.

    Хэштеги сохраняем отдельным блоком, тело режем по границе предложения,
    а если предложение одно — по последнему пробелу.
    """
    if len(text) <= limit:
        return text

    hashtags = " ".join(re.findall(r"#[\wА-Яа-яЁё]+", text))
    body = re.sub(r"#[\wА-Яа-яЁё]+", "", text).strip()

    budget = limit - (len(hashtags) + 2 if hashtags else 0)
    if budget < 120:          # хэштеги съели слишком много места — жертвуем ими
        hashtags, budget = "", limit

    cut = body[:budget]
    boundary = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("\n"))
    if boundary > budget * 0.6:
        cut = cut[: boundary + 1]
    elif " " in cut:
        cut = cut[: cut.rfind(" ")]
    body = cut.rstrip(" ,;:-—")

    return f"{body}\n\n{hashtags}".strip() if hashtags else body


def format_review(content: GeneratedContent) -> str:
    """Сообщение «Проверка перед публикацией» с пометкой статуса."""
    status = "✅ замечаний нет" if content.review_ok else "⚠️ есть замечания"
    parts = [
        f"🔎 <b>Проверка перед публикацией</b> — {status}",
        "",
        html.escape(content.review_text.strip()),
    ]
    if content.notes:
        parts.extend(["", "<i>" + html.escape(" ".join(content.notes)) + "</i>"])
    return "\n".join(parts)[:TEXT_LIMIT]

# Путь переопределяется в .env: на хостинге удобно держать файл на постоянном диске
DRAFTS_FILE = os.getenv("DRAFTS_FILE", "drafts.json")

def _serialize(content) -> dict:
    """Превращает GeneratedContent в JSON-совместимый словарь."""
    # dict(...) обязателен: иначе замена bytes -> {"__bytes__": ...} портит
    # живой объект, и send_photo получает словарь вместо картинки
    data = dict(content.__dict__) if hasattr(content, "__dict__") else dict(content)
    for key, value in list(data.items()):
        if isinstance(value, bytes):
            data[key] = {"__bytes__": base64.b64encode(value).decode("utf-8")}
    return data

def _deserialize(data: dict) -> GeneratedContent:
    """Собирает GeneratedContent обратно из словаря."""
    kwargs = dict(data)
    for key, value in list(kwargs.items()):
        if isinstance(value, dict) and "__bytes__" in value:
            kwargs[key] = base64.b64decode(value["__bytes__"])
    return GeneratedContent(**kwargs)

def _flush_pending() -> None:
    """Сохраняет все черновики на диск."""
    try:
        store = {t: _serialize(c) for t, c in _pending.items()}
        with open(DRAFTS_FILE, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Не удалось сохранить черновики: {e}")

def _load_pending() -> None:
    """Восстанавливает черновики с диска при запуске бота."""
    global _pending
    if not os.path.exists(DRAFTS_FILE):
        # Это норма: до первого /post файла просто нет
        logger.info("Черновики: файла %s ещё нет, загружать нечего", DRAFTS_FILE)
        _pending = {}
        return

    try:
        with open(DRAFTS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Черновики: не удалось прочитать %s (%s), стартую с пустым списком", DRAFTS_FILE, exc)
        _pending = {}
        return

    restored = {}
    for token, item in (raw.items() if isinstance(raw, dict) else []):
        try:
            content = _deserialize(item)
        except Exception as exc:  # битая запись не должна ронять старт бота
            logger.warning("Черновик %s пропущен: %s", token, exc)
            continue
        if content.post:
            restored[token] = content

    _pending = restored
    logger.info(f"Загружено черновиков из файла: {len(_pending)}")

def _remember(content: GeneratedContent) -> str:
    """Кладёт черновик в память и на диск, возвращает токен для callback."""
    token = uuid.uuid4().hex[:12]
    _pending[token] = content
    while len(_pending) > PENDING_LIMIT:
        _pending.pop(next(iter(_pending)))
    _flush_pending()
    return token



_ALLOWED_POST_TAGS = {"b", "i", "u", "s", "blockquote", "br"}


def design_post(text: str) -> str:
    """Делает первую строку заголовком и меняет маркеры списка на галочки."""
    if not text:
        return ""
    text = text.replace("▫️", "✅").replace("▫", "✅")
    if "<b>" in text.lower():
        return text
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if line.strip():
            if not line.lstrip().startswith("<"):
                lines[index] = f"<b>{line.strip()}</b>"
            break
    return "\n".join(lines)


def sanitize_post_html(text: str) -> str:
    """Оставляет безопасные теги Telegram и закрывает незакрытые.

    Обрезка длинного поста может разрезать вёрстку посередине — тогда
    Telegram отклоняет сообщение («Can't find end tag»). Поэтому стек
    открытых тегов закрывается автоматически, а обрывок тега в конце
    отбрасывается.
    """
    source = re.sub(r"<[^>]*$", "", text or "")
    parts = re.split(r"(<[^>]+>)", source)
    result: list = []
    stack: list = []

    for part in parts:
        if part.startswith("<") and part.endswith(">"):
            match = re.fullmatch(r"</?([a-zA-Z]+)>", part)
            if not match or match.group(1).lower() not in _ALLOWED_POST_TAGS:
                result.append(html.escape(part))
                continue
            name = match.group(1).lower()
            if part.startswith("</"):
                if stack and stack[-1] == name:
                    stack.pop()
                    result.append(f"</{name}>")
                # одиночный закрывающий тег просто выбрасываем
                continue
            if name == "br":
                result.append("<br>")
            else:
                stack.append(name)
                result.append(f"<{name}>")
        else:
            result.append(html.escape(part, quote=False))

    while stack:
        result.append(f"</{stack.pop()}>")
    return "".join(result)


def _plain_caption(caption: str) -> str:
    """Убирает HTML-теги — запасной вариант, если Telegram не принял вёрстку."""
    plain = html.unescape(re.sub(r"</?[a-zA-Z]+>", "", caption))
    return plain[:CAPTION_LIMIT]


async def send_content(
    bot: Bot,
    chat_id: Union[int, str],
    content: GeneratedContent,
    *,
    offer_publish: bool = False,
) -> None:
    """Картинка с подписью-постом + отдельное сообщение с проверкой."""
    caption = sanitize_post_html(design_post(content.post))
    if len(caption) > CAPTION_LIMIT:
        caption = caption[: CAPTION_LIMIT - 1] + "…"

    markup: Optional[InlineKeyboardMarkup] = None
    if offer_publish and ctx.settings.channel_id:
        token = _remember(content)
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📤 Опубликовать в канал",
                        callback_data=f"pub:{token}",
                    )
                ]
            ]
        )

    if content.image:    
        image = content.image
        if isinstance(image, str):
            # если это data URI вида "data:image/jpeg;base64,...." — отрезаем заголовок
            if image.startswith("data:"):
                image = image.split(",", 1)[1]
            image = base64.b64decode(image)
        await bot.send_photo(
            chat_id,
            photo=BufferedInputFile(_image_bytes(content.image), filename="post.jpg"),
            caption=caption,
        )
    else:
        await bot.send_message(chat_id, caption)

    await bot.send_message(chat_id, format_review(content), reply_markup=markup)

def _build_rotation(state_path: str, bank: list) -> TopicRotation:
    return topics.Rotation(topics=topics.TOPICS + list(bank), state_path=state_path)


_refresh_lock = asyncio.Lock()


async def refresh_topics() -> int:
    """Свежие заголовки из интернета → новые темы → банк и ротация."""
    async with _refresh_lock:
        existing = [item["topic"] for item in topics.TOPICS]
        existing += [item["topic"] for item in ctx.topics_bank]
        headlines = await discovery.fetch_headlines()
        logger.info("Поиск тем: заголовков из интернета %s", len(headlines))
        raw = await ctx.ai.propose_topics(
            headlines, existing, list(topics.CATEGORY_HINTS), 10
        )
        fresh = discovery.parse_topics(
            raw, list(topics.CATEGORY_HINTS), existing, 10
        )
        try:
            fresh = await discovery.semantic_filter(fresh, existing)
        except discovery.SemanticUnavailable as exc:
            logger.warning("Эмбеддинги недоступны (%s), проверяю темы через DeepSeek", exc)
            try:
                dropped = await ctx.ai.duplicate_topic_indexes(
                    [item["topic"] for item in fresh], existing
                )
                fresh = [item for index, item in enumerate(fresh) if index not in set(dropped)]
                logger.info("DeepSeek отсеял смысловых дублей: %s", len(dropped))
            except Exception as ai_exc:  # noqa: BLE001
                logger.warning("Проверка тем через DeepSeek не удалась: %s", ai_exc)
        if not fresh:
            ctx.last_new_topics = []
            logger.warning("Новые темы не найдены — оставляю текущий банк")
            return 0

        ctx.last_new_topics = list(fresh)
        ctx.topics_bank = list(ctx.topics_bank) + fresh
        discovery.save_bank(discovery.bank_path(os.getenv("DB_PATH", "fitbot.db")), ctx.topics_bank)
        ctx.rotation = _build_rotation(ctx.state_path, ctx.topics_bank)
        ctx.rotation.mark_fresh([item["topic"] for item in fresh])
        logger.info(
            "Добавлено тем: %s. %s",
            len(fresh),
            "; ".join(item["topic"] for item in fresh),
        )
        return len(fresh)


async def _topics_warmup() -> None:
    await asyncio.sleep(20)
    if len(ctx.topics_bank) >= 20:
        return
    try:
        await refresh_topics()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось пополнить банк тем: %s", exc)


def _image_bytes(raw):
    """Приводит картинку к байтам: если пришла строка — декодирует."""
    if isinstance(raw, str):
        data = raw.split(",", 1)[1] if raw.startswith("data:") else raw
        return base64.b64decode(data)
    return raw

async def publish_to_channel(bot: Bot, chat_id: Union[int, str], content: GeneratedContent) -> None:
    """Публикует только пост с картинкой: проверка — служебная информация."""
    caption = sanitize_post_html(design_post(content.post))
    if len(caption) > CAPTION_LIMIT:
        caption = caption[: CAPTION_LIMIT - 1] + "…"
    try:
        if content.image:
            await bot.send_photo(
                chat_id,
                photo=BufferedInputFile(_image_bytes(content.image), filename="post.jpg"),
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
        else:
            await bot.send_message(chat_id, caption, parse_mode=ParseMode.HTML)
    except TelegramBadRequest as exc:
        logger.error("Публикация с вёрсткой не удалась (%s) — повторяю простым текстом", exc)
        plain = _plain_caption(caption)
        if content.image:
            await bot.send_photo(
                chat_id,
                photo=BufferedInputFile(_image_bytes(content.image), filename="post.jpg"),
                caption=plain,
                parse_mode=None,
            )
        else:
            await bot.send_message(chat_id, plain, parse_mode=None)


# ---------------------------------------------------------------------------
# Автопостинг
# ---------------------------------------------------------------------------
async def autopost(bot: Bot) -> None:
    """Работа по расписанию: сгенерировать пост и опубликовать в канал."""
    settings = ctx.settings
    if not settings.channel_id:
        logger.warning("Автопостинг пропущен: CHANNEL_ID не задан")
        return

    item = ctx.rotation.next_topic()
    topic = item["topic"]
    try:
        content = await generate_content(
            topic, topics.hint_for(item), item["category"],
            item.get("angle", ""), int(item.get("repeat", 0)),
        )
    except AIError as exc:
        logger.error("Автопостинг: генерация не удалась — %s", exc)
        return
    except Exception:  # noqa: BLE001 — задача планировщика не должна падать
        logger.exception("Автопостинг: неожиданная ошибка генерации")
        return

    logger.info("Автопостинг: тема «%s», длина %s символов", topic, len(content.post))
    logger.info("Проверка перед публикацией:\n%s", content.review_text)

    if not content.review_ok:
        logger.warning("Автопостинг остановлен: пост не прошёл проверку")
        return

    try:
        await publish_to_channel(bot, settings.channel_id, content)
        logger.info("Автопостинг: пост опубликован в %s", settings.channel_id)
    except Exception:  # noqa: BLE001
        logger.exception("Автопостинг: не удалось отправить пост в канал %s", settings.channel_id)


# ---------------------------------------------------------------------------
# Хендлеры
# ---------------------------------------------------------------------------
START_TEXT = (
    "<b>Привет! Я собираю посты для канала о спорте и питании.</b>\n\n"
    "Что умею:\n"
    "• /post — пост на очередную тему из ротации\n"
    "• /topic &lt;тема&gt; — пост на вашу тему\n"
    "• /help — краткая справка\n\n"
    "В каждом посте: заголовок, короткий текст, призыв к действию и хэштеги. "
    "К посту прилагается картинка и независимая проверка на ошибки и опасные советы."
)

HELP_TEXT = (
    "<b>Справка</b>\n\n"
    "/post — очередная тема из списка: тренировка, питание, восстановление, мифы, микрошаг.\n"
    "/topic &lt;тема&gt; — свой запрос, например: /topic тренировка дома 20 минут\n"
    "/help — эта справка.\n\n"
    "Пост приходит картинкой с подписью; следом — сообщение «Проверка перед публикацией». "
    "Кнопка под проверкой отправляет пост в канал из CHANNEL_ID."
)

NO_PUBLISH_HINT = (
    "\n\n<i>CHANNEL_ID не задан — кнопка публикации недоступна. "
    "Добавьте CHANNEL_ID в .env.</i>"
)

PUBLIC_START_TEXT = (
    "<b>Привет! Это сервис тренировок и питания.</b>\n\n"
    "Здесь будут планы тренировок под ваши параметры и цель, расчёт калорий "
    "и техника упражнений.\n\n"
    "• /app — открыть приложение: план, дневник, прогресс\n"
    "• /sub — подписка и бесплатный пробный период\n"
    "• /help — справка\n\n"
    "Первую неделю можно попробовать бесплатно."
)

PUBLIC_HELP_TEXT = (
    "<b>Справка</b>\n\n"
    "/app — открыть приложение: план, дневник, прогресс\n"
    "/sub — подписка: пробный период, оплата, статус доступа\n"
    "/help — эта справка\n\n"
    "Доступ открывается на 30 дней после оплаты. "
    "Вопросы по платежам — /paysupport."
)


PAYWALL_TEXT = (
    "Это входит в подписку.\n\n"
    "Пробный период — 7 дней бесплатно, дальше 349 ₽ за 30 дней.\n"
    "Без подписки остаются калькулятор калорий и 17 базовых упражнений."
)


def _paywall_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="Попробовать / оформить", callback_data="sub:menu")
        ]]
    )


async def _ensure_access(message: Message, user_id: int) -> bool:
    """False и сообщение-заглушка, если подписки нет."""
    if await subs.has_access(user_id):
        return True
    await message.answer(PAYWALL_TEXT, reply_markup=_paywall_markup())
    return False


def _is_owner(user_id: int) -> bool:
    return user_id in ctx.settings.owner_ids


# ---------------------------------------------------------------------------
# Кнопки меню
# ---------------------------------------------------------------------------
BTN_SUB = "💳 Подписка"
BTN_EX = "🏋️ Упражнения"
BTN_PLAN = "📋 Мой план"
BTN_CAL = "🧮 Калории"
BTN_DIARY = "🍽 Дневник"
BTN_APP = "📱 Приложение"
BTN_HELP = "ℹ️ Помощь"
BTN_POST = "📝 Новый пост"
BTN_TOPIC = "✍️ Пост на тему"
BTN_BACKUP = "💾 Бэкап"
BTN_STATS = "📊 Статистика"

MENU_TEXTS = {BTN_SUB, BTN_EX, BTN_PLAN, BTN_CAL, BTN_DIARY, BTN_APP, BTN_HELP, BTN_POST, BTN_TOPIC, BTN_BACKUP, BTN_STATS}


def _public_menu() -> ReplyKeyboardMarkup:
    # Всё остальное — в мини-аппе; в чате только подписка, помощь и вход в приложение.
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SUB), KeyboardButton(text=BTN_HELP)],
            [KeyboardButton(text=BTN_APP)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def _owner_menu() -> ReplyKeyboardMarkup:
    # Админские кнопки — в первых строках: Telegram обрезает длинные клавиатуры,
    # и раньше «Пост»/«Бэкап» уезжали вниз, где их не видно.
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_POST), KeyboardButton(text=BTN_TOPIC)],
            [KeyboardButton(text=BTN_BACKUP), KeyboardButton(text=BTN_STATS)],
            [KeyboardButton(text=BTN_APP), KeyboardButton(text=BTN_SUB)],
            [KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def _menu_for(user_id: int) -> ReplyKeyboardMarkup:
    return _owner_menu() if _is_owner(user_id) else _public_menu()


@pay_router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    """Публичное приветствие; владельцу показываем админскую памятку."""
    if message.from_user and _is_owner(message.from_user.id):
        await message.answer(START_TEXT, reply_markup=_owner_menu())
        return
    await message.answer(PUBLIC_START_TEXT, reply_markup=_public_menu())

    if message.from_user:
        try:
            coupon, created = await coupons.ensure(message.from_user.id)
        except Exception:  # noqa: BLE001 — купон не должен ломать /start
            logger.exception("Не удалось выдать купон")
            return
        if created and coupon.active:
            await message.answer(
                "🎁 <b>Подарок на старт</b>\n\n"
                f"Купон <b>{coupon.code}</b> даёт −{coupon.percent}% на первую оплату. "
                f"Действует до {coupon.expires_at:%d.%m}.\n\n"
                "Скидка применится автоматически при оформлении.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="Посмотреть тарифы", callback_data="sub:menu")
                ]]),
            )


@pay_router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    if message.from_user and _is_owner(message.from_user.id):
        text = HELP_TEXT if ctx.settings.channel_id else HELP_TEXT + NO_PUBLISH_HINT
    else:
        text = PUBLIC_HELP_TEXT
    user_id = message.from_user.id if message.from_user else 0
    await message.answer(text, reply_markup=_menu_for(user_id))


@pay_router.callback_query(F.data == "sub:menu")
async def cb_sub_menu(callback: CallbackQuery) -> None:
    status = await subs.get_status(callback.from_user.id)
    try:
        await coupons.ensure(callback.from_user.id)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось выдать купон в меню подписки")
    coupon = await coupons.active(callback.from_user.id)
    text, markup = _sub_screen(status, coupon)
    if callback.message:
        try:
            await callback.message.answer(text, reply_markup=markup)
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось показать экран подписки")
    await callback.answer()


@router.message(Command("post"))
async def cmd_post(message: Message) -> None:
    item = ctx.rotation.next_topic()
    await _generate_and_send(
        message, item["topic"], topics.hint_for(item), item["category"],
        item.get("angle", ""), int(item.get("repeat", 0)),
    )


@router.message(Command("topic"))
async def cmd_topic(message: Message, command: CommandObject) -> None:
    topic = (command.args or "").strip()
    if not topic:
        await message.answer(
            "Укажите тему после команды, например:\n"
            "<code>/topic сон и восстановление после тренировок</code>"
        )
        return
    if len(topic) > 300:  # защита от простыни текста в запросе
        topic = topic[:300]
    hint = f"Формат поста: {topics.random_format()}."
    await _generate_and_send(message, topic, hint)


@router.message(Command("newtopics"))
async def cmd_newtopics(message: Message) -> None:
    """Ручное пополнение банка тем из интернета."""
    status = await message.answer("🔎 Ищу свежие темы в PubMed и Google News…")
    try:
        added = await refresh_topics()
    except AIError as exc:
        logger.warning("Обновление тем не удалось: %s", exc)
        await _safe_edit(status, f"😔 Не получилось: {html.escape(str(exc))}")
        return
    except Exception:  # noqa: BLE001
        logger.exception("Неожиданная ошибка обновления тем")
        await _safe_edit(status, "😔 Внутренняя ошибка, детали в логах.")
        return

    if not added:
        await _safe_edit(status, "Новых тем не нашлось — попробуйте позже.")
        return

    listed = "\n".join(
        f"• {html.escape(item['topic'])}" for item in ctx.last_new_topics[:10]
    )
    await _safe_edit(
        status,
        f"✅ Добавлено тем: {added}\n\n{listed}\n\n"
        "Они выйдут вне очереди — в ближайшие подходящие дни.",
    )


async def _generate_and_send(message: Message, topic: str, hint: str = "", category: str = "",
                            angle: str = "", repeat: int = 0) -> None:
    """Общая обёртка для /post и /topic: статус, генерация, отправка, ошибки."""
    status = await message.answer(f"⏳ Генерирую пост: <i>{html.escape(topic)}</i>")

    try:
        content = await generate_content(topic, hint, category, angle, repeat)
    except AIError as exc:
        logger.warning("Генерация не удалась: %s", exc)
        await _safe_edit(status, f"😔 Не получилось: {html.escape(str(exc))}\nПопробуйте ещё раз через минуту.")
        return
    except Exception:  # noqa: BLE001 — бот не должен падать из-за одного запроса
        logger.exception("Неожиданная ошибка генерации")
        await _safe_edit(status, "😔 Внутренняя ошибка, детали в логах.")
        return

    await _safe_delete(status)

    offer_publish = str(message.chat.id) != str(ctx.settings.channel_id)
    try:
        await send_content(message.bot, message.chat.id, content, offer_publish=offer_publish)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось отправить пост в чат %s", message.chat.id)


@router.message(F.text == BTN_POST)
async def btn_post(message: Message) -> None:
    await cmd_post(message)


@router.message(F.text == BTN_TOPIC)
async def btn_topic(message: Message) -> None:
    await message.answer(
        "Напишите тему одной командой:\n"
        "<code>/topic сон и восстановление</code>\n"
        "Например: <code>/topic микротренировка 15 минут дома</code>"
    )


@router.message(F.text == BTN_BACKUP)
async def btn_backup(message: Message) -> None:
    await cmd_backup(message)


@router.message(Command("stats"))
@router.message(F.text == BTN_STATS)
async def cmd_stats(message: Message) -> None:
    try:
        text = await analytics.stats_text()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось собрать статистику")
        await message.answer("Не удалось собрать статистику, подробности в логах.")
        return
    await message.answer(text)


async def _safe_edit(message: Message, text: str) -> None:
    """edit_text может упасть (сообщение удалено, нет прав) — не роняем хендлер."""
    try:
        await message.edit_text(text)
    except Exception:  # noqa: BLE001
        logger.debug("Не удалось отредактировать служебное сообщение")


async def _safe_delete(message: Message) -> None:
    try:
        await message.delete()
    except Exception:  # noqa: BLE001
        logger.debug("Не удалось удалить служебное сообщение")


@router.callback_query(F.data.startswith("pub:"))
async def on_publish(callback: CallbackQuery) -> None:
    """Публикация черновика в канал по кнопке."""
    token = (callback.data or "").split(":", 1)[-1]
    content = _pending.pop(token, None)

    if content is None:
        await callback.answer("Черновик устарел — сгенерируйте пост заново", show_alert=True)
        return
    if not ctx.settings.channel_id:
        await callback.answer("CHANNEL_ID не задан в .env", show_alert=True)
        return
    if not content.review_ok:
        await callback.answer("Проверка нашла замечания — публикую как есть", show_alert=True)

    try:
        await publish_to_channel(callback.bot, ctx.settings.channel_id, content)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось опубликовать пост в канал")
        await callback.answer("Не удалось опубликовать, детали в логах", show_alert=True)
        return

    try:
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        logger.debug("Не удалось убрать кнопку публикации")

    await callback.answer("Опубликовано ✅")


@pay_router.message(F.text == BTN_SUB)
async def btn_sub(message: Message, state: FSMContext) -> None:
    await state.clear()
    await cmd_sub(message)


@pay_router.message(F.text == BTN_HELP)
async def btn_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    await cmd_help(message)


# ---------------------------------------------------------------------------
# Каталог упражнений
# ---------------------------------------------------------------------------
def _groups_keyboard() -> InlineKeyboardMarkup:
    rows, row = [], []
    for group in exercises.groups():
        row.append(InlineKeyboardButton(text=group, callback_data=f"ex:grp:{group}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


PAGE_SIZE = 6


async def _restricted_slugs(user_id: int) -> set:
    """Упражнения, которые не рекомендованы при ограничениях пользователя."""
    profile = await profiles.get(user_id)
    return planner.excluded_slugs(profile.limits) if profile else set()


def _group_keyboard(
    group: str, page: int = 0, restricted: set | None = None, unlocked: bool = False
) -> InlineKeyboardMarkup:
    items = exercises.by_group(group)
    total_pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE

    restricted = restricted or set()
    rows = [
        [
            InlineKeyboardButton(
                text=("⚠️ " if ex.slug in restricted else "")
                     + f"{ex.name_ru}{'' if (ex.free or unlocked) else ' 🔒'}",
                callback_data=f"ex:show:{ex.slug}",
            )
        ]
        for ex in items[start:start + PAGE_SIZE]
    ]

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="←", callback_data=f"ex:grp:{group}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="ex:noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text="→", callback_data=f"ex:grp:{group}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton(text="← Группы", callback_data="ex:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_exercise(callback: CallbackQuery, ex: "exercises.Exercise", warning: str = "") -> None:
    caption = warning + ex.card_text()
    images = ex.images()
    if not images:
        await callback.message.answer(caption)
        await callback.answer()
        return

    sent = None
    cached_ids: Dict[int, str] = {}
    for attempt in (1, 2):
        cached = await exercises.cached_file_ids(ex.slug) if attempt == 1 else {}
        if attempt == 1:
            cached_ids = cached
        media = []
        for idx, path in enumerate(images):
            source = cached.get(idx) or FSInputFile(path)
            media.append(
                InputMediaPhoto(media=source, caption=caption if idx == 0 else None)
            )
        try:
            sent = await callback.message.answer_media_group(media)
            break
        except Exception:  # noqa: BLE001
            if attempt == 1 and cached:
                # file_id мог устареть (сменился токен, файл удалён) — грузим заново
                logger.warning("Кэш file_id не сработал для %s, загружаю файлы заново", ex.slug)
                await exercises.forget_file_ids(ex.slug)
                continue
            logger.exception("Не удалось отправить карточку %s", ex.slug)
            await callback.answer("Не получилось отправить карточку", show_alert=True)
            return

    if sent is None:
        await callback.answer("Не получилось отправить карточку", show_alert=True)
        return

    ids = {}
    for idx, message in enumerate(sent):
        if getattr(message, "photo", None):
            ids[idx] = message.photo[-1].file_id
    # Пишем в БД только если идентификаторы действительно новые
    if ids and ids != cached_ids:
        await exercises.remember_file_ids(ex.slug, ids)
    await callback.answer()


# ---------------------------------------------------------------------------
# Анкета и план тренировок
# ---------------------------------------------------------------------------
def _kb(options: dict, prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"{prefix}{key}")]
            for key, label in options.items()
        ]
    )


DAYS_OPTIONS = {2: "2 дня в неделю", 3: "3 дня в неделю", 4: "4 дня в неделю", 5: "5 дней в неделю"}
MINUTES_OPTIONS = {20: "20 минут", 30: "30 минут", 45: "45 минут", 60: "60 минут"}


async def _plan_weights(user_id: int, profile: "profiles.Profile", plan, week=None) -> dict:
    """Рекомендованные веса по истории: подставляются прямо в план."""
    week = week if week is not None else await progress.week_state(user_id, len(plan.days))
    breakdown = await progress.breakdown(user_id)
    feels = await progress.feelings(user_id, week["week"])
    weights: dict = {}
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
                    weights[slug] = {"label": label, "reps": None}
                continue
            reasons = breakdown.get(slot.exercise.group, {})
            allow_group = allow and not reasons.get("pain")
            top = progress._top_reps(profile.goal)
            best = max(int(s["reps"]) for s in sets)
            last_weight = float(sets[-1]["weight"])
            rule_sets = sets
            if feel == "easy":
                # «легко» — считаем, что верхняя граница достигнута
                rule_sets = [{"weight": last_weight, "reps": top}]
            elif feel == "normal":
                rule_sets = [{"weight": last_weight, "reps": min(top, best + 1)}]
            elif feel == "hard":
                allow_group = False
            sessions = await progress.load_streak(
                user_id, slug, last_weight, top if last_weight > 0 else best
            )
            if feel == "easy":
                sessions = max(sessions, progress.PROGRESSION_SESSIONS)
            step = progress.next_plan(
                profile.goal, slot.exercise.equipment, rule_sets,
                allow_increase=allow_group, sessions=sessions,
            )
            weight = step["weight"]
            # две неудачи именно по весу — временно снижаем нагрузку
            if reasons.get("weight", 0) >= 2 and weight > 0:
                weight = max(0.0, weight - progress._step_for(slot.exercise.equipment))
            weights[slug] = {
                "label": planner.format_weight(weight, slot.exercise.equipment),
                "reps": None if step["bodyweight"] else step["reps"],
            }
    return weights


async def _plan_index(profile: "profiles.Profile", total: int) -> int:
    """Текущий день: сохранённый курсор или следующий по журналу."""
    if 0 <= profile.day_cursor < total:
        return profile.day_cursor
    return await progress.next_day_index(profile.user_id, total)


def _plan_markup(index: int) -> InlineKeyboardMarkup:
    """Кнопки для текущего дня плана."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Выполнил", callback_data=f"wk:done:{index}"),
                InlineKeyboardButton(text="✍️ Детали", callback_data=f"wk:day:{index}"),
            ],
            [
                InlineKeyboardButton(text="🟡 Частично", callback_data=f"wk:part:{index}"),
                InlineKeyboardButton(text="😕 Не смог", callback_data=f"wk:none:{index}"),
            ],
            [
                InlineKeyboardButton(text="⏭ Пропустить день", callback_data=f"wk:skipday:{index}"),
                InlineKeyboardButton(text="📅 Вся неделя", callback_data="wk:week"),
            ],
            [
                InlineKeyboardButton(text="📈 Прогресс", callback_data="wk:report"),
                InlineKeyboardButton(text="📅 История", callback_data="wk:history"),
            ],
            [
                InlineKeyboardButton(text="📋 Детали", callback_data="wk:details"),
                InlineKeyboardButton(text="❓ Как подобрать вес", callback_data="guide:weight"),
            ],
            [
                InlineKeyboardButton(text="⏰ Напоминания", callback_data="rm:menu"),
                InlineKeyboardButton(text="✏️ Изменить анкету", callback_data="pf:edit"),
            ],
        ]
    )


async def _show_plan(message: Message, profile: "profiles.Profile") -> None:
    """Показывает только следующий день: план выдаётся по одному шагу."""
    plan = planner.build(profile)
    if not plan.days:
        await message.answer(plan.note)
        return

    user_id = message.from_user.id if message.from_user else message.chat.id
    index = await _plan_index(profile, len(plan.days))
    if profile.day_cursor != index:
        profile = replace(profile, day_cursor=index)
        await profiles.save(profile)
    week = await progress.week_state(user_id, len(plan.days))
    weights = await _plan_weights(user_id, profile, plan, week)
    weak = {group for group, _count in await progress.weak_groups(user_id)}
    breakdown = await progress.breakdown(user_id)
    pain = {group for group, reasons in breakdown.items() if reasons.get("pain")}

    await message.answer(
        planner.render(profile, plan, weights, deload=week["deload"],
                       weak_groups=weak, pain_groups=pain, only_day=index),
        reply_markup=_plan_markup(index),
    )


async def _start_profile(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Соберу план под вас. Шаг 1 — цель:",
        reply_markup=_kb(profiles.GOALS, "pf:goal:"),
    )


def _limits_keyboard(selected: set) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=("✅ " if code in selected else "▫️ ") + title,
            callback_data=f"pf:lim:{code}",
        )]
        for code, title in profiles.LIMITATIONS.items()
    ]
    rows.append([InlineKeyboardButton(text="Готово →", callback_data="pf:lim:done")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _abort_form(message: Message, state: FSMContext) -> bool:
    """Если во время анкеты нажали кнопку меню или команду — сбрасываем её."""
    text = (message.text or "").strip()
    if text.startswith("/") or text in MENU_TEXTS:
        await state.clear()
        await message.answer("Анкета сброшена. Начните заново: «📋 Мой план».")
        return True
    return False


# ---------------------------------------------------------------------------
# Калории и БЖУ
# ---------------------------------------------------------------------------
AGE_OPTIONS = {
    22: "18–25 лет",
    30: "26–35 лет",
    40: "36–45 лет",
    50: "46–50 лет",
}


def _make_profile(user_id: int, data: dict, existing=None) -> "profiles.Profile":
    """Собирает профиль из ответов анкеты, сохраняя пол и возраст, если они были."""
    return profiles.Profile(
        user_id=user_id,
        height=int(data.get("height", 0)),
        weight=int(data.get("weight", 0)),
        experience=str(data.get("experience", "novice")),
        days=int(data.get("days", 3)),
        minutes=int(data.get("minutes", 45)),
        goal=str(data.get("goal", "tone")),
        equipment=str(data.get("equipment", "gym")),
        limitations=",".join(data.get("limits") or []),
        sex=existing.sex if existing else "",
        age=existing.age if existing else 0,
        activity=str(data.get("activity", existing.activity if existing else "")),
    )


async def _show_calories(message: Message, profile: "profiles.Profile") -> None:
    result = calories.compute(profile)
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✏️ Изменить пол и возраст", callback_data="cal:edit")
        ]]
    )
    await message.answer(calories.render(profile, result), reply_markup=markup)


# ---------------------------------------------------------------------------
# Дневник питания
# ---------------------------------------------------------------------------
MEAL_RE = re.compile(r"^(?P<name>.*?)[\s,]*?(?P<grams>\d{1,4})\s*(?:г|гр|грамм)?\.?$", re.IGNORECASE)


def _diary_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить", callback_data="dr:add")],
            [
                InlineKeyboardButton(text="↩️ Удалить последнее", callback_data="dr:undo"),
                InlineKeyboardButton(text="🧹 Очистить", callback_data="dr:clear"),
            ],
        ]
    )


async def _diary_text(user_id: int) -> str:
    rows = await diary.items(user_id)
    totals = diary.totals(rows)
    profile = await profiles.get(user_id)

    target = None
    if profile is not None and profile.has_body_data and profile.activity:
        target = calories.compute(profile).target

    day = diary.today()
    lines = [
        f"<b>Дневник · {day[8:10]}.{day[5:7]}</b>",
        f"Съедено: <b>{totals['kcal']:.0f}</b> ккал · Б {totals['protein']:.0f} · "
        f"Ж {totals['fat']:.0f} · У {totals['carbs']:.0f}",
    ]
    if target:
        left = target - totals["kcal"]
        if left >= 0:
            lines.append(f"Норма: {target} ккал · осталось {left:.0f}")
        else:
            lines.append(f"Норма: {target} ккал · перебор {abs(left):.0f}")
    else:
        lines.append("Норма не рассчитана: заполните анкету и откройте «🧮 Калории».")

    lines.append("")
    if rows:
        start = max(0, len(rows) - 10)
        if start:
            lines.append(f"Показаны последние 10 из {len(rows)}:")
        for number, row in enumerate(rows[start:], start=start + 1):
            lines.append(f"{number}. {row['name']} {row['grams']:.0f} г — {row['kcal']:.0f} ккал")
    else:
        lines.append("Пока пусто. Нажмите «➕ Добавить».")
    return "\n".join(lines)


async def _show_diary(message: Message, user_id: int) -> None:
    await message.answer(await _diary_text(user_id), reply_markup=_diary_keyboard())


@pay_router.message(F.text == BTN_APP)
@pay_router.message(Command("app"))
async def cmd_app(message: Message, state: FSMContext) -> None:
    await state.clear()
    url = ctx.settings.webapp_url
    if not url:
        await message.answer(
            "Мини-апп ещё не подключён: задайте <code>WEBAPP_URL</code> в панели "
            "и сделайте Redeploy."
        )
        return
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="Открыть приложение", web_app=WebAppInfo(url=url))
        ]]
    )
    await message.answer(
        "В приложении: план тренировок, упражнения с техникой, дневник питания и калории.",
        reply_markup=markup,
    )


# ---------------------------------------------------------------------------
# Прогресс: запись тренировок и отчёт
# ---------------------------------------------------------------------------
PARTIAL_REASONS = {
    "reps": "не хватило повторений",
    "weight": "не осилил вес",
    "pain": "дискомфорт или боль",
}


def _partial_keyboard(day, selected: set) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=("✅ " if slot.exercise.slug in selected else "") + slot.exercise.name_ru,
            callback_data=f"part:t:{slot.exercise.slug}",
        )]
        for slot in day.slots
    ]
    rows.append([InlineKeyboardButton(text="Готово →", callback_data="part:next")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _progress_report(user_id: int) -> str:
    rows = await progress.history(user_id, 28)
    total = await progress.count(user_id)
    weak = await progress.weak_groups(user_id)
    if not rows:
        text = ("<b>Прогресс</b>\n\nПока пусто. Запишите первую тренировку — "
                "и здесь появится динамика рабочих весов.")
        if weak:
            text += "\n\nОтстают: " + ", ".join(f"{group} ({count})" for group, count in weak[:3])
        return text

    grouped: Dict[str, List] = {}
    for row in rows:
        grouped.setdefault(row["slug"], []).append(row)

    week = await progress.week_state(user_id, 0)
    header = f"<b>Прогресс</b>\nТренировок записано: {total}"
    if weak:
        header += "\nОтстают: " + ", ".join(f"{group} ({count})" for group, count in weak[:3])
    if week["done"]:
        header += f"\nНа этой неделе отмечено: {week['done']}"
    lines = [header + "\n"]
    items = []
    for slug, history in grouped.items():
        ex = exercises.by_slug(slug)
        if ex is None:
            continue
        first = float(history[0]["weight"])
        last = float(history[-1]["weight"])
        items.append((last - first, ex.name_ru, first, last, history[-1]["done_on"]))

    items.sort(reverse=True)
    for delta, name, first, last, day in items[:8]:
        if first <= 0:
            lines.append(f"• {name}: свой вес, последний раз {day[8:10]}.{day[5:7]}")
        elif abs(delta) < 0.01:
            lines.append(f"• {name}: {last:g} кг (без изменений)")
        else:
            sign = "+" if delta > 0 else "−"
            lines.append(f"• {name}: {first:g} → {last:g} кг ({sign}{abs(delta):g})")
    return "\n".join(lines)


async def _history_text(user_id: int) -> str:
    data = await progress.history_weeks(user_id, 8)
    weeks = data["weeks"]
    if not weeks:
        return ("<b>История</b>\n\nПока пусто: запишите первую тренировку, "
                "и здесь появится стаж по неделям.")

    lines = [
        "<b>История</b>",
        f"Стаж: {data['experience']} нед. · тренировок: {data['total']}",
    ]
    if data["streak"]:
        lines.append(f"Серия: {data['streak']} нед. подряд")

    breakdown = await progress.breakdown(user_id)
    if breakdown:
        names = {"reps": "не хватило повторений", "weight": "не осилил вес",
                 "pain": "дискомфорт", "unknown": "без уточнения"}
        lines.append("")
        for group, reasons in list(breakdown.items())[:3]:
            parts = ", ".join(
                f"{names.get(reason, reason)} ×{count}" for reason, count in reasons.items()
            )
            lines.append(f"{group}: {parts}")

    lines.append("")

    for item in weeks:
        marks = []
        if item["done"]:
            marks.append(f"✅ {item['done']}")
        if item["partial"]:
            marks.append(f"🟡 {item['partial']}")
        if item["skipped"]:
            marks.append(f"😕 {item['skipped']}")
        if not marks:
            marks.append("— пусто")
        suffix = " · разгрузка" if item["deload"] and item["week"] % 4 == 0 else ""
        lines.append(f"Неделя {item['week']}: " + " · ".join(marks) + suffix)
    return "\n".join(lines)


DETAILS_PAGE = 10


def _details_markup(next_offset: int, has_more: bool):
    if not has_more:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Показать ещё", callback_data=f"wk:details:{next_offset}")
    ]])


async def _details_text(user_id: int, offset: int = 0):
    items = await progress.day_details(user_id, DETAILS_PAGE + 1, offset)
    has_more = len(items) > DETAILS_PAGE
    items = items[:DETAILS_PAGE]
    if not items:
        return ("<b>Детали по дням</b>\n\nБольше записей нет.", False)

    status = {"done": "✅ сделано", "partial": "🟡 частично", "skip": "😕 пропуск"}
    reason_names = {"reps": "не хватило повторений", "weight": "не осилил вес",
                    "pain": "дискомфорт", "unknown": "без уточнения"}

    lines = ["<b>Детали по дням</b>", ""]
    for item in items:
        day = item["date"]
        label = f"{day[8:10]}.{day[5:7]} · День {item['day_index'] + 1} · {status.get(item['status'], '—')}"
        if item["reasons"]:
            parts = []
            for group, reasons in list(item["reasons"].items())[:2]:
                inner = ", ".join(f"{reason_names.get(r, r)} ×{c}" for r, c in reasons.items())
                parts.append(f"{group}: {inner}")
            label += " · " + "; ".join(parts)
        lines.append(label)
    return "\n".join(lines), has_more


WEIGHT_GUIDE = (
    "<b>Как подобрать стартовый вес</b>\n\n"
    "• штанга — примерно 20 % веса тела;\n"
    "• гантели — около 10 % на руку (в записи указывайте вес одной гантели);\n"
    "• тренажёры — самый лёгкий вес, где чувствуется сопротивление.\n\n"
    "Ориентир: последние 2 повторения должны даваться тяжело, но без потери "
    "техники. Если слишком легко — прибавьте 10–20 % на следующей тренировке.\n\n"
    "<i>Это ориентир, а не назначение. При боли в суставах или сомнениях "
    "начните с меньшего веса.</i>"
)


def _weight_label(weight: float, equipment: str) -> str:
    return "вес тела" if weight <= 0 else planner.format_weight(weight, equipment)


def _editor_markup(day, draft) -> InlineKeyboardMarkup:
    rows = []
    for i, slot in enumerate(day.slots, 1):
        slug = slot.exercise.slug
        item = draft.get(slug, {})
        rows.append([
            InlineKeyboardButton(text=f"{i}. {slot.exercise.name_ru}"[:30], callback_data=f"ed:ex:{slug}"),
            InlineKeyboardButton(text=f"{item.get('sets', slot.sets)} подх.", callback_data=f"ed:sets:{slug}"),
            InlineKeyboardButton(text=f"{item.get('reps', '—')} раз", callback_data=f"ed:reps:{slug}"),
        ])
    rows.append([
        InlineKeyboardButton(text="✅ Записать", callback_data="ed:save"),
        InlineKeyboardButton(text="✖️ Отмена", callback_data="ed:cancel"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _editor_text(day, draft) -> str:
    lines = [
        f"<b>День · {day.title}</b>",
        "Настройте, что получилось. Нажмите на название, чтобы заменить упражнение, "
        "на подходы или повторения — чтобы поправить цифры.",
        "",
    ]
    for i, slot in enumerate(day.slots, 1):
        slug = slot.exercise.slug
        item = draft.get(slug, {})
        lines.append(
            f"{i}. {slot.exercise.name_ru} — {item.get('sets', slot.sets)} подхода по "
            f"{item.get('reps', '—')} повторений · {_weight_label(item.get('weight', 0), slot.exercise.equipment)}"
        )
    return "\n".join(lines)


async def _editor_refresh(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    index = int(data.get("ed_day", 0))
    draft = data.get("draft") or {}
    if callback.from_user is None or callback.message is None:
        return
    profile = await profiles.get(callback.from_user.id)
    if profile is None:
        return
    plan = planner.build(profile)
    if index >= len(plan.days):
        return
    day = plan.days[index]
    try:
        await callback.message.edit_text(
            _editor_text(day, draft), reply_markup=_editor_markup(day, draft)
        )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Напоминания о тренировках
# ---------------------------------------------------------------------------
WEEKDAY_NAMES = {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб", 7: "Вс"}
TIME_OPTIONS = ["07:00", "09:00", "12:00", "18:00", "19:00", "21:00"]


def _remind_text(profile: "profiles.Profile") -> str:
    if not profile.has_reminders:
        return ("<b>Напоминания</b>\n\nПока выключены. Выберите дни и время — "
                "бот напишет в эти дни с планом тренировки.")
    days = ", ".join(WEEKDAY_NAMES.get(d, str(d)) for d in profile.weekdays)
    return f"<b>Напоминания</b>\n\nСейчас: {days} в {profile.workout_time}"


def _remind_markup(profile: "profiles.Profile") -> InlineKeyboardMarkup:
    selected = set(profile.weekdays)
    day_buttons = [
        InlineKeyboardButton(
            text=("✅" if d in selected else "") + WEEKDAY_NAMES[d],
            callback_data=f"rm:day:{d}",
        )
        for d in WEEKDAY_NAMES
    ]
    rows = [day_buttons[:4], day_buttons[4:]]
    rows.append([
        InlineKeyboardButton(
            text=("• " if t == profile.workout_time else "") + t,
            callback_data=f"rm:time:{t}",
        )
        for t in TIME_OPTIONS[:3]
    ])
    rows.append([
        InlineKeyboardButton(
            text=("• " if t == profile.workout_time else "") + t,
            callback_data=f"rm:time:{t}",
        )
        for t in TIME_OPTIONS[3:]
    ])
    rows.append([InlineKeyboardButton(text="🔕 Выключить", callback_data="rm:off")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_reminders(message: Message, user_id: int) -> None:
    profile = await profiles.get(user_id)
    if profile is None:
        await message.answer("Сначала соберите план: 📋 Мой план")
        return
    await message.answer(_remind_text(profile), reply_markup=_remind_markup(profile))


async def _send_workout_reminders(bot: Bot) -> None:
    tz = ZoneInfo(ctx.settings.timezone)
    now = datetime.now(tz)
    today = now.strftime("%Y-%m-%d")
    weekday = now.isoweekday()

    for profile in await profiles.with_reminders():
        if weekday not in profile.weekdays:
            continue
        try:
            hour, minute = (int(x) for x in profile.workout_time.split(":"))
            scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except (ValueError, AttributeError):
            continue
        # Допускаем опоздание до 30 минут: цикл может проснуться не в ту секунду
        if now < scheduled or (now - scheduled) > timedelta(minutes=30):
            continue
        if profile.last_reminder == today:
            continue
        if not await subs.has_access(profile.user_id):
            continue

        plan = planner.build(profile)
        if not plan.days:
            continue

        markup = None
        if ctx.settings.webapp_url:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="📱 Открыть приложение",
                    web_app=WebAppInfo(url=ctx.settings.webapp_url),
                )
            ]])
        try:
            await bot.send_message(
                profile.user_id,
                "Пора на тренировку 🏋️\n\n"
                "План и отметка подходов — в приложении. "
                "Загляните, чтобы не терять серию.",
                reply_markup=markup,
            )
        except Exception:  # noqa: BLE001
            logger.warning("Не смог отправить напоминание о тренировке %s", profile.user_id)
            continue
        await profiles.mark_reminder(profile.user_id, today)
        logger.info("Напоминание о тренировке отправлено: %s", profile.user_id)


async def _send_weight_reminders(bot: Bot) -> None:
    tz = ZoneInfo(ctx.settings.timezone)
    today = datetime.now(tz).date()

    for profile in await profiles.with_weight_reminders():
        if not await subs.has_access(profile.user_id):
            continue
        series = await progress.weight_series(profile.user_id, 3650)
        last_date = None
        if series:
            try:
                last_date = datetime.strptime(series[-1]["date"], "%Y-%m-%d").date()
            except ValueError:
                last_date = None
        if last_date is not None and (today - last_date).days < 14:
            continue
        if profile.last_weight_reminder == today.strftime("%Y-%m-%d"):
            continue

        markup = None
        if ctx.settings.webapp_url:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="Открыть приложение", web_app=WebAppInfo(url=ctx.settings.webapp_url)
                )
            ]])
        try:
            await bot.send_message(
                profile.user_id,
                "Пора взвеситься 🧭\n\n"
                "Прошло больше двух недель с последнего взвешивания. "
                "Лучше утром натощак — так тренд будет честнее.",
                reply_markup=markup,
            )
        except Exception:  # noqa: BLE001
            logger.warning("Не смог отправить напоминание о весе %s", profile.user_id)
            continue

        await profiles.mark_weight_reminder(profile.user_id, today.strftime("%Y-%m-%d"))
        logger.info("Напоминание о весе отправлено: %s", profile.user_id)


async def _weight_loop(bot: Bot) -> None:
    await asyncio.sleep(150)
    while True:
        try:
            await _send_weight_reminders(bot)
        except Exception:  # noqa: BLE001
            logger.exception("Сбой в цикле напоминаний о весе")
        await asyncio.sleep(6 * 60 * 60)


async def _workout_loop(bot: Bot) -> None:
    await asyncio.sleep(30)
    while True:
        try:
            await _send_workout_reminders(bot)
        except Exception:  # noqa: BLE001
            logger.exception("Сбой в цикле напоминаний о тренировках")
        await asyncio.sleep(60)


@router.errors()
async def on_error(event: ErrorEvent) -> bool:
    """Глобальный перехват: логируем и не даём боту упасть."""
    logger.error("Необработанная ошибка апдейта: %s", event.exception, exc_info=event.exception)
    return True


# ---------------------------------------------------------------------------
# Подписка: триал и оплата переводом
# ---------------------------------------------------------------------------
def _sub_screen(status: "subs.Status", coupon: "coupons.Coupon | None" = None) -> tuple:
    """Текст и кнопки экрана подписки для текущего статуса."""
    lines = ["<b>Подписка</b>", ""]

    if status.kind == "paid":
        lines.append(f"Доступ активен до {status.paid_until:%d.%m.%Y}, осталось {status.days_left} дн.")
    elif status.kind == "trial":
        lines.append(f"Пробный период до {status.trial_ends_at:%d.%m.%Y}, осталось {status.days_left} дн.")
    elif status.kind == "expired":
        lines.append("Срок доступа закончился. План и дневник сохранены, доступны только для чтения.")
    else:
        lines.append("Доступ не активирован.")

    rows = []
    if not status.trial_used and not status.active:
        rows.append([
            InlineKeyboardButton(
                text=f"Попробовать {subs.TRIAL_DAYS} дней бесплатно",
                callback_data="sub:trial",
            )
        ])
    if orders.PAYMENT_MODE == "card" and orders.CARD_NUMBER:
        manual = True
    else:
        manual = bool(orders.PAYMENT_LINK or orders.qr_file())
    action = "Продлить" if status.active else "Оформить"

    if coupon is not None and coupon.active:
        lines.extend([
            "",
            f"🎁 Купон <b>{coupon.code}</b>: −{coupon.percent}% на первую оплату, "
            f"действует до {coupon.expires_at:%d.%m}.",
        ])

    if orders.PAYMENT_MODE == "stars":
        for plan in orders.PLANS:
            discount = coupon.percent if coupon is not None and coupon.active else 0
            stars = orders.final_stars(plan.stars, discount)
            rows.append([
                InlineKeyboardButton(
                    text=f"{action} {plan.label} · {stars} ⭐",
                    callback_data=f"sub:buy:{plan.id}",
                )
            ])
        lines.extend([
            "",
            "<i>Оплата через Telegram Stars. Доступ включится автоматически "
            "после оплаты.</i>",
            "<i>Если Telegram пишет «provider account invalid» — сначала "
            "пополните звёзды в «Настройки → Мои звёзды» или через @PremiumBot, "
            "затем откройте счёт снова.</i>",
        ])
        if status.active:
            lines.extend([
                "<i>Оплата заранее добавляет дни к текущей дате окончания, "
                "ничего не сгорает.</i>",
            ])
    elif manual:
        for plan in orders.PLANS:
            price = plan.price
            if coupon is not None and coupon.active:
                price = orders.final_price(price, coupon.percent)
            rows.append([
                InlineKeyboardButton(
                    text=f"{action} {plan.label} · {price:.0f} ₽",
                    callback_data=f"order:new:{plan.id}",
                )
            ])
        if status.active:
            lines.extend([
                "",
                "<i>Оплата заранее добавляет дни к текущей дате окончания, "
                "ничего не сгорает.</i>",
            ])
    else:
        lines.extend(["", "<i>Оплата пока недоступна — реквизиты не заданы.</i>"])

    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    return "\n".join(lines), markup


@pay_router.message(Command("sub"))
async def cmd_sub(message: Message) -> None:
    status = await subs.get_status(message.from_user.id)
    # Старые пользователи и владелец могли не получать купон на /start
    try:
        await coupons.ensure(message.from_user.id)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось выдать купон в /sub")
    coupon = await coupons.active(message.from_user.id)
    text, markup = _sub_screen(status, coupon)
    await message.answer(text, reply_markup=markup)


@pay_router.message(Command("paysupport"))
async def cmd_paysupport(message: Message) -> None:
    contact = os.getenv("SUPPORT_CONTACT", "").strip() or "владельцу бота"
    await message.answer(f"Вопросы по оплате и возвратам: {contact}")


@pay_router.callback_query(F.data == "sub:trial")
async def cb_sub_trial(callback: CallbackQuery) -> None:
    try:
        status = await subs.start_trial(callback.from_user.id)
        await callback.answer(f"Пробный период активирован на {subs.TRIAL_DAYS} дней")
    except subs.TrialAlreadyUsed:
        status = await subs.get_status(callback.from_user.id)
        await callback.answer("Пробный период уже был использован", show_alert=True)

    coupon = await coupons.active(callback.from_user.id)
    text, markup = _sub_screen(status, coupon)
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except Exception:  # noqa: BLE001 — сообщение могло устареть
            logger.debug("Не удалось обновить экран подписки")


@pay_router.callback_query(F.data.startswith("sub:buy:"))
async def cb_sub_buy(callback: CallbackQuery) -> None:
    """Выставляет счёт Telegram Stars на выбранный тариф."""
    plan_id = (callback.data or "").split(":")[-1]
    plan = next((item for item in orders.PLANS if item.id == plan_id), None)
    if plan is None or plan.stars <= 0:
        await callback.answer("Тариф недоступен", show_alert=True)
        return

    try:
        await coupons.ensure(callback.from_user.id)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось выдать купон перед счётом")
    coupon = await coupons.active(callback.from_user.id)
    discount = coupon.percent if coupon is not None and coupon.active else 0
    code = coupon.code if coupon is not None and coupon.active else ""
    stars = orders.final_stars(plan.stars, discount)
    payload = f"stars:{callback.from_user.id}:{plan.id}:{discount}:{code}"
    try:
        await callback.bot.send_invoice(
            chat_id=callback.from_user.id,
            title=f"Подписка {plan.label}",
            description=f"Доступ к плану тренировок, дневнику и прогрессу на {plan.days} дней.",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"Подписка {plan.label}", amount=stars)],
            start_parameter=f"sub-{plan.id}",
        )
        await callback.answer()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось выставить счёт Stars")
        await callback.answer("Не удалось создать счёт, попробуйте позже", show_alert=True)


def _invoice_parts(payload: str):
    parts = (payload or "").split(":", 4)
    if len(parts) != 5 or parts[0] != "stars":
        return None
    try:
        return int(parts[1]), parts[2], int(parts[3]), parts[4]
    except ValueError:
        return None


@pay_router.pre_checkout_query()
async def pre_checkout_stars(query: PreCheckoutQuery) -> None:
    parsed = _invoice_parts(query.invoice_payload or "")
    plan = next((item for item in orders.PLANS if parsed and item.id == parsed[1]), None)
    if (
        parsed is None
        or plan is None
        or query.currency != "XTR"
        or parsed[0] != query.from_user.id
        or query.total_amount != orders.final_stars(plan.stars, parsed[2])
    ):
        await query.answer(
            ok=False,
            error_message="Счёт устарел. Откройте /sub и попробуйте снова.",
        )
        return
    await query.answer(ok=True)


@pay_router.message(F.successful_payment)
async def on_stars_paid(message: Message) -> None:
    payment: SuccessfulPayment = message.successful_payment
    parsed = _invoice_parts(payment.invoice_payload or "")
    plan = next((item for item in orders.PLANS if parsed and item.id == parsed[1]), None)
    if parsed is None or plan is None or parsed[0] != message.from_user.id:
        logger.error("Stars: непонятный платёж payload=%s", payment.invoice_payload)
        await message.answer("Оплата получена, но не удалось определить тариф. Напишите в поддержку.")
        return

    try:
        status = await subs.add_paid_days(
            message.from_user.id, plan.days, payment.telegram_payment_charge_id,
            payment.total_amount,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Stars: не удалось активировать подписку")
        await message.answer("Оплата прошла, но доступ не активировался. Напишите в поддержку.")
        return

    if parsed[3]:
        try:
            await coupons.mark_used(message.from_user.id)
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось погасить купон после оплаты")

    until = status.paid_until.strftime("%d.%m.%Y") if status.paid_until else "—"
    markup = None
    if ctx.settings.webapp_url:
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="📱 Открыть приложение",
                web_app=WebAppInfo(url=ctx.settings.webapp_url),
            )
        ]])
    await message.answer(
        f"✅ Оплата получена! Подписка активна до {until}.",
        reply_markup=markup,
    )
    for owner_id in ctx.settings.owner_ids:
        try:
            await message.bot.send_message(
                owner_id,
                f"⭐ Оплата Stars: {payment.total_amount} ⭐\n"
                f"Пользователь: {message.from_user.id}\n"
                f"Тариф: {plan.label} ({plan.days} дн.)",
            )
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось уведомить владельца об оплате Stars")


# ---------------------------------------------------------------------------
# Заявки на оплату переводом (QR СБП или карта)
# ---------------------------------------------------------------------------
def _order_text(order: "orders.Order") -> str:
    tz = ZoneInfo(ctx.settings.timezone)
    until = order.expires_at.astimezone(tz).strftime("%H:%M")
    lines = [
        f"<b>Заказ #{order.short}</b>",
        "",
        f"Сумма: <b>{order.amount_str} ₽</b> (переведите ровно столько)",
        *(
            [f"Скидка {order.discount}% по купону {order.coupon}: "
             f"обычная цена {order.base_amount:.0f} ₽"]
            if order.discount else []
        ),
        f"Заявка действует до {until} по МСК, потом её нужно оформлять заново.",
        "",
    ]
    if orders.PAYMENT_MODE == "card" and orders.CARD_NUMBER:
        lines += [
            "Перевод на карту:",
            f"<code>{html.escape(orders.CARD_NUMBER)}</code>",
            f"Получатель: {html.escape(orders.CARD_HOLDER or '—')}",
        ]
        if orders.PAYMENT_LINK:
            lines += ["", f"Либо по ссылке: {html.escape(orders.PAYMENT_LINK)}"]
    else:
        if orders.PAYMENT_LINK:
            lines.append("Оплата по СБП: нажмите кнопку «Оплатить по СБП» ниже.")
        else:
            lines.append("Оплата по СБП: отсканируйте QR ниже.")
    lines += ["", "Копейки в сумме — это номер заказа, по ним я найду ваш перевод."]
    return "\n".join(lines)


def _order_keyboard(order: "orders.Order") -> InlineKeyboardMarkup:
    rows = []
    # Ссылку СБП Telegram открывает в приложении банка — картинка не обязательна
    if orders.PAYMENT_MODE != "card" and orders.PAYMENT_LINK:
        rows.append([InlineKeyboardButton(text="💳 Оплатить по СБП", url=orders.PAYMENT_LINK)])
    rows.append([InlineKeyboardButton(text="✅ Я оплатил", callback_data=f"order:paid:{order.id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _notify_owner(order: "orders.Order", user, bot: Bot) -> None:
    """Отправляет владельцу заявку на подтверждение."""
    owners = ctx.settings.owner_ids
    if not owners:
        logger.warning("OWNER_ID не задан — заявку #%s некому подтверждать", order.short)
        return

    who = f"@{user.username}" if user.username else user.full_name
    text = (
        f"💰 <b>Заявка #{order.short}</b>\n"
        f"Сумма: <b>{order.amount_str} ₽</b>\n"
        + (
            f"Скидка {order.discount}% по купону {order.coupon} "
            f"(обычная цена {order.base_amount:.0f} ₽)\n"
            if order.discount else ""
        )
        + f"Пользователь: {html.escape(who)} (id {order.user_id})\n"
        f"Срок: {order.days} дн.\n\n"
        "Проверьте перевод в выписке и подтвердите."
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"order:ok:{order.id}"),
            InlineKeyboardButton(text="✖️ Отклонить", callback_data=f"order:no:{order.id}"),
        ]]
    )
    for owner_id in owners:
        try:
            await bot.send_message(owner_id, text, reply_markup=markup)
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось отправить заявку владельцу %s", owner_id)


async def _send_db_backup(bot: Bot, note: str = "") -> None:
    """Отправляет копию базы владельцу. Сбой бэкапа не должен ломать сценарий."""
    owners = ctx.settings.owner_ids
    if not owners:
        return
    try:
        path = await backup.make_backup()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось сделать бэкап базы")
        return
    if path is None:
        return
    for owner_id in owners:
        try:
            await bot.send_document(owner_id, FSInputFile(path), caption=note or "Бэкап базы")
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось отправить бэкап владельцу %s", owner_id)


async def _send_subscription_reminders(bot: Bot) -> None:
    """Напоминает за 3 дня до конца подписки или триала."""
    try:
        items = await subs.due_reminders(3)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось получить список напоминаний")
        return

    for item in items:
        until = item["until"].strftime("%d.%m")
        if item["kind"] == "paid":
            text = (
                f"Подписка заканчивается {until} — осталось {item['days_left']} дн.\n"
                "Продлить можно заранее: дни добавятся к текущему сроку, ничего не сгорает."
            )
        else:
            text = (
                f"Пробный период заканчивается {until} — осталось {item['days_left']} дн.\n"
                "Оформить подписку можно в любой момент."
            )

        markup = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="Открыть подписку", callback_data="sub:menu")
            ]]
        )
        try:
            await bot.send_message(item["user_id"], text, reply_markup=markup)
        except Exception:  # noqa: BLE001 — пользователь мог заблокировать бота
            logger.warning("Не смог отправить напоминание %s", item["user_id"])
            continue

        await subs.mark_reminder(item["user_id"], item["kind"], item["until_iso"])
        logger.info("Напоминание отправлено: user=%s, %s", item["user_id"], item["kind"])


async def _reminder_loop(bot: Bot) -> None:
    await asyncio.sleep(60)  # даём боту подняться
    while True:
        await _send_subscription_reminders(bot)
        await asyncio.sleep(6 * 60 * 60)


async def _daily_backup(bot: Bot) -> None:
    while True:
        await asyncio.sleep(24 * 60 * 60)
        await _send_db_backup(bot, "Ежедневный бэкап базы")


@pay_router.callback_query(F.data.startswith("order:new"))
async def cb_order_new(callback: CallbackQuery) -> None:
    if orders.PAYMENT_MODE == "stars":
        await callback.answer("Оплата теперь через Telegram Stars — откройте /sub", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    plan = orders.get_plan(parts[2] if len(parts) > 2 else "1m")
    coupon = await coupons.active(callback.from_user.id)
    already = False
    try:
        order = await orders.create_order(
            callback.from_user.id,
            plan.days,
            plan.price,
            coupon.percent if coupon else 0,
            coupon.code if coupon else "",
        )
        already = False
    except orders.OrderExists as exc:
        order = exc.order
        already = True
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось создать заявку")
        await callback.answer("Не получилось создать заявку, попробуйте позже", show_alert=True)
        return

    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    text = _order_text(order)
    try:
        qr = orders.qr_file()
        if orders.PAYMENT_MODE != "card" and qr is not None:
            await callback.bot.send_photo(
                chat_id,
                FSInputFile(qr),
                caption=text,
                reply_markup=_order_keyboard(order),
            )
        else:
            await callback.bot.send_message(chat_id, text, reply_markup=_order_keyboard(order))
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось отправить реквизиты")
        await callback.answer("Не получилось отправить реквизиты", show_alert=True)
        return
    if already:
        await callback.answer("У вас уже есть активная заявка", show_alert=True)
    else:
        await callback.answer()


@pay_router.callback_query(F.data.startswith("order:paid:"))
async def cb_order_paid(callback: CallbackQuery) -> None:
    try:
        order_id = int((callback.data or "").split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Некорректная заявка", show_alert=True)
        return

    current = await orders.get(order_id)
    if current is not None and current.status == orders.STATUS_WAITING:
        await callback.answer("Заявка уже на проверке, ждите подтверждения", show_alert=True)
        return

    try:
        order = await orders.mark_paid(order_id, callback.from_user.id)
    except orders.OrderExpired:
        await callback.answer("Заявка истекла. Оформите новую: /sub", show_alert=True)
        return
    except orders.OrderNotFound:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    if order.status == orders.STATUS_PAID:
        await callback.answer("Эта заявка уже подтверждена", show_alert=True)
        return

    await callback.answer("Передал на проверку, доступ открою после подтверждения")
    await _notify_owner(order, callback.from_user, callback.bot)


@router.callback_query(F.data.startswith("order:ok:"))
async def cb_order_approve(callback: CallbackQuery) -> None:
    order_id = int((callback.data or "").split(":")[2])
    order = await orders.get(order_id)
    if order is None:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if order.status == orders.STATUS_PAID:
        await callback.answer("Заявка уже подтверждена", show_alert=True)
        return
    if order.status == orders.STATUS_REJECTED:
        await callback.answer("Заявка уже отклонена", show_alert=True)
        return

    # Сначала продлеваем доступ, потом закрываем заявку: если запись в БД
    # сорвётся, заявка останется активной и подтверждение можно повторить.
    status = await subs.add_paid_days(
        order.user_id, order.days, charge_id=f"order:{order.id}", amount=int(round(order.amount))
    )
    try:
        order = await orders.review(order_id, callback.from_user.id, approve=True)
        if order.coupon:
            await coupons.mark_used(order.user_id)
    except (orders.OrderNotFound, orders.OrderExpired) as exc:
        await callback.answer(f"Доступ выдан, но заявку закрыть не вышло: {exc}", show_alert=True)
        return
    until = status.paid_until.strftime("%d.%m.%Y") if status.paid_until else "—"

    try:
        await callback.bot.send_message(
            order.user_id, f"Оплата подтверждена ✅ Доступ активен до {until}."
        )
    except Exception:  # noqa: BLE001
        logger.warning("Не смог уведомить пользователя %s", order.user_id)

    if callback.message:
        try:
            await callback.message.edit_text(f"Заявка #{order.short} подтверждена, доступ до {until}.")
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось обновить сообщение заявки")

    await _send_db_backup(callback.bot, f"Бэкап после оплаты #{order.short}")
    await callback.answer("Подтверждено")


@router.callback_query(F.data.startswith("order:no:"))
async def cb_order_reject(callback: CallbackQuery) -> None:
    order_id = int((callback.data or "").split(":")[2])
    try:
        order = await orders.review(order_id, callback.from_user.id, approve=False)
    except (orders.OrderNotFound, orders.OrderExpired) as exc:
        await callback.answer(f"Нельзя отклонить: {exc}", show_alert=True)
        return

    try:
        await callback.bot.send_message(
            order.user_id,
            f"Заявка #{order.short} отклонена: платёж не найден.\n"
            "Если вы точно переводили — напишите в поддержку.",
        )
    except Exception:  # noqa: BLE001
        logger.warning("Не смог уведомить пользователя %s", order.user_id)

    if callback.message:
        try:
            await callback.message.edit_text(f"Заявка #{order.short} отклонена.")
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось обновить сообщение заявки")
    await callback.answer("Отклонено")


# ---------------------------------------------------------------------------
# Бэкап и восстановление базы
# ---------------------------------------------------------------------------
@router.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    """Ручной бэкап: присылает файл базы в этот чат."""
    path = await backup.make_backup()
    if path is None:
        await message.answer("База не найдена — бэкапить нечего.")
        return
    await message.answer_document(FSInputFile(path), caption="Бэкап базы fitbot.db")


@router.message(F.document)
async def on_db_restore(message: Message) -> None:
    """Восстановление базы: перешлите боту файл .db."""
    document = message.document
    if not (document.file_name or "").lower().endswith(".db"):
        await message.answer("Нужен файл базы (.db).")
        return

    buffer = await message.bot.download(document)
    try:
        previous = await backup.restore(buffer.read())
    except ValueError as exc:
        await message.answer(f"Не восстановил: {exc}")
        return

    await message.answer(
        f"База восстановлена ✅ Прежняя сохранена как <code>{previous.name}</code>.\n"
        "Перезапустите бота, чтобы сбросить возможные кеши."
    )


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------
async def _set_commands(bot: Bot) -> None:
    """Публичное меню — всем; админские команды — только владельцу."""
    # В чате только вход в приложение, подписка и помощь — остальное в мини-аппе
    public = [
        BotCommand(command="start", description="Начать"),
        BotCommand(command="app", description="Открыть приложение"),
        BotCommand(command="sub", description="Подписка и пробный период"),
        BotCommand(command="help", description="Справка"),
    ]
    admin = public + [
        BotCommand(command="post", description="Пост на очередную тему"),
        BotCommand(command="topic", description="Пост на заданную тему"),
        BotCommand(command="backup", description="Бэкап базы"),
        BotCommand(command="stats", description="Статистика пользователей"),
        BotCommand(command="newtopics", description="Найти новые темы в интернете"),
    ]
    try:
        await bot.set_my_commands(public)
        for owner_id in ctx.settings.owner_ids:
            try:
                await bot.set_my_commands(
                    admin, scope=BotCommandScopeChat(chat_id=owner_id)
                )
            except Exception:  # noqa: BLE001
                logger.warning("Не удалось выставить команды владельцу %s", owner_id)
    except Exception:  # noqa: BLE001
        logger.warning("Не удалось обновить список команд бота")


async def main() -> None:
    # Логи настраиваем до load_settings(), чтобы предупреждения конфига попали в вывод
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )

    settings = load_settings()
    log_build_info()  # маркер сборки: только теперь у logging есть обработчик
    if settings.owner_ids:
        logger.info("Доступ ограничен владельцем: %s", ", ".join(str(i) for i in settings.owner_ids))
    else:
        logger.error(
            "OWNER_ID не задан — бот откажет всем. Напишите боту любое сообщение, "
            "его id появится в логе в строке «Доступ запрещён»."
        )
    logger.info("Канал для публикации: %s (как пришло из панели: %s)",
                settings.channel_id, os.getenv("CHANNEL_ID", "не задан"))

    bot = Bot(
        token=settings.telegram_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    try:
        me = await bot.get_me()
        logger.info("Токен принят Telegram: @%s", me.username)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "ТОКЕН НЕ ПРИНЯТ TELEGRAM: %s. Проверьте TELEGRAM_TOKEN в панели — "
            "старый или чужой токен означает, что бот не получает сообщения, "
            "а мини-апп отвечает 401.",
            exc,
        )
    dispatcher = Dispatcher()
    dispatcher.include_router(pay_router)   # оплата и /sub — всем
    dispatcher.include_router(router)

    # Ограничение доступа: админские команды только владельцу.
    # Вешаем на роутер, а не на весь Dispatcher, иначе не пройдут платежи.
    router.message.outer_middleware(OwnerOnlyMiddleware())
    router.callback_query.outer_middleware(OwnerOnlyMiddleware())

    # Публичная часть: только подписка, помощь и приложение
    pay_router.message.outer_middleware(MiniAppOnlyMiddleware())
    pay_router.callback_query.outer_middleware(MiniAppOnlyMiddleware())

    ctx.settings = settings
    ctx.ai = DeepSeekClient(settings)
    state_path = os.path.join(
        os.path.dirname(os.path.abspath(os.getenv("DB_PATH", "fitbot.db"))),
        "content_state.json",
    )
    bank_file = discovery.bank_path(os.getenv("DB_PATH", "fitbot.db"))
    ctx.topics_bank = discovery.load_bank(bank_file)
    ctx.state_path = state_path
    ctx.rotation = _build_rotation(state_path, ctx.topics_bank)
    ctx.rotation.mark_fresh([item["topic"] for item in ctx.topics_bank])
    logger.info(
        "Тем в ротации: %s (встроенных %s, из интернета %s)",
        len(topics.TOPICS) + len(ctx.topics_bank), len(topics.TOPICS), len(ctx.topics_bank),
    )

    await _set_commands(bot)

    # Кнопка меню в Telegram открывает мини-апп (если задан публичный URL)
    if settings.webapp_url:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Приложение", web_app=WebAppInfo(url=settings.webapp_url)
                )
            )
        except Exception:  # noqa: BLE001
            logger.warning("Не удалось установить кнопку меню мини-аппа")

    # База пропала (новый контейнер) — предупреждаем владельца, но не падаем
    if not backup.DB_PATH.exists() and settings.owner_ids:
        for owner_id in settings.owner_ids:
            try:
                await bot.send_message(
                    owner_id,
                    "База данных не найдена. Если это не первый запуск — "
                    "перешлите боту последний файл <code>.db</code>, он восстановит подписки.",
                )
            except Exception:  # noqa: BLE001
                logger.debug("Не смог предупредить владельца %s о пустой базе", owner_id)

    # Проверяем канал сразу на старте: иначе «chat not found» всплывёт
    # только в момент автопоста, например в 07:00.
    if settings.channel_id:
        try:
            chat = await bot.get_chat(settings.channel_id)
            logger.info("Канал доступен: %s (@%s), id=%s", chat.title, chat.username, chat.id)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Бот не видит канал %s: %s. Проверьте CHANNEL_ID в панели "
                "(нужен @username или -100…) и права администратора.",
                settings.channel_id, exc,
            )

    logger.info(
        "Мини-апп: порт=%s, URL=%s",
        settings.webapp_port or "выключен (WEBAPP_PORT=0)",
        settings.webapp_url or "не задан (WEBAPP_URL пуст)",
    )

    qr = orders.qr_file()
    if orders.PAYMENT_MODE == "stars":
        logger.info(
            "Оплата: Telegram Stars (XTR), тарифы=%s",
            ", ".join(f"{plan.label}: {plan.stars} ⭐" for plan in orders.PLANS),
        )
    else:
        logger.info(
            "Оплата переводом: режим=%s, ссылка=%s, QR=%s, тарифы=%s, TTL=%s мин",
            orders.PAYMENT_MODE,
            "задана" if orders.PAYMENT_LINK else "НЕ ЗАДАНА",
            qr.name if qr else "файла нет",
            ", ".join(f"{plan.label}: {plan.price:.0f} ₽" for plan in orders.PLANS),
            orders.ORDER_TTL_MINUTES,
        )

    scheduler = None
    if settings.autopost_enabled:
        if settings.channel_id:
            async def scheduled_job() -> None:
                await autopost(bot)

            scheduler = create_scheduler(settings, scheduled_job)

            async def topics_job() -> None:
                try:
                    await refresh_topics()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Не удалось обновить темы: %s", exc)

            scheduler.add_job(
                topics_job,
                trigger=CronTrigger(day_of_week="mon", hour=10, minute=30,
                                    timezone=settings.timezone),
                id="topics-refresh",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            scheduler.start()
            logger.info("Автопостинг включён: %s", describe_schedule(settings))
            for job in scheduler.get_jobs():
                logger.info("Задача %s, следующий запуск: %s", job.id, job.next_run_time)
        else:
            logger.warning("AUTOPOST_ENABLED=true, но CHANNEL_ID не задан — автопостинг выключен")

    topics_task = asyncio.create_task(_topics_warmup()) if settings.autopost_enabled else None
    backup_task = asyncio.create_task(_daily_backup(bot))
    reminder_task = asyncio.create_task(_reminder_loop(bot))
    workout_task = asyncio.create_task(_workout_loop(bot))
    weight_task = asyncio.create_task(_weight_loop(bot))

    if settings.webapp_port:
        try:
            await webapp_api.start(settings)
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось запустить мини-апп на порту %s", settings.webapp_port)

    try:
        logger.info("Бот запущен, жду команды")
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )
    finally:
        if topics_task is not None:
            topics_task.cancel()
        backup_task.cancel()
        reminder_task.cancel()
        workout_task.cancel()
        weight_task.cancel()
        if scheduler is not None:
            scheduler.shutdown(wait=False)
        await bot.session.close()
        await ctx.ai.close()
        logger.info("Бот остановлен")


if __name__ == "__main__":
    _load_pending()
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Остановка по Ctrl+C")
