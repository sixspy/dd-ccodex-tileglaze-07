#!/usr/bin/env python3
"""race_tg_f07_car_load.py · tileglaze-07 同窑车双路抢装车并发复现脚本。

两名装车工（load01 / load02）同时往窑车 K-11 放砖，使用线程屏障保证
双请求在同一刻发出。脚本自带独立临时 SQLite 库，不触碰 data/tileglaze.db。

用法（建议以隔离模式运行）：
    python3 -I race_tg_f07_car_load.py            # 甲乙两种口径各跑一轮
    python3 -I race_tg_f07_car_load.py jia        # 只跑甲写法
    python3 -I race_tg_f07_car_load.py yi         # 只跑乙写法
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

# 以 -I 运行时 sys.path 不含脚本目录的上两级，这里显式补入仓库根。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from backend.bootstrap import db as db_bootstrap  # noqa: E402
from backend.bootstrap import operators  # noqa: E402

CAR = "K-11"


class RaceHarness:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="tg_f07_race_")
        tmp_path = Path(self.tmp.name)
        db_bootstrap.DB_PATH = tmp_path / "race_tileglaze.db"
        db_bootstrap.DATA = tmp_path
        import app as app_module

        self.app_module = app_module
        app_module._conn = None
        operators._TOKENS.clear()
        self.client = TestClient(app_module.app)
        self.tokens: dict[str, str] = {}
        for name in ("load01", "load02"):
            r = self.client.post(
                "/api/login", json={"username": name, "password": name}
            )
            r.raise_for_status()
            self.tokens[name] = r.json()["token"]

    def reset(self) -> None:
        conn = self.app_module.conn()
        conn.execute(
            """UPDATE kiln_cars SET cleaned=0, load_status='idle',
               last_run_id=NULL, sweep_note=NULL, updated_at=NULL
               WHERE car_no=?""",
            (CAR,),
        )
        conn.execute("DELETE FROM lane_locks")
        conn.execute("DELETE FROM mutex_marks")
        conn.execute("DELETE FROM car_loads")
        conn.execute("DELETE FROM shadow_bins WHERE kind='car_load_hold'")
        conn.execute(
            "DELETE FROM glaze_runs WHERE run_no LIKE 'TG-F07-%'"
        )
        conn.commit()

    def fire(self, approach: str) -> list[dict]:
        self.reset()
        barrier = threading.Barrier(2)
        sink: list[dict] = []

        def post(worker: str) -> None:
            barrier.wait(timeout=10)
            r = self.client.post(
                "/api/mes/cars/load",
                json={
                    "car_no": CAR,
                    "worker": worker,
                    "tile_count": 20,
                    "approach": approach,
                    "payload_tag": f"RACE-{approach}-{worker}",
                },
                headers={"X-Token": self.tokens[worker]},
            )
            try:
                body = r.json()
            except Exception:
                body = {"raw": r.text}
            sink.append({"worker": worker, "status_code": r.status_code, "body": body})

        threads = [
            threading.Thread(target=post, args=("load01",)),
            threading.Thread(target=post, args=("load02",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        return sorted(sink, key=lambda x: x["worker"])

    def snapshot(self) -> dict:
        conn = self.app_module.conn()
        conn.row_factory = sqlite3.Row

        def rows(sql: str, params=()):
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

        car = rows("SELECT * FROM kiln_cars WHERE car_no=?", (CAR,))[0]
        return {
            "car": car,
            "formal_loads": rows(
                "SELECT * FROM car_loads WHERE ledger='formal' ORDER BY id"
            ),
            "shadow_loads": rows(
                "SELECT * FROM car_loads WHERE ledger='shadow' ORDER BY id"
            ),
            "lane_locks": rows("SELECT * FROM lane_locks ORDER BY id"),
            "mutex_marks": rows("SELECT * FROM mutex_marks ORDER BY id"),
            "shadow_bins": rows(
                "SELECT * FROM shadow_bins WHERE kind='car_load_hold' ORDER BY id"
            ),
            "booths": rows("SELECT booth_code, holder FROM spray_booths ORDER BY booth_code"),
            "new_runs": rows(
                "SELECT run_no, car_no, status FROM glaze_runs WHERE run_no LIKE 'TG-F07-%'"
            ),
        }

    def close(self) -> None:
        operators._TOKENS.clear()
        self.tmp.cleanup()


def evaluate(approach: str, sink: list[dict], snap: dict) -> list[str]:
    defects: list[str] = []
    ok = [s for s in sink if s["status_code"] == 200 and s["body"].get("ok")]
    if len(ok) != 1:
        defects.append(f"成功路数={len(ok)}，应为 1（原始响应：{json.dumps(sink, ensure_ascii=False)}）")
    if len(snap["formal_loads"]) != 1:
        defects.append(f"正式装车行={len(snap['formal_loads'])}，应为 1")
    if snap["car"]["load_status"] != "loaded":
        defects.append(f"窑车装车态={snap['car']['load_status']}，应为 loaded")
    if not snap["mutex_marks"]:
        defects.append("互斥车道服务没有败方记录")
    elif snap["mutex_marks"][0]["winner"] == snap["mutex_marks"][0]["loser"]:
        defects.append("败方记录的胜败双方相同")
    for b in snap["booths"]:
        holder = b["holder"] or ""
        if "," in holder:
            defects.append(f"喷釉位{b['booth_code']}被双路连带占用：{holder}")
    if len(snap["new_runs"]) > 1:
        defects.append(f"同车开淋批次={len(snap['new_runs'])}笔，至多 1 笔")

    if approach == "jia":
        for row in snap["formal_loads"]:
            if row["worker"] not in ("load01", "load02"):
                defects.append("正式行装车工异常")
        losers = [r for r in snap["shadow_loads"] if r["tile_destination"] != "ground"]
        if losers:
            defects.append("甲口径败方的砖没有全部搬回地面")
    else:
        if not snap["shadow_bins"]:
            defects.append("乙口径败方没有旁置影子扣留匣")
        for b in snap["shadow_bins"]:
            if b["promoted"]:
                defects.append("败方影子匣被错误升正")
    return defects


def main() -> int:
    approaches = ["jia", "yi"]
    if len(sys.argv) > 1:
        if sys.argv[1] not in approaches:
            print(f"未知口径：{sys.argv[1]}（可选 jia / yi）")
            return 2
        approaches = [sys.argv[1]]

    harness = RaceHarness()
    all_defects: list[str] = []
    try:
        for approach in approaches:
            print(f"\n=== tileglaze-07 双路同时放砖 · 口径={approach} · 窑车={CAR} ===")
            sink = harness.fire(approach)
            for s in sink:
                print(f"[{s['worker']}] HTTP {s['status_code']} -> "
                      f"{json.dumps(s['body'], ensure_ascii=False)}")
            snap = harness.snapshot()
            print("--- 落库快照 ---")
            print(json.dumps(snap, ensure_ascii=False, indent=2))
            defects = evaluate(approach, sink, snap)
            if defects:
                all_defects.extend(f"[{approach}] {d}" for d in defects)
                print("--- 红灯 ---")
                for d in defects:
                    print("  ✗", d)
            else:
                print("--- 绿灯：仅一路胜、败方留痕且砖回地面 ---")
    finally:
        harness.close()

    print()
    if all_defects:
        print(f"复现/校验失败 {len(all_defects)} 项：")
        for d in all_defects:
            print("  ✗", d)
        return 1
    print("全部口径通过：双夹同时落下，仅一路装车成功。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
