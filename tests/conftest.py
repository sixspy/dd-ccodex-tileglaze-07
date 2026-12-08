"""tileglaze-07 测试隔离：每个用例使用全新临时库，应用单例连接随之重置。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.bootstrap import db as db_bootstrap
from backend.bootstrap import operators


@pytest.fixture()
def fresh_db(tmp_path, monkeypatch):
    db_file = tmp_path / "tg_f07_test.db"
    monkeypatch.setattr(db_bootstrap, "DB_PATH", db_file)
    monkeypatch.setattr(db_bootstrap, "DATA", tmp_path)
    import app as app_module

    monkeypatch.setattr(app_module, "_conn", None)
    operators._TOKENS.clear()
    conn = app_module.conn()
    yield conn
    conn.close()
    monkeypatch.setattr(app_module, "_conn", None)
    operators._TOKENS.clear()


@pytest.fixture()
def client(fresh_db):
    from fastapi.testclient import TestClient

    from app import app

    return TestClient(app)


@pytest.fixture()
def two_loaders(client):
    """两名装车工同时登录，各持一个席位令牌。"""
    seats = {}
    for username in ("load01", "load02"):
        r = client.post(
            "/api/login", json={"username": username, "password": username}
        )
        assert r.status_code == 200, r.text
        seats[username] = r.json()
    return seats


def reset_car_idle(conn: sqlite3.Connection, car_no: str = "K-11") -> None:
    """把窑车恢复为「空闲且未清扫」的种子态（测试辅助）。"""
    conn.execute(
        """UPDATE kiln_cars
           SET cleaned=0, load_status='idle', last_run_id=NULL,
               sweep_note=NULL, updated_at=NULL
           WHERE car_no=?""",
        (car_no,),
    )
    conn.commit()


def car_row(conn: sqlite3.Connection, car_no: str = "K-11") -> dict:
    cur = conn.execute("SELECT * FROM kiln_cars WHERE car_no=?", (car_no,))
    return dict(cur.fetchone())


def formal_loads(conn: sqlite3.Connection, car_no: str = "K-11") -> list[dict]:
    cur = conn.execute(
        "SELECT * FROM car_loads WHERE car_no=? AND ledger='formal' ORDER BY id",
        (car_no,),
    )
    return [dict(r) for r in cur.fetchall()]


def shadow_loads(conn: sqlite3.Connection, car_no: str = "K-11") -> list[dict]:
    cur = conn.execute(
        "SELECT * FROM car_loads WHERE car_no=? AND ledger='shadow' ORDER BY id",
        (car_no,),
    )
    return [dict(r) for r in cur.fetchall()]


@pytest.fixture()
def helpers():
    return type(
        "H",
        (),
        {
            "reset_car_idle": staticmethod(reset_car_idle),
            "car_row": staticmethod(car_row),
            "formal_loads": staticmethod(formal_loads),
            "shadow_loads": staticmethod(shadow_loads),
        },
    )
