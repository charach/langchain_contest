"""텔레그램 봇 (DESIGN §2 ⑤): 월요일 09:00 주간 소식(새 아이디어)과, 봇에게 보낸 글로 아이디어 등록,
카드 메시지의 반응 버튼(넘기기·이미 앎·북마크, 2026-12-16)과 넘기기 이유 답장.

- 요청은 egress로만 한다. Bot API는 봇 토큰으로 인증하는 공식 API다 (official_api=True).
- 토큰은 URL 경로에 들어가므로 오류 메시지·로그에서 가린다 (httpx 요청 로그도 끈다).
- 받는 쪽은 TELEGRAM_CHAT_ID 하나뿐이다. 다른 채팅의 글·버튼은 기록만 하고 버린다.
"""

from __future__ import annotations

import html
import json as _json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from . import countries, events, fmt, judge
from .config import Settings
from .egress import Egress, EgressError, HTTPError

log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)   # httpx INFO 로그는 토큰이 든 URL을 찍는다

KST = ZoneInfo("Asia/Seoul")
API = "https://api.telegram.org"
MAX_TEXT = 3900            # 텔레그램 한 메시지 4096자, 여유를 둔다
TITLE_MAX = 80
MIN_IDEA_CHARS = 6        # 공백 뺀 글자 수가 이보다 적으면 ("하이" 같은 인사) 아이디어로 등록하지 않는다
PROMPT_HEAD = "넘기는 이유를"   # 넘기기 이유 요청 메시지의 첫머리 (답장이 이 요청에 대한 것인지 알아본다)
REACT_RE = re.compile(r"react:(skip|known|bookmark):(\d+)")
HELP = ("아이디어를 보내면 내 아이디어로 등록하고, 다음 회차에 기술 조사를 돌린다 (결과는 웹에서 본다).\n"
        "첫 줄은 제목, 나머지는 문제 설명이다.\n"
        "매주 월요일 오전 9시에 새 카드와 아이디어 조사 결과를 보낸다.")
# 지금 살아 있는 아이디어: 보관한 것, 예전 카드 후보(승인 전·거절), 폐지한 에이전트 아이디어(data.retired,
# 2026-12-13 저녁)는 뺀다. 웹 목록(web.data.LISTED_IDEA)은 보관한 것도 보인다
ACTIVE_IDEA = "i.active AND NOT coalesce((i.data->>'candidate')::boolean, false) AND NOT i.data ? 'retired'"


class TelegramError(Exception):
    pass


def keys(settings: Settings) -> tuple[str, int] | None:
    """(봇 토큰, 채팅 id). 둘 중 하나라도 없으면 None (기능 꺼짐)."""
    token, chat = settings.secret("TELEGRAM_BOT_TOKEN"), settings.secret("TELEGRAM_CHAT_ID")
    if not token or not chat or not settings.raw.get("telegram", {}).get("enabled", True):
        return None
    try:
        return token, int(chat)
    except ValueError:
        log.warning("TELEGRAM_CHAT_ID가 숫자가 아니다")
        return None


class Bot:
    def __init__(self, egress: Egress, token: str):
        self.egress = egress
        self._token = token

    def _url(self, method: str) -> str:
        return f"{API}/bot{self._token}/{method}"

    def _hide(self, text: str) -> str:
        return text.replace(self._token, "***")

    def _result(self, resp) -> Any:
        body = resp.json()
        if not body.get("ok"):
            raise TelegramError(self._hide(str(body.get("description") or "ok=false")))
        return body.get("result")

    def call(self, method: str, params: dict | None = None, *, post: dict | None = None) -> Any:
        try:
            if post is not None:
                return self._result(self.egress.post_json(self._url(method), post, official_api=True))
            return self._result(self.egress.get(self._url(method), params=params, official_api=True))
        except EgressError as e:
            why = ""
            if isinstance(e, HTTPError) and e.body:
                try:
                    why = " — " + str(_json.loads(e.body).get("description") or "")
                except ValueError:
                    pass
            raise TelegramError(self._hide(f"{e}{why}")) from None

    def updates(self, offset: int | None, timeout: int) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": '["message","callback_query"]'}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params) or []

    def send(self, chat_id: int, text: str, html_mode: bool = False, reply_markup: dict | None = None) -> int:
        """긴 글은 줄 단위로 나눠 보낸다. 보낸 메시지 수.
        html_mode면 parse_mode=HTML (굵게 <b> 등). 글은 부른 쪽이 html.escape 해 둔다.
        reply_markup(버튼)은 마지막 조각에 단다."""
        chunks = split(text)
        for i, chunk in enumerate(chunks):
            post = {"chat_id": chat_id, "text": chunk, "link_preview_options": {"is_disabled": True}}
            if html_mode:
                post["parse_mode"] = "HTML"
            if reply_markup and i == len(chunks) - 1:
                post["reply_markup"] = reply_markup
            self.call("sendMessage", post=post)
        return len(chunks)

    def answer(self, callback_id: str, text: str = "") -> None:
        """버튼 누름에 답한다 (누른 쪽 화면의 기다림 표시를 끝내고 짧은 알림을 띄운다)."""
        self.call("answerCallbackQuery", post={"callback_query_id": callback_id, "text": text})

    def edit_markup(self, chat_id: int, message_id: int, reply_markup: dict) -> None:
        self.call("editMessageReplyMarkup", post={"chat_id": chat_id, "message_id": message_id,
                                                  "reply_markup": reply_markup})

    def ask(self, chat_id: int, text: str, placeholder: str = "") -> int:
        """답장 칸을 바로 여는 질문 메시지 (force_reply). 보낸 메시지의 id."""
        markup: dict = {"force_reply": True}
        if placeholder:
            markup["input_field_placeholder"] = placeholder
        res = self.call("sendMessage", post={"chat_id": chat_id, "text": text, "reply_markup": markup})
        return int(res["message_id"])


def split(text: str, limit: int = MAX_TEXT) -> list[str]:
    out, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:                 # 아주 긴 한 줄
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            out.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        out.append(cur)
    return [c.rstrip("\n") for c in out] or [""]


# ── 주간 소식 ──

def week_of(now: datetime) -> date:
    """그 시각이 든 주의 월요일 (KST)."""
    d = now.astimezone(KST).date()
    return d - timedelta(days=d.weekday())


def digest_due(conn: psycopg.Connection, settings: Settings, now: datetime) -> bool:
    """이번 주 보낼 시각(기본 월요일 09:00 KST)이 지났고 아직 안 보냈는가."""
    t = settings.raw.get("telegram", {})
    local = now.astimezone(KST)
    week = week_of(now)
    at = datetime.combine(week + timedelta(days=int(t.get("digest_weekday", 0))), datetime.min.time(), KST) \
        + timedelta(hours=int(t.get("digest_hour", 9)))
    if local < at:
        return False
    row = conn.execute("SELECT data FROM digests WHERE week = %s", (week,)).fetchone()
    return row is None or _unsent(row[0]) > 0


def _unsent(data: dict) -> int:
    """기록한 소식 중 아직 못 보낸 메시지 수 (2026-12-12 전 기록은 messages가 없어 다 보낸 것으로 본다)."""
    msgs = data.get("messages") or []
    return len(msgs) - int(data.get("sent", len(msgs)))


CARD_KINDS = ("사업", "아이디어", "혁신")


def keyboard(run_id: int, on: set[str] | frozenset[str] = frozenset()) -> dict:
    """카드 메시지 아래 반응 버튼 (웹 카드함의 버튼과 같다). 켜진 것에 ✓."""
    return {"inline_keyboard": [[{"text": ("✓ " if k in on else "") + label, "callback_data": f"react:{k}:{run_id}"}
                                 for k, label in events.REACTIONS.items()]]}


def _e(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


def _clip(text: Any, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _plain(msg: str) -> str:
    return html.unescape(re.sub(r"</?[a-z]+>", "", msg))


def _verdict(v: str | None) -> str:
    """아이디어 줄의 기술 조사 결과. 기간 등급은 "기간 1개월"처럼 (혼자서는 어려움은 그대로), 예전 결론은 그대로."""
    if not v:
        return "조사 대기"
    g = v.removeprefix(judge.SKIP_PREFIX)
    if g in judge.GRADES and g != "혼자서는 어려움":
        return v[: len(v) - len(g)] + f"기간 {g}"
    return v


# 칸마다 자르는 글자 수 (2026-12-16: 한 통만 보고 회사를 파악하게 늘렸다. 한 통이 화면 한두 장을 넘지 않게)
CLIP = {"one_liner": 120, "product": 220, "customer": 120, "reason": 260, "insight": 170,
        "kr_what": 90, "kr_diff": 200, "tech_why": 180, "idea_title": 70, "memo": 160}
MAX_INSIGHTS, MAX_KR, MAX_INVESTORS = 3, 2, 3


def _field(label: str, text: Any, n: int) -> str | None:
    t = _clip(text, n)
    return f"<b>{label}</b> {_e(t)}" if t else None


def _korea_lines(card: dict) -> list[str]:
    """한국 비교 (card_korea와 같은 모양): 비슷한 곳 이름과 한 문장, 차별점."""
    from .web import data as webdata
    kr = webdata.card_korea(card)
    if kr["legacy"]:
        head = f"<b>한국</b> {_e(kr['label'])}"
    elif kr["similar"]:
        names = [f"{_e(k.get('name') or '?')}" + (f"({_e(_clip(k.get('what'), CLIP['kr_what']))})" if k.get("what") else "")
                 for k in kr["similar"][:MAX_KR]]
        more = len(kr["similar"]) - MAX_KR
        head = "<b>한국 비슷한 곳</b> " + " · ".join(names) + (f" 외 {more}" if more > 0 else "")
    else:
        head = f"<b>한국 비슷한 곳</b> {_e(judge.KR_NOT_FOUND)}"
    return [x for x in (head, _field("한국 차별점", kr["diff"], CLIP["kr_diff"])) if x]


def _techcheck_line(tc: dict | None) -> str | None:
    """회사 기술 조사(③-1) 판정과 이유. 결과가 없으면 (아직 안 돌았거나 실패) 줄을 내지 않는다."""
    res = (tc or {}).get("result") or {}
    v = (tc or {}).get("verdict")
    if not v:
        return None
    label = f"{v}({tc['undecided']})" if v == "판단 불가" and tc.get("undecided") else v
    why = _clip(res.get("why"), CLIP["tech_why"])
    return f"<b>기술 조사</b> {_e(label)}" + (f" — {_e(why)}" if why else "")


def _card_message(card: dict, company: dict, idea: dict | None, base: str, tc: dict | None = None) -> str:
    """카드 1장 = 회사 1곳 = 메시지 1통 (DESIGN §2 ⑤, 2026-12-16에 늘림). 한 통만 보고 회사를 파악하게:
    머리(회사·나라·투자·수상, [종류] 한 줄 소개) → 무엇·고객·투자자 → 왜 카드·인사이트 → 한국 비교 → 회사 기술 조사
    → 옮긴 내 아이디어 → 링크. 인용 원문·근거 목록·검색 기록은 보내지 않는다 (웹에서 본다).
    card는 웹 카드함과 같은 것(web.data.explore_cards), company는 web.data.companies_by_id의 한 줄,
    tc는 web.data.techchecks의 한 줄."""
    out = card["card"] or {}
    kind = out.get("card_kind")
    money = " ".join(x for x in (company.get("round") or "", fmt.amount(company.get("amount_usd"))) if x)
    country = countries.name(company["country"]) if company.get("country") else ""
    award = f"수상 {_clip(company['award'], 40)}" if company.get("award") else ""
    meta = " · ".join(x for x in (country, money, award) if x)
    head = [f"<b>{_e(company.get('display_name') or '(이름 없음)')}</b>" + (f" · {_e(meta)}" if meta else "")]
    one = _e(_clip(company.get("one_liner"), CLIP["one_liner"]))
    if kind or one:
        head.append(" ".join(x for x in (f"[{_e(kind)}]" if kind else "", one) if x))

    about = [_field("무엇", company.get("product") or company.get("business"), CLIP["product"]),
             _field("고객", company.get("customer"), CLIP["customer"])]
    inv = [str(x) for x in company.get("investors") or [] if x]
    if inv:
        more = len(inv) - MAX_INVESTORS
        about.append(f"<b>투자자</b> {_e(', '.join(inv[:MAX_INVESTORS]))}" + (f" 외 {more}" if more > 0 else ""))

    why = [_field("왜 카드", out.get("reason"), CLIP["reason"])]
    ins = [i for i in out.get("insights") or [] if isinstance(i, dict) and i.get("text")][:MAX_INSIGHTS]
    if ins:
        why.append("<b>인사이트</b>")
        why += [f"• {_e(i.get('kind') or '')}: {_e(_clip(i['text'], CLIP['insight']))}" if i.get("kind")
                else f"• {_e(_clip(i['text'], CLIP['insight']))}" for i in ins]

    blocks = [head, [x for x in about if x], [x for x in why if x],
              _korea_lines(out) + [x for x in (_techcheck_line(tc),) if x]]
    tail = []
    if idea:
        tail.append(f"→ <b>내 아이디어</b> {_e(_clip(idea['title'], CLIP['idea_title']))} · {_e(_verdict(idea['verdict']))}")
    if base:
        tail.append(f"{base}/ideas/{idea['id']}" if idea else f"{base}/?run={card['run_id']}")
    blocks.append(tail)
    return "\n\n".join("\n".join(b) for b in blocks if b)


def _memo_lines(memo: dict | None) -> list[str]:
    """기술 조사 메모(③)에서 두어 줄: 기간을 좌우하는 것과 이유, 가장 어려운 부분. 건너뛰었으면 그 이유."""
    m = memo or {}
    if not m:
        return []
    if m.get("action") == "건너뜀":
        return [x for x in (_field("건너뛴 이유", m.get("skip_reason"), CLIP["memo"]),) if x]
    lines = []
    p = m.get("period") or {}
    if p.get("why"):
        lines.append(f"<b>기간 근거</b> " + (f"[{_e(p['driver'])}] " if p.get("driver") else "")
                     + _e(_clip(p["why"], CLIP["memo"])))
    h = m.get("hardest") or {}
    if h.get("part"):
        lines.append(f"<b>가장 어려운 부분</b> {_e(_clip(h['part'], 80))}"
                     + (f" — {_e(_clip(h.get('why'), CLIP['memo']))}" if h.get("why") else ""))
    return lines


def _idea_message(idea: dict, base: str) -> str:
    """카드 없이 들어온 아이디어 (직접 등록·텔레그램) 1개 = 메시지 1통."""
    lines = [f"<b>{_e(_clip(idea['title'] or '(제목 없음)', 60))}</b>",
             f"[내 아이디어] {_e(_verdict(idea['verdict']))}"]
    lines += _memo_lines(idea.get("memo"))
    if base:
        lines.append(f"{base}/ideas/{idea['id']}")
    return "\n".join(lines)


def digest(conn: psycopg.Connection, settings: Settings, now: datetime) -> dict:
    """지난 소식 이후(없으면 7일)의 카드와 새 아이디어. 요약 1통 + 회사(카드)마다 1통 + 카드 없는 아이디어마다 1통.
    카드는 웹 카드함과 같은 기준이다 (넘기기·이미 앎으로 치운 카드는 빠진다).
    {"messages": [HTML 글], "buttons": [카드 실행 id 또는 None], "text": 평문 미리보기, "idea_ids", "since"}."""
    from .web import data as webdata

    last = conn.execute("SELECT max(sent_at) FROM digests").fetchone()[0]
    since = last or (now - timedelta(days=7))
    base = (settings.raw.get("telegram", {}).get("base_url") or "").rstrip("/")
    cols = ("id", "source", "title", "verdict", "via", "run_id")
    idea_sql = f"""
        SELECT i.id, i.source, i.data->>'title', i.data->'memo', i.data->>'via', i.data->>'from_run_id'
        FROM ideas i WHERE {ACTIVE_IDEA} AND """

    def row(r) -> dict:   # verdict = 기술 메모의 한 줄 결론 (기간 등급, 건너뛰면 "건너뜀 · 등급", 예전 메모는 3개월 가능·어려움·건너뜀)
        d = dict(zip(cols, r))
        memo = d["verdict"] if isinstance(d["verdict"], dict) else None
        return {**d, "memo": memo, "verdict": judge.memo_verdict(memo)}
    new_ideas = [row(r) for r in conn.execute(
        idea_sql + "i.created_at > %s AND i.created_at <= %s ORDER BY i.created_at", (since, now)).fetchall()]
    cards = sorted((c for c in webdata.explore_cards(conn)["cards"]
                    if c["ended_at"] and since < c["ended_at"] <= now), key=lambda c: c["ended_at"])
    companies = webdata.companies_by_id(conn, [c["company_id"] for c in cards])
    tcs = webdata.techchecks(conn, [c["company_id"] for c in cards])
    idea_ids = [c["idea_id"] for c in cards if c["idea_id"]]
    ideas = {i["id"]: i for i in (row(r) for r in conn.execute(
        idea_sql + "i.id = ANY(%s)", (idea_ids,)).fetchall())} if idea_ids else {}
    run_ids = {str(c["run_id"]) for c in cards}

    kinds = [(c["card"] or {}).get("card_kind") for c in cards]
    counts = " · ".join(f"{k} {kinds.count(k)}" for k in CARD_KINDS if kinds.count(k))
    head = [f"<b>아이디어 레이더</b> {since.astimezone(KST):%m.%d}~{now.astimezone(KST):%m.%d}"]
    if cards or new_ideas:
        head.append(f"카드 {len(cards)}" + (f" ({counts})" if counts else "") + f" · 새 아이디어 {len(new_ideas)}")
    else:
        head.append("새 카드·아이디어 없음")
    messages = ["\n".join(head)]
    messages += [_card_message(c, companies.get(c["company_id"]) or {}, ideas.get(c["idea_id"]), base,
                               tcs.get(c["company_id"])) for c in cards]
    loose = [_idea_message(i, base) for i in new_ideas if i["run_id"] not in run_ids]
    messages += loose
    # 메시지마다 버튼을 달 카드의 실행 id (요약·아이디어 메시지는 None)
    buttons = [None] + [c["run_id"] for c in cards] + [None] * len(loose)
    return {"messages": messages, "buttons": buttons, "text": "\n\n────────\n\n".join(_plain(m) for m in messages),
            "idea_ids": [i["id"] for i in new_ideas], "since": since}


def send_digest(conn: psycopg.Connection, settings: Settings, bot: Bot, chat_id: int, now: datetime) -> dict:
    """이번 주 소식을 기록하고 보낸다. 같은 주에 두 번 보내지 않는다 (week 유일).
    먼저 글 전체를 기록하고 한 통 보낼 때마다 보낸 수를 적는다. 중간에 실패하면 다음 확인 때 못 보낸 것부터 잇는다
    (예전에는 전체를 되돌려 앞서 보낸 메시지를 다시 보냈다)."""
    week = week_of(now)
    row = conn.execute("SELECT data FROM digests WHERE week = %s", (week,)).fetchone()
    if row is None:
        d = digest(conn, settings, now)
        with conn.transaction():
            claimed = conn.execute(
                "INSERT INTO digests (week, data) VALUES (%s, %s) ON CONFLICT (week) DO NOTHING RETURNING id",
                (week, Jsonb({"idea_ids": d["idea_ids"], "text": d["text"], "messages": d["messages"],
                              "buttons": d["buttons"], "sent": 0}))
            ).fetchone()
        if not claimed:
            return {**d, "sent": False}
        data = {"messages": d["messages"], "buttons": d["buttons"], "sent": 0}
    else:
        data = row[0]
        d = {"messages": data.get("messages") or [], "text": data.get("text", ""),
             "idea_ids": data.get("idea_ids") or [], "since": None}
        if _unsent(data) <= 0:
            return {**d, "sent": False}
    msgs = data["messages"]
    btns = data.get("buttons") or []    # 2026-12-16 전 기록에는 없다 (버튼 없이 보낸다)
    for k in range(int(data.get("sent", 0)), len(msgs)):
        run_id = btns[k] if k < len(btns) else None
        markup = keyboard(run_id, events.card_reactions(conn, run_id)) if run_id else None
        bot.send(chat_id, msgs[k], html_mode=True, reply_markup=markup)
        with conn.transaction():
            conn.execute("UPDATE digests SET data = jsonb_set(data, '{sent}', to_jsonb(%s::int)) WHERE week = %s",
                         (k + 1, week))
    return {**d, "sent": True}


# ── 봇으로 아이디어 등록 ──

def idea_fields(text: str) -> dict:
    lines = [ln.strip() for ln in text.strip().splitlines()]
    lines = [ln for ln in lines if ln]
    title = lines[0][:TITLE_MAX] if lines else ""
    rest = "\n".join(lines[1:]).strip()
    return {"title": title, "problem": rest or (lines[0] if lines and len(lines[0]) > TITLE_MAX else "")}


def register_idea(conn: psycopg.Connection, text: str) -> int:
    """웹 [직접 등록]과 같다: manual 아이디어 + 기술 조사 대기 이벤트."""
    return events.register_manual_idea(conn, idea_fields(text), via="telegram")


def handle_update(conn: psycopg.Connection, upd: dict, chat_id: int, base_url: str = "") -> dict:
    """업데이트 1건을 처리한다 (DB만, 보내기는 poll_once가 한다). 이미 처리했거나 다른 채팅이면 빈 dict.
    돌려주는 것: idea_id(등록한 아이디어), reply(답장 글), answer(버튼 누름 id, 알림 글),
    edit(버튼을 바꿀 message_id, 새 버튼), ask(넘기기 이유를 물을 decisions.id, 회사 이름)."""
    cq = upd.get("callback_query")
    msg = (cq or {}).get("message") or upd.get("message") or {}
    from_chat = (msg.get("chat") or {}).get("id")
    with conn.transaction():
        fresh = conn.execute("INSERT INTO telegram_updates (update_id, chat_id) VALUES (%s, %s) "
                             "ON CONFLICT DO NOTHING RETURNING update_id", (upd["update_id"], from_chat)).fetchone()
    if not fresh:
        return {}
    out: dict = {}
    note = None
    if from_chat != chat_id:
        note = "다른 채팅"
    elif cq:
        note = "버튼"
        out = _handle_button(conn, cq, msg)
    else:
        note, out = _handle_message(conn, msg, base_url)
    conn.execute("UPDATE telegram_updates SET idea_id = %s, data = %s WHERE update_id = %s",
                 (out.get("idea_id"), Jsonb({"note": note} if note else {}), upd["update_id"]))
    return out


def _handle_button(conn: psycopg.Connection, cq: dict, msg: dict) -> dict:
    """카드 반응 버튼: 웹 카드함과 같은 decisions를 켜고 끈다. 넘기기를 켜면 이유를 묻는다."""
    m = REACT_RE.fullmatch(str(cq.get("data") or ""))
    run_id = int(m.group(2)) if m else None
    if not m or not events.is_card_run(conn, run_id):
        return {"answer": (cq["id"], "알 수 없는 버튼")}
    kind = m.group(1)
    on, decision_id = events.toggle_card_reaction(conn, run_id, kind, via="telegram")
    label = events.REACTIONS[kind]
    out: dict = {"answer": (cq["id"], f"{label} 표시함" if on else f"{label} 표시를 지움"),
                 "edit": (msg.get("message_id"), keyboard(run_id, events.card_reactions(conn, run_id)))}
    if kind == "skip" and on and decision_id:
        name = conn.execute("SELECT c.display_name FROM agent_runs r JOIN events e ON e.id = r.event_id "
                            "LEFT JOIN companies c ON c.id = e.company_id WHERE r.id = %s", (run_id,)).fetchone()
        out["ask"] = (decision_id, (name[0] if name else None) or f"카드 {run_id}")
    return out


def _handle_message(conn: psycopg.Connection, msg: dict, base_url: str) -> tuple[str | None, dict]:
    text = (msg.get("text") or "").strip()
    rt = msg.get("reply_to_message") or {}
    if rt and text:
        # 넘기기 이유 요청에 단 답장이면 그 넘기기의 이유로 적는다 (아이디어로 등록하지 않는다)
        row = conn.execute("SELECT id FROM decisions WHERE data->>'tg_prompt' = %s", (str(rt.get("message_id")),)
                           ).fetchone()
        if row and events.set_decision_note(conn, row[0], text):
            return "넘기기 이유", {"reply": "넘기는 이유를 적었다. 다음 취향 정리에 쓴다."}
        if (rt.get("from") or {}).get("is_bot") and str(rt.get("text") or "").startswith(PROMPT_HEAD):
            return "넘기기 이유 (넘기기 없음)", {"reply": "그 카드의 넘기기 표시를 지워서 이유를 적지 않았다."}
    if not text:
        return "글 아님", {"reply": "글로 보내 주면 아이디어로 등록한다.\n\n" + HELP}
    if text.startswith("/"):
        return "명령", {"reply": HELP}
    if len("".join(text.split())) < MIN_IDEA_CHARS:
        return "짧은 글", {"reply": "아이디어로 보기엔 짧아서 등록하지 않았다.\n\n" + HELP}
    idea_id = register_idea(conn, text)
    # 등록 확인 + 링크만 보낸다 (2026-12-13: 분석 줄글 답장을 지웠다). 기술 조사는 다음 회차에 돈다
    reply = f"등록함: {idea_fields(text)['title']}\n기술 조사 대기에 넣었다. 결과는 웹에서 본다."
    if base_url:
        reply += f"\n{base_url.rstrip('/')}/ideas/{idea_id}"
    return None, {"idea_id": idea_id, "reply": reply}


def next_offset(conn: psycopg.Connection) -> int | None:
    last = conn.execute("SELECT max(update_id) FROM telegram_updates").fetchone()[0]
    return last + 1 if last is not None else None


def poll_once(connect: Callable[[], Any], bot: Bot, chat_id: int, timeout: int,
              on_idea: Callable[[int], None], base_url: str = "") -> int:
    """getUpdates 1번 → 처리 → 답장·버튼 답. 처리한 업데이트 수. 롱 폴링 동안은 DB 연결을 잡지 않는다.
    connect(): DB 연결을 주는 컨텍스트 매니저 (풀의 connection)."""
    with connect() as conn:
        offset = next_offset(conn)
    ups = bot.updates(offset, timeout)
    for u in sorted(ups, key=lambda x: x["update_id"]):
        with connect() as conn:
            out = handle_update(conn, u, chat_id, base_url)
        try:
            if "answer" in out:         # 누른 쪽 기다림 표시부터 끝낸다
                bot.answer(*out["answer"])
            if out.get("edit") and out["edit"][0]:
                bot.edit_markup(chat_id, *out["edit"])
            if out.get("reply"):
                bot.send(chat_id, out["reply"])
            if out.get("ask"):
                decision_id, name = out["ask"]
                mid = bot.ask(chat_id, f"{PROMPT_HEAD} 이 메시지에 답장으로 보내면 취향 정리에 쓴다 (안 보내도 된다).\n"
                                       f"카드: {name}", placeholder="넘기는 이유")
                with connect() as conn:
                    conn.execute("UPDATE decisions SET data = data || jsonb_build_object('tg_prompt', %s::text) "
                                 "WHERE id = %s", (str(mid), decision_id))
        except TelegramError as e:
            log.warning("텔레그램 답장 실패: %s", e)
        if out.get("idea_id"):
            on_idea(out["idea_id"])
    return len(ups)
