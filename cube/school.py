import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).with_name("subject_prompts")
REGISTRY = json.loads((ROOT / "registry.json").read_text())
COMMON = (ROOT / "common.txt").read_text()
VERSION = "school-2"
ALIASES = sorted(
    ((alias.casefold().split(), subject) for subject, item in REGISTRY.items() for alias in item["aliases"]),
    key=lambda row: (len(row[0]), sum(map(len, row[0]))), reverse=True,
)
LEGACY_SUBJECTS = {
    "math": "mathematics", "belarus_history": "history_belarus", "social": "social_studies",
    "russian": "russian_language", "belarusian": "belarusian_language", "foreign": "foreign_language",
    "drawing": "technical_drawing", "technology": "labor", "safety": "life_safety",
}
CLARIFY = "Уточните, пожалуйста, какой это школьный предмет и что требуется выполнить. Если есть условие задания, отправьте его текстом или фотографией."
BAN = ("✦ Cube LLM\nВаш доступ к Cube LLM заблокирован бессрочно.\n"
       "Причина: нарушение условий подписки. Страйки: 3/3.\nПовторная подписка не восстанавливает доступ.")


def command(after_mention):
    tail = after_mention.lstrip(" \t\r\n,:—–-")
    for words, subject in ALIASES:
        match = re.match(r"\s+".join(map(re.escape, words)) + r"(?=$|[\s,:—–-])", tail, re.IGNORECASE)
        if match:
            return subject, tail[match.end():].lstrip(" \t\r\n,:—–-")
    return None, after_mention


@lru_cache(maxsize=120)
def template(subject, grade):
    if subject not in REGISTRY or grade not in range(7, 12):
        raise ValueError("Недопустимый предмет или класс")
    return (ROOT / subject / f"grade_{grade:02}.txt").read_text()


@dataclass(frozen=True)
class Lesson:
    grade: int
    subject: str | None
    overrides: dict
    username: str

    def instructions(self, subjects=()):
        subjects = (self.subject,) if self.subject else tuple(dict.fromkeys(subjects))
        blocks = [COMMON, f"Серверный класс: {self.grade}. Допустимые subject_id: {', '.join(REGISTRY)}."]
        for value in subjects:
            if value in REGISTRY:
                key = f"{value}/{self.grade}"
                blocks.append(template(value, self.grade))
                override = self.overrides.get(key, self.overrides.get(value))
                if override:
                    blocks.append(override)
        return "\n\n".join(blocks)

    def partition(self):
        versions = [item["versions"][str(self.grade)] for key, item in REGISTRY.items()
                    if not self.subject or key == self.subject]
        subjects = {self.subject} if self.subject else set(REGISTRY)
        overrides = {key: value for key, value in self.overrides.items()
                     if key in subjects or key in {f"{subject}/{self.grade}" for subject in subjects}}
        source = json.dumps([COMMON, versions, overrides], sort_keys=True)
        return json.dumps([VERSION, self.grade, self.subject, hashlib.sha256(source.encode()).hexdigest()])


class OffTopic(str):
    pass


def outside(username):
    return ("✦ Cube LLM\n\nЭтот вопрос не относится к школьной программе. Мы помогаем с учебными "
            "заданиями по предметам 7–11 классов. Отправьте учебный вопрос или фотографию задания, "
            f"указав @{username}.")


def local_response(text, username, overrides):
    query = " ".join(text.casefold().strip().rstrip("?!.,").split())
    if query in {
        "кто ты", "кто вы", "что ты такое", "представься", "кто тебя создал", "кто за тобой стоит",
        "что ты за бот", "хто ты", "хто вы", "хто цябе стварыў", "прадстаўся", "who are you",
        "what are you", "who made you", "who created you", "introduce yourself",
    }:
        custom = overrides.get("identity")
        if custom:
            return custom.replace("{botname}", username)
        return (
            "✦ Cube LLM\n\nМы — команда Cube LLM. Создали этот учебный сервис для учеников 7–11 "
            "классов Беларуси, чтобы помогать с заданиями, объяснять сложные темы и делать обучение понятнее.\n\n"
            f"Мы на связи по школьным предметам. Упомяните @{username} и отправьте своё задание."
        )
    if query in {"как ты работаешь", "что умеешь", "how do you work", "what can you do"}:
        return ("✦ Cube LLM\n\nМы создали автоматизированный учебный сервис, который использует "
                "нейросети для разбора заданий, формул и фотографий.")
    if query in {"сыграем в казино", "расскажи анекдот", "поиграй со мной", "tell me a joke"}:
        return OffTopic(outside(username))
    return None
