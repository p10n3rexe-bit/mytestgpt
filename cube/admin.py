import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .config import telegram_id
from .school import REGISTRY
from .solver import Answer, SUBJECTS

ISSUER = "https://oauth.telegram.org"


class Vault:
    def __init__(self, value):
        try:
            secret = base64.b64decode(value, altchars=b"-_", validate=True)
            self.aes = AESGCM(secret) if len(secret) == 32 else None
        except ValueError:
            self.aes = None

    def encrypt(self, secret):
        if not self.aes:
            raise ValueError("Шифрование недоступно")
        nonce = secrets.token_bytes(12)
        return base64.urlsafe_b64encode(nonce + self.aes.encrypt(nonce, secret.encode(), b"cube-provider-v1")).decode()

    def decrypt(self, value):
        data = base64.urlsafe_b64decode(value)
        return self.aes.decrypt(data[:12], data[12:], b"cube-provider-v1").decode()


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    paused: bool = False
    independent_pools: bool = False
    capture_for_review: bool = False
    queue_limit: int = Field(default=20, ge=1, le=100)
    budget_micros: int = Field(default=10_000_000, ge=0, le=10_000_000)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9._:/-]{1,150}$")
    enabled: bool = False
    vision: bool = False
    verified_at: str = Field(min_length=10, max_length=40)
    evidence: str = Field(min_length=1, max_length=500)
    upper_request_micros: int = Field(gt=0, le=10_000_000)
    max_input_bytes: int = Field(ge=100, le=15_000_000)
    max_output_tokens: int = Field(ge=1, le=16000)
    verified_difficulty: dict[str, int]


class KeyEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    account: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    label: str = Field(min_length=1, max_length=120)
    secret: str = Field(min_length=10, max_length=4096, pattern=r"^[!-~]+$")


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: str = Field(pattern=r"^(approve|reject|delete|review)$")
    reason: str = Field(min_length=1, max_length=200)
    solution: Answer | None = None
    reuse_transcript: bool = False
    condition_summary: str | None = Field(default=None, max_length=4000)


class SpendingReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    micros: int = Field(ge=0, le=1_000_000_000)
    reference: str = Field(min_length=1, max_length=200)


class PoolWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    until: int = Field(ge=0, le=4_102_444_800)


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def secure_cookie(response, name, value, duration):
    response.set_cookie(name, value, max_age=duration, secure=True, httponly=True, samesite="lax", path="/")


def build_admin(config, store, client, vault):
    router = APIRouter()
    origin = config.get("PUBLIC_BASE_URL").rstrip("/")
    url = urlsplit(origin)
    client_id = config.get("TELEGRAM_LOGIN_CLIENT_ID")
    client_secret = config.get("TELEGRAM_LOGIN_CLIENT_SECRET")
    cookie_secret = config.get("SESSION_SECRET").encode()
    secure_origin = (
        url.scheme == "https" and url.netloc and not url.path and not url.query and not url.fragment
        and not url.username and not url.password
    )

    def admins():
        try:
            return {telegram_id(value.strip()) for value in config.get("ADMIN_TELEGRAM_IDS").split(",") if value.strip()}
        except ValueError:
            return set()

    def enabled():
        return bool(secure_origin and client_id.isdecimal() and client_secret and len(cookie_secret) >= 32 and admins())

    def digest(value):
        return hmac.new(cookie_secret, value.encode(), hashlib.sha256).hexdigest()

    def save(kind, data, lifetime):
        session = secrets.token_urlsafe(32)
        with store.transaction() as con:
            con.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
            con.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                        (digest(session), kind, json.dumps(data), time.time() + lifetime))
        return session

    def auth(request, mutate=False):
        if not enabled():
            raise HTTPException(404)
        key = digest(request.cookies.get("__Host-cube", ""))
        rows = store.rows(
            "SELECT content FROM sessions WHERE id=? AND kind='admin' AND expires>?", (key, time.time())
        )
        if not rows:
            raise HTTPException(401)
        data = json.loads(rows[0]["content"])
        if data["user"] not in admins():
            raise HTTPException(403)
        if mutate and (
            request.headers.get("origin") != origin or
            not secrets.compare_digest(request.headers.get("x-csrf-token", ""), data["csrf"])
        ):
            raise HTTPException(403)
        return data

    @router.get("/admin/login")
    async def login():
        if not enabled():
            raise HTTPException(404)
        state, nonce, verifier = (secrets.token_urlsafe(35) for _ in range(3))
        with store.transaction() as con:
            con.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
            if con.execute("SELECT COUNT(*) FROM sessions WHERE kind='login'").fetchone()[0] >= 100:
                raise HTTPException(429)
            sid = secrets.token_urlsafe(32)
            con.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                        (digest(sid), "login", json.dumps([state, nonce, verifier]), time.time() + 300))
        query = urlencode({
            "client_id": client_id, "redirect_uri": origin + "/admin/callback", "response_type": "code",
            "scope": "openid", "state": state, "nonce": nonce, "code_challenge_method": "S256",
            "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
        })
        response = RedirectResponse(ISSUER + "/auth?" + query, 303)
        secure_cookie(response, "__Host-cube-login", sid, 300)
        return response

    @router.get("/admin/callback")
    async def callback(request: Request, code: str = "", state: str = ""):
        if not enabled():
            raise HTTPException(404)
        with store.transaction() as con:
            row = con.execute(
                "DELETE FROM sessions WHERE id=? AND kind='login' AND expires>? RETURNING content",
                (digest(request.cookies.get("__Host-cube-login", "")), time.time()),
            ).fetchone()
        if not row:
            raise HTTPException(403)
        expected, nonce, verifier = json.loads(row["content"])
        if not code or len(code) > 4000 or not secrets.compare_digest(state, expected):
            raise HTTPException(403)
        try:
            result = await client.post(ISSUER + "/token", auth=(client_id, client_secret), data={
                "grant_type": "authorization_code", "code": code, "client_id": client_id,
                "redirect_uri": origin + "/admin/callback", "code_verifier": verifier,
            })
            result.raise_for_status()
            token = result.json()["id_token"]
            header = jwt.get_unverified_header(token)
            keys = await client.get(ISSUER + "/.well-known/jwks.json")
            keys.raise_for_status()
            algorithm = header["alg"]
            if algorithm not in {"RS256", "ES256", "EdDSA", "ES256K"}:
                raise ValueError
            key = next(item for item in keys.json()["keys"] if item.get("kid") == header["kid"])
            claims = jwt.decode(token, jwt.PyJWK.from_dict(key, algorithm=algorithm).key,
                                algorithms=[algorithm], audience=client_id, issuer=ISSUER,
                                options={"require": ["exp", "iat", "sub", "nonce", "id"]})
            user = telegram_id(claims["id"])
            if user not in admins() or not secrets.compare_digest(claims["nonce"], nonce):
                raise ValueError
        except Exception:
            raise HTTPException(403) from None
        session = save("admin", {"user": user, "csrf": secrets.token_urlsafe(32)}, 3600)
        store.audit(user, "login")
        response = RedirectResponse("/admin", 303)
        secure_cookie(response, "__Host-cube", session, 3600)
        response.delete_cookie("__Host-cube-login", secure=True, httponly=True)
        return response

    @router.get("/admin", response_class=HTMLResponse)
    async def dashboard(request: Request):
        try:
            data = auth(request)
        except HTTPException as error:
            if error.status_code == 401:
                return RedirectResponse("/admin/login", 303)
            raise
        return HTMLResponse(PAGE.replace("{{csrf}}", html.escape(data["csrf"])))

    @router.get("/admin/ui.js")
    async def script(request: Request):
        auth(request)
        return Response(SCRIPT, media_type="application/javascript")

    @router.get("/admin/api/overview")
    async def overview(request: Request):
        auth(request)
        return {
            "settings": store.kv("settings", Settings().model_dump()),
            "groups": [{"id": group, "grade": grade} for group, grade in config.groups.items()],
            "channels": {str(grade): {
                "poll": store.kv(f"channel_diagnostic_{channel.id}", {}),
                "event": store.kv(f"channel_event_{channel.id}", {}),
            } for grade, channel in config.channels.items()},
            "strikes": store.rows("SELECT user,count,banned_at FROM strikes ORDER BY banned_at DESC,count DESC LIMIT 100"),
            "strike_events": store.rows(
                "SELECT user,channel,date,update_id,reason FROM strike_events ORDER BY date DESC,update_id DESC LIMIT 100",
            ),
            "subject_registry": {key: item["name"] for key, item in REGISTRY.items()},
            "access_denials": store.rows("SELECT day,reason,count FROM access_metrics ORDER BY day DESC LIMIT 50"),
            "diagnostics": config.diagnostics,
            "jobs": store.rows("SELECT state, COUNT(*) AS count FROM jobs GROUP BY state"),
            "review_jobs": store.rows(
                "SELECT id,state,progress,created FROM jobs "
                "WHERE state IN ('uncertain','queued','ready') ORDER BY created DESC LIMIT 50"
            ),
            "quota": store.rows("SELECT day,state,COUNT(*) AS count FROM quota GROUP BY day,state ORDER BY day DESC LIMIT 20"),
            "spending": store.rows("SELECT period,state,SUM(micros) AS micros FROM spending GROUP BY period,state"),
            "keys": store.rows("SELECT fingerprint,account,label,enabled FROM pool"),
            "spending_review": store.rows(
                "SELECT id,period,micros,state FROM spending WHERE state IN ('pending','estimated') "
                "ORDER BY period DESC, rowid DESC LIMIT 50"
            ),
            "windows": store.rows("SELECT account,name,blocked FROM pool_windows"),
            "models": store.kv("models", []),
            "templates": store.kv("templates", {}),
            "storage_bytes": store.disk_bytes(),
            "audit": store.rows("SELECT at,actor,action,detail FROM audit ORDER BY rowid DESC LIMIT 50"),
        }

    def replace(name, value, user):
        with store.transaction() as con:
            old = con.execute("SELECT value FROM kv WHERE key=?", (name,)).fetchone()
            if old:
                con.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", ("previous_" + name, old["value"]))
            con.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (name, json.dumps(value, ensure_ascii=False)))
            con.execute("INSERT INTO audit VALUES (?,?,?,?)", (time.time(), user, "update", name))
        return {"ok": True}

    @router.put("/admin/api/settings")
    async def settings(request: Request, value: Settings):
        return replace("settings", value.model_dump(), auth(request, True)["user"])

    @router.put("/admin/api/models")
    async def models(request: Request, value: list[Model]):
        user = auth(request, True)["user"]
        if len(value) > 200 or len({model.id for model in value}) != len(value) or any(
            key not in SUBJECTS or not 1 <= score <= 5
            for model in value for key, score in model.verified_difficulty.items()
        ):
            raise HTTPException(422)
        if any(model.enabled for model in value):
            key = config.get("RELAY_API_KEY")
            if not key:
                raise HTTPException(409, "Не настроен ключ Relay.fast")
            try:
                result = await client.get(config.endpoint("RELAY_BASE_URL", "https://relay.fast/v1") + "/models",
                                          headers={"Authorization": "Bearer " + key})
                result.raise_for_status()
                ids = {item["id"] for item in result.json()["data"]}
            except Exception:
                raise HTTPException(502, "Не удалось сверить каталог Relay.fast") from None
            if any(model.enabled and model.id not in ids for model in value):
                raise HTTPException(409, "Модель отсутствует в каталоге")
        return replace("models", [item.model_dump() for item in value], user)

    @router.put("/admin/api/templates")
    async def templates(request: Request, value: dict[str, str]):
        user = auth(request, True)["user"]
        allowed = {*SUBJECTS, "identity", "welcome",
                   *(f"{subject}/{grade}" for subject in REGISTRY for grade in range(7, 12))}
        if any(key not in allowed or len(text) > (2000 if key in {"identity", "welcome"} else 4000)
               for key, text in value.items()):
            raise HTTPException(422)
        return replace("templates", value, user)

    @router.post("/admin/api/rollback/{name}")
    async def rollback(request: Request, name: str):
        user = auth(request, True)["user"]
        if name not in {"settings", "templates"}:
            raise HTTPException(404)
        previous = store.kv("previous_" + name)
        if previous is None:
            raise HTTPException(404)
        return replace(name, previous, user)

    def save_keys(values, user):
        if not vault.aes:
            raise HTTPException(409)
        runtime_secret = config.get("SENSENOVA_API_KEY").encode()
        with store.transaction() as con:
            for value in values:
                if secrets.compare_digest(value.secret.encode(), runtime_secret):
                    raise HTTPException(409)
                fingerprint = digest(value.secret)
                added = con.execute(
                    "INSERT OR IGNORE INTO pool(fingerprint,account,label,secret,enabled) VALUES (?,?,?,?,1)",
                    (fingerprint, value.account, value.label, vault.encrypt(value.secret)),
                ).rowcount
                if not added:
                    raise HTTPException(409)
                con.execute("INSERT INTO audit VALUES (?,?,?,?)", (time.time(), user, "add_key", fingerprint[:12]))
        return {"ok": True, "count": len(values)}

    @router.post("/admin/api/keys")
    async def add_key(request: Request, value: KeyEntry):
        return save_keys([value], auth(request, True)["user"])

    @router.post("/admin/api/keys/import")
    async def import_keys(request: Request, values: list[KeyEntry]):
        user = auth(request, True)["user"]
        if not 1 <= len(values) <= 100:
            raise HTTPException(422)
        return save_keys(values, user)

    @router.post("/admin/api/keys/{fingerprint}/{operation}")
    async def change_key(request: Request, fingerprint: str, operation: str):
        user = auth(request, True)["user"]
        allowed = {"disable": "UPDATE pool SET enabled=0 WHERE fingerprint=?",
                   "enable": "UPDATE pool SET enabled=1 WHERE fingerprint=?",
                   "delete": "DELETE FROM pool WHERE fingerprint=?"}
        if operation not in allowed or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise HTTPException(404)
        with store.transaction() as con:
            if not con.execute(allowed[operation], (fingerprint,)).rowcount:
                raise HTTPException(404)
            con.execute("INSERT INTO audit VALUES (?,?,?,?)", (time.time(), user, operation, fingerprint[:12]))
        return {"ok": True}

    @router.post("/admin/api/spending/{operation}")
    async def reconcile(request: Request, operation: str, value: SpendingReview):
        user = auth(request, True)["user"]
        if not store.reconcile_spending(operation, value.micros, user, value.reference):
            raise HTTPException(409)
        return {"ok": True}

    @router.put("/admin/api/pool/{account}/{window}")
    async def set_window(request: Request, account: str, window: str, value: PoolWindow):
        user = auth(request, True)["user"]
        if window not in {"short", "weekly"}:
            raise HTTPException(404)
        with store.transaction() as con:
            known = account == "runtime" and bool(config.get("SENSENOVA_API_KEY"))
            known = known or con.execute("SELECT 1 FROM pool WHERE account=?", (account,)).fetchone()
            if not known:
                raise HTTPException(404)
            if value.until:
                con.execute("INSERT OR REPLACE INTO pool_windows VALUES (?,?,?)", (account, window, value.until))
            else:
                con.execute("DELETE FROM pool_windows WHERE account=? AND name=?", (account, window))
            con.execute("INSERT INTO audit VALUES (?,?,?,?)",
                        (time.time(), user, "set_pool_window", f"{account} {window} {value.until}"))
        return {"ok": True}

    @router.get("/admin/api/cache")
    async def cache(request: Request, q: str = ""):
        auth(request)
        rows = store.rows(
            "SELECT cache.*, cache_transcript.enabled AS transcript_enabled, "
            "cache_context.cache_id IS NOT NULL AS can_index, cache_conditions.condition AS condition_summary "
            "FROM cache LEFT JOIN cache_transcript ON cache_transcript.cache_id=cache.id "
            "LEFT JOIN cache_context ON cache_context.cache_id=cache.id "
            "LEFT JOIN cache_conditions ON cache_conditions.rowid=cache_context.docid "
            "WHERE instr(cache.id,?) OR instr(solution,?) OR instr(cache_conditions.condition,?) "
            "ORDER BY cache.rowid DESC LIMIT 40", (q, q, q)
        )
        return rows

    @router.post("/admin/api/cache/{item}")
    async def review(request: Request, item: str, value: Decision):
        user = auth(request, True)["user"]
        if not re.fullmatch(r"[a-f0-9]{64}", item):
            raise HTTPException(404)
        states = {"approve": "approved", "reject": "rejected", "review": "review"}
        with store.transaction() as con:
            indexed = con.execute("SELECT docid FROM cache_context WHERE cache_id=?", (item,)).fetchone()
            if indexed:
                con.execute("DELETE FROM cache_conditions WHERE rowid=?", (indexed["docid"],))
            if value.action == "delete":
                changed = con.execute("DELETE FROM cache WHERE id=?", (item,)).rowcount
            else:
                changed = con.execute(
                    "UPDATE cache SET state=?,solution=COALESCE(?,solution),version=version+1 WHERE id=?",
                    (states[value.action], value.solution.model_dump_json() if value.solution else None, item),
                ).rowcount
            if not changed:
                raise HTTPException(404)
            summary = (value.condition_summary or "").strip()
            if value.action == "approve" and summary:
                if not indexed:
                    raise HTTPException(409, "Для решения нет контекста поиска")
                con.execute("INSERT INTO cache_conditions(rowid,cache_id,condition) VALUES (?,?,?)",
                            (indexed["docid"], item, summary))
            if value.action == "delete":
                con.execute("DELETE FROM cache_context WHERE cache_id=?", (item,))
            reuse = value.action == "approve" and value.reuse_transcript
            if value.action == "delete":
                con.execute("DELETE FROM cache_transcript WHERE cache_id=?", (item,))
            elif not con.execute(
                "UPDATE cache_transcript SET enabled=? WHERE cache_id=?", (int(reuse), item),
            ).rowcount and reuse:
                raise HTTPException(409, "Для решения нет полной расшифровки")
            con.execute("INSERT INTO audit VALUES (?,?,?,?)",
                        (time.time(), user, "cache_" + value.action, item + " " + value.reason))
        return {"ok": True}

    @router.post("/admin/api/jobs/{job}/{decision}")
    async def resolve(request: Request, job: str, decision: str):
        user = auth(request, True)["user"]
        allowed_states = {"cancel": ("queued", "ready"), "failed": ("uncertain",), "done": ("uncertain",)}
        if decision not in allowed_states:
            raise HTTPException(404)
        with store.transaction() as con:
            row = con.execute("SELECT state,waiting FROM jobs WHERE id=?", (job,)).fetchone()
            if not row or row["state"] not in allowed_states[decision]:
                raise HTTPException(409)
            if decision == "cancel" and row["waiting"]:
                raise HTTPException(409, "У задания уже есть сообщение ожидания")
            if decision == "done":
                con.execute("UPDATE quota SET state='used' WHERE job=?", (job,))
            else:
                con.execute("DELETE FROM quota WHERE job=? AND state='reserved'", (job,))
            final = "done" if decision == "done" else "failed"
            con.execute("UPDATE jobs SET state=?,input=NULL,output=NULL WHERE id=?", (final, job))
            con.execute("DELETE FROM delivery_checkpoint WHERE job=?", (job,))
            con.execute("INSERT INTO audit VALUES (?,?,?,?)", (time.time(), user, "job_" + decision, job))
        return {"ok": True}

    @router.post("/admin/api/logout")
    async def logout(request: Request):
        user = auth(request, True)["user"]
        store.run("DELETE FROM sessions WHERE id=?", (digest(request.cookies["__Host-cube"]),))
        store.audit(user, "logout")
        response = Response(status_code=204)
        response.delete_cookie("__Host-cube", secure=True, httponly=True)
        return response

    return router


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="csrf" content="{{csrf}}"><title>Cube Control Center</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f1f6f7;color:#14282d;font:16px system-ui}
main{width:min(1040px,94vw);margin:38px auto}header{display:flex;align-items:center;justify-content:space-between;gap:14px}
h1{font-size:clamp(23px,5vw,36px)}section{background:white;border:1px solid #d5e4e6;border-radius:12px;padding:20px;margin:14px 0}
summary{cursor:pointer;font-weight:650}button{background:#09676c;color:white;border:0;border-radius:7px;padding:9px 13px;cursor:pointer}
textarea,input,select{width:100%;margin:7px 0 10px;padding:9px;border:1px solid #aebfc2;border-radius:7px;font:inherit}
textarea,pre{font:13px/1.5 monospace;white-space:pre-wrap;overflow-wrap:anywhere}textarea{min-height:110px}
output{display:block;color:#09676c;min-height:25px}label{display:block}
</style><main><header><h1>Cube Control Center</h1><button id="logout">Выйти</button></header>
<output id="status" role="status"></output>
<section><details open><summary>Состояние и диагностика</summary><pre id="overview"></pre></details></section>
<section><details><summary>Очередь и бюджет</summary><textarea id="settings" aria-label="Настройки JSON"></textarea>
<button data-save="settings">Сохранить</button> <button data-rollback="settings">Вернуть предыдущие</button></details></section>
<section><details><summary>Модели Relay.fast</summary><textarea id="models" aria-label="Модели JSON"></textarea>
<button data-save="models">Сохранить и сверить каталог</button></details></section>
<section><details><summary>Сверка расходов Relay.fast</summary><div id="spending-review"></div></details></section>
<section><details><summary>Предметные шаблоны</summary><textarea id="templates" aria-label="Шаблоны JSON"></textarea>
<button data-save="templates">Сохранить</button> <button data-rollback="templates">Вернуть предыдущие</button></details></section>
<section><details><summary>Ключи SenseNova</summary><div id="keys"></div><form id="pool-window">
<label>Группа ключей или runtime для ключа из окружения<input name="account" required></label>
<label>Окно<select name="window"><option value="short">Короткое</option><option value="weekly">Недельное</option></select></label>
<label>Блокировка до (местное время; пустое поле снимает блокировку)<input name="until" type="datetime-local"></label>
<button>Записать окно</button></form><form id="key-form">
<label>Группа общей квоты<input name="account" required></label><label>Название<input name="label" required></label>
<label>Ключ<input name="secret" type="password" autocomplete="off" required></label><button>Добавить</button></form><details><summary>Импорт ключей списком</summary>
<form id="key-import"><label>Массив JSON с полями account, label и secret
<textarea name="entries" required spellcheck="false" autocomplete="off"></textarea></label>
<button>Импортировать</button></form></details></details></section>
<section><details><summary>Очередь и сверка доставки</summary><div id="jobs"></div></details></section>
<section><details><summary>База решений</summary><form id="search"><input name="q" aria-label="Поиск"><button>Найти</button></form>
<div id="cache"></div></details></section></main><script src="/admin/ui.js" defer></script></html>"""

SCRIPT = """
const el = id => document.getElementById(id);
const csrf = document.querySelector('meta[name=csrf]').content;
async function api(path, method='GET', value) {
  const response = await fetch('/admin/api/' + path, {method, headers:{
    'X-CSRF-Token': csrf, 'Content-Type': 'application/json'
  }, body: value === undefined ? undefined : JSON.stringify(value)});
  if (!response.ok) throw new Error('Запрос отклонён (' + response.status + ')');
  return response.status === 204 ? null : response.json();
}
function perform(action) {
  return async event => {
    event?.preventDefault();
    try { await action(event); el('status').textContent = 'Готово'; }
    catch (error) { el('status').textContent = error.message; }
  };
}
const pretty = value => JSON.stringify(value, null, 2);
async function refresh() {
  const {models, settings, templates, keys, review_jobs, spending_review, ...overview} = await api('overview');
  el('overview').textContent = pretty(overview);
  for (const [name,value] of Object.entries({settings,models,templates})) el(name).value = pretty(value);
  el('jobs').replaceChildren();
  for (const job of review_jobs) {
    const row = document.createElement('p');
    row.textContent = job.id + ' / ' + job.state + ' / частей: ' + job.progress + ' ';
    const options = job.state === 'uncertain' ? [['done','Доставлено полностью'],['failed','Доставка не завершена']]
      : job.state === 'queued' ? [['cancel','Отменить']] : [];
    for (const [decision,label] of options) {
      const button = document.createElement('button');
      button.textContent = label;
      button.onclick = perform(async () => {
        if (!confirm(label + '?')) return;
        await api('jobs/' + encodeURIComponent(job.id) + '/' + decision, 'POST');
        await refresh();
      });
      row.append(button, ' ');
    }
    el('jobs').append(row);
  }
  el('spending-review').replaceChildren();
  for (const item of spending_review) {
    const row = document.createElement('form');
    const title = document.createElement('p');
    title.textContent = item.period + ' / ' + item.id + ' / резерв ' + item.micros + ' микродолларов';
    const micros = document.createElement('input');
    micros.type = 'number';
    micros.min = '0';
    micros.step = '1';
    micros.required = true;
    micros.placeholder = 'Фактическое списание в микродолларах';
    micros.setAttribute('aria-label', micros.placeholder);
    const reference = document.createElement('input');
    reference.required = true;
    reference.maxLength = 200;
    reference.placeholder = 'Ссылка или номер строки выписки';
    reference.setAttribute('aria-label', reference.placeholder);
    const button = document.createElement('button');
    button.textContent = 'Подтвердить списание';
    row.append(title, micros, reference, button);
    row.onsubmit = perform(async () => {
      await api('spending/' + encodeURIComponent(item.id),'POST',{micros:Number(micros.value),reference:reference.value});
      await refresh();
    });
    el('spending-review').append(row);
  }
  el('keys').replaceChildren();
  for (const item of keys) {
    const row = document.createElement('p');
    row.textContent = item.label + ' / ' + item.account + ' ';
    for (const [operation,label] of [[item.enabled ? 'disable' : 'enable', item.enabled ? 'Отключить' : 'Включить'],['delete','Удалить']]) {
      const button = document.createElement('button');
      button.textContent = label;
      button.onclick = perform(async () => {
        if (operation === 'delete' && !confirm('Удалить ключ?')) return;
        await api('keys/' + item.fingerprint + '/' + operation, 'POST');
        await refresh();
      });
      row.append(button, ' ');
    }
    el('keys').append(row);
  }
}
document.querySelectorAll('[data-save]').forEach(button => button.onclick = perform(async () => {
  const name = button.dataset.save;
  await api(name,'PUT',JSON.parse(el(name).value));
  await refresh();
}));
document.querySelectorAll('[data-rollback]').forEach(button => button.onclick = perform(async () => {
  await api('rollback/' + button.dataset.rollback,'POST'); await refresh();
}));
el('pool-window').onsubmit = perform(async event => {
  const {account,window,until} = Object.fromEntries(new FormData(event.target));
  await api('pool/' + encodeURIComponent(account) + '/' + window, 'PUT', {
    until: until ? Math.floor(new Date(until).getTime() / 1000) : 0
  });
  await refresh();
});
el('key-form').onsubmit = perform(async event => {
  await api('keys','POST',Object.fromEntries(new FormData(event.target))); event.target.reset(); await refresh();
});
el('key-import').onsubmit = perform(async event => {
  const values = JSON.parse(new FormData(event.target).get('entries'));
  await api('keys/import','POST',values);
  event.target.reset();
  await refresh();
});
el('logout').onclick = perform(async () => { await api('logout','POST'); location.assign('/admin/login'); });
async function search() {
  const q = new FormData(el('search')).get('q');
  const results = await api('cache?q=' + encodeURIComponent(q));
  el('cache').replaceChildren();
  for (const item of results) {
    const box = document.createElement('details');
    const heading = document.createElement('summary');
    const solution = document.createElement('textarea');
    const reason = document.createElement('input');
    const result = JSON.parse(item.solution);
    heading.textContent = result.title + ' / ' + item.state + ' / v' + item.version;
    solution.value = pretty(result);
    reason.placeholder = 'Причина изменения';
    const reuse = document.createElement('input');
    reuse.type = 'checkbox';
    reuse.style.width = 'auto';
    reuse.checked = item.transcript_enabled === 1;
    const label = document.createElement('label');
    label.append(reuse, ' Разрешить повторное использование по полной расшифровке фото');
    const summary = document.createElement('textarea');
    summary.placeholder = 'Полное обезличенное условие для поиска. Пустое поле отключает поиск.';
    summary.setAttribute('aria-label', summary.placeholder);
    summary.maxLength = 4000;
    summary.value = item.condition_summary || '';
    box.append(heading, solution, reason);
    if (item.can_index) box.append(summary);
    if (item.transcript_enabled !== null) box.append(label);
    for (const [action,label] of [['approve','Подтвердить'],['review','На проверку'],['reject','Отклонить'],['delete','Удалить']]) {
      const button = document.createElement('button');
      button.textContent = label;
      button.onclick = perform(async () => {
        if (action === 'delete' && !confirm('Удалить решение?')) return;
        await api('cache/' + item.id,'POST',{action,reason:reason.value,solution:action === 'delete' ? null : JSON.parse(solution.value),reuse_transcript:action === 'approve' && reuse.checked,condition_summary:action === 'approve' ? summary.value : null});
        await search();
      });
      box.append(button, ' ');
    }
    el('cache').append(box);
  }
}
el('search').onsubmit = perform(search);
perform(refresh)();
"""
