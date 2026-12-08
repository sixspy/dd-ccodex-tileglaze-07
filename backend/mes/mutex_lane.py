"""装车/喷釉位争用痕（只读列出 + 简化 race 记录）。"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

LANE_LOCK_PREFIX = "lane:"

# 单进程内每把车道锁一把线程闸（uvicorn 单容器部署）。
_lane_guards: dict[str, threading.Lock] = {}
_guards_guard = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def lock_name_for(car_no: str) -> str:
    return f"{LANE_LOCK_PREFIX}{car_no}"


def lane_guard(lock_name: str) -> threading.Lock:
    with _guards_guard:
        guard = _lane_guards.get(lock_name)
        if guard is None:
            guard = threading.Lock()
            _lane_guards[lock_name] = guard
        return guard


def acquire_lane(
    conn: sqlite3.Connection,
    car_no: str,
    worker: str,
    *,
    own_transaction: bool = True,
) -> dict[str, Any]:
    """原子占道（公开入口，自行加车道线程闸）。

    own_transaction=True（乙口径）：占道自成事务并立即提交，先于后续装车。
    own_transaction=False（甲口径）：由调用方持有事务与车道闸，车道占用与
    装车落账在同一数据库事务内提交；抢入失败回滚并记录败方，再交调用方处理。
    """
    with lane_guard(lock_name_for(car_no)):
        return _acquire_lane_locked(conn, car_no, worker, own_transaction)


def _acquire_lane_locked(
    conn: sqlite3.Connection,
    car_no: str,
    worker: str,
    own_transaction: bool,
) -> dict[str, Any]:
    """调用方必须已持有该车的 lane_guard。"""
    lock_name = lock_name_for(car_no)
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            conn.execute(
                "INSERT INTO lane_locks(lock_name, holder, created_at) VALUES (?,?,?)",
                (lock_name, worker, _now()),
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            row = conn.execute(
                "SELECT holder FROM lane_locks WHERE lock_name=?", (lock_name,)
            ).fetchone()
            winner = row["holder"] if row else worker
            record_race(
                conn, lock_name, winner, worker, commit=own_transaction
            )
            return {
                "acquired": False,
                "lock": lock_name,
                "holder": winner,
                "winner": winner,
                "loser": worker,
                "recorded": True,
            }
        if own_transaction:
            conn.commit()
    except Exception:
        if own_transaction:
            conn.rollback()
        raise
    return {"acquired": True, "lock": lock_name, "holder": worker}


def record_race(
    conn: sqlite3.Connection,
    lock_name: str,
    winner: str,
    loser: str,
    commit: bool = True,
) -> dict[str, Any]:
    conn.execute(
        """INSERT INTO mutex_marks(lock_name, winner, loser, created_at)
        VALUES (?,?,?,?)""",
        (lock_name, winner, loser, _now()),
    )
    if commit:
        conn.commit()
    return {"lock": lock_name, "winner": winner, "loser": loser, "recorded": True}


def recent(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT * FROM mutex_marks ORDER BY id DESC LIMIT ?", (limit,)
    )
    return [{**dict(r), "recorded": True} for r in cur.fetchall()]


def locks_for_car(conn: sqlite3.Connection, car_no: str) -> list[dict[str, Any]]:
    like = f"%{car_no}%"
    cur = conn.execute(
        "SELECT * FROM mutex_marks WHERE lock_name LIKE ? ORDER BY id DESC LIMIT 20",
        (like,),
    )
    return [{**dict(r), "recorded": True} for r in cur.fetchall()]


def locks_for_booth(conn: sqlite3.Connection, booth: str) -> list[dict[str, Any]]:
    like = f"%{booth}%"
    cur = conn.execute(
        "SELECT * FROM mutex_marks WHERE lock_name LIKE ? ORDER BY id DESC LIMIT 20",
        (like,),
    )
    return [{**dict(r), "recorded": True} for r in cur.fetchall()]