"""서버 검증 (DESIGN §6 "서버 검증"). 판정·검증 규칙은 여기에만 둔다.

LLM은 제안만 한다. 화면에 띄울지는 여기서 정한다.
- 인용이 그 기사·특허·논문의 저장된 원문에 그대로 있는가 (공백·따옴표 차이는 무시, 말줄임표로 나눈 조각은 순서대로).
- 웹 근거는 저장한 검색 결과에 있는가만 보고, "웹 근거"로 센다.
- id가 실제로 있는가.
- 같은 회사의 카드가 이미 있는가 (있으면 새 카드가 아니라 갱신), 넘긴 카드·거절한 제안에 해당하는가.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

import psycopg

from .schemas import ExploreOutput, ValidateOutput, WatchOutput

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
    assert table in {"companies", "items", "ideas"}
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
        if out.idea_draft is None:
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
    if out.verdict == "조건부" and not out.condition.strip():
        res.fail("조건부인데 조건이 비어 있음")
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
