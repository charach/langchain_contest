"""텔레그램 봇 (DESIGN §2 ⑤): 월요일 09:00 주간 소식(새 아이디어)과, 봇에게 보낸 글로 아이디어 등록.

- 요청은 egress로만 한다. Bot API는 봇 토큰으로 인증하는 공식 API다 (official_api=True).
- 토큰은 URL 경로에 들어가므로 오류 메시지·로그에서 가린다 (httpx 요청 로그도 끈다).
- 받는 쪽은 TELEGRAM_CHAT_ID 하나뿐이다. 다른 채팅의 글은 기록만 하고 버린다.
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

from . import countries
from .config import Settings
from .egress import Egress, EgressError, HTTPError

log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)   # httpx INFO 로그는 토큰이 든 URL을 찍는다

KST = ZoneInfo("Asia/Seoul")
API = "https://api.telegram.org"
MAX_TEXT = 3900            # 텔레그램 한 메시지 4096자, 여유를 둔다
TITLE_MAX = 80
HELP = ("아이디어를 보내면 내 아이디어로 등록하고, 내 DB로 분석한 글을 답장으로 보낸다.\n"
        "첫 줄은 제목, 나머지는 문제 설명이다.\n"
        "매주 월요일 오전 9시에 새로 들어온 아이디어를 보낸다.")
ANALYSIS_SECTIONS = (("similar", "이미 있거나 비슷한 서비스"), ("strengths", "좋은 점"),
                     ("recommend", "비슷한 아이디어·참고할 회사 추천"))
_CITE = re.compile(r"\[C(\d+)\]")
# 웹 목록과 같은 조건: 거절·보관된 카드 후보는 빼고, 보관한 아이디어도 뺀다
LISTED = "i.active AND NOT coalesce((i.data->>'candidate')::boolean, false)"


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
        params = {"timeout": timeout, "allowed_updates": '["message"]'}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params) or []

    def send(self, chat_id: int, text: str, html_mode: bool = False) -> int:
        """긴 글은 줄 단위로 나눠 보낸다. 보낸 메시지 수.
        html_mode면 parse_mode=HTML (굵게 <b> 등). 글은 부른 쪽이 html.escape 해 둔다."""
        n = 0
        for chunk in split(text):
            post = {"chat_id": chat_id, "text": chunk, "link_preview_options": {"is_disabled": True}}
            if html_mode:
                post["parse_mode"] = "HTML"
            self.call("sendMessage", post=post)
            n += 1
        return n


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
    return conn.execute("SELECT 1 FROM digests WHERE week = %s", (week,)).fetchone() is None


ROUND_KO = {"pre-seed": "프리시드", "seed": "시드", "series_a": "시리즈 A", "series_b": "시리즈 B",
            "series_c": "시리즈 C", "series_d": "시리즈 D", "series_e_plus": "시리즈 E+", "bridge": "브리지",
            "growth": "그로스", "grant": "보조금", "debt": "대출"}
CARD_KIND_KO = {"사업": "할 수 있는 사업", "아이디어": "새 아이디어", "혁신": "혁신 · 참고용"}
WHY_KO = {"사업": "왜 할 수 있는 사업인가", "혁신": "무엇이 혁신적인가"}


def _e(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


def _clip(text: Any, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _amount(v: Any) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ""
    return f"${x / 1e6:,.1f}M" if x >= 1e6 else (f"${x / 1e3:,.0f}K" if x >= 1e3 else f"${x:,.0f}")


def _plain(msg: str) -> str:
    return html.unescape(re.sub(r"</?[a-z]+>", "", msg))


def _verdict_line(verdict: str | None, condition: str | None) -> str:
    if not verdict:
        return "검증 대기"
    return f"검증 <b>{_e(verdict)}</b>" + (f" — {_e(_clip(condition, 160))}" if condition else "")


def _card_message(card: dict, idea: dict | None, base: str) -> str:
    """카드 1장 = 회사 1곳 = 메시지 1통."""
    out = card["output"] or {}
    m = card["mention"] or {}
    kind = out.get("card_kind")
    money = " ".join(x for x in (ROUND_KO.get(m.get("round") or "", m.get("round") or ""),
                                 _amount(m.get("amount_usd"))) if x)
    meta = " · ".join(x for x in (countries.name(card["country"]) if card["country"] else "", money) if x)
    lines = [f"<b>{_e(card['name'])}</b>" + (f"  {_e(meta)}" if meta else "")]
    if kind:
        lines.append(f"<i>{_e(CARD_KIND_KO.get(kind, kind))}</i>")
    if m.get("one_liner_ko"):
        lines.append(_e(_clip(m["one_liner_ko"], 160)))
    if idea:
        lines += ["", "<b>내 아이디어</b>", _e(_clip(idea["title"], 120)),
                  _verdict_line(idea["verdict"], idea["condition"])]
    if out.get("reason"):
        lines += ["", f"<b>{WHY_KO.get(kind, '왜 볼 만한가')}</b>", _e(_clip(out["reason"], 320))]
    if base:
        lines += ["", f"{base}/ideas/{idea['id']}" if idea else f"{base}/?run={card['run_id']}"]
    return "\n".join(lines)


def _idea_message(idea: dict, base: str) -> str:
    """카드 없이 들어온 아이디어 (직접 등록·텔레그램) 1개 = 메시지 1통."""
    origin = "텔레그램" if idea["via"] == "telegram" else ("직접 등록" if idea["source"] == "manual" else "카드에서")
    lines = [f"<b>{_e(_clip(idea['title'] or '(제목 없음)', 120))}</b>", f"<i>내 아이디어 · {origin}</i>"]
    if idea["problem"]:
        lines.append(_e(_clip(idea["problem"], 200)))
    lines.append(_verdict_line(idea["verdict"], idea["condition"]))
    if base:
        lines += ["", f"{base}/ideas/{idea['id']}"]
    return "\n".join(lines)


def digest(conn: psycopg.Connection, settings: Settings, now: datetime) -> dict:
    """지난 소식 이후(없으면 7일)의 카드와 새 아이디어. 요약 1통 + 회사(카드)마다 1통 + 카드 없는 아이디어마다 1통.
    {"messages": [HTML 글], "text": 평문 미리보기, "idea_ids", "since"}."""
    last = conn.execute("SELECT max(sent_at) FROM digests").fetchone()[0]
    since = last or (now - timedelta(days=7))
    base = (settings.raw.get("telegram", {}).get("base_url") or "").rstrip("/")
    cols = ("id", "source", "title", "problem", "verdict", "condition", "via", "run_id")
    idea_sql = f"""
        SELECT i.id, i.source, i.data->>'title', i.data->>'problem', i.data->'memo'->>'verdict',
               i.data->'memo'->>'condition', i.data->>'via', i.data->>'from_run_id'
        FROM ideas i WHERE {LISTED} AND """
    new_ideas = [dict(zip(cols, r)) for r in conn.execute(
        idea_sql + "i.created_at > %s AND i.created_at <= %s ORDER BY i.created_at", (since, now)).fetchall()]
    cards = [dict(zip(("run_id", "name", "country", "output", "mention"), r)) for r in conn.execute(
        """
        SELECT r.id, c.display_name, c.country,
               k.card, m.data
        FROM agent_runs r JOIN events e ON e.id = r.event_id JOIN companies c ON c.id = e.company_id
        CROSS JOIN LATERAL (SELECT CASE WHEN r.data->'output'->>'action' = '카드' THEN r.data->'output'
                    WHEN r.action = 'proposal' THEN (SELECT a.data->'args'->'card' FROM agent_actions a
                          WHERE a.run_id = r.id AND a.kind = 'idea' ORDER BY a.id DESC LIMIT 1) END AS card) k
        LEFT JOIN LATERAL (SELECT data FROM mentions WHERE company_id = c.id AND decision = 'kept'
                           ORDER BY id DESC LIMIT 1) m ON true
        WHERE e.kind = 'explore' AND r.action IN ('card', 'proposal') AND k.card->>'action' = '카드'
          AND r.ended_at > %s AND r.ended_at <= %s
        ORDER BY r.ended_at
        """, (since, now)).fetchall()]
    run_ids = [str(c["run_id"]) for c in cards]
    by_run = {i["run_id"]: i for i in (dict(zip(cols, r)) for r in conn.execute(
        idea_sql + "i.data->>'from_run_id' = ANY(%s)", (run_ids,)).fetchall())} if run_ids else {}

    head = [f"<b>아이디어 레이더 주간 소식</b>", f"{since.astimezone(KST):%m.%d} ~ {now.astimezone(KST):%m.%d}", ""]
    kinds = [(c["output"] or {}).get("card_kind") for c in cards]
    counts = " · ".join(f"{k} {kinds.count(k)}" for k in CARD_KIND_KO if kinds.count(k))
    if cards or new_ideas:
        head.append(f"카드 {len(cards)}장" + (f" ({counts})" if counts else "") + f" · 새 아이디어 {len(new_ideas)}개")
        head.append("회사마다 한 통씩 이어서 보낸다.")
    else:
        head.append("이 기간에 새 카드와 아이디어가 없다.")
    messages = ["\n".join(head)]
    messages += [_card_message(c, by_run.get(str(c["run_id"])), base) for c in cards]
    messages += [_idea_message(i, base) for i in new_ideas if i["run_id"] not in run_ids]
    return {"messages": messages, "text": "\n\n────────\n\n".join(_plain(m) for m in messages),
            "idea_ids": [i["id"] for i in new_ideas], "since": since}


def send_digest(conn: psycopg.Connection, settings: Settings, bot: Bot, chat_id: int, now: datetime) -> dict:
    """보내고 기록한다. 같은 주에 두 번 보내지 않는다 (week 유일)."""
    d = digest(conn, settings, now)
    week = week_of(now)
    with conn.transaction():
        claimed = conn.execute("INSERT INTO digests (week, data) VALUES (%s, %s) ON CONFLICT (week) DO NOTHING "
                               "RETURNING id", (week, Jsonb({"idea_ids": d["idea_ids"], "text": d["text"]}))).fetchone()
        if not claimed:
            return {**d, "sent": False}
        for msg in d["messages"]:              # 실패하면 기록도 되돌려 다음에 다시 보낸다
            bot.send(chat_id, msg, html_mode=True)
    return {**d, "sent": True}


# ── 봇으로 아이디어 등록 ──

def idea_fields(text: str) -> dict:
    lines = [ln.strip() for ln in text.strip().splitlines()]
    lines = [ln for ln in lines if ln]
    title = lines[0][:TITLE_MAX] if lines else ""
    rest = "\n".join(lines[1:]).strip()
    return {"title": title, "problem": rest or (lines[0] if lines and len(lines[0]) > TITLE_MAX else "")}


def register_idea(conn: psycopg.Connection, text: str) -> int:
    """웹 [직접 등록]과 같다: manual 아이디어 + 검증 대기 이벤트. 분석은 부른 쪽이 돌린다."""
    fields = {**idea_fields(text), "via": "telegram"}
    with conn.transaction():
        idea_id = conn.execute("INSERT INTO ideas (source, data) VALUES ('manual', %s) RETURNING id",
                               (Jsonb(fields),)).fetchone()[0]
        conn.execute("INSERT INTO events (kind, idea_id, status, data) VALUES ('validate', %s, 'pending', %s)",
                     (idea_id, Jsonb({"reason": "manual", "via": "telegram"})))
    return idea_id


def handle_update(conn: psycopg.Connection, upd: dict, chat_id: int) -> tuple[int | None, str | None]:
    """업데이트 1건을 처리한다. (등록한 idea_id, 답장 글). 이미 처리했거나 다른 채팅이면 (None, None)."""
    msg = upd.get("message") or {}
    from_chat = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    with conn.transaction():
        fresh = conn.execute("INSERT INTO telegram_updates (update_id, chat_id) VALUES (%s, %s) "
                             "ON CONFLICT DO NOTHING RETURNING update_id", (upd["update_id"], from_chat)).fetchone()
    if not fresh:
        return None, None
    note, idea_id, reply = None, None, None
    if from_chat != chat_id:
        note = "다른 채팅"
    elif not text:
        note, reply = "글 아님", "글로 보내 주면 아이디어로 등록한다.\n\n" + HELP
    elif text.startswith("/"):
        note, reply = "명령", HELP
    else:
        idea_id = register_idea(conn, text)
        reply = f"등록함: {idea_fields(text)['title']}\n내 DB로 분석하는 중이다 (1분 안팎). 끝나면 보낸다."
    conn.execute("UPDATE telegram_updates SET idea_id = %s, data = %s WHERE update_id = %s",
                 (idea_id, Jsonb({"note": note} if note else {}), upd["update_id"]))
    return idea_id, reply


def next_offset(conn: psycopg.Connection) -> int | None:
    last = conn.execute("SELECT max(update_id) FROM telegram_updates").fetchone()[0]
    return last + 1 if last is not None else None


def analysis_text(conn: psycopg.Connection, idea_id: int, base_url: str = "") -> str:
    """분석 줄글을 텔레그램용 평문으로: [C id]는 회사 이름으로 바꾼다."""
    row = conn.execute("SELECT data FROM ideas WHERE id = %s", (idea_id,)).fetchone()
    data = row[0] if row else {}
    a = data.get("analysis")
    title = data.get("title") or f"아이디어 {idea_id}"
    if not a:
        err = data.get("analysis_error")
        return f"「{title}」 분석을 못 했다" + (f": {err[:300]}" if err else "") + ". 웹에서 [다시 분석]을 누른다."
    ids = {int(m) for k, _ in ANALYSIS_SECTIONS for m in _CITE.findall(a.get(k) or "")}
    names = dict(conn.execute("SELECT id, display_name FROM companies WHERE id = ANY(%s)", (list(ids),)).fetchall()) \
        if ids else {}
    parts = [f"「{title}」 분석"]
    for key, label in ANALYSIS_SECTIONS:
        body = _CITE.sub(lambda m: f"({names.get(int(m.group(1)), '회사 ' + m.group(1))})", a.get(key) or "")
        if body.strip():
            parts += ["", f"■ {label}", body.strip()]
    if base_url:
        parts += ["", f"{base_url.rstrip('/')}/ideas/{idea_id}"]
    return "\n".join(parts)


def poll_once(connect: Callable[[], Any], bot: Bot, chat_id: int, timeout: int,
              on_idea: Callable[[int], None]) -> int:
    """getUpdates 1번 → 처리 → 답장. 처리한 업데이트 수. 롱 폴링 동안은 DB 연결을 잡지 않는다.
    connect(): DB 연결을 주는 컨텍스트 매니저 (풀의 connection)."""
    with connect() as conn:
        offset = next_offset(conn)
    ups = bot.updates(offset, timeout)
    for u in sorted(ups, key=lambda x: x["update_id"]):
        with connect() as conn:
            idea_id, reply = handle_update(conn, u, chat_id)
        if reply:
            try:
                bot.send(chat_id, reply)
            except TelegramError as e:
                log.warning("텔레그램 답장 실패: %s", e)
        if idea_id:
            on_idea(idea_id)
    return len(ups)
