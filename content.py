"""Банк тем и форматов для автопостинга.

Темы разложены по направлениям: тренировки, растяжка и мобильность,
сигналы тела, питание, мифы, привычки и анатомия. Формат подбирается
по кругу, чтобы соседние посты не были однотипными.
"""
from __future__ import annotations

import random
from typing import Dict, List

FORMATS: List[str] = [
    "чек-лист из 5–7 коротких пунктов",
    "разбор одного популярного мифа",
    "инструкция по шагам: как сделать сегодня",
    "объяснение простыми словами: почему это работает",
    "3 сигнала и что с ними делать",
    "вопрос читателя и короткий ответ",
    "микро-совет на 1 минуту",
]

# Ракурсы для повторного обращения к теме: второй раз — другой разбор
ANGLES: List[str] = [
    "объяснение с нуля: что это и почему так",
    "частые ошибки и как их не допускать",
    "что делать уже сегодня: конкретные шаги",
    "разбор мифа вокруг темы",
    "профилактика и как не довести до проблемы",
    "когда пора к врачу или специалисту",
    "упражнения и техника: что и как делать",
    "как встроить это в повседневную жизнь",
]

CATEGORY_HINTS: Dict[str, str] = {
    "тренировка": "Дай конкретное упражнение или короткую схему с подходами и повторениями, "
                  "укажи вариант для новичка и для опытного.",
    "растяжка": "Опиши, как тянуть: положение, дыхание, сколько держать, что должно "
                "чувствоваться и чего быть не должно. Без резких движений и боли.",
    "сигналы тела": "Пиши как наблюдатель, а не врач: что может значить сигнал, что сделать "
                    "в ближайшие дни и когда идти к врачу. Никаких диагнозов и лечения.",
    "питание": "Только общие принципы: порция, замена, режим. Без индивидуальных расчётов "
               "и запретов на целые группы продуктов.",
    "мифы": "Сначала сформулируй миф, потом коротко объясни, что не так и как на самом деле. "
            "Не приписывай науке того, чего в ней нет: ссылайся на общие принципы, а не на "
            "выдуманные проценты и исследования.",
    "наука о теле": "Объясни механизм простыми словами: что происходит в теле, почему это работает "
                    "и как применить на практике. Без псевдонаучных цифр и обещаний.",
    "привычки": "Предложи один конкретный микрошаг, который делается за 5 минут и не требует силы воли.",
    "анатомия": "Объясни механику простыми словами: что происходит в теле и почему это важно.",
}

# (тема, направление)
TOPICS: List[Dict[str, str]] = [
    # тренировки
    {"topic": "Короткая тренировка на 15–30 минут без оборудования", "category": "тренировка"},
    {"topic": "Полноценная тренировка на 45–60 минут: разминка, основная часть, заминка", "category": "тренировка"},
    {"topic": "Тренировка дома без инвентаря на всё тело", "category": "тренировка"},
    {"topic": "Как накачать предплечья и усилить хват", "category": "тренировка"},
    {"topic": "Тренировка на спину без турника", "category": "тренировка"},
    {"topic": "Как прокачать ягодицы без приседаний", "category": "тренировка"},
    {"topic": "Тренировка на пресс: 3 упражнения и частые ошибки", "category": "тренировка"},
    {"topic": "Как тренировать плечи без боли в суставе", "category": "тренировка"},
    {"topic": "Что делать, если нет времени на спортзал", "category": "тренировка"},
    {"topic": "Прогрессивная перегрузка: как расти без травм", "category": "тренировка"},

    # растяжка и мобильность
    {"topic": "Растяжка после тренировки: 5 минут, которые снимают забитость", "category": "растяжка"},
    {"topic": "Мобильность таза: зачем она нужна и 3 простых упражнения", "category": "растяжка"},
    {"topic": "Растяжка плеч и грудного отдела для сидячей работы", "category": "растяжка"},
    {"topic": "Динамическая разминка перед тренировкой вместо статической растяжки", "category": "растяжка"},
    {"topic": "Растяжка на работе: 3 движения за 2 минуты", "category": "растяжка"},
    {"topic": "Как тянуть заднюю поверхность бедра и не потянуть её", "category": "растяжка"},
    {"topic": "Растяжка для тех, кто много сидит: шея и поясница", "category": "растяжка"},

    # сигналы тела
    {"topic": "Сигналы тела на тренировке: когда остановиться", "category": "сигналы тела"},
    {"topic": "Боль в колене после приседа: что проверить в первую очередь", "category": "сигналы тела"},
    {"topic": "Крепатура или травма: как отличить", "category": "сигналы тела"},
    {"topic": "Онемение рук после тренировки: на что обратить внимание", "category": "сигналы тела"},
    {"topic": "Головокружение после подхода: причины и что делать", "category": "сигналы тела"},
    {"topic": "Постоянная усталость: тренировки, сон или питание?", "category": "сигналы тела"},
    {"topic": "Ноющая боль в пояснице после становой: чек-лист", "category": "сигналы тела"},
    {"topic": "Тянет в боку на кардио: почему и как дышать", "category": "сигналы тела"},
    {"topic": "10 сигналов тела, которые стоит проверить: от тяги к льду до сухости во рту", "category": "сигналы тела"},
    {"topic": "Как понять, что организм не восстановился после тренировок", "category": "сигналы тела"},
    {"topic": "Тяга к сладкому и постоянная усталость: что проверить", "category": "сигналы тела"},

    # питание
    {"topic": "Сколько белка нужно на самом деле и где его взять", "category": "питание"},
    {"topic": "Как собрать сбалансированную тарелку без взвешивания", "category": "питание"},
    {"topic": "Перекусы, которые реально насыщают", "category": "питание"},
    {"topic": "Вода и тренировки: сколько пить и когда", "category": "питание"},
    {"topic": "Кофе перед тренировкой: польза, дозировка, ограничения", "category": "питание"},
    {"topic": "Клетчатка: зачем она нужна и где её взять", "category": "питание"},
    {"topic": "Как читать этикетки и не попадаться на маркетинг", "category": "питание"},

    # мифы
    {"topic": "Миф: локально сжечь жир на животе можно упражнениями", "category": "мифы"},
    {"topic": "Миф: кардио натощак сжигает больше жира", "category": "мифы"},
    {"topic": "Миф: растяжка до тренировки защищает от травм", "category": "мифы"},
    {"topic": "Миф: много повторений с лёгким весом — это тонус, а не масса", "category": "мифы"},
    {"topic": "Миф: без протеина мышцы не растут", "category": "мифы"},
    {"topic": "Миф: без боли нет прогресса", "category": "мифы"},
    {"topic": "Миф: мышцы превращаются в жир, если бросить тренировки", "category": "мифы"},
    {"topic": "Миф: чем больше пота, тем больше сожжено жира", "category": "мифы"},
    {"topic": "Миф: женщинам нужны только лёгкие веса и много повторений", "category": "мифы"},
    {"topic": "Миф: протеин вреден для почек", "category": "мифы"},
    {"topic": "Миф: детокс и «шлаки» — то, что нужно организму", "category": "мифы"},
    {"topic": "Миф: кардио сжигает мышцы", "category": "мифы"},
    {"topic": "Миф: есть нужно 5–6 раз в день, иначе метаболизм замедлится", "category": "мифы"},

    # привычки
    {"topic": "Микрошаг на сегодня: 10 минут движения, которые точно влезут в день", "category": "привычки"},
    {"topic": "Как не бросить тренировки после первой недели", "category": "привычки"},
    {"topic": "Планирование недели: 15 минут в воскресенье", "category": "привычки"},
    {"topic": "Что делать после срыва режима", "category": "привычки"},
    {"topic": "Как начать тренироваться, если давно не занимался", "category": "привычки"},
    {"topic": "Как встроить 10 минут движения в рабочий день", "category": "привычки"},
    {"topic": "Как тренироваться в командировке без зала", "category": "привычки"},
    {"topic": "Как не бросить спорт зимой", "category": "привычки"},
    {"topic": "Как совмещать тренировки с работой 5/2", "category": "привычки"},
    {"topic": "Что делать, если пропустил неделю тренировок", "category": "привычки"},
    {"topic": "Как выбрать время для тренировок и не переносить его", "category": "привычки"},
    {"topic": "Трекер привычек: что реально помогает, а что мешает", "category": "привычки"},

    # наука о теле
    {"topic": "Как растут мышцы: механическое напряжение, повреждение и восстановление", "category": "наука о теле"},
    {"topic": "Метаболизм: почему он «замедляется» и что на самом деле влияет", "category": "наука о теле"},
    {"topic": "Восстановление: что происходит в мышцах между тренировками", "category": "наука о теле"},
    {"topic": "Адаптация к нагрузкам: почему одинаковые тренировки перестают работать", "category": "наука о теле"},
    {"topic": "Суперкомпенсация: когда тренироваться после тяжёлой нагрузки", "category": "наука о теле"},
    {"topic": "Мышечная память: что это на самом деле", "category": "наука о теле"},
    {"topic": "Что происходит с телом при похудении и наборе массы", "category": "наука о теле"},
    {"topic": "МПК и выносливость: зачем тренировать сердце", "category": "наука о теле"},
    {"topic": "Почему сон влияет на прогресс сильнее многих добавок", "category": "наука о теле"},
    {"topic": "Гормоны и тренировки: что реально меняется, а что миф", "category": "наука о теле"},

    # анатомия
    {"topic": "Как растут мышцы: простыми словами о нагрузке и восстановлении", "category": "анатомия"},
    {"topic": "Зачем нужна разминка: что происходит с мышцами и суставами", "category": "анатомия"},
    {"topic": "Почему болит всё после первой тренировки и как это пережить", "category": "анатомия"},
    {"topic": "Что такое забитость и почему она проходит не сразу", "category": "анатомия"},
    {"topic": "Что такое кор и почему он важнее кубиков", "category": "анатомия"},
    {"topic": "Мышцы-стабилизаторы: зачем они нужны и как их тренировать", "category": "анатомия"},
    {"topic": "Как работает хват и почему слабеют предплечья", "category": "анатомия"},
    {"topic": "Почему хрустят колени и когда это нормально", "category": "анатомия"},
    {"topic": "Стопа и осанка: связь, о которой забывают", "category": "анатомия"},
    {"topic": "Что такое фасция и зачем её «раскатывать»", "category": "анатомия"},
    {"topic": "Почему болит поясница при сидячей работе", "category": "анатомия"},
    {"topic": "Как дышать на тренировке: диафрагма и внутрибрюшное давление", "category": "анатомия"},
]


# Окна «без повторов». Направлений и форматов ровно по семь: окно 7
# невозможно (нечем заменить все семь), поэтому 6 — максимум.
WINDOW_TOPICS = 20
WINDOW_CATEGORIES = 6
WINDOW_FORMATS = 6


class Rotation:
    """Темы, направления и форматы не повторяются в пределах заданных окон.

    Состояние сохраняется в JSON рядом с базой: перезапуск не сбрасывает
    очередь, и канал не начинает заново с первой темы.
    """

    def __init__(self, topics: List[Dict[str, str]] | None = None,
                 state_path: str | None = None) -> None:
        source = topics or TOPICS
        self._by_category: Dict[str, List[str]] = {}
        for item in source:
            self._by_category.setdefault(item["category"], []).append(item["topic"])

        self._categories = list(self._by_category.keys())
        self._cat_index = 0
        self._topic_index: Dict[str, int] = {cat: 0 for cat in self._categories}
        self._format_index = 0
        self._recent_categories: list = []
        self._recent_topics: list = []
        self._recent_formats: list = []
        self._topic_counts: Dict[str, int] = {}
        self._fresh: set = set()
        self._state_path = state_path
        self._load()

    def _load(self) -> None:
        if not self._state_path:
            return
        try:
            import json
            from pathlib import Path

            data = json.loads(Path(self._state_path).read_text(encoding="utf-8"))
            self._cat_index = int(data.get("cat_index", 0))
            self._format_index = int(data.get("format_index", 0))
            self._topic_index.update(
                {k: int(v) for k, v in (data.get("topic_index") or {}).items()}
            )
            self._recent_categories = list(data.get("recent_categories") or [])
            self._recent_topics = list(data.get("recent_topics") or [])
            self._recent_formats = list(data.get("recent_formats") or [])
            self._topic_counts = {
                str(key): int(value)
                for key, value in (data.get("topic_counts") or {}).items()
            }
            self._fresh = {str(item) for item in (data.get("fresh") or [])}
        except (OSError, ValueError, TypeError):
            # нет файла или он битый — начинаем с чистого состояния
            pass

    def _save(self) -> None:
        if not self._state_path:
            return
        try:
            import json
            from pathlib import Path

            Path(self._state_path).write_text(
                json.dumps({
                    "cat_index": self._cat_index,
                    "format_index": self._format_index,
                    "topic_index": self._topic_index,
                    "recent_categories": self._recent_categories,
                    "recent_topics": self._recent_topics,
                    "recent_formats": self._recent_formats,
                    "topic_counts": self._topic_counts,
                    "fresh": sorted(self._fresh),
                }, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _remember(self, bucket: list, value: str, window: int) -> None:
        bucket.append(value)
        while len(bucket) > window:
            bucket.pop(0)

    def mark_fresh(self, topics_list) -> None:
        """Помечает темы как новые: они выйдут раньше остальных."""
        for item in topics_list:
            if self._topic_counts.get(item, 0) == 0:
                self._fresh.add(item)
        self._save()

    def next_topic(self) -> Dict[str, str]:
        # направление: берём следующее по кругу, пропуская те, что были в окне
        category = self._categories[self._cat_index % len(self._categories)]
        for _ in range(len(self._categories)):
            candidate = self._categories[self._cat_index % len(self._categories)]
            self._cat_index += 1
            if candidate not in self._recent_categories:
                category = candidate
                break

        topics_list = self._by_category[category]
        # Свежие темы из интернета идут вне очереди
        fresh = [item for item in topics_list
                 if item in self._fresh and item not in self._recent_topics]
        if fresh:
            topic = fresh[0]
            self._fresh.discard(topic)
            format_index = self._format_index
            self._format_index += 1
            fmt = FORMATS[format_index % len(FORMATS)]
            repeat_count = self._topic_counts.get(topic, 0)
            angle = ANGLES[repeat_count % len(ANGLES)]
            self._topic_counts[topic] = repeat_count + 1
            self._remember(self._recent_categories, category, WINDOW_CATEGORIES)
            self._remember(self._recent_topics, topic, WINDOW_TOPICS)
            self._remember(self._recent_formats, fmt, WINDOW_FORMATS)
            self._save()
            return {
                "topic": topic, "category": category, "format": fmt,
                "angle": angle, "repeat": repeat_count,
            }

        topic = topics_list[self._topic_index[category] % len(topics_list)]
        for _ in range(len(topics_list)):
            candidate = topics_list[self._topic_index[category] % len(topics_list)]
            self._topic_index[category] += 1
            if candidate not in self._recent_topics:
                topic = candidate
                break

        fmt = FORMATS[self._format_index % len(FORMATS)]
        for _ in range(len(FORMATS)):
            candidate = FORMATS[self._format_index % len(FORMATS)]
            self._format_index += 1
            if candidate not in self._recent_formats:
                fmt = candidate
                break

        repeat_count = self._topic_counts.get(topic, 0)
        angle = ANGLES[repeat_count % len(ANGLES)]
        self._topic_counts[topic] = repeat_count + 1

        self._remember(self._recent_categories, category, WINDOW_CATEGORIES)
        self._remember(self._recent_topics, topic, WINDOW_TOPICS)
        self._remember(self._recent_formats, fmt, WINDOW_FORMATS)
        self._save()
        return {
            "topic": topic,
            "category": category,
            "format": fmt,
            "angle": angle,
            "repeat": repeat_count,
        }

    def random_format(self) -> str:
        return random.choice(FORMATS)


def hint_for(item: Dict[str, str]) -> str:
    """Собирает инструкцию для модели: формат и правила направления."""
    parts = []
    if item.get("format"):
        parts.append(f"Формат поста: {item['format']}.")
    category = item.get("category", "")
    if category in CATEGORY_HINTS:
        parts.append(CATEGORY_HINTS[category])
    return " ".join(parts)
