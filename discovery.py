"""Поиск новых тем: свежие заголовки из интернета + темы от DeepSeek.

Темы канала не должны ходить по кругу. Раз в неделю бот забирает свежие
научно-популярные заголовки (PubMed, Google News), просит модель предложить
новые темы и складывает их в JSON рядом с базой. Ротация использует
встроенные темы плюс этот банк.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Sequence

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; SportBodyLogicBot/1.0)"
TIMEOUT = 12
PUBMED = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NEWS = "https://news.google.com/rss/search"

# Слова, которые не помогают отличить одну тему от другой
_STOP = {
    "как", "что", "почему", "когда", "зачем", "для", "или", "это", "все",
    "при", "без", "после", "перед", "нужно", "можно", "лучше", "самый",
    "самые", "ваш", "ваша", "ваше", "свой", "свои", "тела", "теле",
}


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read()


def _pubmed_sync() -> List[str]:
    try:
        query = urllib.parse.quote(
            "(exercise[Title/Abstract] OR fitness[Title/Abstract] OR strength training[Title/Abstract]) "
            "AND (health[Title/Abstract] OR muscle[Title/Abstract] OR nutrition[Title/Abstract] "
            "OR recovery[Title/Abstract]) NOT (pregnancy[Title/Abstract] OR bariatric[Title/Abstract])"
        )
        search = json.loads(_get(f"{PUBMED}/esearch.fcgi?db=pubmed&term={query}&retmode=json&retmax=15&sort=date"))
        ids = search.get("esearchresult", {}).get("idlist", [])
        if not ids:
            return []
        summary = json.loads(_get(f"{PUBMED}/esummary.fcgi?db=pubmed&id={','.join(ids)}&retmode=json"))
        good = ("exercise", "fitness", "training", "muscle", "physical activity",
                "nutrition", "diet", "protein", "sleep", "recovery", "strength")
        bad = ("pregnan", "bariatric", "varicose", "respiratory", "cancer",
               "tumor", "disease", "patients", "surgery")
        titles = []
        for item in summary.get("result", {}).values():
            if not isinstance(item, dict) or not item.get("title"):
                continue
            title = re.sub(r"<[^>]+>", "", item["title"])
            low = title.lower()
            if any(word in low for word in bad):
                continue
            if not any(word in low for word in good):
                continue
            titles.append(title)
        return titles
    except Exception as exc:  # noqa: BLE001
        logger.warning("PubMed недоступен: %s", exc)
        return []


def _news_sync(query: str) -> List[str]:
    try:
        url = f"{NEWS}?q={urllib.parse.quote(query)}&hl=ru&gl=RU&ceid=RU:ru"
        root = ET.fromstring(_get(url))
        titles = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            if title:
                titles.append(re.sub(r"\s+-\s+[^-]{2,40}$", "", title))
        return titles
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google News недоступен (%s): %s", query, exc)
        return []


async def fetch_headlines(limit: int = 30) -> List[str]:
    """Свежие заголовки из PubMed и Google News; ошибки не ломают бота."""
    tasks = [
        asyncio.to_thread(_pubmed_sync),
        asyncio.to_thread(_news_sync, "фитнес исследования"),
        asyncio.to_thread(_news_sync, "спорт питание наука"),
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    lists = [list(result) for result in results if not isinstance(result, BaseException)]
    headlines: List[str] = []
    seen = set()
    # Чередуем источники: иначе PubMed вытесняет русские новости
    for index in range(max((len(items) for items in lists), default=0)):
        for items in lists:
            if index >= len(items):
                continue
            clean = re.sub(r"\s+", " ", items[index]).strip()
            key = clean.lower()
            if len(clean) < 20 or key in seen:
                continue
            seen.add(key)
            headlines.append(clean)
            if len(headlines) >= limit:
                return headlines
    return headlines


def _tokens(text: str) -> set:
    words = re.findall(r"[а-яёa-z0-9]{4,}", (text or "").lower())
    # Обрезаем окончания: «сладкого» и «сладкое» должны совпасть
    return {word[:6] for word in words if word not in _STOP}


def similar(a: str, b: str, threshold: float = 0.45) -> bool:
    """Грубая проверка смысловой близости тем по пересечению основ слов."""
    first, second = _tokens(a), _tokens(b)
    if not first or not second:
        return a.strip().lower() == b.strip().lower()
    return len(first & second) / len(first | second) >= threshold


def load_bank(path: str) -> List[Dict[str, str]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    bank = []
    for item in data if isinstance(data, list) else []:
        topic = str(item.get("topic", "")).strip()
        category = str(item.get("category", "")).strip()
        if topic and category:
            bank.append({"topic": topic, "category": category,
                         "source": str(item.get("source", "web"))})
    return bank


def save_bank(path: str, bank: Sequence[Dict[str, str]]) -> None:
    Path(path).write_text(json.dumps(list(bank), ensure_ascii=False, indent=2), encoding="utf-8")


def parse_topics(raw: str, categories: Sequence[str], existing: Sequence[str], count: int = 10) -> List[Dict[str, str]]:
    """Достаёт JSON-массив тем из ответа модели и отбрасывает повторы."""
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError:
        return []

    known = list(existing)
    result: List[Dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        topic = re.sub(r"\s+", " ", str(item.get("topic", ""))).strip(" .«»\"'")
        category = str(item.get("category", "")).strip().lower()
        if not (12 <= len(topic) <= 120):
            continue
        if category not in categories:
            category = "привычки"
        if any(similar(topic, old) for old in known):
            continue
        known.append(topic)
        result.append({"topic": topic, "category": category, "source": "web"})
        if len(result) >= count:
            break
    return result


def bank_path(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "topics_bank.json")
