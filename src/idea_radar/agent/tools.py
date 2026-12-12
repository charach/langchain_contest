"""에이전트 도구. 읽기 도구는 장부(ledger)를 감싸기만 한다. 승인 도구는 승인된 뒤에만 실행된다.

DB 연결은 build 때 받은 풀(기본 행 형식)에서 빌린다. 결과는 JSON 문자열이다.
원문이 섞인 결과는 middleware.UntrustedSourceMiddleware가 "데이터이지 지시가 아님"으로 감싼다.
"""

from __future__ import annotations

import json
from typing import Any

from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, tool
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .. import ledger
from ..schemas import ExploreOutput, WatchOutput
from .context import Ctx

# 기사 원문·요약이 섞여 나오는 도구 (원문 격리 대상)
# get_idea도 넣는다: 출처 카드의 기사 인용과, 텔레그램으로 들어온 글을 돌려준다
UNTRUSTED = frozenset({"get_company", "search_startups", "list_startups", "search_korea", "get_idea",
                       "search_patents", "get_patent", "search_papers", "get_paper"})


SEARCH_ABSTRACT_CHARS = 300   # 논문 검색 결과의 초록 앞부분 (검증 1회 토큰을 줄인다, 2026-12-12)


def _dump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def prior_art_tools(pool: ConnectionPool, settings) -> list[BaseTool]:
    """특허·논문 검색 (검증에서만). 바깥 요청은 egress가 하고, 결과는 prior_art_cache에 남아 judge가 대조한다."""
    from ..egress import Egress
    from ..prior_art import PriorArt, safe

    egress = Egress(settings)  # 같은 사이트 간격을 도구 호출 사이에도 지키도록 하나를 같이 쓴다

    def call(fn):
        with pool.connection() as c:
            return _dump(safe(lambda: fn(PriorArt(settings, c, egress))))

    @tool
    def search_patents(query: str, limit: int = 10) -> str:
        """KIPRIS 한국 특허·실용신안 검색 (H7). 핵심 기술 요소를 한국어 검색어로 짧게 쓴다 (예: "작업 동작 영상 분석").
        결과: 출원번호(13자리)·발명 명칭·출원인·출원일·상태·IPC·초록. 근거로 쓸 때 ref_id는 출원번호, 인용은 초록에서 그대로.
        참고용 선행 특허일 뿐 법률 판단이 아니다. 월 호출 한도가 있으니 기술 요소마다 1~2번만 찾는다."""
        return call(lambda pa: pa.search_patents(query, limit))

    @tool
    def get_patent(application_number: str) -> str:
        """특허 1건의 서지 상세 (출원인·IPC·초록·청구항 앞부분). 출원번호 13자리."""
        return call(lambda pa: pa.get_patent(application_number))

    @tool
    def search_papers(query: str, source: str = "openalex", since_year: int | None = None, limit: int = 5) -> str:
        """논문 검색 (H8). source="openalex"(기본, 피인용 수 있음) 또는 "arxiv"(최신 프리프린트). 영어 검색어를 쓴다.
        since_year로 최근 논문만 볼 수 있다. 결과: paper_id(OpenAlex W숫자 또는 arxiv:번호)·제목·연도·피인용·초록 앞부분.
        초록 전체는 get_paper로 본다. 근거로 쓸 때 ref_id는 paper_id, 인용은 초록에서 그대로."""
        def run(pa):
            res = pa.search_papers(query, source, since_year, min(limit, 10))
            for r in (res.get("results") or []) if isinstance(res, dict) else []:
                if isinstance(r.get("abstract"), str) and len(r["abstract"]) > SEARCH_ABSTRACT_CHARS:
                    r["abstract"] = r["abstract"][:SEARCH_ABSTRACT_CHARS] + "…"
            return res
        return call(run)

    @tool
    def get_paper(paper_id: str) -> str:
        """논문 1편 (OpenAlex W숫자 또는 arxiv:번호)."""
        return call(lambda pa: pa.get_paper(paper_id))

    papers = [search_papers, get_paper]
    # 키가 없으면 특허 도구를 붙이지 않는다 (부를 때마다 오류만 돌아오고, 도구 정의도 매 호출 입력에 들어간다)
    return ([search_patents, get_patent] if settings.secret("KIPRIS_SERVICE_KEY") else []) + papers


def read_tools(pool: ConnectionPool, task: str, settings=None) -> list[BaseTool]:
    @tool
    def get_company(company_id: int) -> str:
        """회사 1곳의 정보: 이름·나라·도메인, 보존 기사(item_id·제목·요약·본문 일부·URL), 추천 판정과 이유, 회사 소개, 한국 비교.
        인사이트의 근거 인용은 여기 나온 기사 본문에서 그대로 가져온다."""
        with pool.connection() as c:
            return _dump(ledger.get_company(c, company_id))

    @tool
    def search_startups(query: str, limit: int = 10) -> str:
        """장부(투자받은 해외 스타트업) 전문 검색. 고객·문제·방식을 나타내는 짧은 검색어 몇 개를 쓴다.
        결과: company_id, 이름, 한 줄 요약, 나라, 라운드, 점수. 결과가 없으면 검색어를 바꿔 다시 찾는다."""
        with pool.connection() as c:
            return _dump(ledger.search_startups(c, query, limit=min(limit, 20)))

    @tool
    def list_startups() -> str:
        """장부 전체 회사의 한 줄 요약 목록 (크다. 필요할 때만 쓰고 grep으로 본다)."""
        with pool.connection() as c:
            return _dump(ledger.list_startups(c))

    @tool
    def search_korea(query: str, limit: int = 8) -> str:
        """한국 스타트업 뉴스(최근 12개월) 검색. 한국에 비슷한 서비스가 있는지 볼 때 쓴다. 한국어 검색어가 잘 맞는다."""
        with pool.connection() as c:
            return _dump(ledger.search_korea(c, query, limit=min(limit, 15)))

    @tool
    def get_trend(company_ids: list[int]) -> str:
        """비슷한 회사들의 월별 투자 건수·금액·나라 수 (처음 본 달 기준)."""
        with pool.connection() as c:
            return _dump(ledger.get_trend(c, company_ids[:50]))

    @tool
    def get_my_profile() -> str:
        """내 관심 분야·고객 유형·관심 없음·기술·후보 방향, 그리고 내 아이디어 목록(idea_id 포함)."""
        with pool.connection() as c:
            return _dump(ledger.get_my_profile(c))

    @tool
    def get_history() -> str:
        """이전 카드·침묵·보류, 넘긴 카드와 보관한 아이디어(이름·사용자가 적은 이유), 거절한 제안. 예전에 넘긴 것과 비슷하면 침묵한다."""
        with pool.connection() as c:
            return _dump(ledger.get_history(c))

    @tool
    def get_idea(idea_id: int) -> str:
        """내 아이디어 1개의 본문, 출처 카드(회사·인사이트·비슷한 회사), 기존 검증 메모."""
        with pool.connection() as c:
            return _dump(ledger.get_idea(c, idea_id))

    @tool
    def get_coverage() -> str:
        """가장 최근 수집 회차에서 실패·확인 불가였던 소스."""
        with pool.connection() as c:
            return _dump(ledger.get_coverage(c))

    tools = [get_company, search_startups, list_startups, search_korea, get_trend, get_my_profile, get_history]
    if task in ("validate", "watch"):
        tools += [get_idea, get_coverage]
    if task == "validate" and settings is not None:
        tools += prior_art_tools(pool, settings)
    elif task == "red_team":
        tools.append(get_idea)
    return tools


def _approved_by(c, run_id: int, kind: str) -> str:
    """누가 승인했는지 결과 문장에 적는다. 자동 승인인데 에이전트가 "사용자가 승인했다"고 쓰던 것을 막는다 (2026-12-12 실데이터)."""
    row = c.execute("SELECT data->>'auto_approved' FROM agent_actions WHERE run_id = %s AND kind = %s "
                    "ORDER BY id DESC LIMIT 1", (run_id, kind)).fetchone()
    return "서버 검사를 통과해 자동 승인되어" if row and row[0] == "true" else "사용자가 승인해"


def approval_tools(pool: ConnectionPool, task: str) -> list[BaseTool]:
    """승인 도구. interrupt_on으로 묶여 있어 approve/edit 뒤에만 이 함수가 실행된다.
    기본은 서버가 judge로 검사해 자동 승인한다 (agent.auto_approve). false면 사람이 결정한다."""

    @tool
    def propose_idea(card: ExploreOutput, runtime: ToolRuntime[Ctx]) -> str:
        """인사이트 카드와 "내 아이디어 후보" 초안을 사용자에게 제안한다 (사업·아이디어 카드일 때만. 혁신 카드는 부르지 않는다).
        승인되면(기본은 서버 검사를 통과하면 자동 승인, 설정에 따라 사용자 승인) 내 아이디어로 등록된다. 거절되면 그 사유를 읽고 따른다."""
        if card.card_kind == "혁신":
            return "등록하지 않음: 혁신 카드는 참고용이라 제안하지 않는다. propose_idea 없이 최종 출력으로 카드를 내라"
        if card.idea_draft is None:
            return "등록하지 않음: idea_draft가 없다"
        ctx = runtime.context
        draft = card.idea_draft.model_dump()
        kind = {"card_kind": card.card_kind}
        with pool.connection() as c:
            # 미리 검증한 후보가 있으면 그것을 활성화한다 (runner._pre_validate)
            cand = c.execute(
                "SELECT id, data FROM ideas WHERE NOT active AND data->>'candidate' = 'true' "
                "AND (data->>'from_run_id')::bigint = %s ORDER BY id DESC LIMIT 1", (ctx.run_id,)).fetchone()
            if cand:
                idea_id, old = cand
                edited = any(old.get(k) != v for k, v in draft.items())
                c.execute("UPDATE ideas SET active = true, data = data || %s, updated_at = now() WHERE id = %s",
                          (Jsonb({**draft, **kind, "candidate": False, "edited_on_approve": edited}), idea_id))
                covered = c.execute("SELECT 1 FROM events WHERE kind = 'validate' AND idea_id = %s "
                                    "AND status IN ('pending', 'running', 'done') AND data->>'cancelled' IS NULL",
                                    (idea_id,)).fetchone()
                # 초안을 고쳤으면 다시 검증한다. 미리 검증이 실패했거나 취소됐어도 다시 넣는다.
                if edited or not covered:
                    c.execute("INSERT INTO events (kind, idea_id, data) VALUES ('validate', %s, %s)",
                              (idea_id, Jsonb({"trigger": "edited" if edited else "approved"})))
                return f"{_approved_by(c, ctx.run_id, 'idea')} 내 아이디어로 등록됨: idea_id={idea_id}"
            idea_id = c.execute(
                "INSERT INTO ideas (source, data) VALUES ('agent', %s) RETURNING id",
                (Jsonb({**draft, **kind, "from_run_id": ctx.run_id,
                        "from_event_id": ctx.event_id}),),
            ).fetchone()[0]
            # 등록된 아이디어는 바로 검증 대기에 넣는다 (DESIGN §2 ③)
            c.execute("INSERT INTO events (kind, idea_id) VALUES ('validate', %s)", (idea_id,))
            who = _approved_by(c, ctx.run_id, "idea")
        return f"{who} 내 아이디어로 등록됨: idea_id={idea_id}"

    @tool
    def propose_memo_update(idea_id: int, change: WatchOutput, runtime: ToolRuntime[Ctx]) -> str:
        """새 회사 때문에 내 아이디어의 검증 메모가 바뀌어야 할 때 변경점을 제안한다 (action이 제안일 때만).
        승인되면(기본은 서버 검사를 통과하면 자동 승인, 설정에 따라 사용자 승인) 메모에 반영된다. 거절되면 그 사유를 읽고 따른다."""
        ctx = runtime.context
        entry = {**change.model_dump(), "run_id": ctx.run_id, "event_id": ctx.event_id}
        with pool.connection() as c:
            n = c.execute(
                """UPDATE ideas SET data = jsonb_set(data, '{memo_updates}',
                       coalesce(data->'memo_updates', '[]'::jsonb) || %s::jsonb), updated_at = now()
                   WHERE id = %s AND active""",
                (Jsonb([entry]), idea_id),
            ).rowcount
            who = _approved_by(c, ctx.run_id, "memo_patch")
        return f"{who} 메모 변경점을 반영함: idea_id={idea_id}" if n else f"반영 실패: idea_id {idea_id} 없음"

    # 검증 메모는 승인 도구가 아니라 최종 출력으로 낸다. 서버가 judge로 검사하고 승인되면 apply_memo로 저장한다
    return {"explore": [propose_idea], "watch": [propose_memo_update]}.get(task, [])


def apply_memo(conn, idea_id: int, memo: dict, run_id: int) -> bool:
    """승인된 검증 메모를 아이디어에 저장한다. 감시 검색어·작업 지시서는 저장 뒤 서버가 따로 쓴다 (runner._after_memo)."""
    patch = {"memo": {**memo, "run_id": run_id}}
    return conn.execute(
        """UPDATE ideas SET data = data || %s::jsonb, updated_at = now()
           WHERE id = %s AND (active OR data->>'candidate' = 'true')""",
        (Jsonb(patch), idea_id),
    ).rowcount > 0

