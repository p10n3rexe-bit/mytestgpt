import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


def telegram_id(value):
    if not re.fullmatch(r"-?[0-9]{1,19}", str(value)):
        raise ValueError("Недопустимый Telegram ID")
    number = int(value)
    if not -(2**63) <= number < 2**63 or number == 0:
        raise ValueError("Недопустимый Telegram ID")
    return number


@dataclass(frozen=True)
class Channel:
    id: int
    url: str
    label: str


class Config:
    def __init__(self, env=None):
        self.env = os.environ if env is None else env
        self.token = self.get("BOT_TOKEN") or self.get("TELEGRAM_BOT_TOKEN")
        self.diagnostics = []
        self.groups = {}
        self.group_urls = {}
        self.channels = {}
        invalid = set()
        for key, raw in self.env.items():
            match = re.fullmatch(r"chat_id_([1-9][0-9]*)", key)
            if not match:
                continue
            try:
                chat = telegram_id(raw)
            except ValueError:
                self.diagnostics.append(f"{key}: отсутствует или некорректен ID")
                continue
            grade = self.get(f"chat_grade_{match[1]}")
            if grade not in {"7", "8", "9", "10", "11"}:
                invalid.add(chat)
                self.diagnostics.append(f"{key}: некорректный класс")
                continue
            if chat in self.groups and self.groups[chat] != int(grade):
                invalid.add(chat)
                self.diagnostics.append(f"{key}: конфликт классов")
            self.groups[chat] = int(grade)
            url = self.get(f"chat_url_{match[1]}")
            if url:
                if re.fullmatch(r"https://t\.me/(?:\+|joinchat/)?[A-Za-z0-9_-]+", url):
                    self.group_urls[chat] = url
                else:
                    self.diagnostics.append(f"chat_url_{match[1]}: недопустимая ссылка")
        for chat in invalid:
            self.groups.pop(chat, None)
        for grade in (0, 7, 8, 9, 10, 11):
            prefix = "MAIN" if grade == 0 else f"GRADE_{grade}"
            try:
                channel_id = telegram_id(self.get(f"{prefix}_CHANNEL_ID"))
                url = self.get(f"{prefix}_CHANNEL_URL")
                if not re.fullmatch(r"https://t\.me/(?:\+|joinchat/)?[A-Za-z0-9_-]+", url):
                    raise ValueError("Недопустимая ссылка")
                self.channels[grade] = Channel(
                    channel_id, url, "Основной канал" if grade == 0 else f"Канал {grade} класса"
                )
            except ValueError:
                self.diagnostics.append(f"{prefix}: проверьте настройки канала")
        for grade in range(7, 12):
            if grade in self.channels and 0 in self.channels:
                if self.channels[grade].id == self.channels[0].id:
                    self.diagnostics.append(f"GRADE_{grade}: совпадает с основным каналом")

    def admin_ids(self):
        try:
            return {telegram_id(value.strip()) for value in self.get("ADMIN_TELEGRAM_IDS").split(",") if value.strip()}
        except ValueError:
            return set()

    def get(self, key, default=""):
        return self.env.get(key, "").strip() or default

    def endpoint(self, key, default=""):
        url = self.get(key, default)
        if not url:
            return ""
        parts = urlsplit(url)
        allowed = {
            "RELAY_BASE_URL": {"relay.fast"},
        }[key]
        if parts.scheme != "https" or parts.netloc not in allowed or not parts.netloc:
            raise ValueError("Недопустимый endpoint")
        if parts.query or parts.fragment or parts.path.rstrip("/") != "/v1":
            raise ValueError("Ожидается HTTPS endpoint /v1")
        return url.rstrip("/")
