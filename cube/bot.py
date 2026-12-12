import asyncio
import base64
import hashlib
import html
import json
import logging
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .membership import Banned, banned, channel_event, mark_bot_rights, record_off_topic, topic_banned, welcome_transition
from .render import slices
from .school import BAN, VERSION, Lesson, OffTopic, command, local_response
from .solver import Answer, ProviderError, RelayUnavailable, Unavailable
from .telegram_format import html_reply, readable
from .telegram import Rejected, UnknownDelivery, mention_text, subscribed

WAITING = (
    "<b>✦ Cube LLM</b>\n\nВаш запрос принят. Подготавливаю решение и проверяю детали задания.\n"
    "<i>Готовый ответ появится здесь.</i>"
)
LIMIT = (
    "Ваш лимит — 1 ответ в сутки. На сегодня он исчерпан. Подпишитесь на необходимые каналы "
    "и нажмите „Проверить подписку“, чтобы снять ограничение, или воспользуйтесь ботом завтра."
)
DAILY_LIMIT = "Суточный лимит запросов исчерпан. Посмотрите остаток в /referrals в личном чате с ботом."
PRIVATE_LOCKED = "Для запросов в ЛС нужно 40 подтверждённых приглашений. Прогресс и ссылка доступны в /referrals."
DOCKER_FILE = re.compile(r"(?i)\b(?:dockerfile(?:s|[-.][\w.-]+)?|(?:docker-)?compose(?:[.-][\w-]+)*\.ya?ml)\b")
USED = (
    "Ваш бесплатный ответ на сегодня использован. Подпишитесь на необходимые каналы, "
    "чтобы получить доступ к общему суточному лимиту."
)
TEMPORARY = "Не удалось проверить подписки. Повторите обращение позже."
LOG = logging.getLogger("cube.bot")


REPLY_WINDOW_SECONDS = 60
PHOTO_REPLY_WINDOW_SECONDS = 120
TIMEOUT_NOTICE = "Не успел подготовить ответ. Отправьте запрос ещё раз."
RELAY_NOTICE = "Сервис решения временно недоступен. Попробуйте чуть позже."
DELIVERY_RESERVE_SECONDS = 3
RENDER_RESERVE_SECONDS = 7


def requested_photo(request):
    return bool(re.search(
        r"(?i)\b(?:в (?:виде )?(?:фото|картинки)|(?:ответь|реши|пришли|отправь|покажи|сделай)"
        r"\s+(?:(?:ответ|решение)\s+)?(?:фото|фотографией|картинкой|изображением|png))\b",
        request,
    )) and not re.search(r"(?i)\bбез\s+(?:картинки|фото)\b", request)


def requested_text(request):
    return bool(re.search(r"(?i)\b(?:ответь|реши|пришли|отправь)\s+(?:(?:ответ|решение|только)\s+)*текстом\b|\bбез\s+(?:картинки|фото)\b", request))


def solution_format(answer, request, has_images):
    if requested_photo(request):
        return "png"
    if requested_text(request):
        return "text"
    if has_images or len(answer.plain()) >= 950 or len(answer.sections) >= 3:
        return "png"
    return answer.format


class QuotaReached(Unavailable):
    def __init__(self, missing, private=False):
        super().__init__("Для запросов в ЛС подпишитесь на основной канал." if missing and private else LIMIT if missing else DAILY_LIMIT)
        self.missing = missing


class Bot:
    def __init__(self, config, store, telegram, solver, renderer):
        self.config = config
        self.store = store
        self.telegram = telegram
        self.solver = solver
        self.renderer = renderer
        self.username = ""
        self.bot_id = 0
        self.albums = {}
        self.album_tasks = set()
        self.wake = asyncio.Event()
        self.member_slots = asyncio.Semaphore(2)

    def allowed(self, chat):
        return chat.get("type") in {"group", "supergroup"} and chat.get("id") in self.config.groups

    def day(self):
        return datetime.now(ZoneInfo(self.config.get("DAILY_QUOTA_TIMEZONE", "Europe/Minsk"))).date().isoformat()

    def ban_message(self, user):
        if topic_banned(self.store, user):
            return "Доступ заблокирован бессрочно за 5 обращений вне школьной темы."
        return BAN

    def off_topic_warning(self, job, message):
        targets = {job["chat"], *(channel.id for channel in self.config.channels.values())}
        count = record_off_topic(self.store, job, targets)
        if count == 5:
            return self.ban_message(job["user"])
        return f"{message}\n\nПредупреждение {count}/5. После пятого доступ блокируется бессрочно."

    async def enforce_topic_bans(self):
        for target in self.store.rows(
            "SELECT user,chat FROM topic_ban_targets WHERE retry_at<=? ORDER BY retry_at LIMIT 10",
            (time.time(),),
        ):
            user, chat = target["user"], target["chat"]
            try:
                async with asyncio.timeout(4):
                    await self.telegram.call("banChatMember", {"chat_id": chat, "user_id": user})
            except (Rejected, UnknownDelivery, TimeoutError) as error:
                LOG.warning("Бан Telegram для чата %s отложен: %s", chat, type(error).__name__)
                self.store.run("UPDATE topic_ban_targets SET retry_at=? WHERE user=? AND chat=?",
                               (time.time() + 60, user, chat))
            else:
                self.store.run("DELETE FROM topic_ban_targets WHERE user=? AND chat=?", (user, chat))

    async def missing(self, chat, user):
        if banned(self.store, user):
            raise Banned(BAN)
        grades = (0,) if chat == user else (self.config.groups[chat], 0)
        try:
            channels = {self.config.channels[g].id: self.config.channels[g] for g in grades}
        except KeyError:
            raise Rejected("channel_config") from None
        missing = []
        for channel in channels.values():
            async with self.member_slots:
                admin = await self.telegram.call("getChatMember", {"chat_id": channel.id, "user_id": self.bot_id})
                status = admin.get("status")
                diagnosis = json.dumps({"checked": time.time(), "administrator": status in {"creator", "administrator"}})
                self.store.run("INSERT OR REPLACE INTO kv VALUES (?,?)",
                               (f"channel_diagnostic_{channel.id}", diagnosis))
                if status not in {"creator", "administrator"}:
                    raise Rejected("channel_permissions")
                self.store.run("INSERT OR IGNORE INTO membership(channel,user) VALUES (?,?)", (channel.id, user))
                before = self.store.rows("SELECT update_id FROM membership WHERE channel=? AND user=?", (channel.id, user))
                rights_before = self.store.kv(f"channel_event_{channel.id}", {})
                member = await self.telegram.call("getChatMember", {"chat_id": channel.id, "user_id": user})
                after = self.store.rows("SELECT update_id FROM membership WHERE channel=? AND user=?", (channel.id, user))
                if before != after or rights_before != self.store.kv(f"channel_event_{channel.id}", {}):
                    raise Rejected("membership_changed")
                if banned(self.store, user):
                    raise Banned(BAN)
                if not subscribed(member):
                    missing.append(channel)
                else:
                    self.store.run("UPDATE membership SET present=1 WHERE channel=? AND user=?",
                                   (channel.id, user))
        return missing

    async def private_request(self, message):
        chat = message["chat"]["id"]
        text = message.get("text", message.get("caption", ""))
        command = re.fullmatch(r"/(start|referrals)(?:@\w+)?(?: +(ref_[A-Za-z0-9_-]{1,48}))?", text.strip())
        user = message["from"]["id"]
        if banned(self.store, user):
            await self.telegram.call("sendMessage", {"chat_id": chat, "text": self.ban_message(user)})
            return None
        code = command[2][4:] if command and command[1] == "start" and command[2] else None
        link = self.store.referral_start(user, code, secrets.token_urlsafe(12))
        confirmed, pending = self.store.referral_counts(user)
        if command:
            cap = 15 + 2 * confirmed
            used, private = self.store.rows(
                "SELECT COALESCE(SUM(cost),0) AS cost,COALESCE(SUM(private),0) AS direct "
                "FROM daily_requests WHERE user=? AND day=?", (user, self.day()),
            )[0].values()
            access = (f"Осталось запросов в ЛС: {min(40 - private, max(0, cap - used) // 2)} из 40."
                      if confirmed >= 40 else f"До доступа к запросам в ЛС: {40 - confirmed}.")
            await self.telegram.call("sendMessage", {"chat_id": chat, "text": (
                f"Ваша ссылка: https://t.me/{self.username}?start=ref_{link}\n\n"
                f"Подтверждено: {confirmed}. Ожидают подтверждения: {pending}.\n"
                f"Остаток общего лимита: {max(0, cap - used)} из {cap}. {access}\n\n"
                "Приглашение засчитывается после первого ответа в группе с активными подписками. "
                "Ответ в ЛС расходует два запроса из общего лимита."
            )})
            return None
        cited = message.get("reply_to_message", {})
        if message.get("document") or cited.get("document") or DOCKER_FILE.search(
            text + "\n" + cited.get("text", cited.get("caption", ""))
        ):
            await self.telegram.call("sendMessage", {"chat_id": chat, "text":
                "В ЛС принимаются текст и фотографии. Dockerfile и файлы Compose запрещены."})
            return None
        if confirmed < 40:
            await self.telegram.call("sendMessage", {"chat_id": chat, "text": PRIVATE_LOCKED})
            return None
        return text if text or message.get("photo") else None

    async def handle(self, update):
        for kind in ("chat_member", "my_chat_member"):
            if kind in update:
                await self.member_update(update[kind], kind, update["update_id"])
                return
        if "callback_query" in update:
            await self.callback(update["callback_query"])
            return
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        private = message["chat"].get("type") == "private"
        if not private and not self.allowed(message["chat"]):
            return
        if message.get("new_chat_members"):
            await self.welcome(message["chat"]["id"], message["new_chat_members"], message["date"], "message",
                               message.get("message_thread_id") if message.get("is_topic_message") else None)
            return
        if message.get("left_chat_member"):
            welcome_transition(self.store, message["chat"]["id"], message["left_chat_member"]["id"],
                               message["date"], False, "message")
            return
        sender = message.get("from", {})
        if message.get("sender_chat") or sender.get("is_bot") or not sender.get("id"):
            return
        if private and message["chat"]["id"] != sender["id"]:
            return
        text = await self.private_request(message) if private else mention_text(message, self.username)
        if private and text is None:
            return
        group = message.get("media_group_id")
        if group and message.get("photo") and "edited_message" not in update:
            key = (message["chat"]["id"], sender["id"], group)
            if key not in self.albums:
                if len(self.albums) >= 100:
                    return
                self.albums[key] = {}
                task = asyncio.create_task(self.album(key))
                self.album_tasks.add(task)
                task.add_done_callback(self.album_tasks.discard)
            self.albums[key][message["message_id"]] = (update["update_id"], message, text)
            return
        if text is not None:
            subject, text = (None, text) if private else self.subject_command(message, text)
            await self.admit(update["update_id"], message, text, subject=subject)

    async def member_update(self, event, kind, update_id):
        chat = event["chat"]
        chat_id = chat["id"]
        if chat_id in {self.config.channels[g].id for g in {0, *self.config.groups.values()}
                       if g in self.config.channels}:
            if kind == "my_chat_member":
                mark_bot_rights(self.store, chat_id, event, update_id)
            else:
                channel_event(self.store, chat_id, event, update_id)
            return
        if kind != "chat_member" or not self.allowed(chat):
            return
        new = event["new_chat_member"]
        try:
            old_present = subscribed(event["old_chat_member"])
            new_present = subscribed(new)
        except Rejected:
            return
        if new_present and not old_present:
            await self.welcome(chat_id, [new["user"]], event["date"], "member")
        elif old_present and not new_present:
            welcome_transition(self.store, chat_id, new["user"]["id"], event["date"], False, "member")

    async def welcome(self, chat, users, stamp, source, thread=None):
        grade = self.config.groups.get(chat)
        if grade not in range(7, 12):
            return
        channels = {self.config.channels[g].id: self.config.channels[g] for g in (0, grade)
                    if g in self.config.channels}
        for user in users:
            if user.get("is_bot") or not user.get("id") or user["id"] == self.bot_id:
                continue
            if not welcome_transition(self.store, chat, user["id"], stamp, True, source):
                continue
            name = html.escape(user.get("first_name", "участник")[:100])
            mention = f'<a href="tg://user?id={int(user["id"])}">{name}</a>'
            username = html.escape(self.username)
            custom = self.store.kv("templates", {}).get("welcome")
            text = (
                f"<b>✦ Cube LLM · {grade} класс</b>\nПривет, {mention}!\n\n"
                + (html.escape(custom) + "\n\n" if custom else "")
                + "<b>Как задать вопрос</b>\n"
                f"• <b>Текстом:</b> @{username} физика — объясни закон Ома.\n"
                f"• <b>С фото:</b> прикрепи снимок задания с подписью @{username} химия.\n"
                f"• <b>В ответ на сообщение:</b> ответь на задание и упомяни @{username}.\n\n"
                "<b>Доступ</b>\n"
                "С подписками — 15 запросов в сутки, без подписки — один. "
                f"За каждого подтверждённого друга — ещё два запроса в сутки. Ссылка в /referrals в ЛС @{username}.\n"
                "Если нужен ответ картинкой, добавь «пришли решение в фото».\n"
                "Пять обращений вне школьной темы приводят к бессрочной блокировке. "
                "Для подтверждённых отписок действует отдельное правило трёх страйков."
            )
            try:
                await self.telegram.call("sendMessage", {
                    "chat_id": chat, "text": text, "parse_mode": "HTML",
                    **({"message_thread_id": thread} if thread else {}),
                    "reply_markup": {"inline_keyboard": [
                        [{"text": channel.label, "url": channel.url}] for channel in channels.values()
                    ]},
                })
            except (Rejected, UnknownDelivery):
                pass

    async def album(self, key):
        await asyncio.sleep(0.9)
        items = [self.albums[key][k] for k in sorted(self.albums[key])]
        del self.albums[key]
        source = next((item for item in items if item[2] is not None), None)
        if source:
            update, message, _ = source
            user = message["from"]["id"]
            items = [item for item in items if item[1]["from"]["id"] == user][:10]
            photos = [item[1]["photo"][-1]["file_id"] for item in items]
            subject, payload = self.subject_command(message, source[2])
            captions = [payload if item is source else (
                item[2] if item[2] is not None else item[1].get("caption", "")
            ) for item in items]
            await self.admit(update, message, "\n".join(filter(None, captions)), photos, subject)

    def subject_command(self, message, text):
        tail = mention_text(message, self.username, after=True)
        subject, rest = command(tail or "")
        if subject and tail and text.endswith(tail):
            return subject, (text[:-len(tail)] + rest).strip()
        return subject, text

    def reply(self, job):
        return {
            "chat_id": job["chat"],
            **({"message_thread_id": job["thread"]} if job["thread"] else {}),
            "reply_parameters": {"message_id": job["message"], "allow_sending_without_reply": True},
        }

    async def admit(self, update, message, text, photos=None, subject=None):
        chat, mid = message["chat"]["id"], message["message_id"]
        user = message["from"]["id"]
        media_group = message.get("media_group_id")
        job_id = f"{chat}:album:{user}:{media_group}" if media_group else f"{chat}:{mid}"
        thread = message.get("message_thread_id") if message.get("is_topic_message") else None
        requested_format = text
        cited_text = ""
        if photos is None:
            cited = message.get("reply_to_message", {})
            same_chat = cited.get("chat", {}).get("id") == chat
            if same_chat and not message.get("photo"):
                cited_text = cited.get("text", cited.get("caption", ""))
                text = "\n".join(filter(None, [text, cited_text]))
            source = message if message.get("photo") else cited if same_chat else {}
            photos = [source["photo"][-1]["file_id"]] if source.get("photo") else []
        if self.store.disk_bytes() >= int(self.config.get("STORAGE_LIMIT_BYTES", "10000000000")):
            return
        if not self.store.run(
            "INSERT OR IGNORE INTO jobs(id,update_id,chat,message,thread,user,created,state) "
            "VALUES (?,?,?,?,?,?,?,'admission')", (job_id, update, chat, mid, thread, user, time.time()),
        ):
            return
        job = {"id": job_id, "chat": chat, "message": mid, "thread": thread, "user": user}
        try:
            if banned(self.store, user):
                raise Banned(BAN)
            missing = await self.missing(chat, user)
            if not self.authorize(job, missing):
                self.store.count_access_denial(self.day(), "quota")
                if missing and chat != user:
                    await self.notice(job, LIMIT, missing, throttle=True)
                else:
                    await self.status(job | {"waiting": None}, str(QuotaReached(missing, chat == user)),
                                      self.channel_links(missing) if missing else None)
                self.store.finish(job_id, False)
                return
            service = None
            if chat != user and not photos and not cited_text:
                service = local_response(text, self.username, self.store.kv("templates", {}))
            if isinstance(service, OffTopic):
                service = self.off_topic_warning(job, service)
            if service or (subject and not text and not photos):
                self.store.finish(job_id, False)
                try:
                    await self.telegram.call("sendMessage", self.reply(job) | {
                        "text": service or "Отправьте условие задания текстом или фотографией.",
                    })
                except (Rejected, UnknownDelivery):
                    pass
                return
            settings = self.store.kv("settings", {})
            if settings.get("paused") or len(text) > 16000:
                raise Unavailable("Приём этого задания временно недоступен.")
            with self.store.transaction() as con:
                count = con.execute(
                    "SELECT COUNT(*) FROM jobs WHERE state IN ('queued','resume','waiting','solving','ready','delivery')"
                ).fetchone()[0]
                if count >= settings.get("queue_limit", 20):
                    raise Unavailable("Очередь заполнена. Повторите обращение позже.")
                con.execute("UPDATE jobs SET state='queued',input=? WHERE id=?",
                            (json.dumps({"text": text, "photos": photos, "subject": subject, "format_request": requested_format}, ensure_ascii=False), job_id))
            self.wake.set()
        except (Rejected, UnknownDelivery, Unavailable) as error:
            self.store.finish(job_id, False)
            if isinstance(error, (Rejected, UnknownDelivery)) and not isinstance(error, Banned):
                self.store.count_access_denial(self.day(), "telegram_unavailable")
            if isinstance(error, Banned):
                self.store.count_access_denial(self.day(), "ban")
                key = f"ban_notice_{user}"
                now = time.time()
                if now - self.store.kv(key, 0) < 60:
                    return
                self.store.run("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(now)))
            try:
                await self.telegram.call("sendMessage", self.reply(job) | {
                    "text": self.ban_message(user) if isinstance(error, Banned) else str(error) if isinstance(error, Unavailable) else TEMPORARY,
                })
            except (Rejected, UnknownDelivery):
                pass

    async def notice(self, job, text, missing, throttle=False):
        if throttle and self.store.rows(
            "SELECT 1 FROM callbacks WHERE chat=? AND user=? AND expires>? LIMIT 1",
            (job["chat"], job["user"], time.time() + 540),
        ):
            return
        action = secrets.token_urlsafe(24)
        markup = self.markup(missing, action)
        sent = await self.telegram.call("sendMessage", self.reply(job) | {"text": text, "reply_markup": markup})
        self.store.run("INSERT INTO callbacks VALUES (?,?,?,?,?)",
                       (action, job["chat"], job["user"], sent["message_id"], time.time() + 600))

    @staticmethod
    def channel_links(channels):
        return {"inline_keyboard": [[{"text": channel.label, "url": channel.url}] for channel in channels]}

    @staticmethod
    def markup(missing, action):
        return {"inline_keyboard": [
            *[[{"text": c.label, "url": c.url}] for c in missing],
            [{"text": "Проверить подписку", "callback_data": action}],
        ]}

    async def callback(self, query):
        msg = query.get("message", {})
        if not self.allowed(msg.get("chat", {})):
            return
        chat, user = msg["chat"]["id"], query.get("from", {}).get("id")
        action = query.get("data", "")
        args = (action, chat, user, msg.get("message_id"), time.time())
        valid = self.store.run(
            "DELETE FROM callbacks WHERE id=? AND chat=? AND user=? AND message=? AND expires>?", args
        )
        try:
            await self.telegram.call("answerCallbackQuery", {"callback_query_id": query["id"]} |
                                     ({} if valid else {"text": "Кнопка больше недоступна."}))
            if not valid:
                return
            if banned(self.store, user):
                self.store.count_access_denial(self.day(), "ban")
                await self.telegram.call("editMessageText", {
                    "chat_id": chat, "message_id": msg["message_id"], "text": self.ban_message(user),
                    "reply_markup": {"inline_keyboard": []},
                })
                return
            try:
                missing = await self.missing(chat, user)
            except (Rejected, UnknownDelivery):
                missing = None
            new = secrets.token_urlsafe(24)
            if missing:
                self.store.run("INSERT INTO callbacks VALUES (?,?,?,?,?)",
                               (new, chat, user, msg["message_id"], time.time() + 600))
            if missing is None:
                self.store.run("INSERT INTO callbacks VALUES (?,?,?,?,?)",
                               (new, chat, user, msg["message_id"], time.time() + 600))
            await self.telegram.call("editMessageText", {
                "chat_id": chat, "message_id": msg["message_id"],
                "text": TEMPORARY if missing is None else LIMIT if missing else
                f"Подписки подтверждены. Доступен общий суточный лимит. Повторите обращение к @{self.username}.",
                "reply_markup": self.markup(missing or [], new) if missing is None or missing else {"inline_keyboard": []},
            })
        except (Rejected, UnknownDelivery):
            return

    async def poll(self):
        self_id = await self.telegram.call("getMe")
        self.username, self.bot_id = self_id["username"], self_id["id"]
        await self.telegram.call("deleteWebhook", {"drop_pending_updates": False})
        self.store.run("DELETE FROM callbacks WHERE expires<=?", (time.time(),))
        with self.store.transaction() as con:
            con.execute("DELETE FROM quota WHERE job IN (SELECT id FROM jobs WHERE state='admission')")
            con.execute("DELETE FROM daily_requests WHERE job IN (SELECT id FROM jobs WHERE state='admission')")
            con.execute("DELETE FROM jobs WHERE state='admission'")
            con.execute(
                "UPDATE jobs SET state='resume' WHERE state='solving' AND waiting IS NOT NULL "
                "AND (output IS NOT NULL OR id NOT IN (SELECT id FROM spending))"
            )
            con.execute("UPDATE jobs SET state='uncertain',input=NULL WHERE state IN ('waiting','solving','delivery')")
        offset = None
        worker = asyncio.create_task(self.worker())
        moderation = asyncio.create_task(self.moderation_worker())
        try:
            while True:
                try:
                    updates = await self.telegram.call("getUpdates", {
                        "timeout": 35, "allowed_updates": ["message", "edited_message", "callback_query", "chat_member", "my_chat_member"],
                        **({"offset": offset} if offset is not None else {}),
                    })
                    for update in updates:
                        await self.handle(update)
                        offset = update["update_id"] + 1
                except (Rejected, UnknownDelivery):
                    LOG.warning("Telegram временно недоступен")
                    await asyncio.sleep(3)
        finally:
            worker.cancel()
            moderation.cancel()
            for task in self.album_tasks:
                task.cancel()
            await asyncio.gather(worker, moderation, *self.album_tasks, return_exceptions=True)

    async def moderation_worker(self):
        while True:
            await self.enforce_topic_bans()
            await asyncio.sleep(5)

    async def worker(self):
        while True:
            self.wake.clear()
            jobs = self.store.rows("SELECT * FROM jobs WHERE state IN ('queued','ready','resume') ORDER BY created LIMIT 1")
            if not jobs:
                await self.wake.wait()
                continue
            job = jobs[0]
            try:
                await self.process(job)
            except UnknownDelivery:
                self.store.run("UPDATE jobs SET state='uncertain',input=NULL WHERE id=?", (job["id"],))
            except Exception as error:
                LOG.warning("Задание завершилось ошибкой типа %s", type(error).__name__)
                recorded, = self.store.rows("SELECT state,progress FROM jobs WHERE id=?", (job["id"],))
                if recorded["state"] == "done":
                    continue
                if recorded["state"] == "delivery" or recorded["progress"]:
                    self.store.run("UPDATE jobs SET state='uncertain',input=NULL WHERE id=?", (job["id"],))
                else:
                    self.store.finish(job["id"], False)

    async def process(self, job):
        payload = json.loads(job["input"]) if job["state"] in {"queued", "resume"} else None
        if payload is not None:
            request = payload.get("format_request", payload["text"])
            photo = requested_photo(request) or bool(payload["photos"] and not requested_text(request))
        else:
            photo = json.loads(job["output"])["answer"]["format"] == "png"
        started = job["created"]
        deadline = started + (PHOTO_REPLY_WINDOW_SECONDS if photo else REPLY_WINDOW_SECONDS)
        try:
            async with asyncio.timeout(max(0, deadline - time.time())) as window:
                await self.process_job(job, deadline, window)
        except TimeoutError:
            saved, = self.store.rows("SELECT state,waiting,progress FROM jobs WHERE id=?", (job["id"],))
            if saved["state"] in {"done", "failed"}:
                return
            if saved["state"] in {"waiting", "delivery"} or saved["progress"]:
                self.store.run("UPDATE jobs SET state='uncertain',input=NULL WHERE id=?", (job["id"],))
                return
            LOG.warning("Истёк лимит ответа: state=%s elapsed=%.1fs", saved["state"], time.time() - started)
            await self.fail_request(job | {"waiting": saved["waiting"]}, TIMEOUT_NOTICE)

    async def fail_request(self, job, message):
        self.store.finish(job["id"], False)
        try:
            async with asyncio.timeout(DELIVERY_RESERVE_SECONDS):
                await self.status(job, message)
        except (Rejected, UnknownDelivery, TimeoutError):
            pass

    async def process_job(self, job, deadline, window):
        job_id = job["id"]
        chat = job["chat"]
        private = chat == job["user"]
        if not private and chat not in self.config.groups:
            if job["progress"]:
                raise UnknownDelivery("partial")
            self.store.finish(job_id, False)
            return
        try:
            if banned(self.store, job["user"]):
                raise Banned(BAN)
            if job["state"] in {"queued", "resume"}:
                if time.time() >= deadline - DELIVERY_RESERVE_SECONDS:
                    raise TimeoutError
                if not job["waiting"]:
                    if not self.store.run(
                        "UPDATE jobs SET state='waiting' WHERE id=? AND state='queued'", (job_id,)
                    ):
                        return
                    sent = await self.telegram.call("sendMessage", self.reply(job) | {
                        "text": WAITING, "parse_mode": "HTML",
                    })
                    job["waiting"] = sent["message_id"]
                    self.store.run("UPDATE jobs SET state='solving',waiting=? WHERE id=?", (job["waiting"], job_id))
                else:
                    self.store.run("UPDATE jobs SET state='solving' WHERE id=? AND state='resume'", (job_id,))
                missing = await self.processing_membership(job)
                if not self.authorize(job, missing):
                    raise QuotaReached(missing, private)
                input_data = json.loads(job["input"])
                images = [await self.telegram.download(file_id, 4_000_000) for file_id in input_data["photos"]]
                if sum(map(len, images)) > 12_000_000:
                    raise Unavailable("Фотографии слишком большие. Пришлите меньше страниц.")
                if not input_data["text"] and not images:
                    raise Unavailable("Пришлите условие задания текстом или на фотографии.")
                lesson = Lesson(self.config.groups[chat], input_data.get("subject"),
                                self.store.kv("templates", {}), self.username) if not private else None

                async def before_model():
                    channels = await self.processing_membership(job)
                    if not self.authorize(job, channels):
                        raise QuotaReached(channels, private)

                remaining = deadline - time.time() - DELIVERY_RESERVE_SECONDS
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    if private:
                        answer, question = await self.solver.solve_private(job_id, input_data["text"], images)
                    else:
                        answer, question = await self.solver.solve(job_id, input_data["text"], images, lesson, before_model)
                if isinstance(question, OffTopic):
                    question = self.off_topic_warning(job, question)
                if question:
                    await self.status(job, question)
                    self.store.finish(job_id, False)
                    return
                if answer is None:
                    raise Unavailable("Не удалось подготовить ответ.")
                answer = answer.model_copy(update={
                    "format": solution_format(answer, input_data.get("format_request", input_data["text"]), bool(images)),
                })
                api_photo = None
                if answer.format == "png":
                    photo_deadline = job["created"] + PHOTO_REPLY_WINDOW_SECONDS
                    if photo_deadline > deadline:
                        window.reschedule(asyncio.get_running_loop().time() + max(0, photo_deadline - time.time()))
                        deadline = photo_deadline
                    image_budget = deadline - time.time() - DELIVERY_RESERVE_SECONDS - RENDER_RESERVE_SECONDS
                    if image_budget > 0:
                        try:
                            async with asyncio.timeout(image_budget):
                                api_photo = base64.b64encode(await self.solver.generate_photo(answer, job_id)).decode()
                        except (RelayUnavailable, TimeoutError) as error:
                            LOG.warning("Фото Relay.fast недоступно: %s", type(error).__name__)
                stored_result = {
                    "policy": VERSION, "grade": lesson.grade if lesson else None, "answer": answer.model_dump(), "photo": api_photo,
                }
                self.store.run("UPDATE jobs SET state='ready',output=?,input=NULL WHERE id=?",
                               (json.dumps(stored_result, ensure_ascii=False), job_id))
            else:
                stored_result = json.loads(job["output"])
                if stored_result.get("policy") != VERSION or stored_result.get("grade") != self.config.groups.get(chat):
                    raise Unavailable("Учебные настройки изменились. Отправьте условие повторно.")
                answer = Answer.model_validate(stored_result["answer"])
            stored_photo = stored_result.get("photo")
            files = [base64.b64decode(stored_photo)] if stored_photo else None
            plain = readable(answer.plain())
            if answer.title == "Ответ" and len(answer.sections) == 1 and not answer.sections[0].heading:
                plain = readable(answer.sections[0].text)
            if answer.format == "png" and files is None:
                try:
                    remaining = deadline - time.time() - DELIVERY_RESERVE_SECONDS
                    if remaining <= 0:
                        raise TimeoutError
                    async with asyncio.timeout(min(RENDER_RESERVE_SECONDS, remaining)):
                        files = await self.renderer.render(answer)
                except Exception as error:
                    LOG.warning("PNG недоступен: %s", type(error).__name__)
                    files = None
            missing = await self.processing_membership(job)
            if not self.authorize(job, missing):
                if job["progress"]:
                    raise UnknownDelivery("partial")
                raise QuotaReached(missing, private)
            try:
                await self.deliver(job, plain, files)
            except Rejected:
                if not files or job["progress"]:
                    raise
                self.store.run("DELETE FROM delivery_checkpoint WHERE job=?", (job_id,))
                await self.deliver(job, plain, None)
            if missing:
                try:
                    await self.notice(job, USED, missing)
                except (Rejected, UnknownDelivery):
                    pass
        except QuotaReached as error:
            self.store.finish(job_id, False)
            action = secrets.token_urlsafe(24)
            markup = None
            if error.missing:
                markup = self.channel_links(error.missing) if private else self.markup(error.missing, action)
            try:
                status_id = await self.status(job, str(error), markup)
            except (Rejected, UnknownDelivery):
                return
            if status_id and markup and not private:
                self.store.run("INSERT INTO callbacks VALUES (?,?,?,?,?)",
                               (action, chat, job["user"], status_id, time.time() + 600))
        except Banned:
            self.store.finish(job_id, False)
            if not job["progress"]:
                try:
                    await self.status(job, self.ban_message(job["user"]))
                except (Rejected, UnknownDelivery):
                    pass
        except RelayUnavailable as error:
            status = error.status if isinstance(error, ProviderError) else None
            LOG.warning("Задание Relay.fast не завершено: %s http=%s elapsed=%.1fs",
                        type(error).__name__, status, time.time() - job["created"])
            await self.fail_request(job, RELAY_NOTICE)
        except (Rejected, Unavailable, ValueError) as error:
            if self.store.rows("SELECT 1 FROM jobs WHERE id=? AND progress>0", (job_id,)):
                raise UnknownDelivery("partial") from None
            try:
                await self.status(job, str(error) if isinstance(error, Unavailable) else
                                  "Не удалось завершить запрос. Повторите обращение позже.")
            except Rejected:
                pass
            self.store.finish(job_id, False)

    async def processing_membership(self, job):
        try:
            return await self.missing(job["chat"], job["user"])
        except Banned:
            raise
        except (Rejected, UnknownDelivery, KeyError):
            raise Unavailable(TEMPORARY) from None

    def authorize(self, job, missing):
        if banned(self.store, job["user"]):
            raise Banned(BAN)
        private = job["chat"] == job["user"]
        if not private and job["chat"] not in self.config.groups:
            return False
        return self.store.reserve_request(job["user"], self.day(), job["id"], private, not missing)

    async def status(self, job, text, markup=None):
        if job["chat"] != job["user"] and job["chat"] not in self.config.groups:
            return None
        payload = {"text": text}
        if markup is not None:
            payload["reply_markup"] = markup
        if job["waiting"]:
            try:
                await self.telegram.call("editMessageText", {
                    "chat_id": job["chat"], "message_id": job["waiting"], **payload,
                })
                return job["waiting"]
            except Rejected:
                pass
        sent = await self.telegram.call("sendMessage", self.reply(job) | payload)
        return sent["message_id"]

    async def deliver(self, job, plain, pngs):
        edit = {"chat_id": job["chat"], "message_id": job["waiting"]}
        reply = self.reply(job)
        parts = pngs or list(slices(plain, 2000))
        hashes = [hashlib.sha256(part if pngs else part.encode()).hexdigest() for part in parts]
        digest = hashlib.sha256(json.dumps([bool(pngs), hashes]).encode()).hexdigest()
        self.store.run("INSERT OR IGNORE INTO delivery_checkpoint(job,digest) VALUES (?,?)", (job["id"], digest))
        checkpoint, = self.store.rows("SELECT digest,cleanup FROM delivery_checkpoint WHERE job=?", (job["id"],))
        if checkpoint["digest"] != digest or job["progress"] >= len(parts):
            raise UnknownDelivery("delivery content changed")
        fallback = bool(checkpoint["cleanup"])
        for index in range(job["progress"], len(parts)):
            if banned(self.store, job["user"]):
                job["progress"] = index
                raise Banned(BAN)
            if index:
                job["progress"] = index
                missing = await self.processing_membership(job)
                if not self.authorize(job, missing):
                    raise UnknownDelivery("partial")
            part = parts[index]
            if pngs:
                extension, mime = ("jpg", "image/jpeg") if part.startswith(b"\xff\xd8\xff") else ("png", "image/png")
                photo = (f"solution-{index + 1}.{extension}", part, mime)
            self.store.run("UPDATE jobs SET state='delivery' WHERE id=?", (job["id"],))
            if index == 0:
                try:
                    if pngs:
                        await self.telegram.call("editMessageMedia", {
                            **edit, "media": json.dumps({"type": "photo", "media": "attach://page"}),
                        }, {"page": photo})
                    else:
                        await self.telegram.call("editMessageText", edit | {"text": html_reply(part), "parse_mode": "HTML"})
                except Rejected:
                    fallback = True
            if index or fallback:
                if pngs:
                    data = {k: json.dumps(v) if isinstance(v, dict) else str(v) for k, v in reply.items()}
                    await self.telegram.call("sendPhoto", data, {
                        "photo": photo,
                    })
                else:
                    await self.telegram.call("sendMessage", reply | {"text": html_reply(part), "parse_mode": "HTML"})
            self.store.record_delivery(job["id"], index + 1, index + 1 == len(parts), fallback)
        if fallback:
            try:
                await self.telegram.call("deleteMessage", edit)
            except (Rejected, UnknownDelivery):
                pass
