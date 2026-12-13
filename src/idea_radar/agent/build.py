"""에이전트 공장 (DESIGN §6).

에이전트 정의(지시문·도구·스킬·메모리)는 하나이고, build_agent(task)가 작업에 맞춰 그래프를 만든다.
작업마다 다른 것: 출력 형식, effort, 호출 상한, (두 조사) 웹 검색, (기술 조사만) 설정으로 켜는 계획 도구·반론 서브에이전트.
작업은 탐색(explore), 기술 가능성 조사(validate), 회사 기술 조사(techcheck, 2026-12-13 추가) 셋이다. 감시 에이전트는 2026-12-13에 지웠다 (watch.py가 Haiku로 거른다).
한 thread는 처음 만든 작업의 그래프로만 재개한다.

확인 기준: deepagents 0.7.46, langchain 1.5.3, langchain-anthropic 1.9.0 (스파이크 노트, 2026-12-10).
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from deepagents import (FilesystemMiddleware, FilesystemPermission, GeneralPurposeSubagentProfile,
                        HarnessProfile, MemoryMiddleware, create_deep_agent, register_harness_profile)
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend, StoreBackend
from langchain.agents.middleware import ModelCallLimitMiddleware, TodoListMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_anthropic.middleware import AnthropicPauseTurnMiddleware
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.store.postgres import PostgresStore
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from .. import schemas
from ..config import ROOT, Settings
from . import prompts
from .context import Ctx, Task
from .middleware import ToolLogMiddleware, UntrustedSourceMiddleware, WebEvidenceMiddleware
from .tools import UNTRUSTED, approval_tools, read_tools

SKILLS_DIR = ROOT / "agent" / "skills"
MEMORY_FILE = "/memories/preferences.md"
FS_TOOLS = ["ls", "read_file", "write_file", "edit_file", "glob", "grep"]   # delete·execute 없음
PINNED_SKILLS: dict[str, list[str]] = {
    "explore": ["novelty-judgment", "korea-compare"],   # 2026-12-13 저녁: idea-draft를 한국 비교로 바꿈
    "validate": ["feasibility", "prior-art"],
    "techcheck": ["company-tech"],
}
OUTPUT: dict[str, type[BaseModel]] = {
    "explore": schemas.ExploreOutput,
    "validate": schemas.FeasibilityOutput,
    "techcheck": schemas.TechcheckOutput,
}
APPROVE_EDIT_REJECT = {"allowed_decisions": ["approve", "edit", "reject"]}
# thinking.block_binding을 쓰려면 이 베타가 필요하다 (claude-api 문서 preserved thinking, 2026-12-12 확인)
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
# 웹 검색을 쓰는 작업 (논문·특허 도구도 붙는다). 코드 실행 컨테이너를 이어 쓰고 pause_turn을 이어 받는다
WEB_TASKS = ("validate", "techcheck", "red_team")

_registered: set[str] = set()


def _register_profile(model: str) -> None:
    """범용 서브에이전트를 끈다 (하네스 프로필은 모델 키에 전역으로 걸린다)."""
    if model in _registered:
        return
    register_harness_profile(f"anthropic:{model}", HarnessProfile(
        general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)))
    _registered.add(model)


def serializer() -> JsonPlusSerializer:
    """체크포인트에 저장되는 구조화 출력(Pydantic)을 역직렬화 허용 목록에 넣는다."""
    classes = [n for n, o in inspect.getmembers(schemas, inspect.isclass)
               if issubclass(o, BaseModel) and o.__module__ == schemas.__name__]
    return JsonPlusSerializer(allowed_msgpack_modules=[(schemas.__name__, n) for n in classes])


@dataclass
class Infra:
    """그래프가 같이 쓰는 것: 앱 DB 풀(기본 행), LangGraph 풀(dict_row), 체크포인터, 스토어."""
    app_pool: ConnectionPool
    lg_pool: ConnectionPool
    saver: PostgresSaver
    store: PostgresStore


@contextmanager
def infra(settings: Settings, setup: bool = True):
    app_pool = ConnectionPool(settings.dsn, min_size=1, max_size=4, open=True)
    lg_pool = ConnectionPool(settings.dsn, min_size=1, max_size=4, open=True,
                             kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    try:
        saver = PostgresSaver(lg_pool, serde=serializer())
        store = PostgresStore(lg_pool)
        if setup:   # 라이브러리 자체 테이블 (마이그레이션 규칙의 예외, DESIGN §5)
            saver.setup()
            store.setup()
        yield Infra(app_pool, lg_pool, saver, store)
    finally:
        lg_pool.close()
        app_pool.close()


def chat_model(settings: Settings, task: str) -> ChatAnthropic:
    """task: explore/validate/techcheck/red_team. 웹 검색을 쓰는 것은 코드 실행 컨테이너를 이어 쓴다."""
    a = settings["agent"]
    return ChatAnthropic(
        model=a["model"],
        api_key=settings.secret("ANTHROPIC_API_KEY"),
        max_tokens=a["max_tokens"],
        # 승인을 기다리는 동안 코드가 바뀌어 도구 목록이 달라지면, 그 전 thinking 블록은 다른 대화에 묶인 것이 되어
        # 이어 돌릴 때 400이 났다 (2026-12-11 검증 4건). drop_block이면 API가 그 블록만 빼고 이어 간다.
        # 같은 프로세스 안에서는 기록을 고치지 않으므로(append-only) 평소에는 빠지는 블록이 없다.
        thinking={"type": "adaptive", "display": "summarized",
                  "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
        betas=[THINKING_BINDING_BETA],
        effort=a["effort"][task],
        reuse_last_container=True if task in WEB_TASKS else None,
    )


def web_search(max_uses: int) -> dict:
    return {"type": "web_search_20260318", "name": "web_search", "max_uses": max_uses}


def feasibility_flags(settings: Settings) -> dict:
    """기술 조사에서 켜고 끄는 것 (설정 agent.feasibility, DESIGN §2 ③). 기본은 모두 끔."""
    f = settings["agent"].get("feasibility") or {}
    return {k: bool(f.get(k, False)) for k in ("red_team", "todo", "notes")}


def red_team_spec(settings: Settings, inf: Infra, backend) -> dict:
    """기술 반론 서브에이전트 (설정으로 켤 때만). 초안만 받아 따로 반대 근거(논문·웹)를 찾는다.
    검색 한 번 → 반론 정리, 모델 호출 2번. 아이디어 본문은 부모가 설명에 넣는다."""
    a = settings["agent"]
    ro = [t for t in read_tools(inf.app_pool, "red_team", settings) if t.name == "search_papers"]
    return {
        "name": "red-team",
        "description": "기술 가능성 메모 초안의 기술 주장(수치·가져다 쓸 것·원가)을 뒤집을 가장 강한 반대 근거를 따로 찾는다. "
                       "아이디어 본문과 초안 요약만 넘긴다.",
        "system_prompt": prompts.RED_TEAM,
        "tools": ro + [web_search(a["red_team_web_search_max_uses"])],
        "model": chat_model(settings, "red_team"),
        "middleware": [
            FilesystemMiddleware(backend=backend, tools=["ls", "read_file"]),
            ModelCallLimitMiddleware(thread_limit=a["model_call_limit"]["red_team"], exit_behavior="end"),
            AnthropicPauseTurnMiddleware(),
            WebEvidenceMiddleware(inf.app_pool),
            ToolLogMiddleware(inf.app_pool),
            UntrustedSourceMiddleware(UNTRUSTED),
        ],
        "response_format": schemas.RedTeamFindings,
    }


def build_agent(settings: Settings, task: Task, inf: Infra) -> Any:
    a = settings["agent"]
    _register_profile(a["model"])
    backend = CompositeBackend(default=StateBackend(), routes={
        "/memories/": StoreBackend(namespace=lambda rt: ("users", rt.context.user_id, "memories")),
        "/skills/": FilesystemBackend(root_dir=str(SKILLS_DIR), virtual_mode=True),
    })
    permissions = [
        FilesystemPermission(operations=["write"], paths=["/memories/**"], mode="interrupt"),
        FilesystemPermission(operations=["write"], paths=["/skills/**"], mode="deny"),
    ]
    tools: list[Any] = read_tools(inf.app_pool, task, settings) + approval_tools(inf.app_pool, task)
    interrupt_on = {t.name: APPROVE_EDIT_REJECT for t in approval_tools(inf.app_pool, task)}
    middleware = [
        FilesystemMiddleware(backend=backend, tools=FS_TOOLS),
        MemoryMiddleware(backend=backend, sources=[MEMORY_FILE], add_cache_control=True,
                         system_prompt=prompts.MEMORY),
        ModelCallLimitMiddleware(thread_limit=a["model_call_limit"][task], exit_behavior="end"),
        ToolLogMiddleware(inf.app_pool),
        UntrustedSourceMiddleware(UNTRUSTED),
    ]
    subagents = []
    if task in WEB_TASKS:   # 두 조사: 웹 검색 (요청당 상한, 실행 전체 횟수는 과제 문장으로)
        tools.append(web_search(a["web_search_max_uses"]))
        middleware += [AnthropicPauseTurnMiddleware(), WebEvidenceMiddleware(inf.app_pool)]
    if task == "validate":
        flags = feasibility_flags(settings)
        if flags["todo"]:
            middleware.append(TodoListMiddleware())
        if flags["red_team"]:
            subagents.append(red_team_spec(settings, inf, backend))
    return create_deep_agent(
        model=chat_model(settings, task),
        tools=tools,
        system_prompt=prompts.SYSTEM,
        middleware=middleware,
        subagents=subagents,
        skills=["/skills/"],
        memory=[MEMORY_FILE],
        permissions=permissions,
        backend=backend,
        interrupt_on=interrupt_on,
        response_format=OUTPUT[task],
        context_schema=Ctx,
        checkpointer=inf.saver,
        store=inf.store,
        name=f"idea-radar-{task}",
    )
