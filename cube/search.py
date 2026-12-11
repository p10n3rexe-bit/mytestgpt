"""Conservative retrieval of administrator-approved condition summaries."""
import re
import unicodedata

WORDS = re.compile(r"[^\W\d_]{3,}", re.UNICODE)
DETAILS = re.compile(r"\d+(?:[.,]\d+)?|[+−*/×÷=<>≤≥±%^°√]|(?<!\w)(?:[A-Za-z][A-Za-z0-9]*|км|мм|см|кг|мг|мл|м|с|ч|л|Вт|кВт|В|А|Ом|Па|Н)(?!\w)")


def query(text):
    terms = list(dict.fromkeys(WORDS.findall(text.casefold())))[:24]
    return " OR ".join(f'"{term}"' for term in terms)


def details(text):
    return DETAILS.findall(unicodedata.normalize("NFC", text))
