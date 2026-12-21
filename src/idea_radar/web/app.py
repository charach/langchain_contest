"""웹 화면 (DESIGN §7): 카드 · 내 아이디어 · 승인 대기 · 기록 · 프로필.

- 시작할 때 config.setup_tracing을 먼저 부르고, 에이전트 모듈은 lifespan 안에서 불러온다.
- agent.build.infra를 한 번 열어 계속 쓴다 (Runner가 그래프를 캐시한다).
- 승인 결정은 jobs.Jobs가 백그라운드에서 Runner.decide로 처리한다.
- DB에서 온 글은 전부 Jinja 자동 이스케이프를 거친다 (기사 원문은 믿을 수 없는 데이터).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import jinja2
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .. import budget, config, countries, evals, events, fmt, judge, prefs, profile, telegram
from ..egress import Egress
from ..schemas import ExploreOutput, FeasibilityOutput, TechcheckOutput
from . import agentstate, data
from .feedback import LangSmith
from .forms import check_origin, read_form, safe_next
from .jobs import Jobs

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
KST = ZoneInfo("Asia/Seoul")
PROFILE_LABELS = {"interests": "관심 분야", "customers": "고객 유형", "not_interested": "관심 없음",
                  "skills": "기술", "directions": "후보 방향",
                  "how_i_build": "만드는 방식"}
REACTIONS = events.REACTIONS
DECISIONS = ("approve", "edit", "reject")
STEPS_CACHE_MAX = 32   # 기억해 두는 실행 수 (판단 단계)
LIST_PAGE = 40         # 길게 쌓이는 목록의 한 쪽 (카드함·기록·분석 회사). 나머지는 스크롤하면 붙는다
LIST_MAX = 5000        # ?n= 상한 (JS 없이 [더 보기]로 늘릴 때)


# ── 템플릿 도우미 ──

def _kst(dt: Any, fmt: str = "%m-%d %H:%M") -> str:
    if dt is None:
        return ""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return dt
    if dt.tzinfo is not None:
        dt = dt.astimezone(KST)
    return dt.strftime(fmt)


def _usd(v: Any, digits: int = 2) -> str:
    try:
        return f"${float(v or 0):,.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def _num(v: Any) -> str:
    try:
        return f"{int(v or 0):,}"
    except (TypeError, ValueError):
        return "-"


def _safe_url(u: Any) -> str | None:
    """링크로 걸 수 있는 주소만 (http·https). javascript: 같은 것은 막는다."""
    if not isinstance(u, str):
        return None
    try:
        p = urlsplit(u.strip())
    except ValueError:
        return None
    return u.strip() if p.scheme in ("http", "https") and p.netloc else None


def _host(u: Any) -> str:
    try:
        return urlsplit(u).netloc.removeprefix("www.") if isinstance(u, str) else ""
    except ValueError:
        return ""


def _elapsed(end: Any, start: Any) -> str:
    """두 시각 사이 (m:ss). 시각이 없으면 빈칸."""
    def parse(v):
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v)
            except ValueError:
                return None
        return v if isinstance(v, datetime) else None
    a, b = parse(end), parse(start)
    if a is None or b is None or (a.tzinfo is None) != (b.tzinfo is None):
        return ""
    secs = max(0, int((a - b).total_seconds()))
    return f"{secs // 60}:{secs % 60:02d}"


def _kfmt(v: Any) -> str:
    """토큰 수를 41.2k처럼."""
    try:
        x = int(v or 0)
    except (TypeError, ValueError):
        return "-"
    return f"{x / 1000:.1f}k" if x >= 1000 else str(x)


LANG_NAMES = {"en": "English", "ja": "日本語", "zh": "中文", "ko": "한국어", "de": "Deutsch", "fr": "Français",
              "es": "Español"}


def _pretty(v: Any) -> str:
    return json.dumps(data.jsonable(v), ensure_ascii=False, indent=2, default=str)


def make_templates() -> Jinja2Templates:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(HERE / "templates")), autoescape=True,
                             trim_blocks=True, lstrip_blocks=True, undefined=jinja2.ChainableUndefined)
    env.filters.update(country=countries.name, kst=_kst, usd=_usd, num=_num, amount=fmt.amount, brief_md=fmt.brief_markdown, safe_url=_safe_url, host=_host, pretty=_pretty,
                       elapsed=_elapsed, kfmt=_kfmt)
    env.globals.update(ACTION_LABEL=data.ACTION_LABEL, TASK_LABEL=data.TASK_LABEL, QUIET_ACTIONS=data.QUIET_ACTIONS,
                       VERDICT_CLASS=data.VERDICT_CLASS, UNDECIDED_TITLE=data.UNDECIDED_TITLE, memo_verdict_text=judge.memo_verdict,
                       memo_core_feasible=judge.core_feasible,
                       ACTION_KIND_LABEL=data.ACTION_KIND_LABEL, STATUS_LABEL=data.STATUS_LABEL,
                       IDEA_FIELDS=data.IDEA_FIELDS, REACTIONS=REACTIONS, PROFILE_LABELS=PROFILE_LABELS,
                       CARD_STATUS=data.CARD_STATUS, KR_VALUES=data.KR_VALUES, INSIGHT_KINDS=data.INSIGHT_KINDS, CARD_TYPES=data.CARD_TYPES,
                       SOURCE_HEALTH_LABEL=data.SOURCE_HEALTH_LABEL, card_status=data.card_status,
                       card_kinds=data.card_kinds, card_kr=data.card_kr, card_korea=data.card_korea, card_type=data.card_type, qs=_qs, LANG_NAMES=LANG_NAMES)
    return Jinja2Templates(env=env)


def _qs(base: dict, **over: Any) -> str:
    """현재 필터에 몇 개만 바꾼 쿼리 문자열 (빈 값은 뺀다)."""
    merged = {**base, **over}
    q = urlencode({k: v for k, v in merged.items() if v not in (None, "", False)})
    return f"?{q}" if q else ""


def _window(total: int, n: int, offset: int, part: bool, want: int | None = None) -> tuple[int, int]:
    """(시작, 끝). 조각이면 offset부터 한 쪽, 페이지면 처음부터 n줄 (고른 줄 want가 뒤에 있으면 거기까지)."""
    if part:
        start = max(0, offset)
        return start, min(total, start + LIST_PAGE)
    n = max(LIST_PAGE, min(n or LIST_PAGE, LIST_MAX))
    if want is not None and want >= n:
        n = (want // LIST_PAGE + 1) * LIST_PAGE
    return 0, min(total, n)


def _more(path: str, params: dict, part: str, end: int, total: int, cols: int = 0) -> dict | None:
    """다음 쪽 표시: next = 조각 주소, full = JS 없이 여는 더 긴 페이지."""
    if end >= total:
        return None
    return {"next": path + _qs(params, part=part, offset=end), "full": path + _qs(params, n=end + LIST_PAGE),
            "left": total - end, "cols": cols}


def _redirect(path: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    base, _, frag = path.partition("#")
    q = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
    if q:
        base += ("&" if "?" in base else "?") + q
    return RedirectResponse(base + (f"#{frag}" if frag else ""), status_code=303)


# ── 앱 ──

def create_app(settings: config.Settings | None = None, open_infra: bool = True) -> FastAPI:
    settings = settings or config.load()
    tracing = config.setup_tracing(settings)          # langsmith가 환경 변수를 읽기 전에
    templates = make_templates()
    # 자동 승인 모드(기본)에서는 승인 대기 메뉴·승인 버튼·승인 상태 필터를 그리지 않는다 (DESIGN §2 공통 규칙)
    templates.env.globals["manual_approval"] = not settings["agent"].get("auto_approve", True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from ..agent.build import infra           # setup_tracing 뒤에 불러온다
        from ..agent.runner import Runner
        ls = LangSmith(settings["agent"]["langsmith_project"], tracing)
        ls.resolve_async()
        with infra(settings) as inf:
            runner = Runner(settings, inf)
            app.state.inf = inf
            app.state.runner = runner
            app.state.ls = ls
            app.state.jobs = Jobs(runner.decide, ls.send_decision)
            app.state.forcer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="force")
            tg_stop = threading.Event()
            if telegram.keys(settings):
                threading.Thread(target=telegram_loop, args=(tg_stop,), name="telegram", daemon=True).start()
            try:
                yield
            finally:
                app.state.jobs.shutdown()
                tg_stop.set()
                app.state.forcer.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="아이디어 레이더", lifespan=lifespan if open_infra else None,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    app.state.settings = settings
    app.state.tracing = tracing

    def conn():
        return app.state.inf.app_pool.connection()

    # ── 카드로 강제: 침묵·보류된 탐색을 다시 돌린다 (DESIGN §2 ①). 한 번에 하나씩 ──
    forcing: dict[int, float] = {}          # 원래 실행 id → 시작 시각
    forcing_lock = threading.Lock()

    def queue_force(run_id: int, company_id: int) -> bool:
        with forcing_lock:
            if run_id in forcing:
                return False
            forcing[run_id] = time.time()

        def work():
            try:
                app.state.runner.start_explore(company_id, forced_from=run_id)
            except Exception:  # noqa: BLE001 — 실패한 실행은 기록 화면에 오류로 남는다
                log.exception("실행 %s 카드로 강제 실패", run_id)
            finally:
                with forcing_lock:
                    forcing.pop(run_id, None)
        app.state.forcer.submit(work)
        return True

    # ── 텔레그램 (DESIGN §2 ⑤): 봇 받기 + 월요일 09:00 주간 소식. 키가 있을 때만 ──
    def telegram_loop(stop: threading.Event) -> None:
        token, chat_id = telegram.keys(settings)
        t = settings.raw.get("telegram", {})
        base = t.get("base_url") or ""
        with Egress(settings) as eg:
            bot = telegram.Bot(eg, token)

            last_check = 0.0
            log.info("텔레그램 봇 받기 시작")
            while not stop.is_set():
                try:
                    if time.time() - last_check >= 60:
                        last_check = time.time()
                        now = datetime.now(timezone.utc)
                        with conn() as c:
                            if telegram.digest_due(c, settings, now):
                                out = telegram.send_digest(c, settings, bot, chat_id, now)
                                log.info("주간 소식 보냄: 아이디어 %d개", len(out["idea_ids"]))
                    # 등록 답장은 확인과 링크뿐이다 (2026-12-13 분석 줄글 답장을 지웠다). 기술 조사는 다음 회차에 돈다
                    telegram.poll_once(conn, bot, chat_id, int(t.get("poll_timeout_sec", 10)),
                                       lambda iid: None, base)
                except Exception as e:  # noqa: BLE001 — 네트워크가 끊겨도 서버는 계속 돈다
                    log.warning("텔레그램: %s", e)
                    stop.wait(30)

    def render(request: Request, name: str, ctx: dict, status: int = 200) -> HTMLResponse:
        with conn() as c:
            counts = data.nav_counts(c)
            spent = budget.spent_last_7_days(c)
        jobs: Jobs = app.state.jobs
        ls: LangSmith = app.state.ls
        base = {
            "nav": counts, "page": name.split(".")[0],
            "spent": spent, "weekly": float(settings["llm"]["weekly_budget_usd"]),
            "jobs_active": jobs.any_active(), "active_jobs": list(jobs.active_for_runs().values()),
            "msg": request.query_params.get("msg"),
            "err": request.query_params.get("err"), "trace_url": ls.trace_url, "tracing": tracing,
        }
        return templates.TemplateResponse(request, name, {**base, **ctx}, status_code=status)

    def graph_for(task: str):
        return app.state.runner.graph(task)

    # 판단 단계는 체크포인트마다 상태를 다시 맞춰 읽어서 무겁다 (실행 하나에 수 초).
    # 마지막 체크포인트가 그대로면 결과도 같으니 기억해 두고 다시 쓴다.
    steps_cache: OrderedDict[tuple, dict] = OrderedDict()
    steps_lock = threading.Lock()

    def steps_cached(g, task: str, thread_id: str, checkpoint_id: str | None) -> dict:
        key = (task, thread_id, checkpoint_id)
        with steps_lock:
            if checkpoint_id and key in steps_cache:
                steps_cache.move_to_end(key)
                return steps_cache[key]
        val = agentstate.thread_steps(g, thread_id)
        if checkpoint_id:
            with steps_lock:
                steps_cache[key] = val
                while len(steps_cache) > STEPS_CACHE_MAX:
                    steps_cache.popitem(last=False)
        return val

    def thread_info(task: str | None, thread_id: str | None, steps: bool = False) -> dict:
        """그래프 상태 (작업 노트·판단 과정). 실패해도 화면은 뜬다."""
        out: dict[str, Any] = {"state": None, "steps": None, "error": None}
        if not task or not thread_id:
            return out
        try:
            g = graph_for(task)
            out["state"] = agentstate.thread_state(g, thread_id)
            if steps:
                out["steps"] = steps_cached(g, task, thread_id, out["state"].get("checkpoint_id"))
        except Exception as e:  # noqa: BLE001
            log.exception("thread 상태 읽기 실패: %s", thread_id)
            out["error"] = f"{type(e).__name__}: {e}"[:300]
        return out

    # ── 카드 ──

    @app.get("/", response_class=HTMLResponse)
    def cards(request: Request, status: str = "all", kind: str = "", kr: str = "", ck: str = "",
              run: int | None = None, q: str = "", n: int = LIST_PAGE, qn: int = LIST_PAGE,
              part: str = "", offset: int = 0):
        status = status if status in data.CARD_STATUS or status == "skipped" else "all"
        kind = kind if kind in data.INSIGHT_KINDS else ""
        kr = kr if kr in data.KR_VALUES else ""
        ck = ck if ck in data.CARD_TYPES else ""
        filters = {"status": "" if status == "all" else status, "ck": ck, "kind": kind, "kr": kr}

        def pick(d: dict) -> tuple[list, list]:
            pool = d["skipped"] if status == "skipped" else d["cards"]
            return data.filter_cards(pool, "all" if status == "skipped" else status, kind, kr, ck), d["quiet"]
        return card_list(request, "/", "cards", pick, filters, run, q, n, qn, part, offset,
                         {"status": status, "ck": ck, "kind": kind, "kr": kr})

    @app.get("/bookmarks", response_class=HTMLResponse)
    def bookmarks(request: Request, run: int | None = None, q: str = "", n: int = LIST_PAGE,
                  part: str = "", offset: int = 0):
        """북마크한 카드 전부 (2026-12-21 사용자 요청): 넘기기·이미 앎으로 치운 카드도 북마크면 여기 남는다."""
        def pick(d: dict) -> tuple[list, list]:
            return data.bookmarked_cards(d), []
        return card_list(request, "/bookmarks", "bookmarks", pick, {}, run, q, n, LIST_PAGE, part, offset, {})

    def card_list(request: Request, path: str, page: str, pick, filters: dict, run: int | None, q: str,
                  n: int, qn: int, part: str, offset: int, extra: dict):
        """카드함·북마크 공통: 목록(+카드가 안 된 실행)과 고른 카드 상세. path는 줄·조각 링크의 앞부분."""
        q = q.strip()[:100]
        words = data.search_words(q)
        filters = {**filters, "q": q}
        with conn() as c:
            d = data.explore_cards(c)
            shown, quiet = pick(d)
            if words:   # 서버 검색: 아직 화면에 안 붙은 줄까지 (회사 이름이 필요해 전체를 읽는다)
                names = data.companies_by_id(c, {x["company_id"] for x in shown + quiet})
                shown = [x for x in shown if data.card_matches(x, names, words)]
                quiet = [x for x in quiet if data.card_matches(x, names, words)]
            if part in ("cards", "quiet"):   # 무한 스크롤 조각
                rows_ = shown if part == "cards" else quiet
                a, b = _window(len(rows_), 0, offset, True)
                page_rows = rows_[a:b]
                return templates.TemplateResponse(request, "_more.html", {
                    **data.card_lookups(c, page_rows), "page_rows": page_rows, "filters": filters, "sel": None,
                    "base": path, "row_macro": "card_row" if part == "cards" else "quiet_row",
                    "more": _more(path, filters, part, b, len(rows_))})
            everything = d["cards"] + d["skipped"] + d["quiet"]
            sel = next((x for x in everything if x["run_id"] == run), None) if run else None
            sel = sel or (shown[0] if shown else None)
            idx = {x["run_id"]: i for i, x in enumerate(shown)}
            qidx = {x["run_id"]: i for i, x in enumerate(quiet)}
            _, cb = _window(len(shown), n, 0, False, idx.get(sel["run_id"]) if sel else None)
            _, qb = _window(len(quiet), qn, 0, False, qidx.get(sel["run_id"]) if sel else None)
            card_page, quiet_page = shown[:cb], quiet[:qb]
            looks = data.card_lookups(c, card_page + quiet_page + ([sel] if sel else []))
        tab_counts = {k: len(data.filter_cards(d["cards"], k)) for k in data.CARD_STATUS}
        tab_counts["skipped"] = len(d["skipped"])
        page_params = {**filters, "n": cb if cb > LIST_PAGE else None, "qn": qb if qb > LIST_PAGE else None}
        return render(request, "cards.html", {
            **d, **looks, **extra, "page": page, "base": path,
            "shown": shown, "quiet": quiet, "card_page": card_page, "quiet_page": quiet_page,
            "card_more": _more(path, {**filters, "qn": page_params["qn"]}, "cards", cb, len(shown)),
            "quiet_more": _more(path, {**filters, "n": page_params["n"]}, "quiet", qb, len(quiet)),
            "sel": sel, "q": q, "tab_counts": tab_counts, "filters": filters,
            "busy": app.state.jobs.active_for_runs(),
            "quiet_sel": bool(sel) and any(x is sel for x in d["quiet"]),
            "forcing": set(forcing),
        })

    @app.post("/cards/{run_id}/react")
    async def react(run_id: int, request: Request):
        check_origin(request)
        form = await read_form(request)
        kind = form.get("kind")
        if kind not in REACTIONS:
            raise HTTPException(400, "kind는 skip/known/bookmark")

        def work():
            with conn() as c:
                if not events.is_card_run(c, run_id):
                    raise HTTPException(404, "탐색 카드 없음")
                return events.toggle_card_reaction(c, run_id, kind, form.get("note"))[0]
        added = await run_in_threadpool(work)
        label = REACTIONS[kind]
        return _redirect(safe_next(form.get("next"), f"/?run={run_id}"),
                         msg=f"{label} 표시함" if added else f"{label} 표시를 지움")

    @app.post("/runs/{run_id}/force")
    async def force_card(run_id: int, request: Request):
        """카드가 안 된 탐색 실행(침묵·보류·검증 실패·오류)을 같은 회사로 다시 돌려 카드로 내게 한다."""
        check_origin(request)
        form = await read_form(request)
        back = safe_next(form.get("next"), f"/?run={run_id}")

        def work():
            with conn() as c:
                row = c.execute("SELECT e.company_id, r.action FROM agent_runs r JOIN events e ON e.id = r.event_id "
                                "WHERE r.id = %s AND e.kind = 'explore'", (run_id,)).fetchone()
                if not row:
                    raise HTTPException(404, "탐색 실행 없음")
                if row[1] not in data.QUIET_ACTIONS:
                    raise HTTPException(409, "카드가 안 된 실행만 카드로 강제할 수 있다")
                budget.require(c, settings["llm"]["weekly_budget_usd"], settings["agent"]["estimate_usd"]["explore"],
                               "카드로 강제")
                return row[0]
        try:
            company_id = await run_in_threadpool(work)
        except budget.BudgetExceeded as e:
            return _redirect(back, err=str(e))
        queued = queue_force(run_id, company_id)
        return _redirect(back, msg="카드로 만드는 중이다 (1~2분). 끝나면 카드함에 뜬다" if queued else "이미 카드로 만드는 중이다")

    # ── 승인 결정 ──

    def _edit_args(action: dict, form: dict) -> dict:
        if form.get("args", "").strip():
            try:
                new = json.loads(form["args"])
            except json.JSONDecodeError as e:
                raise ValueError(f"JSON 형식 오류: {e}") from e
            if not isinstance(new, dict):
                raise ValueError("인자는 JSON 객체여야 한다")
        else:
            raise ValueError("고친 인자가 비어 있다")
        try:
            if action["kind"] in data.CARD_ACTION_KINDS:   # 카드 확정 (card, 예전 idea): 카드 JSON만 고친다
                ExploreOutput.model_validate(new.get("card"))
            elif action["kind"] == "memo":
                FeasibilityOutput.model_validate(new.get("memo"))
                if not isinstance(new.get("idea_id"), int):
                    raise ValueError("idea_id(정수)가 필요하다")
            elif action["kind"] == "techcheck":
                TechcheckOutput.model_validate(new.get("techcheck"))
                if not isinstance(new.get("company_id"), int):
                    raise ValueError("company_id(정수)가 필요하다")
            elif action["kind"] == "memory" and not isinstance(new.get("file_path"), str):
                raise ValueError("file_path가 필요하다")
        except ValidationError as e:
            errs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:3])
            raise ValueError(f"형식 오류: {errs}") from e
        return new

    @app.post("/actions/{action_id}/decide")
    async def decide(action_id: int, request: Request):
        check_origin(request)
        form = await read_form(request)
        nxt = safe_next(form.get("next"), "/pending")
        kind = form.get("type")
        if kind not in DECISIONS:
            return _redirect(nxt, err="결정은 승인·고쳐서 승인·거절 중 하나")
        with conn() as c:
            action = data.action_row(c, action_id)
        if not action:
            return _redirect(nxt, err=f"승인 대기 {action_id} 없음")
        if action["status"] != "proposed":
            return _redirect(nxt, err=f"이미 결정됨 ({data.STATUS_LABEL.get(action['status'], action['status'])})")
        decision: dict[str, Any] = {"type": kind}
        if kind == "reject":
            decision["message"] = form.get("message", "").strip() or "사용자가 거절함"
        elif kind == "edit":
            try:
                decision["args"] = _edit_args(action, form)
            except ValueError as e:
                return _redirect(nxt, err=f"고쳐서 승인 실패: {e}")
            if form.get("message", "").strip():
                decision["message"] = form["message"].strip()
        trace_ids = action["trace_ids"] or []
        trace_id = trace_ids[-1] if trace_ids else action["trace_id"]
        try:
            app.state.jobs.submit(action_id, action["run_id"], action["kind"], decision, trace_id)
        except ValueError as e:
            return _redirect(nxt, err=str(e))
        label = {"approve": "승인", "edit": "고쳐서 승인", "reject": "거절"}[kind]
        return _redirect(nxt, msg=f"{label}을 기록하고 에이전트를 재개하는 중")

    # ── 내 아이디어 ──

    def ideas_page(request: Request, idea_id: int | None, run: int | None, view: str = "",
                   from_run: int | None = None):
        """목록 + 고른 아이디어의 상세 (두 칸). idea_id가 없으면 맨 위 아이디어.
        from_run이 있으면 빈 [직접 등록] 칸을 열고 그 카드만 잇는다 (카드 내용은 복사하지 않는다, 2026-12-13 저녁)."""
        with conn() as c:
            rows = data.ideas_list(c)
            if idea_id is None and rows:
                idea_id = rows[0]["id"]
            d = data.idea_detail(c, idea_id) if idea_id is not None else None
            prefill = data.card_prefill(c, from_run) if from_run is not None else None
        if idea_id is not None and d is None:
            raise HTTPException(404, "아이디어 없음")
        ctx: dict[str, Any] = {"ideas": rows, "sel_id": idea_id, "detail": d is not None, "prefill": prefill,
                               "view": "trace" if view == "trace" and d is not None else "memo"}
        if d is not None:
            runs = d["runs"]
            sel = next((r for r in runs if r["id"] == run), None) if run else None
            sel = sel or next((r for r in runs if r["task"] == "validate"), None) or (runs[0] if runs else None)
            # 판단 단계(체크포인트 이력)는 추론 과정 탭에서만 읽는다. 메모 탭은 쓰지 않는데 무겁다.
            info = (thread_info(sel["task"], (sel["data"] or {}).get("thread_id"), steps=True)
                    if sel and ctx["view"] == "trace" else thread_info(None, None))
            ctx.update(d, sel=sel, thread=info, busy=app.state.jobs.active_for_runs())
        return render(request, "ideas.html", ctx)

    @app.get("/ideas", response_class=HTMLResponse)
    def ideas(request: Request, run: int | None = None, view: str = "", from_run: int | None = None):
        return ideas_page(request, None, run, view, from_run)

    def _idea_fields(form: dict) -> dict:
        out = {k: form.get(k, "").strip() for k, _ in data.IDEA_FIELDS}
        out["note"] = form.get("note", "").strip()
        return {k: v for k, v in out.items() if v}

    @app.post("/ideas")
    async def idea_create(request: Request):
        check_origin(request)
        form = await read_form(request)
        fields = _idea_fields(form)
        from_run = form.get("from_run", "")
        if not fields.get("title"):
            return _redirect(f"/ideas?from_run={from_run}#new" if from_run.isdigit() else "/ideas#new",
                             err="제목은 꼭 적어야 한다")

        def work():
            with conn() as c:
                if from_run.isdigit():   # 카드에서 가져온 것: 카드와 잇는다 (카드함에 "내 아이디어 N 보기"가 뜬다)
                    pre = data.card_prefill(c, int(from_run))
                    if pre is None:
                        raise HTTPException(409, "이미 내 아이디어로 이어진 카드이거나 카드가 아니다")
                    fields.update(from_run_id=int(from_run), card_kind=pre["card_kind"])
                return events.register_manual_idea(c, fields, via="card" if from_run.isdigit() else None)
        idea_id = await run_in_threadpool(work)
        return _redirect(f"/ideas/{idea_id}", msg="등록함. 기술 조사 대기에 넣었다")

    @app.get("/ideas/{idea_id}", response_class=HTMLResponse)
    def idea_page(idea_id: int, request: Request, run: int | None = None, view: str = ""):
        return ideas_page(request, idea_id, run, view)

    @app.post("/ideas/{idea_id}")
    async def idea_edit(idea_id: int, request: Request):
        check_origin(request)
        form = await read_form(request)
        fields = _idea_fields(form)
        if not fields.get("title"):
            return _redirect(f"/ideas/{idea_id}#edit", err="제목은 꼭 적어야 한다")

        def work():
            with conn() as c:
                n = c.execute("UPDATE ideas SET data = data || %s, updated_at = now() WHERE id = %s",
                              (Jsonb({**{k: "" for k, _ in data.IDEA_FIELDS}, "note": "", **fields}), idea_id)
                              ).rowcount
                if not n:
                    raise HTTPException(404, "아이디어 없음")
                queued = c.execute("SELECT 1 FROM events WHERE kind = 'validate' AND idea_id = %s "
                                   "AND status IN ('pending', 'running')", (idea_id,)).fetchone()
                if not queued:
                    c.execute("INSERT INTO events (kind, idea_id, status, data) VALUES ('validate', %s, 'pending', %s)",
                              (idea_id, Jsonb({"reason": "edited"})))
                return not queued
        added = await run_in_threadpool(work)
        return _redirect(f"/ideas/{idea_id}",
                         msg="고침. 다시 기술 조사하도록 대기에 넣었다" if added else "고침. 기술 조사는 이미 대기 중이다")

    @app.post("/ideas/{idea_id}/archive")
    async def idea_archive(idea_id: int, request: Request):
        """보관 ↔ 되살리기. 보관하면 감시·탐색 기준에서 빠진다 (DESIGN §2 ②)."""
        check_origin(request)
        # 되살리기 버튼은 칸이 없어 본문 없이 올 수 있다
        has_form = request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded")
        form = await read_form(request) if has_form else {}
        note = " ".join((form.get("note") or "").split())[:200]

        def work():
            with conn() as c:
                row = c.execute("UPDATE ideas SET active = NOT active, updated_at = now() WHERE id = %s "
                                "AND coalesce((data->>'candidate')::boolean, false) = false "
                                "AND NOT data ? 'retired' RETURNING active",   # 폐지한 에이전트 아이디어는 되살리지 않는다
                                (idea_id,)).fetchone()
                if row is None:
                    raise HTTPException(404, "아이디어 없음")
                if not row[0]:   # 보관하면 대기 중인 조사·감시를 끝낸다 (돌아도 start_*가 거절해 실패로만 남는다)
                    c.execute("UPDATE events SET status = 'done', data = data || '{\"cancelled\": \"보관한 아이디어\"}'::jsonb "
                              "WHERE idea_id = %s AND status IN ('pending', 'failed')", (idea_id,))
                    # 보관 기록: 이유는 이력(get_history)과 취향 정리(prefs)에 쓰인다 (DESIGN §2 ② ⑥)
                    c.execute("INSERT INTO decisions (target, target_id, kind, data) VALUES ('idea', %s, 'skip', %s) "
                              "ON CONFLICT (target, target_id, kind) DO UPDATE SET data = EXCLUDED.data, created_at = now()",
                              (idea_id, Jsonb({"note": note or None})))
                else:   # 되살리면 보관 기록을 지운다
                    c.execute("DELETE FROM decisions WHERE target = 'idea' AND target_id = %s AND kind = 'skip'", (idea_id,))
                return row[0]
        active = await run_in_threadpool(work)
        return _redirect(f"/ideas/{idea_id}", msg="되살림" if active else "보관함. 감시·탐색 기준에서 빠진다")

    # ── 승인 대기 ──

    @app.get("/pending", response_class=HTMLResponse)
    def pending(request: Request, action: int | None = None):
        with conn() as c:
            rows = data.pending_actions(c)
            jobs = app.state.jobs.recent()
            by_run = {rid: (action, verdict) for rid, action, verdict in c.execute(
                "SELECT id, action, verdict FROM agent_runs WHERE id = ANY(%s)",
                ([j.run_id for j in jobs if j.run_id is not None],))}
            results = {j.id: by_run.get(j.run_id) for j in jobs}
            decided = data.recent_decisions(c)
            matches = [((((a["data"] or {}).get("args") or {}).get("change") or {}).get("match") or {})
                       for a in rows if a["kind"] == "memo_patch"]
            tc_items = [i for a in rows if a["kind"] == "techcheck"
                        for i in data.techcheck_item_ids(((a["data"] or {}).get("args") or {}).get("techcheck"))]
            # 카드 확정 제안의 한국 비교 근거 (kr_similar 인용, 2026-12-13 저녁)
            kr_items = [k.get("item_id") for a in rows if a["kind"] in data.CARD_ACTION_KINDS
                        for k in ((((a["data"] or {}).get("args") or {}).get("card") or {}).get("novelty") or {})
                        .get("kr_similar") or [] if isinstance(k, dict)]
            items = data.items_by_id(c, [m.get("item_id") for m in matches] + tc_items + kr_items)
        groups = [(k, [a for a in rows if a["kind"] == k]) for k in data.ACTION_KIND_LABEL]
        groups += [(k, [a for a in rows if a["kind"] == k]) for k in sorted({a["kind"] for a in rows}
                                                                            - set(data.ACTION_KIND_LABEL))]
        groups = [g for g in groups if g[1]]
        ordered = [a for _, g in groups for a in g]
        sel = next((a for a in ordered if a["id"] == action), None) if action else None
        sel = sel or (ordered[0] if ordered else None)
        return render(request, "pending.html", {
            "actions": rows, "groups": groups, "sel": sel, "jobs": jobs, "job_results": results,
            "decided": decided, "items": items, "busy": app.state.jobs.active_for_runs()})

    # ── 기록 ──

    @app.get("/runs", response_class=HTMLResponse)
    def runs(request: Request, task: str = "", run: int | None = None, q: str = "", n: int = LIST_PAGE,
             part: str = "", offset: int = 0):
        task = task if task in data.TASK_LABEL else ""
        q = q.strip()[:100]
        params = {"task": task, "q": q}
        with conn() as c:
            counts = data.runs_count(c, q)
            total = counts.get(task, 0) if task else counts[""]
            if part == "runs":   # 무한 스크롤 조각
                a, b = _window(total, 0, offset, True)
                page = data.runs_list(c, task, q, a, b - a)
                return templates.TemplateResponse(request, "_more.html", {
                    "page_rows": page, "row_macro": "run_row", "task": task, "q": q, "pick": None,
                    "more": _more("/runs", params, "runs", b, total, cols=8)})
            _, b = _window(total, n, 0, False)
            shown = data.runs_list(c, task, q, 0, b)
            pick_id = run or (shown[0]["id"] if shown else None)
            picked = data.run_detail(c, pick_id) if pick_id else None
            cov = data.coverage(c)
            spent = budget.spent_last_7_days(c)
            sources = c.execute("SELECT count(*) FILTER (WHERE active), count(*) FROM sources").fetchone()
            health = data.source_health(c)
            daily = data.daily_spend(c)
        task_counts = {k: counts.get(k, 0) for k in data.TASK_LABEL} | {"": counts[""]}
        return render(request, "runs.html", {
            "runs": shown, "runs_more": _more("/runs", params, "runs", b, total, cols=8), "q": q,
            "task": task, "task_counts": task_counts, "coverage": cov,
            "pick": picked,
            "spent7": spent, "sources": sources, "health": health, "daily": daily})

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(run_id: int, request: Request):
        with conn() as c:
            d = data.run_detail(c, run_id)
        if d is None:
            raise HTTPException(404, "실행 기록 없음")
        info = thread_info(d["run"]["task"], d["data"].get("thread_id"), steps=True)
        return render(request, "run.html", {**d, "thread": info})

    # ── 분석 ──

    @app.get("/analysis", response_class=HTMLResponse)
    def analysis_page(request: Request, scope: str = "all", period: str = "all", category: str = "",
                 theme: int | None = None, customer: str = "", country: str = "", n: int = LIST_PAGE,
                 part: str = "", offset: int = 0):
        with conn() as c:
            d = data.analysis(c, scope, period, category=category, theme=theme, customer=customer, country=country)
        state = {"scope": d["scope"], "period": d["period"], "category": category, "theme": theme,
                 "customer": customer, "country": country}
        params = {k: v for k, v in state.items() if v not in (None, "", "all")}
        total = len(d["companies"])
        if part == "companies":   # 무한 스크롤 조각
            a, b = _window(total, 0, offset, True)
            return templates.TemplateResponse(request, "_more.html", {
                "page_rows": d["companies"][a:b], "row_macro": "company_row",
                "more": _more("/analysis", params, "companies", b, total, cols=7)})
        _, b = _window(total, n, 0, False)
        d["company_page"] = d["companies"][:b]
        d["companies_more"] = _more("/analysis", params, "companies", b, total, cols=7)

        def link(**over) -> str:
            """지금 조건에 over를 덮은 주소. 이미 고른 값을 다시 주면 그 조건을 푼다."""
            q = dict(state)
            for k, v in over.items():
                q[k] = None if v is not None and q.get(k) == v and k not in ("scope", "period") else v
            qs = urlencode({k: v for k, v in q.items() if v not in (None, "", "all")})
            return "/analysis" + ("?" + qs if qs else "")
        return render(request, "analysis.html", {**d, "scopes": data.ANALYSIS_SCOPES,
                                                 "periods": data.ANALYSIS_PERIODS, "link": link})

    # ── 회사 장부 ──

    @app.get("/companies", response_class=HTMLResponse)
    def companies_page(request: Request, q: str = "", rec: str = "", category: str = "", country: str = "",
                       period: str = "", mark: str = "", sort: str = "new", n: int = LIST_PAGE,
                       part: str = "", offset: int = 0):
        """모은 회사 전부를 검색·필터로 꺼내 보는 화면 (2026-12-12 사용자 요청). 줄을 누르면 소개·기사가 펼쳐진다."""
        q = q.strip()[:100]
        rec = rec if rec in data.COMPANY_RECS else ""
        period = period if period in data.COMPANY_PERIODS else ""
        mark = mark if mark in data.COMPANY_MARKS else ""
        sort = sort if sort in data.COMPANY_SORTS else "new"
        params = {"q": q, "rec": rec, "category": category, "country": country, "period": period, "mark": mark,
                  "sort": None if sort == "new" else sort}
        with conn() as c:
            d = data.companies_ledger(c, q, rec, category, country, period, mark, sort)
        total = len(d["companies"])
        if part == "rows":   # 무한 스크롤 조각
            a, b = _window(total, 0, offset, True)
            return templates.TemplateResponse(request, "_more.html", {
                "page_rows": d["companies"][a:b], "row_macro": "ledger_row", "items": d["items"],
                "web_titles": d["web_titles"], "more": _more("/companies", params, "rows", b, total)})
        _, b = _window(total, n, 0, False)
        return render(request, "companies.html", {
            **d, "page_rows": d["companies"][:b], "more": _more("/companies", params, "rows", b, total),
            "shown": total, "f": {**params, "sort": sort}, "RECS": data.COMPANY_RECS,
            "PERIODS": data.COMPANY_PERIODS, "SORTS": data.COMPANY_SORTS, "MARKS": data.COMPANY_MARKS,
            "qs": lambda **over: "/companies" + _qs(params, **over)})

    # ── 평가 라벨 (2026-12-13 사용자 요청: CSV로 붙이기 힘들다) ──

    @app.get("/eval", response_class=HTMLResponse)
    def eval_page(request: Request):
        """탐색 라벨 붙이기: data/eval/explore.csv의 회사를 소개·기사와 함께 보여 주고 카드/침묵을 고르게 한다.
        내 판단을 재는 것이라 에이전트 결과(카드 여부·탐색 기록)와 C단계 추천은 보여 주지 않는다."""
        rows = evals.label_rows("explore")
        with conn() as c:
            by_id = {r["id"]: r for r in data.companies_ledger(c, "", "", "", "", "", "", "new")["companies"]}
        items = [{"company_id": int(r["company_id"]), "label": (r.get("label") or "").strip(),
                  "co": by_id.get(int(r["company_id"])), "name": r.get("name"), "one_liner": r.get("one_liner")}
                 for r in rows]
        done = sum(1 for i in items if i["label"])
        return render(request, "eval.html", {"items": items, "done": done,
                                             "path": str(evals.EVAL_DIR / "explore.csv")})

    @app.post("/eval/explore/{company_id}")
    async def eval_label(company_id: int, request: Request):
        check_origin(request)
        form = await read_form(request)
        label = form.get("label") or ""
        try:
            await run_in_threadpool(evals.save_label, "explore", company_id, label)
        except (ValueError, KeyError, FileNotFoundError) as e:
            raise HTTPException(400, f"라벨 저장 실패: {e}") from e
        nxt = form.get("next") or ""
        return RedirectResponse(f"/eval#c{nxt or company_id}", status_code=303)

    # ── 프로필 ──

    @app.get("/profile", response_class=HTMLResponse)
    def profile_page(request: Request):
        with conn() as c:
            row = c.execute("SELECT data, updated_at FROM profile WHERE id = 1").fetchone()
            memory_actions = [a for a in data.pending_actions(c) if a["kind"] == "memory"]
            prefs_reasons = prefs.reasons(c, 200)
            prefs_last = prefs.last_run(c)
        memory, mem_error, prefs_pending = None, None, []
        try:
            memory = agentstate.read_memory(app.state.inf.store, settings["agent"]["user_id"])
            prefs_pending = prefs.pending(app.state.inf.store, settings["agent"]["user_id"])
        except Exception as e:  # noqa: BLE001
            mem_error = f"{type(e).__name__}: {e}"[:300]
        return render(request, "profile.html", {
            "profile": (row[0] if row else {}) or {}, "updated_at": row[1] if row else None,
            "fields": profile.FIELDS, "memory": memory, "mem_error": mem_error, "memory_actions": memory_actions,
            "prefs_reasons": prefs_reasons[:20], "prefs_unseen": sum(1 for r in prefs_reasons if not r["seen"]),
            "prefs_last": prefs_last, "prefs_pending": prefs_pending,
            "prefs_min_new": int(settings["prefs"].get("min_new", 2)),
        })

    @app.post("/profile/prefs/{key}")
    async def prefs_decide(key: str, request: Request):
        """사람 승인 모드에서 취향 정리가 낸 규칙을 반영하거나 버린다 (DESIGN §2 ⑥)."""
        check_origin(request)
        form = await read_form(request)
        approve = form.get("do") == "approve"

        def work():
            return prefs.decide_pending(app.state.inf.store, settings["agent"]["user_id"], key, approve)
        try:
            line = await run_in_threadpool(work)
        except ValueError as e:
            return _redirect("/profile", msg=f"반영하지 않음: {e}")
        return _redirect("/profile", msg="규칙을 메모에 더했다" if line else "규칙을 버렸다")

    @app.post("/profile")
    async def profile_save(request: Request):
        check_origin(request)
        form = await read_form(request)
        new = {k: [ln.strip() for ln in form.get(k, "").splitlines() if ln.strip()] for k in profile.FIELDS}

        def work():
            with conn() as c:
                profile.save(c, new)
        await run_in_threadpool(work)
        return _redirect("/profile", msg="프로필을 저장했다. 다음 탐색부터 반영된다")

    return app
