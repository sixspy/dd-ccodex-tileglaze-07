"""tileglaze-07 失败测甲 · 甲写法：装车落账与车道占用同一数据库事务。

主链路「同窑车双路抢装车」：两名装车工同时往 K-11 放砖。
甲口径下，第二路抢入必须整体失败，正式装车行零增，败方的砖搬回地面。
"""
from __future__ import annotations

import threading

import pytest

from backend.mes import mutex_lane

CAR = "K-11"
LOCK = f"lane:{CAR}"


def _post_load(client, token, worker, payload_tag, barrier, sink):
    try:
        barrier.wait(timeout=10)
        r = client.post(
            "/api/mes/cars/load",
            json={
                "car_no": CAR,
                "worker": worker,
                "tile_count": 20,
                "approach": "jia",
                "payload_tag": payload_tag,
            },
            headers={"X-Token": token},
        )
        sink.append((r.status_code, r.json()))
    except Exception as e:  # pragma: no cover - 并发脚本自身故障需显式暴露
        sink.append(("exc", {"error": repr(e)}))


def _dual_race(client, seats):
    barrier = threading.Barrier(2)
    sink: list = []
    threads = [
        threading.Thread(
            target=_post_load,
            args=(client, seats["load01"]["token"], "load01", "JIA-A", barrier, sink),
        ),
        threading.Thread(
            target=_post_load,
            args=(client, seats["load02"]["token"], "load02", "JIA-B", barrier, sink),
        ),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(sink) == 2
    return sink


def test_jia_dual_load_only_one_wins(client, fresh_db, two_loaders, helpers):
    """先复现：两路同时把 K-11 装上车且都请求成功落账；甲口径只准一路成。"""
    helpers.reset_car_idle(fresh_db)
    sink = _dual_race(client, two_loaders)

    ok = [s for s in sink if s[0] == 200 and s[1].get("ok")]
    rejected = [s for s in sink if s[0] != 200 or not s[1].get("ok")]
    assert len(ok) == 1, f"甲写法必须只留一个胜方，实际：{sink}"
    assert len(rejected) == 1
    assert rejected[0][1].get("error") or rejected[0][1].get("reason")


def test_jia_formal_ledger_zero_growth_on_loser(
    client, fresh_db, two_loaders, helpers
):
    """失败测甲：窑车调度服务让两笔装车都留下即红——正式装车行必须零增。"""
    helpers.reset_car_idle(fresh_db)
    before = len(helpers.formal_loads(fresh_db))
    _dual_race(client, two_loaders)

    formal = helpers.formal_loads(fresh_db)
    assert len(formal) - before == 1, "甲口径事务回滚：正式装车行只许增加一笔"
    workers = {row["worker"] for row in formal}
    assert workers <= {"load01", "load02"}
    assert helpers.car_row(fresh_db)["load_status"] == "loaded"


def test_jia_loser_tiles_back_to_ground(client, fresh_db, two_loaders, helpers):
    """败方的砖要搬回地面，不能留在车上：败方留一条 returned 痕迹且无正式行。"""
    helpers.reset_car_idle(fresh_db)
    sink = _dual_race(client, two_loaders)

    winner = next(s[1]["load"]["worker"] for s in sink if s[0] == 200 and s[1].get("ok"))
    loser = next(w for w in ("load01", "load02") if w != winner)

    cur = fresh_db.execute(
        "SELECT * FROM car_loads WHERE car_no=? AND worker=? ORDER BY id",
        (CAR, loser),
    )
    loser_rows = [dict(r) for r in cur.fetchall()]
    assert loser_rows, "败方必须留下处置痕迹"
    assert all(row["ledger"] != "formal" for row in loser_rows), "败方不得进正式装车栏"
    assert all(row["tile_destination"] == "ground" for row in loser_rows), (
        "败方的砖必须搬回地面"
    )
    assert all(row["returned"] == 1 for row in loser_rows)

    formal = helpers.formal_loads(fresh_db)
    assert {row["worker"] for row in formal} == {winner}
    # 车上砖数只来自胜方一摞
    onboard = sum(row["tile_count"] for row in formal)
    assert onboard == 20


def test_jia_mutex_mark_records_loser(client, fresh_db, two_loaders, helpers):
    """争用失败须在互斥车道服务留败方记录（甲口径同样落痕）。"""
    helpers.reset_car_idle(fresh_db)
    sink = _dual_race(client, two_loaders)
    winner = next(s[1]["load"]["worker"] for s in sink if s[0] == 200 and s[1].get("ok"))

    marks = mutex_lane.locks_for_car(fresh_db, CAR)
    assert marks, "互斥车道服务没有败方记录"
    mark = marks[0]
    assert mark["lock_name"] == LOCK
    assert mark["winner"] == winner
    assert mark["loser"] in ("load01", "load02")
    assert mark["loser"] != winner


@pytest.mark.parametrize("booth", ["SP-01", "SP-02"])
def test_jia_spray_booth_not_double_held(
    client, fresh_db, two_loaders, helpers, booth
):
    """喷釉位不得被双路连带占用：每一路占用都走同一互斥口径。"""
    helpers.reset_car_idle(fresh_db)
    _dual_race(client, two_loaders)
    cur = fresh_db.execute(
        "SELECT holder FROM spray_booths WHERE booth_code=?", (booth,)
    )
    holder = cur.fetchone()[0]
    assert not holder or "," not in str(holder), "喷釉位不得出现双持有人"


def test_jia_no_duplicate_glaze_run_for_same_car(
    client, fresh_db, two_loaders, helpers
):
    """淋釉批次不该出现两笔同车开淋（只计本流程新增，种子批次除外）。"""
    helpers.reset_car_idle(fresh_db)
    _dual_race(client, two_loaders)
    cur = fresh_db.execute(
        """SELECT COUNT(*) FROM glaze_runs
           WHERE car_no=? AND status != 'closed' AND run_no LIKE 'TG-F07-%'""",
        (CAR,),
    )
    assert cur.fetchone()[0] <= 1


def test_jia_reclaim_pail_untouched(client, fresh_db, two_loaders, helpers):
    """回收釉不改桶：抢装车前后回收桶号/对齐态保持。"""
    helpers.reset_car_idle(fresh_db)
    before = [
        dict(r)
        for r in fresh_db.execute(
            "SELECT batch_no, pail_no, aligned FROM reclaim_batches ORDER BY id"
        ).fetchall()
    ]
    _dual_race(client, two_loaders)
    after = [
        dict(r)
        for r in fresh_db.execute(
            "SELECT batch_no, pail_no, aligned FROM reclaim_batches ORDER BY id"
        ).fetchall()
    ]
    assert after == before
