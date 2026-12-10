"""에이전트 공장 (DESIGN §6).

에이전트 정의(지시문·도구·스킬·메모리)는 하나이고, build_agent(task)가 작업에 맞춰 그래프를 만든다.
작업마다 다른 것: 출력 형식, effort, 호출 상한, (검증만) 계획 도구·반론 서브에이전트·웹 검색.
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
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_anthropic import ChatAnthropic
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
from .middleware import ToolLogMiddleware, UntrustedSourceMiddleware
from .tools import UNTRUSTED, approval_tools, read_tools

SKILLS_DIR = ROOT / "agent" / "skills"
MEMORY_FILE = "/memories/preferences.md"
FS_TOOLS = ["ls", "read_file", "write_file", "edit_file", "glob", "grep"]   # delete·execute 없음
PINNED_SKILLS: dict[str, list[str]] = {
    "explore": ["novelty-judgment", "idea-draft"],
    "validate": ["validation", "prior-art"],
    "watch": ["overlap-judgment"],
}
OUTPUT: dict[str, type[BaseModel]] = {
    "explore": schemas.ExploreOutput,
    "validate": schemas.ValidateOutput,
    "watch": schemas.WatchOutput,
}
APPROVE_EDIT_REJECT = {"allowed_decisions": ["approve", "edit", "reject"]}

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


def chat_model(settings: Settings, task: Task) -> ChatAnthropic:
    a = settings["agent"]
    return ChatAnthropic(
        model=a["model"],
        api_key=settings.secret("ANTHROPIC_API_KEY"),
        max_tokens=a["max_tokens"],
        thinking={"type": "adaptive", "display": "summarized"},
        effort=a["effort"][task],
    )


def build_agent(settings: Settings, task: Task, inf: Infra) -> Any:
    if task != "explore":
        raise NotImplementedError(f"{task} 그래프는 아직 없다")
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
    tools: list[Any] = read_tools(inf.app_pool, task) + approval_tools(inf.app_pool, task)
    interrupt_on = {t.name: APPROVE_EDIT_REJECT for t in approval_tools(inf.app_pool, task)}
    middleware = [
        FilesystemMiddleware(backend=backend, tools=FS_TOOLS),
        MemoryMiddleware(backend=backend, sources=[MEMORY_FILE], add_cache_control=True,
                         system_prompt=prompts.MEMORY),
        ModelCallLimitMiddleware(thread_limit=a["model_call_limit"][task], exit_behavior="end"),
        ToolLogMiddleware(inf.app_pool),
        UntrustedSourceMiddleware(UNTRUSTED),
    ]
    return create_deep_agent(
        model=chat_model(settings, task),
        tools=tools,
        system_prompt=prompts.SYSTEM,
        middleware=middleware,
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
