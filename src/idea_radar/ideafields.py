"""아이디어 본문 칸과 Messages API 클라이언트 (지시서·감시 검색어·감시 거르기·취향 정리가 같이 쓴다).

2026-12-13 아이디어 분석(analysis.py)을 지우면서 여기로 옮겼다.
"""

from __future__ import annotations

import hashlib
import json

from .config import Settings

IDEA_KEYS = ("title", "problem", "customer", "approach", "why_now", "korea_diff", "note")
IDEA_LABELS = {"title": "제목", "problem": "문제", "customer": "고객", "approach": "방식", "why_now": "왜 지금",
               "korea_diff": "한국에서의 차별점", "note": "메모"}


def fields_hash(data: dict) -> str:
    """아이디어 본문의 지문. 본문을 고치면 바뀐다 (감시 검색어의 낡음 판단)."""
    body = json.dumps({k: (data.get(k) or "") for k in IDEA_KEYS}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def idea_text(data: dict) -> str:
    return "\n".join(f"- {IDEA_LABELS[k]}: {' '.join(str(data.get(k)).split())}" for k in IDEA_KEYS if data.get(k))


def make_client(settings: Settings):
    import anthropic

    key = settings.secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY 없음 (~/.config/langchain-contest/secrets.env)")
    return anthropic.Anthropic(api_key=key, max_retries=2)
