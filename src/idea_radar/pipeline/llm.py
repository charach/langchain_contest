"""배치 단계의 Claude API 쪽: 프롬프트 파일, 요청 만들기, Message Batches 제출·상태·결과, 사용량.

확인한 것 (claude-api 스킬 2026-12-10, anthropic==2.19.0 설치 소스):
- 배치: client.messages.batches.create(requests=[{custom_id, params}]) / retrieve(id).processing_status == "ended" /
  results(id) → custom_id, result.type(succeeded·errored·canceled·expired), 50% 가격.
- 구조화 출력: params.output_config.format = {type: "json_schema", schema}. Haiku 5.5·Sonnet 5.5 둘 다 되고 배치에서도 된다.
  Sonnet 5.5는 강제 tool_choice와 thinking disabled를 거부하므로 둘 다 쓰지 않는다. thinking은 보내지 않는다
  (두 모델 모두 기본이 adaptive). 깊이는 output_config.effort로 정한다 (추출·분류는 low 권장).
- 응답은 thinking 블록으로 시작할 수 있어 content를 type으로 읽는다. stop_reason이 end_turn이 아니면
  (max_tokens·refusal) 실패로 본다.
- 시스템 프롬프트는 고정하고 cache_control을 단다 (최소 캐시 길이 512토큰, 배치에서는 최선 노력).
- usage.input_tokens는 캐시 읽기·쓰기를 뺀 값이다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..budget import Usage
from ..config import ROOT, Settings

PROMPTS_DIR = ROOT / "prompts"
_VER = re.compile(r"prompt_ver:\s*([\w.\-]+)")
_SECTION = re.compile(r"^\[(\w+)\]$")


# ── 프롬프트 파일 ──

@dataclass(frozen=True)
class Prompt:
    version: str
    system: str
    examples: str
    user: str

    def system_text(self) -> str:
        """시스템 프롬프트 + 예시 (고정 → 프롬프트 캐싱)."""
        return self.system if not self.examples else f"{self.system}\n\n예시\n{self.examples}"


def load_prompt(name: str, root: Path | None = None) -> Prompt:
    """prompts/<name>: 첫 주석의 prompt_ver, [system]·[examples]·[user] 구획. [schema]는 설명용이라 버린다."""
    s = ((root or PROMPTS_DIR) / name).read_text(encoding="utf-8")
    m = _VER.search(s)
    if s.lstrip().startswith("<!--") and "-->" in s:
        s = s[s.index("-->") + 3:]
    parts: dict[str, list[str]] = {}
    cur: list[str] | None = None
    for line in s.splitlines():
        sec = _SECTION.match(line.strip())
        if sec:
            cur = parts.setdefault(sec.group(1), [])
            continue
        if cur is not None:
            cur.append(line)
    get = lambda k: "\n".join(parts.get(k, [])).strip()  # noqa: E731
    p = Prompt(version=m.group(1) if m else "", system=get("system"), examples=get("examples"), user=get("user"))
    if not p.system or not p.user:
        raise ValueError(f"prompts/{name}: [system]과 [user] 구획이 필요하다")
    return p


def annual_system(a: Prompt, annual: Prompt) -> str:
    """연간 결과 페이지용 system: stage_a의 system 전체 + annual_winners.md의 덧붙임 (첫 줄 안내문은 뺀다)."""
    extra = annual.system
    first, _, rest = extra.partition("\n")
    if "stage_a.md" in first:
        extra = rest.strip()
    return a.system_text() + "\n\n" + extra


def fill(tpl: str, values: dict[str, Any]) -> str:
    """{name} 자리표시자를 채운다. 모르는 이름과 값 안의 중괄호는 그대로 둔다."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), tpl)


# ── 요청 ──

def estimate_tokens(s: str) -> int:
    """대략 토큰 수: 한·중·일 글자는 1자 1토큰, 그 밖은 4자 1토큰 (Go 레이더 추정식). 새 토크나이저 몫으로 1.3배."""
    cjk = sum(1 for ch in s if ord(ch) >= 0x1100)
    return int((cjk + (len(s) - cjk) / 4 + 1) * 1.3)


@dataclass
class Req:
    custom_id: str
    model: str
    system: str
    user: str
    schema: dict
    max_tokens: int
    effort: str | None = None

    def params(self) -> dict:
        p: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": [{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": self.user}],
            "output_config": {"format": {"type": "json_schema", "schema": self.schema}},
        }
        if self.effort:
            p["output_config"]["effort"] = self.effort
        return p

    def input_tokens(self) -> int:
        return estimate_tokens(self.system) + estimate_tokens(self.user) + 300


# ── 결과 ──

@dataclass
class Result:
    custom_id: str
    ok: bool
    data: Any = None
    error: str = ""
    stop_reason: str = ""
    usage: Usage | None = None


def _g(obj: Any, name: str, default: Any = None) -> Any:
    """SDK 객체와 dict를 같게 읽는다."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def usage_of(model: str, u: Any) -> Usage:
    cc = _g(u, "cache_creation")
    w5 = _g(cc, "ephemeral_5m_input_tokens", 0) if cc is not None else 0
    w1 = _g(cc, "ephemeral_1h_input_tokens", 0) if cc is not None else 0
    if not (w5 or w1):
        w5 = _g(u, "cache_creation_input_tokens") or 0
    stu = _g(u, "server_tool_use")
    return Usage(model=model, input_tokens=_g(u, "input_tokens") or 0, output_tokens=_g(u, "output_tokens") or 0,
                 cache_read=_g(u, "cache_read_input_tokens") or 0, cache_write_5m=w5 or 0, cache_write_1h=w1 or 0,
                 web_searches=(_g(stu, "web_search_requests") or 0) if stu is not None else 0, batch=True)


def parse_message(custom_id: str, model: str, msg: Any) -> Result:
    """성공한 응답 1건. 글 블록을 type으로 모아 JSON으로 읽는다."""
    usage = usage_of(model, _g(msg, "usage"))
    stop = str(_g(msg, "stop_reason") or "")
    texts = [_g(b, "text") or "" for b in (_g(msg, "content") or []) if _g(b, "type") == "text"]
    if stop != "end_turn":
        return Result(custom_id, False, error=f"stop_reason={stop}", stop_reason=stop, usage=usage)
    for cand in ("".join(texts), texts[-1] if texts else ""):
        try:
            return Result(custom_id, True, data=json.loads(cand), stop_reason=stop, usage=usage)
        except ValueError:
            continue
    return Result(custom_id, False, error="응답이 JSON이 아님", stop_reason=stop, usage=usage)


# ── Message Batches ──

@dataclass
class BatchStatus:
    ended: bool
    processing_status: str
    counts: dict = field(default_factory=dict)


class BatchAPI:
    """anthropic.Anthropic(또는 같은 모양의 가짜)의 messages.batches를 감싼다."""

    def __init__(self, client: Any):
        self.client = client

    def submit(self, reqs: list[Req]) -> str:
        if not reqs:
            raise ValueError("빈 배치")
        b = self.client.messages.batches.create(
            requests=[{"custom_id": r.custom_id, "params": r.params()} for r in reqs])
        return b.id

    def status(self, batch_id: str) -> BatchStatus:
        b = self.client.messages.batches.retrieve(batch_id)
        rc = _g(b, "request_counts")
        counts = {k: _g(rc, k, 0) for k in ("processing", "succeeded", "errored", "canceled", "expired")} if rc else {}
        ps = str(_g(b, "processing_status"))
        return BatchStatus(ended=ps == "ended", processing_status=ps, counts=counts)

    def results(self, batch_id: str, models: dict[str, str]) -> list[Result]:
        """models: custom_id → 모델 (사용량 단가용)."""
        out: list[Result] = []
        for r in self.client.messages.batches.results(batch_id):
            cid = _g(r, "custom_id")
            res = _g(r, "result")
            kind = _g(res, "type")
            model = models.get(cid, "")
            if kind == "succeeded":
                out.append(parse_message(cid, model, _g(res, "message")))
            elif kind == "errored":
                err = _g(_g(res, "error"), "error")
                out.append(Result(cid, False, error=f"errored: {_g(err, 'type')}: {_g(err, 'message')}"))
            else:
                out.append(Result(cid, False, error=str(kind)))  # canceled · expired
        return out


def make_client(settings: Settings) -> BatchAPI:
    """진짜 Claude API 클라이언트. 키는 secrets.env(또는 환경변수)의 ANTHROPIC_API_KEY."""
    import anthropic

    key = settings.secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY 없음 (~/.config/langchain-contest/secrets.env)")
    return BatchAPI(anthropic.Anthropic(api_key=key, max_retries=2))
