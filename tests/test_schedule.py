"""스케줄러 (DESIGN §9 "배포·상시 운영", 2026-12-16): 다음 시각 계산과 돌리는 순서 (하위 프로세스 없이)."""

import threading
from datetime import datetime, timedelta

import pytest

from idea_radar import schedule

CFG = schedule.config({"tz": "Asia/Seoul", "cycle_at": "06:00", "collect_often_hours": [2, 10, 22]})
KST = CFG["tz"]


def at(h, m=0, day=16):
    return datetime(2026, 12, day, h, m, tzinfo=KST)


def test_next_job():
    assert schedule.next_job(at(1, 30), CFG) == (at(2), "collect")
    assert schedule.next_job(at(2), CFG) == (at(6), "cycle")          # 바로 그 시각은 지난 것으로 본다
    assert schedule.next_job(at(6, 1), CFG) == (at(10), "collect")
    assert schedule.next_job(at(23), CFG) == (at(2, day=17), "collect")
    only = schedule.config({"cycle_at": "06:00", "collect_often_hours": []})
    assert schedule.next_job(at(7), only) == (at(6, day=17), "cycle")
    same = schedule.config({"cycle_at": "10:00", "collect_often_hours": [10]})
    assert schedule.next_job(at(9), same)[1] == "cycle"                 # 같은 시각이면 회차만


def test_bad_config():
    with pytest.raises(ValueError):
        schedule.config({"cycle_at": "25:00"})


def test_run_forever_runs_due_jobs_in_order_and_skips_missed():
    now = [at(5, 59)]
    ran: list[str] = []
    stop = threading.Event()

    def runner(job):
        ran.append(job)
        now[0] += timedelta(hours=5)          # 회차가 오래 걸려 10:00 수집 시각을 넘긴다 → 몰아서 돌리지 않는다
        if len(ran) == 2:
            stop.set()
        return 0

    real_wait = stop.wait

    def fake_wait(sec):                        # 기다리는 대신 시계를 민다
        now[0] += timedelta(seconds=sec)
        return real_wait(0)
    stop.wait = fake_wait
    schedule.run_forever({"cycle_at": "06:00", "collect_often_hours": [2, 10, 22]}, stop=stop,
                         runner=runner, clock=lambda: now[0])
    assert ran == ["cycle", "collect"] and now[0] >= at(22)


def test_run_now_runs_cycle_first():
    stop = threading.Event()
    ran: list[str] = []

    def runner(job):
        ran.append(job)
        stop.set()
        return 0
    schedule.run_forever(None, run_now=True, stop=stop, runner=runner, clock=lambda: at(3))
    assert ran == ["cycle"]
