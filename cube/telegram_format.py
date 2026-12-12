"""Render readable Telegram text without passing model HTML through."""
import html
import re

SUBSCRIPT = str.maketrans("0123456789+-", "₀₁₂₃₄₅₆₇₈₉₊₋")
SUPERSCRIPT = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")

MATH_SPANS = re.compile(
    r"(?<!\\)\$\$([\s\S]+?)\$\$|(?<![\\$])\$(?![\s$])([^$\n]+?)(?<!\s)\$(?![\d$])"
    r"|\\\(([\s\S]+?)\\\)|\\\[([\s\S]+?)\\\]"
)


def _delimited_formula(match):
    formula = next(group for group in match.groups() if group is not None).strip()
    formula = re.sub(r"(?<=[0-9])\{([,.])\}(?=[0-9])", r"\1", formula)
    formula = re.sub(
        r"(?<![A-Za-z])(?:[A-Z][a-z]?[0-9]*){2,}(?![A-Za-z])",
        lambda item: re.sub(r"[0-9]+", lambda index: index[0].translate(SUBSCRIPT), item[0]),
        formula,
    )
    return formula


def readable(text):
    text = MATH_SPANS.sub(_delimited_formula, text)
    text = re.sub(r"(?<=[0-9])\{([,.])\}(?=[0-9])", r"\1", text)
    text = re.sub(r"\\+(?:quad|qquad)\b|\\+[,;: ]", " ", text)
    text = text.replace(r"\*", "·")
    text = re.sub(r"\\(?:text|mathrm|ce)\{([^{}]*)\}", r"\1", text)
    text = re.sub(r"\\(?:dfrac|frac)\{([^{}]*)\}\{([^{}]*)\}", r"(\1)/(\2)", text)
    text = re.sub(r"_\{([0-9+-]+)\}|_([0-9])",
                  lambda m: (m[1] or m[2]).translate(SUBSCRIPT), text)
    text = re.sub(r"\^\{([0-9+-]+)\}|\^([0-9])",
                  lambda m: (m[1] or m[2]).translate(SUPERSCRIPT), text)
    replacements = {r"\times": "×", r"\cdot": "·", r"\div": "÷", r"\rightarrow": "→",
                    r"\to": "→", r"\leq": "≤", r"\geq": "≥", r"\approx": "≈", r"\%": "%",
                    r"\(": "", r"\)": "", r"\[": "", r"\]": ""}
    for source, target in replacements.items():
        text = text.replace(source, target)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", text)
    return re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text).strip()


def html_reply(part):
    lines = html.escape(part).splitlines()
    for i, line in enumerate(lines):
        match = re.match(r"^((?:\d+[.)]\s+)?(?:Ответ|Решение|Дано|Проверка))(\s*[:.]?)(?=\s|$)", line)
        if match:
            lines[i] = f"<b>{match[1]}{match[2]}</b>" + line[match.end():]
    return "\n".join(lines)
