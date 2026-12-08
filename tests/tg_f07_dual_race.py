"""tileglaze-07 争用失败测 · 互斥车道服务在双夹同时落下时必须留败方记录。

并覆盖五页口径：
1. 窑车页先看装车态；2. 喷釉位看是否被双路连带占用；
3. 淋釉批次不该出现两笔同车开淋；4. 回收釉不改桶；5. 登录看两名装车工的席位。
"""
from __future__ import annotations

import threading

import pytest

from backend.mes import mutex_lane

CAR = "K-11"
LOCK = f"lane:{CAR}"


def _fire(client, token, worker, approach, barrier, sink):
    try:
        barrier.wait(timeout=10)
        r = client.post(
            "/api/mes/cars/load",
            json={
                "car_no": CAR,
                "worker": worker,
                "tile_count": 20,
                "approach": approach,
                "payload_tag": f"RACE-{approach}-{worker}",
            },
            headers={"X-Token": token},
        )
        sink.append((r.status_code, r.json()))
    except Exception as e:  # pragma: no cover
        sink.append(("exc", {"error": repr(e)}))


@pytest.mark.parametrize("approach", ["jia", "yi"])
def test_mutex_service_records_loser_on_dual_clamp(
    client, fresh_db, two_loaders, helpers, approach
):
    """争用失败测：互斥车道服务在双夹同时落下时没有败方记录即红。"""
    helpers.reset_car_idle(fresh_db)
    barrier = threading.Barrier(2)
    sink: list = []
    threads = [
        threading.Thread(
            target=_fire,
            args=(client, two_loaders["load01"]["token"], "load01", approach, barrier, sink),
        ),
        threading.Thread(
            target=_fire,
            args=(client, two_loaders["load02"]["token"], "load02", approach, barrier, sink),
        ),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(sink) == 2

    marks = mutex_lane.locks_for_car(fresh_db, CAR)
    assert marks, "互斥车道服务在双夹同时落下时没有败方记录"
    mark = marks[0]
    assert mark["lock_name"] == LOCK
    assert mark["winner"] in ("load01", "load02")
    assert mark["loser"] in ("load01", "load02")
    assert mark["winner"] != mark["loser"]
    assert mark["recorded"] is True

    # 锁仍被胜方持有，且只有一把车道锁
    lock_row = fresh_db.execute(
        "SELECT COUNT(*) FROM lane_locks WHERE lock_name=?", (LOCK,)
    ).fetchone()[0]
    assert lock_row == 1


def test_mutex_acquire_is_serialized(fresh_db, helpers):
    """互斥车道服务单元口径：同锁第二拿必败，且败方被记录。"""
    helpers.reset_car_idle(fresh_db)
    first = mutex_lane.acquire_lane(fresh_db, CAR, "load01")
    assert first["acquired"] is True
    second = mutex_lane.acquire_lane(fresh_db, CAR, "load02")
    assert second["acquired"] is False
    assert second["winner"] == "load01"
    assert second["loser"] == "load02"

    marks = mutex_lane.locks_for_car(fresh_db, CAR)
    assert marks[0]["loser"] == "load02"


@pytest.mark.parametrize("approach", ["jia", "yi"])
class TestFivePageInvariants:
    def test_page1_car_load_state_single_source(
        self, client, fresh_db, two_loaders, helpers, approach
    ):
        """页一 · 窑车：装车态只能有唯一胜方来源，禁假绿。"""
        helpers.reset_car_idle(fresh_db)
        barrier = threading.Barrier(2)
        sink: list = []
        threads = [
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load01"]["token"], "load01", approach, barrier, sink),
            ),
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load02"]["token"], "load02", approach, barrier, sink),
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        car = helpers.car_row(fresh_db)
        assert car["load_status"] == "loaded"
        assert len(helpers.formal_loads(fresh_db)) == 1

        # API 窑车页同样只呈现单一装车态
        r = client.get("/api/mes/cars", headers={"X-Token": two_loaders["load01"]["token"]})
        assert r.status_code == 200
        k11 = next(c for c in r.json()["items"] if c["car_no"] == CAR)
        assert k11["load_status"] == "loaded"
        assert k11["formal_load_count"] == 1

    def test_page2_booth_not_double_occupied(
        self, client, fresh_db, two_loaders, helpers, approach
    ):
        """页二 · 喷釉位：不被双路连带占用。"""
        helpers.reset_car_idle(fresh_db)
        barrier = threading.Barrier(2)
        sink: list = []
        threads = [
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load01"]["token"], "load01", approach, barrier, sink),
            ),
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load02"]["token"], "load02", approach, barrier, sink),
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        r = client.get(
            "/api/mes/booths", headers={"X-Token": two_loaders["load01"]["token"]}
        )
        assert r.status_code == 200
        for b in r.json()["items"]:
            holder = b.get("holder") or ""
            assert "," not in holder
            assert holder.count("load0") <= 1

    def test_page3_no_two_open_runs_same_car(
        self, client, fresh_db, two_loaders, helpers, approach
    ):
        """页三 · 淋釉批次：同车开淋不得两笔。"""
        helpers.reset_car_idle(fresh_db)
        barrier = threading.Barrier(2)
        sink: list = []
        threads = [
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load01"]["token"], "load01", approach, barrier, sink),
            ),
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load02"]["token"], "load02", approach, barrier, sink),
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        r = client.get(
            f"/api/mes/runs?car={CAR}",
            headers={"X-Token": two_loaders["load01"]["token"]},
        )
        assert r.status_code == 200
        open_runs = [
            it for it in r.json()["items"] if it["status"] not in ("closed",)
        ]
        # 种子里 K-11 已有一笔 spraying 批次；新流程至多再开一笔，绝无双开
        assert len(open_runs) <= 2
        new_runs = [
            it for it in open_runs if str(it["run_no"]).startswith("TG-F07-")
        ]
        assert len(new_runs) <= 1

    def test_page4_reclaim_pails_unchanged(
        self, client, fresh_db, two_loaders, helpers, approach
    ):
        """页四 · 回收釉：不改桶。"""
        helpers.reset_car_idle(fresh_db)
        before = [
            dict(r)
            for r in fresh_db.execute(
                "SELECT batch_no, pail_no, line_code, aligned FROM reclaim_batches"
            ).fetchall()
        ]
        barrier = threading.Barrier(2)
        sink: list = []
        threads = [
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load01"]["token"], "load01", approach, barrier, sink),
            ),
            threading.Thread(
                target=_fire,
                args=(client, two_loaders["load02"]["token"], "load02", approach, barrier, sink),
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        after = [
            dict(r)
            for r in fresh_db.execute(
                "SELECT batch_no, pail_no, line_code, aligned FROM reclaim_batches"
            ).fetchall()
        ]
        assert after == before

    def test_page5_two_loader_seats_distinct(
        self, client, fresh_db, two_loaders, helpers, approach
    ):
        """页五 · 登录：两名装车工各有独立席位，令牌互不相同且都可写。"""
        t1 = two_loaders["load01"]["token"]
        t2 = two_loaders["load02"]["token"]
        assert t1 != t2
        for name, token in two_loaders.items():
            assert token["user"]["username"] == name
            assert token["user"]["role"] != "viewer"
        helpers.reset_car_idle(fresh_db)
        # 两个席位都能独立完成一次（串行）装车，证明席位本身都有效
        r1 = client.post(
            "/api/mes/cars/load",
            json={"car_no": CAR, "worker": "load01", "approach": approach},
            headers={"X-Token": t1},
        )
        assert r1.status_code == 200 and r1.json().get("ok")
        helpers.reset_car_idle(fresh_db)
        fresh_db.execute("DELETE FROM lane_locks WHERE lock_name=?", (LOCK,))
        fresh_db.execute("DELETE FROM mutex_marks WHERE lock_name=?", (LOCK,))
        fresh_db.commit()
        r2 = client.post(
            "/api/mes/cars/load",
            json={"car_no": CAR, "worker": "load02", "approach": approach},
            headers={"X-Token": t2},
        )
        assert r2.status_code == 200 and r2.json().get("ok")
