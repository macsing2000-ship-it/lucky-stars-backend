import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import database


@pytest.fixture(scope="session", autouse=True)
def init_database():
    assert os.getenv("DATABASE_URL"), "DATABASE_URL must point to the disposable CI PostgreSQL service"
    database.init_db()


def _user_id():
    return 800_000_000_000 + (time.time_ns() % 100_000_000_000)


def _create_user(uid, balance=100.0):
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (user_id, username, balance, tickets, daily_case_at, daily_case_last)
                VALUES (%s, %s, %s, 0, NULL, NULL)
                ON CONFLICT (user_id) DO UPDATE
                SET balance = EXCLUDED.balance, tickets = 0,
                    daily_case_at = NULL, daily_case_last = NULL
                """,
                (uid, f"nftstocktest{uid}", balance),
            )
        conn.commit()


def _prize(key, weight=10000, conditions=False):
    return {
        "type": "gift",
        "amount": 0,
        "name": f"NFT {key}",
        "title": f"NFT {key}",
        "icon": "💠",
        "weight": weight,
        "image": f"/static/nft/{key}.webp",
        "is_nft": True,
        "stock_key": key,
        "conditions": conditions,
        "value": 500.0,
        "rarity": "legendary",
    }


def _stock_status(stock_id):
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, reserved_gift_id FROM nft_stock WHERE id = %s", (stock_id,))
            return cur.fetchone()


def test_stock_weights_redistribute_to_exact_10000():
    prizes = [
        {"type": "rub", "amount": 1, "title": "cash", "weight": 9000, "value": 1},
        _prize("a", 500),
        _prize("b", 500),
    ]
    adjusted = database.stock_adjusted_prizes(prizes, {"a": 0, "b": 1})
    assert all(p.get("stock_key") != "a" for p in adjusted)
    assert any(p.get("stock_key") == "b" for p in adjusted)
    assert sum(p["weight"] for p in adjusted) == 10000
    assert all(p["weight"] > 0 for p in adjusted)


def test_stock_zero_excludes_nft_and_keeps_other_prizes():
    prizes = [{"type": "rub", "amount": 1, "title": "cash", "weight": 9999, "value": 1}, _prize("a", 1)]
    adjusted = database.stock_adjusted_prizes(prizes, {})
    assert len(adjusted) == 1
    assert adjusted[0]["title"] == "cash"
    assert adjusted[0]["weight"] == 10000


def test_concurrent_openings_cannot_reserve_one_instance_twice():
    uid1, uid2 = _user_id(), _user_id() + 1
    _create_user(uid1)
    _create_user(uid2)
    stock_id = database.nft_stock_add("test_key", f"test-nft-stock-{uid1}", 12.34)
    prizes = [_prize("test_key")]

    def open_for(uid):
        try:
            return database.open_case_atomic(uid, f"player{uid}", "test", 10, prizes, 0)
        except database.CaseOpenError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(open_for, [uid1, uid2]))

    successes = [r for r in results if isinstance(r, dict)]
    failures = [r for r in results if isinstance(r, database.CaseOpenError)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], database.NoEligibleCasePrizes)
    assert _stock_status(stock_id)["status"] == "reserved"

    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM user_gifts WHERE stock_id = %s", (stock_id,))
            assert cur.fetchone()["n"] == 1
            cur.execute("SELECT balance FROM users WHERE user_id = %s", (uid1,))
            b1 = float(cur.fetchone()["balance"])
            cur.execute("SELECT balance FROM users WHERE user_id = %s", (uid2,))
            b2 = float(cur.fetchone()["balance"])
    assert sorted([b1, b2]) == [90.0, 100.0]


def test_rejected_withdrawal_keeps_stock_reserved_and_delivery_marks_it_delivered():
    uid = _user_id()
    _create_user(uid)
    stock_id = database.nft_stock_add("test_key", f"test-nft-stock-{uid}", 15)
    opened = database.open_case_atomic(uid, f"player{uid}", "test", 10, [_prize("test_key")], 0)
    gid = opened["gift_id"]

    assert database.take_gift(gid, "owned", "requested", uid)
    assert database.take_gift(gid, "requested", "owned", uid)
    assert _stock_status(stock_id)["status"] == "reserved"

    assert database.take_gift(gid, "owned", "requested", uid)
    assert database.take_gift(gid, "requested", "delivered", uid)
    assert _stock_status(stock_id)["status"] == "delivered"


def test_expired_daily_nft_returns_to_available_stock():
    uid = _user_id()
    _create_user(uid)
    stock_id = database.nft_stock_add("test_key", f"test-nft-stock-exp-{uid}", 20)
    opened = database.open_case_atomic(
        uid, f"player{uid}", "daily", 0, [_prize("test_key", conditions=True)], 0,
        daily=True, ttl_hours=-1,
    )
    assert opened["gift_id"]
    assert _stock_status(stock_id)["status"] == "reserved"
    expired = database.expire_overdue_gifts(uid)
    assert len(expired) == 1
    assert _stock_status(stock_id)["status"] == "available"
