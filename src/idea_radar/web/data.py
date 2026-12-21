"""화면용 읽기 쿼리. 전부 읽기 전용이고, 결과는 템플릿에 바로 넘기는 dict·list다.

DB에서 온 글(기사·에이전트 출력)은 템플릿이 이스케이프한다. 여기서는 모양만 맞춘다.
"""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.rows import dict_row

from .. import countries, fmt, judge, ledger, schemas

ACTION_LABEL = {
    "card": "카드", "silent": "침묵", "held": "보류", "proposal": "제안", "memo": "메모",
    "memo_patch": "메모 변경", "judge_failed": "검증 실패", "error": "오류", None: "진행 중",
}
TASK_LABEL = {"explore": "탐색", "validate": "기술 조사", "techcheck": "회사 기술 조사",
              "watch": "감시"}   # watch는 2026-12-13 전 감시 에이전트 실행
ACTION_KIND_LABEL = {"card": "카드", "idea": "카드·아이디어 후보 (예전)", "memo": "기술 메모", "techcheck": "회사 기술 조사",
                     "memo_patch": "메모 변경", "memory": "취향 메모"}
STATUS_LABEL = {"proposed": "승인 대기", "approved": "승인함", "edited": "고쳐서 승인함", "rejected": "거절함",
                "done": "반영됨"}
# 내 아이디어 등록·고치기 칸 (사용자가 쓴다). 카드에서 초안을 복사하지 않는다 (2026-12-13 저녁)
IDEA_FIELDS = [("title", "제목"), ("problem", "문제"), ("customer", "고객"), ("approach", "방식"),
               ("why_now", "왜 지금"), ("korea_diff", "한국에서의 차별점")]
# 카드 확정 제안 (agent_actions.kind). card = propose_card (0008), idea = 예전 propose_idea (카드 + 아이디어 후보)
CARD_ACTION_KINDS = ("card", "idea")
QUIET_ACTIONS = ("silent", "held", "judge_failed", "error")   # 카드가 안 된 실행 결과
# 결론 → CSS 이름. 기간 등급(2026-12-13 오후, 건너뛰면 "건너뜀 · 등급"), 등급 없는 예전 기술 메모, 예전 시장 판정(기록에만 남음)
GRADE_CLASS = {"2주 이내": "go", "1개월": "go", "3개월": "cond", "6개월 이상": "stop", "혼자서는 어려움": "stop"}
VERDICT_CLASS = {**GRADE_CLASS, **{judge.SKIP_PREFIX + g: k for g, k in GRADE_CLASS.items()},
                 "3개월 가능": "go", "3개월 어려움": "stop", "건너뜀": "none",
                 "해볼 만함": "go", "조건부": "cond", "접기 권장": "stop",
                 # 회사 기술 조사 판정 (DESIGN §2 ③-1, 2026-12-13). 건너뜀은 위와 같은 none
                 "가능": "go", "과장 가능성": "cond", "판단 불가": "none"}
# 판단 불가의 종류 (회사 기술 조사, 2026-12-14) → 배지 설명
UNDECIDED_TITLE = {"주장 모호": "기사에 견줄 성능 수치·방식이 없다", "근거 부족": "주장은 있는데 지금 수준의 근거를 찾지 못했다"}
# 내 아이디어 목록의 묶음 (기간 등급 순, 그다음 등급 없는 예전 메모·조사 전, 보관한 것은 맨 아래)
IDEA_GROUPS = (*judge.GRADES, "예전 메모 (등급 없음)", "조사 전", "보관")


def _cur(conn: psycopg.Connection):
    return conn.cursor(row_factory=dict_row)


def _decided_card(action: dict) -> dict | None:
    """승인 대기 1건의 카드 (고쳐서 승인했으면 고친 것)."""
    data = action["data"] or {}
    dec = data.get("decision") or {}
    if dec.get("type") == "edit":
        return ((dec.get("edited_action") or {}).get("args") or {}).get("card")
    return (data.get("args") or {}).get("card")


# ── 공통 조회 ──

def items_by_id(conn: psycopg.Connection, ids) -> dict[int, dict]:
    ids = sorted({int(i) for i in ids if str(i).isdigit()})
    if not ids:
        return {}
    rows = _cur(conn).execute(
        "SELECT id, source_id, url, title, published_at, data->>'lang' AS lang FROM items WHERE id = ANY(%s)",
        (ids,)).fetchall()
    return {r["id"]: {**r, "url": ledger._url(r["url"])} for r in rows}


def companies_by_id(conn: psycopg.Connection, ids) -> dict[int, dict]:
    ids = sorted({int(i) for i in ids if i is not None})
    if not ids:
        return {}
    rows = _cur(conn).execute(
        """
        SELECT c.id, c.display_name, c.country, c.rec, c.kr_similar, c.first_seen_at,
               c.data->>'rec_reason' AS rec_reason, c.data->>'kr_reason' AS kr_reason,
               c.data->'profile'->'product'->>'text' AS product, c.data->'signals' AS signals,
               c.data->'profile'->'business'->>'text' AS business, c.data->>'homepage_url' AS homepage,
               c.data->'kr_matches' AS kr_matches, m.data AS m
        FROM companies c
        LEFT JOIN LATERAL (
            SELECT data FROM mentions WHERE company_id = c.id AND decision = 'kept' ORDER BY id DESC LIMIT 1
        ) m ON true
        WHERE c.id = ANY(%s)
        """, (ids,)).fetchall()
    out = {}
    for r in rows:
        m = r.pop("m") or {}
        out[r["id"]] = {
            **r,
            "one_liner": m.get("one_liner_ko"), "category": m.get("category"), "round": fmt.round_ko(m.get("round")) or None,
            "amount_usd": m.get("amount_usd"), "award": m.get("award_prize"),
            "customer": m.get("target_customer_ko"), "investors": m.get("investors") or [],
            "signals": r["signals"] or [], "kr_matches": r["kr_matches"] or [],
        }
    return out


def ideas_by_id(conn: psycopg.Connection, ids) -> dict[int, dict]:
    ids = sorted({int(i) for i in ids if i is not None})
    if not ids:
        return {}
    rows = _cur(conn).execute("SELECT id, active, data->>'title' AS title FROM ideas WHERE id = ANY(%s)",
                              (ids,)).fetchall()
    return {r["id"]: r for r in rows}


def web_titles(conn: psycopg.Connection, run_ids) -> dict[str, str]:
    run_ids = [r for r in run_ids if r is not None]
    if not run_ids:
        return {}
    rows = conn.execute("SELECT DISTINCT ON (url) url, data->>'title' FROM web_evidence WHERE run_id = ANY(%s)",
                        (list(run_ids),)).fetchall()
    return {u: t for u, t in rows if t}


# 폐지한 에이전트 아이디어 (DESIGN §2 ②, 2026-12-13 저녁: data.retired). 목록·연결·숫자 어디에도 쓰지 않는다
NOT_RETIRED = "NOT (i.data ? 'retired')"
# 내 아이디어 목록에 나오는 아이디어: 폐지한 것과 예전 카드 후보(승인 전·거절, active=false + candidate)는 뺀다.
# 사이드바 숫자도 같은 조건으로 센다.
LISTED_IDEA = f"{NOT_RETIRED} AND (i.active OR NOT coalesce((i.data->>'candidate')::boolean, false))"


def nav_counts(conn: psycopg.Connection) -> dict:
    """사이드바 배지: 승인 대기 전체, 그중 카드 제안, 내 아이디어 목록의 줄 수, 북마크한 카드 수."""
    pending, cards = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE kind IN ('card', 'idea')) FROM agent_actions WHERE status = 'proposed'"
    ).fetchone()
    ideas = conn.execute(f"SELECT count(*) FROM ideas i WHERE {LISTED_IDEA}").fetchone()[0]
    # 북마크 메뉴 배지: 카드가 된 탐색 실행 중 북마크한 것 (넘긴 카드 포함)
    bookmarks = conn.execute(
        """SELECT count(DISTINCT d.target_id) FROM decisions d JOIN agent_runs r ON r.id = d.target_id
           JOIN events e ON e.id = r.event_id
           WHERE d.target = 'card' AND d.kind = 'bookmark' AND e.kind = 'explore' AND r.action IN ('card', 'proposal')"""
    ).fetchone()[0]
    return {"pending": pending, "cards": cards, "ideas": ideas, "bookmarks": bookmarks}


# ── 회사 기술 조사 (DESIGN §2 ③-1, 2026-12-13) ──

def techcheck_evidence(tc: dict | None) -> list[dict]:
    """회사 기술 조사 결과의 근거 전부 (주장 인용 + 기술 요소 근거)."""
    tc = tc or {}
    return list(tc.get("claim_evidence") or []) + [e for t in tc.get("elements") or [] for e in t.get("evidence") or []]


def techcheck_item_ids(tc: dict | None) -> list[int]:
    return [int(e["ref_id"]) for e in techcheck_evidence(tc)
            if e.get("kind") == "ledger" and str(e.get("ref_id")).isdigit()]


def techchecks(conn: psycopg.Connection, company_ids) -> dict[int, dict]:
    """회사별 회사 기술 조사: 저장된 결과(companies.data.techcheck)와 마지막 이벤트 상태·실행.
    결과가 없고 이벤트도 없으면 빠진다 (화면에 아무것도 그리지 않는다)."""
    ids = sorted({int(i) for i in company_ids if i is not None})
    if not ids:
        return {}
    out: dict[int, dict] = {}
    for r in _cur(conn).execute(
            """SELECT c.id, c.data->'techcheck' AS result, e.status AS state, e.cancelled, r.id AS run_id,
                      r.action AS run_action
               FROM companies c
               LEFT JOIN LATERAL (SELECT id, status, data->>'cancelled' AS cancelled FROM events
                                  WHERE kind = 'techcheck' AND company_id = c.id
                                  ORDER BY id DESC LIMIT 1) e ON true
               LEFT JOIN LATERAL (SELECT id, action FROM agent_runs WHERE event_id = e.id
                                  ORDER BY id DESC LIMIT 1) r ON true
               WHERE c.id = ANY(%s) AND (c.data ? 'techcheck' OR e.id IS NOT NULL)""", (ids,)):
        res = r["result"]
        und = (res or {}).get("undecided")   # 판단 불가의 종류 (2026-12-14, 그 전 결과에는 없다)
        out[r["id"]] = {**r, "verdict": judge.techcheck_verdict(res),
                        "undecided": und if und in schemas.TECH_UNDECIDED else None,
                        "run_id": (res or {}).get("run_id") or r["run_id"]}
    return out


def techcheck_lookups(conn: psycopg.Connection, tcs) -> dict:
    """회사 기술 조사를 그릴 때 필요한 기사(장부 근거)와 웹 근거 제목."""
    tcs = [t for t in tcs if t]
    return {"items": items_by_id(conn, [i for t in tcs for i in techcheck_item_ids(t.get("result"))]),
            "web_titles": web_titles(conn, [t["run_id"] for t in tcs if t.get("run_id")])}


# ── 카드 ──

def explore_cards(conn: psycopg.Connection) -> dict:
    runs = _cur(conn).execute(
        """
        SELECT r.id, r.event_id, r.action, r.verdict, r.trace_id, r.cost_usd, r.started_at, r.ended_at,
               jsonb_build_object('output', r.data->'output', 'judge', r.data->'judge', 'error', r.data->'error',
                                  'forced_from', r.data->'forced_from') AS data,
               e.company_id
        FROM agent_runs r JOIN events e ON e.id = r.event_id
        WHERE e.kind = 'explore' ORDER BY r.started_at DESC
        """).fetchall()
    run_ids = [r["id"] for r in runs]
    actions: dict[int, list[dict]] = {}
    for a in _cur(conn).execute(
            "SELECT id, run_id, kind, status, decided_at, data FROM agent_actions "
            "WHERE run_id = ANY(%s) AND kind IN ('card', 'idea') ORDER BY id", (run_ids,)).fetchall():
        actions.setdefault(a["run_id"], []).append(a)
    reactions: dict[int, set[str]] = {}
    for tid, kind in conn.execute("SELECT target_id, kind FROM decisions WHERE target = 'card'"):
        reactions.setdefault(tid, set()).add(kind)
    # 카드에서 옮긴 내 아이디어 ([내 아이디어로]). 폐지한 에이전트 아이디어는 연결로 치지 않는다
    registered = {int(rid): iid for iid, rid in conn.execute(
        f"SELECT id, data->>'from_run_id' FROM ideas i WHERE data ? 'from_run_id' AND {NOT_RETIRED}")
        if str(rid).isdigit()}

    cards, quiet, skipped, running = [], [], [], 0
    for r in runs:
        data = r["data"] or {}
        output = data.get("output") or {}
        acts = actions.get(r["id"], [])
        human = [a for a in acts if not (a["data"] or {}).get("auto_decision")]
        auto_rejected = [a for a in acts if ((a["data"] or {}).get("auto_decision") or {}).get("type") == "reject"]
        last = human[-1] if human else None
        card = output if output.get("action") == "카드" else (_decided_card(last) if last else None)
        judge = (last["data"].get("judge") if last else None) or data.get("judge") or {}
        item = {
            "run_id": r["id"], "event_id": r["event_id"], "action": r["action"], "started_at": r["started_at"],
            "ended_at": r["ended_at"],
            "cost": float(r["cost_usd"] or 0), "trace_id": r["trace_id"], "company_id": r["company_id"],
            "card": card, "output": output, "judge": judge,
            "pending": last if last and last["status"] == "proposed" else None,
            "decision": last if last and last["status"] != "proposed" else None,
            "auto_rejected": auto_rejected,
            "idea_id": registered.get(r["id"]),
            "reactions": reactions.get(r["id"], set()),
            "update_of": judge.get("update_of") or (data.get("judge") or {}).get("update_of"),
            "error": data.get("error"),
            "forced_from": data.get("forced_from"),
        }
        if card and r["action"] in ("card", "proposal"):
            (skipped if item["reactions"] & {"skip", "known"} else cards).append(item)
        elif r["action"] is None and not card:
            running += 1
        else:
            quiet.append(item)

    # 갱신 카드: 이전 카드에 "갱신됨" 표시
    updated_by = {c["update_of"]: c["run_id"] for c in cards + skipped if c["update_of"]}
    # 카드로 강제: 원래 실행에 가장 최근 강제 실행을 붙인다 (runs는 최근 순)
    forced_by: dict[int, int] = {}
    for c in cards + skipped + quiet:
        if c["forced_from"]:
            forced_by.setdefault(c["forced_from"], c["run_id"])
    for c in cards + skipped + quiet:
        c["updated_by"] = updated_by.get(c["run_id"])
        c["forced_by"] = forced_by.get(c["run_id"])

    pre = pre_validation(conn, [c["idea_id"] for c in cards + skipped if c["idea_id"]])
    tcs = techchecks(conn, [c["company_id"] for c in cards + skipped])
    for c in cards + skipped:
        c["pre"] = pre.get(c["idea_id"])
        c["tc"] = tcs.get(c["company_id"])
    return {"cards": cards, "quiet": quiet, "skipped": skipped, "running": running}


def card_prefill(conn: psycopg.Connection, run_id: int) -> dict | None:
    """카드 → [내 아이디어로] (DESIGN §7 카드함, 2026-12-13 저녁 바꿈): 빈 [직접 등록] 칸을 열고 출처 카드만 잇는다.
    카드 내용(예전 초안·인사이트)을 칸에 복사하지 않는다 (사용자가 직접 쓴다). 돌려주는 것은 출처 카드 정보뿐이다.
    카드가 아니거나 이미 내 아이디어가 이어져 있으면 None (폐지한 에이전트 아이디어는 연결로 치지 않는다)."""
    r = _cur(conn).execute(
        """SELECT r.id, r.action, r.data->'output' AS output, e.company_id FROM agent_runs r
           JOIN events e ON e.id = r.event_id WHERE r.id = %s AND e.kind = 'explore'""", (run_id,)).fetchone()
    if not r:
        return None
    card = r["output"] if (r["output"] or {}).get("action") == "카드" else None
    if card is None:
        last = _cur(conn).execute(
            "SELECT data FROM agent_actions WHERE run_id = %s AND kind IN ('card', 'idea') "
            "AND data->'auto_decision' IS NULL ORDER BY id DESC LIMIT 1", (run_id,)).fetchone()
        card = _decided_card(last) if last else None
    if not card:
        return None
    if conn.execute(f"SELECT 1 FROM ideas i WHERE data->>'from_run_id' = %s AND {NOT_RETIRED}",
                    (str(run_id),)).fetchone():
        return None
    co = companies_by_id(conn, [r["company_id"]]).get(r["company_id"]) or {}
    name = co.get("display_name") or f"회사 {r['company_id']}"
    return {"run_id": run_id, "card_kind": card.get("card_kind"), "company": name}


def card_korea(card: dict | None, co: dict | None = None) -> dict:
    """카드의 한국 비교 두 칸 (DESIGN §2 ① "한국 비교", §7). 새 카드와 예전 카드를 같은 모양으로 맞춘다.
    - 새 카드 (2026-12-13 저녁부터): novelty.kr_similar(이름·무엇이 비슷한지·한국 기사 인용), kr_diff, note(검색 기록).
    - 예전 카드: novelty.kr_exists 라벨 + note, 한국에서의 차별점은 예전 초안의 idea_draft.korea_diff. 다시 돌리지 않는다.
    B단계 kr_matches(회사 단위, 참고)는 co에서 따로 붙인다.
    {legacy, similar, diff, note, label, b_matches}. label은 필터·배지용: 새 카드는 서버가 만든다 (있으면 비슷함, 없으면 찾지 못함)."""
    card = card or {}
    nv = card.get("novelty") or {}
    legacy = "kr_similar" not in nv
    similar = [] if legacy else [k for k in nv.get("kr_similar") or [] if isinstance(k, dict)]
    if legacy:
        diff = (card.get("idea_draft") or {}).get("korea_diff") or ""
        label = nv.get("kr_exists") or "모름"
    else:
        diff = nv.get("kr_diff") or ""
        label = "비슷함" if similar else judge.KR_NOT_FOUND
    return {"legacy": legacy, "similar": similar, "diff": diff, "note": nv.get("note") or "", "label": label,
            "b_matches": ((co or {}).get("kr_matches") or [])}


def card_lookups(conn: psycopg.Connection, shown: list[dict]) -> dict:
    """화면에 그리는 카드·실행(한 쪽 분량 + 고른 것)에 필요한 회사·기사·아이디어만 읽는다."""
    cids, item_ids, idea_ids = set(), set(), set()
    for c in shown:
        src = c["card"] or c["output"] or {}
        cids.add(c["company_id"])
        cids |= set((src.get("novelty") or {}).get("similar_in_ledger") or [])
        item_ids |= {i.get("item_id") for i in src.get("insights") or []}
        item_ids |= {k.get("item_id") for k in (src.get("novelty") or {}).get("kr_similar") or [] if isinstance(k, dict)}
        idea_ids |= set(src.get("related_ideas") or [])
        if c.get("tc"):   # 회사 기술 조사의 장부 근거 (2026-12-13)
            item_ids |= set(techcheck_item_ids(c["tc"].get("result")))
    tc_runs = [c["tc"]["run_id"] for c in shown if c.get("tc") and c["tc"].get("run_id")]
    return {"companies": companies_by_id(conn, cids), "items": items_by_id(conn, item_ids),
            "ideas": ideas_by_id(conn, idea_ids), "web_titles": web_titles(conn, tc_runs)}


def search_words(q: str) -> list[str]:
    return [w for w in (q or "").lower().split() if w][:8]


def card_matches(c: dict, companies: dict, words: list[str]) -> bool:
    """서버 검색: 화면의 줄 검색과 같은 글 (회사·한 줄 아이템·나라·카테고리·한국에서 비슷한 곳 이름·사유)."""
    co = companies.get(c["company_id"]) or {}
    kr = card_korea(c["card"] or c["output"])
    text = " ".join(str(x or "") for x in (co.get("display_name"), co.get("one_liner"), co.get("country"),
                                           co.get("category"), " ".join(k.get("name") or "" for k in kr["similar"]),
                                           (c["output"] or {}).get("reason"), c.get("error"))).lower()
    return all(w in text for w in words)


CARD_STATUS = {"pending": "승인 대기", "approved": "승인함", "rejected": "거절함", "all": "전체"}
KR_VALUES = ("없음", "비슷함", "있음", "모름", "찾지 못함")   # 찾지 못함: 새 카드에서 한국 비슷한 곳이 빈 것 (2026-12-13 저녁)
INSIGHT_KINDS = ("옮기기", "좁히기", "빌려오기", "관점")
CARD_TYPES = ("사업", "아이디어", "혁신")   # 탐색 카드 종류 (DESIGN §2 ①, 2026-12-12)


def card_status(c: dict) -> str:
    """카드 한 장의 상태: pending(승인 대기) · approved(승인·고쳐서 승인) · rejected(거절) · none(결정할 제안 없음)."""
    if c.get("pending"):
        return "pending"
    dec = c.get("decision")
    if dec:
        return "rejected" if dec["status"] == "rejected" else "approved"
    return "none"


def card_kinds(c: dict) -> list[str]:
    return [i.get("kind") for i in (c.get("card") or {}).get("insights") or [] if i.get("kind")]


def card_type(c: dict) -> str:
    """카드 종류 (사업·아이디어·혁신). 2026-12-12 전 카드는 종류가 없다."""
    return (c.get("card") or c.get("output") or {}).get("card_kind") or ""


def card_kr(c: dict) -> str:
    """한국 유무 필터 라벨. 새 카드는 서버가 만든다 (card_korea), 예전 카드는 저장된 kr_exists."""
    return card_korea(c.get("card"))["label"]


def filter_cards(cards: list[dict], status: str = "all", kind: str = "", kr: str = "",
                 ctype: str = "") -> list[dict]:
    """카드함 탭·필터 (화면 전용, 읽기만)."""
    out = []
    for c in cards:
        st = card_status(c)
        if status in ("pending", "approved", "rejected") and st != status:
            continue
        if kind and not any(k.startswith(kind) for k in card_kinds(c)):
            continue
        if kr and card_kr(c) != kr:
            continue
        if ctype and card_type(c) != ctype:
            continue
        out.append(c)
    return out


def bookmarked_cards(d: dict) -> list[dict]:
    """북마크한 카드 (넘기기·이미 앎으로 치운 카드 포함), 최근 순."""
    marked = [c for c in d["cards"] + d["skipped"] if "bookmark" in c["reactions"]]
    return sorted(marked, key=lambda c: c["started_at"], reverse=True)


def pre_validation(conn: psycopg.Connection, idea_ids: list[int]) -> dict[int, dict]:
    """카드에서 옮긴 내 아이디어의 기술 조사 상태: 저장된 메모 → 승인 대기 메모 → 조사 이벤트 상태 순으로 본다.
    (이름은 예전 "미리 조사" 그대로. 2026-12-13 저녁부터 카드 후보는 없고 사용자가 [내 아이디어로]로 등록한 것만 이어진다)"""
    if not idea_ids:
        return {}
    out: dict[int, dict] = {}
    for r in _cur(conn).execute("SELECT id, active, data FROM ideas WHERE id = ANY(%s)", (idea_ids,)):
        d = r["data"] or {}
        out[r["id"]] = {"idea_id": r["id"], "active": r["active"], "memo": d.get("memo"), "memo_pending": False,
                        "state": None}
    for r in _cur(conn).execute(
            """SELECT e.idea_id, a.data->'args'->'memo' AS memo FROM agent_actions a
               JOIN agent_runs r ON r.id = a.run_id JOIN events e ON e.id = r.event_id
               WHERE e.idea_id = ANY(%s) AND a.kind = 'memo' AND a.status = 'proposed' ORDER BY a.id""",
            (idea_ids,)):
        if not out[r["idea_id"]]["memo"]:
            out[r["idea_id"]].update(memo=r["memo"], memo_pending=True)
    for r in _cur(conn).execute(
            """SELECT DISTINCT ON (idea_id) idea_id, status FROM events
               WHERE kind = 'validate' AND idea_id = ANY(%s) ORDER BY idea_id, id DESC""", (idea_ids,)):
        out[r["idea_id"]]["state"] = r["status"]
    for v in out.values():
        v["verdict"] = judge.memo_verdict(v["memo"])
    return out


# ── 내 아이디어 ──

def ideas_list(conn: psycopg.Connection) -> list[dict]:
    rows = _cur(conn).execute(
        """
        SELECT i.id, i.source, i.active, i.data, i.created_at, i.updated_at,
               (SELECT count(*) FROM agent_actions a JOIN agent_runs r ON r.id = a.run_id
                  JOIN events e ON e.id = r.event_id
                WHERE e.idea_id = i.id AND a.status = 'proposed') AS pending,
               (SELECT e.status FROM events e WHERE e.idea_id = i.id AND e.kind = 'validate'
                ORDER BY e.id DESC LIMIT 1) AS validate_status
        FROM ideas i WHERE {LISTED_IDEA} ORDER BY i.active DESC, i.updated_at DESC
        """.replace("{LISTED_IDEA}", LISTED_IDEA)).fetchall()
    for r in rows:
        d = r["data"] or {}
        r["title"] = d.get("title") or f"아이디어 {r['id']}"
        r["problem"] = d.get("problem")
        r["verdict"] = judge.memo_verdict(d.get("memo"))
        r["grade"] = judge.memo_grade(d.get("memo"))
        r["group"] = ("보관" if not r["active"] else r["grade"] or
                      ("예전 메모 (등급 없음)" if r["verdict"] else "조사 전"))
        r["refs"] = len(d.get("refs") or [])
    # 기간 등급별로 묶는다 (2026-12-13). 묶음 안에서는 SQL 순서(최근에 바뀐 순)를 그대로 둔다
    rows.sort(key=lambda r: IDEA_GROUPS.index(r["group"]))
    sizes = {g: sum(r["group"] == g for r in rows) for g in IDEA_GROUPS}
    for r in rows:
        r["group_n"] = sizes[r["group"]]
    return rows


def validate_runs(conn: psycopg.Connection, idea_id: int) -> list[dict]:
    return _cur(conn).execute(
        """
        SELECT r.id, r.action, r.verdict, r.trace_id, r.cost_usd, r.started_at, r.ended_at, r.data,
               e.kind AS task, e.status AS event_status
        FROM agent_runs r JOIN events e ON e.id = r.event_id
        WHERE e.idea_id = %s AND e.kind IN ('validate', 'watch') ORDER BY r.started_at DESC
        """, (idea_id,)).fetchall()


def idea_detail(conn: psycopg.Connection, idea_id: int) -> dict | None:
    idea = _cur(conn).execute("SELECT * FROM ideas WHERE id = %s", (idea_id,)).fetchone()
    if not idea:
        return None
    data = idea["data"] or {}
    runs = validate_runs(conn, idea_id)
    proposals = _cur(conn).execute(
        """
        SELECT a.id, a.run_id, a.kind, a.status, a.created_at, a.decided_at, a.data
        FROM agent_actions a JOIN agent_runs r ON r.id = a.run_id JOIN events e ON e.id = r.event_id
        WHERE e.idea_id = %s AND a.kind = 'memo' ORDER BY a.id DESC
        """, (idea_id,)).fetchall()
    pending = [p for p in proposals if p["status"] == "proposed"]
    events = _cur(conn).execute(
        "SELECT id, kind, status, created_at, data FROM events WHERE idea_id = %s ORDER BY id DESC",
        (idea_id,)).fetchall()

    memo = data.get("memo")
    memos = [m for m in [memo] + [(p["data"].get("args") or {}).get("memo") for p in pending
                                  if p["kind"] == "memo"] if m]
    item_ids, comp_ids = set(), set()
    for m in memos:
        evs = [e for t in m.get("core_tech") or [] for e in t.get("evidence") or []]
        evs += [e for h in m.get("hypotheses") or [] for e in h.get("evidence") or []]
        evs += (m.get("unit_cost") or {}).get("evidence") or []
        item_ids |= {int(e["ref_id"]) for e in evs if e.get("kind") == "ledger" and str(e.get("ref_id")).isdigit()}
    refs = data.get("refs") or []
    for r in refs:
        comp_ids.add(r.get("company_id"))
        item_ids.add(r.get("item_id"))

    from_card = None
    if str(data.get("from_run_id", "")).isdigit():
        from_card = _cur(conn).execute(
            "SELECT r.id AS run_id, e.company_id, c.display_name FROM agent_runs r JOIN events e ON e.id = r.event_id "
            "LEFT JOIN companies c ON c.id = e.company_id WHERE r.id = %s", (int(data["from_run_id"]),)).fetchone()
        if from_card and from_card["company_id"]:
            comp_ids.add(from_card["company_id"])

    return {
        "idea": idea, "data": data, "memo": memo, "runs": runs, "pending": pending, "refs": refs,
        "proposals": proposals, "events": events, "from_card": from_card,
        "items": items_by_id(conn, {i for i in item_ids if i is not None}),
        "companies": companies_by_id(conn, {c for c in comp_ids if c is not None}),
        "web_titles": web_titles(conn, [r["id"] for r in runs]),
    }


# ── 승인 대기 ──

def pending_actions(conn: psycopg.Connection) -> list[dict]:
    rows = _cur(conn).execute(
        """
        SELECT a.id, a.run_id, a.kind, a.status, a.thread_id, a.created_at, a.data,
               e.kind AS task, e.company_id, e.idea_id, c.display_name AS company, i.data->>'title' AS idea_title,
               r.trace_id, r.data->'trace_ids' AS trace_ids
        FROM agent_actions a JOIN agent_runs r ON r.id = a.run_id JOIN events e ON e.id = r.event_id
        LEFT JOIN companies c ON c.id = e.company_id LEFT JOIN ideas i ON i.id = e.idea_id
        WHERE a.status = 'proposed' ORDER BY a.id
        """).fetchall()
    return rows


def recent_decisions(conn: psycopg.Connection, limit: int = 20) -> list[dict]:
    """처리한 제안 (사람 결정과 서버 자동 반려). 서버를 다시 띄워도 남는 기록."""
    return _cur(conn).execute(
        """
        SELECT a.id, a.run_id, a.kind, a.status, a.created_at, a.decided_at, a.data,
               e.kind AS task, e.idea_id, c.display_name AS company, i.data->>'title' AS idea_title,
               r.action AS run_action, r.verdict AS run_verdict
        FROM agent_actions a JOIN agent_runs r ON r.id = a.run_id JOIN events e ON e.id = r.event_id
        LEFT JOIN companies c ON c.id = e.company_id LEFT JOIN ideas i ON i.id = e.idea_id
        WHERE a.status <> 'proposed' ORDER BY coalesce(a.decided_at, a.created_at) DESC, a.id DESC LIMIT %s
        """, (limit,)).fetchall()


def action_row(conn: psycopg.Connection, action_id: int) -> dict | None:
    return _cur(conn).execute(
        """SELECT a.id, a.run_id, a.kind, a.status, a.data, r.trace_id, r.data->'trace_ids' AS trace_ids
           FROM agent_actions a JOIN agent_runs r ON r.id = a.run_id WHERE a.id = %s""",
        (action_id,)).fetchone()


# ── 기록 ──

def _like(words: list[str]) -> list[str]:
    esc = [w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") for w in words]
    return [f"%{w}%" for w in esc] or ["%"]


def runs_list(conn: psycopg.Connection, task: str = "", q: str = "", offset: int = 0,
              limit: int = 40) -> list[dict]:
    """실행 목록 한 쪽 (최근 순). task·q(회사·아이디어 제목)로 거른다."""
    words = search_words(q)
    rows = _cur(conn).execute(
        """
        SELECT r.id, r.action, r.verdict, r.trace_id, r.cost_usd, r.started_at, r.ended_at,
               r.data->'judge' AS judge, r.data->>'error' AS error,
               jsonb_array_length(coalesce(r.data->'tool_calls', '[]'::jsonb)) AS n_tools,
               e.kind AS task, e.company_id, e.idea_id, c.display_name AS company, i.data->>'title' AS idea_title,
               (SELECT count(*) FROM agent_actions a WHERE a.run_id = r.id
                  AND a.data->'auto_decision'->>'type' = 'reject') AS auto_rejects
        FROM agent_runs r JOIN events e ON e.id = r.event_id
        LEFT JOIN companies c ON c.id = e.company_id LEFT JOIN ideas i ON i.id = e.idea_id
        WHERE (%s = '' OR e.kind = %s)
          AND lower(coalesce(c.display_name, '') || ' ' || coalesce(i.data->>'title', '')) LIKE ALL(%s)
        ORDER BY r.started_at DESC, r.id DESC OFFSET %s LIMIT %s
        """, (task, task, _like(words), offset, limit)).fetchall()
    return rows


def runs_count(conn: psycopg.Connection, q: str = "") -> dict:
    """작업별 실행 수 (q로 거른 뒤). 키 ''는 전체."""
    words = search_words(q)
    out = {"": 0}
    for kind, n in conn.execute(
            """SELECT e.kind, count(*) FROM agent_runs r JOIN events e ON e.id = r.event_id
               LEFT JOIN companies c ON c.id = e.company_id LEFT JOIN ideas i ON i.id = e.idea_id
               WHERE lower(coalesce(c.display_name, '') || ' ' || coalesce(i.data->>'title', '')) LIKE ALL(%s)
               GROUP BY e.kind""", (_like(words),)):
        out[kind] = n
        out[""] += n
    return out


def run_detail(conn: psycopg.Connection, run_id: int) -> dict | None:
    run = _cur(conn).execute(
        """
        SELECT r.*, e.kind AS task, e.company_id, e.idea_id, e.status AS event_status,
               c.display_name AS company, i.data->>'title' AS idea_title
        FROM agent_runs r JOIN events e ON e.id = r.event_id
        LEFT JOIN companies c ON c.id = e.company_id LEFT JOIN ideas i ON i.id = e.idea_id
        WHERE r.id = %s
        """, (run_id,)).fetchone()
    if not run:
        return None
    actions = _cur(conn).execute(
        "SELECT id, kind, status, created_at, decided_at, data FROM agent_actions WHERE run_id = %s ORDER BY id",
        (run_id,)).fetchall()
    web = _cur(conn).execute(
        "SELECT url, fetched_at, data->>'title' AS title, data->>'query' AS query FROM web_evidence "
        "WHERE run_id = %s ORDER BY id", (run_id,)).fetchall()
    out = {"run": run, "data": run["data"] or {}, "actions": actions, "web": web}
    if run["task"] == "techcheck":   # 실행 상세에 회사 기술 조사를 그린다 (2026-12-13)
        out |= {"items": items_by_id(conn, techcheck_item_ids((run["data"] or {}).get("output"))),
                "web_titles": {w["url"]: w["title"] for w in web if w["title"]}}
    return out


def coverage(conn: psycopg.Connection) -> dict:
    return ledger.get_coverage(conn)


SOURCE_HEALTH = {"ok": "ok", "not_modified": "same", "http_error": "fail", "timeout": "fail",
                 "parse_error": "fail", "robots_blocked": "blocked", "challenge": "blocked", "skipped": "off"}
SOURCE_HEALTH_LABEL = {"ok": "성공", "same": "변화 없음", "fail": "실패", "blocked": "확인 불가", "off": "꺼짐",
                       "never": "기록 없음"}


def source_health(conn: psycopg.Connection) -> list[dict]:
    """소스마다 마지막 수집 결과. 꺼진 소스는 '꺼짐'."""
    rows = _cur(conn).execute(
        """
        SELECT s.source_id, s.active, s.signal, f.outcome, f.http_status, f.n_new, f.at, f.cycle
        FROM sources s
        LEFT JOIN LATERAL (
            SELECT outcome, http_status, n_new, at, cycle FROM fetch_log
            WHERE source_id = s.source_id ORDER BY at DESC LIMIT 1
        ) f ON true
        ORDER BY s.active DESC, s.source_id
        """).fetchall()
    for r in rows:
        r["health"] = "off" if not r["active"] else SOURCE_HEALTH.get(r["outcome"], "never" if not r["outcome"] else "fail")
    return rows


def daily_spend(conn: psycopg.Connection, days: int = 7) -> list[dict]:
    """최근 며칠의 하루 사용액 (배치 + 에이전트, 한국 시간 날짜)."""
    rows = conn.execute(
        """
        WITH d AS (
            SELECT generate_series((now() AT TIME ZONE 'Asia/Seoul')::date - (%s - 1),
                                   (now() AT TIME ZONE 'Asia/Seoul')::date, interval '1 day')::date AS day
        ), c AS (
            SELECT (submitted_at AT TIME ZONE 'Asia/Seoul')::date AS day, cost_usd FROM llm_batches
            WHERE submitted_at > now() - make_interval(days => %s + 1)
            UNION ALL
            SELECT (started_at AT TIME ZONE 'Asia/Seoul')::date, cost_usd FROM agent_runs
            WHERE started_at > now() - make_interval(days => %s + 1)
        )
        SELECT d.day, coalesce(sum(c.cost_usd), 0) FROM d LEFT JOIN c ON c.day = d.day GROUP BY d.day ORDER BY d.day
        """, (days, days, days)).fetchall()
    return [{"day": d, "usd": float(v or 0)} for d, v in rows]


def jsonable(v: Any) -> Any:
    return ledger._jsonable(v)


# ── 분석 (DESIGN §7, FRONTEND §3.6) ──

ANALYSIS_SCOPES = {"all": "판정 통과 전체", "rec": "추천만"}
ANALYSIS_PERIODS = {"all": ("전체", None), "90": ("최근 90일", 90), "30": ("최근 30일", 30)}
CUSTOMER_ORDER = ["B2B", "B2C", "B2B2C", "B2G", "모름"]
TOP_COUNTRIES = 8
HEAT_STEPS = 5


def _heat(n: int, peak: int) -> int:
    """교차표 칸의 색 단계 1..HEAT_STEPS (0이면 0). 한 색상의 밝기 단계라 많을수록 진하다."""
    if n <= 0 or peak <= 0:
        return 0
    return max(1, min(HEAT_STEPS, -(-n * HEAT_STEPS // peak)))


def _cross(rows: list[dict], row_key: str, col_key: str, row_order: list[str], col_order: list[str]) -> dict:
    counts: dict[tuple[str, str], int] = {}
    for r in rows:
        k = (r[row_key], r[col_key])
        counts[k] = counts.get(k, 0) + 1
    peak = max(counts.values(), default=0)
    return {"rows": row_order, "cols": col_order, "peak": peak,
            "cells": {f"{a}|{b}": {"n": n, "heat": _heat(n, peak)} for (a, b), n in counts.items()},
            "col_totals": {c: sum(1 for r in rows if r[col_key] == c) for c in col_order}}


# ── 분석 차트 (DESIGN §7 분석, FRONTEND §3.6) ──

RECENT_DAYS = 14          # 뜨는 주제: 최근 이만큼 vs 그 전
MOMENTUM_ROWS = 12
STAGE_ORDER = (("pre-seed", fmt.ROUND_KO["pre-seed"]), ("seed", fmt.ROUND_KO["seed"]),
               ("series_a", fmt.ROUND_KO["series_a"]), ("b_plus", "시리즈 B 이상"), ("other", "기타·모름"))
_B_PLUS = {"series_b", "series_c", "series_d", "series_e_plus", "growth"}


def _momentum(rows: list[dict], info: dict) -> dict | None:
    """주제별 회사 비율: 최근 RECENT_DAYS일 vs 그 전. 두 비율 z검정(합동 비율)으로 우연으로 보기 어려운 변화를 표시한다.
    회사가 적은 기간이라 비율 차이(%p)를 쓰고, 표본 수를 함께 보인다."""
    from datetime import datetime, timedelta, timezone
    import math
    cut = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)
    themed = [r for r in rows if r["theme_id"] is not None and r["first_seen_at"]]
    recent = [r for r in themed if r["first_seen_at"] >= cut]
    prior = [r for r in themed if r["first_seen_at"] < cut]
    n_r, n_p = len(recent), len(prior)
    if n_r < 5 or n_p < 5:
        return {"rows": [], "n_recent": n_r, "n_prior": n_p, "days": RECENT_DAYS}
    out = []
    for tid, meta in info.items():
        k_r = sum(1 for r in recent if r["theme_id"] == tid)
        k_p = sum(1 for r in prior if r["theme_id"] == tid)
        if k_r + k_p < 3 or meta.get("name") == "기타":
            continue
        p_r, p_p = k_r / n_r, k_p / n_p
        pool = (k_r + k_p) / (n_r + n_p)
        se = math.sqrt(pool * (1 - pool) * (1 / n_r + 1 / n_p)) or 1.0
        z = (p_r - p_p) / se
        out.append({"id": tid, "name": meta.get("name", "?"), "k_recent": k_r, "k_prior": k_p,
                    "recent": p_r * 100, "prior": p_p * 100, "delta": (p_r - p_p) * 100, "z": z,
                    "sig": abs(z) >= 1.96})
    out.sort(key=lambda x: -abs(x["delta"]))
    out = sorted(out[:MOMENTUM_ROWS], key=lambda x: -x["delta"])
    peak = max([max(x["recent"], x["prior"]) for x in out] or [1])
    return {"rows": out, "n_recent": n_r, "n_prior": n_p, "days": RECENT_DAYS, "peak": peak}


def _amounts(rows: list[dict]) -> dict | None:
    """산업별 투자 금액 분포 (로그 축 점 그림 + 중앙값). 금액이 3곳 이상 있는 산업만."""
    import math
    import statistics
    by: dict[str, list[dict]] = {}
    for r in rows:
        if r["amount_usd"] and r["amount_usd"] > 0:
            by.setdefault(r["category"], []).append(r)
    cats = [{"category": c, "median": statistics.median(x["amount_usd"] for x in v), "n": len(v),
             "points": [{"name": x["display_name"], "amount": x["amount_usd"], "round": x["round"],
                         "jitter": ((x["id"] * 2654435761) % 1000) / 1000 - 0.5} for x in v]}
            for c, v in by.items() if len(v) >= 3]
    if not cats:
        return None
    cats.sort(key=lambda c: -c["median"])
    vals = [p["amount"] for c in cats for p in c["points"]]
    lo = 10 ** math.floor(math.log10(min(vals)))
    hi = 10 ** math.ceil(math.log10(max(vals)))
    if hi <= lo:
        hi = lo * 10
    ticks = []
    t = lo
    while t <= hi * 1.0001:
        ticks.append(t)
        t *= 10
    a, b = math.log10(lo), math.log10(hi)
    pos = lambda v: (math.log10(v) - a) / (b - a)  # noqa: E731 — 로그 축에서 0~1 위치
    for c in cats:
        c["mf"] = pos(c["median"])
        for p in c["points"]:
            p["f"] = pos(p["amount"])
    return {"cats": cats, "ticks": [{"v": _tick(t), "f": pos(t)} for t in ticks], "n": len(vals), "n_all": len(rows)}


def _tick(v: float) -> str:
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if v >= div:
            return f"${v / div:g}{unit}"
    return f"${v:g}"


def _stage_of(key: str | None) -> str:
    if key in ("pre-seed", "seed", "series_a"):
        return key
    return "b_plus" if key in _B_PLUS else "other"


def _stages(rows: list[dict], cat_order: list[str]) -> dict:
    """산업별 투자 단계 구성 (100% 누적 막대). 회사가 3곳 이상인 산업만, 산업 분포와 같은 순서."""
    out = []
    for c in cat_order:
        rs = [r for r in rows if r["category"] == c]
        if len(rs) < 3:
            continue
        cnt = {k: 0 for k, _ in STAGE_ORDER}
        for r in rs:
            cnt[_stage_of(r["round_key"])] += 1
        out.append({"category": c, "n": len(rs),
                    "parts": [{"key": k, "label": lab, "n": cnt[k], "pct": cnt[k] * 100 / len(rs)}
                              for k, lab in STAGE_ORDER if cnt[k]]})
    return {"rows": out, "order": STAGE_ORDER}


# ── 인사이트 분석 (2026-12-12 사용자 요청: 단순 분포를 넘어 "무엇을 할까"에 답하는 분석) ──

KR_KNOWN = ("있음", "비슷함", "없음")
PRIOR_STRENGTH = 4       # 한국 공백률 수축의 사전 강도 (가상의 회사 수). 표본이 작은 주제가 끝으로 튀지 않게
Z80 = 1.2816             # 80% 구간


def _opportunity(rows: list[dict], info: dict) -> dict | None:
    """기회 지도: 주제마다 해외에서 투자받은 회사 수(x)와 한국 공백률(y, 한국 비교에서 '없음' 비율).
    공백률은 전체 비율을 사전으로 한 베타-이항 수축 평균이고, 80% 구간은 정규 근사다 (표본이 작아 구간을 꼭 같이 본다).
    주제가 없으면 산업으로 묶는다. 회사 3곳 이상·한국 비교 2곳 이상인 묶음만."""
    import math
    import statistics
    use_theme = any(r["theme_id"] is not None for r in rows)
    key = "theme_id" if use_theme else "category"
    known = [r for r in rows if r["kr_similar"] in KR_KNOWN]
    if len(known) < 10:
        return None
    p0 = sum(r["kr_similar"] == "없음" for r in known) / len(known)
    a0, b0 = p0 * PRIOR_STRENGTH, (1 - p0) * PRIOR_STRENGTH
    groups: dict[Any, list[dict]] = {}
    for r in rows:
        if r[key] is not None:
            groups.setdefault(r[key], []).append(r)
    pts = []
    for g, rs in groups.items():
        name = info.get(g, {}).get("name", "?") if use_theme else g
        if name == "기타" or len(rs) < 3:
            continue
        kk = [r for r in rs if r["kr_similar"] in KR_KNOWN]
        if len(kk) < 2:
            continue
        none = sum(r["kr_similar"] == "없음" for r in kk)
        sim = sum(r["kr_similar"] == "비슷함" for r in kk)
        n_post = len(kk) + PRIOR_STRENGTH
        mean = (none + a0) / n_post
        half = Z80 * math.sqrt(mean * (1 - mean) / (n_post + 1))
        amts = [r["amount_usd"] for r in rs if r["amount_usd"]]
        pts.append({"id": g, "name": name, "n": len(rs), "checked": len(kk), "none": none, "similar": sim,
                    "raw": none / len(kk), "gap": mean, "lo": max(0.0, mean - half), "hi": min(1.0, mean + half),
                    "rec": sum(r["rec"] == "추천" for r in rs),
                    "median_amount": statistics.median(amts) if amts else None})
    if len(pts) < 3:
        return None
    x_mid = statistics.median(p["n"] for p in pts)
    x_max = max(p["n"] for p in pts) * 1.08
    y_max = min(1.0, max(p["hi"] for p in pts) * 1.1) or 1.0
    W, H, L, R, T, B = 960, 380, 48, 20, 22, 40          # SVG 좌표 (viewBox). 화면 폭에 맞춰 늘어나므로 넓게 잡는다
    sx = lambda v: L + v / x_max * (W - L - R)            # noqa: E731
    sy = lambda v: T + (1 - v / y_max) * (H - T - B)      # noqa: E731
    for p in pts:
        p.update(cx=sx(p["n"]), cy=sy(p["gap"]), ylo=sy(p["lo"]), yhi=sy(p["hi"]),
                 quad=p["n"] >= x_mid and p["gap"] >= p0)
    # 기회 점수: 공백률 하한(보수적)이 전체 비율보다 얼마나 높은가 × 회사 수의 로그 (많이 투자받는 주제에 가중)
    for p in pts:
        p["score"] = (p["lo"] - p0) + 0.15 * math.log1p(p["n"])
    top = sorted(pts, key=lambda p: -p["score"])
    # 이름표: 전체 공백률보다 높은 점과 회사가 가장 많은 3곳을 점수 순으로 최대 8개, 이미 붙인 이름표와 겹치면 건너뛴다
    big = {id(p) for p in sorted(pts, key=lambda p: -p["n"])[:3]}
    placed: list[tuple[float, float]] = []
    for p in top:
        p["label"] = False
        if len(placed) >= 8 or not (p["gap"] >= p0 or id(p) in big):
            continue
        if any(abs(p["cy"] - y) < 16 and abs(p["cx"] - x) < 150 for x, y in placed):
            continue
        p["label"] = True
        placed.append((p["cx"], p["cy"]))
    for p in pts:   # 오른쪽 끝 점은 이름을 왼쪽에 붙여 잘리지 않게
        p["left"] = p["cx"] > W * 0.72
    step = 0.1 if y_max <= 0.6 else 0.2
    yticks = [{"v": f"{t * 100:.0f}%", "y": sy(t)} for t in [i * step for i in range(int(y_max / step) + 1)]]
    xstep = 5 if x_max <= 40 else 10
    xticks = [{"v": t, "x": sx(t)} for t in range(0, int(x_max) + 1, xstep)]
    return {"points": sorted(pts, key=lambda p: -p["n"]), "top": top[:5], "p0": p0, "x_mid": x_mid,
            "by": "주제" if use_theme else "산업", "key": "theme" if use_theme else "category",
            "w": W, "h": H, "l": L, "r": W - R, "t": T, "b": H - B, "y_p0": sy(p0), "x_m": sx(x_mid),
            "yticks": yticks, "xticks": xticks, "n_known": len(known)}


def _outliers(rows: list[dict]) -> dict | None:
    """같은 투자 단계 안에서 유독 큰 라운드. 단계마다 로그 금액의 중앙값·MAD로 로버스트 z를 구한다
    (평균·표준편차는 큰 라운드 몇 건에 끌려가서 이상치를 가린다). z ≥ 1.5를 이상치로 본다."""
    import math
    import statistics
    by: dict[str, list[dict]] = {}
    for r in rows:
        st = _stage_of(r["round_key"])
        if r["amount_usd"] and r["amount_usd"] > 0 and st != "other":
            by.setdefault(st, []).append(r)
    stages, found = [], []
    for st, lab in STAGE_ORDER:
        rs = by.get(st) or []
        if len(rs) < 5:
            continue
        logs = [math.log10(r["amount_usd"]) for r in rs]
        med = statistics.median(logs)
        mad = statistics.median(abs(x - med) for x in logs) * 1.4826 or 0.15
        pts = []
        for r, x in zip(rs, logs):
            z = (x - med) / mad
            pt = {"id": r["id"], "name": r["display_name"], "amount": r["amount_usd"], "z": z,
                  "ratio": 10 ** (x - med), "category": r["category"], "one_liner": r["one_liner"],
                  "out": z >= 1.5, "stage": lab, "jitter": ((r["id"] * 2654435761) % 1000) / 1000 - 0.5}
            pts.append(pt)
            if pt["out"]:
                found.append(pt)
        stages.append({"key": st, "label": lab, "n": len(rs), "median": 10 ** med, "points": pts})
    if not stages:
        return None
    vals = [p["amount"] for s in stages for p in s["points"]]
    lo = 10 ** math.floor(math.log10(min(vals)))
    hi = 10 ** math.ceil(math.log10(max(vals)))
    a, b = math.log10(lo), math.log10(max(hi, lo * 10))
    pos = lambda v: (math.log10(v) - a) / (b - a)  # noqa: E731
    for s in stages:
        s["mf"] = pos(s["median"])
        for p in s["points"]:
            p["f"] = pos(p["amount"])
    ticks, t = [], lo
    while t <= 10 ** b * 1.0001:
        ticks.append({"v": _tick(t), "f": pos(t)})
        t *= 10
    found.sort(key=lambda p: -p["z"])
    return {"stages": stages, "ticks": ticks, "top": found[:8], "n_out": len(found)}


def _hyper_tail(k: int, n: int, K: int, N: int) -> float:
    """초기하 분포 위쪽 꼬리 P(X ≥ k): 전체 N곳 중 산업 K곳, 나라 n곳을 뽑을 때 그 산업이 k곳 이상일 확률."""
    from math import comb
    total = comb(N, n)
    return sum(comb(K, i) * comb(N - K, n - i) for i in range(k, min(n, K) + 1)) / total if total else 1.0


def _specialization(rows: list[dict]) -> dict | None:
    """나라별 특화: 나라 안 산업 비중 ÷ 전체 산업 비중(입지계수, LQ). 우연인지는 초기하 검정(한쪽) p값으로 본다.
    나라·산업이 각각 5곳 이상, 칸이 2곳 이상, p < 0.1인 조합만 (검정을 여러 번 하므로 p값은 참고용)."""
    N = len(rows)
    if N < 30:
        return None
    by_c: dict[str, int] = {}
    by_k: dict[str, int] = {}
    cell: dict[tuple[str, str], int] = {}
    for r in rows:
        c, k = r["country"], r["category"]
        if c == "모름" or k == "기타":   # '기타' 산업은 특화라고 말할 거리가 없다
            continue
        by_c[c] = by_c.get(c, 0) + 1
        by_k[k] = by_k.get(k, 0) + 1
        cell[(c, k)] = cell.get((c, k), 0) + 1
    out = []
    for (c, k), n_ck in cell.items():
        if by_c[c] < 5 or by_k[k] < 5 or n_ck < 2:
            continue
        lq = (n_ck / by_c[c]) / (by_k[k] / N)
        if lq <= 1:
            continue
        out.append({"country": c, "category": k, "n": n_ck, "n_country": by_c[c], "lq": lq,
                    "p": _hyper_tail(n_ck, by_c[c], by_k[k], N), "share": n_ck / by_c[c] * 100, "base": by_k[k] / N * 100})
    # 조합을 여러 번 검정하므로 Benjamini-Hochberg로 q값(거짓 발견 비율)을 구해 q < 0.1만 남긴다.
    # 데이터가 쌓일수록 검정 수가 늘어 우연한 '특화'가 늘어나는 것을 막는다
    n_tests = sum(1 for (c, k), v in cell.items() if by_c[c] >= 5 and by_k[k] >= 5 and v >= 2)
    out.sort(key=lambda x: x["p"])
    q_min = 1.0
    for i in range(len(out) - 1, -1, -1):
        q_min = min(q_min, out[i]["p"] * max(n_tests, 1) / (i + 1))
        out[i]["q"] = q_min
    out = [x for x in out if x["q"] < 0.1]
    peak = max([x["lq"] for x in out] or [1])
    for x in out:
        x["w"] = x["lq"] / peak * 100
    return {"rows": out[:10], "n_tests": n_tests}


def _investors(rows: list[dict], info: dict) -> dict | None:
    """2곳 이상에 투자한 투자자: 몇 곳, 어떤 산업·주제에. 같은 투자자가 반복해서 거는 곳은 신호가 된다."""
    inv: dict[str, dict] = {}
    for r in rows:
        seen = set()
        for name in r.get("investors") or []:
            nm = " ".join(str(name).split())
            key = nm.lower()
            if not nm or key in seen:
                continue
            seen.add(key)
            d = inv.setdefault(key, {"name": nm, "companies": [], "cats": {}, "themes": {}})
            d["companies"].append(r["display_name"])
            d["cats"][r["category"]] = d["cats"].get(r["category"], 0) + 1
            if r["theme_id"] is not None:
                t = info.get(r["theme_id"], {}).get("name", "?")
                d["themes"][t] = d["themes"].get(t, 0) + 1
    rep = [d for d in inv.values() if len(d["companies"]) >= 2]
    if not rep:
        return None
    rep.sort(key=lambda d: (-len(d["companies"]), d["name"]))
    peak = len(rep[0]["companies"])
    for d in rep:
        d["n"] = len(d["companies"])
        d["w"] = d["n"] / peak * 100
        d["top"] = sorted(d["themes"] or d["cats"], key=lambda k: -(d["themes"] or d["cats"])[k])[:3]
    return {"rows": rep[:12], "n_investors": len(inv), "n_repeat": len(rep)}


WEEKS = 8                # 주간 흐름: 최근 이만큼의 주
WEEKLY_ROWS = 9


def _weekly(rows: list[dict], info: dict) -> dict | None:
    """주제별 주간 흐름 (작은 그래프 여러 개). 최근 WEEKS주의 주마다 새로 들어온 회사 수와,
    최근 4주 ÷ 그 전 4주 비율(0을 피하려 둘 다 +1). 데이터가 쌓일수록 주가 늘어 흐름이 또렷해진다."""
    from datetime import datetime, timedelta, timezone
    use_theme = any(r["theme_id"] is not None for r in rows)
    key = "theme_id" if use_theme else "category"
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0) \
        - timedelta(weeks=WEEKS - 1)
    weeks = [start + timedelta(weeks=i) for i in range(WEEKS)]
    total = [0] * WEEKS
    by: dict[Any, list[int]] = {}
    for r in rows:
        t = r["first_seen_at"]
        if not t or t < start:
            continue
        i = min(WEEKS - 1, (t - start).days // 7)
        total[i] += 1
        if r[key] is not None:
            by.setdefault(r[key], [0] * WEEKS)[i] += 1
    if sum(total) < 10:
        return None
    half = WEEKS // 2
    out = []
    for g, cnt in by.items():
        name = info.get(g, {}).get("name", "?") if use_theme else g
        if name == "기타" or sum(cnt) < 3:
            continue
        ratio = (sum(cnt[half:]) + 1) / (sum(cnt[:half]) + 1)
        out.append({"id": g, "name": name, "weeks": cnt, "n": sum(cnt), "ratio": ratio})
    out.sort(key=lambda x: -x["n"])
    out = out[:WEEKLY_ROWS]
    peak = max([max(x["weeks"]) for x in out] or [1]) or 1
    for x in out:
        x["bars"] = [{"h": v / peak * 100, "v": v, "w": weeks[i].strftime("%m-%d")} for i, v in enumerate(x["weeks"])]
    return {"rows": out, "weeks": [w.strftime("%m-%d") for w in weeks], "total": total, "by": "주제" if use_theme else "산업",
            "key": "theme" if use_theme else "category", "peak": peak}


def _funnel(conn: psycopg.Connection, days: int | None) -> list[dict]:
    """판단 깔때기: 수집한 기사에서 내 아이디어까지 단계별 수와 앞 단계 대비 비율 (기간은 회사가 처음 들어온 때)."""
    r = conn.execute(
        """
        WITH co AS (SELECT c.id, c.rec FROM companies c
                    WHERE EXISTS (SELECT 1 FROM mentions m WHERE m.company_id = c.id AND m.decision = 'kept')
                      AND (%s::int IS NULL OR c.first_seen_at > now() - make_interval(days => %s::int))),
             runs AS (SELECT r.id, r.action, e.company_id FROM agent_runs r JOIN events e ON e.id = r.event_id
                      WHERE e.kind = 'explore' AND e.company_id IN (SELECT id FROM co))
        SELECT
          (SELECT count(*) FROM items WHERE status <> 'kr_index'
             AND (%s::int IS NULL OR fetched_at > now() - make_interval(days => %s::int))),
          (SELECT count(DISTINCT company_id) FROM mentions m JOIN items i ON i.id = m.item_id
             WHERE (%s::int IS NULL OR i.fetched_at > now() - make_interval(days => %s::int))),
          (SELECT count(*) FROM co),
          (SELECT count(*) FROM co WHERE rec IN ('추천', '혁신')),
          (SELECT count(DISTINCT company_id) FROM runs),
          (SELECT count(DISTINCT company_id) FROM runs WHERE action = 'card'),
          (SELECT count(*) FROM ideas i WHERE (i.data->>'from_run_id')::bigint IN (SELECT id FROM runs)
             AND coalesce((i.data->>'candidate')::boolean, false) = false AND NOT i.data ? 'retired')
        """, (days, days, days, days, days, days)).fetchone()
    labels = ["수집한 기사", "기사에 나온 회사", "판정 통과", "C단계 추천·혁신", "에이전트가 본 회사", "카드", "내 아이디어"]
    out, prev = [], None
    peak = max(r[0], 1)
    import math
    for i, (lab, v) in enumerate(zip(labels, r)):
        # 기사 → 회사는 단위가 달라(기사 하나에 회사 여럿) 비율을 보이지 않는다
        out.append({"label": lab, "n": v, "rate": (v / prev * 100) if prev and i != 1 else None,
                    "w": max(1.5, math.log10(v + 1) / math.log10(peak + 1) * 100)})
        prev = v or None
    return out


def insights(d: dict) -> list[str]:
    """위 분석에서 결론 몇 줄 (규칙으로 뽑는다, LLM 없음)."""
    out = []
    op = d.get("opportunity")
    if op and op["top"]:
        t = op["top"][0]
        out.append(f"기회가 가장 커 보이는 {op['by']}{'는' if op['by'] == '주제' else '은'} '{t['name']}'이다. 해외 {t['n']}곳이 투자받았고, 한국 비교 {t['checked']}곳 중 "
                   f"{t['none']}곳은 한국에 없다 (보정한 공백률 {t['gap'] * 100:.0f}%, 전체 {op['p0'] * 100:.0f}%).")
    mo = d.get("momentum") or {}
    up = [r for r in mo.get("rows") or [] if r["delta"] > 0]
    if up:
        u = max(up, key=lambda r: r["z"])
        out.append(f"최근 {mo['days']}일에 가장 늘어난 주제는 '{u['name']}'이다 ({u['prior']:.0f}% → {u['recent']:.0f}%"
                   f"{', 우연으로 보기 어려움' if u['sig'] else ', 표본이 작아 참고만'}).")
    ol = d.get("outliers")
    if ol and ol["top"]:
        o = ol["top"][0]
        out.append(f"같은 단계 대비 가장 크게 투자받은 곳은 {o['name']}({o['category']})이다. {o['stage']} 중앙값의 {o['ratio']:.1f}배.")
    sp = d.get("specialization")
    if sp and sp["rows"]:
        x = sp["rows"][0]
        out.append(f"{countries.name(x['country'])}는 {x['category']}에 특화돼 있다: 그 나라 회사의 {x['share']:.0f}%가 이 산업이다 "
                   f"(전체 {x['base']:.0f}%, {x['lq']:.1f}배, " + (f"q={x['q']:.2f}" if x['q'] >= 0.01 else "q<0.01") + ").")
    iv = d.get("investors")
    if iv and iv["rows"]:
        v = iv["rows"][0]
        out.append(f"가장 자주 보인 투자자는 {v['name']}({v['n']}곳)이다. 주로 {', '.join(v['top'])}.")
    return out


def analysis(conn: psycopg.Connection, scope: str = "all", period: str = "all", *, category: str = "",
             theme: int | None = None, customer: str = "", country: str = "") -> dict:
    """판정을 통과한 회사(보존 언급이 있는 회사)의 산업·주제·고객·나라 분포와, 고른 조건의 회사 목록.
    값은 회사마다 가장 최근 보존 언급(A단계 추출)에서 읽는다."""
    scope = scope if scope in ANALYSIS_SCOPES else "all"
    period = period if period in ANALYSIS_PERIODS else "all"
    days = ANALYSIS_PERIODS[period][1]
    rows = _cur(conn).execute(
        """
        SELECT c.id, c.display_name, c.rec, c.first_seen_at, c.theme_id, t.name AS theme,
               coalesce(c.country, m.country, m.data->>'country') AS country,
               m.data->>'category' AS category, m.data->>'customer_type' AS customer,
               m.data->>'one_liner_ko' AS one_liner, m.data->>'round' AS round,
               (m.data->>'amount_usd')::float AS amount_usd, i.url, i.title AS item_title, i.source_id,
               c.kr_similar, m.data->'investors' AS investors
        FROM companies c
        JOIN LATERAL (SELECT item_id, country, data FROM mentions WHERE company_id = c.id AND decision = 'kept'
                      ORDER BY id DESC LIMIT 1) m ON true
        JOIN items i ON i.id = m.item_id
        LEFT JOIN themes t ON t.id = c.theme_id
        WHERE (%s = 'all' OR c.rec = '추천')
          AND (%s::int IS NULL OR c.first_seen_at > now() - make_interval(days => %s::int))
        ORDER BY c.first_seen_at DESC, c.id DESC
        """, (scope, days, days)).fetchall()
    for r in rows:
        r["category"] = r["category"] or "기타"
        r["customer"] = r["customer"] if r["customer"] in CUSTOMER_ORDER[:-1] else "모름"
        r["country"] = (r["country"] or "").upper() or "모름"
        r["url"] = ledger._url(r["url"])
        r["round_key"] = r["round"]
        r["round"] = fmt.round_ko(r["round"]) or None
    n = len(rows)

    def ranked(key: str) -> list[dict]:
        tally: dict[Any, dict] = {}
        for r in rows:
            t = tally.setdefault(r[key], {"key": r[key], "n": 0, "rec": 0})
            t["n"] += 1
            t["rec"] += r["rec"] == "추천"
        return sorted(tally.values(), key=lambda x: (-x["n"], str(x["key"])))

    categories = ranked("category")
    countries = ranked("country")
    top_countries = [c["key"] for c in countries if c["key"] != "모름"][:TOP_COUNTRIES]
    for r in rows:
        r["country_col"] = r["country"] if r["country"] in top_countries else "그 외"
    country_cols = top_countries + [c for c in ("그 외",) if any(r["country_col"] == c for r in rows)]

    info = {t["id"]: t for t in _cur(conn).execute(
        "SELECT id, name, data->>'description' AS description FROM themes").fetchall()}
    themes = []
    for t in ranked("theme_id"):
        if t["key"] is None:
            continue
        meta = info.get(t["key"], {})
        cats: dict[str, int] = {}
        for r in rows:
            if r["theme_id"] == t["key"]:
                cats[r["category"]] = cats.get(r["category"], 0) + 1
        themes.append({**t, "id": t["key"], "name": meta.get("name", "?"), "description": meta.get("description"),
                       "top_category": max(cats, key=cats.get) if cats else None})
    # "기타"는 맨 아래로 (분포를 읽을 때 묶음이 아닌 나머지)
    themes.sort(key=lambda t: (t["name"] == "기타", -t["n"], t["name"]))
    no_theme = sum(1 for r in rows if r["theme_id"] is None)

    picked = [r for r in rows
              if (not category or r["category"] == category) and (theme is None or r["theme_id"] == theme)
              and (not customer or r["customer"] == customer)
              and (not country or r["country_col"] == country)]
    cat_order = [c["key"] for c in categories]
    out = {
        "scope": scope, "period": period, "n": n, "n_rec": sum(1 for r in rows if r["rec"] == "추천"),
        "categories": categories, "themes": themes, "no_theme": no_theme,
        "n_themes_total": len(info),
        "by_customer": _cross(rows, "category", "customer", cat_order,
                              [c for c in CUSTOMER_ORDER if any(r["customer"] == c for r in rows)]),
        "by_country": _cross(rows, "category", "country_col", cat_order, country_cols),
        "companies": picked,
        "momentum": _momentum(rows, info),
        "opportunity": _opportunity(rows, info),
        "outliers": _outliers(rows),
        "specialization": _specialization(rows),
        "investors": _investors(rows, info),
        "funnel": _funnel(conn, days),
        "flow": _weekly(rows, info),
        "amounts": _amounts(rows),
        "stages": _stages(rows, cat_order),
        "sel": {"category": category, "theme": theme, "customer": customer, "country": country,
                "theme_name": info.get(theme, {}).get("name") if theme else None},
    }
    out["insights"] = insights(out)
    return out


# ── 회사 장부 (2026-12-12 사용자 요청: 모은 회사를 나중에 꺼내 보는 화면, 검색) ──

COMPANY_RECS = {"": "전체", "추천": "추천", "혁신": "혁신", "보류": "보류", "제외": "제외"}
COMPANY_PERIODS = {"": ("전체", None), "7": ("최근 7일", 7), "30": ("최근 30일", 30), "90": ("최근 90일", 90)}
COMPANY_SORTS = {"new": "새로 들어온 순", "amount": "투자 금액 순", "name": "이름 순"}
COMPANY_MARKS = {"": "전체", "card": "카드로 낸 회사", "idea": "아이디어가 나온 회사"}


def companies_ledger(conn: psycopg.Connection, q: str = "", rec: str = "", category: str = "", country: str = "",
                     period: str = "", mark: str = "", sort: str = "new") -> dict:
    """판정을 통과한 회사 전부(보존 언급이 있는 회사). 값은 가장 최근 보존 언급에서 읽고, 기사는 모두 붙인다.
    q는 이름·한 줄 요약·고객·키워드·산업·주제·제품·사업·투자자·추천 이유에서 단어가 모두 들어 있는 회사."""
    days = COMPANY_PERIODS.get(period, ("", None))[1]
    rows = _cur(conn).execute(
        """
        SELECT c.id, c.display_name, c.rec, c.kr_similar, c.first_seen_at, c.last_seen_at,
               coalesce(c.country, m.country, m.data->>'country') AS country, t.name AS theme,
               c.data->>'rec_reason' AS rec_reason, c.data->>'kr_reason' AS kr_reason,
               c.data->'profile'->'product'->>'text' AS product, c.data->'profile'->'business'->>'text' AS business,
               c.data->>'homepage_url' AS homepage, m.data AS m,
               (SELECT json_agg(json_build_object('title', i.title, 'url', i.url, 'source', i.source_id,
                                                  'at', coalesce(i.published_at, i.fetched_at))
                                ORDER BY coalesce(i.published_at, i.fetched_at) DESC)
                  FROM mentions mm JOIN items i ON i.id = mm.item_id
                  WHERE mm.company_id = c.id AND mm.decision = 'kept') AS articles,
               r.id AS run_id, r.action AS run_action,
               (SELECT json_agg(json_build_object('id', i.id, 'title', i.data->>'title') ORDER BY i.id)
                  FROM ideas i JOIN agent_runs rr ON rr.id = (i.data->>'from_run_id')::bigint
                  JOIN events ee ON ee.id = rr.event_id
                  WHERE ee.company_id = c.id AND coalesce((i.data->>'candidate')::boolean, false) = false
                    AND NOT i.data ? 'retired') AS ideas
        FROM companies c
        JOIN LATERAL (SELECT country, data FROM mentions WHERE company_id = c.id AND decision = 'kept'
                      ORDER BY id DESC LIMIT 1) m ON true
        LEFT JOIN themes t ON t.id = c.theme_id
        LEFT JOIN LATERAL (SELECT r.id, r.action FROM agent_runs r JOIN events e ON e.id = r.event_id
                           WHERE e.company_id = c.id AND e.kind = 'explore'
                           ORDER BY (r.action = 'card') DESC, r.id DESC LIMIT 1) r ON true
        WHERE (%s::int IS NULL OR c.first_seen_at > now() - make_interval(days => %s::int))
        """, (days, days)).fetchall()
    out = []
    for r in rows:
        m = r.pop("m") or {}
        r.update(one_liner=m.get("one_liner_ko"), category=m.get("category") or "기타",
                 customer=m.get("target_customer_ko"), keywords=m.get("keywords_ko") or [],
                 round=fmt.round_ko(m.get("round")) or None, amount_usd=m.get("amount_usd"),
                 investors=m.get("investors") or [], award=m.get("award_prize"),
                 country=(r["country"] or "").upper() or None,
                 articles=[{**a, "url": ledger._url(a.get("url"))} for a in r["articles"] or []],
                 ideas=r["ideas"] or [])
        try:
            r["amount_usd"] = float(r["amount_usd"]) if r["amount_usd"] is not None else None
        except (TypeError, ValueError):
            r["amount_usd"] = None
        r["text"] = " ".join(str(x) for x in [
            r["display_name"], r["one_liner"], r["customer"], " ".join(r["keywords"]), r["category"], r["theme"],
            r["product"], r["business"], " ".join(map(str, r["investors"])), r["rec_reason"], r["homepage"]] if x)
        out.append(r)
    tcs = techchecks(conn, [r["id"] for r in out])   # 회사 기술 조사 판정 (2026-12-13)
    for r in out:
        r["tc"] = tcs.get(r["id"])
        if r["tc"] and r["tc"]["verdict"]:
            r["text"] += f" 기술 {r['tc']['verdict']}"
    categories = sorted({r["category"] for r in out}, key=lambda c: (c == "기타", c))
    country_n: dict[str, int] = {}
    for r in out:
        if r["country"]:
            country_n[r["country"]] = country_n.get(r["country"], 0) + 1
    words = search_words(q)
    picked = [r for r in out
              if (not rec or r["rec"] == rec) and (not category or r["category"] == category)
              and (not country or r["country"] == country)
              and (mark != "card" or r["run_action"] == "card") and (mark != "idea" or r["ideas"])
              and all(w in r["text"].lower() for w in words)]
    if sort == "amount":
        picked.sort(key=lambda r: (r["amount_usd"] is None, -(r["amount_usd"] or 0)))
    elif sort == "name":
        picked.sort(key=lambda r: r["display_name"].lower())
    else:
        picked.sort(key=lambda r: (r["first_seen_at"].timestamp() if r["first_seen_at"] else 0, r["id"]), reverse=True)
    return {"companies": picked, "total": len(out), "categories": categories, **techcheck_lookups(conn, tcs.values()),
            "countries": sorted(country_n, key=lambda c: (-country_n[c], c)),
            "rec_counts": {k: sum(1 for r in out if r["rec"] == k) for k in COMPANY_RECS if k}}
