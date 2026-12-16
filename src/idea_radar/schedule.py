"""스케줄러 (DESIGN §9 "배포·상시 운영", 2026-12-16): launchd·cron 없이도 정해 둔 시각에 회차와 수집을 돌린다.

- settings.yaml `schedule`: tz, cycle_at("06:00"), collect_often_hours([2, 10, 14, 18, 22]).
- 명령은 하위 프로세스로 돌린다 (`python -m idea_radar.cli cycle`). 한 회차가 죽거나 메모리를 남겨도 스케줄러는 산다.
- 회차와 수집이 겹치지 않는 것은 명령 쪽 DB 잠금(db.run_lock)이 맡는다.
- 꺼져 있던 동안 지난 시각은 몰아서 돌리지 않는다. 다음 시각을 기다린다.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from datetime import datetime, time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

DEFAULTS = {"tz": "Asia/Seoul", "cycle_at": "06:00", "collect_often_hours": [2, 10, 14, 18, 22]}
JOBS = {"cycle": ["cycle"], "collect": ["collect", "--often"]}


def config(raw: dict | None) -> dict:
    cfg = {**DEFAULTS, **(raw or {})}
    hh, mm = (int(x) for x in str(cfg["cycle_at"]).split(":"))
    hours = sorted({int(h) for h in cfg.get("collect_often_hours") or []})
    if not (0 <= hh < 24 and 0 <= mm < 60) or any(not 0 <= h < 24 for h in hours):
        raise ValueError(f"schedule 시각이 잘못됐다: {cfg}")
    return {"tz": ZoneInfo(cfg["tz"]), "cycle_at": time(hh, mm), "collect_hours": hours}


def next_job(now: datetime, cfg: dict) -> tuple[datetime, str]:
    """now(시간대 있음) 뒤에 오는 가장 이른 (시각, 작업). 같은 시각이면 회차가 먼저다 (회차가 그 소스도 수집한다)."""
    local = now.astimezone(cfg["tz"])
    cands: list[tuple[datetime, int, str]] = []
    for day in (0, 1):
        d = local.date() + timedelta(days=day)
        cands.append((datetime.combine(d, cfg["cycle_at"], cfg["tz"]), 0, "cycle"))
        cands += [(datetime.combine(d, time(h), cfg["tz"]), 1, "collect") for h in cfg["collect_hours"]]
    at, _, job = min(c for c in cands if c[0] > local)
    return at, job


def run_job(job: str) -> int:
    cmd = [sys.executable, "-m", "idea_radar.cli", *JOBS[job]]
    log.info("시작: %s", " ".join(JOBS[job]))
    rc = subprocess.run(cmd, check=False).returncode
    log.info("끝: %s (종료 코드 %d)", " ".join(JOBS[job]), rc)
    return rc


def run_forever(raw: dict | None, *, run_now: bool = False, stop: threading.Event | None = None,
                runner: Callable[[str], int] = run_job, clock: Callable[[], datetime] | None = None) -> None:
    cfg = config(raw)
    stop = stop or threading.Event()
    clock = clock or (lambda: datetime.now(cfg["tz"]))
    if run_now:
        runner("cycle")
    last: datetime | None = None
    while not stop.is_set():
        at, job = next_job(clock() if last is None else max(clock(), last), cfg)
        log.info("다음: %s %s", at.strftime("%Y-%m-%d %H:%M %Z"), job)
        while not stop.is_set():
            wait = (at - clock()).total_seconds()
            if wait <= 0:
                break
            stop.wait(min(wait, 300))      # 시계가 건너뛰어도(잠자기·시간 맞춤) 5분 안에 다시 잰다
        if stop.is_set():
            return
        runner(job)
        last = at
