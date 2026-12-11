import asyncio
import hashlib
import json
import logging
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .render import slices
from .solver import Answer, Unavailable
from .telegram import Rejected, UnknownDelivery, mention_text, subscribed

WAITING = (
    "<b>✦ Cube LLM</b>\n\nВаш запрос принят. Подготавливаю решение и проверяю детали задания.\n"
    "<i>Готовый ответ появится здесь.</i>"
)
LIMIT = (
    "Ваш лимит — 1 ответ в сутки. На сегодня он исчерпан. Подпишитесь на необходимые каналы "
    "и нажмите „Проверить подписку“, чтобы снять ограничение, или воспользуйтесь ботом завтра."
)
USED = (
    "Ваш бесплатный ответ на сегодня использован. Подпишитесь на необходимые каналы, "
    "чтобы снять суточный лимит."
)
TEMPORARY = "Не удалось проверить подписки. Повторите обращение позже."
LOG = logging.getLogger("cube.bot")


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

    async def missing(self, chat, user):
        grade = self.config.groups[chat]
        try:
            channels = {self.config.channels[g].id: self.config.channels[g] for g in (grade, 0)}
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
                member = await self.telegram.call("getChatMember", {"chat_id": channel.id, "user_id": user})
                if not subscribed(member):
                    missing.append(channel)
        return missing

    async def handle(self, update):
        if "callback_query" in update:
            await self.callback(update["callback_query"])
            return
        message = update.get("message") or update.get("edited_message")
        if not message or not self.allowed(message["chat"]):
            return
        sender = message.get("from", {})
        if message.get("sender_chat") or sender.get("is_bot") or not sender.get("id"):
            return
        text = mention_text(message, self.username)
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
            await self.admit(update["update_id"], message, text)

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
            captions = [item[2] if item[2] is not None else item[1].get("caption", "") for item in items]
            await self.admit(update, message, "\n".join(filter(None, captions)), photos)

    def reply(self, job):
        return {
            "chat_id": job["chat"],
            **({"message_thread_id": job["thread"]} if job["thread"] else {}),
            "reply_parameters": {"message_id": job["message"], "allow_sending_without_reply": True},
        }

    async def admit(self, update, message, text, photos=None):
        chat, mid = message["chat"]["id"], message["message_id"]
        user = message["from"]["id"]
        media_group = message.get("media_group_id")
        job_id = f"{chat}:album:{user}:{media_group}" if media_group else f"{chat}:{mid}"
        thread = message.get("message_thread_id") if message.get("is_topic_message") else None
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
            missing = await self.missing(chat, user)
            if missing and not self.store.reserve_quota(user, self.day(), job_id):
                await self.notice(job, LIMIT, missing, throttle=True)
                self.store.finish(job_id, False)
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
                            (json.dumps({"text": text, "photos": photos}, ensure_ascii=False), job_id))
            self.wake.set()
        except (Rejected, UnknownDelivery, Unavailable) as error:
            self.store.finish(job_id, False)
            try:
                await self.telegram.call("sendMessage", self.reply(job) | {
                    "text": str(error) if isinstance(error, Unavailable) else TEMPORARY,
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
                f"Подписки подтверждены. Суточный лимит снят. Повторите обращение к @{self.username}.",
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
            con.execute("DELETE FROM jobs WHERE state='admission'")
            con.execute(
                "UPDATE jobs SET state='resume' WHERE state='solving' AND waiting IS NOT NULL "
                "AND (output IS NOT NULL OR id NOT IN (SELECT id FROM spending))"
            )
            con.execute("UPDATE jobs SET state='uncertain',input=NULL WHERE state IN ('waiting','solving','delivery')")
        offset = None
        worker = asyncio.create_task(self.worker())
        try:
            while True:
                try:
                    updates = await self.telegram.call("getUpdates", {
                        "timeout": 35, "allowed_updates": ["message", "edited_message", "callback_query"],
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
            for task in self.album_tasks:
                task.cancel()
            await asyncio.gather(worker, *self.album_tasks, return_exceptions=True)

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
        job_id = job["id"]
        chat = job["chat"]
        if chat not in self.config.groups:
            if job["progress"]:
                raise UnknownDelivery("partial")
            self.store.finish(job_id, False)
            return
        try:
            if job["state"] in {"queued", "resume"}:
                if time.time() - job["created"] > 600:
                    await self.status(job, "Время ожидания истекло. Повторите обращение.")
                    self.store.finish(job_id, False)
                    return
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
                    await self.status(job, LIMIT)
                    self.store.finish(job_id, False)
                    return
                input_data = json.loads(job["input"])
                images = [await self.telegram.download(file_id, 4_000_000) for file_id in input_data["photos"]]
                if sum(map(len, images)) > 12_000_000:
                    raise Unavailable("Фотографии слишком большие. Пришлите меньше страниц.")
                if not input_data["text"] and not images:
                    raise Unavailable("Пришлите условие задания текстом или на фотографии.")
                answer, question = await self.solver.solve(job_id, input_data["text"], images)
                if question:
                    await self.status(job, question)
                    self.store.finish(job_id, False)
                    return
                if answer is None:
                    raise Unavailable("Не удалось подготовить ответ.")
                self.store.run("UPDATE jobs SET state='ready',output=?,input=NULL WHERE id=?",
                               (answer.model_dump_json(), job_id))
            else:
                answer = Answer.model_validate_json(job["output"])
            files = None
            plain = answer.plain()
            if answer.format == "png":
                try:
                    files = await self.renderer.render(answer)
                except Exception as error:
                    LOG.warning("PNG недоступен: %s", type(error).__name__)
                    plain = "PNG сформировать не удалось. Полное решение ниже.\n\n" + plain
            missing = await self.processing_membership(job)
            if not self.authorize(job, missing):
                if job["progress"]:
                    raise UnknownDelivery("partial")
                await self.status(job, LIMIT)
                self.store.finish(job_id, False)
                return
            await self.deliver(job, plain, files)
            if missing:
                try:
                    await self.notice(job, USED, missing)
                except (Rejected, UnknownDelivery):
                    pass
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
        except (Rejected, UnknownDelivery, KeyError):
            raise Unavailable(TEMPORARY) from None

    def authorize(self, job, missing):
        if job["chat"] not in self.config.groups:
            return False
        if missing:
            return self.store.reserve_quota(job["user"], self.day(), job["id"])
        self.store.settle_quota(job["id"], False)
        return True

    async def status(self, job, text):
        if job["chat"] not in self.config.groups:
            return
        if job["waiting"]:
            try:
                await self.telegram.call("editMessageText", {
                    "chat_id": job["chat"], "message_id": job["waiting"], "text": text,
                })
                return
            except Rejected:
                pass
        await self.telegram.call("sendMessage", self.reply(job) | {"text": text})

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
            part = parts[index]
            self.store.run("UPDATE jobs SET state='delivery' WHERE id=?", (job["id"],))
            if index == 0:
                try:
                    if pngs:
                        await self.telegram.call("editMessageMedia", {
                            **edit, "media": json.dumps({"type": "document", "media": "attach://page"}),
                        }, {"page": ("solution-1.png", part, "image/png")})
                    else:
                        await self.telegram.call("editMessageText", edit | {"text": part})
                except Rejected:
                    fallback = True
            if index or fallback:
                if pngs:
                    data = {k: json.dumps(v) if isinstance(v, dict) else str(v) for k, v in reply.items()}
                    await self.telegram.call("sendDocument", data, {
                        "document": (f"solution-{index + 1}.png", part, "image/png"),
                    })
                else:
                    await self.telegram.call("sendMessage", reply | {"text": part})
            self.store.record_delivery(job["id"], index + 1, index + 1 == len(parts), fallback)
        if fallback:
            try:
                await self.telegram.call("deleteMessage", edit)
            except (Rejected, UnknownDelivery):
                pass
