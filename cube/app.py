import asyncio
import fcntl
import logging
from contextlib import asynccontextmanager

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .admin import Vault, build_admin
from .bot import Bot
from .config import Config
from .render import Renderer
from .solver import Solver
from .store import Store
from .telegram import Telegram

LOG = logging.getLogger("cube")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def create_app(config=None, store=None, bot_enabled=True):
    config = config or Config()
    store = store or Store(config.get("DATA_DIR", "/app/data"))
    client = httpx.AsyncClient(follow_redirects=False, timeout=15, trust_env=False)
    vault = Vault(config.get("KEY_ENCRYPTION_SECRET"))

    async def supervise():
        lockfile = store.directory / "polling.lock"
        with lockfile.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                LOG.error("Для этого DATA_DIR уже запущен обработчик Telegram")
                return
            bot = Bot(config, store, Telegram(config.token, client),
                      Solver(config, store, client, vault.decrypt if vault.aes else None), Renderer())
            while True:
                try:
                    await bot.poll()
                except Exception as error:
                    LOG.warning("Перезапуск обработчика Telegram: %s", type(error).__name__)
                    await asyncio.sleep(10)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(supervise()) if bot_enabled and config.token else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(build_admin(config, store, client, vault))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error):
        return JSONResponse(status_code=422, content={"detail": "Некорректные данные запроса."})

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update({
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                                       "connect-src 'self'; form-action 'self'; frame-ancestors 'none'",
        })
        return response

    @app.get("/health")
    async def health():
        store.rows("SELECT 1")
        return {"status": "ok"}

    return app


def main():
    import uvicorn

    load_dotenv()
    uvicorn.run(create_app(), host="0.0.0.0", port=int(Config().get("PORT", "8080")), access_log=False)


if __name__ == "__main__":
    main()
