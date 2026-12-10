"""LLM 응답 녹화·재생 (DESIGN §9 `make replay-recorded`: 키 없이 녹화한 응답으로 시나리오를 재생).

환경 변수 IDEA_RADAR_LLM_MODE=record|replay, IDEA_RADAR_RECORDING=<jsonl 경로>.
- record: 실제 API를 부르고 응답(Message)을 순서대로 JSONL에 덧붙인다.
- replay: API를 부르지 않고 JSONL의 응답을 순서대로 돌려준다. 키가 필요 없다.
에이전트 호출 순서가 같아야 하므로 시나리오는 한 프로세스에서 같은 순서로 돌린다.
비스트리밍 경로(langchain-anthropic 1.9.0 `_create` → `raw.parse()`)만 다룬다.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from anthropic.types import Message
from langchain_anthropic import ChatAnthropic

_lock = threading.Lock()
_cursor: dict[str, int] = {}


class _Raw:
    def __init__(self, message: Message):
        self._m = message
        self.headers: dict[str, str] = {}

    def parse(self) -> Message:
        return self._m


def mode() -> str | None:
    m = os.environ.get("IDEA_RADAR_LLM_MODE")
    return m if m in ("record", "replay") else None


def recording_path() -> Path:
    p = os.environ.get("IDEA_RADAR_RECORDING")
    if not p:
        raise RuntimeError("IDEA_RADAR_RECORDING (녹화 파일 경로)가 필요하다")
    return Path(p)


class RecordingChatAnthropic(ChatAnthropic):
    def _create(self, payload: dict) -> Any:
        path = recording_path()
        if mode() == "replay":
            with _lock:
                lines = path.read_text(encoding="utf-8").splitlines()
                i = _cursor.get(str(path), 0)
                if i >= len(lines):
                    raise RuntimeError(f"녹화된 응답이 모자란다 ({i}번째 호출, {path})")
                _cursor[str(path)] = i + 1
            rec = json.loads(lines[i])
            return _Raw(Message.model_validate(rec["response"]))
        raw = super()._create(payload)
        msg = raw.parse()
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"model": payload.get("model"), "response": msg.model_dump(mode="json")},
                                   ensure_ascii=False) + "\n")
        return _Raw(msg)


def chat_class() -> type[ChatAnthropic]:
    return RecordingChatAnthropic if mode() else ChatAnthropic
