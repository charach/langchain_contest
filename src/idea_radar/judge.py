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

from .schemas import BuildBrief, ExploreOutput, ValidateOutput, WatchOutput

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

def judge_explore(conn: psycopg.Connection, out: ExploreOutput, company_id: int,
                  exclude_run_id: int | None = None) -> JudgeResult:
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
        # 카드 종류 (DESIGN §2 ①, 2026-12-12): 혁신은 참고 카드라 초안이 없고, 사업·아이디어는 초안이 있어야 한다
        if out.card_kind is None:
            res.fail("카드인데 카드 종류(card_kind: 사업·아이디어·혁신)가 없음")
        elif out.card_kind == "혁신":
            if out.idea_draft is not None:
                res.fail("혁신 카드는 아이디어 후보 초안을 달지 않는다 (참고용)")
        elif out.idea_draft is None:
            res.fail("카드인데 아이디어 후보 초안이 없음")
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
    return res


def check_card_final(res: JudgeResult, out: ExploreOutput, had_proposal: bool) -> None:
    """탐색 최종 출력: 사업·아이디어 카드는 propose_idea가 (자동) 승인돼 아이디어로 등록된 뒤에만 카드다.
    제안 없이 최종 출력만 카드면 아이디어도 사전 검증도 없는 카드가 된다 (DESIGN §2 ②)."""
    if out.action == "카드" and out.card_kind != "혁신" and not had_proposal:
        res.fail("사업·아이디어 카드는 propose_idea로 제안해 승인된 뒤에 최종 출력으로 낸다")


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
    if tool == "propose_idea":
        kind = "idea"
        try:
            card = ExploreOutput.model_validate(args.get("card"))
        except ValidationError as e:
            return kind, _invalid("카드", e)
        res = judge_explore(conn, card, company_id, exclude_run_id=run_id)
        if card.action != "카드":   # 침묵·보류를 제안 도구로 내면 카드로 기록되던 문제 (2026-12-12)
            res.fail(f"propose_idea는 카드일 때만 부른다 ({card.action}이면 최종 출력으로 낸다)")
        return kind, res
    if tool == "propose_memo_update":
        kind = "memo_patch"
        try:
            change = WatchOutput.model_validate(args.get("change"))
        except ValidationError as e:
            return kind, _invalid("변경점", e)
        res = judge_watch(conn, change, company_id, idea_id)
        if change.action != "제안":   # 침묵을 제안 도구로 내면 빈 변경이 메모에 붙고 실행이 메모 갱신으로 기록됐다 (2026-12-12 재생)
            res.fail("propose_memo_update는 제안일 때만 부른다 (침묵이면 도구 없이 최종 출력으로 낸다)")
        if args.get("idea_id") != idea_id:
            res.fail(f"이 감시의 아이디어는 idea_id={idea_id}다")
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


# ── 검증 ──

def judge_validate(conn: psycopg.Connection, out: ValidateOutput, run_id: int | None) -> JudgeResult:
    res = JudgeResult()
    ids = [h.id for h in out.hypotheses]
    if len(set(ids)) != len(ids):
        res.fail("가설 id가 겹침")
    for h in out.hypotheses:
        if h.status != "모름" and not h.evidence:
            res.fail(f"{h.id}: {h.status}인데 근거가 없음")
        for n, ev in enumerate(h.evidence, 1):
            check_evidence(conn, res, f"{h.id} 근거 {n}", ev.kind, ev.ref_id, ev.quote, run_id)

    comp = _exists(conn, "companies", [e.company_id for e in out.existing])
    for n, ex in enumerate(out.existing, 1):
        where = f"이미 있나 {n}"
        if ex.company_id not in comp:
            res.fail(f"{where}: company_id {ex.company_id} 없음")
            continue
        text = item_text(conn, ex.item_id)
        if text is None:
            res.fail(f"{where}: item_id {ex.item_id} 없음")
        elif not _item_mentions_company(conn, ex.item_id, ex.company_id):
            res.fail(f"{where}: 기사 {ex.item_id}가 회사 {ex.company_id}의 기사가 아님")
        elif not quote_in(ex.evidence_quote, text):
            res.fail(f"{where}: 인용이 기사 {ex.item_id} 원문에 없음")

    if not out.next_experiments:
        res.fail("다음 실험이 없음")
    elif len(out.next_experiments) != 3:
        res.warnings.append(f"다음 실험이 {len(out.next_experiments)}개 (3개 권장)")
    for e in out.next_experiments:
        if e.target_hypothesis not in ids:
            res.fail(f"다음 실험이 없는 가설 {e.target_hypothesis}을 겨냥함")
    check_verdict(res, out, ids)
    return res


def check_verdict(res: JudgeResult, out: ValidateOutput, ids: list[str]) -> None:
    """판정이 가설 상태와 기계적으로 모순되지 않는가 (DESIGN §2 ③ 판정 기준). 판정 자체는 에이전트가 정한다."""
    refuted = [h.id for h in out.hypotheses if h.status == "반박"]
    if out.verdict == "해볼 만함" and refuted:
        res.fail(f"반박된 가설({', '.join(refuted)})이 있는데 해볼 만함")
    elif out.verdict == "접기 권장" and not refuted:
        res.fail("반박된 가설이 없는데 접기 권장")
    elif out.verdict == "조건부":
        if not out.condition.strip():
            res.fail("조건부인데 조건이 비어 있음")
        elif not set(re.findall(r"H\d+", out.condition)) & set(ids):
            res.fail("조건부의 조건에 메모의 가설 번호(H1 등)가 없음")


def check_brief(b: BuildBrief, ids: list[str]) -> JudgeResult:
    """Claude 작업 지시서 (DESIGN §2 ③, brief.py). 무엇·범위·단계가 있고, 단계가 가리키는 가설이 메모에 있다."""
    res = JudgeResult()
    if not b.product.strip():
        res.fail("작업 지시서에 무엇을 누구에게(product)가 없음")
    if not b.steps:
        res.fail("작업 지시서에 단계가 없음")
    if not b.scope_in:
        res.fail("작업 지시서에 첫 버전 범위(scope_in)가 없음")
    for n, st in enumerate(b.steps, 1):
        bad = [h for h in st.checks if h not in ids]
        if bad:
            res.fail(f"지시서 단계 {n}이 메모에 없는 가설 {', '.join(bad)}을 가리킴")
    return res


# ── 감시 ──

def judge_watch(conn: psycopg.Connection, out: WatchOutput, company_id: int, idea_id: int) -> JudgeResult:
    res = JudgeResult()
    if out.action == "침묵":
        return res
    m = out.match
    if m is None:
        res.fail("제안인데 겹침 근거(match)가 없음")
        return res
    if (m.company_id, m.idea_id) != (company_id, idea_id):
        res.fail("겹침 근거가 이벤트의 회사·아이디어와 다름")
    if not _exists(conn, "ideas", [idea_id]):
        res.fail(f"아이디어 {idea_id} 없음")
    text = item_text(conn, m.item_id)
    if text is None:
        res.fail(f"item_id {m.item_id} 없음")
    elif not _item_mentions_company(conn, m.item_id, company_id):
        res.fail(f"기사 {m.item_id}가 이 회사 기사가 아님")
    elif not quote_in(m.evidence_quote, text):
        res.fail(f"인용이 기사 {m.item_id} 원문에 없음")
    if not out.affected:
        res.fail("제안인데 영향받는 가설이 없음")
    memo = conn.execute("SELECT data->'memo' FROM ideas WHERE id = %s", (idea_id,)).fetchone()
    hyp_ids = {h.get("id") for h in ((memo[0] or {}).get("hypotheses") or [])} if memo else set()
    for a in out.affected:
        if hyp_ids and a.hypothesis_id not in hyp_ids:
            res.fail(f"메모에 없는 가설 {a.hypothesis_id}")
    if not out.memo_patch:
        res.fail("제안인데 메모 변경점이 없음")
    rejected = conn.execute(
        """
        SELECT 1 FROM agent_actions a JOIN agent_runs r ON r.id = a.run_id JOIN events e ON e.id = r.event_id
        WHERE a.kind = 'memo_patch' AND a.status = 'rejected' AND e.company_id = %s AND e.idea_id = %s
        """,
        (company_id, idea_id),
    ).fetchone()
    if rejected:
        res.fail("같은 회사×아이디어 제안을 이미 거절함")
    return res


# ── 아이디어 분석 (DESIGN §2 ②-1) ──

ANALYSIS_FIELDS = ("similar", "strengths", "recommend")
CITE = re.compile(r"\[C(\d+)\]")


def check_analysis(out: dict, known_ids: set[int]) -> tuple[dict, JudgeResult]:
    """분석 줄글의 회사 인용 [C숫자]가 입력으로 준 회사 목록에 있는지 본다.
    없는 id는 글에서 지우고 경고로 남긴다 (글은 살린다). 단락이 비면 실패."""
    res = JudgeResult()
    clean: dict = {}
    for f in ANALYSIS_FIELDS:
        text = (out.get(f) or "").strip()
        if not text:
            res.fail(f"{f} 단락이 비어 있음")
        unknown = sorted({int(n) for n in CITE.findall(text)} - known_ids)
        if unknown:
            res.warnings.append(f"{f}: 장부 목록에 없는 회사 id {unknown}를 지움")
            text = CITE.sub(lambda m: m.group(0) if int(m.group(1)) in known_ids else "", text)
        clean[f] = text
    return clean, res


# ══════════════════════════════════════════════════════════════════════════════
# 판정 규칙: A단계 추출 → kept / discarded(사유) / kr_index (DESIGN §4 판정 규칙 1–8)
# 배치 파이프라인(src/idea_radar/pipeline)이 쓴다. Go 레이더 internal/judge를 옮겼다.
# 위에서부터 처음 걸리는 규칙 하나만 적용한다. 기준 값은 config/exclude.yaml (대기업 사전·단계 기준·잡음 제목).
# ══════════════════════════════════════════════════════════════════════════════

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
                        max_amount_usd=float(raw.get("max_amount_usd") or 0), noise_titles=noise)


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
    # 4c. 후기 단계 (시리즈 B보다 뒤, 금액 상한 초과, 인수)
    rnd = m.get("round")
    if rnd == "acquisition" or (rules.max_round_rank and ROUND_RANK.get(rnd or "", 0) > rules.max_round_rank):
        return DISCARDED, "too_late_stage"
    usd = m.get("amount_usd")
    if usd is not None and rules.max_amount_usd and float(usd) > rules.max_amount_usd:
        return DISCARDED, "too_late_stage"
    if signal == "funding_news":
        # 5. 투자 사건이 아니다
        if not is_funding_event:
            return DISCARDED, "not_funding_event"
        # 6. 라운드·금액·투자사가 모두 없다
        if _blank(rnd) and m.get("amount") is None and not any(not _blank(i) for i in m.get("investors") or []):
            return DISCARDED, "no_funding_detail"
    elif signal in ("pitch_winner", "hackathon_winner"):
        # 7. 실제로 수상하지 않았다
        if m.get("is_winner") is not True:
            return DISCARDED, "not_winner"
    # 8. 그 밖
    return KEPT, None


# ══════════════════════════════════════════════════════════════════════════════
# 수집 단계 규칙: LLM 전 사전 차단(판정 규칙 0·0b)과 해커톤 규모 기준 (DESIGN §4).
# 수집(src/idea_radar/collect)이 쓴다. Go 레이더 internal/prefilter·exclude NoiseTitle·crawl PassesSize를 옮겼다.
# 기준 값: config/patterns.yaml(규칙 0), config/exclude.yaml noise_titles(규칙 0b), settings.yaml hackathon.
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


def hackathon_passes_size(registrants: int, prize_usd: float, prize_known: bool, rule: dict) -> bool:
    """해커톤 규모 기준 (settings.yaml hackathon). require_prize면 상금이 알려져 있고 min_prize_usd 이상이어야 한다.
    아니면 등록자 수나 상금 중 하나만 넘으면 된다."""
    min_prize = float(rule.get("min_prize_usd") or 0)
    min_reg = int(rule.get("min_registrants") or 0)
    if rule.get("require_prize"):
        return prize_known and prize_usd >= min_prize
    return (min_reg > 0 and registrants >= min_reg) or (min_prize > 0 and prize_usd >= min_prize)
