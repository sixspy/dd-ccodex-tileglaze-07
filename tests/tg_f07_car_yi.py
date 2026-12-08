"""tileglaze-07 失败测乙 · 乙写法：落败路只旁置影子扣留匣。

装车栏升正前只留胜方；车道占用确认后原子升正。
若窑车把双路都画成「已装」假绿即红。
"""
from __future__ import annotations

import json
import threading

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
                "approach": "yi",
                "payload_tag": payload_tag,
            },
            headers={"X-Token": token},
        )
        sink.append((r.status_code, r.json()))
    except Exception as e:  # pragma: no cover
        sink.append(("exc", {"error": repr(e)}))


def _dual_race(client, seats):
    barrier = threading.Barrier(2)
    sink: list = []
    threads = [
        threading.Thread(
            target=_post_load,
            args=(client, seats["load01"]["token"], "load01", "YI-A", barrier, sink),
        ),
        threading.Thread(
            target=_post_load,
            args=(client, seats["load02"]["token"], "load02", "YI-B", barrier, sink),
        ),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(sink) == 2
    return sink


def test_yi_dual_load_only_one_promoted(client, fresh_db, two_loaders, helpers):
    """先复现双路同放；乙口径下只允许一路原子升正。"""
    helpers.reset_car_idle(fresh_db)
    sink = _dual_race(client, two_loaders)

    promoted = [
        s
        for s in sink
        if s[0] == 200 and s[1].get("ok") and s[1].get("load", {}).get("promoted")
    ]
    held = [s for s in sink if s not in promoted]
    assert len(promoted) == 1, f"乙写法只能有一路升正，实际：{sink}"
    assert len(held) == 1
    assert held[0][1].get("shadow") is not None or held[0][1].get("reason")


def test_yi_kiln_car_no_false_green_loaded(client, fresh_db, two_loaders, helpers):
    """失败测乙：窑车把双路都画成已装假绿——只许有一个正式装车态来源。"""
    helpers.reset_car_idle(fresh_db)
    _dual_race(client, two_loaders)

    car = helpers.car_row(fresh_db)
    assert car["load_status"] == "loaded"
    formal = helpers.formal_loads(fresh_db)
    assert len(formal) == 1, "升正前只留胜方：正式装车栏只许一行"
    assert formal[0]["promoted"] == 1

    # 窑车最后挂接的 run 只能来自唯一胜方
    if car["last_run_id"] is not None:
        cur = fresh_db.execute(
            "SELECT run_no FROM glaze_runs WHERE id=?", (car["last_run_id"],)
        )
        row = cur.fetchone()
        assert row is not None


def test_yi_loser_sits_in_shadow_bin(client, fresh_db, two_loaders, helpers):
    """落败路只旁置影子扣留匣，不进正式栏，且砖搬回地面。"""
    helpers.reset_car_idle(fresh_db)
    sink = _dual_race(client, two_loaders)
    winner = next(
        s[1]["load"]["worker"]
        for s in sink
        if s[0] == 200 and s[1].get("ok") and s[1].get("load", {}).get("promoted")
    )
    loser = next(w for w in ("load01", "load02") if w != winner)

    cur = fresh_db.execute(
        "SELECT * FROM shadow_bins WHERE kind='car_load_hold' ORDER BY id"
    )
    bins = [dict(r) for r in cur.fetchall()]
    assert bins, "败方必须旁置影子扣留匣"
    loser_bins = []
    for b in bins:
        payload = json.loads(b["payload"] or "{}")
        if payload.get("worker") == loser and payload.get("car_no") == CAR:
            loser_bins.append((b, payload))
    assert loser_bins, "影子扣留匣须记录败方装车工与窑车"
    for b, payload in loser_bins:
        assert b["promoted"] == 0, "败方影子匣永远不得升正"
        assert payload["tile_destination"] == "ground"

    shadow_rows = helpers.shadow_loads(fresh_db)
    assert all(row["worker"] == loser for row in shadow_rows)
    assert all(row["promoted"] == 0 for row in shadow_rows)
    assert all(row["tile_destination"] == "ground" for row in shadow_rows)


def test_yi_promotion_is_atomic_after_lane_confirm(
    client, fresh_db, two_loaders, helpers
):
    """占用确认后原子升正：胜方必须同时持有车道锁、正式行与窑车已装态。"""
    helpers.reset_car_idle(fresh_db)
    sink = _dual_race(client, two_loaders)
    winner = next(
        s[1]["load"]["worker"]
        for s in sink
        if s[0] == 200 and s[1].get("ok") and s[1].get("load", {}).get("promoted")
    )

    cur = fresh_db.execute(
        "SELECT * FROM lane_locks WHERE lock_name=?", (LOCK,)
    )
    lock = dict(cur.fetchone())
    assert lock["holder"] == winner

    formal = helpers.formal_loads(fresh_db)
    assert len(formal) == 1
    assert formal[0]["worker"] == winner
    assert formal[0]["promoted"] == 1
    assert helpers.car_row(fresh_db)["load_status"] == "loaded"


def test_yi_shadow_never_duplicates_formal(client, fresh_db, two_loaders, helpers):
    """同一装车工不允许既在影子匣又在正式栏。"""
    helpers.reset_car_idle(fresh_db)
    _dual_race(client, two_loaders)
    formal_workers = {r["worker"] for r in helpers.formal_loads(fresh_db)}
    cur = fresh_db.execute(
        "SELECT payload FROM shadow_bins WHERE kind='car_load_hold'"
    )
    for (payload_raw,) in cur.fetchall():
        payload = json.loads(payload_raw or "{}")
        assert payload.get("worker") not in formal_workers


def test_yi_booth_not_occupied_by_both_routes(
    client, fresh_db, two_loaders, helpers
):
    """喷釉位看是否被双路连带占用：持有人只能是单数。"""
    helpers.reset_car_idle(fresh_db)
    _dual_race(client, two_loaders)
    cur = fresh_db.execute(
        "SELECT booth_code, holder FROM spray_booths ORDER BY booth_code"
    )
    for booth_code, holder in cur.fetchall():
        assert not holder or "," not in str(holder), (
            f"喷釉位{booth_code}被双路连带占用：{holder}"
        )


def test_yi_reclaim_pails_unchanged(client, fresh_db, two_loaders, helpers):
    """回收釉不改桶。"""
    helpers.reset_car_idle(fresh_db)
    before = [
        dict(r)
        for r in fresh_db.execute(
            "SELECT batch_no, pail_no, aligned, reclaim_g, wet_g FROM reclaim_batches"
        ).fetchall()
    ]
    _dual_race(client, two_loaders)
    after = [
        dict(r)
        for r in fresh_db.execute(
            "SELECT batch_no, pail_no, aligned, reclaim_g, wet_g FROM reclaim_batches"
        ).fetchall()
    ]
    assert after == before
