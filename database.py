import hashlib
import secrets
import random
import os
import math
from datetime import datetime, timedelta, timezone
import psycopg2
from psycopg2.extras import RealDictCursor

DATABASE_URL = os.getenv("DATABASE_URL", "")

# ---- Бонусы для привлечения игроков (всё настраивается через переменные окружения) ----
WELCOME_TICKETS = int(os.getenv("WELCOME_TICKETS", "3"))              # билеты новому игроку сразу
REF_TICKETS = int(os.getenv("REF_TICKETS", "1"))                      # билеты пригласившему за друга
REF_MIN_ACTIVE_DAYS = 2
REF_MIN_SPAN_DAYS = 1
REF_INVITEE_TICKETS = int(os.getenv("REF_INVITEE_TICKETS", "2"))      # доп. билеты приглашённому
FIRST_DEPOSIT_BONUS_PCT = float(os.getenv("FIRST_DEPOSIT_BONUS_PCT", "0.10"))  # % от первого пополнения
DEPOSIT_BONUS_PCT = float(os.getenv("DEPOSIT_BONUS_PCT", "0.05"))              # % от каждого следующего пополнения
FIRST_DEPOSIT_BONUS_MIN = float(os.getenv("FIRST_DEPOSIT_BONUS_MIN", "0"))     # минимум бонуса, ₽
FIRST_DEPOSIT_BONUS_MAX = float(os.getenv("FIRST_DEPOSIT_BONUS_MAX", "0"))     # максимум бонуса, ₽ (0 = без ограничения)

def get_connection():
    """Подключение к облачной базе данных PostgreSQL (Neon)"""
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def init_db():
    """Инициализация таблиц и авто-миграция новых колонок."""
    if not DATABASE_URL:
        print("⚠️ ВНИМАНИЕ: DATABASE_URL не задан в Render Environment!")
        return

    with get_connection() as conn:
        with conn.cursor() as cursor:
            # Таблица пользователей
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    balance NUMERIC(14, 2) DEFAULT 0.00,
                    tickets INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            
            # Авто-миграция недостающих колонок для имеющихся таблиц
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS referrer_id BIGINT DEFAULT NULL;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_count INTEGER DEFAULT 0;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_earned NUMERIC(14, 2) DEFAULT 0.00;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS has_deposited BOOLEAN DEFAULT FALSE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS total_deposited NUMERIC(14, 2) DEFAULT 0;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS photo_url TEXT;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_daily DATE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_streak INTEGER DEFAULT 0;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS app_opened_at TIMESTAMP;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS blocked BOOLEAN DEFAULT FALSE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS notify_daily BOOLEAN DEFAULT TRUE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_case_last DATE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_case_at TIMESTAMP;")  # момент последнего открытия: кейс снова доступен через 24 ч
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS reminder_log (
                    day DATE PRIMARY KEY,
                    sent INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # Таблица игр
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS games (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT,
                    username TEXT,
                    stars INTEGER,
                    chance INTEGER,
                    cost NUMERIC(12, 2),
                    is_win INTEGER,
                    tickets_won INTEGER DEFAULT 0,
                    recipient TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # Таблица заявок на выплату
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS payout_requests (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT,
                    username TEXT,
                    recipient TEXT,
                    stars INTEGER,
                    cost NUMERIC(10, 2),
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # Тип заявки: 'win' — выигрыш в рулетке, 'purchase' — покупка Stars за баланс
            cursor.execute("ALTER TABLE payout_requests ADD COLUMN IF NOT EXISTS kind TEXT DEFAULT 'win';")

            # Таблица Live-ленты
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS live_drops (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT,
                    username TEXT,
                    event_type TEXT,
                    title TEXT,
                    icon TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # Промокоды: код, награда (билеты/₽), лимит использований, срок жизни
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS promo_codes (
                    code TEXT PRIMARY KEY,
                    tickets INTEGER DEFAULT 0,
                    rub NUMERIC(12, 2) DEFAULT 0.00,
                    max_uses INTEGER DEFAULT 0,
                    used INTEGER DEFAULT 0,
                    expires_at TIMESTAMP,
                    active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS promo_uses (
                    code TEXT,
                    user_id BIGINT,
                    used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (code, user_id)
                );
            """)
            # Денежные суммы должны храниться в decimal, а не в binary floating point.
            # Для существующих таблиц выполняем округление до копеек только если колонка ещё REAL.
            # Денежные суммы должны храниться в decimal, а не в binary floating point.
            # Для старой схемы переводим REAL в NUMERIC с округлением до копеек.
            for table_name, column_name, numeric_type in (
                ("users", "balance", "NUMERIC(14, 2)"),
                ("users", "ref_earned", "NUMERIC(14, 2)"),
                ("games", "cost", "NUMERIC(12, 2)"),
                ("promo_codes", "rub", "NUMERIC(12, 2)"),
            ):
                cursor.execute(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s",
                    (table_name, column_name),
                )
                column_info = cursor.fetchone()
                if column_info and column_info["data_type"] == "real":
                    # Имена берутся только из приведённого выше внутреннего списка.
                    cursor.execute(
                        f"ALTER TABLE {table_name} ALTER COLUMN {column_name} TYPE {numeric_type} "
                        f"USING ROUND({column_name}::numeric, 2)"
                    )

            # Пополнения через Gram (TON Connect): намерение -> зачисление по найденной транзакции
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS gram_deposits (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    comment TEXT UNIQUE NOT NULL,
                    amount_nano BIGINT NOT NULL,
                    rate_rub NUMERIC(14, 4) NOT NULL,
                    status TEXT DEFAULT 'pending',
                    tx_hash TEXT UNIQUE,
                    received_nano BIGINT,
                    credited_rub NUMERIC(12, 2),
                    created_at TIMESTAMP DEFAULT NOW(),
                    expires_at TIMESTAMP NOT NULL
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS gram_dep_status ON gram_deposits (status, created_at);")
            # Игры (мины, краш, кости, монетка) и задания «зайти по ссылке»
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS game_sessions (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    game TEXT NOT NULL,
                    bet NUMERIC(12, 2) NOT NULL,
                    demo BOOLEAN DEFAULT FALSE,
                    status TEXT DEFAULT 'active',
                    state JSONB NOT NULL,
                    payout NUMERIC(14, 2) DEFAULT 0,
                    created_at TIMESTAMP DEFAULT NOW(),
                    finished_at TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS game_sessions_user ON game_sessions (user_id, game, status);")
            # Журнал пополнений: задания зависят от пополнения за последние 7 дней
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS deposit_log (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    amount_rub NUMERIC(12, 2) NOT NULL,
                    created_at TIMESTAMP DEFAULT NOW()
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS deposit_log_user ON deposit_log (user_id, created_at);")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS stars_payments_done (
                    charge_id TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    stars INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS shop_orders (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT,
                    username TEXT,
                    gift_name TEXT,
                    ticket_cost INTEGER,
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            # Честная игра: сид сервера (зафиксирован хешем до ставки), сид клиента, номер ставки
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS fair_seeds (
                    user_id BIGINT NOT NULL, game TEXT NOT NULL,
                    server_seed TEXT NOT NULL, next_seed TEXT NOT NULL, client_seed TEXT NOT NULL,
                    nonce INT DEFAULT 0, created_at TIMESTAMP DEFAULT NOW(),
                    PRIMARY KEY (user_id, game)
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS fair_revealed (
                    user_id BIGINT NOT NULL, game TEXT NOT NULL, seed_hash TEXT NOT NULL,
                    server_seed TEXT NOT NULL, client_seed TEXT NOT NULL, games INT DEFAULT 0,
                    revealed_at TIMESTAMP DEFAULT NOW(),
                    PRIMARY KEY (user_id, seed_hash)
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS fair_log (
                    id SERIAL PRIMARY KEY, user_id BIGINT NOT NULL, game TEXT NOT NULL,
                    seed_hash TEXT NOT NULL, client_seed TEXT NOT NULL, nonce INT NOT NULL,
                    params JSONB, result JSONB, created_at TIMESTAMP DEFAULT NOW()
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS fair_log_user ON fair_log (user_id, id);")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS task_starts (
                    user_id BIGINT NOT NULL,
                    task_id TEXT NOT NULL,
                    started_at TIMESTAMP DEFAULT NOW(),
                    PRIMARY KEY (user_id, task_id)
                );
            """)
            # Физический склад NFT: одна строка = один реальный экземпляр.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS nft_stock (
                    id BIGSERIAL PRIMARY KEY,
                    stock_key TEXT NOT NULL,
                    asset_ref TEXT NOT NULL UNIQUE,
                    acquisition_cost NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (acquisition_cost >= 0),
                    status TEXT NOT NULL DEFAULT 'available'
                        CHECK (status IN ('available', 'reserved', 'delivered')),
                    reserved_gift_id BIGINT,
                    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS nft_stock_available ON nft_stock (stock_key, id) WHERE status = 'available';")
            cursor.execute("CREATE INDEX IF NOT EXISTS nft_stock_status_key ON nft_stock (stock_key, status);")

            # Инвентарь подарков из бесплатного кейса: owned -> requested -> delivered | sold
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_gifts (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT,
                    gift_name TEXT,
                    icon TEXT,
                    value_rub NUMERIC(10, 2),
                    status TEXT DEFAULT 'owned',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            cursor.execute("ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'free';")
            # NFT из ежедневного кейса: картинка и срок жизни (не вывел вовремя — приз сгорает)
            cursor.execute("ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS image TEXT;")
            cursor.execute("ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP;")
            cursor.execute("ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS stock_id BIGINT REFERENCES nft_stock(id);")
            cursor.execute("ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS stock_key TEXT;")
            cursor.execute("CREATE INDEX IF NOT EXISTS user_gifts_stock_id ON user_gifts (stock_id) WHERE stock_id IS NOT NULL;")
            cursor.execute("CREATE INDEX IF NOT EXISTS user_gifts_pending_stock ON user_gifts (stock_key, id) WHERE stock_key IS NOT NULL AND stock_id IS NULL AND status IN ('owned', 'requested');")
            # Входящие NFT от игроков: asset_ref уникален, чтобы один Telegram-подарок нельзя было зачислить дважды.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS nft_deposits (
                    id BIGSERIAL PRIMARY KEY,
                    asset_ref TEXT NOT NULL UNIQUE,
                    sender_user_id BIGINT REFERENCES users(user_id),
                    sender_username TEXT,
                    stock_key TEXT,
                    gift_name TEXT NOT NULL,
                    icon TEXT NOT NULL DEFAULT '💠',
                    value_rub NUMERIC(12, 2) NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'review'
                        CHECK (status IN ('review', 'credited', 'rejected')),
                    user_gift_id BIGINT REFERENCES user_gifts(id),
                    raw_metadata JSONB,
                    review_note TEXT,
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    credited_at TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS nft_deposits_sender ON nft_deposits (sender_user_id, id DESC);")
            cursor.execute("CREATE INDEX IF NOT EXISTS nft_deposits_review ON nft_deposits (id) WHERE status = 'review';")
            # Квалификация друга для вывода NFT: Telegram Premium + рейтинг (уровень) не ниже порога
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_premium BOOLEAN DEFAULT FALSE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_level INTEGER;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_qualified BOOLEAN DEFAULT FALSE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS level_checked_at TIMESTAMP;")
            # Автоматическая проверка рефералов (отдельно от условий NFT).
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_reward_status TEXT DEFAULT 'not_ready';")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_reward_qualified BOOLEAN DEFAULT FALSE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_rewarded_at TIMESTAMP;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_gifts_count INTEGER DEFAULT 0;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_has_photo BOOLEAN DEFAULT FALSE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_is_premium BOOLEAN DEFAULT FALSE;")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_profile_checked_at TIMESTAMP;")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS referral_activity_days (
                    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    activity_day DATE NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, activity_day)
                );
            """)
            # Все приглашения, существовавшие до включения новой проверки, уже получили
            # билет по старой схеме. Помечаем их выданными один раз, не меняя баланс.
            cursor.execute("""
                INSERT INTO app_settings (setting_key, setting_value)
                VALUES ('referral_legacy_migration_v1', 'done')
                ON CONFLICT (setting_key) DO NOTHING
                RETURNING setting_key
            """)
            if cursor.fetchone():
                cursor.execute("""
                    UPDATE users
                    SET ref_reward_status = 'approved',
                        ref_reward_qualified = TRUE,
                        ref_rewarded_at = COALESCE(ref_rewarded_at, created_at)
                    WHERE referrer_id IS NOT NULL
                      AND COALESCE(ref_reward_status, 'not_ready') = 'not_ready'
                """)

            # Таблица открытий кейсов (для статистики и контроля реального RTP)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS case_opens (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT,
                    username TEXT,
                    case_id TEXT,
                    cost NUMERIC(10, 2),
                    prize_type TEXT,
                    prize_title TEXT,
                    prize_value NUMERIC(10, 2),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.commit()
    print("✅ Облачная база данных PostgreSQL успешно инициализирована и обновлена!")

def mask_username(username: str) -> str:
    clean = (username or "").strip().lstrip("@")
    if not clean or clean.startswith("id"):
        return "@user***"
    if len(clean) <= 3:
        return f"@{clean[0]}***"
    return f"@{clean[:3]}***"

def get_or_create_user(user_id: int, username: str = "", referrer_id: int = None):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT user_id, username, balance, tickets, referrer_id, ref_count, ref_earned, has_deposited, is_premium FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            
            clean_user = username.strip().lstrip("@") if username else f"id{user_id}"
            
            if not row:
                actual_ref = None
                if referrer_id and referrer_id != user_id:
                    cursor.execute("SELECT user_id FROM users WHERE user_id = %s", (referrer_id,))
                    if cursor.fetchone():
                        actual_ref = referrer_id
                        cursor.execute("UPDATE users SET ref_count = ref_count + 1 WHERE user_id = %s", (referrer_id,))

                # Бонус приглашённому сохраняется; билет пригласившему начисляется после проверки.
                start_tickets = WELCOME_TICKETS + (REF_INVITEE_TICKETS if actual_ref else 0)
                cursor.execute(
                    "INSERT INTO users (user_id, username, balance, tickets, referrer_id) VALUES (%s, %s, 0.0, %s, %s)",
                    (user_id, clean_user, start_tickets, actual_ref)
                )
                conn.commit()
                return {
                    "user_id": user_id,
                    "username": f"@{clean_user}",
                    "balance": 0.0,
                    "tickets": start_tickets,
                    "referrer_id": actual_ref,
                    "ref_count": 0,
                    "ref_earned": 0.0,
                    "has_deposited": False
                }
            
            db_uname = row["username"] or ""
            if clean_user and db_uname.lower() != clean_user.lower():
                cursor.execute("UPDATE users SET username = %s WHERE user_id = %s", (clean_user, user_id))
                conn.commit()
                db_uname = clean_user
                
            return {
                "user_id": row["user_id"],
                "username": f"@{db_uname}",
                "balance": float(row["balance"]),
                "tickets": row["tickets"],
                "referrer_id": row.get("referrer_id"),
                "ref_count": row.get("ref_count") or 0,
                "ref_earned": float(row.get("ref_earned") or 0.0),
                "has_deposited": row.get("has_deposited") or False,
                "is_premium": row.get("is_premium") or False
            }

def deposit_bonus_amount(deposit_rub: float, first: bool) -> float:
    bonus = deposit_rub * (FIRST_DEPOSIT_BONUS_PCT if first else DEPOSIT_BONUS_PCT)
    bonus = max(FIRST_DEPOSIT_BONUS_MIN if first else 0.0, bonus)
    if FIRST_DEPOSIT_BONUS_MAX > 0:
        bonus = min(FIRST_DEPOSIT_BONUS_MAX, bonus)
    return round(bonus, 2)

def process_deposit_bonus(user_id: int, deposit_rub: float):
    """Бонус к пополнению: FIRST_DEPOSIT_BONUS_PCT на первое, DEPOSIT_BONUS_PCT на каждое следующее.
    Признак «первое» снимается атомарно. Возвращает (бонус, было_первым)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET has_deposited = TRUE WHERE user_id = %s AND COALESCE(has_deposited, FALSE) = FALSE RETURNING user_id",
                (user_id,))
            first = cursor.fetchone() is not None
            cursor.execute("UPDATE users SET total_deposited = COALESCE(total_deposited, 0) + %s WHERE user_id = %s", (deposit_rub, user_id))
            cursor.execute("INSERT INTO deposit_log (user_id, amount_rub) VALUES (%s, %s)", (user_id, deposit_rub))
            bonus = deposit_bonus_amount(deposit_rub, first)
            if bonus > 0:
                cursor.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s", (bonus, user_id))
            conn.commit()
            return bonus, first


def reward_referrer_on_bet(user_id: int, bet_cost: float, percent: float = 0.03):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT referrer_id FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            if row and row["referrer_id"]:
                ref_id = row["referrer_id"]
                ref_cut = round(bet_cost * percent, 2)
                if ref_cut > 0:
                    cursor.execute(
                        "UPDATE users SET balance = balance + %s, ref_earned = ref_earned + %s WHERE user_id = %s",
                        (ref_cut, ref_cut, ref_id)
                    )
                    conn.commit()
                    return ref_id, ref_cut
            return None, 0.0

def log_live_drop(user_id: int, username: str, event_type: str, title: str, icon: str):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO live_drops (user_id, username, event_type, title, icon) VALUES (%s, %s, %s, %s, %s)",
                (user_id, username, event_type, title, icon)
            )
            cursor.execute("DELETE FROM live_drops WHERE id NOT IN (SELECT id FROM live_drops ORDER BY id DESC LIMIT 50)")
            conn.commit()

def get_live_feed(limit: int = 15):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT d.id, d.user_id, d.username, d.event_type, d.title, d.icon, u.photo_url, u.first_name "
                "FROM live_drops d LEFT JOIN users u ON u.user_id = d.user_id ORDER BY d.id DESC LIMIT %s", (limit,))
            rows = cursor.fetchall()
            feed = []
            for r in rows:
                name = ((r["username"] or r["first_name"] or "Игрок")).strip().lstrip("@") or "Игрок"
                feed.append({
                    "id": r["id"], "uid": r["user_id"], "name": name, "photo": r["photo_url"],
                    "user": mask_username(r["username"]), "event_type": r["event_type"], "title": r["title"], "icon": r["icon"]
                })
            # Только реальные события: выдуманные выигрыши вводят игроков в заблуждение
            return feed

def find_user(query: str):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            clean_query = query.strip().lstrip("@")
            
            if clean_query.isdigit():
                cursor.execute("SELECT user_id, username, balance, tickets, ref_count, ref_earned, created_at FROM users WHERE user_id = %s", (int(clean_query),))
                row = cursor.fetchone()
                if row:
                    return {"user_id": row["user_id"], "username": f"@{row['username']}", "balance": float(row["balance"]), "tickets": row["tickets"], "ref_count": row.get("ref_count") or 0, "ref_earned": float(row.get("ref_earned") or 0.0), "created_at": row["created_at"]}
            
            cursor.execute("SELECT user_id, username, balance, tickets, ref_count, ref_earned, created_at FROM users WHERE LOWER(TRIM(LEADING '@' FROM username)) = LOWER(%s)", (clean_query,))
            row = cursor.fetchone()
            if row:
                return {"user_id": row["user_id"], "username": f"@{row['username']}", "balance": float(row["balance"]), "tickets": row["tickets"], "ref_count": row.get("ref_count") or 0, "ref_earned": float(row.get("ref_earned") or 0.0), "created_at": row["created_at"]}
                
            return None

def update_user_balance(user_id: int, amount: float):
    if not math.isfinite(float(amount)) or amount < 0:
        raise ValueError("Сумма начисления должна быть конечной и неотрицательной")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s", (amount, user_id))
            conn.commit()


def credit_stars_payment(user_id: int, charge_id: str, stars: int, rub_added: float) -> dict:
    """Идемпотентно зачисляет Stars, сумму пополнений и бонус в одной транзакции."""
    if not charge_id or stars <= 0 or rub_added <= 0:
        raise ValueError("Некорректные данные платежа")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO users (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
                (user_id,),
            )
            cursor.execute(
                "INSERT INTO stars_payments_done (charge_id, user_id, stars) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING RETURNING charge_id",
                (charge_id, user_id, stars),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return {"credited": False, "bonus": 0.0, "was_first": False}
            cursor.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s", (rub_added, user_id))
            if cursor.rowcount != 1:
                raise ValueError("Пользователь для платежа не найден")
            cursor.execute(
                "UPDATE users SET has_deposited = TRUE WHERE user_id = %s "
                "AND COALESCE(has_deposited, FALSE) = FALSE RETURNING user_id",
                (user_id,),
            )
            was_first = cursor.fetchone() is not None
            cursor.execute(
                "UPDATE users SET total_deposited = COALESCE(total_deposited, 0) + %s WHERE user_id = %s",
                (rub_added, user_id),
            )
            cursor.execute("INSERT INTO deposit_log (user_id, amount_rub) VALUES (%s, %s)", (user_id, rub_added))
            bonus = deposit_bonus_amount(rub_added, was_first)
            if bonus > 0:
                cursor.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s", (bonus, user_id))
            conn.commit()
            return {"credited": True, "bonus": bonus, "was_first": was_first}

def set_user_balance(user_id: int, exact_balance: float):
    if not math.isfinite(float(exact_balance)) or exact_balance < 0:
        raise ValueError("Баланс должен быть конечным и неотрицательным")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET balance = %s WHERE user_id = %s", (exact_balance, user_id))
            conn.commit()

def add_user_tickets(user_id: int, count: int = 1):
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise ValueError("Количество билетов должно быть положительным целым числом")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET tickets = tickets + %s WHERE user_id = %s", (count, user_id))
            conn.commit()

def log_game(user_id: int, username: str, stars: int, chance: int, cost: float, is_win: bool, recipient: str, tickets_won: int = 0):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            clean_user = username.strip().lstrip("@")
            clean_rec = recipient.strip().lstrip("@")
            cursor.execute(
                "INSERT INTO games (user_id, username, stars, chance, cost, is_win, tickets_won, recipient) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (user_id, clean_user, stars, chance, cost, 1 if is_win else 0, tickets_won, clean_rec)
            )
            conn.commit()

def get_stats():
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) as count FROM users")
            total_users = cursor.fetchone()["count"]

            cursor.execute("SELECT COUNT(*) as total_games, COALESCE(SUM(cost), 0) as turnover, COALESCE(SUM(is_win), 0) as wins, COALESCE(SUM(tickets_won), 0) as tickets FROM games")
            games_row = cursor.fetchone()

            return {
                "total_users": total_users,
                "total_games": games_row["total_games"],
                "total_turnover": round(float(games_row["turnover"]), 2),
                "total_wins": games_row["wins"],
                "total_tickets": games_row["tickets"]
            }


# ===================== АТОМАРНЫЕ СПИСАНИЯ =====================

def try_spend_balance(user_id: int, amount: float):
    """Списывает amount с баланса одним запросом. Возвращает новый баланс или None, если средств не хватает."""
    if not math.isfinite(float(amount)) or amount <= 0:
        return None
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET balance = balance - %s WHERE user_id = %s AND balance >= %s RETURNING balance",
                (amount, user_id, amount)
            )
            row = cursor.fetchone()
            conn.commit()
            return float(row["balance"]) if row else None

def try_spend_tickets(user_id: int, count: int):
    """Списывает билеты одним запросом. Возвращает новый остаток или None, если билетов не хватает."""
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        return None
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET tickets = tickets - %s WHERE user_id = %s AND tickets >= %s RETURNING tickets",
                (count, user_id, count)
            )
            row = cursor.fetchone()
            conn.commit()
            return int(row["tickets"]) if row else None


def create_shop_order_atomic(user_id: int, username: str, gift_name: str, ticket_cost: int):
    """Списывает билеты и создаёт заказ магазина в одной транзакции."""
    if ticket_cost <= 0:
        raise ValueError("Некорректная цена товара")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET tickets = tickets - %s WHERE user_id = %s AND tickets >= %s RETURNING tickets",
                (ticket_cost, user_id, ticket_cost),
            )
            user = cursor.fetchone()
            if not user:
                conn.rollback()
                return None
            cursor.execute(
                "INSERT INTO shop_orders (user_id, username, gift_name, ticket_cost, status) "
                "VALUES (%s, %s, %s, %s, 'pending') RETURNING id",
                (user_id, (username or "").strip().lstrip("@"), gift_name, ticket_cost),
            )
            order = cursor.fetchone()
            conn.commit()
            return {"order_id": int(order["id"]), "tickets": int(user["tickets"])}


def cancel_shop_order_atomic(order_id: int):
    """Атомарно отменяет заказ в processing и возвращает билеты ровно один раз."""
    if order_id <= 0:
        return None
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE shop_orders SET status = 'cancelled' "
                "WHERE id = %s AND status = 'processing' "
                "RETURNING user_id, ticket_cost",
                (order_id,),
            )
            order = cursor.fetchone()
            if not order:
                conn.rollback()
                return None
            user_id = order["user_id"]
            ticket_cost = int(order["ticket_cost"])
            cursor.execute(
                "UPDATE users SET tickets = tickets + %s WHERE user_id = %s RETURNING tickets",
                (ticket_cost, user_id),
            )
            user = cursor.fetchone()
            if not user:
                raise RuntimeError("Не найден пользователь для возврата билетов")
            conn.commit()
            return {
                "user_id": int(user_id),
                "ticket_cost": ticket_cost,
                "tickets": int(user["tickets"]),
            }

_CLAIMABLE_TABLES = ("payout_requests", "shop_orders")

def claim_request(table: str, req_id: int) -> bool:
    """Атомарно переводит заявку pending -> processing. True, если заявку «захватили» именно мы
    (защита от двойного нажатия кнопок админом и двойной выплаты)."""
    if table not in _CLAIMABLE_TABLES:
        raise ValueError("bad table")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"UPDATE {table} SET status = 'processing' WHERE id = %s AND status = 'pending' RETURNING id",
                (req_id,)
            )
            ok = cursor.fetchone() is not None
            conn.commit()
            return ok



def cancel_payout_atomic(req_id: int):
    """Атомарно отменяет processing-заявку и возвращает её стоимость пользователю ровно один раз."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE payout_requests
                SET status = 'cancelled_refunded'
                WHERE id = %s AND status = 'processing'
                RETURNING user_id, cost
                """,
                (req_id,),
            )
            payout = cursor.fetchone()
            if payout is None:
                conn.rollback()
                return None

            user_id = payout["user_id"]
            cost = payout["cost"]
            cursor.execute(
                "UPDATE users SET balance = balance + %s WHERE user_id = %s RETURNING user_id",
                (cost, user_id),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return None

            conn.commit()
            return {"user_id": user_id, "cost": cost}


def complete_payout_request(req_id: int, status: str) -> bool:
    """Разрешает только известные финальные статусы и переход processing -> completed."""
    if status not in {"completed_sf", "completed_manual"}:
        raise ValueError("bad payout status")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE payout_requests SET status = %s WHERE id = %s AND status = 'processing' RETURNING id",
                (status, req_id),
            )
            completed = cursor.fetchone() is not None
            conn.commit()
            return completed

def release_request(table: str, req_id: int):
    """Возвращает заявку из processing в pending (например, если выплата не прошла)."""
    if table not in _CLAIMABLE_TABLES:
        raise ValueError("bad table")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"UPDATE {table} SET status = 'pending' WHERE id = %s AND status = 'processing'", (req_id,))
            conn.commit()

def mark_app_opened(user_id: int):
    """Фиксирует, что игрок открыл Mini App (для воронки)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET app_opened_at = CURRENT_TIMESTAMP WHERE user_id = %s AND app_opened_at IS NULL", (user_id,))
            conn.commit()


# ===================== АВТОМАТИЧЕСКАЯ ПРОВЕРКА РЕФЕРАЛОВ =====================

def record_referral_activity(user_id: int):
    """Учитывает максимум один активный день в сутки по московскому времени."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO referral_activity_days (user_id, activity_day)
                SELECT user_id, (NOW() AT TIME ZONE 'Europe/Moscow')::date
                FROM users WHERE user_id = %s AND referrer_id IS NOT NULL
                ON CONFLICT (user_id, activity_day) DO NOTHING
            """, (user_id,))
            cursor.execute("""
                SELECT u.referrer_id, COALESCE(u.ref_reward_status, 'not_ready') AS status,
                       COUNT(a.activity_day) AS active_days,
                       MIN(a.created_at) AS first_active_at,
                       MAX(a.created_at) AS last_active_at,
                       u.ref_profile_checked_at
                FROM users u
                LEFT JOIN referral_activity_days a ON a.user_id = u.user_id
                WHERE u.user_id = %s AND u.referrer_id IS NOT NULL
                GROUP BY u.referrer_id, u.ref_reward_status, u.ref_profile_checked_at
            """, (user_id,))
            row = cursor.fetchone()
            conn.commit()
    if not row or row["status"] in ("approved", "rejected"):
        return None
    first, last = row["first_active_at"], row["last_active_at"]
    span_hours = (last - first).total_seconds() / 3600 if first and last else 0
    if int(row["active_days"] or 0) < REF_MIN_ACTIVE_DAYS or span_hours < REF_MIN_SPAN_DAYS * 24:
        return None
    checked = row.get("ref_profile_checked_at")
    if checked:
        with get_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute("SELECT (%s < NOW() - INTERVAL '1 day') AS due", (checked,))
                if not cursor.fetchone()["due"]:
                    return None
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE users SET ref_reward_status = 'pending'
                WHERE user_id = %s AND COALESCE(ref_reward_status, 'not_ready') NOT IN ('approved', 'rejected')
            """, (user_id,))
            conn.commit()
    return {"user_id": user_id, "referrer_id": row["referrer_id"], "active_days": int(row["active_days"]), "span_hours": span_hours}


def save_referral_profile_check(user_id: int, has_photo: bool, gift_count: int, is_premium: bool):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE users
                SET ref_has_photo = %s, ref_gifts_count = %s, ref_is_premium = %s,
                    ref_profile_checked_at = NOW()
                WHERE user_id = %s AND COALESCE(ref_reward_status, 'not_ready') NOT IN ('approved', 'rejected')
            """, (bool(has_photo), max(0, int(gift_count)), bool(is_premium), user_id))
            conn.commit()


def review_referral(user_id: int, approve: bool = True):
    """Однократно фиксирует решение по рефералу; билет начисляется атомарно с одобрением."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT referrer_id, ref_reward_status FROM users WHERE user_id = %s FOR UPDATE", (user_id,))
            row = cursor.fetchone()
            if not row or row["ref_reward_status"] != "pending" or not row["referrer_id"]:
                return None

            if not approve:
                cursor.execute("""
                    UPDATE users
                    SET ref_reward_status = 'rejected', ref_reward_qualified = FALSE
                    WHERE user_id = %s AND ref_reward_status = 'pending'
                    RETURNING user_id
                """, (user_id,))
                if cursor.fetchone() is None:
                    conn.rollback()
                    return None
                conn.commit()
                return {"approved": False, "referrer_id": row["referrer_id"], "tickets": None}

            cursor.execute("""
                UPDATE users
                SET ref_reward_status = 'approved', ref_reward_qualified = TRUE,
                    ref_rewarded_at = NOW()
                WHERE user_id = %s AND ref_reward_status = 'pending'
                RETURNING user_id
            """, (user_id,))
            if cursor.fetchone() is None:
                conn.rollback()
                return None
            cursor.execute(
                "UPDATE users SET tickets = tickets + %s WHERE user_id = %s RETURNING tickets",
                (REF_TICKETS, row["referrer_id"]),
            )
            ref_row = cursor.fetchone()
            if ref_row is None:
                conn.rollback()
                return None
            conn.commit()
            return {"approved": True, "referrer_id": row["referrer_id"],
                    "tickets": int(ref_row["tickets"])}


def get_referral_details(referrer_id: int, limit: int = 100) -> list:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT u.user_id, u.username, u.created_at,
                       COALESCE(u.ref_reward_status, 'not_ready') AS reward_status,
                       COALESCE(u.ref_gifts_count, 0) AS gifts_count,
                       COALESCE(u.ref_has_photo, FALSE) AS has_photo,
                       COALESCE(u.ref_is_premium, FALSE) AS is_premium,
                       COUNT(a.activity_day) AS active_days,
                       MIN(a.created_at) AS first_active_at,
                       MAX(a.created_at) AS last_active_at
                FROM users u
                LEFT JOIN referral_activity_days a ON a.user_id = u.user_id
                WHERE u.referrer_id = %s
                GROUP BY u.user_id, u.username, u.created_at, u.ref_reward_status,
                         u.ref_gifts_count, u.ref_has_photo, u.ref_is_premium
                ORDER BY u.created_at DESC LIMIT %s
            """, (referrer_id, limit))
            rows = [dict(r) for r in cursor.fetchall()]
    for row in rows:
        row["active_days"] = int(row.get("active_days") or 0)
        row["gifts_count"] = int(row.get("gifts_count") or 0)
        row["span_hours"] = ((row["last_active_at"] - row["first_active_at"]).total_seconds() / 3600
                             if row.get("first_active_at") and row.get("last_active_at") else 0)
    return rows


def get_maintenance_state() -> dict:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT setting_value FROM app_settings WHERE setting_key = 'maintenance_enabled'")
            enabled_row = cursor.fetchone()
            cursor.execute("SELECT setting_value FROM app_settings WHERE setting_key = 'maintenance_message'")
            message_row = cursor.fetchone()
            return {
                "enabled": bool(enabled_row and str(enabled_row["setting_value"]).lower() in ("1", "true", "yes", "on")),
                "message": message_row["setting_value"] if message_row else "В Lucky Stars проводится техническое обслуживание. Попробуйте зайти немного позже."
            }


def set_maintenance_state(enabled: bool, message: str = None) -> dict:
    message = (message or "").strip()[:500] or "В Lucky Stars проводится техническое обслуживание. Попробуйте зайти немного позже."
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO app_settings (setting_key, setting_value, updated_at)
                VALUES ('maintenance_enabled', %s, NOW())
                ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, updated_at = NOW()
            """, ("true" if enabled else "false",))
            cursor.execute("""
                INSERT INTO app_settings (setting_key, setting_value, updated_at)
                VALUES ('maintenance_message', %s, NOW())
                ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, updated_at = NOW()
            """, (message,))
            conn.commit()
    return {"enabled": bool(enabled), "message": message}


def count_approved_referrals(user_id: int) -> int:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM users WHERE referrer_id = %s AND ref_reward_status = 'approved'", (user_id,))
            return int(cursor.fetchone()["n"])



# ===================== ЕЖЕДНЕВНЫЙ БОНУС =====================

MSK = timezone(timedelta(hours=3))

def msk_today():
    return datetime.now(MSK).date()

def _daily_view(last_daily, streak, rewards):
    today = msk_today()
    streak = streak or 0
    n = len(rewards)
    if last_daily == today:
        can_claim = False
        current = streak
        done_days = ((streak - 1) % n) + 1 if streak > 0 else 0
    elif last_daily == today - timedelta(days=1):
        can_claim = True
        current = streak
        done_days = current % n
    else:
        can_claim = True
        current = 0
        done_days = 0
    return {
        "can_claim": can_claim,
        "streak": current,
        "done_days": done_days,
        "next_day": (done_days + 1) if can_claim else None,
        "rewards": [{"day": i + 1, "tickets": t, "rub": r} for i, (t, r) in enumerate(rewards)],
    }

def get_daily_status(user_id: int, rewards):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT last_daily, daily_streak FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            if not row:
                return _daily_view(None, 0, rewards)
            return _daily_view(row["last_daily"], row["daily_streak"], rewards)

def claim_daily_bonus(user_id: int, rewards):
    """Выдаёт ежедневный бонус (билеты и/или рубли на баланс) не чаще раза в сутки по МСК.
    Серия дней подряд продвигает награду по кругу из len(rewards) дней."""
    today = msk_today()
    n = len(rewards)
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT last_daily, daily_streak FROM users WHERE user_id = %s FOR UPDATE", (user_id,))
            row = cursor.fetchone()
            if not row:
                return {"success": False, "error": "Пользователь не найден"}

            last, streak = row["last_daily"], row["daily_streak"] or 0
            if last == today:
                return {"success": False, "error": "Сегодня бонус уже получен. Приходите завтра!"}

            streak = streak + 1 if last == today - timedelta(days=1) else 1
            tickets, rub = rewards[(streak - 1) % n]

            cursor.execute(
                "UPDATE users SET tickets = tickets + %s, balance = balance + %s, last_daily = %s, daily_streak = %s "
                "WHERE user_id = %s RETURNING balance, tickets",
                (tickets, rub, today, streak, user_id)
            )
            res = cursor.fetchone()
            conn.commit()
            return {
                "success": True,
                "day": ((streak - 1) % n) + 1,
                "streak": streak,
                "tickets": tickets,
                "rub": rub,
                "new_balance": round(float(res["balance"]), 2),
                "new_tickets": int(res["tickets"]),
            }


# ===================== КЕЙСЫ =====================

def log_case_open(user_id: int, username: str, case_id: str, cost: float,
                  prize_type: str, prize_title: str, prize_value: float):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO case_opens (user_id, username, case_id, cost, prize_type, prize_title, prize_value) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (user_id, username.strip().lstrip("@"), case_id, cost, prize_type, prize_title, prize_value)
            )
            conn.commit()

def get_case_stats():
    """Оборот кейсов и реальный RTP (сколько отдано от того, что принято) — по каждому кейсу и в сумме."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT case_id, COUNT(*) AS opens,
                       COALESCE(SUM(cost), 0) AS turnover,
                       COALESCE(SUM(prize_value), 0) AS paid
                FROM case_opens GROUP BY case_id ORDER BY case_id
            """)
            rows = cursor.fetchall()
            return [
                {"case_id": r["case_id"], "opens": r["opens"],
                 "turnover": round(float(r["turnover"]), 2), "paid": round(float(r["paid"]), 2)}
                for r in rows
            ]


# ===================== ЕЖЕДНЕВНЫЙ КЕЙС И ПОДАРКИ =====================

def claim_daily_case(user_id: int) -> bool:
    """Атомарно занимает открытие. Кейс доступен раз в 24 часа с момента прошлого открытия.
    Игроки, открывшие кейс по старому правилу (календарный день МСК), ждут до полуночи один раз."""
    today = msk_today()
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET daily_case_at = NOW() WHERE user_id = %s AND ("
                "(daily_case_at IS NOT NULL AND daily_case_at <= NOW() - INTERVAL '24 hours') OR "
                "(daily_case_at IS NULL AND (daily_case_last IS NULL OR daily_case_last < %s))) RETURNING user_id",
                (user_id, today)
            )
            ok = cursor.fetchone() is not None
            conn.commit()
            return ok

def release_daily_case(user_id: int):
    """Возвращает открытие, если приз выдать не удалось."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET daily_case_at = NULL, daily_case_last = NULL WHERE user_id = %s", (user_id,))
            conn.commit()

def get_daily_case_status(user_id: int):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT daily_case_last, EXTRACT(EPOCH FROM (daily_case_at + INTERVAL '24 hours' - NOW())) AS left_s "
                "FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
    if not row:
        return {"can_open": True, "seconds_left": 0}
    if row["left_s"] is not None:
        left = max(0, int(float(row["left_s"])))
        return {"can_open": left <= 0, "seconds_left": left}
    today, last = msk_today(), row["daily_case_last"]
    if last is not None and last >= today:   # открыт по старому правилу — ждём до полуночи МСК
        nxt = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=MSK)
        return {"can_open": False, "seconds_left": max(0, int((nxt - datetime.now(MSK)).total_seconds()))}
    return {"can_open": True, "seconds_left": 0}

def create_user_gift(user_id: int, name: str, icon: str, value: float, source: str = "free",
                     image: str = None, ttl_hours: float = None, stock_id: int = None,
                     stock_key: str = None, cursor=None) -> int:
    """Создаёт подарок. Можно передать cursor, чтобы включить вставку в транзакцию открытия кейса."""
    def _insert(cur):
        cur.execute(
            "INSERT INTO user_gifts (user_id, gift_name, icon, value_rub, source, image, expires_at, stock_id, stock_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, "
            "CASE WHEN %s::float IS NULL THEN NULL ELSE NOW() + %s::float * INTERVAL '1 hour' END, %s, %s) RETURNING id",
            (user_id, name, icon, value, source, image, ttl_hours, ttl_hours, stock_id, stock_key)
        )
        return int(cur.fetchone()["id"])

    if cursor is not None:
        return _insert(cursor)
    with get_connection() as conn:
        with conn.cursor() as cur:
            gid = _insert(cur)
            conn.commit()
            return gid


def expire_overdue_gifts(user_id: int = None):
    """Сжигает просроченные подарки (owned -> expired). Возвращает список сгоревших."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", (_NFT_STOCK_LOCK_A, _NFT_STOCK_LOCK_B))
            q = ("UPDATE user_gifts SET status = 'expired' WHERE status = 'owned' "
                 "AND expires_at IS NOT NULL AND expires_at <= NOW()")
            args = ()
            if user_id is not None:
                q += " AND user_id = %s"
                args = (user_id,)
            cursor.execute(q + " RETURNING id, user_id, gift_name, icon, value_rub, stock_id", args)
            rows = [dict(r) for r in cursor.fetchall()]
            stock_ids = [r["stock_id"] for r in rows if r.get("stock_id") is not None]
            if stock_ids:
                cursor.execute("""
                    UPDATE nft_stock SET status = 'available', reserved_gift_id = NULL, updated_at = NOW()
                    WHERE id = ANY(%s) AND status = 'reserved'
                """, (stock_ids,))
            conn.commit()
            return rows


# ---------------- Физический склад NFT и атомарное открытие кейсов ----------------

class CaseOpenError(Exception):
    pass

class InsufficientCaseBalance(CaseOpenError):
    pass

class DailyCaseUnavailable(CaseOpenError):
    pass

class NoEligibleCasePrizes(CaseOpenError):
    pass

class NftStockRace(CaseOpenError):
    pass

# Advisory lock существует даже когда в таблице нет строк: защищает zero-stock гонки.
_NFT_STOCK_LOCK_A = 724119
_NFT_STOCK_LOCK_B = 31007

def stock_adjusted_prizes(prizes: list, available_counts: dict = None) -> list:
    """Сохраняет все призы; отсутствие NFT на складе означает ожидание закупки, а не исключение из кейса."""
    eligible = [dict(p) for p in prizes]
    if not eligible:
        return []
    source_total = sum(max(0, int(p.get("weight", 0))) for p in eligible)
    if source_total <= 0:
        return []
    exact = [max(0, int(p.get("weight", 0))) * 10000 / source_total for p in eligible]
    weights = [int(x) for x in exact]
    remainder = 10000 - sum(weights)
    order = sorted(range(len(exact)), key=lambda i: (exact[i] - weights[i], -i), reverse=True)
    for i in order[:remainder]:
        weights[i] += 1
    out = []
    for prize, weight in zip(eligible, weights):
        if weight > 0:
            prize["weight"] = weight
            prize["chance"] = round(weight / 100, 2)
            out.append(prize)
    if sum(p["weight"] for p in out) != 10000:
        total = sum(p["weight"] for p in out)
        exact2 = [p["weight"] * 10000 / total for p in out]
        base = [int(x) for x in exact2]
        rem = 10000 - sum(base)
        order2 = sorted(range(len(out)), key=lambda i: (exact2[i] - base[i], -i), reverse=True)
        for i in order2[:rem]:
            base[i] += 1
        for p, w in zip(out, base):
            p["weight"], p["chance"] = w, round(w / 100, 2)
    return out

def nft_stock_counts() -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT stock_key, COUNT(*) AS n FROM nft_stock WHERE status = 'available' GROUP BY stock_key")
            return {r["stock_key"]: int(r["n"]) for r in cur.fetchall()}

def nft_stock_summary() -> list:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT stock_key, status, COUNT(*) AS n,
                       COALESCE(SUM(acquisition_cost), 0) AS cost
                FROM nft_stock GROUP BY stock_key, status ORDER BY stock_key, status
            """)
            return [dict(r) for r in cur.fetchall()]

def list_pending_nft_gifts(limit: int = 50) -> list:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, user_id, gift_name, stock_key, status, created_at
                FROM user_gifts
                WHERE stock_key IS NOT NULL AND stock_id IS NULL AND status IN ('owned', 'requested')
                ORDER BY id LIMIT %s
            """, (max(1, min(int(limit), 100)),))
            return [dict(row) for row in cur.fetchall()]


def nft_stock_items(limit: int = 30) -> list:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, stock_key, asset_ref, acquisition_cost, status, reserved_gift_id, added_at
                FROM nft_stock ORDER BY id DESC LIMIT %s
            """, (max(1, min(int(limit), 100)),))
            return [dict(r) for r in cur.fetchall()]

def nft_stock_add(stock_key: str, asset_ref: str, acquisition_cost: float) -> int:
    asset_ref = (asset_ref or "").strip()
    if not stock_key or not asset_ref or len(asset_ref) > 512 or float(acquisition_cost) < 0:
        raise ValueError("Некорректные данные NFT")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (_NFT_STOCK_LOCK_A, _NFT_STOCK_LOCK_B))
            cur.execute("""
                INSERT INTO nft_stock (stock_key, asset_ref, acquisition_cost)
                VALUES (%s, %s, %s) RETURNING id
            """, (stock_key, asset_ref, round(float(acquisition_cost), 2)))
            stock_id = int(cur.fetchone()["id"])
            # Новый экземпляр автоматически закрывает самое старое обязательство по этому типу NFT.
            cur.execute("""
                SELECT id FROM user_gifts
                WHERE stock_key = %s AND stock_id IS NULL AND status IN ('owned', 'requested')
                ORDER BY id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            """, (stock_key,))
            pending = cur.fetchone()
            if pending:
                cur.execute("""
                    UPDATE nft_stock
                    SET status = 'reserved', reserved_gift_id = %s, updated_at = NOW()
                    WHERE id = %s AND status = 'available'
                """, (int(pending["id"]), stock_id))
                cur.execute("UPDATE user_gifts SET stock_id = %s WHERE id = %s AND stock_id IS NULL",
                            (stock_id, int(pending["id"])))
            conn.commit()
            return stock_id

def register_nft_deposit(asset_ref: str, sender_user_id: int = None, sender_username: str = None,
                         stock_key: str = None, gift_name: str = "Telegram NFT", icon: str = "💠",
                         value_rub: float = 0, image: str = None, raw_metadata: dict = None) -> dict:
    """Регистрирует входящий Telegram NFT идемпотентно. Неизвестный отправитель остаётся на ручной проверке."""
    asset_ref = (asset_ref or "").strip()
    if not asset_ref or len(asset_ref) > 512:
        raise ValueError("Некорректный идентификатор NFT")
    if value_rub < 0:
        raise ValueError("Стоимость NFT не может быть отрицательной")
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Сериализуем одновременные события для одного asset_ref, даже пока строки ещё нет.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (asset_ref,))
            cur.execute("SELECT id, status, user_gift_id FROM nft_deposits WHERE asset_ref = %s FOR UPDATE", (asset_ref,))
            existing = cur.fetchone()
            if existing:
                conn.commit()
                return {"duplicate": True, "id": int(existing["id"]), "status": existing["status"], "user_gift_id": existing["user_gift_id"]}
            if sender_user_id is not None:
                cur.execute("SELECT user_id FROM users WHERE user_id = %s", (sender_user_id,))
                if not cur.fetchone():
                    # Неизвестный проекту отправитель не может быть автоматически зачислен из-за FK/защиты от чужих ID.
                    sender_user_id = None
            status = "review" if sender_user_id is None else "credited"
            cur.execute("""
                INSERT INTO nft_deposits
                    (asset_ref, sender_user_id, sender_username, stock_key, gift_name, icon, value_rub, status, raw_metadata, credited_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s = 'credited' THEN NOW() ELSE NULL END)
                RETURNING id
            """, (asset_ref, sender_user_id, (sender_username or "").strip().lstrip("@") or None,
                  stock_key, gift_name, icon, round(float(value_rub), 2), status,
                  Json(raw_metadata) if raw_metadata is not None else None, status))
            deposit_id = int(cur.fetchone()["id"])
            gift_id = None
            if sender_user_id is not None:
                gift_id = create_user_gift(sender_user_id, gift_name, icon, value_rub,
                                           source="user_deposit", image=image, cursor=cur)
                cur.execute("UPDATE nft_deposits SET user_gift_id = %s WHERE id = %s", (gift_id, deposit_id))
            conn.commit()
            return {"duplicate": False, "id": deposit_id, "status": status, "user_gift_id": gift_id}


def list_nft_deposits(status: str = None, limit: int = 50) -> list:
    with get_connection() as conn:
        with conn.cursor() as cur:
            if status:
                cur.execute("SELECT * FROM nft_deposits WHERE status = %s ORDER BY id DESC LIMIT %s", (status, max(1, min(int(limit), 100))))
            else:
                cur.execute("SELECT * FROM nft_deposits ORDER BY id DESC LIMIT %s", (max(1, min(int(limit), 100)),))
            return [dict(row) for row in cur.fetchall()]


def reject_nft_deposit(deposit_id: int, note: str = None) -> bool:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE nft_deposits SET status = 'rejected', review_note = %s WHERE id = %s AND status = 'review'", (note, deposit_id))
            changed = cur.rowcount == 1
            conn.commit()
            return changed


def approve_nft_deposit(deposit_id: int, user_id: int) -> dict:
    """Однократно зачисляет находящийся на проверке подарок указанному игроку."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM nft_deposits WHERE id = %s FOR UPDATE", (deposit_id,))
            row = cur.fetchone()
            if not row or row["status"] != "review":
                conn.rollback()
                return None
            metadata = row.get("raw_metadata") or {}
            claimed_sender_id = metadata.get("sender_user_id") if isinstance(metadata, dict) else None
            if claimed_sender_id is not None and int(claimed_sender_id) != int(user_id):
                conn.rollback()
                return None
            cur.execute("SELECT user_id FROM users WHERE user_id = %s", (user_id,))
            if not cur.fetchone():
                conn.rollback()
                return None
            gift_id = create_user_gift(user_id, row["gift_name"], row["icon"], float(row["value_rub"]),
                                       source="user_deposit", cursor=cur)
            cur.execute("""UPDATE nft_deposits SET sender_user_id = %s, user_gift_id = %s,
                           status = 'credited', credited_at = NOW() WHERE id = %s AND status = 'review'""",
                        (user_id, gift_id, deposit_id))
            if cur.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            return {"id": deposit_id, "user_gift_id": gift_id, "user_id": user_id}


def _pick_weighted_prize(prizes: list, roll: int) -> dict:
    acc = 0
    for p in prizes:
        acc += int(p["weight"])
        if roll < acc:
            return p
    raise NoEligibleCasePrizes("Сумма весов кейса не равна 10 000")

def open_case_atomic(user_id: int, username: str, case_id: str, price: float,
                     prizes: list, roll: int, daily: bool = False,
                     ttl_hours: float = None, fair_meta: dict = None) -> dict:
    """Claim/списание, stock snapshot, выбор, reserve, выдача и case_opens в одной транзакции."""
    if not 0 <= int(roll) < 10000:
        raise ValueError("roll должен быть в диапазоне 0..9999")
    clean_user = (username or "").strip().lstrip("@")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (_NFT_STOCK_LOCK_A, _NFT_STOCK_LOCK_B))
            if daily:
                today = msk_today()
                cur.execute(
                    "UPDATE users SET daily_case_at = NOW() WHERE user_id = %s AND ("
                    "(daily_case_at IS NOT NULL AND daily_case_at <= NOW() - INTERVAL '24 hours') OR "
                    "(daily_case_at IS NULL AND (daily_case_last IS NULL OR daily_case_last < %s))) RETURNING user_id",
                    (user_id, today)
                )
                if cur.fetchone() is None:
                    raise DailyCaseUnavailable("Ежедневный кейс уже открыт")
            else:
                cur.execute(
                    "UPDATE users SET balance = balance - %s WHERE user_id = %s AND balance >= %s RETURNING balance",
                    (round(float(price), 2), user_id, round(float(price), 2))
                )
                if cur.fetchone() is None:
                    raise InsufficientCaseBalance("Недостаточно средств на балансе")

            cur.execute("SELECT stock_key, COUNT(*) AS n FROM nft_stock WHERE status = 'available' GROUP BY stock_key")
            counts = {r["stock_key"]: int(r["n"]) for r in cur.fetchall()}
            effective = stock_adjusted_prizes(prizes, counts)
            if not effective or sum(p["weight"] for p in effective) != 10000:
                raise NoEligibleCasePrizes("Нет доступных призов для открытия")
            prize = _pick_weighted_prize(effective, int(roll))
            gift_id = None
            payout_id = None

            if prize["type"] == "rub":
                cur.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s",
                            (float(prize["amount"]), user_id))
            elif prize["type"] == "tickets":
                cur.execute("UPDATE users SET tickets = tickets + %s WHERE user_id = %s",
                            (int(prize["amount"]), user_id))
            elif prize["type"] == "gift":
                stock_id = None
                stock_key = prize.get("stock_key") if prize.get("is_nft") else None
                if stock_key:
                    cur.execute("""
                        SELECT id FROM nft_stock
                        WHERE stock_key = %s AND status = 'available'
                        ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
                    """, (stock_key,))
                    stock = cur.fetchone()
                    # При нулевом остатке фиксируем выигрыш как ожидающий закупки.
                    if stock:
                        stock_id = int(stock["id"])
                gift_id = create_user_gift(
                    user_id, prize["name"], prize["icon"], prize["value"],
                    source="free" if daily else "paid", image=prize.get("image"),
                    ttl_hours=ttl_hours if daily and prize.get("conditions") else None,
                    stock_id=stock_id, stock_key=stock_key, cursor=cur,
                )
                if stock_id is not None:
                    cur.execute("""
                        UPDATE nft_stock SET status = 'reserved', reserved_gift_id = %s, updated_at = NOW()
                        WHERE id = %s AND status = 'available'
                    """, (gift_id, stock_id))
                    if cur.rowcount != 1:
                        raise NftStockRace("Не удалось зарезервировать NFT")
            elif prize["type"] == "stars":
                cur.execute("""
                    INSERT INTO payout_requests (user_id, username, recipient, stars, cost, status, kind)
                    VALUES (%s, %s, %s, %s, %s, 'pending', 'case') RETURNING id
                """, (user_id, clean_user, clean_user, int(prize["amount"]), round(float(price), 2)))
                payout_id = int(cur.fetchone()["id"])
            else:
                raise ValueError("Неизвестный тип приза")

            cur.execute("""
                INSERT INTO case_opens
                    (user_id, username, case_id, cost, prize_type, prize_title, prize_value)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (user_id, clean_user, case_id, round(float(price), 2),
                  prize["type"], prize["title"], round(float(prize["value"]), 2)))
            cur.execute("SELECT balance, tickets FROM users WHERE user_id = %s", (user_id,))
            user = cur.fetchone()
            if fair_meta:
                fair_params = {
                    "case": case_id,
                    "effective_weights": [
                        {"title": p["title"], "weight": p["weight"], "stock_key": p.get("stock_key")}
                        for p in effective
                    ],
                }
                fair_result = {
                    "roll": int(roll), "prize": prize["title"], "stock_key": prize.get("stock_key")
                }
                cur.execute("""
                    INSERT INTO fair_log (user_id, game, seed_hash, client_seed, nonce, params, result)
                    VALUES (%s, 'cases', %s, %s, %s, %s, %s)
                """, (
                    user_id,
                    hashlib.sha256(fair_meta["server_seed"].encode()).hexdigest(),
                    fair_meta["client_seed"], fair_meta["nonce"],
                    Json(fair_params), Json(fair_result),
                ))
            conn.commit()
            return {
                "prize": prize, "gift_id": gift_id, "payout_id": payout_id,
                "balance": round(float(user["balance"]), 2), "tickets": int(user["tickets"]),
                "effective_prizes": effective, "stock_counts": counts,
            }


_GIFT_COLS = ("id, gift_name, icon, value_rub, status, source, image, stock_id, stock_key, "
              "CASE WHEN expires_at IS NULL THEN NULL "
              "ELSE GREATEST(0, EXTRACT(EPOCH FROM (expires_at - NOW()))) END AS seconds_left")

def _gift_row(r):
    left = r["seconds_left"]
    return {"id": r["id"], "name": r["gift_name"], "icon": r["icon"], "value": float(r["value_rub"]),
            "status": r["status"], "source": r["source"] or "free", "image": r["image"],
            "stock_id": r.get("stock_id"), "stock_key": r.get("stock_key"),
            "awaiting_stock": bool(r.get("stock_key") and r.get("stock_id") is None),
            "seconds_left": int(left) if (left is not None and r["status"] == "owned") else None}

def list_user_gifts(user_id: int):
    expire_overdue_gifts(user_id)
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT {_GIFT_COLS} FROM user_gifts "
                "WHERE user_id = %s AND status IN ('owned', 'requested') ORDER BY id DESC LIMIT 50",
                (user_id,)
            )
            return [_gift_row(r) for r in cursor.fetchall()]


def get_user_gift(gift_id: int, user_id: int):
    """Подарок игрока (для проверки источника, статуса и срока перед продажей/выводом)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT {_GIFT_COLS} FROM user_gifts WHERE id = %s AND user_id = %s",
                (gift_id, user_id)
            )
            r = cursor.fetchone()
            return _gift_row(r) if r else None


def get_gift_admin(gift_id: int):
    """Административная проверка заявки, включая готовность NFT к выдаче."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_GIFT_COLS} FROM user_gifts WHERE id = %s", (gift_id,))
            row = cur.fetchone()
            return _gift_row(row) if row else None


def sell_gift_atomic(gift_id: int, user_id: int, sell_rate: float) -> dict:
    """Атомарно переводит owned -> sold и начисляет выручку."""
    if not (0 < float(sell_rate) <= 1):
        raise ValueError("Некорректный коэффициент продажи")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE user_gifts SET status = 'sold' WHERE id = %s AND user_id = %s "
                "AND status = 'owned' AND (expires_at IS NULL OR expires_at > NOW()) "
                "RETURNING value_rub",
                (gift_id, user_id),
            )
            gift = cursor.fetchone()
            if not gift:
                conn.rollback()
                return None
            price = round(float(gift["value_rub"]) * float(sell_rate), 2)
            cursor.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s RETURNING balance", (price, user_id))
            user = cursor.fetchone()
            if not user:
                raise ValueError("Пользователь не найден")
            conn.commit()
            return {"price": price, "balance": round(float(user["balance"]), 2)}


def take_gift(gift_id: int, from_status: str, to_status: str, user_id: int = None):
    """Атомарно переводит подарок из одного статуса в другой. Возвращает строку подарка или None
    (защита от двойной продажи/вывода и от чужих подарков, если задан user_id).
    Просроченный подарок (сгорающий NFT) из 'owned' уже не забрать."""
    alive = " AND (expires_at IS NULL OR expires_at > NOW())" if from_status == "owned" else ""
    delivery_ready = " AND (%s <> 'delivered' OR stock_key IS NULL OR stock_id IS NOT NULL)"
    with get_connection() as conn:
        with conn.cursor() as cursor:
            if user_id is None:
                cursor.execute(
                    "UPDATE user_gifts SET status = %s WHERE id = %s AND status = %s" + alive + delivery_ready +
                    " RETURNING id, user_id, gift_name, icon, value_rub, stock_id, stock_key",
                    (to_status, gift_id, from_status, to_status)
                )
            else:
                cursor.execute(
                    "UPDATE user_gifts SET status = %s WHERE id = %s AND user_id = %s AND status = %s" + alive + delivery_ready +
                    " RETURNING id, user_id, gift_name, icon, value_rub, stock_id, stock_key",
                    (to_status, gift_id, user_id, from_status, to_status)
                )
            row = cursor.fetchone()
            if row and to_status == "delivered" and row.get("stock_id") is not None:
                cursor.execute("""
                    UPDATE nft_stock SET status = 'delivered', updated_at = NOW()
                    WHERE id = %s AND status = 'reserved' AND reserved_gift_id = %s
                """, (row["stock_id"], gift_id))
                if cursor.rowcount != 1:
                    conn.rollback()
                    return None
            conn.commit()
            return dict(row) if row else None


def set_premium_flag(user_id: int, is_premium: bool):
    """Запоминаем наличие Telegram Premium из подписанных initData (обновляется при каждом заходе)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET is_premium = %s WHERE user_id = %s AND is_premium IS DISTINCT FROM %s",
                (is_premium, user_id, is_premium)
            )
            conn.commit()

def count_qualified_friends(user_id: int) -> int:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM users WHERE referrer_id = %s AND ref_qualified = TRUE", (user_id,))
            return int(cursor.fetchone()["n"])

def list_friends_to_check(referrer_id: int, limit: int = 30, recheck_minutes: int = 10):
    """Друзья с Premium, чей уровень ещё не подтверждён (не чаще раза в recheck_minutes на друга)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT user_id FROM users WHERE referrer_id = %s AND is_premium = TRUE "
                "AND COALESCE(ref_qualified, FALSE) = FALSE "
                "AND (level_checked_at IS NULL OR level_checked_at < NOW() - %s * INTERVAL '1 minute') "
                "ORDER BY user_id LIMIT %s",
                (referrer_id, recheck_minutes, limit)
            )
            return [r["user_id"] for r in cursor.fetchall()]

def save_level_check(user_id: int, level, qualified: bool):
    """Квалификация необратима: однажды засчитанный друг остаётся засчитанным."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE users SET tg_level = %s, level_checked_at = NOW(), "
                "ref_qualified = (COALESCE(ref_qualified, FALSE) OR %s) WHERE user_id = %s",
                (level, bool(qualified), user_id)
            )
            conn.commit()

# ===================== ПРОМОКОДЫ =====================

def create_promo(code: str, tickets: int, rub: float, max_uses: int, days: int = None):
    code = code.strip().upper()
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO promo_codes (code, tickets, rub, max_uses, expires_at) "
                "VALUES (%s, %s, %s, %s, CASE WHEN %s::int IS NULL THEN NULL ELSE NOW() + %s::int * INTERVAL '1 day' END) "
                "ON CONFLICT (code) DO UPDATE SET tickets = EXCLUDED.tickets, rub = EXCLUDED.rub, "
                "max_uses = EXCLUDED.max_uses, expires_at = EXCLUDED.expires_at, active = TRUE",
                (code, tickets, rub, max_uses, days, days)
            )
            conn.commit()

def set_promo_active(code: str, active: bool) -> bool:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE promo_codes SET active = %s WHERE code = %s RETURNING code", (active, code.strip().upper()))
            ok = cursor.fetchone() is not None
            conn.commit()
            return ok

def list_promos(limit: int = 20):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT code, tickets, rub, max_uses, used, active, expires_at FROM promo_codes ORDER BY created_at DESC LIMIT %s",
                (limit,)
            )
            return [dict(r) for r in cursor.fetchall()]

def redeem_promo(user_id: int, code: str) -> dict:
    """Активация промокода: один раз на игрока, с лимитом использований и сроком. Всё в одной транзакции."""
    code = (code or "").strip().upper()
    if not code or len(code) > 40:
        return {"success": False, "error": "Введите промокод"}
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT code, tickets, rub, max_uses, used, active, "
                "(expires_at IS NOT NULL AND expires_at <= NOW()) AS expired "
                "FROM promo_codes WHERE code = %s FOR UPDATE", (code,)
            )
            p = cursor.fetchone()
            if not p or not p["active"]:
                return {"success": False, "error": "Промокод не найден"}
            if p["expired"]:
                return {"success": False, "error": "Срок действия промокода истёк"}
            if p["max_uses"] and p["used"] >= p["max_uses"]:
                return {"success": False, "error": "Промокод уже закончился"}
            cursor.execute(
                "INSERT INTO promo_uses (code, user_id) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING code",
                (code, user_id)
            )
            if cursor.fetchone() is None:
                return {"success": False, "error": "Вы уже активировали этот промокод"}
            cursor.execute("UPDATE promo_codes SET used = used + 1 WHERE code = %s", (code,))
            cursor.execute(
                "UPDATE users SET tickets = tickets + %s, balance = balance + %s WHERE user_id = %s RETURNING balance, tickets",
                (p["tickets"] or 0, p["rub"] or 0, user_id)
            )
            u = cursor.fetchone()
            if not u:
                conn.rollback()
                return {"success": False, "error": "Пользователь не найден"}
            conn.commit()
            return {"success": True, "tickets": p["tickets"] or 0, "rub": float(p["rub"] or 0),
                    "new_balance": round(float(u["balance"]), 2), "new_tickets": int(u["tickets"])}


def count_deposited_friends(user_id: int) -> int:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS n FROM users WHERE referrer_id = %s AND has_deposited = TRUE", (user_id,))
            return int(cursor.fetchone()["n"])


# ===================== ВОРОНКА ДЛЯ /stats =====================

def get_funnel():
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    COUNT(*) AS total,
                    COUNT(*) FILTER (WHERE app_opened_at IS NOT NULL) AS opened,
                    COUNT(*) FILTER (WHERE has_deposited) AS deposited,
                    COUNT(*) FILTER (WHERE referrer_id IS NOT NULL) AS referred,
                    COUNT(*) FILTER (WHERE last_daily IS NOT NULL) AS daily_users,
                    COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '1 day') AS new_24h,
                    COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '7 days') AS new_7d
                FROM users
            """)
            u = cursor.fetchone()

            cursor.execute("""
                SELECT
                    COUNT(*) AS played,
                    COUNT(*) FILTER (WHERE n >= 2) AS played_2plus,
                    COUNT(*) FILTER (WHERE d >= 2) AS returned
                FROM (
                    SELECT user_id, COUNT(*) AS n, COUNT(DISTINCT created_at::date) AS d
                    FROM games GROUP BY user_id
                ) t
            """)
            g = cursor.fetchone()

            return {
                "total": u["total"], "opened": u["opened"], "deposited": u["deposited"],
                "referred": u["referred"], "daily_users": u["daily_users"],
                "new_24h": u["new_24h"], "new_7d": u["new_7d"],
                "played": g["played"] or 0, "played_2plus": g["played_2plus"] or 0,
                "returned": g["returned"] or 0,
            }


# ===================== РАССЫЛКИ И НАПОМИНАНИЯ =====================

def get_broadcast_recipients():
    """Все, кто запускал бота и не заблокировал его."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT user_id FROM users WHERE blocked IS NOT TRUE ORDER BY user_id")
            return [r["user_id"] for r in cursor.fetchall()]

def set_blocked(user_id: int, blocked: bool):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET blocked = %s WHERE user_id = %s", (blocked, user_id))
            conn.commit()

def set_notify_daily(user_id: int, on: bool):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET notify_daily = %s WHERE user_id = %s", (on, user_id))
            conn.commit()

def get_reminder_targets():
    """Кому напомнить про ежедневный бонус: брали его за последние 7 дней, но сегодня ещё не брали.
    Те, кто игнорирует напоминания дольше недели, выпадают из списка сами (без спама)."""
    today = msk_today()
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT user_id, daily_streak, last_daily FROM users
                WHERE blocked IS NOT TRUE AND notify_daily IS NOT FALSE
                  AND last_daily IS NOT NULL AND last_daily < %s AND last_daily >= %s
                """,
                (today, today - timedelta(days=7))
            )
            return [
                {"user_id": r["user_id"], "streak": r["daily_streak"] or 0,
                 "at_risk": r["last_daily"] == today - timedelta(days=1)}
                for r in cursor.fetchall()
            ]

def claim_reminder_day(day) -> bool:
    """True, если напоминания за этот день ещё не отправлялись (защита от дублей)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("INSERT INTO reminder_log (day) VALUES (%s) ON CONFLICT DO NOTHING RETURNING day", (day,))
            ok = cursor.fetchone() is not None
            conn.commit()
            return ok

def finish_reminder_day(day, sent: int):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE reminder_log SET sent = %s WHERE day = %s", (sent, day))
            conn.commit()


# ---------------- Пополнение Gram ----------------
def get_balance(user_id: int) -> float:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT balance FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            return float(row["balance"]) if row else 0.0

def gram_create_intent(user_id: int, base_nano: int, rate_rub: float, ttl_min: int):
    """Создаёт ожидаемый платёж с уникальным комментарием; сумма проверяет размер платежа."""
    base_nano = (base_nano // 10000) * 10000
    with get_connection() as conn:
        with conn.cursor() as cursor:
            for _ in range(60):
                amount = base_nano + random.randint(1000, 9999)
                cursor.execute("SELECT 1 FROM gram_deposits WHERE status = 'pending' AND amount_nano = %s", (amount,))
                if cursor.fetchone() is None:
                    break
            comment = "ls" + secrets.token_hex(5)
            cursor.execute(
                "INSERT INTO gram_deposits (user_id, comment, amount_nano, rate_rub, expires_at) "
                "VALUES (%s, %s, %s, %s, NOW() + (%s || ' minutes')::interval) RETURNING id, comment, amount_nano",
                (user_id, comment, amount, rate_rub, str(ttl_min)))
            row = cursor.fetchone()
            conn.commit()
            return dict(row)

def gram_get(intent_id: int):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM gram_deposits WHERE id = %s", (intent_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

def gram_pending():
    """Ожидающие платежи за последние 24 часа (поздний платёж зачисляется по меньшему курсу)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, user_id, comment, amount_nano, rate_rub, (expires_at < NOW()) AS expired FROM gram_deposits "
                "WHERE status = 'pending' AND created_at > NOW() - INTERVAL '24 hours'")
            return [dict(r) for r in cursor.fetchall()]

def gram_credit(intent_id: int, tx_hash: str, received_nano: int, credited_rub: float):
    """Атомарно фиксирует GRAM-платёж, баланс, депозитный журнал и бонус."""
    if not tx_hash or received_nano <= 0 or credited_rub <= 0:
        raise ValueError("Некорректные данные GRAM-платежа")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            try:
                cursor.execute(
                    "UPDATE gram_deposits SET status = 'done', tx_hash = %s, received_nano = %s, credited_rub = %s "
                    "WHERE id = %s AND status = 'pending' RETURNING user_id",
                    (tx_hash, received_nano, credited_rub, intent_id),
                )
            except Exception:
                conn.rollback()
                return None
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return None
            user_id = row["user_id"]
            cursor.execute(
                "UPDATE users SET balance = balance + %s WHERE user_id = %s RETURNING user_id",
                (credited_rub, user_id),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return None
            cursor.execute(
                "UPDATE users SET has_deposited = TRUE WHERE user_id = %s "
                "AND COALESCE(has_deposited, FALSE) = FALSE RETURNING user_id",
                (user_id,),
            )
            was_first = cursor.fetchone() is not None
            cursor.execute(
                "UPDATE users SET total_deposited = COALESCE(total_deposited, 0) + %s WHERE user_id = %s",
                (credited_rub, user_id),
            )
            cursor.execute(
                "INSERT INTO deposit_log (user_id, amount_rub) VALUES (%s, %s)",
                (user_id, credited_rub),
            )
            bonus = deposit_bonus_amount(credited_rub, was_first)
            if bonus > 0:
                cursor.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s", (bonus, user_id))
            conn.commit()
            return {"user_id": user_id, "bonus": bonus, "was_first": was_first}


# ---------------- Задания ----------------
def get_deposit_info(user_id: int):
    """(сумма пополнений ₽, пополнял ли когда-либо)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COALESCE(total_deposited, 0) AS t, COALESCE(has_deposited, FALSE) AS h FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            return (float(row["t"]), bool(row["h"])) if row else (0.0, False)

def completed_task_ids(user_id: int):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT task_id FROM completed_tasks WHERE user_id = %s", (user_id,))
            return {r["task_id"] for r in cursor.fetchall()}

def task_start(user_id: int, task_id: str):
    """Start/restart the visit timer; old timestamps must never be reusable."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """INSERT INTO task_starts (user_id, task_id, started_at)
                   VALUES (%s, %s, NOW())
                   ON CONFLICT (user_id, task_id) DO UPDATE SET started_at = NOW()""",
                (user_id, task_id),
            )
        conn.commit()

def task_started_ago(user_id: int, task_id: str):
    """Сколько секунд назад игрок нажал на ссылку задания (None — не нажимал)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT EXTRACT(EPOCH FROM (NOW() - started_at)) AS s FROM task_starts WHERE user_id = %s AND task_id = %s", (user_id, task_id))
            row = cursor.fetchone()
            return float(row["s"]) if row else None

def task_complete(user_id: int, task_id: str, reward_rub: float):
    """Atomically mark a task complete and credit its RUB reward."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO completed_tasks (user_id, task_id) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING user_id",
                (user_id, task_id),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return None
            cursor.execute(
                "UPDATE users SET balance = balance + %s WHERE user_id = %s RETURNING balance",
                (reward_rub, user_id),
            )
            row = cursor.fetchone()
            if row is None:
                conn.rollback()
                return None
            conn.commit()
            return float(row["balance"])


def task_complete_tickets(user_id: int, task_id: str, ticket_count: int = 1):
    """Atomically mark a task complete and credit its ticket reward exactly once."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO completed_tasks (user_id, task_id) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING user_id",
                (user_id, task_id),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return False
            cursor.execute(
                "UPDATE users SET tickets = tickets + %s WHERE user_id = %s RETURNING user_id",
                (ticket_count, user_id),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return False
            conn.commit()
            return True

# ---------------- Игры ----------------
from psycopg2.extras import Json

def game_instant(user_id: int, game: str, bet: float, payout: float, state: dict):
    """Мгновенная игра: атомарно списывает ставку и начисляет выигрыш. None — не хватает средств."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET balance = balance - %s + %s WHERE user_id = %s AND balance >= %s RETURNING balance", (bet, payout, user_id, bet))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return None
            cursor.execute(
                "INSERT INTO game_sessions (user_id, game, bet, status, state, payout, finished_at) VALUES (%s, %s, %s, 'done', %s, %s, NOW())",
                (user_id, game, bet, Json(state), payout))
            conn.commit()
            return float(row["balance"])

def game_start(user_id: int, game: str, bet: float, state: dict, demo: bool = False, charge: bool = True):
    """Начинает игру с состоянием. Возвращает (id сессии, баланс) или ('exists', id) / ('funds', None)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"game-session:{user_id}:{game}",))
            cursor.execute("UPDATE game_sessions SET status = 'abandoned', finished_at = NOW() WHERE user_id = %s AND game = %s AND status = 'active' AND demo", (user_id, game))
            if not demo:
                cursor.execute("SELECT id FROM game_sessions WHERE user_id = %s AND game = %s AND status = 'active' AND NOT demo LIMIT 1", (user_id, game))
                ex = cursor.fetchone()
                if ex:
                    conn.rollback()
                    return "exists", ex["id"]
                if charge:
                    cursor.execute("UPDATE users SET balance = balance - %s WHERE user_id = %s AND balance >= %s RETURNING balance", (bet, user_id, bet))
                    row = cursor.fetchone()
                    if not row:
                        conn.rollback()
                        return "funds", None
                    balance = float(row["balance"])
                else:
                    balance = None   # ставка подарком: баланс не списывается
            else:
                balance = None
            cursor.execute("INSERT INTO game_sessions (user_id, game, bet, demo, state) VALUES (%s, %s, %s, %s, %s) RETURNING id", (user_id, game, bet, demo, Json(state)))
            sid = cursor.fetchone()["id"]
            conn.commit()
            return sid, balance

def game_get(session_id: int):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM game_sessions WHERE id = %s", (session_id,))
            row = cursor.fetchone()
            if not row:
                return None
            row = dict(row)
            row["bet"] = float(row["bet"])
            return row

def game_active(user_id: int, game: str):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM game_sessions WHERE user_id = %s AND game = %s AND status = 'active' AND NOT demo ORDER BY id DESC LIMIT 1", (user_id, game))
            row = cursor.fetchone()
    return game_get(row["id"]) if row else None

def game_update(session_id: int, state: dict):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE game_sessions SET state = %s WHERE id = %s AND status = 'active'", (Json(state), session_id))
            conn.commit()

def game_finish(session_id: int, status: str, payout: float, state: dict):
    """Атомарно закрывает игру, начисляет выигрыш и переводит поставленный подарок."""
    if status not in {"won", "lost", "refunded", "abandoned"}:
        raise ValueError("bad game status")
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE game_sessions SET status = %s, payout = %s, state = %s, finished_at = NOW() WHERE id = %s AND status = 'active' RETURNING user_id, demo",
                (status, payout, Json(state), session_id))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return False, None
            balance = None
            if not row["demo"]:
                gift_id = state.get("gift_id")
                if gift_id:
                    gift_status = "owned" if status == "refunded" else "wagered"
                    cursor.execute(
                        "UPDATE user_gifts SET status = %s WHERE id = %s AND user_id = %s AND status = 'staked' RETURNING id",
                        (gift_status, gift_id, row["user_id"]),
                    )
                    if cursor.fetchone() is None:
                        conn.rollback()
                        return False, None
                if payout:
                    cursor.execute("UPDATE users SET balance = balance + %s WHERE user_id = %s RETURNING balance", (payout, row["user_id"]))
                    user = cursor.fetchone()
                    if user is None:
                        raise ValueError("user for game settlement not found")
                    balance = float(user["balance"])
            conn.commit()
            return True, balance


def game_start_with_gift(user_id: int, game: str, gift_id: int, bet_value: float, state: dict):
    """Атомарно переводит подарок owned -> staked и создаёт игровую сессию."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"game-session:{user_id}:{game}",))
            cursor.execute(
                "SELECT id FROM game_sessions WHERE user_id = %s AND game = %s AND status = 'active' AND NOT demo LIMIT 1",
                (user_id, game),
            )
            active = cursor.fetchone()
            if active:
                conn.rollback()
                return "exists", active["id"]
            cursor.execute(
                "UPDATE user_gifts SET status = 'staked' WHERE id = %s AND user_id = %s AND status = 'owned' "
                "AND (expires_at IS NULL OR expires_at > NOW()) RETURNING id",
                (gift_id, user_id),
            )
            if cursor.fetchone() is None:
                conn.rollback()
                return "gift", None
            state = {**state, "gift_id": gift_id, "kind": "gift"}
            cursor.execute(
                "INSERT INTO game_sessions (user_id, game, bet, demo, state) VALUES (%s, %s, %s, FALSE, %s) RETURNING id",
                (user_id, game, bet_value, Json(state)),
            )
            sid = cursor.fetchone()["id"]
            conn.commit()
            return sid, None


def recover_orphaned_staked_gifts() -> int:
    """Возвращает owned подарки, оставшиеся staked без активной игровой сессии."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE user_gifts AS gift
                SET status = 'owned'
                WHERE gift.status = 'staked'
                  AND NOT EXISTS (
                      SELECT 1 FROM game_sessions AS session
                      WHERE session.status = 'active'
                        AND session.state->>'gift_id' = gift.id::text
                  )
                RETURNING gift.id
                """
            )
            count = len(cursor.fetchall())
            conn.commit()
            return count


def get_week_deposits(user_id: int) -> float:
    """Сумма пополнений за последние 7 дней (₽)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COALESCE(SUM(amount_rub), 0) AS s FROM deposit_log WHERE user_id = %s AND created_at > NOW() - INTERVAL '7 days'", (user_id,))
            return float(cursor.fetchone()["s"])

def get_username(user_id: int) -> str:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT username FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            return (row["username"] or "") if row else ""

def active_sessions(game: str):
    """Все незавершённые игры (для возврата ставок после перезапуска сервера)."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM game_sessions WHERE game = %s AND status = 'active'", (game,))
            ids = [r["id"] for r in cursor.fetchall()]
    return [game_get(i) for i in ids]


# ---------------- Профиль игрока ----------------
def upsert_profile(user_id: int, first_name: str, photo_url: str):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET first_name = %s, photo_url = %s WHERE user_id = %s", (first_name or None, photo_url or None, user_id))
            conn.commit()

def get_profile(user_id: int):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT username, first_name, photo_url FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            return dict(row) if row else {"username": "", "first_name": "", "photo_url": None}

def get_player_stats(user_id: int):
    """Сырые данные для публичной карточки игрока: Lucky Buy, кейсы и игры из game_sessions."""
    with get_connection() as conn:
        with conn.cursor() as c:
            c.execute("SELECT username, first_name, photo_url, created_at FROM users WHERE user_id = %s", (user_id,))
            u = c.fetchone()
            if not u:
                return None
            c.execute("SELECT COALESCE(SUM(cost), 0) AS total, COALESCE(SUM(cost) FILTER (WHERE created_at > NOW() - INTERVAL '30 days'), 0) AS c30, "
                      "COUNT(*) AS n, COUNT(*) FILTER (WHERE is_win = 1) AS w, MAX(stars) FILTER (WHERE is_win = 1) AS best FROM games WHERE user_id = %s", (user_id,))
            lucky = dict(c.fetchone())
            c.execute("SELECT COALESCE(SUM(cost), 0) AS total, COALESCE(SUM(cost) FILTER (WHERE created_at > NOW() - INTERVAL '30 days'), 0) AS c30, "
                      "COUNT(*) AS n, COUNT(*) FILTER (WHERE prize_value >= cost) AS w FROM case_opens WHERE user_id = %s", (user_id,))
            cases = dict(c.fetchone())
            c.execute("SELECT prize_title, prize_value FROM case_opens WHERE user_id = %s ORDER BY prize_value DESC LIMIT 1", (user_id,))
            row = c.fetchone()
            cases["best_title"] = row["prize_title"] if row else None
            cases["best_value"] = float(row["prize_value"]) if row else 0.0
            c.execute("SELECT game, COALESCE(SUM(bet), 0) AS total, COALESCE(SUM(bet) FILTER (WHERE created_at > NOW() - INTERVAL '30 days'), 0) AS c30, "
                      "COUNT(*) AS n, COUNT(*) FILTER (WHERE payout > 0) AS w, COALESCE(MAX(payout), 0) AS best FROM game_sessions "
                      "WHERE user_id = %s AND NOT demo AND status NOT IN ('active', 'abandoned', 'refunded') GROUP BY game", (user_id,))
            sessions = [dict(r) for r in c.fetchall()]
    return {"user": dict(u), "lucky": lucky, "cases": cases, "sessions": sessions}


# ---------------- Честная игра (provably fair) ----------------
FAIR_GAMES = ("lucky", "cases", "mines", "dice", "coin")

def seed_hash(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()

def _fair_ensure(cursor, user_id: int, game: str):
    cursor.execute(
        "INSERT INTO fair_seeds (user_id, game, server_seed, next_seed, client_seed) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (user_id, game, secrets.token_hex(32), secrets.token_hex(32), secrets.token_hex(8)))

def fair_take(user_id: int, game: str):
    """Берёт очередной номер ставки на текущем сиде. Возвращает сид сервера, сид клиента и номер."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            _fair_ensure(cursor, user_id, game)
            cursor.execute("UPDATE fair_seeds SET nonce = nonce + 1 WHERE user_id = %s AND game = %s RETURNING server_seed, client_seed, nonce - 1 AS nonce", (user_id, game))
            row = cursor.fetchone()
            conn.commit()
            return dict(row)

def fair_log_add(user_id: int, game: str, server_seed: str, client_seed: str, nonce: int, params: dict, result):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("INSERT INTO fair_log (user_id, game, seed_hash, client_seed, nonce, params, result) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                           (user_id, game, seed_hash(server_seed), client_seed, nonce, Json(params), Json(result) if result is not None else None))
            lid = cursor.fetchone()["id"]
            conn.commit()
            return lid

def fair_log_update(log_id: int, result):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE fair_log SET result = %s WHERE id = %s", (Json(result), log_id))
            conn.commit()

def fair_state(user_id: int):
    out = []
    with get_connection() as conn:
        with conn.cursor() as cursor:
            for g in FAIR_GAMES:
                _fair_ensure(cursor, user_id, g)
            conn.commit()
            cursor.execute("SELECT game, server_seed, next_seed, client_seed, nonce FROM fair_seeds WHERE user_id = %s", (user_id,))
            rows = {r["game"]: r for r in cursor.fetchall()}
    for g in FAIR_GAMES:
        r = rows[g]
        out.append({"game": g, "hash": seed_hash(r["server_seed"]), "next_hash": seed_hash(r["next_seed"]), "client_seed": r["client_seed"], "nonce": r["nonce"]})
    return out

def fair_set_client(user_id: int, game: str, client_seed: str):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            _fair_ensure(cursor, user_id, game)
            cursor.execute("UPDATE fair_seeds SET client_seed = %s WHERE user_id = %s AND game = %s", (client_seed, user_id, game))
            conn.commit()

def fair_rotate(user_id: int, game: str):
    """Раскрывает текущий сид сервера, текущим становится заранее объявленный следующий."""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            _fair_ensure(cursor, user_id, game)
            cursor.execute("SELECT server_seed, next_seed, client_seed, nonce FROM fair_seeds WHERE user_id = %s AND game = %s FOR UPDATE", (user_id, game))
            r = cursor.fetchone()
            h = seed_hash(r["server_seed"])
            cursor.execute("INSERT INTO fair_revealed (user_id, game, seed_hash, server_seed, client_seed, games) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                           (user_id, game, h, r["server_seed"], r["client_seed"], r["nonce"]))
            cursor.execute("UPDATE fair_seeds SET server_seed = %s, next_seed = %s, nonce = 0 WHERE user_id = %s AND game = %s", (r["next_seed"], secrets.token_hex(32), user_id, game))
            conn.commit()
            return {"game": game, "hash": h, "server_seed": r["server_seed"], "client_seed": r["client_seed"], "games": r["nonce"]}

def fair_revealed_list(user_id: int, limit: int = 30):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT game, seed_hash, server_seed, client_seed, games FROM fair_revealed WHERE user_id = %s ORDER BY revealed_at DESC LIMIT %s", (user_id, limit))
            return [dict(r) for r in cursor.fetchall()]

def fair_history(user_id: int, limit: int = 30):
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT l.id, l.game, l.seed_hash, l.client_seed, l.nonce, l.params, l.result, l.created_at, r.server_seed AS revealed_seed "
                "FROM fair_log l LEFT JOIN fair_revealed r ON r.user_id = l.user_id AND r.seed_hash = l.seed_hash "
                "WHERE l.user_id = %s ORDER BY l.id DESC LIMIT %s", (user_id, limit))
            return [dict(r) for r in cursor.fetchall()]
