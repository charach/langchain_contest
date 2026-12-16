"""서버 검증 (DESIGN §6 "서버 검증"). 판정·검증 규칙은 여기에만 둔다.

LLM은 제안만 한다. 화면에 띄울지는 여기서 정한다.
- 인용이 그 기사·특허·논문의 저장된 원문에 그대로 있는가 (공백·따옴표 차이는 무시, 말줄임표로 나눈 조각은 순서대로).
- 웹 근거는 저장한 검색 결과에 있는가만 보고, "웹 근거"로 센다.
- id가 실제로 있는가.
- 같은 회사의 카드가 이미 있는가 (있으면 새 카드가 아니라 갱신), 넘긴 카드·거절한 제안에 해당하는가.
- 에이전트의 승인 도구 호출(judge_proposal): 도구별 출력 검사 + 이 이벤트의 대상이 맞는가 + 취향 메모 쓰기 형식.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

import psycopg

from pydantic import ValidationError

from . import schemas
from .schemas import BuildBrief, ExploreOutput, FeasibilityOutput, TechcheckOutput, WatchCheck

MIN_QUOTE_CHARS = 8
_QUOTES = str.maketrans({"“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "「": '"', "」": '"', "『": '"',
                         "』": '"', "‘": "'", "’": "'", "‚": "'", "–": "-", "—": "-", "―": "-"})
_ELLIPSIS = re.compile(r"\.{3,}|…+|\[\s*\.\.\.\s*\]")


@dataclass
class JudgeResult:
    passed: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    web_evidence: int = 0          # 원문 대조 대신 저장된 검색 결과로 확인한 근거 수
    update_of: int | None = None   # 같은 회사의 기존 카드 run_id (새 카드 대신 갱신)

    def fail(self, msg: str) -> None:
        self.passed = False
        self.errors.append(msg)

    def summary(self) -> str:
        return "통과" if self.passed else "검증 실패: " + "; ".join(self.errors)


def normalize(text: str) -> str:
    """비교용 정규화: NFKC, 소문자, 따옴표·대시 통일, 공백 전부 제거 (한·중·일 띄어쓰기 차이 흡수)."""
    t = unicodedata.normalize("NFKC", text or "").lower().translate(_QUOTES)
    return re.sub(r"\s+", "", t)


def quote_in(quote: str, source: str) -> bool:
    """인용이 원문에 있는가. 말줄임표로 나눈 조각은 원문에 순서대로 있어야 한다."""
    parts = [normalize(p) for p in _ELLIPSIS.split(quote or "")]
    parts = [p.strip("\"'") for p in parts if p.strip("\"'")]
    if not parts or sum(len(p) for p in parts) < MIN_QUOTE_CHARS:
        return False
    src = normalize(source)
    pos = 0
    for p in parts:
        i = src.find(p, pos)
        if i < 0:
            return False
        pos = i + len(p)
    return True


# ── 원문 ──

def item_text(conn: psycopg.Connection, item_id: int) -> str | None:
    r = conn.execute(
        "SELECT concat_ws(E'\\n', title, summary, data->>'body') FROM items WHERE id = %s", (item_id,)
    ).fetchone()
    return r[0] if r else None


def _item_mentions_company(conn: psycopg.Connection, item_id: int, company_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM mentions WHERE item_id = %s AND company_id = %s", (item_id, company_id)
    ).fetchone() is not None


def _item_status(conn: psycopg.Connection, item_id: int) -> str | None:
    r = conn.execute("SELECT status FROM items WHERE id = %s", (item_id,)).fetchone()
    return r[0] if r else None


def _called_tool(conn: psycopg.Connection, run_id: int, tool: str) -> bool:
    """이 실행에서 그 도구를 부른 기록이 있는가 (ToolLogMiddleware가 agent_runs.data.tool_calls에 남긴다)."""
    return conn.execute(
        "SELECT 1 FROM agent_runs r, jsonb_array_elements(coalesce(r.data->'tool_calls', '[]'::jsonb)) t "
        "WHERE r.id = %s AND t->>'name' = %s LIMIT 1", (run_id, tool)).fetchone() is not None


def _exists(conn: psycopg.Connection, table: str, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    if table not in {"companies", "items", "ideas"}:
        raise ValueError(f"표 이름이 아님: {table}")
    return {r[0] for r in conn.execute(f"SELECT id FROM {table} WHERE id = ANY(%s)", (list(ids),))}


def _prior_art_text(conn: psycopg.Connection, sources: tuple[str, ...], ref_id: str) -> str:
    """특허·논문 캐시에서 ref_id가 들어 있는 응답들의 텍스트."""
    rows = conn.execute(
        "SELECT data::text FROM prior_art_cache WHERE source = ANY(%s) AND data::text LIKE %s",
        (list(sources), f"%{ref_id}%"),
    ).fetchall()
    # JSON 이스케이프(\\n, \\")를 풀어 원문과 비교할 수 있게 한다
    out = []
    for (t,) in rows:
        try:
            out.append(json.dumps(json.loads(t), ensure_ascii=False))
        except ValueError:
            out.append(t)
    return "\n".join(out).replace('\\"', '"').replace("\\n", "\n")


def _web_text(conn: psycopg.Connection, run_id: int | None, url: str) -> str:
    if run_id is None:
        return ""
    rows = conn.execute(
        "SELECT data::text FROM web_evidence WHERE run_id = %s AND url = %s", (run_id, url)
    ).fetchall()
    return "\n".join(json.dumps(json.loads(t), ensure_ascii=False) for (t,) in rows)


def check_evidence(conn: psycopg.Connection, res: JudgeResult, where: str, kind: str, ref_id: str,
                   quote: str, run_id: int | None) -> None:
    if kind == "ledger":
        if not str(ref_id).isdigit():
            res.fail(f"{where}: 장부 근거 id가 숫자가 아님 ({ref_id})")
            return
        text = item_text(conn, int(ref_id))
        if text is None:
            res.fail(f"{where}: item_id {ref_id} 없음")
        elif not quote_in(quote, text):
            res.fail(f"{where}: 인용이 기사 {ref_id} 원문에 없음")
    elif kind in ("patent", "paper"):
        sources = ("kipris",) if kind == "patent" else ("openalex", "arxiv")
        text = _prior_art_text(conn, sources, str(ref_id))
        if not text:
            res.fail(f"{where}: {kind} {ref_id}를 조회한 기록 없음")
        elif not quote_in(quote, text):
            res.fail(f"{where}: 인용이 {kind} {ref_id} 원문에 없음")
    elif kind == "web":
        text = _web_text(conn, run_id, str(ref_id))
        if not text:
            res.fail(f"{where}: 저장된 웹 검색 결과에 {ref_id} 없음")
        else:
            # 검색 결과 본문은 암호화되어 오고, 구조화 출력에는 citations가 붙지 않는다 (2026-12-10 실제 API 확인).
            # 그래서 URL이 저장된 검색 결과에 있는지만 요구하고, 인용은 맞춰 볼 수 있을 때만 본다.
            res.web_evidence += 1
            if not quote_in(quote, text):
                res.warnings.append(f"{where}: 웹 인용은 원문 대조 불가 (URL만 확인)")
    else:
        res.fail(f"{where}: 근거 종류 {kind} 모름")


# ── 탐색 ──

KR_NOT_FOUND = "찾지 못함"


def check_korea(conn: psycopg.Connection, res: JudgeResult, out: ExploreOutput, run_id: int | None) -> None:
    """카드의 한국 비교 (DESIGN §2 ① "한국 비교", 2026-12-13 저녁).
    - 한국에서 비슷한 곳마다 이름·무엇이 비슷한지가 있고, 근거가 한국 소스 기사(kr_index, search_korea가 찾는 것)이며
      인용이 그 원문에 글자 그대로 있다. 이름이 그 기사에 안 보이면 경고만 (표기가 달라도 같은 곳일 수 있다).
    - 카드면 한국에서의 차별점이 비지 않았다.
    - 카드인데 비슷한 곳이 비었으면 이 실행에서 search_korea를 부른 기록이 있어야 한다 (run_id가 없으면 확인하지 않는다).
      note에 "찾지 못함"이 없으면 경고.
    침묵·보류는 한국 칸을 비워도 되고, 낸 근거는 같은 검사를 한다."""
    nv = out.novelty
    for n, k in enumerate(nv.kr_similar, 1):
        where = f"한국에서 비슷한 곳 {n}"
        if not k.name.strip() or not k.what.strip():
            res.fail(f"{where}: 이름이나 무엇이 비슷한지가 비었음")
        text = item_text(conn, k.item_id)
        if text is None:
            res.fail(f"{where}: item_id {k.item_id} 없음")
        elif _item_status(conn, k.item_id) != "kr_index":
            res.fail(f"{where}: 기사 {k.item_id}가 한국 소스 기사가 아님 (search_korea 결과의 item_id를 쓴다)")
        elif not quote_in(k.evidence_quote, text):
            res.fail(f"{where}: 인용이 기사 {k.item_id} 원문에 없음")
        elif k.name.strip() and normalize(k.name) not in normalize(text):
            res.warnings.append(f"{where}: 이름 '{k.name}'이 기사 {k.item_id}에 그대로 보이지 않음")
    if out.action != "카드":
        return
    if not nv.kr_diff.strip():
        res.fail("카드인데 한국에서의 차별점(novelty.kr_diff)이 비었음")
    if not nv.kr_similar:
        if run_id is not None and not _called_tool(conn, run_id, "search_korea"):
            res.fail("한국에서 비슷한 곳이 비었는데 이 실행에서 search_korea로 찾은 기록이 없음 "
                     "(찾아 보고, 못 찾았으면 note에 검색어와 '찾지 못함'을 적는다)")
        if KR_NOT_FOUND not in nv.note:
            res.warnings.append("한국에서 비슷한 곳이 비었는데 note에 '찾지 못함'과 검색 기록이 없음")


def judge_explore(conn: psycopg.Connection, out: ExploreOutput, company_id: int,
                  exclude_run_id: int | None = None, run_id: int | None = None) -> JudgeResult:
    """탐색 카드 검사. exclude_run_id: 같은 회사의 이전 카드를 찾을 때 뺄 실행(지금 실행).
    run_id: 지금 실행 (한국 비교의 검색 기록 확인). 보통 둘은 같다."""
    res = JudgeResult()
    if not _exists(conn, "companies", [company_id]):
        res.fail(f"이벤트 회사 {company_id} 없음")
        return res

    similar = out.novelty.similar_in_ledger
    missing = set(similar) - _exists(conn, "companies", similar)
    if missing:
        res.fail(f"비슷한 회사 id 없음: {sorted(missing)}")
    if company_id in similar:
        res.warnings.append("비슷한 회사 목록에 자기 자신이 들어 있음")
    ideas = out.related_ideas
    active = {r[0] for r in conn.execute("SELECT id FROM ideas WHERE id = ANY(%s) AND active", (ideas,))} if ideas else set()
    if set(ideas) - active:
        res.fail(f"내 아이디어 id 없음: {sorted(set(ideas) - active)}")

    if out.action == "카드":
        if not out.insights:
            res.fail("카드인데 인사이트가 없음")
        # 카드 종류 (DESIGN §2 ①, 2026-12-12). 2026-12-13 저녁: 아이디어 후보 초안은 없앴다 (세 종류 모두 카드로 끝난다)
        if out.card_kind is None:
            res.fail("카드인데 카드 종류(card_kind: 사업·아이디어·혁신)가 없음")
        for n, ins in enumerate(out.insights, 1):
            where = f"인사이트 {n}"
            text = item_text(conn, ins.item_id)
            if text is None:
                res.fail(f"{where}: item_id {ins.item_id} 없음")
            elif not _item_mentions_company(conn, ins.item_id, company_id):
                res.fail(f"{where}: 기사 {ins.item_id}가 이 회사 기사가 아님")
            elif not quote_in(ins.evidence_quote, text):
                res.fail(f"{where}: 인용이 기사 {ins.item_id} 원문에 없음")

        prev = conn.execute(
            """
            SELECT r.id FROM agent_runs r JOIN events e ON e.id = r.event_id
            WHERE e.kind = 'explore' AND e.company_id = %s AND r.action IN ('card', 'proposal')
              AND r.id IS DISTINCT FROM %s
            ORDER BY r.id DESC LIMIT 1
            """,
            (company_id, exclude_run_id),
        ).fetchone()
        if prev:
            res.update_of = prev[0]
            skipped = conn.execute(
                "SELECT 1 FROM decisions WHERE target = 'card' AND target_id = %s AND kind IN ('skip', 'known')",
                (prev[0],),
            ).fetchone()
            if skipped:
                res.fail("이미 넘긴(또는 이미 안다고 한) 카드의 회사")
    check_korea(conn, res, out, run_id)
    return res


def check_card_final(res: JudgeResult, out: ExploreOutput, had_proposal: bool) -> None:
    """탐색 최종 출력: 카드는 (세 종류 모두) propose_card가 (자동) 승인된 뒤에만 카드다 (DESIGN §6, 2026-12-13 저녁).
    승인 관문을 건너뛴 카드는 사람 승인 모드에서 거절할 기회가 없다."""
    if out.action == "카드" and not had_proposal:
        res.fail("카드는 propose_card로 제안해 승인된 뒤에 최종 출력으로 낸다")


# ── 승인 도구 호출 (DESIGN §2 공통 규칙: 통과하면 자동 승인) ──

MEMORY_FILE = "/memories/preferences.md"
MEMORY_MAX_CHARS = 4000        # 취향 메모 전체 길이 상한
MEMORY_RULE_MAX_CHARS = 200    # 규칙 한 줄 길이 상한
_MEMORY_FORBIDDEN = re.compile(r"https?://|<|>|```")


def judge_memory(conn: psycopg.Connection, tool: str, args: dict, run_id: int) -> JudgeResult:
    """취향 메모(/memories/preferences.md) 쓰기. 메모는 이후 모든 실행의 지시문에 들어가므로 좁게 연다:
    그 파일만, 한 실행에 한 번, 새 줄은 "- 규칙 (근거: …)" 한 줄(새 파일이면 '#' 제목 한 줄 더), 링크·태그 없음.
    기사에 심은 문장이 영구 지시문이 되는 것을 막는다."""
    res = JudgeResult()
    path = args.get("file_path") or args.get("path")
    if path != MEMORY_FILE:
        res.fail(f"메모는 {MEMORY_FILE}만 고친다 ({path})")
        return res
    if conn.execute("SELECT 1 FROM agent_actions WHERE run_id = %s AND kind = 'memory' AND status = 'approved'",
                    (run_id,)).fetchone():
        res.fail("한 실행에서 메모는 한 번만 고친다")
    if tool == "write_file":
        before, after = "", args.get("content") or ""
    elif tool == "edit_file":
        before, after = args.get("old_string") or "", args.get("new_string") or ""
        if args.get("replace_all"):
            res.fail("replace_all로 고치지 않는다")
        if not after.startswith(before.rstrip("\n")):
            res.fail("메모는 줄을 더하기만 한다 (있던 줄을 지우거나 바꾸지 않는다)")
    else:
        res.fail(f"{tool}은(는) 메모 도구가 아니다")
        return res
    if len(after) > MEMORY_MAX_CHARS:
        res.fail(f"메모가 {MEMORY_MAX_CHARS}자를 넘는다")
    old_lines = {ln.strip() for ln in before.splitlines()}
    added = [ln.strip() for ln in after.splitlines() if ln.strip() and ln.strip() not in old_lines]
    rules = [ln for ln in added if not ln.startswith("#")]
    titles = [ln for ln in added if ln.startswith("#")]
    if len(rules) != 1:
        res.fail(f"규칙은 한 번에 한 줄만 더한다 ({len(rules)}줄)")
    if len(titles) > (1 if tool == "write_file" else 0):
        res.fail("제목 줄은 새 파일에서만 한 줄 쓴다")
    for ln in rules:
        for err in memory_line_errors(ln):
            res.fail(err)
    for ln in titles:
        if _MEMORY_FORBIDDEN.search(ln):
            res.fail("메모에 링크·태그·코드 블록을 넣지 않는다")
    return res


def memory_line_errors(ln: str) -> list[str]:
    """취향 메모 규칙 한 줄의 형식 (에이전트 쓰기와 취향 정리가 같이 쓴다)."""
    errs = []
    if not ln.startswith("- "):
        errs.append("규칙 줄은 '- '로 시작한다")
    if "근거:" not in ln:
        errs.append("규칙 줄에 (근거: 넘긴 카드·거절 사유 요약)이 없다")
    if len(ln) > MEMORY_RULE_MAX_CHARS:
        errs.append(f"규칙 줄이 {MEMORY_RULE_MAX_CHARS}자를 넘는다")
    if _MEMORY_FORBIDDEN.search(ln):
        errs.append("메모에 링크·태그·코드 블록을 넣지 않는다")
    return errs


def check_prefs(rules: list[dict], reason_ids: set[str], memory: str) -> tuple[list[dict], list[str]]:
    """취향 정리가 낸 규칙 검사 (DESIGN §2 ⑥). 통과한 규칙만 줄로 만들어 돌려준다: ([{line, rule, evidence}], 버린 사유).
    근거 id는 입력에 있고 서로 다르며 2개 이상. 이미 메모에 있는 규칙·같은 출력 안의 중복은 버린다. 메모 전체 4000자 안."""
    kept: list[dict] = []
    dropped: list[str] = []
    have = {normalize(ln.split("(근거:")[0].lstrip("- ")) for ln in memory.splitlines() if ln.strip().startswith("- ")}
    total = len(memory)
    for r in rules:
        rule = " ".join(str(r.get("rule") or "").split()).rstrip(".")
        ev = list(dict.fromkeys(str(e).strip() for e in r.get("evidence") or [] if str(e).strip()))
        why = None
        if not rule:
            why = "규칙이 비었다"
        elif bad := [e for e in ev if e not in reason_ids]:
            why = f"입력에 없는 근거 id {bad}"
        elif len(ev) < 2:
            why = "근거 이유가 2개 미만"
        elif normalize(rule) in have:
            why = "이미 메모에 있는 규칙"
        line = f"- {rule} (근거: {', '.join(ev)})"
        if why is None and (errs := memory_line_errors(line)):
            why = "; ".join(errs)
        if why is None and total + len(line) + 1 > MEMORY_MAX_CHARS:
            why = f"메모가 {MEMORY_MAX_CHARS}자를 넘는다"
        if why:
            dropped.append(f"{rule[:40]}: {why}")
            continue
        have.add(normalize(rule))
        total += len(line) + 1
        kept.append({"line": line, "rule": rule, "evidence": ev})
    return kept, dropped


def judge_proposal(conn: psycopg.Connection, tool: str, args: dict, *, company_id: int | None,
                   idea_id: int | None, run_id: int) -> tuple[str, JudgeResult]:
    """승인 도구 호출 하나를 검사한다. (기록 종류, 결과). 통과하면 runner가 자동 승인한다."""
    if tool == "propose_card":
        kind = "card"   # agent_actions.kind (마이그레이션 0008). 예전 propose_idea 기록은 'idea'
        try:
            card = ExploreOutput.model_validate(args.get("card"))
        except ValidationError as e:
            return kind, _invalid("카드", e)
        res = judge_explore(conn, card, company_id, exclude_run_id=run_id, run_id=run_id)
        if card.action != "카드":   # 침묵·보류를 제안 도구로 내면 카드로 기록되던 문제 (2026-12-12)
            res.fail(f"propose_card는 카드일 때만 부른다 ({card.action}이면 최종 출력으로 낸다)")
        return kind, res
    if tool in ("write_file", "edit_file"):
        return "memory", judge_memory(conn, tool, args, run_id)
    res = JudgeResult()
    res.fail(f"{tool}은(는) 이 작업에서 승인하지 않는다.")
    return "memory", res


def _invalid(what: str, e: ValidationError) -> JudgeResult:
    res = JudgeResult()
    res.fail(f"{what} 형식 오류: {e.errors()[:3]}")
    return res


# ── 기술 가능성 조사 (DESIGN §2 ③, 2026-12-13) ──

HYPOTHESES = ("H5", "H7", "H8")
REQUIRED_HYPOTHESES = ("H5", "H8")
NO_PATENT_NOTE = "확인 안 함"
# 기간 등급 (DESIGN §2 ③ "기간 등급", 2026-12-13). 3개월 이하면 핵심이 3개월 안에 된다(core_feasible)고 본다
GRADES = schemas.GRADES
FEASIBLE_GRADES = GRADES[:3]       # 2주 이내 · 1개월 · 3개월
SKIP_PREFIX = "건너뜀 · "


def memo_grade(memo: dict | None) -> str | None:
    """메모의 기간 등급. 등급이 없는 예전 메모·메모 없음이면 None."""
    g = ((memo or {}).get("period") or {}).get("grade")
    return g if g in GRADES else None


def core_feasible(memo: dict | None) -> bool | None:
    """핵심 기능이 3개월 안에 되나. 모델에게 묻지 않고 등급에서 만든다 (3개월 이하면 참).
    등급이 없는 예전 메모는 저장된 scope_3m.core_feasible을 읽고, 예전 건너뜀 메모는 참으로 본다. 모르면 None."""
    if not memo:
        return None
    g = memo_grade(memo)
    if g is not None:
        return g in FEASIBLE_GRADES
    if memo.get("action") == "건너뜀":
        return True
    scope = memo.get("scope_3m") or {}
    return bool(scope["core_feasible"]) if "core_feasible" in scope else None


def _url_key(url: str) -> str:
    """링크 비교용: 앞뒤 공백·끝의 / 와 #조각을 뗀다."""
    return (url or "").strip().split("#")[0].rstrip("/")


def link_seen(conn: psycopg.Connection, run_id: int | None, url: str) -> bool:
    """링크가 이 실행의 웹 검색 결과나 논문·특허 조회 기록에 있는가 (지어낸 링크를 막는다)."""
    key = _url_key(url)
    if not key:
        return False
    if run_id is not None and conn.execute(
            "SELECT 1 FROM web_evidence WHERE run_id = %s AND rtrim(split_part(url, '#', 1), '/') = %s LIMIT 1",
            (run_id, key)).fetchone():
        return True
    return conn.execute("SELECT 1 FROM prior_art_cache WHERE data::text LIKE %s LIMIT 1",
                        (f"%{key}%",)).fetchone() is not None


def judge_feasibility(conn: psycopg.Connection, out: FeasibilityOutput, run_id: int | None,
                      patents: bool = True) -> JudgeResult:
    """기술 가능성 메모 검사. patents=False면 KIPRIS 키가 없어 특허를 보지 않은 실행이다."""
    res = JudgeResult()
    _check_period(res, out)
    if out.action == "건너뜀":
        if not out.skip_reason.strip():
            res.fail("건너뜀인데 건너뛴 이유(skip_reason)가 없음")
        return res

    if not out.core_tech:
        res.fail("핵심 기술 요소(core_tech)가 없음")
    for n, t in enumerate(out.core_tech, 1):
        where = f"기술 요소 {n}({t.element[:20]})"
        if not t.state.strip():
            res.fail(f"{where}: 현재 수준이 비어 있음")
        if not t.evidence:
            res.fail(f"{where}: 근거가 없음")
        for k, ev in enumerate(t.evidence, 1):
            check_evidence(conn, res, f"{where} 근거 {k}", ev.kind, ev.ref_id, ev.quote, run_id)

    for n, r in enumerate(out.reuse, 1):
        if r.url.strip() and not link_seen(conn, run_id, r.url):
            res.fail(f"가져다 쓸 것 {n}({r.name[:30]}): 링크 {r.url[:80]}가 이 조사의 검색 결과에 없음 "
                     "(검색 결과에 나온 URL을 쓰거나 비운다)")

    if out.unit_cost is None or not out.unit_cost.calc.strip():
        res.fail("원가 추정에 계산식(unit_cost.calc)이 없음")
    else:
        for k, ev in enumerate(out.unit_cost.evidence, 1):
            check_evidence(conn, res, f"원가 근거 {k}", ev.kind, ev.ref_id, ev.quote, run_id)
        lo, hi = out.unit_cost.usd_low, out.unit_cost.usd_high
        if lo is not None and hi is not None and lo > hi:
            res.fail("원가 하한이 상한보다 큼")

    if out.hardest is None or not out.hardest.part.strip() or not out.hardest.why.strip():
        res.fail("가장 어려운 부분(hardest의 part·why)이 비어 있음")
    if out.scope_3m is None:
        res.fail("먼저 만들 범위(scope_3m)가 없음")

    ids = [h.id for h in out.hypotheses]
    if len(set(ids)) != len(ids):
        res.fail("가설 id가 겹침")
    for need in REQUIRED_HYPOTHESES:
        if need not in ids:
            res.fail(f"가설 {need}가 없음")
    for h in out.hypotheses:
        if h.status != "모름" and not h.evidence:
            res.fail(f"{h.id}: {h.status}인데 근거가 없음")
        for k, ev in enumerate(h.evidence, 1):
            check_evidence(conn, res, f"{h.id} 근거 {k}", ev.kind, ev.ref_id, ev.quote, run_id)
    if not patents:
        h7 = next((h for h in out.hypotheses if h.id == "H7"), None)
        if h7 is not None and h7.status != "모름":
            res.fail("KIPRIS 키가 없어 특허를 보지 않았으니 H7은 모름이거나 없어야 함")
        if NO_PATENT_NOTE not in out.patent_note:
            res.fail('특허 메모(patent_note)에 "특허: 확인 안 함(키 없음)"이 없음')

    h5 = next((h for h in out.hypotheses if h.id == "H5"), None)
    if h5 is not None and out.period is not None:
        feasible = out.period.grade in FEASIBLE_GRADES
        if h5.status == "반박" and feasible:
            res.fail(f"H5(내가 만들 수 있다)가 반박인데 기간 등급이 {out.period.grade}임 "
                     "(반박이면 6개월 이상이나 혼자서는 어려움)")
        elif h5.status == "지지" and not feasible:
            res.warnings.append(f"H5가 지지인데 기간 등급이 {out.period.grade}임")
    return res


def _check_period(res: JudgeResult, out: FeasibilityOutput) -> None:
    """기간 등급: 조사했어도 건너뛰었어도 있어야 하고, 이유가 비지 않아야 한다 (등급 값은 스키마가 정한다)."""
    if out.period is None:
        res.fail("기간 등급(period)이 없음")
    elif not out.period.why.strip():
        res.fail("기간 등급의 이유(period.why)가 비어 있음")


def memo_verdict(memo: dict | None) -> str | None:
    """기술 메모의 한 줄 결론 (실행 기록·화면·텔레그램이 같이 쓴다). 예전 시장 판정은 legacy로 옮겼다.
    기간 등급이 있으면 등급(건너뛰었으면 "건너뜀 · 등급"), 등급 없는 예전 메모는 3개월 가능·3개월 어려움·건너뜀."""
    if not memo:
        return None
    g = memo_grade(memo)
    skipped = memo.get("action") == "건너뜀"
    if g is not None:
        return SKIP_PREFIX + g if skipped else g
    if skipped:
        return "건너뜀"
    scope = memo.get("scope_3m") or {}
    if "core_feasible" not in scope:
        return None
    return "3개월 가능" if scope["core_feasible"] else "3개월 어려움"


def check_brief(b: BuildBrief, memo: dict) -> JudgeResult:
    """Claude 작업 지시서 (DESIGN §2 ③, brief.py). 무엇·범위·단계가 있고, 단계가 가리키는 가설이 메모에 있고,
    메모에 가져다 쓸 것이 있으면 그 이름 하나 이상이 구성이나 단계에 나오고, 위험이 비어 있지 않다."""
    res = JudgeResult()
    ids = [h.get("id") for h in memo.get("hypotheses") or []]
    if not b.product.strip():
        res.fail("작업 지시서에 무엇을 누구에게(product)가 없음")
    if not b.steps:
        res.fail("작업 지시서에 단계가 없음")
    if not b.scope_in:
        res.fail("작업 지시서에 첫 버전 범위(scope_in)가 없음")
    if not [r for r in b.risks if r.strip()]:
        res.fail("작업 지시서에 위험(risks)이 없음")
    for n, st in enumerate(b.steps, 1):
        bad = [h for h in st.checks if h not in ids]
        if bad:
            res.fail(f"지시서 단계 {n}이 메모에 없는 가설 {', '.join(bad)}을 가리킴")
    names = [r.get("name") for r in memo.get("reuse") or [] if (r.get("name") or "").strip()]
    if names:
        text = normalize(b.stack + " " + " ".join(f"{s.goal} {s.done_when}" for s in b.steps))
        # 이름 뒤 괄호 설명("Gemini API (영상 입력)")은 빼고 본 이름만 찾는다 (12-13 재생에서 괄호 때문에 실패)
        cores = [re.sub(r"\s*[(（\[].*$", "", n).strip() or n for n in names]
        if not any(normalize(n) in text for n in cores):
            res.fail("메모의 가져다 쓸 것이 구성(stack)이나 단계에 하나도 없음")
    return res


# ── 회사 기술 조사 (DESIGN §2 ③-1, 2026-12-13) ──

TECH_SKIP = "건너뜀"
TECH_UNDECIDED_VERDICT = "판단 불가"
TECH_NEEDS_EVIDENCE = ("가능", "과장 가능성")   # 이 판정이면 기술 요소 근거가 하나 이상 있어야 한다


def judge_techcheck(conn: psycopg.Connection, out: TechcheckOutput, company_id: int,
                    run_id: int | None) -> JudgeResult:
    """회사 기술 조사 검사. 주장 인용은 이 회사 기사의 원문에 있어야 하고, 요소 근거는 기술 메모와 같은 검사를 한다."""
    res = JudgeResult()
    if not _exists(conn, "companies", [company_id]):
        res.fail(f"이벤트 회사 {company_id} 없음")
        return res
    skipped = out.verdict == TECH_SKIP
    if out.verdict == TECH_UNDECIDED_VERDICT:
        if out.undecided not in schemas.TECH_UNDECIDED:
            res.fail("판정이 판단 불가인데 그 종류(undecided)가 주장 모호·근거 부족 중 하나가 아님")
    elif out.undecided != schemas.TECH_NA:
        res.fail(f"판정이 {out.verdict}인데 판단 불가의 종류(undecided)가 해당 없음이 아님")
    if not out.why.strip():
        res.fail("건너뛴 이유(why)가 비어 있음" if skipped else "판정 이유(why)가 비어 있음")

    if not skipped:
        if not out.claim.strip():
            res.fail("회사가 내세운 주장(claim)이 비어 있음")
        if not out.claim_evidence:
            res.fail("주장의 근거 인용(claim_evidence)이 없음 (이 회사 기사 원문에서 그대로)")
    for n, ev in enumerate(out.claim_evidence, 1):
        where = f"주장 근거 {n}"
        if ev.kind != "ledger" or not str(ev.ref_id).isdigit():
            res.fail(f"{where}: 주장은 이 회사 기사(kind=ledger, ref_id=item_id)에서 인용한다")
            continue
        text = item_text(conn, int(ev.ref_id))
        if text is None:
            res.fail(f"{where}: item_id {ev.ref_id} 없음")
        elif not _item_mentions_company(conn, int(ev.ref_id), company_id):
            res.fail(f"{where}: 기사 {ev.ref_id}가 이 회사 기사가 아님")
        elif not quote_in(ev.quote, text):
            res.fail(f"{where}: 인용이 기사 {ev.ref_id} 원문에 없음")
    if skipped:
        return res

    if not out.elements:
        res.fail("핵심 기술 요소(elements)가 없음")
    n_ev = 0
    for n, t in enumerate(out.elements, 1):
        where = f"기술 요소 {n}({t.element[:20]})"
        if not t.state.strip():
            res.fail(f"{where}: 지금 수준이 비어 있음")
        n_ev += len(t.evidence)
        for k, ev in enumerate(t.evidence, 1):
            check_evidence(conn, res, f"{where} 근거 {k}", ev.kind, ev.ref_id, ev.quote, run_id)
    if out.verdict in TECH_NEEDS_EVIDENCE and n_ev == 0:
        res.fail(f"판정이 {out.verdict}인데 기술 요소의 근거가 하나도 없음 (근거가 없으면 판단 불가)")
    if not out.hardest.strip():
        res.fail("그 회사가 넘어야 할 가장 어려운 부분(hardest)이 비어 있음")
    return res


def techcheck_verdict(tc: dict | None) -> str | None:
    """회사 기술 조사의 한 줄 결론 (실행 기록의 verdict, 화면 배지)."""
    v = (tc or {}).get("verdict")
    return v if v in schemas.TECH_VERDICTS else None


# ── 감시 거르기 (DESIGN §2 ④, watch.py) ──

def check_ref(conn: psycopg.Connection, out: WatchCheck, company_id: int) -> JudgeResult:
    """같음·비슷함이면 근거 기사가 그 회사의 것이고 인용이 원문에 있어야 참고 목록에 더한다. 무관은 그대로 통과(침묵)."""
    res = JudgeResult()
    if out.level == "무관":
        return res
    if not out.note.strip():
        res.fail("겹치는 점(note)이 비어 있음")
    text = item_text(conn, out.item_id)
    if text is None:
        res.fail(f"item_id {out.item_id} 없음")
    elif not _item_mentions_company(conn, out.item_id, company_id):
        res.fail(f"기사 {out.item_id}가 이 회사 기사가 아님")
    elif not quote_in(out.evidence_quote, text):
        res.fail(f"인용이 기사 {out.item_id} 원문에 없음")
    return res


# ══════════════════════════════════════════════════════════════════════════════
# 판정 규칙: A단계 추출 → kept / discarded(사유) / kr_index (DESIGN §4 판정 규칙 1–8)
# 배치 파이프라인(src/idea_radar/pipeline)이 쓴다. Go 레이더 internal/judge를 옮겼다.
# 위에서부터 처음 걸리는 규칙 하나만 적용한다. 기준 값은 config/exclude.yaml (대기업 사전·단계 기준·잡음 제목).
# ══════════════════════════════════════════════════════════════════════════════

import datetime as _dt  # noqa: E402
from functools import lru_cache as _lru_cache  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

import yaml as _yaml  # noqa: E402

KEPT, DISCARDED, KR_INDEX = "kept", "discarded", "kr_index"
# 판정 4b: LLM이 판단한 회사 유형 중 폐기할 것 (unknown은 남긴다)
NOT_STARTUP_TYPES = frozenset({"big_company", "public_company", "investor", "public_institution"})
# 판정 4c: 라운드 순서. 순서를 매길 수 없는 라운드(bridge·grant·debt·other)는 0이라 검사하지 않는다.
ROUND_RANK = {"pre-seed": 1, "seed": 2, "series_a": 3, "series_b": 4, "series_c": 5, "series_d": 6, "growth": 6,
              "series_e_plus": 7}
# 대략 환율 (USD 기준, Go 레이더 2026-11 근사값). 판정 4c·정렬용이라 정밀도는 필요 없다.
USD_PER = {"USD": 1, "EUR": 1.08, "GBP": 1.27, "JPY": 0.0066, "CNY": 0.14, "RMB": 0.14, "KRW": 0.00072, "INR": 0.012,
           "SGD": 0.74, "CHF": 1.12, "SEK": 0.095, "ILS": 0.27, "AED": 0.27, "CAD": 0.73, "AUD": 0.66, "HKD": 0.13,
           "TWD": 0.031, "BRL": 0.18, "IDR": 0.000063, "VND": 0.000039, "NOK": 0.093, "DKK": 0.145, "PLN": 0.25}
_CUR_ALIAS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "円": "JPY", "YEN": "JPY", "元": "CNY",
              "人民币": "CNY", "원": "KRW", "₩": "KRW", "₹": "INR", "S$": "SGD"}
_SENTENCE = re.compile(r"(?:\. |。|! |\? |！|？)")


@dataclass(frozen=True)
class MentionRules:
    big_keys: frozenset[str]          # 대기업 사전 회사명 키 (allow 제외)
    max_round_rank: int               # 0이면 검사 안 함
    max_amount_usd: float             # 0이면 검사 안 함
    noise_titles: tuple[re.Pattern, ...]
    exclude_signals: frozenset[str] = frozenset()   # 받지 않는 신호 (판정 4d)


@_lru_cache(maxsize=4)
def load_mention_rules(path: str | None = None) -> MentionRules:
    from .companies import name_key
    from .config import ROOT

    p = _Path(path) if path else ROOT / "config" / "exclude.yaml"
    raw = _yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else {}
    raw = raw or {}
    allow = {name_key(a) for a in raw.get("allow") or []}
    keys = frozenset(k for k in (name_key(c) for c in raw.get("companies") or []) if k and k not in allow)
    noise = tuple(re.compile(e, re.IGNORECASE) for lang in sorted(raw.get("noise_titles") or {})
                  for e in raw["noise_titles"][lang])
    return MentionRules(big_keys=keys, max_round_rank=ROUND_RANK.get(raw.get("max_round") or "", 0),
                        max_amount_usd=float(raw.get("max_amount_usd") or 0), noise_titles=noise,
                        exclude_signals=frozenset(raw.get("exclude_signals") or []))


def to_usd(amount: float | None, currency: str | None) -> float | None:
    if amount is None or not currency:
        return None
    c = currency.strip().upper()
    c = _CUR_ALIAS.get(c, _CUR_ALIAS.get(currency.strip(), c))
    rate = USD_PER.get(c)
    return float(amount) * rate if rate is not None else None


def evidence_in_text(quote: str, text: str) -> bool:
    """판정 규칙 3: 근거 인용이 원문에 그대로 있는가 (문장 단위).

    모델이 제목과 본문을 이어 붙여 인용하는 경우가 있어, 통째로 없으면 문장으로 나눠
    각 문장(4글자 이상)이 원문에 있으면 통과한다. 지어낸 문장이 하나라도 있으면 실패다.
    """
    if not (quote or "").strip():
        return False
    if quote_in(quote, text):
        return True
    src = normalize(text)
    n = 0
    for part in _SENTENCE.split(quote):
        p = normalize(part).strip(".。\"'")
        if len(p) < 4:
            continue
        if p not in src:
            return False
        n += 1
    return n > 0


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def config_discard(m: dict, signal: str, rules: MentionRules) -> str | None:
    """설정(exclude.yaml)만 보는 판정: 4c 후기 단계(라운드 상한·금액 상한·인수), 4d 받지 않는 신호.
    원문이 필요 없어서, 설정을 바꾼 뒤 이미 남긴 언급에 다시 적용할 수 있다 (rejudge)."""
    rnd = m.get("round")
    if rnd == "acquisition" or (rules.max_round_rank and ROUND_RANK.get(rnd or "", 0) > rules.max_round_rank):
        return "too_late_stage"
    usd = m.get("amount_usd")
    if usd is not None and rules.max_amount_usd and float(usd) > rules.max_amount_usd:
        return "too_late_stage"
    if signal in rules.exclude_signals:
        return "signal_off"
    return None


def rejudge(conn, rules: MentionRules | None = None, dry_run: bool = False) -> dict:
    """설정을 바꾼 뒤 이미 남긴(kept) 언급에 설정 판정(config_discard)을 다시 적용한다. LLM 없음.
    폐기한 언급은 data.rejudged에 이전 판정을 남긴다. 남은 언급이 없어진 회사의 대기 중 탐색 이벤트는 끝낸다."""
    from psycopg.types.json import Jsonb

    rules = rules or load_mention_rules()
    rows = conn.execute(
        """SELECT m.id, m.company_id, m.data, i.signal FROM mentions m JOIN items i ON i.id = m.item_id
           WHERE m.decision = 'kept' ORDER BY m.id""").fetchall()
    dropped: dict[str, int] = {}
    companies: set[int] = set()
    at = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    for mid, cid, data, signal in rows:
        reason = config_discard(data or {}, signal, rules)
        if not reason:
            continue
        dropped[reason] = dropped.get(reason, 0) + 1
        if cid:
            companies.add(cid)
        if not dry_run:
            conn.execute(
                "UPDATE mentions SET decision = %s, discard_reason = %s, data = data || %s WHERE id = %s",
                (DISCARDED, reason, Jsonb({"rejudged": {"from": KEPT, "at": at}}), mid))
    # 남은(kept) 언급이 하나도 없게 되는 회사
    gone = [cid for cid in sorted(companies)
            if all(config_discard(r[2] or {}, r[3], rules) for r in rows if r[1] == cid)]
    events = 0
    if gone and not dry_run:
        events = conn.execute(
            """UPDATE events SET status = 'done', data = data || %s
               WHERE kind = 'explore' AND status = 'pending' AND company_id = ANY(%s)""",
            (Jsonb({"closed_by": "rejudge", "at": at}), gone)).rowcount
    return {"checked": len(rows), "dropped": dropped, "companies_gone": len(gone), "events_closed": events}


def judge_mention(m: dict, *, signal: str, title: str, text: str, is_funding_event: bool,
                  source_is_kr: bool, rules: MentionRules) -> tuple[str, str | None]:
    """언급 1곳의 판정 (decision, discard_reason). m은 A단계 추출 필드 + amount_usd."""
    from .companies import name_key

    name = (m.get("company_name") or "").strip()
    native = (m.get("company_name_native") or "").strip()
    # 0b. 스타트업 소개가 아닌 기사 (LLM 전 사전 차단과 같은 패턴을 다시 적용한다)
    if signal in ("funding_news", "pitch_winner") and any(r.search(title or "") for r in rules.noise_titles):
        return DISCARDED, "not_startup_news"
    # 1. 회사명이 없다
    if not name:
        return DISCARDED, "no_company"
    # 2. 회사명이 원문에 없다 (모델이 지어낸 이름). 원어 이름이 원문에 있어도 통과
    src = normalize(text)
    if normalize(name) not in src and not (native and normalize(native) in src):
        return DISCARDED, "name_not_in_text"
    # 3. 근거 인용이 원문에 그대로 없다
    if not evidence_in_text(m.get("evidence_quote") or "", text):
        return DISCARDED, "evidence_mismatch"
    # 4. 한국 회사이거나 한국 소스
    if source_is_kr or (m.get("country") or "").strip().upper() == "KR":
        return KR_INDEX, None
    # 4a. 대기업 사전
    if name_key(name) in rules.big_keys or (native and name_key(native) in rules.big_keys):
        return DISCARDED, "big_company"
    # 4b. 회사 유형 (대기업·상장사·투자사·공공기관)
    if m.get("company_type") in NOT_STARTUP_TYPES:
        return DISCARDED, "not_startup"
    # 4c·4d. 단계 상한·받지 않는 신호 (설정만 보는 규칙이라 rejudge도 이것을 쓴다)
    reason = config_discard(m, signal, rules)
    if reason:
        return DISCARDED, reason
    rnd = m.get("round")
    if signal == "funding_news":
        # 5. 투자 사건이 아니다
        if not is_funding_event:
            return DISCARDED, "not_funding_event"
        # 6. 라운드·금액·투자사가 모두 없다
        if _blank(rnd) and m.get("amount") is None and not any(not _blank(i) for i in m.get("investors") or []):
            return DISCARDED, "no_funding_detail"
    elif signal == "pitch_winner":
        # 7. 실제로 수상하지 않았다
        if m.get("is_winner") is not True:
            return DISCARDED, "not_winner"
    # 8. 그 밖 (launch: 회사가 직접 쓴 출시 글이라 투자·수상 정보를 요구하지 않는다)
    return KEPT, None


# ══════════════════════════════════════════════════════════════════════════════
# 수집 단계 규칙: LLM 전 사전 차단(판정 규칙 0·0b) (DESIGN §4).
# 수집(src/idea_radar/collect)이 쓴다. Go 레이더 internal/prefilter·exclude NoiseTitle을 옮겼다.
# 기준 값: config/patterns.yaml(규칙 0), config/exclude.yaml noise_titles(규칙 0b).
# ══════════════════════════════════════════════════════════════════════════════

from pathlib import Path as _PfPath  # noqa: E402

import yaml as _pf_yaml  # noqa: E402


@dataclass(frozen=True)
class PrefilterRules:
    amount: tuple[re.Pattern, ...]
    round: tuple[re.Pattern, ...]
    investor: tuple[re.Pattern, ...]
    noise_titles: tuple[re.Pattern, ...]


def _pf_compile(groups: dict | None, flags: int) -> tuple[re.Pattern, ...]:
    groups = groups or {}
    return tuple(re.compile(e, flags) for lang in sorted(groups) for e in groups[lang] or [])


def load_prefilter_rules(patterns_path: str | None = None, exclude_path: str | None = None) -> PrefilterRules:
    """규칙 0·0b 패턴을 읽는다. 대소문자 무시.
    규칙 0은 Go(RE2)처럼 \\b·\\d·\\s를 ASCII로 본다: 'Seedラウンド'처럼 비영어 글자와 붙어 있어도 걸리게 (보수적으로 넓게)."""
    from .config import ROOT

    pp = _PfPath(patterns_path) if patterns_path else ROOT / "config" / "patterns.yaml"
    ep = _PfPath(exclude_path) if exclude_path else ROOT / "config" / "exclude.yaml"
    pat = _pf_yaml.safe_load(pp.read_text(encoding="utf-8")) or {}
    exc = _pf_yaml.safe_load(ep.read_text(encoding="utf-8")) or {}
    f0 = re.IGNORECASE | re.ASCII
    return PrefilterRules(
        amount=_pf_compile(pat.get("amount"), f0),
        round=_pf_compile(pat.get("round"), f0),
        investor=_pf_compile(pat.get("investor"), f0),
        # 0b는 A단계 뒤 judge_mention의 재검사와 같은 플래그로 컴파일한다
        noise_titles=_pf_compile(exc.get("noise_titles"), re.IGNORECASE),
    )


def funding_hits(text: str, rules: PrefilterRules) -> dict[str, str]:
    """규칙 0: 묶음(amount·round·investor)별로 처음 걸린 구절."""
    out: dict[str, str] = {}
    for name, pats in (("amount", rules.amount), ("round", rules.round), ("investor", rules.investor)):
        for p in pats:
            m = p.search(text or "")
            if m:
                out[name] = m.group(0).strip()
                break
    return out


def noise_title(title: str, rules: PrefilterRules) -> str | None:
    """규칙 0b: 제목이 스타트업 소개가 아닌 기사 패턴에 걸리면 걸린 구절."""
    for p in rules.noise_titles:
        m = p.search(title or "")
        if m:
            return m.group(0)
    return None


def prefilter_reason(title: str, text: str, signal: str, rules: PrefilterRules) -> str | None:
    """LLM 전 사전 차단. 버릴 사유 코드(no_funding_detail·not_startup_news) 또는 None(LLM으로 넘김).
    text는 요약·본문. 규칙 0은 제목+text 전체에서, 규칙 0b는 제목에서만 본다."""
    if signal == "funding_news" and not funding_hits(f"{title}\n{text}", rules):
        return "no_funding_detail"
    if signal in ("funding_news", "pitch_winner") and noise_title(title, rules):
        return "not_startup_news"
    return None
