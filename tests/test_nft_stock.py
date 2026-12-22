import os
import time
import random
from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg2.extras import Json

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


def test_nft_prizes_remain_visible_with_original_odds_when_stock_is_empty():
    prizes = [
        {"type": "rub", "amount": 1, "title": "cash", "weight": 9000, "value": 1},
        _prize("a", 500),
        _prize("b", 500),
    ]
    adjusted = database.stock_adjusted_prizes(prizes, {"a": 0, "b": 1})
    assert [p["title"] for p in adjusted] == ["cash", "NFT a", "NFT b"]
    assert [p["weight"] for p in adjusted] == [9000, 500, 500]
    assert sum(p["weight"] for p in adjusted) == 10000


def test_concurrent_openings_cannot_reserve_one_instance_twice():
    uid1, uid2 = _user_id(), _user_id() + 1
    _create_user(uid1)
    _create_user(uid2)
    key = f"test_key_{uid1}"
    stock_id = database.nft_stock_add(key, f"test-nft-stock-{uid1}", 12.34)
    prizes = [_prize(key)]

    def open_for(uid):
        try:
            return database.open_case_atomic(
                uid, f"player{uid}", "test", 10, prizes, 0,
                fair_meta={"server_seed": f"seed-{uid}", "client_seed": "test-client", "nonce": 0},
            )
        except database.CaseOpenError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(open_for, [uid1, uid2]))

    successes = [r for r in results if isinstance(r, dict)]
    assert len(successes) == 2
    assert _stock_status(stock_id)["status"] == "reserved"

    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM user_gifts WHERE stock_id = %s", (stock_id,))
            assert cur.fetchone()["n"] == 1
            cur.execute("SELECT COUNT(*) AS n FROM user_gifts WHERE stock_key = %s AND stock_id IS NULL", (key,))
            assert cur.fetchone()["n"] == 1
            cur.execute("SELECT balance FROM users WHERE user_id = %s", (uid1,))
            b1 = float(cur.fetchone()["balance"])
            cur.execute("SELECT balance FROM users WHERE user_id = %s", (uid2,))
            b2 = float(cur.fetchone()["balance"])
            cur.execute("SELECT COUNT(*) AS n FROM fair_log WHERE user_id IN (%s, %s)", (uid1, uid2))
            assert cur.fetchone()["n"] == 2
    assert sorted([b1, b2]) == [90.0, 90.0]


def test_rejected_withdrawal_keeps_stock_reserved_and_delivery_marks_it_delivered():
    uid = _user_id()
    _create_user(uid)
    key = f"test_key_delivery_{uid}"
    stock_id = database.nft_stock_add(key, f"test-nft-stock-{uid}", 15)
    opened = database.open_case_atomic(uid, f"player{uid}", "test", 10, [_prize(key)], 0)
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
    key = f"test_key_exp_{uid}"
    stock_id = database.nft_stock_add(key, f"test-nft-stock-exp-{uid}", 20)
    opened = database.open_case_atomic(
        uid, f"player{uid}", "daily", 0, [_prize(key, conditions=True)], 0,
        daily=True, ttl_hours=-1,
    )
    assert opened["gift_id"]
    assert _stock_status(stock_id)["status"] == "reserved"
    expired = database.expire_overdue_gifts(uid)
    assert len(expired) == 1
    assert _stock_status(stock_id)["status"] == "available"


def test_zero_stock_nft_win_is_queued_and_auto_reserved_when_purchased():
    uid = _user_id()
    _create_user(uid)
    opened = database.open_case_atomic(uid, f"player{uid}", "empty", 10, [_prize("missing_key")], 0)
    gift_id = opened["gift_id"]
    gift = database.get_user_gift(gift_id, uid)
    assert gift["awaiting_stock"] is True
    assert gift["stock_key"] == "missing_key"
    assert gift["stock_id"] is None

    stock_id = database.nft_stock_add("missing_key", f"purchased-for-{uid}", 23.45)
    gift = database.get_user_gift(gift_id, uid)
    assert gift["awaiting_stock"] is False
    assert gift["stock_id"] == stock_id
    assert _stock_status(stock_id)["status"] == "reserved"


def test_all_10000_rolls_map_to_exact_integer_weight_intervals():
    rng = random.Random(20261218)
    for _ in range(100):
        prizes = []
        counts = {}
        for i in range(rng.randint(2, 30)):
            is_nft = rng.choice([True, False])
            key = f"key_{i}"
            prizes.append({
                "type": "gift" if is_nft else "rub",
                "amount": 1,
                "name": f"Prize {i}",
                "title": f"Prize {i}",
                "icon": "💠",
                "weight": rng.randint(1, 2000),
                "value": 1.0,
                "is_nft": is_nft,
                "stock_key": key if is_nft else None,
            })
            if is_nft:
                counts[key] = rng.randint(0, 3)
        adjusted = database.stock_adjusted_prizes(prizes, counts)
        assert len(adjusted) == len(prizes)
        assert sum(p["weight"] for p in adjusted) == 10000
        seen = {p["title"]: 0 for p in adjusted}
        for roll in range(10000):
            prize = database._pick_weighted_prize(adjusted, roll)
            seen[prize["title"]] += 1
        assert seen == {p["title"]: p["weight"] for p in adjusted}


def test_user_nft_deposit_credits_inventory_once_and_rejects_duplicate_asset():
    uid = _user_id()
    _create_user(uid)
    asset = f"telegram-gift-deposit-{uid}"
    first = database.register_nft_deposit(
        asset, sender_user_id=uid, sender_username=f"player{uid}",
        stock_key="pretty_posy", gift_name="Pretty Posy", value_rub=575.0,
        raw_metadata={"test": True},
    )
    second = database.register_nft_deposit(
        asset, sender_user_id=uid, sender_username=f"player{uid}",
        stock_key="pretty_posy", gift_name="Pretty Posy", value_rub=575.0,
    )
    assert first["duplicate"] is False
    assert first["status"] == "credited"
    assert first["user_gift_id"]
    assert second["duplicate"] is True
    assert second["id"] == first["id"]
    gift = database.get_user_gift(first["user_gift_id"], uid)
    assert gift["source"] == "user_deposit"
    assert gift["name"] == "Pretty Posy"
    assert gift["stock_id"] is None
    # Deposited gifts are user-owned, not project stock, and can be marked delivered without stock reservation.
    assert database.take_gift(first["user_gift_id"], "owned", "requested", uid)
    assert database.take_gift(first["user_gift_id"], "requested", "delivered", uid)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM user_gifts WHERE user_id = %s AND source = 'user_deposit'", (uid,))
            assert cur.fetchone()["n"] == 1


def test_unmatched_nft_deposit_requires_admin_review_then_credits_once():
    uid = _user_id()
    sender_uid = uid + 100000
    wrong_uid = uid + 200000
    _create_user(uid)
    _create_user(wrong_uid)
    asset = f"telegram-gift-review-{uid}"
    pending = database.register_nft_deposit(
        asset, sender_user_id=sender_uid, sender_username="unknown_sender",
        gift_name="Telegram NFT", value_rub=100.0,
        raw_metadata={"sender_user_id": sender_uid},
    )
    assert pending["status"] == "review"
    assert pending["user_gift_id"] is None
    # The sender creates their Lucky Stars account after sending the gift.
    _create_user(sender_uid)
    assert database.approve_nft_deposit(pending["id"], wrong_uid) is None
    approved = database.approve_nft_deposit(pending["id"], sender_uid)
    assert approved and approved["user_id"] == sender_uid
    assert database.approve_nft_deposit(pending["id"], sender_uid) is None
    gift = database.get_user_gift(approved["user_gift_id"], sender_uid)
    assert gift["source"] == "user_deposit"


def test_mtproto_listener_stays_disabled_without_protected_session(monkeypatch):
    import asyncio
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)
    monkeypatch.delenv("TG_SESSION", raising=False)
    from nft_mtproto import start_nft_mtproto_listener
    assert asyncio.run(start_nft_mtproto_listener()) is None



def test_stars_payment_credit_is_atomic_and_idempotent():
    uid = _user_id()
    _create_user(uid)
    charge = f"stars-test-{uid}"
    first = database.credit_stars_payment(uid, charge, 20, 25.0)
    second = database.credit_stars_payment(uid, charge, 20, 25.0)

    assert first["credited"] is True
    assert second["credited"] is False
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT balance, total_deposited, has_deposited FROM users WHERE user_id = %s", (uid,))
            user = cur.fetchone()
            cur.execute("SELECT COUNT(*) AS n FROM deposit_log WHERE user_id = %s", (uid,))
            deposits = cur.fetchone()["n"]
    assert float(user["balance"]) == pytest.approx(127.5)
    assert float(user["total_deposited"]) == pytest.approx(25.0)
    assert user["has_deposited"] is True
    assert deposits == 1


def test_gift_sale_is_atomic_and_cannot_credit_twice():
    uid = _user_id()
    _create_user(uid)
    gift_id = database.create_user_gift(uid, "Тестовый подарок", "🎁", 100.0, source="paid")

    def sell():
        return database.sell_gift_atomic(gift_id, uid, 0.85)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: sell(), range(2)))
    successes = [r for r in results if r is not None]
    assert len(successes) == 1
    assert successes[0]["price"] == 85.0
    assert successes[0]["balance"] == pytest.approx(185.0)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM user_gifts WHERE id = %s", (gift_id,))
            assert cur.fetchone()["status"] == "sold"


def test_parallel_game_start_creates_only_one_paid_active_session():
    uid = _user_id()
    _create_user(uid, balance=100.0)

    def start():
        return database.game_start(uid, "audit-race", 10.0, {"test": True})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start(), range(2)))
    assert sum(1 for r in results if isinstance(r[0], int)) == 1
    assert sum(1 for r in results if r[0] == "exists") == 1
    assert database.get_balance(uid) == pytest.approx(90.0)



def test_shop_order_creation_and_ticket_deduction_are_atomic():
    uid = _user_id()
    _create_user(uid)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET tickets = 100 WHERE user_id = %s", (uid,))
        conn.commit()

    def buy():
        return database.create_shop_order_atomic(uid, f"player{uid}", "Тестовый товар", 80)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: buy(), range(2)))
    successes = [r for r in results if r is not None]
    assert len(successes) == 1
    assert successes[0]["tickets"] == 20
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tickets FROM users WHERE user_id = %s", (uid,))
            assert cur.fetchone()["tickets"] == 20
            cur.execute("SELECT COUNT(*) AS n FROM shop_orders WHERE user_id = %s", (uid,))
            assert cur.fetchone()["n"] == 1

def test_shop_cancel_returns_tickets_once_atomically():
    uid = _user_id()
    _create_user(uid)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET tickets = 100 WHERE user_id = %s", (uid,))
        conn.commit()

    order = database.create_shop_order_atomic(uid, f"player{uid}", "Тестовый товар", 80)
    assert order is not None
    order_id = order["order_id"]
    assert order["tickets"] == 20
    assert database.claim_request("shop_orders", order_id) is True

    first = database.cancel_shop_order_atomic(order_id)
    second = database.cancel_shop_order_atomic(order_id)

    assert first is not None
    assert first["user_id"] == uid
    assert first["ticket_cost"] == 80
    assert second is None
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tickets FROM users WHERE user_id = %s", (uid,))
            assert cur.fetchone()["tickets"] == 100
            cur.execute("SELECT status FROM shop_orders WHERE id = %s", (order_id,))
            assert cur.fetchone()["status"] == "cancelled"




def test_task_start_restarts_visit_timer():
    uid = _user_id()
    _create_user(uid)
    database.task_start(uid, "join_bot")
    time.sleep(0.05)
    database.task_start(uid, "join_bot")
    ago = database.task_started_ago(uid, "join_bot")
    assert ago is not None
    assert ago < 2


def test_task_ticket_reward_is_atomic_and_idempotent():
    uid = _user_id()
    _create_user(uid)
    assert database.task_complete_tickets(uid, "sub_channel", 1) is True
    assert database.task_complete_tickets(uid, "sub_channel", 1) is False
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tickets FROM users WHERE user_id = %s", (uid,))
            assert cur.fetchone()["tickets"] == 1
            cur.execute(
                "SELECT COUNT(*) AS n FROM completed_tasks WHERE user_id = %s AND task_id = 'sub_channel'",
                (uid,),
            )
            assert cur.fetchone()["n"] == 1


def test_task_completion_rolls_back_when_user_is_missing():
    uid = _user_id()
    assert database.task_complete(uid, "missing_user_task", 10) is None
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM completed_tasks WHERE user_id = %s AND task_id = 'missing_user_task'",
                (uid,),
            )
            assert cur.fetchone()["n"] == 0

def _create_payout(uid, cost=25.50):
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO payout_requests (user_id, username, recipient, stars, cost, status, kind)
                VALUES (%s, %s, %s, 20, %s, 'processing', 'win')
                RETURNING id
                """,
                (uid, f"player{uid}", "test_recipient", cost),
            )
            payout_id = cur.fetchone()["id"]
        conn.commit()
    return payout_id


def test_payout_cancel_refunds_atomically_and_only_once():
    uid = _user_id()
    _create_user(uid, balance=50.0)
    payout_id = _create_payout(uid, 25.50)

    first = database.cancel_payout_atomic(payout_id)
    second = database.cancel_payout_atomic(payout_id)

    assert first is not None
    assert first["user_id"] == uid
    assert float(first["cost"]) == pytest.approx(25.50)
    assert second is None
    assert database.get_balance(uid) == pytest.approx(75.50)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM payout_requests WHERE id = %s", (payout_id,))
            assert cur.fetchone()["status"] == "cancelled_refunded"


def test_payout_cancel_rolls_back_status_when_user_is_missing():
    uid = _user_id()
    payout_id = _create_payout(uid, 12.00)

    assert database.cancel_payout_atomic(payout_id) is None
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM payout_requests WHERE id = %s", (payout_id,))
            assert cur.fetchone()["status"] == "processing"


def test_payout_completion_only_accepts_processing_and_known_statuses():
    uid = _user_id()
    _create_user(uid)
    payout_id = _create_payout(uid)

    assert database.complete_payout_request(payout_id, "completed_manual") is True
    assert database.complete_payout_request(payout_id, "completed_sf") is False
    with pytest.raises(ValueError):
        database.complete_payout_request(payout_id, "pending")

def _create_owned_gift(uid, value=100.0):
    return database.create_user_gift(uid, "Тестовый подарок", "🎁", value, source="paid")


def test_game_start_with_gift_is_atomic_and_rejects_duplicate_session():
    uid = _user_id()
    _create_user(uid)
    gift_id = _create_owned_gift(uid)

    first, _ = database.game_start_with_gift(uid, "crash", gift_id, 85.0, {"round": 1})
    second, _ = database.game_start_with_gift(uid, "crash", gift_id, 85.0, {"round": 1})

    assert isinstance(first, int)
    assert second == "exists"
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM user_gifts WHERE id = %s", (gift_id,))
            assert cur.fetchone()["status"] == "staked"
            cur.execute("SELECT COUNT(*) AS n FROM game_sessions WHERE user_id = %s AND game = 'crash' AND status = 'active'", (uid,))
            assert cur.fetchone()["n"] == 1


def test_game_finish_transitions_staked_gift_atomically_on_loss_and_refund():
    uid = _user_id()
    _create_user(uid)
    gift_id = _create_owned_gift(uid)
    sid, _ = database.game_start_with_gift(uid, "crash", gift_id, 85.0, {"round": 1})
    assert isinstance(sid, int)

    done, _ = database.game_finish(sid, "lost", 0.0, {"round": 1, "gift_id": gift_id})
    assert done is True
    assert database.game_finish(sid, "refunded", 0.0, {"round": 1, "gift_id": gift_id}) == (False, None)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM user_gifts WHERE id = %s", (gift_id,))
            assert cur.fetchone()["status"] == "wagered"


def test_game_finish_refund_returns_staked_gift_once():
    uid = _user_id()
    _create_user(uid)
    gift_id = _create_owned_gift(uid)
    sid, _ = database.game_start_with_gift(uid, "crash", gift_id, 85.0, {"round": 1})

    done, _ = database.game_finish(sid, "refunded", 0.0, {"round": 1, "gift_id": gift_id})
    assert done is True
    assert database.game_finish(sid, "refunded", 0.0, {"round": 1, "gift_id": gift_id}) == (False, None)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM user_gifts WHERE id = %s", (gift_id,))
            assert cur.fetchone()["status"] == "owned"

def test_money_columns_use_fixed_precision_numeric_types():
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT table_name, column_name, data_type, numeric_scale
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND (table_name, column_name) IN (
                    ('users', 'balance'),
                    ('users', 'ref_earned'),
                    ('games', 'cost'),
                    ('promo_codes', 'rub')
                  )
                """
            )
            rows = {(r["table_name"], r["column_name"]): r for r in cur.fetchall()}
    assert set(rows) == {
        ("users", "balance"),
        ("users", "ref_earned"),
        ("games", "cost"),
        ("promo_codes", "rub"),
    }
    for row in rows.values():
        assert row["data_type"] == "numeric"
        assert row["numeric_scale"] == 2

def test_orphaned_staked_gift_recovery_only_returns_gifts_without_active_sessions():
    uid = _user_id()
    _create_user(uid)
    orphan_id = _create_owned_gift(uid)
    active_id = _create_owned_gift(uid)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE user_gifts SET status = 'staked' WHERE id IN (%s, %s)", (orphan_id, active_id))
            cur.execute(
                "INSERT INTO game_sessions (user_id, game, bet, demo, state) VALUES (%s, 'crash', 85, FALSE, %s)",
                (uid, Json({"gift_id": active_id})),
            )
        conn.commit()

    recovered = database.recover_orphaned_staked_gifts()
    assert recovered >= 1
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, status FROM user_gifts WHERE id IN (%s, %s)", (orphan_id, active_id))
            statuses = {row["id"]: row["status"] for row in cur.fetchall()}
    assert statuses[orphan_id] == "owned"
    assert statuses[active_id] == "staked"

def test_gram_payment_credit_and_bonus_are_atomic_and_idempotent():
    uid = _user_id()
    _create_user(uid, balance=0.0)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO gram_deposits (user_id, comment, amount_nano, rate_rub, status, expires_at)
                VALUES (%s, %s, 1000000000, 100.0, 'pending', NOW() + INTERVAL '30 minutes')
                RETURNING id
                """,
                (uid, f"gram-test-{uid}"),
            )
            intent_id = cur.fetchone()["id"]
        conn.commit()

    first = database.gram_credit(intent_id, f"tx-test-{uid}", 1000000000, 100.0)
    second = database.gram_credit(intent_id, f"tx-test-{uid}", 1000000000, 100.0)

    assert first["user_id"] == uid
    assert first["was_first"] is True
    assert first["bonus"] == pytest.approx(10.0)
    assert second is None
    assert database.get_balance(uid) == pytest.approx(110.0)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT total_deposited, has_deposited FROM users WHERE user_id = %s", (uid,))
            user = cur.fetchone()
            cur.execute("SELECT COUNT(*) AS n FROM deposit_log WHERE user_id = %s", (uid,))
            log_count = cur.fetchone()["n"]
            cur.execute("SELECT status FROM gram_deposits WHERE id = %s", (intent_id,))
            payment_status = cur.fetchone()["status"]
    assert float(user["total_deposited"]) == pytest.approx(100.0)
    assert user["has_deposited"] is True
    assert log_count == 1
    assert payment_status == "done"

def test_daily_case_open_is_atomic_under_parallel_requests():
    uid = _user_id()
    _create_user(uid, balance=0.0)
    prizes = [{
        "type": "rub", "amount": 1.0, "title": "1 RUB", "icon": "₽",
        "weight": 10000, "value": 1.0,
    }]

    def open_daily():
        try:
            return database.open_case_atomic(uid, f"player{uid}", "daily", 0, prizes, 0, daily=True)
        except database.DailyCaseUnavailable:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: open_daily(), range(2)))

    assert sum(result is not None for result in results) == 1
    status = database.get_daily_case_status(uid)
    assert status["can_open"] is False
    assert status["seconds_left"] > 0


def test_daily_bonus_is_claimable_only_once_under_parallel_requests():
    uid = _user_id()
    _create_user(uid, balance=0.0)
    rewards = [(1, 0.50), (2, 1.00), (3, 1.50)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: database.claim_daily_bonus(uid, rewards), range(2)))

    assert sum(bool(result.get("success")) for result in results) == 1
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tickets, balance, daily_streak FROM users WHERE user_id = %s", (uid,))
            user = cur.fetchone()
    assert user["tickets"] == 1
    assert float(user["balance"]) == pytest.approx(0.50)
    assert user["daily_streak"] == 1


def test_referral_approval_awards_ticket_once_and_rejection_is_final():
    inviter, approved_friend, rejected_friend = _user_id(), _user_id() + 1, _user_id() + 2
    _create_user(inviter, balance=0.0)
    _create_user(approved_friend, balance=0.0)
    _create_user(rejected_friend, balance=0.0)

    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET referrer_id = %s, ref_reward_status = 'pending' WHERE user_id IN (%s, %s)",
                (inviter, approved_friend, rejected_friend),
            )
        conn.commit()

    first = database.review_referral(approved_friend, True)
    second = database.review_referral(approved_friend, True)
    rejected = database.review_referral(rejected_friend, False)
    rejected_again = database.review_referral(rejected_friend, True)

    assert first and first["approved"] is True
    assert second is None
    assert rejected and rejected["approved"] is False
    assert rejected_again is None
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tickets FROM users WHERE user_id = %s", (inviter,))
            assert cur.fetchone()["tickets"] == database.REF_TICKETS
            cur.execute(
                "SELECT user_id, ref_reward_status FROM users WHERE user_id IN (%s, %s)",
                (approved_friend, rejected_friend),
            )
            statuses = {row["user_id"]: row["ref_reward_status"] for row in cur.fetchall()}
    assert statuses[approved_friend] == "approved"
    assert statuses[rejected_friend] == "rejected"


def test_referral_approval_rolls_back_if_inviter_is_missing():
    invitee, missing_inviter = _user_id(), _user_id() + 10_000_000
    _create_user(invitee, balance=0.0)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET referrer_id = %s, ref_reward_status = 'pending' WHERE user_id = %s",
                (missing_inviter, invitee),
            )
        conn.commit()

    assert database.review_referral(invitee, True) is None
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ref_reward_status FROM users WHERE user_id = %s", (invitee,))
            assert cur.fetchone()["ref_reward_status"] == "pending"

def test_balance_and_ticket_mutators_reject_invalid_values():
    uid = _user_id()
    _create_user(uid, balance=50.0)

    for amount in (-1.0, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            database.update_user_balance(uid, amount)
        with pytest.raises(ValueError):
            database.set_user_balance(uid, amount)

    for count in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            database.add_user_tickets(uid, count)

    assert database.try_spend_balance(uid, float("nan")) is None
    assert database.try_spend_balance(uid, float("inf")) is None
    assert database.try_spend_tickets(uid, -1) is None
    assert database.get_balance(uid) == pytest.approx(50.0)
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tickets FROM users WHERE user_id = %s", (uid,))
            assert cur.fetchone()["tickets"] == 0
