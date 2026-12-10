"""폼 읽기. python-multipart를 쓰지 않으므로 application/x-www-form-urlencoded만 직접 푼다."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException, Request

MAX_BODY = 1_000_000


async def read_form(request: Request) -> dict[str, str]:
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        raise HTTPException(415, "폼은 application/x-www-form-urlencoded만 받는다")
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(413, "폼이 너무 크다")
    parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {k: v[-1] for k, v in parsed.items()}


def check_origin(request: Request) -> None:
    """다른 사이트에서 보낸 폼을 막는다 (Origin이 있으면 우리 호스트와 같아야 한다)."""
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return
    if urlsplit(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(403, "다른 사이트에서 온 요청")


def safe_next(value: str | None, default: str = "/") -> str:
    """돌아갈 경로는 우리 사이트 안의 경로만 받는다."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return default
