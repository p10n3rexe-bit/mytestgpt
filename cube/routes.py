"""Ordered Relay.fast routes selected for Cube LLM."""
import re

DEEPSEEK = "deepseek-v4.1-flash"
ASTRA = "gpt-6.2-astra"
SOL = "gpt-6.2-sol"
SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"
GLM = "glm-5.3-flash"
GEMINI = "gemini-4-hydrogen"
GROK = "grok-4.7"

ROUTES = {
    **dict.fromkeys(("mathematics", "algebra", "geometry", "physics", "chemistry"), (DEEPSEEK, ASTRA)),
    "informatics": (DEEPSEEK, SOL, SONNET),
    **dict.fromkeys(("belarusian_language", "belarusian_literature", "russian_language", "russian_literature"),
                    (HAIKU, SONNET)),
    **dict.fromkeys(("foreign_language", "english", "german", "french"), (GLM, HAIKU)),
    **dict.fromkeys(("history", "history_belarus", "world_history", "social_studies"), (GLM, SONNET)),
    "biology": (GLM,), "geography": (GLM,), "astronomy": (DEEPSEEK, GLM),
    "technical_drawing": (GEMINI,), "art": (GEMINI, GLM), "pre_military_medical": (GLM,),
    "labor": (GROK,), "life_safety": (GROK,), "other": (GROK,),
}


def ordered(*models):
    return tuple(dict.fromkeys(models))


def models_for(subject, text, difficulty=1, visual=False, kind="general"):
    text = text.casefold()
    if subject == "life_safety" and re.search(r"допризыв|медицинск.{0,6} подготов", text):
        subject = "pre_military_medical"
    base = ROUTES.get(subject, ROUTES["other"])
    if visual or kind == "map" or subject == "geography" and re.search(r"\bкарт[ауые]|атлас|схем", text):
        return ordered(GEMINI, *(() if visual else base))
    if kind == "art_theory" or subject == "art" and not re.search(r"нарисуй|построй|проект", text):
        return ordered(GLM, GEMINI)
    if kind == "olympiad" or re.search(r"олимпиад|\bцэ\b|тяж[её]лая логика", text):
        return ordered(ASTRA, *base)
    if subject == "biology" and (kind == "genetics" or re.search(r"генетик|скрещиван|генотип|наследован", text)):
        return ordered(DEEPSEEK, GLM)
    if subject in {"foreign_language", "english", "german", "french"} and (
        kind == "complex_language" or re.search(r"эссе", text)
        or difficulty >= 4 and re.search(r"перевод|переведи", text)
    ):
        return ordered(HAIKU, *base)
    if kind == "deep_work" or re.search(r"сложн.{0,8} код|глубок.{0,8} анализ текст", text):
        return ordered(SONNET, *base)
    if kind == "quick_reference" or re.search(r"краткий пересказ|кратко перескажи|быстрая справка", text):
        return ordered(GROK, *base)
    return base
