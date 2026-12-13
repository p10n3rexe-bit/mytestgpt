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
from cube.solver import Answer, Solver, Task, identity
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


    async def generate_photo(self, *_):
        from cube.solver import RelayUnavailable

        raise RelayUnavailable("mock")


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


def test_subscriber_limit_is_shared_across_groups(tmp_path):
    service = bot(tmp_path)

    async def scenario():
        for number in range(1, 7):
            chat = -1001 if number % 2 else -1002
            await run_one(service, message(number=number, chat=chat, photo=True), number)

    asyncio.run(scenario())
    assert service.solver.calls == 5
    assert sum(method == "download" for method, _ in service.telegram.calls) == 5
    assert service.store.rows("SELECT used FROM daily_requests") == [{"used": 1}] * 5
    assert "Суточный лимит" in service.telegram.calls[-1][1]["text"]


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
    assert [data["message_thread_id"] for method, data in service.telegram.calls if method == "sendPhoto"] == ["12"]


def test_uncertain_edit_preserves_reservation(tmp_path):
    service = bot(tmp_path)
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
    assert service.store.rows("SELECT used FROM daily_requests") == [{"used": 0}]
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
    assert service.solver.calls == 0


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
    registry = [{"id": "gpt-6.2-sol", "enabled": True, "verified_at": "2099-12-01",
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


def test_transcript_reuse_requires_opt_in_and_matching_context(tmp_path):
    from unittest.mock import AsyncMock

    from cube.solver import Analysis, transcript_digest

    task = Task(subject="math", difficulty=4, extracted_condition="Вариант 2: 2 × 5", visual_required=False)
    analysis = Analysis(tasks=[task], complete_transcript=True)
    store = Store(tmp_path)
    cached, current = b"first photo", b"second photo"
    caption = "Решите пункт 1"
    digest = transcript_digest(caption, [cached], analysis)
    assert transcript_digest(caption, [current], analysis) == digest
    assert transcript_digest("Решите пункт 2", [current], analysis) != digest
    visual = task.model_copy(update={"visual_required": True})
    assert transcript_digest(caption, [current], Analysis(tasks=[visual], complete_transcript=True)) is None
    changed = task.model_copy(update={"extracted_condition": "Вариант 2: 2 × 6"})
    assert transcript_digest(caption, [current], Analysis(tasks=[changed], complete_transcript=True)) != digest

    first = identity(caption, [cached])
    store.capture_answer(first, answer().model_dump_json(), digest)
    store.run("UPDATE cache SET state='approved' WHERE id=?", (first,))
    assert store.transcript_answer(digest) is None
    store.run("UPDATE cache_transcript SET enabled=1 WHERE cache_id=?", (first,))

    async def lookup():
        async with httpx.AsyncClient() as client:
            solver = Solver(config(), store, client)
            solver.analysis = AsyncMock(return_value=analysis)
            solver.paid = AsyncMock(side_effect=AssertionError("unexpected paid request"))
            response, question = await solver.solve("transcript", caption, [current])
            assert question is None
            assert response.title == answer().title
            solver.analysis.assert_awaited_once()

    asyncio.run(lookup())
    second = identity(caption, [current])
    store.capture_answer(second, answer().model_dump_json(), digest)
    store.run("UPDATE cache SET state='approved' WHERE id=?", (second,))
    store.run("UPDATE cache_transcript SET enabled=1 WHERE cache_id=?", (second,))
    assert store.transcript_answer(digest) is None
    store.run("UPDATE cache SET state='rejected' WHERE id=?", (second,))
    assert store.transcript_answer(digest)


def test_confirmed_charge_updates_cap_without_losing_audit(tmp_path):
    store = Store(tmp_path)
    assert store.reserve_budget("paid", "2099-12", 8, 10)
    assert not store.reserve_budget("second", "2099-12", 3, 10)
    assert store.reconcile_spending("paid", 2, 15, "statement-1")
    assert store.reserve_budget("second", "2099-12", 3, 10)
    assert not store.reconcile_spending("paid", 0, 15, "statement-2")
    row, = store.rows("SELECT detail FROM audit")
    assert json.loads(row["detail"]) == {
        "operation": "paid", "reserved": 8, "charged": 2, "reference": "statement-1",
    }
    assert store.reconcile_spending("second", 9, 15, "statement-3")
    assert not store.reserve_budget("third", "2099-12", 1, 10)


def test_recovery_verifies_paid_checkpoint_without_new_provider_call(tmp_path):
    from unittest.mock import AsyncMock

    from cube.solver import Analysis

    store = Store(tmp_path)
    job = "checkpoint"
    analysis = Analysis(tasks=[Task(subject="math", difficulty=4, extracted_condition="Задание",
                                    visual_required=False)])
    store.run("INSERT INTO jobs(id,update_id,chat,message,user,state,created,output) VALUES (?,?,?,?,?,?,?,?)", (
        job, 1, -1001, 1, 50, "solving", time.time(),
        json.dumps({"analysis": analysis.model_dump(), "answer": answer().model_dump()}),
    ))

    async def check():
        async with httpx.AsyncClient() as client:
            solver = Solver(config(), store, client)
            solver.analysis = AsyncMock(side_effect=AssertionError("analysis repeated"))
            solver.paid = AsyncMock(side_effect=AssertionError("billing repeated"))
            solver.verify = AsyncMock()
            result, question = await solver.solve(job, "Проверка", [])
            assert result == answer() and question is None
            solver.verify.assert_awaited_once()

    asyncio.run(check())


def test_independent_pool_windows_survive_restart(tmp_path):
    store = Store(tmp_path)
    store.run("INSERT INTO pool_windows VALUES (?,?,?)", ("runtime", "short", 100))
    store.run("INSERT INTO pool_windows VALUES (?,?,?)", ("runtime", "weekly", 200))
    restored = Store(tmp_path)
    assert restored.pool_blocked("runtime", 150)
    assert not restored.pool_blocked("runtime", 200)
    assert not restored.pool_blocked("other", 50)


def test_diagram_scale_and_escaped_labels():
    from pydantic import ValidationError

    from cube.diagram import Diagram

    diagram = Diagram.model_validate({
        "title": "Схема <tag>", "axes": False,
        "paths": [{"closed": True, "points": [
            {"x": 0, "y": 0, "label": "A<script>"}, {"x": 1, "y": 0}, {"x": 1, "y": 1},
        ]}],
    })
    svg = diagram.svg()
    assert '<polygon points="318.00,382.00 642.00,382.00 642.00,58.00"' in svg
    assert "A&lt;script&gt;" in svg and "<script>" not in svg
    assert "Схема &lt;tag&gt;" in svg
    assert "→ начало" in diagram.coordinates()
    with pytest.raises(ValidationError):
        Diagram.model_validate({"title": "Тест", "paths": [{"points": [
            {"x": float("inf"), "y": 1}, {"x": 0, "y": 0},
        ]}]})


def test_admin_import_spending_and_transcript_review(tmp_path):
    import base64

    cfg = config()
    cfg.env.update({"PUBLIC_BASE_URL": "https://example.test", "TELEGRAM_LOGIN_CLIENT_ID": "10",
                    "TELEGRAM_LOGIN_CLIENT_SECRET": "fake-secret", "SESSION_SECRET": "x" * 32,
                    "ADMIN_TELEGRAM_IDS": "15",
                    "KEY_ENCRYPTION_SECRET": base64.urlsafe_b64encode(bytes(range(32))).decode()})
    store = Store(tmp_path)
    session = "mock-session"
    store.run("INSERT INTO sessions VALUES (?,?,?,?)", (
        hmac.new(b"x" * 32, session.encode(), hashlib.sha256).hexdigest(),
        "admin", json.dumps({"user": 15, "csrf": "fake"}), time.time() + 60,
    ))
    with TestClient(create_app(cfg, store, bot_enabled=False), base_url="https://example.test") as client:
        client.cookies.set("__Host-cube", session)
        headers = {"origin": "https://example.test", "x-csrf-token": "fake"}
        entry = {"account": "batch", "label": "mock", "secret": "fake-provider-value"}
        assert client.post("/admin/api/keys/import", headers=headers, json=[entry, entry]).status_code == 409
        assert not store.rows("SELECT * FROM pool")
        assert client.post("/admin/api/keys/import", headers=headers, json=[
            entry, entry | {"secret": "fake-provider-value-2"},
        ]).json() == {"ok": True, "count": 2}
        overview = client.get("/admin/api/overview").text
        assert entry["secret"] not in overview
        assert all(entry["secret"] not in row["secret"] for row in store.rows("SELECT secret FROM pool"))
        assert client.put("/admin/api/pool/batch/weekly", headers=headers, json={"until": 4_000_000_000}).status_code == 200
        assert store.pool_blocked("batch", time.time())

        assert store.reserve_budget("paid", "2099-12", 8, 10)
        value = {"micros": 3, "reference": "statement"}
        assert client.post("/admin/api/spending/paid", json=value).status_code == 403
        assert client.post("/admin/api/spending/paid", headers=headers, json=value).status_code == 200
        assert store.rows("SELECT micros,state FROM spending") == [{"micros": 3, "state": "confirmed"}]

        cache_id = "1" * 64
        store.capture_answer(cache_id, answer().model_dump_json(), "digest", ("partition", "chemistry"))
        decision = {"action": "approve", "reason": "Проверено", "reuse_transcript": True,
                    "condition_summary": "Назовите вещество"}
        assert client.post(f"/admin/api/cache/{cache_id}", headers=headers, json=decision).status_code == 200
        assert store.transcript_answer("digest")
        assert client.get("/admin/api/cache").json()[0]["condition_summary"] == "Назовите вещество"
        assert store.condition_candidates('"вещество"', "partition", "chemistry")
        assert client.post(f"/admin/api/cache/{cache_id}", headers=headers,
                           json={"action": "delete", "reason": "Устарело"}).status_code == 200
        assert not store.rows("SELECT * FROM cache_transcript")
        assert not store.rows("SELECT * FROM cache_conditions")


def test_delivery_continues_after_confirmed_part_without_duplicate(tmp_path, monkeypatch):
    service = bot(tmp_path, "png")
    saved = service.store.record_delivery

    def stop_after_confirmation(job, progress, final, cleanup):
        saved(job, progress, final, cleanup)
        if progress == 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(service.store, "record_delivery", stop_after_confirmation)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_one(service, message()))

    monkeypatch.setattr(service.store, "record_delivery", saved)
    row, = service.store.rows("SELECT * FROM jobs")
    assert row["progress"] == 1 and row["state"] == "ready"
    assert service.store.rows("SELECT used FROM daily_requests") == [{"used": 0}]

    asyncio.run(service.process(row))
    assert service.solver.calls == 1
    assert sum(method == "editMessageMedia" for method, _ in service.telegram.calls) == 1
    assert sum(method == "sendPhoto" for method, _ in service.telegram.calls) == 1
    assert service.store.rows("SELECT progress,state FROM jobs") == [{"progress": 2, "state": "done"}]
    assert service.store.rows("SELECT used FROM daily_requests") == [{"used": 1}]
    assert not service.store.rows("SELECT * FROM delivery_checkpoint")


def membership_update(number, channel, old, new, actor=50, stamp=None, kind="chat_member"):
    return {"update_id": number, kind: {
        "chat": {"id": channel, "type": "channel"}, "date": stamp or 1000 + number,
        "from": {"id": actor}, "old_chat_member": {"status": old, "user": {"id": 50}},
        "new_chat_member": {"status": new, "user": {"id": 50}},
    }}


def test_strikes_only_for_confirmed_voluntary_departure(tmp_path):
    service = bot(tmp_path)
    service.telegram.left.add(-900)

    async def scenario():
        await service.missing(-1001, 50)
        assert not service.store.rows("SELECT * FROM strikes")
        await service.handle(membership_update(1, -900, "member", "kicked", actor=999))
        await service.handle(membership_update(2, -900, "left", "member"))
        await service.handle(membership_update(3, -900, "member", "left"))
        await service.handle(membership_update(3, -900, "member", "left"))
        await service.handle(membership_update(4, -900, "member", "left"))
        await service.handle(membership_update(5, -900, "left", "member", stamp=1002))
        assert service.store.rows("SELECT count,banned_at FROM strikes") == [{"count": 1, "banned_at": None}]
        await service.handle(membership_update(6, -907, "member", "left"))
        await service.handle(membership_update(7, -900, "left", "member"))
        await service.handle(membership_update(8, -900, "member", "left"))
        await service.handle(membership_update(9, -900, "left", "member"))
        assert service.store.rows("SELECT count,banned_at FROM strikes") == [{"count": 3, "banned_at": 1008}]
        assert len(service.store.rows("SELECT update_id FROM strike_events")) == 3
        service.telegram.calls.clear()
        await service.handle({"update_id": 10, "message": message(chat=-1002)})
        assert [method for method, _ in service.telegram.calls] == ["sendMessage"]
        assert "Страйки: 3/3" in service.telegram.calls[0][1]["text"]
        assert service.solver.calls == 0

    asyncio.run(scenario())
    assert Store(tmp_path).rows("SELECT count FROM strikes") == [{"count": 3}]


def test_ban_before_queued_job_execution(tmp_path):
    service = bot(tmp_path)

    async def scenario():
        await service.handle({"update_id": 10, "message": message(photo=True)})
        job, = service.store.rows("SELECT * FROM jobs")
        for number, old, new in [(1, "member", "left"), (2, "left", "member"), (3, "member", "left"),
                                 (4, "left", "member"), (5, "member", "left")]:
            await service.handle(membership_update(number, -900, old, new))
        service.telegram.calls.clear()
        await service.process(job)

    asyncio.run(scenario())
    assert service.solver.calls == 0
    assert [method for method, _ in service.telegram.calls] == ["sendMessage"]
    assert "заблокирован бессрочно" in service.telegram.calls[0][1]["text"]


def test_welcome_deduplication_and_html(tmp_path):
    service = bot(tmp_path)
    chat = {"id": -1001, "type": "supergroup"}
    user = {"id": 50, "first_name": "<Маша>"}
    joined = {"update_id": 20, "message": {
        "chat": chat, "date": 2000, "new_chat_members": [user, {"id": 99, "is_bot": True}],
    }}
    alt = membership_update(21, -1001, "left", "member", stamp=2001)
    alt["chat_member"]["chat"] = chat
    left = {"update_id": 22, "message": {"chat": chat, "date": 2002, "left_chat_member": user}}

    async def scenario():
        for event in (joined, alt, joined, left):
            await service.handle(event)
        await service.handle({"update_id": 23, "message": joined["message"] | {"date": 2003}})

    asyncio.run(scenario())
    assert [method for method, _ in service.telegram.calls] == ["sendMessage", "sendMessage"]
    first = service.telegram.calls[0][1]
    assert '&lt;Маша&gt;' in first["text"] and "tg://user?id=50" in first["text"]
    assert first["reply_markup"]["inline_keyboard"][-1][0]["text"] == "Проверить подписку"


def test_welcome_channel_rights_diagnostic(tmp_path):
    service = bot(tmp_path)
    asyncio.run(service.handle(membership_update(1, -900, "administrator", "member", kind="my_chat_member")))
    assert service.store.kv("channel_event_-900")["administrator"] is False
    assert service.telegram.calls == []


def test_identity_and_command_without_work_do_not_enqueue_or_charge(tmp_path):
    service = bot(tmp_path)

    async def scenario():
        for seq, request in enumerate(("кто ты", "ФИЗИКА", "расскажи анекдот"), 1):
            incoming = message(number=seq)
            incoming["text"] = "@CUBEBOT " + request
            incoming["entities"][0]["offset"] = 0
            await service.handle({"update_id": seq, "message": incoming})

    asyncio.run(scenario())
    replies = [data["text"] for method, data in service.telegram.calls if method == "sendMessage"]
    assert "Мы — команда Cube LLM" in replies[0]
    assert "Отправьте условие" in replies[1]
    assert "не относится" in replies[2]
    assert not service.store.rows("SELECT * FROM quota")
    assert service.solver.calls == 0


def test_all_subject_templates_and_longest_command():
    from cube.school import REGISTRY, command, template

    files = [template(subject, grade) for subject in REGISTRY for grade in range(7, 12)]
    assert len(files) == len(set(files)) == 130
    assert "Класс: 7" in template("physics", 7)
    assert "Класс: 11" in template("physics", 11)
    assert command("ИСТОРИЯ   БЕЛАРУСИ — объясни") == ("history_belarus", "объясни")
    assert command("Это физика без команды")[0] is None
    assert command("физический опыт")[0] is None


def test_school_scope_mixed_filters_before_paid(tmp_path):
    from unittest.mock import AsyncMock

    from cube.school import Lesson
    from cube.solver import Analysis, ScopeItem

    selected = Lesson(7, None, {}, "CubeBot")
    analysis = Analysis(scope_status="mixed", scope_reason_code="mixed_content", items=[
        ScopeItem(index=0, status="in_scope"), ScopeItem(index=1, status="out_of_scope"),
    ], tasks=[
        Task(subject="physics", grade=11, difficulty=4, extracted_condition="Школьное условие", visual_required=False),
        Task(subject="other", difficulty=1, extracted_condition="Посторонний запрос", visual_required=False),
    ])

    async def scenario():
        async with httpx.AsyncClient() as client:
            solver = Solver(config(), Store(tmp_path), client)
            solver.analysis = AsyncMock(return_value=analysis)
            solver.paid = AsyncMock(return_value=answer())
            solver.verify = AsyncMock()
            access = AsyncMock()
            solved, question = await solver.solve("mixed", "Посторонний запрос", [], selected, access)
            assert question is None and solved.grade == 7 and "пропущены" in solved.topic
            args = solver.paid.await_args.args
            assert args[1] == "Школьное условие" and args[3].tasks[0].grade == 7
            assert len(args[3].tasks) == 1 and access.await_count == 3

    asyncio.run(scenario())


def test_school_cache_partitions_by_grade_and_subject(tmp_path):
    from unittest.mock import AsyncMock

    from cube.school import Lesson
    from cube.solver import Analysis

    store = Store(tmp_path)
    seventh = Lesson(7, "physics", {}, "CubeBot")
    eleventh = Lesson(11, "physics", {}, "CubeBot")
    text = "Почему тела имеют инерцию?"
    key = identity(seventh.partition() + ":" + identity(text, []), [])
    store.run("INSERT INTO cache VALUES (?,?,'approved',1)", (key, answer().model_dump_json()))

    async def scenario():
        async with httpx.AsyncClient() as client:
            solver = Solver(config(), store, client)
            solver.analysis = AsyncMock(return_value=Analysis(
                scope_status="out_of_scope", scope_reason_code="unrelated",
                tasks=[Task(subject="other", difficulty=1, extracted_condition=text, visual_required=False)],
            ))
            solver.paid = AsyncMock(side_effect=AssertionError("unexpected paid call"))
            assert (await solver.solve("hit", text, [], seventh))[0]
            assert solver.analysis.await_count == 0
            result, reason = await solver.solve("miss", text, [], eleventh)
            assert result is None and "не относится" in reason
            assert solver.analysis.await_count == 1

    asyncio.run(scenario())


def test_third_strike_during_multipart_delivery_stops_remaining_pages(tmp_path, monkeypatch):
    service = bot(tmp_path, "png")
    call = service.telegram.call

    async def exit_after_first_page(method, data=None, files=None):
        response = await call(method, data, files)
        if method == "editMessageMedia":
            for number, old, new in [(2, "member", "left"), (3, "left", "member"), (4, "member", "left"),
                                     (5, "left", "member"), (6, "member", "left")]:
                await service.handle(membership_update(number, -900, old, new))
        return response

    monkeypatch.setattr(service.telegram, "call", exit_after_first_page)
    asyncio.run(run_one(service, message()))
    assert not any(method == "sendPhoto" for method, _ in service.telegram.calls)
    assert service.store.rows("SELECT count FROM strikes") == [{"count": 3}]
    assert service.store.rows("SELECT state,progress FROM jobs") == [{"state": "failed", "progress": 1}]


def test_subject_template_reaches_first_call_and_server_grade_overrides_request(tmp_path):
    from unittest.mock import AsyncMock

    from cube.school import Lesson
    from cube.solver import Analysis

    analyses = Analysis(scope_status="in_scope", scope_reason_code="school_task", subject_id="physics",
                        grade=11, answer=answer(), tasks=[
        Task(subject="physics", grade=11, difficulty=2, extracted_condition="Что такое сила?", visual_required=False),
    ])

    async def scenario():
        async with httpx.AsyncClient() as client:
            solver = Solver(config(), Store(tmp_path), client)
            solver.relay_request = AsyncMock(side_effect=[analyses, analyses])
            solver.verify = AsyncMock()
            for grade in (7, 11):
                lesson = Lesson(grade, "physics", {}, "CubeBot")
                result, question = await solver.solve(f"grade-{grade}", "Объясни, как для класса 11", [], lesson)
                assert question is None and result.grade == grade and result.subject == "physics"
            prompts = [call.args[0] for call in solver.relay_request.await_args_list]
            assert "Класс: 7" in prompts[0] and "Класс: 11" in prompts[1]
            assert prompts[0] != prompts[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("text,subject", [
    ("Объясни строение репродуктивной системы человека", "biology"),
    ("Что получится при реакции кислоты с основанием?", "chemistry"),
    ("Разбери причины войны по главе учебника", "history"),
    ("Что такое радиация и как она измеряется?", "physics"),
    ('Переведи «кто ты?» на английский', "english"),
    ("Как распознать фишинг и защитить пароль? Учебный доклад", "informatics"),
])
def test_school_examples_go_to_contextual_classifier(text, subject):
    from cube.school import Lesson, local_response
    from cube.solver import Analysis

    assert local_response(text, "CubeBot", {}) is None
    outcome = Analysis(scope_status="in_scope", scope_reason_code="school_task", subject_id=subject, tasks=[
        Task(subject=subject, difficulty=2, extracted_condition=text, visual_required=False),
    ])
    permitted, reply, mixed = Solver.school_scope(outcome, Lesson(8, subject, {}, "CubeBot"))
    assert not reply and not mixed and permitted.tasks[0].grade == 8


def test_unsubscribe_after_queue_replaces_waiting_with_subscription_buttons(tmp_path):
    service = bot(tmp_path)

    async def scenario():
        service.store.reserve_quota(50, service.day(), "previous")
        service.store.settle_quota("previous", True)
        await service.handle({"update_id": 45, "message": message(photo=True)})
        job, = service.store.rows("SELECT * FROM jobs")
        service.telegram.left.add(-907)
        await service.handle(membership_update(46, -907, "member", "left"))
        await service.process(job)

    asyncio.run(scenario())
    assert service.solver.calls == 0
    assert not any(method == "download" for method, _ in service.telegram.calls)
    edit, = [payload for method, payload in service.telegram.calls if method == "editMessageText"]
    assert edit["reply_markup"]["inline_keyboard"][0][0]["text"] == "Канал 7 класса"
    assert service.store.rows("SELECT state FROM quota") == [{"state": "used"}]


def test_membership_event_invalidates_active_positive_check(tmp_path, monkeypatch):
    service = bot(tmp_path)
    call = service.telegram.call

    async def concurrent_leave(method, data=None, files=None):
        response = await call(method, data, files)
        if method == "getChatMember" and data == {"chat_id": -900, "user_id": 50}:
            await service.handle(membership_update(23, -900, "member", "left"))
        return response

    monkeypatch.setattr(service.telegram, "call", concurrent_leave)
    asyncio.run(run_one(service, message(photo=True)))
    assert not any(method == "download" for method, _ in service.telegram.calls)
    assert service.solver.calls == 0
    assert service.store.rows("SELECT count FROM strikes") == [{"count": 1}]


def test_ban_after_model_call_discards_solution(tmp_path, monkeypatch):
    service = bot(tmp_path)

    async def model_with_late_exit(*_):
        for number, old, new in [(2, "member", "left"), (3, "left", "member"), (4, "member", "left"),
                                 (5, "left", "member"), (6, "member", "left")]:
            await service.handle(membership_update(number, -900, old, new))
        return answer(), None

    monkeypatch.setattr(service.solver, "solve", model_with_late_exit)
    asyncio.run(run_one(service, message()))
    edited, = [payload["text"] for method, payload in service.telegram.calls if method == "editMessageText"]
    assert "Страйки: 3/3" in edited
    assert not service.store.rows("SELECT * FROM quota")


def test_invalid_scope_response_retries_once_without_paid_fallback(tmp_path):
    from unittest.mock import AsyncMock

    from cube.school import Lesson
    from cube.solver import InvalidAnswer

    async def scenario():
        async with httpx.AsyncClient() as client:
            solver = Solver(config(), Store(tmp_path), client)
            solver.analysis = AsyncMock(side_effect=InvalidAnswer("Ошибка схемы"))
            solver.paid = AsyncMock(side_effect=AssertionError("unexpected paid call"))
            gate = AsyncMock()
            with pytest.raises(InvalidAnswer):
                await solver.solve("invalid", "Объясни равномерное движение", [], Lesson(7, "physics", {}, "bot"), gate)
            assert solver.analysis.await_count == gate.await_count == 2

    asyncio.run(scenario())


def test_full_text_candidates_are_filtered_and_require_semantic_confirmation(tmp_path):
    from unittest.mock import AsyncMock

    from cube.school import Lesson
    from cube.search import query
    from cube.solver import Equivalence

    store = Store(tmp_path)
    lesson = Lesson(8, "physics", {}, "CubeBot")
    partition = lesson.partition()
    store.capture_answer("candidate", answer().model_dump_json(), None, (partition, "physics"))
    store.run("UPDATE cache SET state='approved' WHERE id='candidate'")
    store.run("INSERT INTO cache_conditions(rowid,cache_id,condition) SELECT docid,cache_id,? FROM cache_context",
              ("Найдите скорость: поезд проехал 20 км за 2 часа.",))
    task = Task(subject="physics", grade=8, difficulty=4,
                extracted_condition="Вычислите скорость поезда: 20 км за 2 часа.", visual_required=False)

    async def scenario():
        async with httpx.AsyncClient() as client:
            solver = Solver(config(), store, client)
            solver.relay_request = AsyncMock(return_value=Equivalence(matches=[0]))
            gate = AsyncMock()
            assert await solver.similar_solution(task.extracted_condition, task, partition, gate) == answer()
            solver.relay_request.assert_awaited_once()
            assert await solver.similar_solution(task.extracted_condition.replace("20", "30"),
                                                 task, partition, gate) is None
            assert await solver.similar_solution(task.extracted_condition, task, "other-grade", gate) is None
            assert gate.await_count == 1
            solver.relay_request.return_value = Equivalence(matches=[0, 0])
            assert await solver.similar_solution(task.extracted_condition, task, partition, gate) is None

    asyncio.run(scenario())
    assert store.condition_candidates(query('OR (NEAR *) "скорость"'), partition, "physics")
    store.run("UPDATE cache SET state='rejected' WHERE id='candidate'")
    assert not store.condition_candidates(query("скорость"), partition, "physics")


def test_geographic_and_technical_diagrams_validate_and_derive_values():
    from pydantic import ValidationError

    from cube.diagram import Diagram

    route = {"title": "Маршрут", "mode": "geographic", "paths": [{"points": [
        {"x": 27.56, "y": 53.9, "label": "Минск"}, {"x": 29.22, "y": 54.51, "label": "Точка"},
    ]}]}
    map_diagram = Diagram.model_validate(route)
    assert "53.9° шир." in map_diagram.coordinates()
    assert "Равнопромежуточная схема" in map_diagram.svg()
    drawing = Diagram.model_validate({"title": "Отрезок", "mode": "technical", "unit": "mm",
                                      "paths": [{"points": [{"x": 0, "y": 0}, {"x": 3, "y": 4}]}]})
    assert "5 мм" in drawing.coordinates() and "5 мм" in drawing.svg()
    with pytest.raises(ValidationError):
        Diagram.model_validate(route | {"paths": [{"points": [{"x": 170, "y": 90}, {"x": 0, "y": 0}]}]})


def test_benchmark_exposes_missing_and_unpriced_runs():
    from cube.benchmark import Case, Run, evaluate

    cases = [Case(id=key, subject="physics", difficulty=2, accepted=["3 Н"]) for key in ("a", "b")]
    report = evaluate(cases, [Run(case_id="a", model="fixture", final_answer="3  Н", attempts=2, latency_ms=300)])
    assert report["fixture"]["physics/2"] == {
        "total": 2, "observed": 1, "correct": 1, "retries": 1, "cost_micros_known": 0,
        "unpriced": 1, "median_latency_ms": 300,
    }


@pytest.mark.parametrize("text,expected", [("Сколько будет 9 ÷ 4?", "9/4"),
                                          ("Вычислите 0,2 + 0.1", "3/10"),
                                          ("2 / 0", "на ноль")])
def test_local_arithmetic_keeps_exact_fractions(text, expected):
    from cube.solver import simple_calculation

    assert expected in simple_calculation(text, []).plain()


def test_belarus_basemap_draws_only_for_regional_coordinates():
    from pydantic import ValidationError

    from cube.diagram import Diagram, belarus_outline

    spec = {"title": "Маршрут", "mode": "geographic", "basemap": "belarus", "paths": [{"points": [
        {"x": 27.56, "y": 53.9, "label": "Минск"}, {"x": 29.22, "y": 54.51, "label": "Точка"},
    ]}]}
    outline = belarus_outline()
    assert len(outline[0]) > 50 and outline[0][0] == outline[0][-1]
    result = Diagram.model_validate(spec).svg()
    assert 'fill-rule="evenodd"' in result and "Natural Earth" in result
    assert result.index('fill-rule="evenodd"') < result.index("<polyline")
    with pytest.raises(ValidationError):
        Diagram.model_validate(spec | {"mode": "cartesian"})
    with pytest.raises(ValidationError):
        Diagram.model_validate(spec | {"paths": [{"points": [{"x": 1, "y": 2}, {"x": 3, "y": 4}]}]})


def test_orthographic_views_share_scale_and_reject_invalid_wireframes():
    from pydantic import ValidationError

    from cube.projection import Orthographic

    spec = {"title": "<Каркас>", "unit": "mm", "vertices": [
        {"x": 0, "y": 0, "z": 0}, {"x": 30, "y": 0, "z": 0},
        {"x": 30, "y": 20, "z": 0}, {"x": 30, "y": 20, "z": 10},
    ], "edges": [{"start": 0, "end": 1}, {"start": 1, "end": 2}, {"start": 2, "end": 3}]}
    projection = Orthographic.model_validate(spec)
    result = projection.svg()
    assert all(label in result for label in ("Вид спереди", "Вид сверху", "Вид справа", "30 × 20 × 10 мм"))
    assert "&lt;Каркас&gt;" in result and "<Каркас>" not in result
    assert '<line x1="620.00" y1="203.33" x2="820.00" y2="203.33"' in result
    assert '<line x1="620.00" y1="526.67" x2="820.00" y2="526.67"' in result
    assert "0–1" in projection.coordinates()
    with pytest.raises(ValidationError):
        Orthographic.model_validate(spec | {"edges": [{"start": 0, "end": 99}]})
    with pytest.raises(ValidationError):
        Orthographic.model_validate(spec | {"edges": [*spec["edges"], {"start": 1, "end": 0}]})


def test_relay_subject_routes():
    from cube.routes import models_for

    from cube.school import REGISTRY

    for subject in REGISTRY:
        assert models_for(subject, "Условие") == ("gpt-6.2-sol",)
        assert models_for(subject, "Фото", visual=True) == ("gpt-6.2-sol",)


def test_relay_photo_analysis_solution_and_verification_use_sol(tmp_path):
    from cube.school import Lesson

    cfg = config()
    cfg.env["RELAY_API_KEY"] = "mock-relay"
    store = Store(tmp_path)
    calls = []

    def provider(request):
        assert request.url.host == "relay.fast"
        payload = json.loads(request.content)
        model = payload["model"]
        calls.append(model)
        if len(calls) == 1:
            assert payload["messages"][1]["content"][1]["type"] == "image_url"
            result = {"scope_status": "in_scope", "scope_reason_code": "school_task",
                      "complete_transcript": True, "subject_id": "chemistry",
                      "tasks": [{"subject": "chemistry", "difficulty": 4,
                                 "extracted_condition": "Найдите массу соли", "visual_required": False}]}
        elif len(calls) == 2:
            assert "Химия" in payload["messages"][0]["content"]
            result = {"title": "Растворимость", "format": "png", "sections": [{"text": "Решение по условию."}]}
        else:
            result = {"accepted": True, "issue": ""}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)},
                                                     "finish_reason": "stop"}]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            response, question = await Solver(cfg, store, client).solve(
                "photo", "Реши задачу", [b"\xff\xd8\xffmock"], Lesson(10, None, {}, "CubeBot"),
            )
            assert question is None and response.format == "png" and response.grade == 10

    asyncio.run(scenario())
    assert calls == ["gpt-6.2-sol"] * 3


def test_relay_failure_replaces_waiting_with_notice(tmp_path, monkeypatch):
    from cube.solver import RelayUnavailable

    service = bot(tmp_path)

    async def fail(*args):
        raise RelayUnavailable("Сбой Relay.fast")

    monkeypatch.setattr(service.solver, "solve", fail)
    asyncio.run(run_one(service, message()))
    assert [method for method, _ in service.telegram.calls if not method.startswith("get")] == [
        "sendMessage", "editMessageText",
    ]
    assert "временно недоступен" in service.telegram.calls[-1][1]["text"]
    assert service.store.rows("SELECT state FROM jobs") == [{"state": "failed"}]


def test_readable_math_and_html_delivery(tmp_path, monkeypatch):
    from cube.solver import Section, simple_calculation

    assert "2 + 2 × 2 = 6" in simple_calculation("2+2×2", []).plain()
    service = bot(tmp_path)

    async def solved(*args):
        return Answer(title="Ответ", format="text", sections=[
            Section(text=r"Ответ: \text{CuCl}_2, 1 < 2"),
        ]), None

    monkeypatch.setattr(service.solver, "solve", solved)
    asyncio.run(run_one(service, message()))
    edit, = [data for method, data in service.telegram.calls if method == "editMessageText"]
    assert edit["parse_mode"] == "HTML"
    assert "CuCl₂, 1 &lt; 2" in edit["text"] and "<b>Ответ:" in edit["text"]


def test_relay_rate_limit_survives_solver_restart_and_pauses_sol(tmp_path, monkeypatch):
    from cube.solver import RelayUnavailable

    cfg = config()
    cfg.env["RELAY_API_KEY"] = "mock-relay"
    now = [1_800_000_000]
    monkeypatch.setattr("cube.solver.time.time", lambda: now[0])
    calls = []

    def provider(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json={"choices": [{
            "message": {"content": answer().model_dump_json()}, "finish_reason": "stop",
        }]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            for job in ("one", "two"):
                with pytest.raises(RelayUnavailable):
                    await Solver(cfg, Store(tmp_path), client).relay_request("system", "question", Answer, job=job)
                now[0] += 15
            assert await Solver(cfg, Store(tmp_path), client).relay_request(
                "system", "question", Answer, job="three"
            ) == answer()

    asyncio.run(scenario())
    assert calls == ["gpt-6.2-sol"] * 2
    assert Store(tmp_path).rows("SELECT state,micros FROM spending WHERE id='one'") == [
        {"state": "rejected", "micros": 0},
    ]


@pytest.mark.parametrize("failure,expected", [("gateway", "pending"), ("read", "pending"), ("refusal", "estimated")])
def test_relay_uncertain_or_refused_request_does_not_dispatch_reserve(tmp_path, failure, expected):
    from cube.solver import RelayUnavailable

    cfg = config()
    cfg.env["RELAY_API_KEY"] = "mock-relay"
    store = Store(tmp_path)
    calls = []

    def provider(request):
        calls.append(json.loads(request.content)["model"])
        if failure == "gateway":
            return httpx.Response(504)
        if failure == "read":
            raise httpx.ReadTimeout("mock")
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "content_filter", "message": {"content": None},
        }]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            with pytest.raises(RelayUnavailable):
                await Solver(cfg, store, client).relay_request(
                    "system", "question", Answer, job="test",
                )

    asyncio.run(scenario())
    assert calls == ["gpt-6.2-sol"]
    assert store.rows("SELECT state,micros FROM spending") == [{"state": expected, "micros": 100000}]


def test_world_basemap_projects_routes_at_both_sides_of_dateline():
    from cube.diagram import Diagram, Point, split_world_segment

    a, b = Point(x=170, y=50), Point(x=-170, y=60)
    assert split_world_segment(a, b) == [
        ((170.0, 50.0), (180, 55.0)), ((-180, 55.0), (-170.0, 60.0)),
    ]
    assert len(split_world_segment(Point(x=180, y=50), Point(x=-180, y=60))) == 2
    svg = Diagram.model_validate({
        "title": "Маршрут", "mode": "geographic", "basemap": "world",
        "paths": [{"points": [a.model_dump(), b.model_dump()]}],
    }).svg()
    assert "Суша: Natural Earth 1:110 млн" in svg
    assert 'stroke="#09676c"' in svg


def test_relay_generates_photo_with_responses_tool(tmp_path):
    import base64

    cfg = config()
    cfg.env["RELAY_API_KEY"] = "mock-relay"
    image = b"\xff\xd8\xfftest"

    def provider(request):
        assert request.url.path == "/v1/responses"
        data = json.loads(request.content)
        assert data["model"] == "gpt-6.2-sol"
        assert data["tool_choice"] == {"type": "image_generation"}
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "image_generation_call", "result": base64.b64encode(image).decode()},
        ]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            assert await Solver(cfg, Store(tmp_path), client).generate_photo(answer(), "photo") == image

    asyncio.run(scenario())


def test_relay_diagnostics_redact_unknown_error_code():
    from cube.solver import safe_provider_code

    assert safe_provider_code(httpx.Response(403, json={"error": {"code": "model_access_denied"}})) == "model_access_denied"
    assert safe_provider_code(httpx.Response(403, json={"error": {"code": "private-token", "message": "secret"}})) is None


@pytest.mark.parametrize("code", ["model_not_on_source", "permission_denied"])
def test_relay_403_stops_sol_request(tmp_path, code):
    from cube.solver import ProviderError

    cfg = config()
    cfg.env["RELAY_API_KEY"] = "mock-relay"
    seen = []

    def provider(request):
        seen.append(json.loads(request.content)["model"])
        return httpx.Response(403, json={"error": {"code": code}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            with pytest.raises(ProviderError):
                await Solver(cfg, Store(tmp_path), client).relay_request("system", "question", Answer, job="one")

    asyncio.run(scenario())
    assert seen == ["gpt-6.2-sol"]


def test_relay_waits_without_read_timeout_and_connect_stays_bounded(tmp_path):
    cfg = config()
    cfg.env["RELAY_READ_TIMEOUT_SECONDS"] = "180"

    def provider(request):
        assert request.extensions["timeout"] == {"connect": 10, "read": None, "write": 30, "pool": 10}
        return httpx.Response(200, json={"choices": [{
            "message": {"content": answer().model_dump_json()}, "finish_reason": "stop",
        }]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            solver = Solver(cfg, Store(tmp_path), client)
            assert await solver.request("https://relay.fast/v1", "test", "model", "system", "question", Answer) == answer()

    asyncio.run(scenario())


def test_relay_claude_fences_and_truncation(tmp_path):
    from cube.solver import InvalidAnswer

    marker = chr(96) * 3

    def provider(request):
        payload = json.loads(request.content)
        model = payload["model"]
        raw = f"Готово.\n{marker}JSON\n{answer().model_dump_json()}\n{marker}\n"
        finish = "max_tokens" if model == "truncated" else "stop_sequence"
        return httpx.Response(200, json={"choices": [{
            "finish_reason": finish,
            "message": {"content": [{"type": "text", "text": raw}]},
        }]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            solver = Solver(config(), Store(tmp_path), client)
            args = ("https://relay.fast/v1", "test")
            assert await solver.request(*args, "claude-sonnet-5-5", "system", "question", Answer) == answer()
            with pytest.raises(InvalidAnswer, match="truncated"):
                await solver.request(*args, "truncated", "system", "question", Answer)

    asyncio.run(scenario())


def test_readable_telegram_dollar_math_and_chemistry():
    from cube.telegram_format import readable

    assert readable(r"Ответ: $6{,}5\ г$ $CuCl2 \* 2H2O$; $20\\,°C$.") == (
        "Ответ: 6,5 г CuCl₂ · 2H₂O; 20 °C."
    )
    assert readable(r"$$w=\frac{40}{0{,}868}\approx46{,}083.$$").startswith("w=(40)/(0,868)")
    assert readable("Цена $5 и $10") == "Цена $5 и $10"


def test_long_solutions_use_png_and_text_override_is_honored():
    from cube.bot import solution_format
    from cube.solver import Section

    short = Answer(title="Ответ", subject="algebra", format="text", sections=[Section(text="6")])
    detailed = short.model_copy(update={"sections": [Section(text="Решение. " * 120)]})
    assert solution_format(short, "2+2×2", False) == "text"
    assert solution_format(short, "пришли решение в фото", False) == "png"
    assert solution_format(short, "реши", True) == "png"
    assert solution_format(detailed, "реши №27", False) == "png"
    assert solution_format(detailed, "ответь только текстом", True) == "text"
    essay = detailed.model_copy(update={"subject": "belarusian_literature", "format": "png"})
    assert solution_format(essay, "пришли решение в фото", True) == "text"
    assert solution_format(answer(), "реши", False) == "png"
    assert solution_format(answer(), "ответь текстом", False) == "text"


def test_page_splitting_preserves_display_formula():
    from cube.render import solution_fragments

    formula = r"$$m=\frac{40}{0{,}868}$$"
    text = "пояснение " * 124 + formula + " вывод " * 50
    fragments = list(solution_fragments(text))
    assert "".join(fragments) == text
    assert sum(formula in fragment for fragment in fragments) == 1


def test_photo_combines_analysis_and_solution_in_one_call(tmp_path):
    from unittest.mock import AsyncMock

    from cube.school import Lesson
    from cube.solver import Analysis

    analysis = Analysis(scope_status="in_scope", scope_reason_code="school_task", subject_id="chemistry",
                        answer=answer(), tasks=[
        Task(subject="chemistry", difficulty=4, extracted_condition="Масса кристаллов", visual_required=False),
    ])

    async def scenario():
        solver = Solver(config(), Store(tmp_path), None)
        solver.relay_request = AsyncMock(return_value=analysis)
        solver.verify = AsyncMock()
        result, question = await solver.solve(
            "photo", "Реши", [b"\xff\xd8\xffmock"], Lesson(10, "chemistry", {}, "CubeBot"),
        )
        assert question is None and result.grade == 10
        solver.relay_request.assert_awaited_once()
        solver.verify.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("photo", [False, True])
def test_old_queued_request_is_still_processed(tmp_path, photo):
    service = bot(tmp_path)

    async def scenario():
        await service.handle({"update_id": 41, "message": message(photo=photo)})
        service.store.run("UPDATE jobs SET created=created-3600")
        row, = service.store.rows("SELECT * FROM jobs")
        await service.process(row)

    asyncio.run(scenario())
    assert service.solver.calls == 1
    assert service.store.rows("SELECT state FROM jobs") == [{"state": "done"}]


def test_fifth_off_topic_question_persists_ban_and_enforces_telegram(tmp_path):
    from cube.membership import banned

    service = bot(tmp_path)
    job = {"chat": -1001, "user": 123}
    for number in range(1, 6):
        request = job | {"id": f"message:{number}"}
        reply = service.off_topic_warning(request, "Вопрос вне темы.")
        if number < 5:
            assert f"{number}/5" in reply
            assert not banned(service.store, 123)
        service.off_topic_warning(request, "Дубликат.")

    assert "бессрочно" in reply
    assert banned(Store(tmp_path), 123)
    asyncio.run(service.enforce_topic_bans())
    assert {data["chat_id"] for method, data in service.telegram.calls if method == "banChatMember"} == {
        -1001, *(channel.id for channel in service.config.channels.values())
    }
    assert not service.store.rows("SELECT * FROM topic_ban_targets")


def test_referral_attribution_and_shared_request_limits(tmp_path):
    store = Store(tmp_path)
    assert store.referral_start(100, None, "owner") == "owner"
    assert store.referral_start(200, "owner", "new") == "new"
    assert store.referral_start(200, "other", "ignored") == "new"
    assert store.referral_start(100, "owner", "ignored") == "owner"
    assert store.referral_counts(100) == (0, 1)
    assert not store.reserve_request(200, "day", "guest", False, False)
    assert not store.reserve_request(200, "day", "other-group", False, False)
    assert store.referral_counts(100) == (0, 1)
    assert store.reserve_request(200, "day", "member", False, True)
    store.finish("member", True)
    assert store.referral_counts(100) == (1, 0)
    for index in range(7):
        assert store.reserve_request(100, "day", f"group-{index}", False, True)
    assert not store.reserve_request(100, "day", "extra", False, True)
    assert not store.reserve_request(100, "next", "locked", True, True)


def test_referral_unlock_private_cap_and_weighted_balance(tmp_path):
    store = Store(tmp_path)
    with store.transaction() as con:
        con.executemany("INSERT INTO referrals VALUES (?,100,1)", [(i,) for i in range(200, 240)])
    assert not store.reserve_request(100, "day", "no-subscription", True, False)
    for index in range(40):
        assert store.reserve_request(100, "day", f"direct-{index}", True, True)
    assert not store.reserve_request(100, "day", "direct-40", True, True)
    for index in range(5):
        assert store.reserve_request(100, "day", f"group-{index}", False, True)
    assert not store.reserve_request(100, "day", "group-5", False, True)
    store.finish("direct-0", False)
    assert store.reserve_request(100, "day", "retry", True, True)


def test_private_referrals_available_before_private_questions_unlock(tmp_path):
    service = bot(tmp_path)
    incoming = {"chat": {"id": 123, "type": "private"}, "from": {"id": 123},
                "message_id": 1, "text": "/referrals"}
    asyncio.run(run_one(service, incoming))
    assert "https://t.me/CubeBot?start=ref_" in service.telegram.calls[-1][1]["text"]
    asyncio.run(run_one(service, incoming | {"message_id": 2, "text": "Расскажи о музыке"}, update=2))
    assert "40 подтверждённых" in service.telegram.calls[-1][1]["text"]
    assert not service.store.rows("SELECT id FROM jobs")


def test_unlocked_private_answer_and_docker_denial(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    service = bot(tmp_path)
    with service.store.transaction() as con:
        con.executemany("INSERT INTO referrals VALUES (?,123,1)", [(i,) for i in range(200, 240)])
    solve_private = AsyncMock(return_value=(answer(), None))
    monkeypatch.setattr(service.solver, "solve_private", solve_private, raising=False)
    incoming = {"chat": {"id": 123, "type": "private"}, "from": {"id": 123}, "message_id": 1}
    asyncio.run(run_one(service, incoming | {"document": {"file_name": "Dockerfile"}}, update=1))
    asyncio.run(run_one(service, incoming | {"message_id": 2, "text": "Создай Dockerfile"}, update=2))
    solve_private.assert_not_awaited()
    asyncio.run(run_one(
        service, incoming | {"message_id": 3, "text": "Посоветуй музыку для прогулки"}, update=3,
    ))
    solve_private.assert_awaited_once()
    assert service.store.rows("SELECT cost,private,used FROM daily_requests") == [
        {"cost": 2, "private": 1, "used": 1},
    ]

def test_photo_is_generated_even_after_long_solution(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    service = bot(tmp_path, "png")
    now = [time.time()]
    monkeypatch.setattr("cube.bot.time.time", lambda: now[0])

    async def solve(*args):
        now[0] += 3600
        return answer("png"), None

    photo = AsyncMock(return_value=b"generated-image")
    monkeypatch.setattr(service.solver, "solve", solve)
    monkeypatch.setattr(service.solver, "generate_photo", photo)
    asyncio.run(run_one(service, message()))
    photo.assert_awaited_once()
    assert any(method == "editMessageMedia" for method, _ in service.telegram.calls)


def test_long_literature_answer_skips_image_api(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from cube.solver import Section

    service = bot(tmp_path)
    essay = Answer(title="Сочинение", subject="belarusian_literature", format="png",
                   sections=[Section(text="Тэкст сачынення. " * 200)])
    service.solver.result = essay
    generate = AsyncMock()
    monkeypatch.setattr(service.solver, "generate_photo", generate)
    asyncio.run(run_one(service, message(photo=True)))
    generate.assert_not_awaited()
    assert any(method == "editMessageText" for method, _ in service.telegram.calls)
    assert service.store.rows("SELECT state FROM jobs") == [{"state": "done"}]


def test_subscription_prompt_blocks_first_answer_until_both_channels_joined(tmp_path):
    service = bot(tmp_path)
    service.telegram.left.update({-900, -907})

    async def scenario():
        await run_one(service, message())
        prompt = [data for method, data in service.telegram.calls
                  if method == "sendMessage" and "Чтобы получить ответ" in data["text"]]
        assert len(prompt) == 1
        assert service.solver.calls == 0
        assert not service.store.rows("SELECT * FROM daily_requests")
        keyboard = prompt[0]["reply_markup"]["inline_keyboard"]
        assert {row[0]["text"] for row in keyboard} == {
            "Основной канал", "Канал 7 класса", "Проверить подписку",
        }
        row, = service.store.rows("SELECT * FROM callbacks")
        service.telegram.left.remove(-900)
        await service.callback({"id": "test", "data": row["id"], "from": {"id": 50},
                                "message": {"chat": {"id": -1001, "type": "supergroup"},
                                            "message_id": row["message"]}})
        assert "оставшиеся каналы" in service.telegram.calls[-1][1]["text"]
        assert service.telegram.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"] == "Канал 7 класса"

    asyncio.run(scenario())


def test_leave_in_first_channel_invalidates_full_subscription_check(tmp_path, monkeypatch):
    service = bot(tmp_path)
    call = service.telegram.call

    async def concurrent_leave(method, data=None, files=None):
        response = await call(method, data, files)
        if method == "getChatMember" and data == {"chat_id": -900, "user_id": 50}:
            await service.handle(membership_update(23, -907, "member", "left"))
        return response

    monkeypatch.setattr(service.telegram, "call", concurrent_leave)
    with pytest.raises(Rejected, match="membership_changed"):
        asyncio.run(service.missing(-1001, 50))


def test_referral_start_leads_through_main_subscription_to_class_links(tmp_path):
    service = bot(tmp_path)
    service.store.referral_start(123, None, "owner")
    service.config.group_urls[-1001] = "https://t.me/+testClassLink"
    dm = {"id": 50, "type": "private"}
    incoming = {"chat": dm, "from": {"id": 50}, "message_id": 1, "text": "/start ref_owner"}

    async def click(action):
        await service.callback({"id": "test", "data": action, "from": {"id": 50}, "message": {"chat": dm}})
        return service.telegram.calls[-1][1]["reply_markup"]["inline_keyboard"]

    async def scenario():
        await run_one(service, incoming)
        start = service.telegram.calls[-1][1]
        assert start["link_preview_options"] == {"is_disabled": True}
        assert service.store.referral_counts(123) == (0, 1)
        assert [x[0]["url"] for x in start["reply_markup"]["inline_keyboard"] if "url" in x[0]] == [
            service.config.channels[0].url
        ]
        service.telegram.left.add(-900)
        assert (await click("join:7"))[0][0]["text"] == "Основной канал"
        service.telegram.left.clear()
        assert "7 класс" in {row[0]["text"] for row in await click("join:main")}
        assert [row[0].get("url") for row in (await click("join:7"))[:2]] == [
            service.config.channels[7].url, "https://t.me/+testClassLink",
        ]

    asyncio.run(scenario())


def test_group_subscription_button_verifies_in_same_group(tmp_path):
    service = bot(tmp_path)
    service.telegram.left.add(-900)

    async def scenario():
        await run_one(service, message())
        prompt = service.telegram.calls[-1][1]
        button = prompt["reply_markup"]["inline_keyboard"][-1][0]
        row, = service.store.rows("SELECT * FROM callbacks")
        assert button == {"text": "Проверить подписку", "callback_data": row["id"]}
        service.telegram.left.clear()
        service.telegram.calls.clear()
        await service.handle({"callback_query": {
            "id": "test", "data": button["callback_data"], "from": {"id": 50},
            "message": {"chat": {"id": -1001, "type": "supergroup"}, "message_id": row["message"]},
        }})
        checked = {data["chat_id"] for method, data in service.telegram.calls
                   if method == "getChatMember" and data["user_id"] == 50}
        assert checked == {-900, -907}
        method, edit = service.telegram.calls[-1]
        assert method == "editMessageText"
        assert edit["chat_id"] == -1001 and edit["message_id"] == row["message"]
        assert "Подписки подтверждены" in edit["text"]
        assert not any(method == "sendMessage" for method, _ in service.telegram.calls)

    asyncio.run(scenario())


def test_admin_uses_group_and_private_without_access_quotas(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    service = bot(tmp_path)
    service.config.env["ADMIN_TELEGRAM_IDS"] = "50"
    service.telegram.left.update({-900, -907})
    solve_private = AsyncMock(return_value=(answer(), None))
    monkeypatch.setattr(service.solver, "solve_private", solve_private, raising=False)

    async def scenario():
        for number in range(1, 7):
            await run_one(service, message(number=number), number)
        await run_one(service, {"chat": {"id": 50, "type": "private"}, "from": {"id": 50},
                                "message_id": 7, "text": "Объясни задачу"}, 7)

    asyncio.run(scenario())
    assert service.solver.calls == 6
    solve_private.assert_awaited_once()
    assert not service.store.rows("SELECT * FROM daily_requests")
    assert not any(method == "getChatMember" for method, _ in service.telegram.calls)


def test_telegram_registration_persists_group_channel_and_main(tmp_path, monkeypatch):
    service = bot(tmp_path)
    service.config.env["ADMIN_TELEGRAM_IDS"] = "50"
    call = service.telegram.call

    async def telegram_call(method, data=None, files=None):
        if method == "getChat":
            return {"id": data["chat_id"], "type": "channel", "title": "Учебный канал"}
        return await call(method, data, files)

    monkeypatch.setattr(service.telegram, "call", telegram_call)
    group = {"id": -1200, "title": "Новая учебная группа", "type": "supergroup"}
    private = {"id": 50, "type": "private"}

    async def send(chat, text, update, user=50):
        await service.handle({"update_id": update, "message": {
            "chat": chat, "from": {"id": user}, "text": text, "message_id": update,
        }})

    async def scenario():
        await send(group, "/reg 10", 1, user=51)
        assert not service.allowed(group)
        await send(group, "/reg@CubeBot 10", 2)
        assert service.allowed(group)
        assert service.config.groups[-1200] == 10
        await send(private, "/reg_c", 3)
        await send(private, "-1300", 4)
        await send(private, "http://example.org", 5)
        await send(private, "https://t.me/class_example", 6)
        buttons = service.telegram.calls[-1][1]["reply_markup"]["inline_keyboard"]
        assert buttons[0][0]["text"] == "Основной канал"
        action, = [row[0]["callback_data"] for row in buttons if row[0]["text"] == group["title"]]
        await service.handle({"callback_query": {"id": "stolen", "data": action, "from": {"id": 51},
                                                "message": {"chat": private}}})
        assert not service.store.rows("SELECT * FROM channel_bindings")
        await service.handle({"callback_query": {"id": "bind", "data": action, "from": {"id": 50},
                                                "message": {"chat": private}}})
        assert service.registration.class_channel(-1200).id == -1300
        assert service.config.channels[10].id != -1300
        await send(private, "/reg_c", 7)
        await send(private, "-1400", 8)
        await send(private, "https://t.me/main_example", 9)
        main_action = service.telegram.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        await service.handle({"callback_query": {"id": "main", "data": main_action, "from": {"id": 50},
                                                "message": {"chat": private}}})

    asyncio.run(scenario())
    restarted = bot(tmp_path)
    assert restarted.config.groups[-1200] == 10
    assert restarted.registration.class_channel(-1200).url == "https://t.me/class_example"
    assert restarted.config.channels[0].id == -1400
    assert asyncio.run(restarted.missing(-1200, 51)) == []
    assert {data["chat_id"] for method, data in restarted.telegram.calls
            if method == "getChatMember" and data["user_id"] == 51} == {-1300, -1400}
