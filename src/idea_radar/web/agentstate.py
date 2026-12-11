"""에이전트 thread 상태 읽기 (다시 실행하지 않는다).

- 작업 노트: 그래프의 get_state(config).values["files"]. deepagents StateBackend가 가상 파일을
  {경로: {"content": str, "encoding", "created_at", "modified_at"}}로 state의 files 키에 둔다.
  체크포인트는 messages·files를 델타로 저장하므로 체크포인터 원본이 아니라 컴파일된 그래프로 읽어야 한다.
- 판단 과정: get_state_history(config)의 스냅숏을 시간순으로 훑어, 스냅숏마다 새로 생긴 메시지를 단계로 묶는다.
- 취향 메모: PostgresStore의 ("users", user_id, "memories") / "/preferences.md". 값은 {"content": str, ...}.
"""

from __future__ import annotations

import json
from typing import Any

THINK_PREVIEW = 280
TEXT_CLIP = 600
ARGS_CLIP = 400


def _clip(s: Any, n: int) -> str:
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n - 1] + "…"


def _content_text(content: Any) -> str:
    """파일 내용: 문자열이거나 예전 형식(줄 목록)."""
    if isinstance(content, list):
        return "\n".join(str(x) for x in content)
    return content if isinstance(content, str) else ""


def _untrusted_strip(text: str) -> tuple[str, bool]:
    from ..agent.middleware import UNTRUSTED_HEAD, UNTRUSTED_TAIL
    if text.startswith(UNTRUSTED_HEAD):
        text = text[len(UNTRUSTED_HEAD):]
        if text.endswith(UNTRUSTED_TAIL):
            text = text[: -len(UNTRUSTED_TAIL)]
        return text, True
    return text, False


def _config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


def thread_state(graph, thread_id: str) -> dict:
    """작업 노트(files)·할 일(todos)·대기 중 interrupt."""
    st = graph.get_state(_config(thread_id))
    values = st.values or {}
    files = []
    for path, fd in sorted((values.get("files") or {}).items(), key=lambda kv: (not kv[0].startswith("/work/"), kv[0])):
        if not isinstance(fd, dict):
            continue
        files.append({"path": path, "content": _content_text(fd.get("content")),
                      "modified_at": fd.get("modified_at") or fd.get("created_at")})
    return {
        "files": files,
        "todos": values.get("todos") or [],
        "interrupted": bool(getattr(st, "interrupts", ())),
        "next": list(st.next or ()),
        "messages": len(values.get("messages") or []),
        "checkpoint_id": ((st.config or {}).get("configurable") or {}).get("checkpoint_id"),
    }


def _describe(m) -> dict:
    kind = getattr(m, "type", "")
    if kind == "human":
        text = _content_text(m.content) if not isinstance(m.content, list) else " ".join(
            b.get("text", "") for b in m.content if isinstance(b, dict))
        label = "스킬" if text.lstrip().startswith("<skill") else "입력"
        return {"role": "human", "label": label, "text": _clip(text, TEXT_CLIP)}
    if kind == "tool":
        text = m.content if isinstance(m.content, str) else json.dumps(m.content, ensure_ascii=False, default=str)
        text, untrusted = _untrusted_strip(text)
        return {"role": "tool", "name": getattr(m, "name", None), "status": getattr(m, "status", None),
                "untrusted": untrusted, "chars": len(text), "text": _clip(text, TEXT_CLIP)}
    if kind == "ai":
        parts: list[dict] = []
        blocks = m.content if isinstance(m.content, list) else [{"type": "text", "text": m.content or ""}]
        for b in blocks:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t in ("thinking", "reasoning"):
                full = b.get("thinking") or b.get("reasoning") or ""
                if full.strip():
                    parts.append({"kind": "thinking", "preview": _clip(full, THINK_PREVIEW), "text": full,
                                  "long": len(full) > THINK_PREVIEW})
            elif t == "text" and (b.get("text") or "").strip():
                parts.append({"kind": "text", "text": _clip(b["text"], TEXT_CLIP)})
            elif t == "tool_use":
                parts.append({"kind": "tool_call", "name": b.get("name"), "args": _clip(b.get("input") or {}, ARGS_CLIP)})
            elif t == "server_tool_use":
                inp = b.get("input") or {}
                if b.get("name") == "web_search":
                    parts.append({"kind": "web_search", "query": inp.get("query")})
                else:
                    parts.append({"kind": "server", "name": b.get("name")})
            elif t == "web_search_tool_result" and isinstance(b.get("content"), list):
                res = [r for r in b["content"] if isinstance(r, dict) and r.get("url")]
                parts.append({"kind": "web_results", "results": [{"url": r["url"], "title": r.get("title")}
                                                                 for r in res[:8]], "n": len(res)})
        if not any(p["kind"] == "tool_call" for p in parts):
            for tc in getattr(m, "tool_calls", None) or []:
                parts.append({"kind": "tool_call", "name": tc.get("name"), "args": _clip(tc.get("args") or {}, ARGS_CLIP)})
        return {"role": "ai", "parts": parts}
    return {"role": kind or "?", "text": _clip(str(getattr(m, "content", "")), TEXT_CLIP)}


NODE_LABEL = {"model": "모델 호출", "tools": "도구 실행", "__start__": "입력"}


def _node_label(nodes: tuple) -> str:
    """스냅숏을 만든 노드 이름. 같은 노드가 여러 번이면 한 번만 쓰고 횟수를 붙인다 (도구 병렬 실행)."""
    if not nodes:
        return "입력"
    names: dict[str, int] = {}
    for n in nodes:
        label = NODE_LABEL.get(n, n.split(".")[0] if "." in n else n)
        names[label] = names.get(label, 0) + 1
    return ", ".join(f"{k} ×{v}" if v > 1 else k for k, v in names.items())


def thread_steps(graph, thread_id: str) -> dict:
    """get_state_history를 시간순으로 요약한다. 새 메시지가 생긴 스냅숏만 단계로 남긴다."""
    snaps = list(graph.get_state_history(_config(thread_id)))
    snaps.reverse()
    seen: set[str] = set()
    steps: list[dict] = []
    prev_next: tuple = ()
    for s in snaps:
        msgs = (s.values or {}).get("messages") or []
        new = []
        for i, m in enumerate(msgs):
            key = getattr(m, "id", None) or f"{getattr(m, 'type', '')}-{i}"
            if key not in seen:
                seen.add(key)
                new.append(m)
        intr = getattr(s, "interrupts", ()) or ()
        if new or intr:
            step = {"step": (s.metadata or {}).get("step"), "node": _node_label(prev_next),
                    "at": s.created_at, "entries": [_describe(m) for m in new],
                    "interrupt": [_interrupt_summary(i) for i in intr]}
            steps.append(step)
        prev_next = tuple(s.next or ())
    return {"checkpoints": len(snaps), "steps": steps}


def _interrupt_summary(intr) -> dict:
    val = getattr(intr, "value", None) or {}
    reqs = val.get("action_requests") if isinstance(val, dict) else None
    return {"tools": [r.get("name") for r in reqs or []]}


def read_memory(store, user_id: str, key: str = "/preferences.md") -> dict | None:
    item = store.get(("users", user_id, "memories"), key)
    if item is None:
        return None
    value = item.value or {}
    return {"content": _content_text(value.get("content")), "updated_at": item.updated_at,
            "modified_at": value.get("modified_at")}
