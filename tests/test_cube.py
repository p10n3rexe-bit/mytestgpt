import asyncio
import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from cube.app import create_app
from cube.bot import Bot, WAITING
from cube.config import Config
from cube.render import pages
from cube.solver import Answer, Solver, Task, identity, select_model
from cube.store import Store
from cube.telegram import mention_text, subscribed, Rejected, UnknownDelivery


def config():
    values = {"chat_id_1": "-1001", "chat_grade_1": "7", "chat_id_10": "-1002", "chat_grade_10": "10",
              "MAIN_CHANNEL_ID": "-900", "MAIN_CHANNEL_URL": "https://t.me/example_main"}
    for grade in range(7, 12):
        values[f"GRADE_{grade}_CHANNEL_ID"] = str(-900 - grade)
        values[f"GRADE_{grade}_CHANNEL_URL"] = f"https://t.me/example_class_{grade}"
    return Config(values)


def message(number=1, chat=-1001, kind="supergroup", mention="@CUBEBOT", photo=False):
    text = "🙂 " + mention + " Сколько будет 2+3?"
    fields = {"message_id": number, "chat": {"id": chat, "type": kind}, "from": {"id": 50},
              "is_topic_message": True, "message_thread_id": 12}
    entity = [{"type": "mention", "offset": 3, "length": len(mention)}]
    if photo:
        fields.update(photo=[{"file_id": "mock-photo"}], caption=text, caption_entities=entity)
    else:
        fields.update(text=text, entities=entity)
    return fields


def answer(format="text"):
    return Answer.model_validate({
        "title": "Самастойная работа", "grade": 7, "subject": "chemistry", "format": format,
        "sections": [{"number": "1*", "text": r"Дано: \(\frac{1}{2}\) і \(\ce{H2O}\). <script>1</script>",
                      "table": [["Рэчыва", "Колькасць"], ["Вада", "2"]]}],
    })


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.left = set()
        self.no_admin = False
        self.fail_edit = False
        self.unknown_edit = False

    async def call(self, method, data=None, files=None):
        self.calls.append((method, data))
        if method == "getChatMember":
            if data["user_id"] == 10:
                return {"status": "member" if self.no_admin else "administrator"}
            return {"status": "left" if data["chat_id"] in self.left else "member"}
        if method == "sendMessage":
            return {"message_id": 100 + len(self.calls)}
        if method.startswith("edit"):
            if self.fail_edit:
                raise Rejected(method)
            if self.unknown_edit:
                raise UnknownDelivery(method)
        return True

    async def download(self, file_id, limit):
        self.calls.append(("download", file_id))
        return b"photo"


class FakeSolver:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def solve(self, *_):
        self.calls += 1
        return self.result, None


class FakeRenderer:
    async def render(self, _):
        return [b"page1", b"page2"]


def bot(tmp_path, fmt="text"):
    service = Bot(config(), Store(tmp_path), FakeTelegram(), FakeSolver(answer(fmt)), FakeRenderer())
    service.username, service.bot_id = "CubeBot", 10
    return service


async def run_one(service, incoming, update=1):
    await service.handle({"update_id": update, "message": incoming})
    jobs = service.store.rows("SELECT * FROM jobs WHERE state='queued'")
    for job in jobs:
        await service.process(job)


@pytest.mark.parametrize("kind,chat,name", [
    ("private", -1001, "@CubeBot"), ("channel", -1001, "@CubeBot"),
    ("supergroup", -1999, "@CubeBot"), ("group", -1001, "@CubeBot_more"),
    ("group", -1001, "@OtherBot"),
])
def test_ignored(tmp_path, kind, chat, name):
    service = bot(tmp_path)
    asyncio.run(run_one(service, message(chat=chat, kind=kind, mention=name, photo=True)))
    assert not service.telegram.calls
    assert not service.store.rows("SELECT id FROM jobs")


def test_utf16_and_command():
    assertion = message()
    assert mention_text(assertion, "cubebot") == "🙂  Сколько будет 2+3?"
    assertion["entities"][0]["type"] = "bot_command"
    assert mention_text(assertion, "cubebot") is None
    assertion["reply_to_message"] = message()
    assert mention_text(assertion, "cubebot") is None


def test_config():
    cfg = config()
    assert cfg.groups == {-1001: 7, -1002: 10}
    assert not Config({}).groups
    cfg = Config({"chat_id_6": "-1", "chat_grade_6": "8", "chat_id_7": "-1", "chat_grade_7": "9",
                  "chat_id_3": "9223372036854775808", "chat_grade_3": "10"})
    assert not cfg.groups and len(cfg.diagnostics) >= 2


@pytest.mark.parametrize("grade", range(7, 12))
def test_grades(tmp_path, grade):
    service = bot(tmp_path)
    service.config.groups[-1001] = grade
    assert asyncio.run(service.missing(-1001, 50)) == []
    actual = [data["chat_id"] for _, data in service.telegram.calls if data["user_id"] == 50]
    assert set(actual) == {-900 - grade, -900}


def test_membership_status():
    assert subscribed({"status": "creator"})
    assert subscribed({"status": "restricted", "is_member": True})
    assert not subscribed({"status": "restricted", "is_member": False})
    assert not subscribed({"status": "kicked"})
    with pytest.raises(Rejected):
        subscribed({"status": "unknown"})


def test_quota_two_groups_and_delivery(tmp_path):
    service = bot(tmp_path)
    service.telegram.left.add(-900)
    asyncio.run(run_one(service, message(photo=True)))
    calls = service.telegram.calls
    waiting_index = next(i for i, (method, data) in enumerate(calls)
                         if method == "sendMessage" and data["text"] == WAITING)
    assert calls[waiting_index][1]["message_thread_id"] == 12
    assert next(i for i, (method, _) in enumerate(calls) if method == "download") > waiting_index
    assert any(method == "editMessageText" for method, _ in calls)
    asyncio.run(run_one(service, message(number=2, chat=-1002, photo=True), 2))
    assert service.solver.calls == 1
    assert len([1 for method, _ in service.telegram.calls if method == "download"]) == 1
    assert Store(tmp_path).rows("SELECT state FROM quota") == [{"state": "used"}]


def test_album_photo_and_duplicate_update(tmp_path):
    service = bot(tmp_path)
    first, second = message(photo=True), message(number=2, photo=True)
    first["media_group_id"] = second["media_group_id"] = "sample"
    first["caption_entities"] = []
    second["photo"] = [{"file_id": "second-page"}]

    async def scenario():
        await service.handle({"update_id": 1, "message": first})
        assert service.telegram.calls == []
        await service.handle({"update_id": 2, "message": second})
        await asyncio.gather(*service.album_tasks)
        await service.handle({"update_id": 3, "edited_message": second})
        job, = service.store.rows("SELECT * FROM jobs")
        await service.process(job)

    asyncio.run(scenario())
    assert [data for method, data in service.telegram.calls if method == "download"] == ["mock-photo", "second-page"]
    assert service.solver.calls == 1


def test_no_channel_rights(tmp_path):
    service = bot(tmp_path)
    service.telegram.no_admin = True
    asyncio.run(run_one(service, message(photo=True)))
    assert service.solver.calls == 0
    assert not any(method == "download" or data.get("text") == WAITING
                   for method, data in service.telegram.calls)


def test_recheck_revocation(tmp_path):
    service = bot(tmp_path)
    asyncio.run(service.handle({"update_id": 1, "message": message()}))
    job, = service.store.rows("SELECT * FROM jobs")
    service.config.groups.clear()
    asyncio.run(service.process(job))
    assert service.solver.calls == 0
    assert set(method for method, _ in service.telegram.calls) == {"getChatMember"}


def test_png_replaces_waiting_and_delivers_remaining(tmp_path):
    service = bot(tmp_path, "png")
    asyncio.run(run_one(service, message()))
    sent = next(i for i, (method, _) in enumerate(service.telegram.calls) if method == "sendMessage")
    edit = [data for method, data in service.telegram.calls if method == "editMessageMedia"]
    assert edit[0]["message_id"] == 101 + sent
    assert [data["message_thread_id"] for method, data in service.telegram.calls if method == "sendDocument"] == ["12"]


def test_uncertain_edit_preserves_reservation(tmp_path):
    service = bot(tmp_path)
    service.telegram.left.add(-900)
    service.telegram.unknown_edit = True

    async def scenario():
        await service.handle({"update_id": 1, "message": message()})
        task = asyncio.create_task(service.worker())
        for _ in range(30):
            if service.store.rows("SELECT id FROM jobs WHERE state='uncertain'"):
                break
            await asyncio.sleep(.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert service.store.rows("SELECT state FROM quota") == [{"state": "reserved"}]
    assert sum(method == "sendMessage" for method, _ in service.telegram.calls) == 1


def test_callback_is_bound_and_does_not_solve(tmp_path):
    service = bot(tmp_path)
    service.telegram.left.add(-900)
    asyncio.run(run_one(service, message()))
    row, = service.store.rows("SELECT * FROM callbacks")
    query = {"id": "test", "data": row["id"], "from": {"id": 81},
             "message": {"chat": {"id": -1001, "type": "supergroup"}, "message_id": row["message"]}}
    asyncio.run(service.callback(query))
    assert service.store.rows("SELECT id FROM callbacks")
    service.telegram.left.clear()
    query["from"]["id"] = 50
    asyncio.run(service.callback(query))
    assert not service.store.rows("SELECT id FROM callbacks")
    assert service.solver.calls == 1


def test_concurrent_budget_and_quota(tmp_path):
    store = Store(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(lambda i: store.reserve_budget(str(i), "2099-12", 3, 10), range(20))) == 3
        assert sum(executor.map(lambda i: store.reserve_quota(3, "2099-12-01", str(i)), range(20))) == 1


def test_cache_exact_without_provider(tmp_path):
    assert identity("A", [b"1"]) != identity("B", [b"1"])
    assert identity("A", [b"1"]) != identity("A", [b"2"])
    store = Store(tmp_path)
    store.run("INSERT INTO cache VALUES (?,?,'approved',1)", (identity("A", []), answer().model_dump_json()))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected API"))) as client:
            response, _ = await Solver(config(), store, client).solve("mock", "A", [])
            assert response.title == answer().title

    asyncio.run(scenario())


def test_model_filter():
    task = Task(subject="geometry", difficulty=4, extracted_condition="Дано", visual_required=True)
    models = [
        {"id": model, "upper_request_micros": cost, "vision": vision, "enabled": True,
         "verified_at": "2099-12-01", "max_input_bytes": 1000, "verified_difficulty": {"geometry": 4}}
        for model, cost, vision in [("A", 100, False), ("B", 400, True), ("C", 300, True), ("D", None, True)]
    ]
    assert select_model(models, [task], True, 1)["id"] == "C"


def test_html_and_health_auth(tmp_path):
    assert "&lt;script&gt;" in "".join(pages(answer())).lower()
    cfg = config()
    with TestClient(create_app(cfg, Store(tmp_path), bot_enabled=False)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/admin/api/overview").status_code == 404


def test_admin_mutation_needs_csrf(tmp_path):
    cfg = config()
    cfg.env.update({"PUBLIC_BASE_URL": "https://example.test", "TELEGRAM_LOGIN_CLIENT_ID": "10",
                    "TELEGRAM_LOGIN_CLIENT_SECRET": "fake-secret", "SESSION_SECRET": "x" * 32,
                    "ADMIN_TELEGRAM_IDS": "15"})
    store = Store(tmp_path)
    session = "mock-session"
    store.run("INSERT INTO sessions VALUES (?,?,?,?)", (
        hmac.new(b"x" * 32, session.encode(), hashlib.sha256).hexdigest(), "admin", json.dumps({"user": 15, "csrf": "fake"}), time.time() + 60,
    ))
    with TestClient(create_app(cfg, store, bot_enabled=False), base_url="https://example.test") as client:
        assert client.get("/admin/api/overview").status_code == 401
        client.cookies.set("__Host-cube", session)
        assert client.put("/admin/api/settings", json={"paused": True}).status_code == 403
        assert client.put("/admin/api/settings", json={"paused": True}, headers={
            "origin": "https://example.test", "x-csrf-token": "fake",
        }).status_code == 200
        assert store.kv("settings")["paused"] is True


def test_reply_uses_cited_text_and_photo(tmp_path):
    service = bot(tmp_path)
    incoming = message()
    incoming["reply_to_message"] = message(number=2, photo=True)
    incoming["reply_to_message"]["caption"] = "Условие и таблица"
    asyncio.run(service.handle({"update_id": 1, "message": incoming}))
    row, = service.store.rows("SELECT input FROM jobs")
    assert json.loads(row["input"])["text"].endswith("Условие и таблица")
    assert json.loads(row["input"])["photos"] == ["mock-photo"]


def test_arithmetic_without_provider(tmp_path):
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected API"))) as client:
            response, _ = await Solver(config(), Store(tmp_path), client).solve("mock", "3 × 17", [])
            assert "51" in response.plain()
    asyncio.run(scenario())


def test_oidc_signature_and_nonce(tmp_path):
    import base64
    from urllib.parse import parse_qs, urlsplit

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi import FastAPI

    from cube.admin import ISSUER, Vault, build_admin

    cfg = config()
    cfg.env.update({"PUBLIC_BASE_URL": "https://example.test", "TELEGRAM_LOGIN_CLIENT_ID": "10",
                    "TELEGRAM_LOGIN_CLIENT_SECRET": "fake-secret", "SESSION_SECRET": "x" * 32,
                    "ADMIN_TELEGRAM_IDS": "15"})
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public["kid"] = "mock"
    challenge = {}
    observed = []

    def provider(request):
        if request.url.path.endswith("jwks.json"):
            return httpx.Response(200, json={"keys": [public]})
        assert request.url.path == "/token"
        verifier = parse_qs(request.content.decode())["code_verifier"][0]
        hashed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert hashed == challenge["code_challenge"]
        now = int(time.time())
        token = jwt.encode({"iss": ISSUER, "aud": "10", "sub": "opaque", "id": 15,
                            "iat": now, "exp": now + 60, "nonce": challenge["token_nonce"]},
                           private, algorithm="RS256", headers={"kid": "mock"})
        observed.append(request.url.path)
        return httpx.Response(200, json={"id_token": token})

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    app = FastAPI()
    app.include_router(build_admin(cfg, Store(tmp_path), upstream, Vault("")))
    with TestClient(app, base_url="https://example.test") as client:
        for correct, expected in [(False, 403), (True, 303)]:
            login = client.get("/admin/login", follow_redirects=False)
            query = {key: values[0] for key, values in parse_qs(urlsplit(login.headers["location"]).query).items()}
            assert query["scope"] == "openid"
            challenge.update(query, token_nonce=query["nonce"] if correct else "wrong")
            callback = client.get("/admin/callback", params={"state": query["state"], "code": "mock"},
                                  follow_redirects=False)
            assert callback.status_code == expected
        assert client.get("/admin/api/overview").status_code == 200
        assert len(observed) == 2


def test_vault_round_trip():
    import base64

    from cube.admin import Vault

    vault = Vault(base64.urlsafe_b64encode(bytes(range(32))).decode())
    encrypted = vault.encrypt("example:non-secret")
    assert vault.decrypt(encrypted) == "example:non-secret"
    assert encrypted != vault.encrypt("example:non-secret")


def test_paid_pending_after_timeout(tmp_path):
    from cube.solver import Analysis, Unavailable

    cfg = config()
    cfg.env["RELAY_API_KEY"] = "mock-relay"
    store = Store(tmp_path)
    registry = [{"id": "test/model", "enabled": True, "verified_at": "2099-12-01",
                 "upper_request_micros": 9_000_000, "vision": False, "max_input_bytes": 1000,
                 "max_output_tokens": 200, "verified_difficulty": {"math": 5}}]
    store.run("INSERT INTO kv VALUES ('models',?)", (json.dumps(registry),))
    analysis = Analysis(tasks=[Task(subject="math", difficulty=4,
                                  extracted_condition="Синтетическое условие", visual_required=False)])
    calls = []

    def provider(request):
        calls.append(str(request.url))
        raise httpx.ReadTimeout("mock")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            solver = Solver(cfg, store, client)
            with pytest.raises(Unavailable):
                await solver.paid("request-1", "Задание", [], analysis)
            with pytest.raises(Unavailable):
                await solver.paid("request-2", "Задание", [], analysis)

    asyncio.run(scenario())
    assert len(calls) == 1
    assert store.rows("SELECT state,micros FROM spending") == [{"state": "pending", "micros": 9_000_000}]
