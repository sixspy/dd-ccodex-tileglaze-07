"""窑段程控与升温段只读模型（窑压反馈断禁开升温段等题面参照）。"""
from __future__ import annotations

import json
from typing import Any

from backend.mes import glaze_line, kiln_cars, mutex_lane, spray_booth

ZONES = ["Z0预热", "Z1升温", "Z2保温", "Z3降温", "Z4出窑"]


class RuleError(Exception):
    """装车业务规则失败（甲口径败方）。"""

CUTS = [
    "釉浆粘度未达禁开淋釉",
    "色差样未回禁盖窑后合格",
    "喷枪未对中禁记湿釉克重",
    "窑车结批后禁改釉方点",
    "克重秤空读禁用估算顶替",
    "窑压反馈断禁开升温段",
    "同窑车双路抢装车",
    "试样砖被调度标成可售批次",
    "出窑缺粘度加色差双戳",
    "错釉须整车退回或影子扣留择一",
    "合格未盖前色差栏禁预填",
    "釉桶号跨线错挂致错源",
    "双请求抢喷釉位",
    "淋釉克重与回收釉须同笔对齐",
    "窑车未清扫禁装下一车",
]


def zone_profile(index: int) -> dict[str, Any]:
    if index < 0 or index >= len(ZONES):
        raise IndexError("zone")
    return {
        "zone": ZONES[index],
        "index": index,
        "heat_c_per_min": round(1.2 + index * 0.35, 2),
        "hold_min": 15 + index * 5,
    }


def all_profiles() -> list[dict[str, Any]]:
    return [zone_profile(i) for i in range(len(ZONES))]


def cut_text(i: int) -> str:
    return CUTS[i]


def heat_segment_guard(pressure_ok: bool, target_zone: str) -> dict[str, Any]:
    """升温段入口只读闸（正式写路径在 pressure_heat 空桩）。"""
    if target_zone not in ZONES[1:4]:
        return {"ok": True, "reason": "non_heat_segment"}
    if not pressure_ok:
        return {
            "ok": False,
            "reason": "pressure_down",
            "cut": CUTS[5],
            "message": "窑压反馈断时不得开升温段",
        }
    return {"ok": True, "reason": "pressure_ok"}


def timeline_slot(car_no: str, slot: int) -> dict[str, Any]:
    z = ZONES[slot % len(ZONES)]
    return {"car": car_no, "slot": slot, "zone": z, "eta_min": 10 + slot}


def timeline_for_car(car_no: str, slots: int = 5) -> list[dict[str, Any]]:
    return [timeline_slot(car_no, j) for j in range(slots)]


def segment_guard_for_cut(
    cut_index: int, pressure_ok: bool, viscosity: float | None
) -> dict[str, Any]:
    issues: list[str] = []
    if cut_index == 5 and not pressure_ok:
        issues.append("pressure_down")
    if cut_index == 0 and viscosity is not None and viscosity < 35:
        issues.append("visc_low")
    return {"cut": CUTS[cut_index], "ok": not issues, "issues": issues}


def _insert_load(
    conn,
    *,
    car_no: str,
    worker: str,
    approach: str,
    tile_count: int,
    ledger: str,
    promoted: int,
    returned: int,
    tile_destination: str,
    run_id: int,
    payload_tag: str | None,
) -> dict[str, Any]:
    row = conn.execute(
        """INSERT INTO car_loads(car_no, worker, tile_count, approach, ledger,
           promoted, returned, tile_destination, run_id, payload_tag, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            car_no,
            worker,
            tile_count,
            approach,
            ledger,
            promoted,
            returned,
            tile_destination,
            run_id,
            payload_tag,
            glaze_line._now(),
        ),
    )
    return dict(
        conn.execute("SELECT * FROM car_loads WHERE id=?", (row.lastrowid,)).fetchone()
    )


def _request_load_jia(
    conn, *, car_no: str, worker: str, tile_count: int, payload_tag: str | None
) -> dict[str, Any]:
    """甲写法：装车落账与车道占用放进同一数据库事务，第二路抢入整体失败。"""
    lock_name = mutex_lane.lock_name_for(car_no)
    with mutex_lane.lane_guard(lock_name):
        conn.execute("BEGIN IMMEDIATE")
        claim = mutex_lane._acquire_lane_locked(
            conn, car_no, worker, own_transaction=False
        )
        if not claim["acquired"]:
            # 锁插入失败的回滚已在 _acquire_lane_locked 内完成；
            # 败方痕（未提交）仍挂在当前事务上，与败方处置行一起提交，
            # 而正式装车行零增。此处不得再次 rollback，否则抹掉败方痕。
            run = glaze_line.open_run_for_car(
                conn, car_no, worker, commit=False
            )
            _insert_load(
                conn,
                car_no=car_no,
                worker=worker,
                tile_count=tile_count,
                approach="jia",
                ledger="rejected",
                promoted=0,
                returned=1,
                tile_destination="ground",
                run_id=run["id"],
                payload_tag=payload_tag,
            )
            conn.commit()
            raise RuleError(
                f"窑车{car_no}车道已被{claim['winner']}占用，"
                f"{worker}抢装失败，砖已搬回地面"
            )

        # 胜方：车道占用、开淋、正式落账、窑车置已装在同一事务原子提交。
        try:
            run = glaze_line.open_run_for_car(
                conn, car_no, worker, commit=False
            )
            load = _insert_load(
                conn,
                car_no=car_no,
                worker=worker,
                tile_count=tile_count,
                approach="jia",
                ledger="formal",
                promoted=1,
                returned=0,
                tile_destination="car",
                run_id=run["id"],
                payload_tag=payload_tag,
            )
            if not kiln_cars.claim_loaded(conn, car_no, run["id"]):
                raise RuleError(f"窑车{car_no}已被置为已装，{worker}装车回滚")
            spray_booth.claim_booth(conn, "SP-01", worker, commit=False)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True, "approach": "jia", "load": load, "shadow": None}


def _request_load_yi(
    conn, *, car_no: str, worker: str, tile_count: int, payload_tag: str | None
) -> dict[str, Any]:
    """乙写法：落败路只旁置影子扣留匣；占用确认后原子升正。"""
    lock_name = mutex_lane.lock_name_for(car_no)
    with mutex_lane.lane_guard(lock_name):
        # 第一步：车道占用确认，自成事务立即提交（败方在此落痕）。
        claim = mutex_lane._acquire_lane_locked(
            conn, car_no, worker, own_transaction=True
        )
        run = glaze_line.open_run_for_car(conn, car_no, worker)

        if not claim["acquired"]:
            winner = claim["winner"]
            # 影子行：不进正式装车栏，砖直接搬回地面，永不升正。
            shadow = _insert_load(
                conn,
                car_no=car_no,
                worker=worker,
                tile_count=tile_count,
                approach="yi",
                ledger="shadow",
                promoted=0,
                returned=1,
                tile_destination="ground",
                run_id=run["id"],
                payload_tag=payload_tag,
            )
            bin_payload = json.dumps(
                {
                    "car_no": car_no,
                    "worker": worker,
                    "winner": winner,
                    "tile_count": tile_count,
                    "tile_destination": "ground",
                    "reason": f"车道{lock_name}已被{winner}确认占用",
                    "payload_tag": payload_tag,
                    "at": glaze_line._now(),
                },
                ensure_ascii=False,
            )
            cur = conn.execute(
                "INSERT INTO shadow_bins(kind, payload, promoted) VALUES (?,?,0)",
                ("car_load_hold", bin_payload),
            )
            conn.commit()
            shadow_bin = dict(
                conn.execute(
                    "SELECT * FROM shadow_bins WHERE id=?", (cur.lastrowid,)
                ).fetchone()
            )
            return {
                "ok": False,
                "approach": "yi",
                "load": None,
                "shadow": shadow,
                "shadow_bin": shadow_bin,
                "reason": f"旁置影子扣留匣：{worker}落败于{winner}，砖已搬回地面",
            }

        # 第二步（胜方）：占用已确认，正式行与窑车已装态在同一事务原子升正。
        try:
            load = _insert_load(
                conn,
                car_no=car_no,
                worker=worker,
                tile_count=tile_count,
                approach="yi",
                ledger="formal",
                promoted=1,
                returned=0,
                tile_destination="car",
                run_id=run["id"],
                payload_tag=payload_tag,
            )
            if not kiln_cars.claim_loaded(conn, car_no, run["id"]):
                raise RuleError(f"窑车{car_no}已被置为已装，{worker}升正回滚")
            spray_booth.claim_booth(conn, "SP-01", worker)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True, "approach": "yi", "load": load, "shadow": None}


def request_car_load(
    conn,
    *,
    car_no: str,
    worker: str,
    approach: str,
    tile_count: int = 20,
    payload_tag: str | None = None,
) -> dict[str, Any]:
    """同窑车双路抢装车写路径：甲/乙口径独立，不混用。"""
    # 先验窑车存在，未登记直接 404（KeyError 由 API 层翻译）。
    kiln_cars.get_car(conn, car_no)
    if approach == "jia":
        return _request_load_jia(
            conn,
            car_no=car_no,
            worker=worker,
            tile_count=tile_count,
            payload_tag=payload_tag,
        )
    if approach == "yi":
        return _request_load_yi(
            conn,
            car_no=car_no,
            worker=worker,
            tile_count=tile_count,
            payload_tag=payload_tag,
        )
    raise RuleError(f"未知装车口径：{approach}")