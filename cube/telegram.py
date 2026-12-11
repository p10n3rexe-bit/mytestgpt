import asyncio

import httpx


class Rejected(Exception):
    pass


class UnknownDelivery(Exception):
    pass


class Telegram:
    def __init__(self, token, client):
        self.api = f"https://api.telegram.org/bot{token}/"
        self.files = f"https://api.telegram.org/file/bot{token}/"
        self.client = client

    async def call(self, method, data=None, files=None):
        for attempt in range(2):
            try:
                response = await self.client.post(
                    self.api + method, json=data if not files else None,
                    data=data if files else None, files=files,
                    timeout=55 if method == "getUpdates" else 15,
                )
                body = response.json()
            except (httpx.HTTPError, ValueError):
                raise UnknownDelivery(method) from None
            if body.get("ok"):
                return body["result"]
            code = body.get("error_code", response.status_code)
            if code == 429 and attempt == 0:
                delay = body.get("parameters", {}).get("retry_after", 1)
                if isinstance(delay, int) and 0 <= delay <= 15:
                    await asyncio.sleep(delay)
                    continue
            if code >= 500:
                raise UnknownDelivery(method)
            if "message is not modified" in body.get("description", "").lower():
                return True
            raise Rejected(method)

    async def download(self, file_id, limit):
        result = await self.call("getFile", {"file_id": file_id})
        path = result.get("file_path", "")
        if not path or any(part in {"", ".", ".."} for part in path.split("/")) or ":" in path:
            raise Rejected("getFile")
        data = bytearray()
        try:
            async with self.client.stream("GET", self.files + path, timeout=15) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > limit:
                        raise Rejected("getFile")
        except httpx.HTTPError:
            raise Rejected("getFile") from None
        return bytes(data)


def mention_text(message, username, after=False):
    text = message.get("text", message.get("caption", ""))
    entities = message.get("entities", []) if "text" in message else message.get("caption_entities", [])
    encoded = text.encode("utf-16-le")
    spans = []
    for entity in entities:
        if entity.get("type") != "mention":
            continue
        start = entity["offset"] * 2
        end = start + entity["length"] * 2
        if start < 0 or end > len(encoded):
            continue
        if encoded[start:end].decode("utf-16-le", errors="replace").casefold() == "@" + username.casefold():
            spans.append((start, end))
    if not spans:
        return None
    if after:
        return encoded[min(spans)[1]:].decode("utf-16-le").strip()
    for start, end in sorted(set(spans), reverse=True):
        encoded = encoded[:start] + encoded[end:]
    return encoded.decode("utf-16-le").strip()


def subscribed(member):
    status = member.get("status")
    if status in {"creator", "administrator", "member"}:
        return True
    if status in {"left", "kicked"}:
        return False
    if status == "restricted" and isinstance(member.get("is_member"), bool):
        return member["is_member"]
    raise Rejected("getChatMember")
