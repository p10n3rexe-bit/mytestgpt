import json
import re
import secrets
import time

from .config import Channel, telegram_id
from .telegram import Rejected, UnknownDelivery

LINK = re.compile(r"https://t\.me/(?:\+|joinchat/)?[A-Za-z0-9_-]+")
COMMAND = re.compile(r"/(reg_c|reg|cancel)(?:@(\w+))?(?:\s+([7-9]|10|11))?")


class Registration:
    def __init__(self, bot):
        self.bot = bot
        self.config = bot.config
        self.store = bot.store
        self.telegram = bot.telegram
        self.titles = {}
        self.bound = {}
        self.load()

    def load(self):
        for row in self.store.rows("SELECT chat,title,grade FROM registered_groups"):
            self.config.groups[row["chat"]] = row["grade"]
            self.titles[row["chat"]] = row["title"]
        for row in self.store.rows(
            "SELECT b.chat,c.id,c.title,c.url FROM channel_bindings b "
            "JOIN registered_channels c ON c.id=b.channel"
        ):
            channel = Channel(row["id"], row["url"], row["title"])
            if row["chat"] == 0:
                self.config.channels[0] = channel
            else:
                self.bound[row["chat"]] = channel

    def class_channel(self, chat):
        return self.bound.get(chat) or self.config.channels.get(self.config.groups.get(chat))

    async def send(self, chat, text, buttons=(), thread=None):
        data = {"chat_id": chat, "text": text}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        if thread:
            data["message_thread_id"] = thread
        await self.telegram.call("sendMessage", data)

    async def message(self, message):
        chat = message["chat"]
        user = message.get("from", {}).get("id")
        if message.get("sender_chat") or not user or message.get("from", {}).get("is_bot"):
            return False
        text = message.get("text", "").strip()
        match = COMMAND.fullmatch(text)
        if match and match[2] and match[2].casefold() != self.bot.username.casefold():
            return False
        if user not in self.config.admin_ids():
            return bool(match)
        if chat.get("type") == "private" and chat["id"] == user:
            if match and match[1] == "reg_c":
                self.save_draft(user, {"stage": "id"})
                await self.send(user, "Регистрация канала. Отправьте числовой ID канала, обычно он начинается с −100.")
                return True
            if match and match[1] == "cancel":
                self.store.run("DELETE FROM sessions WHERE id=?", (f"registration:{user}",))
                await self.send(user, "Регистрация отменена.")
                return True
            draft = self.draft(user)
            if draft and text and not text.startswith("/"):
                await self.channel_step(user, text, draft)
                return True
        if match and match[1] == "reg" and chat.get("type") in {"group", "supergroup"}:
            grade = match[3]
            thread = message.get("message_thread_id") if message.get("is_topic_message") else None
            if grade:
                await self.register_group(chat, int(grade), thread)
            else:
                await self.send(chat["id"], "Выберите класс для этой группы.",
                                [[{"text": f"{n} класс", "callback_data": f"register-group:{n}"}]
                                 for n in range(7, 12)], thread)
            return True
        return bool(match)

    def save_draft(self, user, draft):
        self.store.run("INSERT OR REPLACE INTO sessions VALUES (?,'registration',?,?)",
                       (f"registration:{user}", json.dumps(draft), time.time() + 1800))

    def draft(self, user):
        rows = self.store.rows("SELECT content FROM sessions WHERE id=? AND kind='registration' AND expires>?",
                               (f"registration:{user}", time.time()))
        return json.loads(rows[0]["content"]) if rows else None

    async def register_group(self, chat, grade, thread=None):
        title = chat.get("title") or self.titles.get(chat["id"]) or f"Группа {grade} класса"
        self.store.run(
            "INSERT INTO registered_groups VALUES (?,?,?) ON CONFLICT(chat) DO UPDATE SET "
            "title=excluded.title,grade=excluded.grade", (chat["id"], title, grade),
        )
        self.load()
        ready = bool(self.class_channel(chat["id"]) and self.config.channels.get(0))
        await self.send(chat["id"], f"Группа зарегистрирована · {grade} класс. "
                        + ("Можно задавать вопросы." if ready else
                           "Чтобы открыть доступ ученикам, настройте недостающие каналы командой /reg_c в ЛС."),
                        thread=thread)

    async def channel_step(self, user, text, draft):
        if draft["stage"] == "id":
            try:
                channel_id = telegram_id(text)
                if channel_id >= 0:
                    raise ValueError
            except ValueError:
                await self.send(user, "Нужен отрицательный числовой ID канала.")
                return
            try:
                info = await self.telegram.call("getChat", {"chat_id": channel_id})
                if info.get("type") != "channel" or info.get("id") != channel_id:
                    raise Rejected("channel")
                member = await self.telegram.call("getChatMember",
                                                  {"chat_id": channel_id, "user_id": self.bot.bot_id})
                if member.get("status") not in {"administrator", "creator"}:
                    raise Rejected("channel_permissions")
            except (Rejected, UnknownDelivery):
                await self.send(user, "Не удалось подтвердить канал. Проверьте ID и назначьте бота администратором канала, затем отправьте ID ещё раз.")
                return
            self.save_draft(user, {"stage": "url", "id": channel_id, "title": info.get("title") or str(channel_id)})
            await self.send(user, "Отправьте ссылку на канал в формате https://t.me/…")
            return
        if draft["stage"] == "url":
            if not LINK.fullmatch(text):
                await self.send(user, "Нужна ссылка Telegram, начинающаяся с https://t.me/.")
                return
            draft.update(stage="bind", url=text, token=secrets.token_urlsafe(8))
            self.save_draft(user, draft)
        buttons = [[{"text": "Основной канал", "callback_data": f"register-bind:{draft['token']}:0"}]]
        for chat, grade in sorted(self.config.groups.items(), key=lambda entry: (entry[1], entry[0])):
            title = self.titles.get(chat, f"Группа {grade} класса ({chat})")
            buttons.append([{"text": title[:64], "callback_data": f"register-bind:{draft['token']}:{chat}"}])
        await self.send(user, f"Канал «{draft['title']}». К какой группе его привязать?", buttons)

    async def callback(self, query):
        action = query.get("data", "")
        group = re.fullmatch(r"register-group:([7-9]|10|11)", action)
        bind = re.fullmatch(r"register-bind:([A-Za-z0-9_-]+):(-?[0-9]{1,19})", action)
        if not group and not bind:
            return False
        message = query.get("message", {})
        chat = message.get("chat", {})
        user = query.get("from", {}).get("id")
        if user not in self.config.admin_ids():
            await self.telegram.call("answerCallbackQuery", {"callback_query_id": query["id"],
                                     "text": "Настройки доступны администратору бота."})
            return True
        await self.telegram.call("answerCallbackQuery", {"callback_query_id": query["id"]})
        if group and chat.get("type") in {"group", "supergroup"}:
            await self.register_group(chat, int(group[1]), message.get("message_thread_id"))
        if bind and chat.get("type") == "private" and chat.get("id") == user:
            draft = self.draft(user)
            target = int(bind[2])
            if not draft or draft.get("token") != bind[1] or target and target not in self.config.groups:
                await self.send(user, "Эта настройка устарела. Начните заново командой /reg_c.")
                return True
            with self.store.transaction() as con:
                con.execute("INSERT INTO registered_channels VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET "
                            "title=excluded.title,url=excluded.url", (draft["id"], draft["title"], draft["url"]))
                con.execute("INSERT INTO channel_bindings VALUES (?,?) ON CONFLICT(chat) DO UPDATE SET "
                            "channel=excluded.channel", (target, draft["id"]))
                con.execute("DELETE FROM sessions WHERE id=?", (f"registration:{user}",))
            self.load()
            label = self.titles.get(target, f"группа {self.config.groups.get(target)} класса") if target else "основной канал"
            await self.send(user, f"Канал «{draft['title']}» сохранён. Назначение: {label}.")
        return True
