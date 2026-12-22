import os
import re
import asyncio
import json
import time
import random
import secrets
import logging
import httpx
import hmac
import hashlib
import math
import base64
import struct
import zlib
from html import escape as h
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl
from datetime import datetime
from fastapi import FastAPI, HTTPException, Request, Header
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandObject
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, MenuButtonWebApp,
    LabeledPrice, PreCheckoutQuery, CallbackQuery, ChatMemberUpdated
)

import database

# Настройка логирования
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# Юзернейм или ID канала для проверки подписки по заданию
REQUIRED_CHANNEL = "@RollVS"

# Инициализируем базу данных и создаем необходимые таблицы, если их нет
try:
    database.init_db()
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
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
                CREATE TABLE IF NOT EXISTS completed_tasks (
                    user_id BIGINT,
                    task_id TEXT,
                    completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, task_id)
                );
                CREATE TABLE IF NOT EXISTS stars_payments_done (
                    charge_id TEXT PRIMARY KEY,
                    user_id BIGINT,
                    stars INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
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
            conn.commit()
except Exception as e:
    logger.error(f"Ошибка БД при создании таблиц: {e}")

# Конфигурация из переменных окружения
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
NFT_MT_PROTO_ACTIVE = False
STARSFLOW_TOKEN = os.getenv("STARSFLOW_TOKEN", "").strip()

# Канал для вывода выигрышей (задай в Render или оставь ID)
PAYOUT_CHANNEL_ID = os.getenv("PAYOUT_CHANNEL_ID", "").strip()

WEBAPP_URL = "https://lucky-stars-backend.onrender.com?v=2"
BASE_URL = "https://lucky-stars-backend.onrender.com"

# КУРСЫ ВАЛЮТ И ЛИМИТЫ
STAR_PRICE_RUB = 1.95       # Стоимость 1 звезды в игре (при ставках)
STARS_DEPOSIT_RATE = 1.25   # Зачисление рублей за 1 ⭐ пополнения
MAX_STARS_WIN = 1500        # Жесткий лимит выигрыша: максимум 1500 звезд
MIN_STARS_WIN = 150         # Минимальный размер выигрыша в рулетке
MIN_CHANCE, MAX_CHANCE = 1, 75      # Допустимый шанс в рулетке (как на ползунке в приложении)
HOUSE_MARGIN = 1.05         # Наценка на ставку (5%)

# ===================== КЕЙСЫ =====================
# Приз описывается словарём: type = rub | tickets | stars | gift, weight — из 10 000.
#  rub     — рубли на баланс (мгновенно)
#  tickets — билеты (мгновенно)
#  stars   — заявка на выплату Stars (очередь выплат, как у рулетки)
#  gift    — подарок в инвентарь игрока (вывести вручную или продать)
# Содержимое видит игрок (шансы в приложении не показываются), а выпадение решает ТОЛЬКО сервер.
# Ценность для расчёта RTP: звезда = STAR_PRICE_RUB, билет = TICKET_VALUE_RUB, подарок = его цена в звёздах.
TICKET_VALUE_RUB = 2.9
CASE_MAX_RTP = 0.95            # кейс с RTP выше этого порога сервер не включит (защита от опечатки в весах)
DAILY_MAX_EV_RUB = 5.5         # то же для бесплатного: максимум ₽ за одно открытие
GIFT_SELL_RATE = float(os.getenv("GIFT_SELL_RATE", "0.5"))              # продажа БЕСПЛАТНОГО подарка = value * 0.5
PAID_GIFT_SELL_RATE = float(os.getenv("PAID_GIFT_SELL_RATE", "0.85"))   # продажа подарка из ПЛАТНОГО кейса
GIFT_FRIENDS_NEEDED = int(os.getenv("GIFT_FRIENDS_NEEDED", "3"))        # друзей с пополнением для вывода бесплатного подарка

# Каталог подарков: (название, иконка, цена в звёздах). Совпадает с магазином (15/25/50/100 ⭐).
GIFT_CATALOG = {
    "heart":   ("Сердечко", "💖", 15),
    "bear":    ("Мишка",    "🧸", 15),
    "rose":    ("Роза",     "🌹", 25),
    "box":     ("Подарок",  "🎁", 25),
    "cake":    ("Торт",     "🎂", 50),
    "bouquet": ("Букет",    "💐", 50),
    "cup":     ("Кубок",    "🏆", 100),
    "ring":    ("Кольцо",   "💍", 100),
}
NFT_PRIZE_VALUE_RUB = 1500.0   # ВАЖНО: реальная floor-цена того NFT, который вы отдаёте (от неё считается RTP)

# Эмодзи стикеров обычных подарков Telegram: по ним бот находит gift_id в getAvailableGifts.
# Если подарок не нашёлся, задайте id вручную: GIFT_IDS_JSON='{"heart":"123...","bear":"456..."}' (список id покажет /gifts).
GIFT_EMOJI_CANDIDATES = {
    "heart": ("💝", "❤️", "💖"), "bear": ("🧸",), "rose": ("🌹",), "box": ("🎁",),
    "cake": ("🎂",), "bouquet": ("💐",), "cup": ("🏆",), "ring": ("💍",),
}
REGULAR_GIFT_NAMES = {name: key for key, (name, _icon, _stars) in GIFT_CATALOG.items()}  # эти подарки бот отправляет сам

def _rub(a, w):     return {"type": "rub", "amount": a, "weight": w}
def _tickets(a, w): return {"type": "tickets", "amount": a, "weight": w}
def _stars(a, w):   return {"type": "stars", "amount": a, "weight": w}
def _gift(key, w):
    name, icon, stars = GIFT_CATALOG[key]
    return {"type": "gift", "name": name, "icon": icon, "value": stars * STAR_PRICE_RUB, "weight": w}
def _nft(w, name="Редкий NFT", icon="💠", value=None):
    """NFT-приз: выдаётся только вручную и не продаётся. Можно завести несколько конкретных NFT с их ценами."""
    return {"type": "gift", "name": name, "icon": icon, "value": value or NFT_PRIZE_VALUE_RUB, "weight": w}

# ---- NFT ежедневного кейса ----
# Цены в gram переводятся в рубли по курсу GRAM_RATE_RUB (1 gram = 79.98 ₽). Картинки вшиты в index.html (NFT_IMG), ключ = путь /static/nft/<ключ>.webp
GRAM_RATE_RUB = float(os.getenv("GRAM_RATE_RUB", "79.98"))
NFT_FRIENDS_NEEDED = int(os.getenv("NFT_FRIENDS_NEEDED", "5"))     # друзей для вывода NFT
NFT_MIN_LEVEL = int(os.getenv("NFT_MIN_LEVEL", "2"))               # минимальный рейтинг (уровень) друга в Telegram
NFT_CLAIM_HOURS = float(os.getenv("NFT_CLAIM_HOURS", "24"))        # через сколько часов невыведенный NFT сгорает
NFT_COLLECTION = {  # ключ: (название, цена в gram) — цены с маркета (скриншоты)
    "pretty_posy": ("Pretty Posy", 7.17),
    "stellar_rocket": ("Stellar Rocket", 6.86),
    "money_pot": ("Money Pot", 6.62),
    "whip_cupcake": ("Whip Cupcake", 5.41),
    "vice_cream": ("Vice Cream", 5.42),
    "chill_flame": ("Chill Flame", 5.44),
    "snake_box": ("Snake Box", 5.44),
    "lol_pop": ("Lol Pop", 5.46),
    "big_year": ("Big Year", 5.48),
    "instant_ramen": ("Instant Ramen", 5.48),
    "lunar_snake": ("Lunar Snake", 5.48),
    "mirage_lamp": ("Mirage Lamp", 5.49),
    "pool_float": ("Pool Float", 5.49),
    "xmas_stocking": ("Xmas Stocking", 5.55),
    "candy_cane": ("Candy Cane", 5.59),
    "easter_egg": ("Easter Egg", 5.59),
    "ice_cream": ("Ice Cream", 5.59),
    "happy_brownie": ("Happy Brownie", 5.61),
    "hypno_lollipop": ("Hypno Lollipop", 5.68),
    "jester_hat": ("Jester Hat", 5.72),
    "tama_gadget": ("Tama Gadget", 5.73),
    "pet_snake": ("Pet Snake", 5.74),
    "jack_in_the_box": ("Jack-in-the-Box", 5.75),
    "fresh_socks": ("Fresh Socks", 5.93),
    "victory_medal": ("Victory Medal", 5.93),
    "timeless_book": ("Timeless Book", 5.94),
    "mood_pack": ("Mood Pack", 5.95),
    "star_notepad": ("Star Notepad", 6.0),
    "holiday_drink": ("Holiday Drink", 6.01),
    "eternal_candle": ("Eternal Candle", 7.77),
    "light_sword": ("Light Sword", 8.0),
    "moon_pendant": ("Moon Pendant", 8.2),
    "surge_board": ("Surge Board", 8.48),
    "spy_agaric": ("Spy Agaric", 9.17),
    "snow_globe": ("Snow Globe", 9.37),
    "santa_hat": ("Santa Hat", 9.55),
    "fine_pen": ("Fine Pen", 9.84),
    "jolly_chimp": ("Jolly Chimp", 9.92),
    "snow_mittens": ("Snow Mittens", 9.96),
    "myth_mask": ("Myth Mask", 10.0),
    "joyful_bundle": ("Joyful Bundle", 10.25),
    "evil_eye": ("Evil Eye", 10.77),
    "bunny_muffin": ("Bunny Muffin", 11.18),
}

def _nft_item(key, w, conditions=True):
    """Отдельный слот NFT в кейсе. conditions=True: бесплатный кейс, на вывод — условия и срок.
    conditions=False: для платных кейсов, где NFT выдаётся без условий."""
    n, g = NFT_COLLECTION[key]
    return {"type": "gift", "name": n, "icon": "💠", "value": round(g * GRAM_RATE_RUB, 2), "weight": w,
            "image": f"/static/nft/{key}.webp", "is_nft": True, "stock_key": key, "conditions": conditions}

def _nft_all(w, conditions=True):
    return [_nft_item(k, w, conditions) for k in NFT_COLLECTION]

CASES_CONFIG = {
    "kopeika": {
        "title": "Сладкоежка", "icon": "🍭", "price": 29, "badge": None, "theme": "gold",
        "prizes": [
            _rub(10, 780), _rub(20, 5355), _rub(30, 1100), _tickets(3, 115),
            _gift("heart", 1000), _gift("bear", 900), _gift("box", 380), _gift("cake", 331), _stars(100, 35),
            _nft_item("lol_pop", 1, False), _nft_item("candy_cane", 1, False),
            _nft_item("ice_cream", 1, False), _nft_item("vice_cream", 1, False),
        ],
    },
    "winter": {
        "title": "Зимняя сказка", "icon": "❄️", "price": 59, "badge": "Сезон", "theme": "ice",
        "prizes": [
            _rub(30, 3546), _rub(50, 2149), _rub(100, 500), _tickets(5, 500),
            _gift("bear", 1000), _gift("box", 1000), _gift("cake", 700), _gift("cup", 250), _stars(100, 350),
            _nft_item("xmas_stocking", 1, False), _nft_item("lunar_snake", 1, False), _nft_item("pet_snake", 1, False),
            _nft_item("holiday_drink", 1, False), _nft_item("snow_globe", 1, False),
        ],
    },
    "love": {
        "title": "Любовь", "icon": "💖", "price": 99, "badge": "Популярный", "theme": "love",
        "prizes": [
            _rub(20, 1996), _rub(50, 500), _tickets(5, 800), _gift("heart", 1800), _gift("rose", 1600),
            _gift("bouquet", 800), _gift("ring", 1960), _stars(200, 500), _stars(500, 40),
            _nft_item("mood_pack", 1, False), _nft_item("hypno_lollipop", 1, False),
            _nft_item("joyful_bundle", 1, False), _nft_item("moon_pendant", 1, False),
        ],
    },
    "magic": {
        "title": "Магия", "icon": "🔮", "price": 149, "badge": "Новое", "theme": "violet",
        "prizes": [
            _rub(50, 1484), _rub(100, 2858), _rub(200, 800), _tickets(10, 600),
            _gift("box", 900), _gift("bouquet", 800), _gift("ring", 700), _gift("cup", 500),
            _stars(100, 700), _stars(200, 400), _stars(300, 200), _stars(500, 50),
            _nft_item("mirage_lamp", 2, False), _nft_item("timeless_book", 2, False),
            _nft_item("eternal_candle", 2, False), _nft_item("light_sword", 2, False),
        ],
    },
    "vabank": {
        "title": "Ва-банк", "icon": "💎", "price": 299, "badge": "Топ", "theme": "royal",
        "prizes": [
            _rub(100, 1000), _rub(200, 2500), _tickets(20, 800), _gift("cup", 525), _gift("ring", 2500),
            _stars(200, 1500), _stars(300, 800), _stars(500, 300), _stars(1000, 60),
            _nft_item("evil_eye", 4, False), _nft_item("myth_mask", 4, False),
            _nft_item("jolly_chimp", 4, False), _nft_item("bunny_muffin", 3, False),
        ],
    },
}

# Ежедневный бесплатный кейс: раз в сутки (МСК), подарки падают в инвентарь,
# вывод/продажа бесплатных подарков — только после условий (подписка + свой депозит ИЛИ N друзей с депозитом).
DAILY_CASE_CONFIG = {
    "title": "Ежедневный", "icon": "🎁",
    "prizes": [
        _tickets(1, 6973), _tickets(3, 600), _rub(2, 1500), _rub(5, 500),
        _gift("heart", 150), _gift("bear", 150), _gift("rose", 50), _gift("box", 50),
        _gift("cake", 8), _gift("cup", 3), _nft_item("tama_gadget", 16),
    ],
}

def _prize_value_rub(ptype: str, amount: int) -> float:
    if ptype == "rub":
        return float(amount)
    if ptype == "tickets":
        return amount * TICKET_VALUE_RUB
    return amount * STAR_PRICE_RUB

def _prize_title(ptype: str, amount: int) -> str:
    return {"rub": f"+{amount} ₽", "tickets": f"+{amount} 🎟", "stars": f"{amount} ⭐"}[ptype]

def _prize_icon(ptype: str, amount: int) -> str:
    if ptype == "rub":
        return "💰"
    if ptype == "tickets":
        return "🎟"
    return "🌟"

def _rarity(value: float, price: float) -> str:
    ratio = value / price
    return "common" if ratio < 0.5 else "rare" if ratio < 1.2 else "epic" if ratio < 4 else "legendary"

def _rarity_abs(value: float) -> str:
    return "common" if value < 5 else "rare" if value < 40 else "epic" if value < 200 else "legendary"

def _normalize_prizes(cfg_prizes: list, price: float = 0) -> list:
    out = []
    for p in cfg_prizes:
        if p["type"] == "gift":
            val, title, icon, amount = float(p["value"]), p["name"], p["icon"], 0
        else:
            val = _prize_value_rub(p["type"], p["amount"])
            title, icon, amount = _prize_title(p["type"], p["amount"]), _prize_icon(p["type"], p["amount"]), p["amount"]
        out.append({
            "type": p["type"], "amount": amount, "name": p.get("name"), "weight": p["weight"], "image": p.get("image"), "is_nft": bool(p.get("is_nft")), "stock_key": p.get("stock_key"), "conditions": bool(p.get("conditions")),
            "chance": round(p["weight"] / 100, 2), "title": title, "icon": icon, "value": round(val, 2),
            "rarity": _rarity(val, price) if price else _rarity_abs(val),
        })
    out.sort(key=lambda x: -x["value"])
    return out

def _build_cases():
    """Проверяет конфиг при старте. Битый кейс (веса не в сумме 10 000, RTP выше порога, звёзд больше лимита выплаты)
    не включается и пишет ошибку в лог — остальной сервис работает."""
    built = {}
    for cid, c in CASES_CONFIG.items():
        price = float(c["price"])
        prizes = _normalize_prizes(c["prizes"], price)
        total = sum(p["weight"] for p in prizes)
        rtp = sum(p["value"] * p["weight"] for p in prizes) / 10000 / price if price else 99
        too_big = any(p["type"] == "stars" and p["amount"] > MAX_STARS_WIN for p in prizes)
        if total != 10000 or rtp > CASE_MAX_RTP or too_big:
            logger.error(f"Кейс {cid} отключён: сумма весов={total}, RTP={rtp:.3f}, слишком большой приз={too_big}")
            continue
        built[cid] = {
            "id": cid, "title": c["title"], "icon": c["icon"], "price": c["price"],
            "badge": c.get("badge"), "theme": c.get("theme", "gold"),
            "prizes": prizes, "has_stars": any(p["type"] == "stars" for p in prizes),
        }
        logger.info(f"Кейс {cid}: цена {price:.0f} ₽, RTP {rtp:.1%}")
    return built

ACTIVE_CASES = _build_cases()

def _build_daily_case():
    c = DAILY_CASE_CONFIG
    prizes = _normalize_prizes(c["prizes"])
    total = sum(p["weight"] for p in prizes)
    ev = sum(p["value"] * p["weight"] for p in prizes) / 10000
    if total != 10000 or ev > DAILY_MAX_EV_RUB:
        logger.error(f"Ежедневный кейс отключён: сумма весов={total}, EV={ev:.2f} ₽")
        return None
    logger.info(f"Ежедневный кейс: EV {ev:.2f} ₽ за открытие")
    return {"id": "daily", "title": c["title"], "icon": c["icon"], "price": 0, "prizes": prizes}

DAILY_CASE = _build_daily_case()

# ---------------- Честная игра: итог = HMAC-SHA256(сид сервера; «сид клиента:номер ставки:блок») ----------------
def fair_stream(server_seed: str, client_seed: str, nonce: int):
    """Бесконечный поток чисел [0, 1): по 8 штук на каждый блок HMAC. Тот же алгоритм считает проверка в приложении."""
    block = 0
    while True:
        digest = hmac.new(server_seed.encode(), f"{client_seed}:{nonce}:{block}".encode(), hashlib.sha256).digest()
        for k in range(0, 32, 4):
            yield int.from_bytes(digest[k:k + 4], "big") / 4294967296.0
        block += 1

def _demo_stream():
    while True:
        yield secrets.randbelow(4294967296) / 4294967296.0

def fair_begin(user_id: int, game: str, demo: bool = False):
    """Возвращает (поток случайных чисел, мета). В демо-режиме сиды не используются."""
    if demo:
        return _demo_stream(), None
    t = database.fair_take(user_id, game)
    return fair_stream(t["server_seed"], t["client_seed"], t["nonce"]), t

def fair_record(meta, user_id: int, game: str, params: dict, result):
    if not meta:
        return None
    try:
        return database.fair_log_add(user_id, game, meta["server_seed"], meta["client_seed"], meta["nonce"], params, result)
    except Exception as e:
        logger.warning(f"fair_log: {e}")
        return None

def fair_shuffle(stream, n: int = 25) -> list:
    arr = list(range(n))
    for i in range(n - 1, 0, -1):
        j = int(next(stream) * (i + 1))
        arr[i], arr[j] = arr[j], arr[i]
    return arr

def _pick_prize(case: dict, u: float = None) -> dict:
    """Криптостойкий выбор приза по весам (secrets, а не random)."""
    roll = secrets.randbelow(10000) if u is None else int(u * 10000)
    acc = 0
    for p in case["prizes"]:
        acc += p["weight"]
        if roll < acc:
            return p
    return case["prizes"][-1]

# Реферальный процент со ставок. ДОЛЖЕН быть меньше наценки (5%), иначе игроку выгодно
# завести второй аккаунт по своей же ссылке и играть «в плюс». Было 10%.
REF_PERCENT = float(os.getenv("REF_PERCENT", "0.03"))

# Билет за проигрыш даём только если ставка не меньше этой суммы.
# Без порога спин 50⭐/1% стоил ~1 ₽ и давал билет: 10 ₽ -> 10 билетов -> подарок на 15⭐ (~29 ₽).
MIN_COST_FOR_TICKET = float(os.getenv("MIN_COST_FOR_TICKET", "10"))

# Ежедневный бонус по дням серии: (билеты, рубли на баланс). После 7-го дня круг начинается заново.
DAILY_REWARDS = [(1, 0.0), (0, 1.0), (1, 0.0), (0, 2.0), (2, 0.0), (0, 3.0), (3, 5.0)]

# Цены подарков в билетах — ТОЛЬКО на сервере (клиенту цену не доверяем)
SHOP_PRICES = {
    "Сердечко 💖": 10, "Мишка 🧸": 10,
    "Подарок 🎁": 18, "Роза 🌹": 18,
    "Торт 🎂": 35, "Букет тюльпанов 💐": 35, "Ракета 🚀": 35,
    "Кубок 🏆": 70, "Кольцо 💍": 70,
}

# Ежедневные напоминания: окно отправки по МСК [REMINDER_HOUR, REMINDER_HOUR + 4) и секрет для внешнего cron
REMINDER_HOUR_MSK = int(os.getenv("REMINDER_HOUR_MSK", "18"))
CRON_SECRET = os.getenv("CRON_SECRET", "").strip()

# Проверка подписи Telegram initData. Для локальных тестов можно временно выставить ALLOW_UNSIGNED_API=1
APP_ENV = os.getenv("APP_ENV", "production").strip().lower()
ALLOW_UNSIGNED = os.getenv("ALLOW_UNSIGNED_API", "").strip() == "1" and APP_ENV in ("local", "development", "test")
INIT_DATA_MAX_AGE_SEC = max(60, min(int(os.getenv("INIT_DATA_MAX_AGE_SEC", "86400")), 172800))

# Секрет вебхука: Telegram присылает его в заголовке X-Telegram-Bot-Api-Secret-Token.
# Без него кто угодно мог слать на /webhook поддельные апдейты (фейковые оплаты, команды от имени админа).
# Если WEBHOOK_SECRET не задан, он выводится из токена бота — настраивать ничего не обязательно.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or (
    hashlib.sha256(f"webhook:{BOT_TOKEN}".encode()).hexdigest()[:48] if BOT_TOKEN else ""
)

# ID администратора(ов)
ADMIN_IDS = []
admin_raw = os.getenv("ADMIN_ID", "")
if admin_raw:
    for item in admin_raw.split(","):
        cleaned = item.strip()
        if cleaned.isdigit():
            ADMIN_IDS.append(int(cleaned))

bot = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def verify_init_data(init_data: str, max_age: int = None):
    """Проверяет подпись Telegram WebApp initData и её временную границу."""
    if not init_data or not BOT_TOKEN:
        return None
    try:
        parsed = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        if len({key for key, _ in parsed}) != len(parsed):
            return None
        pairs = dict(parsed)
        received_hash = pairs.pop("hash", None)
        if not received_hash or not re.fullmatch(r"[0-9a-fA-F]{64}", received_hash):
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return None
        auth_date_raw = pairs.get("auth_date")
        if not auth_date_raw or not auth_date_raw.isdigit():
            return None
        auth_date, now = int(auth_date_raw), int(time.time())
        age_limit = INIT_DATA_MAX_AGE_SEC if max_age is None else max_age
        if auth_date > now + 60 or now - auth_date > age_limit:
            return None
        user = json.loads(pairs.get("user", "{}"))
        if not isinstance(user, dict) or not user.get("id"):
            return None
        user["id"] = int(user["id"])
        return user
    except Exception:
        return None

def require_auth(user_id: int, init_data: str, fallback_name: str = "") -> str:
    """Запрос должен прийти из Mini App именно от этого пользователя.
    Возвращает имя игрока из ПОДПИСАННЫХ данных Telegram (имени из тела запроса не доверяем)."""
    if ALLOW_UNSIGNED:
        return fallback_name
    tg_user = verify_init_data(init_data)
    if tg_user is None:
        raise HTTPException(status_code=401, detail="Сессия недействительна. Закройте и заново откройте приложение из Telegram.")
    if tg_user["id"] != user_id:
        raise HTTPException(status_code=403, detail="Нет доступа")
    if tg_user.get("username"):
        return "@" + tg_user["username"]
    return tg_user.get("first_name") or f"id{user_id}"

_USERNAME_RE = re.compile(r"^@?[A-Za-z0-9_]{4,32}$")

def clean_recipient(value: str) -> str:
    value = (value or "").strip()
    if not _USERNAME_RE.match(value):
        raise HTTPException(status_code=400, detail="Укажите корректный @username получателя (у получателя должен быть username в Telegram)")
    return value.lstrip("@")

def player_link(name: str, user_id: int) -> str:
    """Ссылка на игрока: по @username, если он есть, иначе по id."""
    if _USERNAME_RE.match(name or ""):
        return f"https://t.me/{name.lstrip('@')}"
    return f"tg://user?id={user_id}"

async def post_win_to_channel(is_purchase: bool, text: str):
    """В канал выплат публикуем только выигрыши, покупки игроков туда не попадают."""
    if not is_purchase:
        await post_to_payout_channel(text)

def resolve_target_user(sender_id: int, sender_username: str, query: str):
    clean_query = query.strip().lstrip("@")
    if clean_query.lower() in ("me", "я") or clean_query == str(sender_id) or (sender_username and clean_query.lower() == sender_username.lower()):
        return database.get_or_create_user(sender_id, sender_username)
    target = database.find_user(clean_query)
    if target:
        return target
    if clean_query.isdigit():
        return database.get_or_create_user(int(clean_query))
    return None

async def post_to_payout_channel(text: str):
    """Отправка сообщения в публичный/приватный канал выплат (если задан PAYOUT_CHANNEL_ID)"""
    if bot and PAYOUT_CHANNEL_ID:
        try:
            await bot.send_message(PAYOUT_CHANNEL_ID, text, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Ошибка отправки в канал выплат: {e}")


# ----------------- АВТО-ОТПРАВКА ЗВЁЗД ЧЕРЕЗ STARSFLOW API -----------------

async def send_stars_via_starsflow(recipient: str, amount: int) -> tuple:
    """Возвращает (успех, описание, неизвестно_ли_состояние).
    «Неизвестно» — когда запрос мог дойти до StarsFlow, но ответа мы не получили (таймаут, 5xx):
    в этом случае повторять отправку автоматически нельзя, иначе возможна двойная выплата."""
    if not STARSFLOW_TOKEN:
        return False, "STARSFLOW_TOKEN не задан в настройках Render!", False

    clean_username = recipient.replace("@", "").strip()
    if not clean_username:
        return False, "Неверный формат юзернейма получателя", False

    url = "https://tgstars.tg/api/v1/client/orders/stars"
    headers = {
        "Authorization": f"Bearer {STARSFLOW_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json"
    }
    payload = {
        "username": clean_username,
        "quantity": amount
    }

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(url, json=payload, headers=headers, timeout=15.0)
    except httpx.ConnectError as e:
        # Соединение даже не установилось — запрос точно не дошёл
        return False, f"Не удалось подключиться: {e}", False
    except Exception as e:
        return False, f"Нет ответа от StarsFlow: {e!r}", True

    status = response.status_code
    if status in (200, 201):
        try:
            order_id = (response.json().get("order") or {}).get("id", "OK")
        except Exception:
            order_id = "OK"
        return True, f"Заказ #{order_id} принят StarsFlow!", False
    if status >= 500:
        return False, f"Код {status}: {response.text[:300]}", True
    return False, f"Код {status}: {response.text[:300]}", False


# ----------------- УПРАВЛЕНИЕ ФИЗИЧЕСКИМ СКЛАДОМ NFT -----------------

@dp.message(Command("nftstock"))
async def nft_stock_report_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    rows = database.nft_stock_summary()
    grouped = {}
    for row in rows:
        grouped.setdefault(row["stock_key"], {})[row["status"]] = row
    lines = ["💠 <b>ФИЗИЧЕСКИЙ СКЛАД NFT</b>"]
    total_available = total_reserved = total_delivered = 0
    for key, (name, _grams) in NFT_COLLECTION.items():
        state = grouped.get(key, {})
        available = int(state.get("available", {}).get("n", 0))
        reserved = int(state.get("reserved", {}).get("n", 0))
        delivered = int(state.get("delivered", {}).get("n", 0))
        spent = sum(float(state.get(st, {}).get("cost", 0) or 0) for st in ("available", "reserved", "delivered"))
        total_available += available
        total_reserved += reserved
        total_delivered += delivered
        lines.append(f"• <b>{h(name)}</b> <code>{key}</code>: свободно {available}, у игроков {reserved}, выдано {delivered} · закупка {spent:.2f} ₽")
    lines.append(f"\n<b>Итого:</b> свободно {total_available} · зарезервировано {total_reserved} · выдано {total_delivered}")
    await message.answer("\n".join(lines), parse_mode="HTML")

@dp.message(Command("nftstockitems"))
async def nft_stock_items_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    rows = database.nft_stock_items(15)
    if not rows:
        await message.answer("Склад пока пуст. Добавьте первый экземпляр: /nftadd")
        return
    lines = ["💠 <b>ПОСЛЕДНИЕ 15 ЭКЗЕМПЛЯРОВ</b>"]
    for row in rows:
        name = NFT_COLLECTION.get(row["stock_key"], (row["stock_key"], 0))[0]
        lines.append(
            f"#{row['id']} · <b>{h(name)}</b> · {h(row['status'])}\n"
            f"Asset: <code>{h(str(row['asset_ref'])[:80])}</code> · закупка {float(row['acquisition_cost']):.2f} ₽"
        )
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("nftadd"))
async def nft_stock_add_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) != 4:
        await message.answer("Формат: <code>/nftadd stock_key asset_ref закупка_в_₽</code>\nКлючи можно посмотреть командой /nftstock.", parse_mode="HTML")
        return
    _cmd, key, asset_ref, cost_raw = parts
    if key not in NFT_COLLECTION:
        await message.answer("Неизвестный stock_key. Проверьте /nftstock.")
        return
    try:
        cost = float(cost_raw.replace(",", "."))
        if not math.isfinite(cost) or cost < 0:
            raise ValueError()
        stock_id = database.nft_stock_add(key, asset_ref, cost)
    except Exception as e:
        logger.warning(f"nftadd rejected: {e}")
        await message.answer("Не удалось добавить NFT: проверьте уникальность asset_ref и сумму закупки.")
        return
    await message.answer(
        f"✅ NFT добавлен на склад\nID: <code>{stock_id}</code>\n"
        f"Тип: <b>{h(NFT_COLLECTION[key][0])}</b> (<code>{key}</code>)\n"
        f"Asset: <code>{h(asset_ref)}</code>\nЗакупка: <b>{cost:.2f} ₽</b>\n"
        "Если по этому типу были ожидающие выигрыши, экземпляр автоматически закреплён за самым ранним.",
        parse_mode="HTML"
    )


@dp.message(Command("nftdeliver"))
async def nft_deliver_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: <code>/nftdeliver ID_ПОДАРКА</code>", parse_mode="HTML")
        return
    gift_id = int(parts[1])
    gift_info = database.get_gift_admin(gift_id)
    if not gift_info or gift_info["status"] != "requested":
        await message.answer("Заявка не найдена или уже обработана.")
        return
    if gift_info.get("stock_key") and not gift_info.get("stock_id"):
        await message.answer("⏳ Для этого выигрыша ещё не приобретён NFT. Сначала добавьте его через /nftadd.")
        return
    gift = database.take_gift(gift_id, "requested", "delivered")
    if not gift:
        await message.answer("Не удалось отметить выдачу: заявка уже обработана или NFT не зарезервирован.")
        return
    if bot:
        try:
            await bot.send_message(
                gift["user_id"],
                f"🎉 <b>Ваш NFT отправлен!</b>\n\n🎁 {h(gift['gift_name'])} {gift['icon']} выдан на ваш аккаунт.",
                parse_mode="HTML"
            )
        except Exception:
            pass
    await message.answer(f"✅ Заявка #{gift_id} отмечена как выданная.")


# ----------------- ОБРАБОТКА ПОКУПОК ИЗ МАГАЗИНА (ПОДАРКИ) -----------------

@dp.callback_query(F.data.startswith("shop_"))
async def handle_shop_action(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("У вас нет прав администратора!", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 2 or parts[0] not in ("shop_confirm", "shop_cancel") or not parts[1].isdigit():
        await callback.answer("Некорректная команда", show_alert=True)
        return
    action, order_id_raw = parts
    order_id = int(order_id_raw)
    if order_id <= 0:
        await callback.answer("Некорректный ID заказа", show_alert=True)
        return

    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, user_id, username, gift_name, ticket_cost, status "
                "FROM shop_orders WHERE id = %s",
                (order_id,),
            )
            req = cur.fetchone()

    if not req:
        await callback.answer("Заказ не найден в базе!", show_alert=True)
        return

    o_id = req["id"]
    u_id = req["user_id"]
    uname = req["username"] or ""
    gift = req["gift_name"]
    cost = int(req["ticket_cost"])
    status = req["status"]
    if status != "pending":
        await callback.answer(f"Этот заказ уже обработан (статус: {status})!", show_alert=True)
        return
    if not database.claim_request("shop_orders", o_id):
        await callback.answer("Заказ уже обрабатывается, подождите.", show_alert=True)
        return

    admin_mention = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.first_name
    clean_uname = uname.strip().lstrip("@")

    if action == "shop_confirm":
        with database.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE shop_orders SET status = 'completed' "
                    "WHERE id = %s AND status = 'processing' RETURNING id",
                    (o_id,),
                )
                updated = cur.fetchone()
                if not updated:
                    await callback.answer("Статус заказа уже изменён", show_alert=True)
                    return
                conn.commit()

        new_text = (
            f"{callback.message.html_text}\\n\\n"
            f"✅ <b>ВЫДАНО ВРУЧНУЮ</b>\\n"
            f"👤 Отметил админ: {admin_mention}"
        )
        await callback.message.edit_text(new_text, parse_mode="HTML", reply_markup=None)
        if bot:
            try:
                await bot.send_message(
                    u_id,
                    f"🎉 <b>Ваш подарок успешно отправлен!</b>\\n\\n"
                    f"🎁 Товар: <b>{h(gift)}</b>\\n"
                    f"Администратор отправил подарок на ваш аккаунт!",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        await post_to_payout_channel(
            f"🎁 <b>ВЫДАЧА ПОДАРКА ИЗ МАГАЗИНА</b>\\n\\n"
            f"👤 Игрок: @{h(clean_uname)}\\n"
            f"🛍 Товар: <b>{h(gift)}</b>\\n"
            f"🎟 Обменено билетов: <b>{cost} шт.</b>\\n"
            f"Статус: ✅ Выдано"
        )
        await callback.answer("Подарок отмечен как выданный!")
        return

    # Отмена заказа и возврат билетов выполняются в одной транзакции БД.
    refunded = database.cancel_shop_order_atomic(o_id)
    if not refunded:
        await callback.answer("Не удалось отменить заказ: статус уже изменён", show_alert=True)
        return

    new_text = (
        f"{callback.message.html_text}\\n\\n"
        f"❌ <b>ОТКЛОНЕНО С ВОЗВРАТОМ</b>\\n"
        f"👤 Отклонил админ: {admin_mention}\\n"
        f"🎟 Возвращено билетов: <b>{refunded['ticket_cost']} шт.</b>"
    )
    await callback.message.edit_text(new_text, parse_mode="HTML", reply_markup=None)
    if bot:
        try:
            await bot.send_message(
                refunded["user_id"],
                f"⚠️ <b>Заказ подарка \"{h(gift)}\" отменён.</b>\\n\\n"
                f"🎟 Вам возвращено: <b>+{refunded['ticket_cost']} билетов</b>.",
                parse_mode="HTML",
            )
        except Exception:
            pass
    await callback.answer("Заказ отменён, билеты возвращены игроку!")


# ----------------- ВЫДАЧА ПОДАРКОВ ИЗ ИНВЕНТАРЯ (ЕЖЕДНЕВНЫЙ КЕЙС) -----------------

@dp.callback_query(F.data.startswith("ugift_"))
async def handle_user_gift_action(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("У вас нет прав администратора!", show_alert=True)
        return

    # Принимаем только известные действия и корректный ID заявки.
    parts = (callback.data or "").split(":")
    if len(parts) != 2 or parts[0] not in ("ugift_done", "ugift_cancel") or not parts[1].isdigit():
        await callback.answer("Некорректная команда", show_alert=True)
        return

    action, gid_raw = parts
    gid = int(gid_raw)
    if gid <= 0:
        await callback.answer("Некорректный ID подарка", show_alert=True)
        return

    admin_mention = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.first_name
    to_status = "delivered" if action == "ugift_done" else "owned"

    # Условный UPDATE в БД не позволяет обработать одну заявку дважды.
    gift = database.take_gift(gid, "requested", to_status)
    if not gift:
        await callback.answer("Заявка уже обработана", show_alert=True)
        return

    if action == "ugift_done":
        await callback.message.edit_text(
            f"{callback.message.html_text}\\n\\n✅ <b>ВЫДАНО ВРУЧНУЮ</b>\\n👤 Отметил админ: {admin_mention}",
            parse_mode="HTML", reply_markup=None)
        text = f"🎉 <b>Ваш подарок отправлен!</b>\\n\\n🎁 {h(gift['gift_name'])} {gift['icon']} выдан на ваш аккаунт."
        await callback.answer("Отмечено как выданное")
    else:
        await callback.message.edit_text(
            f"{callback.message.html_text}\\n\\n❌ <b>ОТКЛОНЕНО (подарок возвращён в инвентарь)</b>\\n👤 Отклонил админ: {admin_mention}",
            parse_mode="HTML", reply_markup=None)
        text = f"⚠️ <b>Вывод подарка «{h(gift['gift_name'])}» отклонён.</b>\\nПодарок снова в вашем инвентаре."
        await callback.answer("Подарок возвращён игроку")
    if bot:
        try:
            await bot.send_message(gift["user_id"], text, parse_mode="HTML")
        except Exception:
            logger.exception("Не удалось уведомить пользователя об обработке заявки на подарок #%s", gid)


# ----------------- ОБРАБОТКА ВЫПЛАТЫ ВЫИГРЫШЕЙ -----------------

@dp.callback_query(F.data.startswith("payout_"))
async def handle_payout_action(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("У вас нет прав администратора!", show_alert=True)
        return

    match = re.fullmatch(r"(payout_sf|payout_manual|payout_cancel):([1-9][0-9]{0,17})", callback.data or "")
    if not match:
        await callback.answer("Некорректная команда выплаты.", show_alert=True)
        return
    action = match.group(1)
    req_id = int(match.group(2))

    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, user_id, username, recipient, stars, cost, status, kind FROM payout_requests WHERE id = %s", (req_id,))
            req = cur.fetchone()

    if not req:
        await callback.answer("Заявка не найдена в базе!", show_alert=True)
        return

    p_id = req[0] if isinstance(req, tuple) else req["id"]
    u_id = req[1] if isinstance(req, tuple) else req["user_id"]
    uname = req[2] if isinstance(req, tuple) else req["username"]
    recip = req[3] if isinstance(req, tuple) else req["recipient"]
    stars = req[4] if isinstance(req, tuple) else req["stars"]
    cost = float(req[5] if isinstance(req, tuple) else req["cost"])
    status = req[6] if isinstance(req, tuple) else req["status"]
    kind = (req.get("kind") if isinstance(req, dict) else None) or "win"
    is_purchase = (kind == "purchase")

    if status != 'pending':
        await callback.answer(f"Эта заявка уже обработана (статус: {status})!", show_alert=True)
        return
    if not database.claim_request("payout_requests", p_id):
        await callback.answer("Заявка уже обрабатывается, подождите.", show_alert=True)
        return

    admin_mention = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.first_name
    clean_recip = recip.strip().lstrip("@")

    if action == "payout_sf":
        await callback.answer("Отправляем запрос в StarsFlow...", show_alert=False)
        success, details, uncertain = await send_stars_via_starsflow(recip, stars)

        if success:
            with database.get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE payout_requests SET status = 'completed_sf' WHERE id = %s AND status = 'processing' RETURNING id",
                        (p_id,)
                    )
                    completed = cur.fetchone() is not None
                    conn.commit()
            if not completed:
                logger.critical("StarsFlow payment may have been sent but payout #%s was not in processing state", p_id)
                await callback.message.reply(
                    f"⚠️ StarsFlow сообщил об отправке по заявке #{p_id}, но статус не удалось подтвердить. "
                    "Не повторяйте выплату; требуется ручная сверка."
                )
                return

            new_text = (
                f"{callback.message.html_text}\n\n"
                f"✅ <b>ВЫПЛАЧЕНО ЧЕРЕЗ STARSFLOW</b>\n"
                f"👤 Одобрил админ: {admin_mention}\n"
                f"ℹ️ {details}"
            )
            await callback.message.edit_text(new_text, parse_mode="HTML", reply_markup=None)
            # В Live-ленту выигрыш уже попал в момент спина — второй раз не пишем

            if bot:
                try:
                    await bot.send_message(
                        u_id,
                        f"{'🛒 <b>Ваша покупка доставлена!</b>' if is_purchase else '🎉 <b>Ваш выигрыш отправлен!</b>'}\n\n"
                        f"🎁 <b>+{stars} ⭐ Telegram Stars</b> успешно доставлены на аккаунт <b>{recip}</b>!",
                        parse_mode="HTML"
                    )
                except Exception:
                    pass

            # Публикуем в канал выплат
            await post_win_to_channel(is_purchase,
                f"🏆 <b>ВЫПЛАТА ВЫИГРЫША STARS</b>\n\n"
                f"👤 Получатель: @{clean_recip}\n"
                f"⭐ Выигрыш: <b>+{stars} ⭐ Telegram Stars</b>\n"
                f"Статус: ✅ Доставлено"
            )
        elif uncertain:
            # StarsFlow не ответил (таймаут/обрыв): заказ мог пройти. Не возвращаем заявку в очередь,
            # чтобы повторное нажатие не отправило звёзды второй раз.
            await callback.message.reply(
                f"⚠️ <b>StarsFlow не ответил по заявке #{p_id}</b> — заказ мог пройти.\n"
                f"<code>{h(details)}</code>\n\n"
                f"Проверьте заказы в StarsFlow. Если звёзды НЕ ушли — верните заявку в очередь командой "
                f"<code>/unstuck {p_id}</code> и нажмите кнопку ещё раз.",
                parse_mode="HTML"
            )
        else:
            database.release_request("payout_requests", p_id)
            await callback.message.reply(f"❌ Ошибка StarsFlow при отправке #{p_id}:\n<code>{h(details)}</code>", parse_mode="HTML")

    elif action == "payout_manual":
        with database.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE payout_requests SET status = 'completed_manual' WHERE id = %s AND status = 'processing' RETURNING id",
                    (p_id,)
                )
                completed = cur.fetchone() is not None
                conn.commit()
        if not completed:
            await callback.answer("Не удалось подтвердить статус заявки. Проверьте её вручную.", show_alert=True)
            return

        new_text = (
            f"{callback.message.html_text}\n\n"
            f"✅ <b>ВЫДАНО ВРУЧНУЮ</b>\n"
            f"👤 Отметил админ: {admin_mention}"
        )
        await callback.message.edit_text(new_text, parse_mode="HTML", reply_markup=None)

        if bot:
            try:
                await bot.send_message(
                    u_id,
                    f"{'🛒 <b>Ваша покупка выдана!</b>' if is_purchase else '🎉 <b>Ваш выигрыш подтверждён!</b>'}\n\n"
                    f"🎁 <b>{stars} ⭐ Telegram Stars</b> успешно выданы на аккаунт <b>{recip}</b>!",
                    parse_mode="HTML"
                )
            except Exception:
                pass

        # Публикуем в канал выплат
        await post_win_to_channel(is_purchase,
            f"🏆 <b>ВЫПЛАТА ВЫИГРЫША STARS</b>\n\n"
            f"👤 Получатель: @{clean_recip}\n"
            f"⭐ Выигрыш: <b>+{stars} ⭐ Telegram Stars</b>\n"
            f"Статус: ✅ Выдано вручную"
        )
        await callback.answer("Заявка отмечена выполненной!")

    elif action == "payout_cancel":
        refund = database.cancel_payout_atomic(p_id)
        if refund is None:
            await callback.answer("Не удалось отменить заявку или вернуть средства. Нужна ручная проверка.", show_alert=True)
            return
        cost = float(refund["cost"])

        new_text = (
            f"{callback.message.html_text}\n\n"
            f"❌ <b>ОТКЛОНЕНО С ВОЗВРАТОМ</b>\n"
            f"👤 Отклонил админ: {admin_mention}\n"
            f"💰 Игроку возвращено: <b>{cost:.2f} ₽</b>"
        )
        await callback.message.edit_text(new_text, parse_mode="HTML", reply_markup=None)

        if bot:
            try:
                await bot.send_message(
                    u_id,
                    f"⚠️ <b>Заявка на {'покупку' if is_purchase else 'выигрыш'} {stars} ⭐ отклонена администратором.</b>\n\n"
                    f"💰 Сумма (<b>+{cost:.2f} ₽</b>) полностью возвращена на ваш игровой баланс.",
                    parse_mode="HTML"
                )
            except Exception:
                pass
        await callback.answer("Заявка отменена, ставка возвращена!")


# ----------------- КОМАНДЫ ДЛЯ ПОЛЬЗОВАТЕЛЕЙ -----------------

@dp.message(Command("start"))
async def start_handler(message: types.Message, command: CommandObject = None):
    user_id = message.from_user.id
    uname = message.from_user.username or message.from_user.first_name or f"id{user_id}"
    
    is_new = False
    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE user_id = %s", (user_id,))
            if not cur.fetchone():
                is_new = True

    referrer_id = None
    args = command.args if command else None
    if not args:
        parts = message.text.split()
        if len(parts) > 1:
            args = parts[1]

    if args and args.startswith("ref_"):
        try:
            ref_str = args.replace("ref_", "").strip()
            if ref_str.isdigit() and int(ref_str) != user_id:
                referrer_id = int(ref_str)
        except Exception:
            pass

    user = database.get_or_create_user(user_id, uname, referrer_id)

    # Пригласивший получает билет только после проверки активности и профиля реферала.
    if is_new and user.get("referrer_id") and bot:
        try:
            await bot.send_message(
                user["referrer_id"],
                f"🎉 <b>У вас новый реферал!</b>\n"
                f"👤 Игрок: {h(uname if not message.from_user.username else '@' + uname)}\n"
                f"⏳ Билет будет начислен после проверки активности друга.",
                parse_mode="HTML"
            )
        except Exception:
            pass

    text = (
        f"👋 <b>Добро пожаловать в Lucky Stars!</b>\n\n"
        f"Здесь ты можешь выиграть и забрать <b>Telegram Stars ⭐</b> с повышенным шансом!\n\n"
        f"💰 Твой баланс: <b>{user['balance']:.2f} ₽</b>\n"
        f"🎟 Билеты: <b>{user['tickets']} шт.</b>\n\n"
        f"👥 <b>Приглашай друзей:</b>\n"
        f"Получай <b>{REF_PERCENT * 100:g}% от их ставок</b> + <b>{database.REF_TICKETS} 🎟 после проверки активности друга</b>.\n\n"
        + (f"🎁 <b>Приветственный бонус: {database.WELCOME_TICKETS + (database.REF_INVITEE_TICKETS if user.get('referrer_id') else 0)} 🎟</b> уже на твоём счету!\n\n" if is_new else "")
        + f"💳 Бонус к пополнению: <b>+{database.FIRST_DEPOSIT_BONUS_PCT * 100:g}%</b> на первое, затем <b>+{database.DEPOSIT_BONUS_PCT * 100:g}%</b> на каждое\n\n"
        f"👇 Нажми на кнопку ниже, чтобы открыть приложение:"
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🚀 Открыть Lucky Stars", web_app=WebAppInfo(url=WEBAPP_URL))]]
    )
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)


@dp.message(Command("rules"))
async def rules_handler(message: types.Message):
    text = (
        "⚖️ <b>Пользовательское соглашение и правила Lucky Stars</b>\n\n"
        "1. Сервис предоставляет доступ к интерактивной программе приобретения цифровых товаров (Telegram Stars и подарки).\n"
        "2. Баланс в приложении выражен в учетных баллах (₽) и предназначен исключительно для использования внутри сервиса.\n"
        "3. Все выигрыши начисляются в виде официальных цифровых активов (Telegram Stars / подарки) на указанный Telegram-аккаунт.\n"
        "4. Все операции по пополнению являются окончательными.\n"
        "5. Участвуя в программе, вы подтверждаете, что вам исполнилось 18 лет."
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("help"))
async def help_handler(message: types.Message):
    text = (
        "ℹ️ <b>Как играть в Lucky Stars</b>\n\n"
        "1. Открой приложение кнопкой «Играть ⭐️» внизу чата.\n"
        "2. Выбери, сколько звёзд хочешь выиграть, и шанс — чем выше шанс, тем дороже спин.\n"
        "3. Выигрыш отправляется на указанный @username в течение 24 часов.\n"
        f"4. За проигрыш со ставкой от {MIN_COST_FOR_TICKET:g} ₽ дают билет 🎟 — билеты меняются на подарки в магазине.\n"
        "5. Во вкладке «Игры» есть «Кейсы»: платные с призом из списка и бесплатный ежедневный, где выпадают подарки. Список призов виден перед открытием.\n\n"
        "Команды:\n"
        "/start — главное меню и баланс\n"
        "/rules — правила сервиса\n"
        "/mute — выключить напоминания о бонусе (/unmute — включить)\n\n"
        "<i>Есть риск проигрыша. Только для 18+.</i>"
    )
    await message.answer(text, parse_mode="HTML", reply_markup=open_app_keyboard())


BOT_COMMANDS = [
    ("start", "Главное меню и баланс"),
    ("help", "Как играть"),
    ("rules", "Правила сервиса"),
    ("mute", "Выключить напоминания"),
    ("unmute", "Включить напоминания"),
]
BOT_DESCRIPTION = (
    "🎰 Lucky Stars — рулетка Telegram Stars.\n\n"
    "Два режима: Lucky Buy — выбирай размер выигрыша и шанс, и Кейсы — открывай и забирай призы. "
    "Бесплатные билеты за ежедневный бонус и друзей — меняй их на подарки.\n\n"
    "Есть риск проигрыша. 18+."
)
BOT_SHORT_DESCRIPTION = "Lucky Buy и кейсы с призами Telegram Stars. 18+"

async def setup_bot_profile():
    """Команды в меню «/» и описание на пустом экране чата."""
    from aiogram.types import BotCommand
    try:
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in BOT_COMMANDS])
        await bot.set_my_description(BOT_DESCRIPTION)
        await bot.set_my_short_description(BOT_SHORT_DESCRIPTION)
    except Exception as e:
        logger.error(f"Не удалось обновить профиль бота: {e}")


# ----------------- АДМИН-ПАНЕЛЬ И КОМАНДЫ -----------------

ADMIN_PENDING_ACTION = {}


def admin_panel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"), InlineKeyboardButton(text="🔍 Пользователь", callback_data="adm:user")],
        [InlineKeyboardButton(text="➕ Начислить ₽", callback_data="adm:give"), InlineKeyboardButton(text="➖ Списать ₽", callback_data="adm:take")],
        [InlineKeyboardButton(text="✏️ Установить баланс", callback_data="adm:setbalance"), InlineKeyboardButton(text="🎟 Выдать билеты", callback_data="adm:tickets")],
        [InlineKeyboardButton(text="🎁 Создать промокод", callback_data="adm:promo_add"), InlineKeyboardButton(text="📋 Список промокодов", callback_data="adm:promo_list")],
        [InlineKeyboardButton(text="🚫 Отключить промокод", callback_data="adm:promo_off")],
        [InlineKeyboardButton(text="🧪 Тест StarsFlow", callback_data="adm:testwin"), InlineKeyboardButton(text="↩️ Вернуть заявку", callback_data="adm:unstuck")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="adm:broadcast"), InlineKeyboardButton(text="⏰ Тест напоминания", callback_data="adm:remindtest")],
        [InlineKeyboardButton(text="🎁 Проверка подарков", callback_data="adm:gifts")],
        [InlineKeyboardButton(text="📦 Склад NFT", callback_data="adm:nftstock"), InlineKeyboardButton(text="💠 Входящие NFT", callback_data="adm:nftdeposits")],
        [InlineKeyboardButton(text="➕ Добавить NFT", callback_data="adm:nftadd"), InlineKeyboardButton(text="⏳ Ожидают закупки", callback_data="adm:nftpending")],
        [InlineKeyboardButton(text="🛠 Включить / выключить техперерыв", callback_data="adm:maintenance")],
        [InlineKeyboardButton(text="🔄 Обновить панель", callback_data="adm:home")],
    ])


@dp.message(Command("admin"))
async def admin_panel(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    state = await asyncio.to_thread(database.get_maintenance_state)
    status = "🟠 включён" if state.get("enabled") else "🟢 выключен"
    await message.answer(
        "👑 <b>Панель администратора Lucky Stars</b>\n"
        f"Технический перерыв: <b>{status}</b>\n\n"
        "Выбери действие. Для операций с пользователем или промокодом бот попросит параметры отдельным сообщением.",
        parse_mode="HTML", reply_markup=admin_panel_keyboard()
    )


@dp.callback_query(F.data.startswith("admdep:"))
async def admin_nft_deposit_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer("Некорректная заявка", show_alert=True)
        return
    action, deposit_id = parts[1], int(parts[2])
    if action == "resolve":
        ADMIN_PENDING_ACTION[callback.from_user.id] = f"nftdeposit:{deposit_id}"
        await callback.answer()
        await callback.message.answer(f"Отправь числовой Telegram ID получателя для NFT-заявки #{deposit_id}.")
        return
    if action == "reject":
        changed = await asyncio.to_thread(database.reject_nft_deposit, deposit_id, "Отклонено администратором")
        await callback.answer("Отклонено" if changed else "Уже обработано", show_alert=True)
        return
    await callback.answer("Неизвестное действие", show_alert=True)


@dp.callback_query(F.data.startswith("adm:"))
async def admin_panel_callback(callback: CallbackQuery):
    admin_id = callback.from_user.id
    if not is_admin(admin_id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    await callback.answer()
    if action == "nftstock":
        rows = await asyncio.to_thread(database.nft_stock_summary)
        totals = {"available": 0, "reserved": 0, "delivered": 0}
        lines = ["📦 <b>Склад NFT</b>"]
        for row in rows:
            key = row["stock_key"]
            name = NFT_COLLECTION.get(key, (key, 0))[0]
            count = int(row["n"])
            totals[row["status"]] = totals.get(row["status"], 0) + count
            lines.append(f"{h(name)} · {row['status']}: <b>{count}</b>")
        lines.append(f"\nДоступно: {totals['available']} · Зарезервировано: {totals['reserved']} · Выдано: {totals['delivered']}")
        await callback.message.answer("\n".join(lines), parse_mode="HTML")
        return
    if action == "nftpending":
        rows = await asyncio.to_thread(database.list_pending_nft_gifts, 50)
        if not rows:
            await callback.message.answer("⏳ Нет выигрышей, ожидающих закупки NFT.")
            return
        lines = ["⏳ <b>Ожидают закупки</b>"]
        for row in rows:
            lines.append(f"\nЗаявка #{row['id']} · {h(row['gift_name'])}\nТип: <code>{h(row['stock_key'])}</code> · user_id: <code>{row['user_id']}</code> · {row['status']}")
        await callback.message.answer("\n".join(lines), parse_mode="HTML")
        return
    if action == "nftadd":
        ADMIN_PENDING_ACTION[admin_id] = "nftadd"
        await callback.message.answer("Отправь: <code>stock_key asset_ref стоимость_₽</code>\nПример: <code>pretty_posy gift-unique-slug 575</code>", parse_mode="HTML")
        return
    if action == "nftdeposits":
        rows = await asyncio.to_thread(database.list_nft_deposits, "review", 30)
        if not rows:
            await callback.message.answer("💠 <b>Входящие NFT</b>\nНет подарков, ожидающих проверки.", parse_mode="HTML")
            return
        lines = ["💠 <b>Входящие NFT на проверке</b>"]
        buttons = []
        for row in rows:
            sender = "@" + h(row.get("sender_username") or "неизвестен")
            metadata = row.get("raw_metadata") or {}
            sender_id = metadata.get("sender_user_id") if isinstance(metadata, dict) else None
            sender_line = f"\nTelegram ID: <code>{sender_id}</code>" if sender_id else ""
            lines.append(f"\n<b>#{row['id']}</b> · {h(row['gift_name'])}\nОтправитель: {sender}{sender_line}\nAsset: <code>{h(row['asset_ref'])}</code>")
            buttons.append([InlineKeyboardButton(text=f"Зачислить #{row['id']}", callback_data=f"admdep:resolve:{row['id']}"),
                            InlineKeyboardButton(text=f"Отклонить #{row['id']}", callback_data=f"admdep:reject:{row['id']}")])
        await callback.message.answer("\n".join(lines), parse_mode="HTML",
                                      reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        return
    if action in {"home"}:
        state = await asyncio.to_thread(database.get_maintenance_state)
        status = "🟠 включён" if state.get("enabled") else "🟢 выключен"
        await callback.message.edit_text(f"👑 <b>Панель администратора Lucky Stars</b>\nТехнический перерыв: <b>{status}</b>\n\nВыбери действие.", parse_mode="HTML", reply_markup=admin_panel_keyboard())
        return
    if action == "stats":
        stats = await asyncio.to_thread(database.get_stats)
        text = ("📊 <b>Статистика Lucky Stars</b>\n\n"
                f"👥 Пользователей: <b>{stats['total_users']}</b>\n"
                f"🎲 Игр: <b>{stats['total_games']}</b>\n"
                f"💸 Оборот: <b>{stats['total_turnover']} ₽</b>\n"
                f"🏆 Побед: <b>{stats['total_wins']}</b>\n"
                f"🎟 Билетов выдано: <b>{stats.get('total_tickets', 0)}</b>")
        await callback.message.answer(text, parse_mode="HTML", reply_markup=admin_panel_keyboard())
        return
    if action == "promo_list":
        rows = await asyncio.to_thread(database.list_promos)
        lines = [f"{'🟢' if r['active'] else '⚪'} <code>{h(r['code'])}</code> — {r['tickets']} 🎟 + {r['rub']:g} ₽; {r['used']}/{r['max_uses'] or '∞'}" for r in rows]
        await callback.message.answer("🎁 <b>Промокоды</b>\n\n" + ("\n".join(lines) if lines else "Промокодов пока нет."), parse_mode="HTML")
        return
    if action == "maintenance":
        current = await asyncio.to_thread(database.get_maintenance_state)
        new_state = await asyncio.to_thread(database.set_maintenance_state, not current.get("enabled"), current.get("message"))
        await callback.message.answer("🛠 Технический перерыв включён." if new_state['enabled'] else "✅ Технический перерыв выключен.", reply_markup=admin_panel_keyboard())
        return
    if action == "broadcast":
        BROADCAST_PENDING.pop(admin_id, None)
        BROADCAST_WAIT.add(admin_id)
        await callback.message.answer("📢 Отправь следующим сообщением текст или фото для рассылки. Для отмены — /cancel.")
        return
    if action == "remindtest":
        kb = open_app_keyboard("🎁 Забрать бонус")
        await callback.message.answer(reminder_text(5, True), parse_mode="HTML", reply_markup=kb)
        await callback.message.answer(reminder_text(0, False), parse_mode="HTML", reply_markup=kb)
        return
    if action == "gifts":
        try:
            mapping = await resolve_tg_gift_ids(force=True)
            lines = [f"{'✅' if key in mapping else '❌'} {h(name)} — {h(mapping.get(key, 'не найден'))}" for key, (name, icon, stars) in GIFT_CATALOG.items()]
            await callback.message.answer("🎁 <b>Проверка Telegram-подарков</b>\n" + "\n".join(lines), parse_mode="HTML")
        except Exception as e:
            await callback.message.answer(f"Не удалось проверить подарки: {h(str(e))}")
        return
    prompts = {
        "user": "Отправь Telegram @username или числовой ID пользователя.",
        "give": "Отправь: @username сумма (например: @ivan 50).",
        "take": "Отправь: @username сумма (например: @ivan 10).",
        "setbalance": "Отправь: @username новый_баланс.",
        "tickets": "Отправь: @username количество_билетов.",
        "promo_add": "Отправь: КОД билеты рубли [лимит] [дней].",
        "promo_off": "Отправь код промокода, который нужно отключить.",
        "testwin": "Отправь количество Stars для теста (например 50).",
        "unstuck": "Отправь номер зависшей заявки.",
    }
    if action in prompts:
        ADMIN_PENDING_ACTION[admin_id] = action
        await callback.message.answer("✏️ " + prompts[action] + "\n\nДля отмены отправь /cancel.")


@dp.message(lambda message: message.from_user is not None and message.from_user.id in ADMIN_PENDING_ACTION)
async def admin_pending_input(message: types.Message):
    admin_id = message.from_user.id
    if not is_admin(admin_id):
        ADMIN_PENDING_ACTION.pop(admin_id, None)
        return
    if (message.text or "").strip() == "/cancel":
        ADMIN_PENDING_ACTION.pop(admin_id, None)
        await message.answer("Действие отменено.", reply_markup=admin_panel_keyboard())
        return
    action = ADMIN_PENDING_ACTION.pop(admin_id)
    parts = (message.text or "").split()
    try:
        if action in {"user", "give", "take", "setbalance", "tickets"}:
            if not parts:
                raise ValueError("Не указан пользователь")
            target = resolve_target_user(admin_id, message.from_user.username, parts[0])
            if not target:
                raise ValueError("Пользователь не найден")
            if action == "user":
                await message.answer(f"👤 <b>Пользователь</b>\nID: <code>{target['user_id']}</code>\nИмя: <b>{h(target['username'])}</b>\nБаланс: <b>{target['balance']:.2f} ₽</b>\nБилеты: <b>{target['tickets']}</b>\nРефералов: <b>{target.get('ref_count', 0)}</b>", parse_mode="HTML")
            elif len(parts) < 2:
                raise ValueError("Укажи ещё сумму или количество")
            elif action == "tickets":
                count = int(parts[1]); database.add_user_tickets(target['user_id'], count)
                await message.answer(f"🎟 Выдано {count} билетов пользователю {h(target['username'])}.", parse_mode="HTML")
            else:
                amount = float(parts[1].replace(',', '.'))
                if not math.isfinite(amount) or amount < 0:
                    raise ValueError("Сумма должна быть конечным неотрицательным числом")
                if action == "give":
                    database.update_user_balance(target['user_id'], amount)
                elif action == "take":
                    if database.try_spend_balance(target['user_id'], amount) is None:
                        raise ValueError("Недостаточно средств на балансе")
                else:
                    database.set_user_balance(target['user_id'], amount)
                updated = resolve_target_user(admin_id, message.from_user.username, str(target['user_id']))
                await message.answer(f"✅ Баланс {h(target['username'])}: <b>{updated['balance']:.2f} ₽</b>.", parse_mode="HTML")
        elif action == "promo_add":
            if len(parts) < 3: raise ValueError("Формат: КОД билеты рубли [лимит] [дней]")
            code=parts[0].upper(); tickets=int(parts[1]); rub=float(parts[2].replace(',', '.'))
            max_uses=int(parts[3]) if len(parts)>3 else 0; days=int(parts[4]) if len(parts)>4 else None
            if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code) or min(tickets, rub, max_uses) < 0: raise ValueError("Некорректные параметры промокода")
            database.create_promo(code, tickets, rub, max_uses, days)
            await message.answer(f"✅ Промокод <code>{h(code)}</code> создан.", parse_mode="HTML")
        elif action == "promo_off":
            if not parts: raise ValueError("Укажи код")
            ok=database.set_promo_active(parts[0], False)
            await message.answer("✅ Промокод отключён." if ok else "Промокод не найден.")
        elif action == "testwin":
            amount=int(parts[0]) if parts else 50
            if amount <= 0 or amount > 10000: raise ValueError("Количество должно быть от 1 до 10000")
            username=message.from_user.username or message.from_user.first_name
            await message.answer(f"⏳ Тест StarsFlow: {amount} ⭐ для @{username}...")
            success, details, uncertain = await send_stars_via_starsflow(username, amount)
            await message.answer(("✅ Успех\n" if success else "❌ Не удалось\n") + h(str(details)), parse_mode="HTML")
        elif action == "unstuck":
            if not parts or not parts[0].isdigit(): raise ValueError("Нужен числовой номер заявки")
            database.release_request("payout_requests", int(parts[0]))
            await message.answer(f"↩️ Заявка #{parts[0]} возвращена в очередь.")
        elif action == "nftadd":
            if len(parts) < 3:
                raise ValueError("Формат: stock_key asset_ref стоимость_₽")
            stock_key, asset_ref = parts[0], parts[1]
            cost = float(parts[2].replace(",", "."))
            stock_id = await asyncio.to_thread(database.nft_stock_add, stock_key, asset_ref, cost)
            await message.answer(f"✅ NFT добавлен на склад. ID: <code>{stock_id}</code>", parse_mode="HTML")
        elif action.startswith("nftdeposit:"):
            if not parts or not parts[0].isdigit():
                raise ValueError("Отправь числовой Telegram ID пользователя.")
            deposit_id = int(action.split(":", 1)[1])
            approved = await asyncio.to_thread(database.approve_nft_deposit, deposit_id, int(parts[0]))
            if not approved:
                raise ValueError("Заявка уже обработана или пользователь не найден.")
            await message.answer(f"✅ NFT-заявка #{deposit_id} зачислена в инвентарь пользователя ID {parts[0]}.")
            if bot:
                try:
                    await bot.send_message(int(parts[0]), "💠 Ваш Telegram NFT-подарок проверен и добавлен в инвентарь Lucky Stars.")
                except Exception:
                    pass
    except Exception as e:
        await message.answer(f"❌ {h(str(e))}", parse_mode="HTML")
    await message.answer("👑 Панель администратора", reply_markup=admin_panel_keyboard())

@dp.message(Command("testwin"))
async def test_win_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    amount = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 50
    username = message.from_user.username or message.from_user.first_name

    await message.answer(f"⏳ Отправляем тестовый запрос на {amount} ⭐ для @{username} в StarsFlow...")
    success, details, uncertain = await send_stars_via_starsflow(username, amount)
    if success:
        await message.answer(f"✅ <b>УСПЕХ! Звёзды отправлены!</b>\n\n{h(details)}", parse_mode="HTML")
    else:
        note = "\n\n⚠️ Ответа не было — заказ мог пройти, проверьте в StarsFlow." if uncertain else ""
        await message.answer(f"❌ <b>Тест не удался!</b>\n\n<code>{h(details)}</code>{note}", parse_mode="HTML")

@dp.message(Command("unstuck"))
async def unstuck_handler(message: types.Message):
    """Возвращает заявку из 'processing' в очередь (после проверки, что звёзды не ушли)."""
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("⚠️ Формат: <code>/unstuck номер_заявки</code>", parse_mode="HTML")
        return
    database.release_request("payout_requests", int(parts[1]))
    await message.answer(f"↩️ Заявка #{parts[1]} возвращена в очередь (если была в обработке). Кнопки в исходном сообщении снова работают.")

@dp.message(Command("gifts"))
async def gifts_handler(message: types.Message):
    """Диагностика автоотправки: какие подарки Telegram видит бот и какие из нашего каталога сопоставились."""
    if not is_admin(message.from_user.id):
        return
    try:
        mapping = await resolve_tg_gift_ids(force=True)
        lines = []
        for key, (name, icon, stars) in GIFT_CATALOG.items():
            ok = key in mapping
            lines.append(f"{'✅' if ok else '❌'} {icon} {h(name)} ({stars}⭐)" + (f" — <code>{mapping[key]}</code>" if ok else " — не найден"))
        available = await fetch_available_gifts()
        text = "🎁 <b>Автоотправка подарков</b>\n\n" + "\n".join(lines)
        if len(mapping) < len(GIFT_CATALOG):
            regular = [g for g in available if g.get("total_count") is None]
            text += "\n\n<b>Доступные обычные подарки Telegram</b> (для GIFT_IDS_JSON):\n" + "\n".join(
                f"{(g.get('sticker') or {}).get('emoji', '?')} {g.get('star_count')}⭐ — <code>{g['id']}</code>" for g in regular[:25])
        text += "\n\nПодарки оплачиваются из баланса Stars бота: держите там запас."
        await message.answer(text, parse_mode="HTML")
    except Exception as e:
        await message.answer(f"Не удалось получить список подарков: {h(str(e))}")

@dp.message(Command("stats"))
async def stats_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return

    try:
        stats = database.get_stats()
        text = (
            "📈 <b>Статистика проекта:</b>\n\n"
            f"👥 Всего пользователей: <b>{stats['total_users']}</b>\n"
            f"🎲 Всего игр сыграно: <b>{stats['total_games']}</b>\n"
            f"💸 Общий оборот ставок: <b>{stats['total_turnover']} ₽</b>\n"
            f"🏆 Побед (Звёзды): <b>{stats['total_wins']}</b>\n"
            f"🎟 Билетов выдано: <b>{stats.get('total_tickets', 0)} шт.</b>"
        )
        try:
            f = database.get_funnel()
            pct = lambda a, b: f"{a / b * 100:.0f}%" if b else "—"
            text += (
                "\n\n🔻 <b>Воронка:</b>\n"
                f"1️⃣ Запустили бота: <b>{f['total']}</b>\n"
                f"2️⃣ Открыли Mini App: <b>{f['opened']}</b> ({pct(f['opened'], f['total'])})\n"
                f"3️⃣ Сыграли хотя бы раз: <b>{f['played']}</b> ({pct(f['played'], f['total'])})\n"
                f"4️⃣ Сыграли 2+ раза: <b>{f['played_2plus']}</b> ({pct(f['played_2plus'], f['played'])} от сыгравших)\n"
                f"5️⃣ Вернулись в другой день: <b>{f['returned']}</b> ({pct(f['returned'], f['played'])} от сыгравших)\n\n"
                f"💳 Пополняли баланс: <b>{f['deposited']}</b> ({pct(f['deposited'], f['total'])})\n"
                f"🎁 Брали ежедневный бонус: <b>{f['daily_users']}</b>\n"
                f"👥 Пришли по рефералке: <b>{f['referred']}</b>\n"
                f"🆕 Новых за 24ч / 7 дней: <b>{f['new_24h']}</b> / <b>{f['new_7d']}</b>\n"
                "<i>Пункт 2 считается с момента обновления бота.</i>"
            )
        except Exception as fe:
            logger.error(f"Ошибка воронки: {fe}")
        try:
            cs = database.get_case_stats()
            if cs:
                titles = {cid: c["title"] for cid, c in ACTIVE_CASES.items()}
                titles["daily"] = "Ежедневный (бесплатный)"
                lines = []
                for r in cs:
                    rtp = f"RTP {r['paid'] / r['turnover'] * 100:.0f}%" if r["turnover"] else "бесплатный"
                    lines.append(f"• {h(titles.get(r['case_id'], r['case_id']))}: {r['opens']} откр., оборот {r['turnover']:.0f} ₽, отдано {r['paid']:.0f} ₽ ({rtp})")
                text += "\n\n📦 <b>Кейсы:</b>\n" + "\n".join(lines)
        except Exception as ce:
            logger.error(f"Ошибка статистики кейсов: {ce}")
        await message.answer(text, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Ошибка статистики: {e}")
        await message.answer(f"❌ Ошибка статистики: {e}")

@dp.message(Command("user"))
async def user_info_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("⚠️ Формат: <code>/user @username</code> или ID", parse_mode="HTML")
        return

    target = resolve_target_user(message.from_user.id, message.from_user.username, parts[1])
    if not target:
        await message.answer("❌ Пользователь не найден в базе данных.", parse_mode="HTML")
        return

    text = (
        f"👤 <b>Профиль пользователя:</b>\n\n"
        f"🆔 ID: <code>{target['user_id']}</code>\n"
        f"Имя / Юзернейм: <b>{target['username']}</b>\n"
        f"💰 Баланс: <b>{target['balance']:.2f} ₽</b>\n"
        f"🎟 Билеты: <b>{target['tickets']} шт.</b>\n"
        f"👥 Рефералов: <b>{target.get('ref_count', 0)} чел.</b>\n"
        f"💸 Доход с реф.: <b>{target.get('ref_earned', 0.0):.2f} ₽</b>"
    )
    await message.answer(text, parse_mode="HTML")

@dp.message(Command("give"))
async def give_balance_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("⚠️ Формат: <code>/give @username сумма</code>", parse_mode="HTML")
        return

    target = resolve_target_user(message.from_user.id, message.from_user.username, parts[1])
    if not target:
        await message.answer("❌ Пользователь не найден.", parse_mode="HTML")
        return

    try:
        amount = float(parts[2].replace(",", "."))
    except ValueError:
        await message.answer("❌ Неверная сумма.", parse_mode="HTML")
        return

    if not math.isfinite(amount) or amount < 0:
        await message.answer("❌ Сумма должна быть конечным неотрицательным числом.")
        return
    database.update_user_balance(target["user_id"], amount)
    new_data = resolve_target_user(message.from_user.id, message.from_user.username, str(target["user_id"]))

    await message.answer(
        f"✅ Начислено <b>+{amount:.2f} ₽</b> пользователю {target['username']}!\n"
        f"💰 Новый баланс: <b>{new_data['balance']:.2f} ₽</b>",
        parse_mode="HTML"
    )

@dp.message(Command("take"))
async def take_balance_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("⚠️ Формат: <code>/take @username сумма</code>", parse_mode="HTML")
        return

    target = resolve_target_user(message.from_user.id, message.from_user.username, parts[1])
    if not target:
        await message.answer("❌ Пользователь не найден.", parse_mode="HTML")
        return

    try:
        amount = float(parts[2].replace(",", "."))
    except ValueError:
        await message.answer("❌ Неверная сумма.", parse_mode="HTML")
        return

    if not math.isfinite(amount) or amount < 0:
        await message.answer("❌ Сумма должна быть конечным неотрицательным числом.")
        return
    if database.try_spend_balance(target["user_id"], amount) is None:
        await message.answer("❌ Недостаточно средств на балансе.")
        return
    new_data = resolve_target_user(message.from_user.id, message.from_user.username, str(target["user_id"]))

    await message.answer(
        f"✅ Списано <b>-{amount:.2f} ₽</b> у {target['username']}.\n"
        f"💰 Баланс: <b>{new_data['balance']:.2f} ₽</b>",
        parse_mode="HTML"
    )

@dp.message(Command("setbalance"))
async def set_balance_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("⚠️ Формат: <code>/setbalance @username сумма</code>", parse_mode="HTML")
        return

    target = resolve_target_user(message.from_user.id, message.from_user.username, parts[1])
    if not target:
        await message.answer("❌ Пользователь не найден.", parse_mode="HTML")
        return

    try:
        amount = float(parts[2].replace(",", "."))
    except ValueError:
        await message.answer("❌ Неверная сумма.", parse_mode="HTML")
        return

    if not math.isfinite(amount) or amount < 0:
        await message.answer("❌ Баланс должен быть конечным неотрицательным числом.")
        return
    database.set_user_balance(target["user_id"], amount)
    await message.answer(
        f"✅ Баланс {target['username']} установлен на <b>{amount:.2f} ₽</b>.",
        parse_mode="HTML"
    )

@dp.message(Command("tickets"))
async def tickets_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("⚠️ Формат: <code>/tickets @username количество</code>", parse_mode="HTML")
        return

    target = resolve_target_user(message.from_user.id, message.from_user.username, parts[1])
    if not target:
        await message.answer("❌ Пользователь не найден.", parse_mode="HTML")
        return

    try:
        count = int(parts[2])
    except ValueError:
        await message.answer("❌ Количество должно быть числом.", parse_mode="HTML")
        return

    if count <= 0:
        await message.answer("❌ Количество билетов должно быть больше нуля.")
        return
    database.add_user_tickets(target["user_id"], count)
    new_data = resolve_target_user(message.from_user.id, message.from_user.username, str(target["user_id"]))
    await message.answer(
        f"✅ Билеты для {target['username']}: <b>{new_data['tickets']} шт.</b>",
        parse_mode="HTML"
    )


# ----------------- ОПЛАТА TELEGRAM STARS (XTR) -----------------

@dp.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery):
    payload = pre_checkout_query.invoice_payload or ""
    match = re.fullmatch(r"stars_([1-9][0-9]{0,5})", payload)
    ok = (
        pre_checkout_query.currency == "XTR"
        and match is not None
        and int(match.group(1)) == int(pre_checkout_query.total_amount)
        and (not STARS_INVOICE_MAX or int(match.group(1)) <= STARS_INVOICE_MAX)
    )
    if ok:
        await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)
    else:
        await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=False, error_message="Неизвестный счёт")

@dp.message(F.successful_payment)
async def successful_payment(message: types.Message):
    payment = message.successful_payment
    user_id = message.from_user.id

    stars_amount = payment.total_amount  # фактически оплаченная сумма из Telegram

    # Повторно проверяем данные уже подтверждённого платежа перед зачислением.
    payload = payment.invoice_payload or ""
    payload_match = re.fullmatch(r"stars_([1-9][0-9]{0,5})", payload)
    charge_id = (payment.telegram_payment_charge_id or "").strip()
    payment_valid = (
        payment.currency == "XTR"
        and payload_match is not None
        and int(payload_match.group(1)) == int(stars_amount)
        and (not STARS_INVOICE_MAX or int(stars_amount) <= STARS_INVOICE_MAX)
        and bool(charge_id)
        and int(stars_amount) > 0
    )
    if not payment_valid:
        logger.error(
            "Отклонено некорректное successful_payment: user_id=%s, currency=%s, amount=%s",
            user_id, payment.currency, stars_amount
        )
        await notify_admins(
            f"⚠️ <b>Некорректное уведомление об оплате Stars</b>\n"
            f"Пользователь ID: <code>{user_id}</code>. Зачисление не выполнено."
        )
        return

    # Платёж, баланс и бонус пополнения фиксируются одной транзакцией.
    rub_added = stars_amount * STARS_DEPOSIT_RATE
    credit = database.credit_stars_payment(user_id, charge_id, stars_amount, rub_added)
    if not credit["credited"]:
        logger.warning(f"Повторный апдейт оплаты {payment.telegram_payment_charge_id} — пропущен")
        return
    bonus, was_first = credit["bonus"], credit["was_first"]
    bonus_msg = f"\n🎁 <b>+{bonus:.2f} ₽</b> бонуса за {'первое пополнение' if was_first else 'пополнение'}!" if bonus > 0 else ""

    await message.answer(
        f"🎉 <b>Оплата прошла успешно!</b>\n\n"
        f"Зачислено за {stars_amount} ⭐: <b>+{rub_added:.2f} ₽</b>{bonus_msg}",
        parse_mode="HTML"
    )



# ----------------- РАССЫЛКИ И НАПОМИНАНИЯ -----------------

BROADCAST_WAIT = set()      # админы, от которых бот ждёт сообщение для рассылки
BROADCAST_PENDING = {}      # admin_id -> (chat_id, message_id) — ждёт подтверждения
BROADCAST_RUNNING = False
BACKGROUND_TASKS = set()

def spawn(coro):
    """Запуск фоновой задачи с удержанием ссылки (иначе её может собрать сборщик мусора)."""
    task = asyncio.create_task(coro)
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)
    return task

def open_app_keyboard(text: str = "🎮 Открыть Lucky Stars"):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, web_app=WebAppInfo(url=WEBAPP_URL))]])

async def notify_admins(text: str):
    if not bot:
        return
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception:
            pass

async def deliver(user_id: int, send):
    """Отправка одному пользователю. Возвращает 'ok' | 'blocked' | 'fail'.
    Блокировки бота запоминаем, чтобы не слать им в следующий раз."""
    for _ in range(2):
        try:
            await send()
            return "ok"
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError:
            await asyncio.to_thread(database.set_blocked, user_id, True)
            return "blocked"
        except TelegramBadRequest as e:
            msg = str(e).lower()
            if "chat not found" in msg or "deactivated" in msg:
                await asyncio.to_thread(database.set_blocked, user_id, True)
                return "blocked"
            return "fail"
        except Exception:
            return "fail"
    return "fail"

async def run_broadcast(admin_id: int, from_chat_id: int, message_id: int):
    global BROADCAST_RUNNING
    if BROADCAST_RUNNING:
        await notify_admins("⚠️ Другая рассылка ещё идёт, дождитесь её завершения.")
        return
    BROADCAST_RUNNING = True
    try:
        user_ids = await asyncio.to_thread(database.get_broadcast_recipients)
        keyboard = open_app_keyboard()
        sent = blocked = failed = 0
        for uid in user_ids:
            res = await deliver(uid, lambda uid=uid: bot.copy_message(
                chat_id=uid, from_chat_id=from_chat_id, message_id=message_id, reply_markup=keyboard))
            if res == "ok":
                sent += 1
            elif res == "blocked":
                blocked += 1
            else:
                failed += 1
            await asyncio.sleep(0.05)  # ~20 сообщений/сек, в пределах лимитов Telegram
        try:
            await bot.send_message(
                admin_id,
                "📢 <b>Рассылка завершена</b>\n\n"
                f"✅ Доставлено: <b>{sent}</b>\n"
                f"🚫 Заблокировали бота: <b>{blocked}</b>\n"
                f"⚠️ Ошибки: <b>{failed}</b>\n"
                f"Всего в списке: <b>{len(user_ids)}</b>",
                parse_mode="HTML"
            )
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Ошибка рассылки: {e}")
        await notify_admins(f"❌ Рассылка остановлена ошибкой: <code>{e}</code>")
    finally:
        BROADCAST_RUNNING = False

def _waiting_broadcast(message: types.Message) -> bool:
    return (
        message.from_user is not None
        and message.from_user.id in BROADCAST_WAIT
        and not (message.text or "").startswith("/")
    )

@dp.message(Command("broadcast"))
async def broadcast_start(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    BROADCAST_PENDING.pop(message.from_user.id, None)
    BROADCAST_WAIT.add(message.from_user.id)
    await message.answer(
        "📢 <b>Рассылка всем игрокам</b>\n\n"
        "Отправьте <b>одним сообщением</b> то, что нужно разослать: текст или фото с подписью "
        "(жирный шрифт, ссылки и эмодзи сохранятся). Под сообщением автоматически появится кнопка «Открыть Lucky Stars».\n\n"
        "Отмена — /cancel",
        parse_mode="HTML"
    )

@dp.message(Command("cancel"))
async def broadcast_cancel(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    BROADCAST_WAIT.discard(message.from_user.id)
    BROADCAST_PENDING.pop(message.from_user.id, None)
    await message.answer("❎ Рассылка отменена.")

@dp.message(_waiting_broadcast)
async def broadcast_capture(message: types.Message):
    admin_id = message.from_user.id
    if not is_admin(admin_id):
        BROADCAST_WAIT.discard(admin_id)
        return
    BROADCAST_WAIT.discard(admin_id)
    BROADCAST_PENDING[admin_id] = (message.chat.id, message.message_id)
    total = len(await asyncio.to_thread(database.get_broadcast_recipients))
    try:
        await bot.copy_message(chat_id=message.chat.id, from_chat_id=message.chat.id,
                               message_id=message.message_id, reply_markup=open_app_keyboard())
    except Exception as e:
        BROADCAST_PENDING.pop(admin_id, None)
        await message.answer(f"❌ Не удалось сделать предпросмотр: <code>{e}</code>", parse_mode="HTML")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"✅ Отправить ({total})", callback_data="bc_send"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="bc_cancel"),
    ]])
    await message.answer(f"👆 Так сообщение увидят игроки.\nОтправить <b>{total}</b> пользователям?",
                         parse_mode="HTML", reply_markup=keyboard)

@dp.callback_query(F.data.in_({"bc_send", "bc_cancel"}))
async def broadcast_confirm(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет прав", show_alert=True)
        return
    pending = BROADCAST_PENDING.pop(callback.from_user.id, None)
    if callback.data == "bc_cancel" or not pending:
        text = "❎ Рассылка отменена." if callback.data == "bc_cancel" else "⌛ Черновик устарел, начните заново: /broadcast"
        await callback.message.edit_text(text)
        await callback.answer()
        return
    await callback.message.edit_text("⏳ Рассылка запущена. Отчёт придёт, когда закончится.")
    await callback.answer()
    spawn(run_broadcast(callback.from_user.id, pending[0], pending[1]))

# ----- ЕЖЕДНЕВНОЕ НАПОМИНАНИЕ О БОНУСЕ -----

def reminder_text(streak: int, at_risk: bool) -> str:
    footer = "\n\n<i>Отключить напоминания: /mute</i>"
    if at_risk and streak >= 2:
        return (f"🔥 <b>Твоя серия: {streak} дн. подряд!</b>\n"
                "Забери ежедневный бонус сегодня, чтобы не потерять её. Награда растёт с каждым днём 🎁" + footer)
    return ("🎁 <b>Ежедневный бонус ждёт тебя!</b>\n"
            "Бесплатные билеты и баллы — заберёшь за пару секунд." + footer)

async def run_daily_reminder(force: bool = False):
    """Раз в сутки напоминает о бонусе тем, кто брал его за последнюю неделю и ещё не брал сегодня."""
    if not bot:
        return {"skipped": "bot disabled"}
    if not force:
        hour = datetime.now(database.MSK).hour
        if not (REMINDER_HOUR_MSK <= hour < REMINDER_HOUR_MSK + 4):
            return {"skipped": "вне окна отправки"}
        today = database.msk_today()
        if not await asyncio.to_thread(database.claim_reminder_day, today):
            return {"skipped": "сегодня уже отправлено"}

    targets = await asyncio.to_thread(database.get_reminder_targets)
    keyboard = open_app_keyboard("🎁 Забрать бонус")
    sent = blocked = failed = 0
    for t in targets:
        text = reminder_text(t["streak"], t["at_risk"])
        res = await deliver(t["user_id"], lambda uid=t["user_id"], text=text: bot.send_message(
            uid, text, parse_mode="HTML", reply_markup=keyboard))
        if res == "ok":
            sent += 1
        elif res == "blocked":
            blocked += 1
        else:
            failed += 1
        await asyncio.sleep(0.05)

    if not force:
        await asyncio.to_thread(database.finish_reminder_day, database.msk_today(), sent)
    await notify_admins(
        "⏰ <b>Ежедневные напоминания</b>\n"
        f"✅ Доставлено: <b>{sent}</b> из <b>{len(targets)}</b>\n"
        f"🚫 Заблокировали бота: <b>{blocked}</b> · ⚠️ Ошибки: <b>{failed}</b>"
    )
    return {"sent": sent, "blocked": blocked, "failed": failed, "total": len(targets)}

async def reminder_loop():
    """Проверка раз в 10 минут. Работает, пока сервис не «спит»; на бесплатном Render
    его дополнительно будит внешний cron через /api/cron/daily."""
    while True:
        try:
            await run_daily_reminder()
        except Exception as e:
            logger.error(f"Ошибка ежедневного напоминания: {e}")
        await asyncio.sleep(600)

async def nft_expiry_loop():
    """Раз в 5 минут проверяет просроченные NFT, сохраняя своевременное истечение."""
    while True:
        try:
            burned = await asyncio.to_thread(database.expire_overdue_gifts)
            for g in burned:
                logger.info(f"NFT #{g['id']} ({g['gift_name']}) игрока {g['user_id']} сгорел")
                if bot:
                    try:
                        await bot.send_message(
                            g["user_id"],
                            f"🔥 Время вышло: <b>{h(g['gift_name'])}</b> {g['icon']} сгорел, "
                            f"условия вывода не были выполнены. Ежедневный кейс скоро снова будет доступен!",
                            parse_mode="HTML", reply_markup=open_app_keyboard()
                        )
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Ошибка сжигания просроченных NFT: {e}")
        await asyncio.sleep(300)

@dp.message(Command("remindtest"))
async def remind_test(message: types.Message):
    """Присылает админу оба варианта напоминания (только ему) — для проверки внешнего вида."""
    if not is_admin(message.from_user.id):
        return
    kb = open_app_keyboard("🎁 Забрать бонус")
    await message.answer(reminder_text(5, True), parse_mode="HTML", reply_markup=kb)
    await message.answer(reminder_text(0, False), parse_mode="HTML", reply_markup=kb)

@dp.message(Command("mute"))
async def mute_handler(message: types.Message):
    await asyncio.to_thread(database.set_notify_daily, message.from_user.id, False)
    await message.answer("🔕 Напоминания о ежедневном бонусе отключены. Включить обратно: /unmute")

@dp.message(Command("unmute"))
async def unmute_handler(message: types.Message):
    await asyncio.to_thread(database.set_notify_daily, message.from_user.id, True)
    await message.answer("🔔 Напоминания о ежедневном бонусе включены.")

@dp.message(Command("maintenance"))
@dp.message(Command("tech_on"))
@dp.message(Command("tech_off"))
async def maintenance_handler(message: types.Message, command: CommandObject):
    """Включает/выключает техперерыв во всём Mini App и блокирует изменяющие API-запросы."""
    if not is_admin(message.from_user.id):
        return
    args = (command.args or "").strip()
    invoked = (message.text or "").split()[0].split("@", 1)[0].lower()
    parts = args.split(maxsplit=1)
    mode = ("on" if invoked == "/tech_on" else "off" if invoked == "/tech_off" else (parts[0].lower() if parts else "toggle"))
    current = await asyncio.to_thread(database.get_maintenance_state)
    if mode in ("off", "выкл", "выключить", "0"):
        state = await asyncio.to_thread(database.set_maintenance_state, False, current.get("message"))
        await message.answer("✅ Технический перерыв выключен. Lucky Stars снова доступен игрокам.")
        return
    if mode not in ("on", "вкл", "включить", "1", "toggle"):
        await message.answer("Использование: /maintenance on [сообщение] или /maintenance off")
        return
    enabled = True if mode != "toggle" else not current["enabled"]
    custom_message = parts[1] if len(parts) > 1 else current.get("message")
    state = await asyncio.to_thread(database.set_maintenance_state, enabled, custom_message)
    if enabled:
        await message.answer(
            "🛠️ <b>Технический перерыв включён.</b>\n"
            "Игроки увидят заставку, а игровые и финансовые операции будут временно заблокированы.\n\n"
            f"Сообщение: {h(state['message'])}\n\n"
            "Выключить: /tech_off или /maintenance off",
            parse_mode="HTML"
        )
    else:
        await message.answer("✅ Технический перерыв выключен. Lucky Stars снова доступен игрокам.")


@dp.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated):
    """Запоминаем, кто заблокировал бота или вернулся, чтобы рассылки не шли в пустоту."""
    if event.chat.type != "private":
        return
    status = event.new_chat_member.status
    await asyncio.to_thread(database.set_blocked, event.from_user.id, status in ("kicked", "left"))


# ----------------- ЖИЗНЕННЫЙ ЦИКЛ FASTAPI -----------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    global NFT_MT_PROTO_ACTIVE
    if bot:
        try:
            await bot.set_webhook(
                url=f"{BASE_URL}/webhook",
                drop_pending_updates=False,
                allowed_updates=["message", "callback_query", "pre_checkout_query", "my_chat_member"],
                secret_token=WEBHOOK_SECRET
            )
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Играть ⭐️",
                    web_app=WebAppInfo(url=WEBAPP_URL)
                )
            )
            await setup_bot_profile()
            logger.info("Telegram Webhook активен!")
        except Exception as e:
            logger.error(f"Ошибка вебхука: {e}")
    mtproto_client = None
    try:
        from nft_mtproto import start_nft_mtproto_listener
        mtproto_client = await start_nft_mtproto_listener(bot=bot)
        NFT_MT_PROTO_ACTIVE = mtproto_client is not None
    except Exception as e:
        NFT_MT_PROTO_ACTIVE = False
        logger.error(f"NFT MTProto listener не запущен: {e}")
    reminder_task = asyncio.create_task(reminder_loop()) if bot else None
    nft_task = asyncio.create_task(nft_expiry_loop())
    gram_task = asyncio.create_task(gram_poll_loop())
    try:
        for s in database.active_sessions("crash"):      # раунды живут в памяти: после перезапуска ставки возвращаем
            _crash_refund(s)
        recovered = database.recover_orphaned_staked_gifts()
        if recovered:
            logger.warning("Crash recovery: returned %s orphaned staked gifts", recovered)
    except Exception as e:
        logger.warning(f"Возврат ставок краша: {e}")
    crash_task = asyncio.create_task(crash_round_loop())
    yield
    gram_task.cancel()
    crash_task.cancel()
    if reminder_task:
        reminder_task.cancel()
    nft_task.cancel()
    if mtproto_client:
        await mtproto_client.disconnect()
    NFT_MT_PROTO_ACTIVE = False
    if bot:
        await bot.session.close()

app = FastAPI(title="Lucky Stars API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://lucky-stars-backend.onrender.com"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Telegram-Init-Data"],
)

@app.middleware("http")
async def maintenance_guard(request: Request, call_next):
    """При техперерыве блокируем все изменяющие API-запросы, кроме heartbeat и служебных методов."""
    path = request.url.path
    if request.method == "POST" and path.startswith("/api/") and path not in (
        "/api/ping", "/api/fair/client-seed", "/api/fair/rotate", "/api/cron/daily"
    ):
        # Администраторы могут проверять приложение во время техперерыва.
        tg_user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
        if tg_user and is_admin(int(tg_user.get("id", 0))):
            return await call_next(request)
        try:
            state = await asyncio.to_thread(database.get_maintenance_state)
        except Exception as e:
            logger.error(f"Не удалось прочитать состояние техперерыва: {e}")
            state = {"enabled": False}
        if state.get("enabled"):
            return JSONResponse(
                status_code=503,
                content={"maintenance": True, "detail": state.get("message") or "Технический перерыв"}
            )
    return await call_next(request)

@app.get("/", response_class=HTMLResponse)
def home():
    if os.path.exists("index.html"):
        return FileResponse("index.html", headers={"Cache-Control": "no-cache"})
    return HTMLResponse("<h2>Lucky Stars App is active!</h2>")

@app.get("/bg.jpg")
def serve_bg():
    if os.path.exists("bg.jpg"):
        return FileResponse("bg.jpg")
    raise HTTPException(status_code=404, detail="bg.jpg не найден")

@app.get("/api/nft-deposit/status")
def nft_deposit_status():
    return JSONResponse(
        {"enabled": bool(NFT_MT_PROTO_ACTIVE), "recipient": "@relayerluckystars"},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/webhook")
def webhook_check():
    return {"status": "active"}

@app.post("/webhook")
async def telegram_webhook(request: Request, x_telegram_bot_api_secret_token: str = Header(default="")):
    if not bot:
        return {"ok": False, "error": "Bot token not configured"}
    # Принимаем апдейты только от Telegram (он присылает секрет, заданный в set_webhook)
    if not WEBHOOK_SECRET or not hmac.compare_digest(x_telegram_bot_api_secret_token, WEBHOOK_SECRET):
        logger.warning("Отклонён запрос на /webhook без правильного секрета")
        raise HTTPException(status_code=403, detail="forbidden")
    try:
        update = types.Update.model_validate(await request.json(), context={"bot": bot})
        await dp.feed_update(bot, update)
    except Exception:
        logger.exception("Ошибка обработки обновления Telegram webhook")
        raise HTTPException(status_code=500, detail="update processing failed")
    return {"ok": True}


# ----------------- API: ПОЛУЧЕНИЕ ЮЗЕРА И СТАТУСА ЗАДАНИЙ -----------------

_PROFILE_SEEN = {}

def remember_profile(user_id: int, tg_user):
    """Сохраняет имя и фото игрока из подписанных данных Telegram (только при изменении)."""
    if not tg_user:
        return
    key = (tg_user.get("first_name") or "", tg_user.get("photo_url") or "")
    if _PROFILE_SEEN.get(user_id) == key:
        return
    try:
        database.upsert_profile(user_id, key[0], key[1])
        _PROFILE_SEEN[user_id] = key
    except Exception as e:
        logger.warning(f"Профиль {user_id}: {e}")

@app.get("/api/user/{user_id}")
async def get_user(user_id: int, username: str = "", x_telegram_init_data: str = Header(default="")):
    username = require_auth(user_id, x_telegram_init_data, username)
    try:
        user_data = database.get_or_create_user(user_id, username)
        tg_u = None
        try:
            tg_u = verify_init_data(x_telegram_init_data)
            if tg_u is not None:
                database.set_premium_flag(user_id, bool(tg_u.get("is_premium")))
                remember_profile(user_id, tg_u)
        except Exception as pe:
            logger.error(f"Ошибка записи Premium: {pe}")
        try:
            database.mark_app_opened(user_id)
            user_data["daily"] = database.get_daily_status(user_id, DAILY_REWARDS)
            candidate = await asyncio.to_thread(database.record_referral_activity, user_id)
            if candidate and bot:
                has_photo = False
                gift_count = 0
                profile_check_ok = False
                try:
                    photos_data = await tg_api("getUserProfilePhotos", {"user_id": user_id, "limit": 1})
                    if photos_data.get("ok"):
                        has_photo = int((photos_data.get("result") or {}).get("total_count") or 0) > 0
                        profile_check_ok = True
                except Exception as photo_error:
                    logger.warning(f"Проверка аватарки реферала {user_id}: {photo_error}")
                try:
                    gifts_data = await tg_api("getUserGifts", {"user_id": user_id, "limit": 1})
                    if gifts_data.get("ok"):
                        gift_count = int((gifts_data.get("result") or {}).get("total_count") or 0)
                        profile_check_ok = True
                except Exception as gift_error:
                    logger.warning(f"Проверка подарков реферала {user_id}: {gift_error}")
                is_premium = bool(tg_u.get("is_premium")) if tg_u and "is_premium" in tg_u else bool(user_data.get("is_premium"))
                # Premium сохраняем как справочную характеристику, но он не является критерием реферальной квалификации.
                if profile_check_ok:
                    await asyncio.to_thread(database.save_referral_profile_check, user_id, has_photo, gift_count, is_premium)
                    if has_photo or gift_count > 0:
                        approved = await asyncio.to_thread(database.review_referral, user_id, True)
                        if approved and approved.get("approved"):
                            try:
                                await bot.send_message(
                                    approved["referrer_id"],
                                    f"🎉 Ваш приглашённый друг прошёл проверку! Начислен +{database.REF_TICKETS} 🎟."
                                )
                            except Exception as notify_error:
                                logger.warning(f"Не удалось уведомить пригласившего {approved['referrer_id']}: {notify_error}")
                            logger.info(f"Реферал {user_id} подтверждён: avatar={has_photo}, gifts={gift_count}, premium={is_premium}")
        except Exception as de:
            logger.error(f"Ошибка daily/referral: {de}")
        
        _first = not user_data.get("has_deposited")
        user_data["stars_rate"] = STARS_DEPOSIT_RATE
        user_data["first_bonus"] = {
            "first": _first, "next": database.DEPOSIT_BONUS_PCT,
            "pct": database.FIRST_DEPOSIT_BONUS_PCT if _first else database.DEPOSIT_BONUS_PCT,
        }
        with database.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT task_id FROM completed_tasks WHERE user_id = %s", (user_id,))
                completed = [row["task_id"] for row in cur.fetchall()]
                user_data["completed_tasks"] = completed

        user_data["ref_approved_count"] = await asyncio.to_thread(database.count_approved_referrals, user_id)
        return user_data
    except Exception as e:
        logger.error(f"Ошибка /api/user: {e}")
        raise HTTPException(status_code=500, detail="Ошибка сервера, попробуйте позже")


@app.get("/api/maintenance")
async def maintenance_status_api(x_telegram_init_data: str = Header(default="")):
    state = await asyncio.to_thread(database.get_maintenance_state)
    tg_user = verify_init_data(x_telegram_init_data)
    admin = bool(tg_user and is_admin(int(tg_user.get("id", 0))))
    return {**state, "is_admin": admin}


@app.get("/api/referrals/{user_id}")
async def get_referrals_api(user_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    try:
        rows = await asyncio.to_thread(database.get_referral_details, user_id)
        return {"referrals": rows, "total": len(rows)}
    except Exception as e:
        logger.error(f"Ошибка списка рефералов {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Не удалось загрузить список рефералов")


# ----------------- API: ПРОВЕРКА ЗАДАНИЯ ПОДПИСКИ -----------------

class TaskVerifyRequest(BaseModel):
    user_id: int

@app.post("/api/tasks/verify-sub")
async def verify_sub_task(req: TaskVerifyRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    if not bot:
        raise HTTPException(status_code=500, detail="Бот не инициализирован")

    with database.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM completed_tasks WHERE user_id = %s AND task_id = 'sub_channel'", (req.user_id,))
            if cur.fetchone():
                return {"success": False, "error": "Награда за это задание уже получена!"}

    try:
        member = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=req.user_id)
        if member.status in ["member", "administrator", "creator"]:
            first_time = database.task_complete_tickets(req.user_id, "sub_channel", 1)
            if not first_time:
                return {"success": False, "error": "Награда за это задание уже получена!"}
            return {"success": True, "message": "Билет успешно начислен!"}
        else:
            return {"success": False, "error": "Вы еще не подписаны на канал!"}
    except Exception as e:
        logger.error(f"Ошибка проверки подписки: {e}")
        return {"success": False, "error": "Не удалось проверить подписку. Убедитесь, что подписаны на канал."}



# ----------------- API: ИГРЫ (мины, краш, кости, монетка) -----------------
# Весь расчёт на сервере. Выплаты только в ₽ баланса (виртуальные баллы), RTP игр = GAME_RTP.
# Демо-режим (demo=true): та же логика, но баланс в базе не трогается — клиент ведёт виртуальный баланс сам.
GAME_RTP = float(os.getenv("GAME_RTP", "0.95"))
GAME_MIN_BET = float(os.getenv("GAME_MIN_BET", "1"))
GAME_MAX_BET = float(os.getenv("GAME_MAX_BET", "5000"))
GAME_MAX_PAYOUT = float(os.getenv("GAME_MAX_PAYOUT", "50000"))
MINES_CELLS = 25
CRASH_K = 0.10            # рост множителя: m(t) = exp(K * t)
CRASH_MAX = 1000.0
_rng = secrets.SystemRandom()

def _bet(v: float) -> float:
    if not (GAME_MIN_BET <= v <= GAME_MAX_BET):
        raise HTTPException(status_code=400, detail=f"Ставка от {GAME_MIN_BET:g} до {GAME_MAX_BET:g} ₽")
    return round(float(v), 2)

def _fix(x: float) -> float:
    return math.floor(x * 100 + 1e-9) / 100

def _pay(bet: float, mult: float) -> float:
    return round(min(bet * mult, GAME_MAX_PAYOUT), 2)

def _own_session(user_id: int, session_id: int, game: str):
    s = database.game_get(session_id)
    if not s or s["user_id"] != user_id or s["game"] != game:
        raise HTTPException(status_code=404, detail="Игра не найдена")
    return s

def _instant(req_user, game, bet, payout, state, demo):
    if demo:
        return None
    bal = database.game_instant(req_user, game, bet, payout, state)
    if bal is None:
        raise HTTPException(status_code=400, detail="Недостаточно средств")
    return bal

class DiceRequest(BaseModel):
    user_id: int
    bet: float
    target: float
    mode: str
    demo: bool = False

@app.post("/api/games/dice")
async def game_dice(req: DiceRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    bet = _bet(req.bet)
    if req.mode not in ("over", "under"):
        raise HTTPException(status_code=400, detail="Неверный режим")
    target = round(req.target, 2)
    chance = target if req.mode == "under" else round(100 - target, 2)
    if not (2 <= chance <= 95):
        raise HTTPException(status_code=400, detail="Шанс должен быть от 2% до 95%")
    mult = round(GAME_RTP * 100 / chance, 4)
    stream, fmeta = fair_begin(req.user_id, "dice", req.demo)
    roll = int(next(stream) * 10000) / 100
    win = roll < target if req.mode == "under" else roll > target
    payout = _pay(bet, mult) if win else 0.0
    bal = _instant(req.user_id, "dice", bet, payout, {"roll": roll, "target": target, "mode": req.mode}, req.demo)
    fair_record(fmeta, req.user_id, "dice", {"target": target, "mode": req.mode}, {"roll": roll, "win": win})
    return {"roll": roll, "win": win, "mult": mult, "bet": bet, "payout": payout, "balance": bal}

class CoinRequest(BaseModel):
    user_id: int
    bet: float
    side: str
    demo: bool = False

@app.post("/api/games/coin")
async def game_coin(req: CoinRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    bet = _bet(req.bet)
    if req.side not in ("heads", "tails"):
        raise HTTPException(status_code=400, detail="Выберите сторону")
    stream, fmeta = fair_begin(req.user_id, "coin", req.demo)
    result = "heads" if next(stream) < 0.5 else "tails"
    mult = round(GAME_RTP * 2, 4)
    win = result == req.side
    payout = _pay(bet, mult) if win else 0.0
    bal = _instant(req.user_id, "coin", bet, payout, {"result": result, "side": req.side}, req.demo)
    fair_record(fmeta, req.user_id, "coin", {"side": req.side}, {"result": result, "win": win})
    return {"result": result, "win": win, "mult": mult, "bet": bet, "payout": payout, "balance": bal}

# ---- Мины ----
def mines_mult(mines: int, k: int) -> float:
    """Множитель после k безопасных открытий: RTP / вероятность дойти до k-го."""
    if k <= 0:
        return 1.0
    p = 1.0
    for i in range(k):
        p *= (MINES_CELLS - mines - i) / (MINES_CELLS - i)
    return round(min(GAME_RTP / p, 1000.0), 4)

def _mines_fair_done(st: dict, status: str):
    if st.get("fair_log"):
        try:
            database.fair_log_update(st["fair_log"], {"mines": sorted(st["mines"]), "opened": len(st["opened"]), "status": status})
        except Exception as e:
            logger.warning(f"fair_log mines: {e}")

class MinesStart(BaseModel):
    user_id: int
    bet: float
    mines: int
    demo: bool = False

def _mines_view(s, status="active", mines_pos=None, balance=None, payout=0.0, cell=None):
    st = s["state"]; k = len(st["opened"]); n = st["n"]
    out = {"session_id": s["id"], "status": status, "bet": s["bet"], "mines_count": n, "opened": st["opened"],
           "mult": mines_mult(n, k), "next_mult": mines_mult(n, k + 1) if k < MINES_CELLS - n else None,
           "payout_now": _pay(s["bet"], mines_mult(n, k)), "payout": payout, "balance": balance}
    if mines_pos is not None:
        out["mines"] = mines_pos
    if cell is not None:
        out["cell"] = cell
    return out

@app.post("/api/games/mines/start")
async def mines_start(req: MinesStart, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    bet = _bet(req.bet)
    if not (1 <= req.mines <= 24):
        raise HTTPException(status_code=400, detail="Мин от 1 до 24")
    stream, fmeta = fair_begin(req.user_id, "mines", req.demo)
    state = {"mines": fair_shuffle(stream, MINES_CELLS)[:req.mines], "opened": [], "n": req.mines}
    state["fair_log"] = fair_record(fmeta, req.user_id, "mines", {"mines": req.mines}, None)
    sid, bal = database.game_start(req.user_id, "mines", bet, state, req.demo)
    if sid == "exists":
        raise HTTPException(status_code=409, detail="У вас есть незавершённая игра в «Мины»")
    if sid == "funds":
        raise HTTPException(status_code=400, detail="Недостаточно средств")
    return _mines_view({"id": sid, "bet": bet, "state": state}, balance=bal)

class MinesOpen(BaseModel):
    user_id: int
    session_id: int
    cell: int

@app.post("/api/games/mines/open")
async def mines_open(req: MinesOpen, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    s = _own_session(req.user_id, req.session_id, "mines")
    if s["status"] != "active":
        raise HTTPException(status_code=400, detail="Игра уже завершена")
    st = s["state"]
    if not (0 <= req.cell < MINES_CELLS) or req.cell in st["opened"]:
        raise HTTPException(status_code=400, detail="Эта клетка уже открыта")
    if req.cell in st["mines"]:
        done, bal = database.game_finish(s["id"], "lost", 0.0, st)
        _mines_fair_done(st, "lost")
        return _mines_view(s, "lost", st["mines"], bal, 0.0, req.cell)
    st["opened"].append(req.cell)
    k, n = len(st["opened"]), st["n"]
    payout = _pay(s["bet"], mines_mult(n, k))
    if k >= MINES_CELLS - n or s["bet"] * mines_mult(n, k) >= GAME_MAX_PAYOUT:
        done, bal = database.game_finish(s["id"], "won", payout, st)
        _mines_fair_done(st, "won")
        return _mines_view({**s, "state": st}, "won", st["mines"], bal, payout if done else 0.0, req.cell)
    database.game_update(s["id"], st)
    return _mines_view({**s, "state": st}, cell=req.cell)

class SessionRef(BaseModel):
    user_id: int
    session_id: int

@app.post("/api/games/mines/cashout")
async def mines_cashout(req: SessionRef, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    s = _own_session(req.user_id, req.session_id, "mines")
    st = s["state"]
    if s["status"] != "active" or not st["opened"]:
        raise HTTPException(status_code=400, detail="Сначала откройте хотя бы одну клетку")
    payout = _pay(s["bet"], mines_mult(st["n"], len(st["opened"])))
    done, bal = database.game_finish(s["id"], "won", payout, st)
    if not done:
        raise HTTPException(status_code=400, detail="Игра уже завершена")
    _mines_fair_done(st, "won")
    return _mines_view(s, "won", st["mines"], bal, payout)

@app.get("/api/games/mines/active/{user_id}")
async def mines_active(user_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    s = database.game_active(user_id, "mines")
    return {"active": True, **_mines_view(s)} if s else {"active": False}

# ---- Краш: общие раунды для всех игроков ----
# Цикл: 10 секунд приём ставок -> ракета летит (множитель растёт) -> крах -> короткая пауза -> новый раунд.
# Игрок может забрать выигрыш в любой момент полёта, ракета при этом летит дальше до краха.
CRASH_MIN_BET = float(os.getenv("CRASH_MIN_BET", "20"))
CRASH_GIFT_MIN_STARS = int(os.getenv("CRASH_GIFT_MIN_STARS", "50"))
CRASH_WAIT = 10.0
CRASH_PAUSE = 4.0
CR = {"id": 0, "phase": "waiting", "until": time.time() + CRASH_WAIT, "t0": 0.0, "crash": 1.0, "bets": {}, "history": [], "seed": "", "hash": ""}

def crash_from_seed(seed: str) -> float:
    """Точка краха однозначно считается из сида раунда: HMAC-SHA256(сид; "crash"), первые 6 байт."""
    r = int.from_bytes(hmac.new(seed.encode(), b"crash", hashlib.sha256).digest()[:6], "big") / 2 ** 48
    return max(1.0, min(_fix(GAME_RTP / (1 - r)), CRASH_MAX))

def crash_point() -> float:
    return crash_from_seed(secrets.token_hex(32))

def _display(prof: dict) -> str:
    return ((prof.get("username") or prof.get("first_name") or "Игрок").strip().lstrip("@")) or "Игрок"

def _mask(username: str) -> str:
    return "@" + username[:3] + "***" if username else "Игрок***"

def _crash_refund(s):
    """Возвращает ставку и подарок одной транзакцией после сбоя или перезапуска."""
    st = s["state"]
    database.game_finish(s["id"], "refunded", 0.0 if st.get("kind") == "gift" else s["bet"], st)

def _crash_win(b, mult):
    payout = _pay(b["amount"], mult)
    state = {"round": CR["id"], "mult": mult}
    if b.get("gift_id") and not b["demo"]:
        state["gift_id"] = b["gift_id"]
    done, bal = database.game_finish(b["sid"], "won", payout, state)
    if done:
        b.update(status="won", mult=mult, payout=payout, balance=bal)
    return done

def _crash_settle_autos(el: float):
    for b in list(CR["bets"].values()):
        if b["status"] == "active" and b["auto"] and b["auto"] < CR["crash"] and el >= math.log(b["auto"]) / CRASH_K:
            _crash_win(b, b["auto"])

def _crash_settle_end():
    for b in list(CR["bets"].values()):
        if b["status"] == "active":
            state = {"round": CR["id"], "crash": CR["crash"]}
            if b.get("gift_id") and not b["demo"]:
                state["gift_id"] = b["gift_id"]
            done, _ = database.game_finish(b["sid"], "lost", 0.0, state)
            if done:
                b.update(status="lost", mult=None, payout=0.0)

async def _crash_play_round():
    seed = secrets.token_hex(32)
    CR.update(id=CR["id"] + 1, phase="waiting", until=time.time() + CRASH_WAIT, t0=0.0, crash=crash_from_seed(seed), bets={}, seed=seed, hash=hashlib.sha256(seed.encode()).hexdigest())
    await asyncio.sleep(CRASH_WAIT)
    CR.update(phase="running", t0=time.time())
    t_crash = math.log(CR["crash"]) / CRASH_K
    while True:
        el = time.time() - CR["t0"]
        _crash_settle_autos(el)
        if el >= t_crash:
            break
        await asyncio.sleep(min(0.15, max(0.01, t_crash - el)))
    CR["phase"] = "crashed"
    _crash_settle_end()
    CR["history"].insert(0, {"round": CR["id"], "crash": CR["crash"], "seed": CR["seed"], "hash": CR["hash"]})
    del CR["history"][14:]
    await asyncio.sleep(CRASH_PAUSE)

async def crash_round_loop():
    while True:
        try:
            await _crash_play_round()
        except Exception as e:
            logger.error(f"Краш: ошибка раунда: {e}")
            await asyncio.sleep(2)

def _crash_mine(user_id: int):
    b = CR["bets"].get(user_id)
    if not b:
        return None
    return {"amount": b["amount"], "kind": b["kind"], "status": b["status"], "mult": b["mult"], "payout": b["payout"], "auto": b["auto"], "gift": b.get("gift")}

class CrashBet(BaseModel):
    user_id: int
    bet: float = 0
    gift_id: int = 0
    auto: float = 0
    demo: bool = False

@app.post("/api/games/crash/bet")
async def crash_bet(req: CrashBet, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    if CR["phase"] != "waiting" or CR["until"] - time.time() < 0.4:
        raise HTTPException(status_code=400, detail="Приём ставок закрыт, дождитесь следующего раунда")
    if req.user_id in CR["bets"]:
        raise HTTPException(status_code=400, detail="Ставка в этом раунде уже сделана")
    stale = database.game_active(req.user_id, "crash")
    if stale and not req.demo:
        _crash_refund(stale)
    auto = round(req.auto, 2) if req.auto and req.auto >= 1.01 else None
    state = {"round": CR["id"], "auto": auto, "kind": "balance"}
    gift_info = None
    if req.gift_id and not req.demo:
        g = database.get_user_gift(req.gift_id, req.user_id)
        if not g or g["status"] != "owned" or g["image"] or g["seconds_left"] is not None:
            raise HTTPException(status_code=400, detail="Этот подарок нельзя поставить")
        if g["value"] / STAR_PRICE_RUB < CRASH_GIFT_MIN_STARS - 0.01:
            raise HTTPException(status_code=400, detail=f"Подарок должен стоить от {CRASH_GIFT_MIN_STARS} ⭐")
        amount = round(g["value"] * (PAID_GIFT_SELL_RATE if g["source"] == "paid" else GIFT_SELL_RATE), 2)
        state.update(kind="gift", gift_id=req.gift_id)
        gift_info = {"name": g["name"], "icon": g["icon"]}
        sid, bal = database.game_start_with_gift(req.user_id, "crash", req.gift_id, amount, state)
        if sid == "exists":
            raise HTTPException(status_code=409, detail="У вас уже есть активная ставка")
        if sid == "gift":
            raise HTTPException(status_code=400, detail="Подарок уже недоступен")
    else:
        amount = _bet(req.bet)
        if amount < CRASH_MIN_BET:
            raise HTTPException(status_code=400, detail=f"Минимальная ставка в «Краш» — {CRASH_MIN_BET:g} ₽")
        sid, bal = database.game_start(req.user_id, "crash", amount, state, req.demo)
        if sid == "exists":
            raise HTTPException(status_code=409, detail="Ставка уже сделана")
        if sid == "funds":
            raise HTTPException(status_code=400, detail="Недостаточно средств")
    prof = database.get_profile(req.user_id)
    CR["bets"][req.user_id] = {"user_id": req.user_id, "name": _display(prof), "photo": prof.get("photo_url"), "amount": amount, "kind": state["kind"],
                               "gift": gift_info, "gift_id": state.get("gift_id"), "auto": auto, "sid": sid, "demo": req.demo,
                               "status": "active", "mult": None, "payout": 0.0}
    return {"ok": True, "amount": amount, "kind": state["kind"], "balance": bal}

class UserRef(BaseModel):
    user_id: int

@app.post("/api/games/crash/cashout")
async def crash_cashout(req: UserRef, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    b = CR["bets"].get(req.user_id)
    if not b or b["status"] != "active":
        raise HTTPException(status_code=400, detail="Нет активной ставки")
    if CR["phase"] != "running":
        raise HTTPException(status_code=400, detail="Раунд не идёт")
    el = time.time() - CR["t0"]
    m = _fix(math.exp(CRASH_K * el))
    if m >= CR["crash"] or el >= math.log(CR["crash"]) / CRASH_K:
        raise HTTPException(status_code=400, detail="Ракета уже упала")
    if not _crash_win(b, m):
        raise HTTPException(status_code=400, detail="Ставка уже закрыта")
    return {"status": "won", "mult": m, "payout": b["payout"], "balance": b.get("balance")}

@app.get("/api/games/crash/state/{user_id}")
async def crash_state(user_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    now = time.time()
    shown = sorted((b for b in CR["bets"].values() if not b["demo"]), key=lambda b: -b["amount"])
    out = {"round": CR["id"], "phase": CR["phase"], "now": now, "until": CR["until"], "t0": CR["t0"], "k": CRASH_K,
           "history": CR["history"], "hash": CR["hash"], "crash": CR["crash"] if CR["phase"] == "crashed" else None,
           "bets": [{"uid": b["user_id"], "name": b["name"], "photo": b.get("photo"), "amount": b["amount"], "kind": b["kind"], "gift": b["gift"], "status": b["status"], "mult": b["mult"]} for b in shown[:40]],
           "bets_total": len(shown), "pool": round(sum(b["amount"] for b in shown), 2), "mine": _crash_mine(user_id),
           "min_bet": CRASH_MIN_BET, "gift_min_stars": CRASH_GIFT_MIN_STARS}
    return out


# ----------------- API: ПРОФИЛЬ ИГРОКА -----------------
GAME_LABELS = {"mines": "Мины", "crash": "Краш", "dice": "Кости", "coin": "Монетка"}

@app.get("/api/player/{target_id}")
async def player_profile(target_id: int, x_telegram_init_data: str = Header(default="")):
    if not ALLOW_UNSIGNED and verify_init_data(x_telegram_init_data) is None:
        raise HTTPException(status_code=401, detail="Сессия недействительна")
    raw = database.get_player_stats(target_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Игрок не найден")
    u, lucky, cases, sessions = raw["user"], raw["lucky"], raw["cases"], raw["sessions"]
    total = {"Lucky Buy": float(lucky["total"]), "Кейсы": float(cases["total"])}
    c30 = float(lucky["c30"]) + float(cases["c30"])
    games = int(lucky["n"]) + int(cases["n"]); wins = int(lucky["w"]) + int(cases["w"])
    best = [(float(lucky["best"] or 0) * STAR_PRICE_RUB, "Lucky Buy"), (float(cases["best_value"]), cases["best_title"] or "Кейс")]
    for s in sessions:
        label = GAME_LABELS.get(s["game"], s["game"])
        total[label] = total.get(label, 0.0) + float(s["total"]); c30 += float(s["c30"])
        games += int(s["n"]); wins += int(s["w"]); best.append((float(s["best"]), label))
    top_amount, top_title = max(best, key=lambda x: x[0])
    spent = sum(total.values())
    fav = max(total.items(), key=lambda x: x[1]) if spent > 0 else None
    return {"uid": target_id, "name": _display(u), "photo": u.get("photo_url"), "since": u["created_at"].isoformat() if u.get("created_at") else None,
            "best": {"amount": round(top_amount, 2), "title": top_title} if top_amount > 0 else None,
            "turnover30": round(c30, 2), "favorite": {"game": fav[0], "pct": round(fav[1] * 100 / spent)} if fav else None,
            "games": games, "wins": wins}


# ----------------- API: КАРТИНКИ ДЛЯ «ПОХВАСТАТЬСЯ» -----------------
SHARES = {}
SHARE_TTL = 6 * 3600
SHARE_MAX = 300

class ShareUpload(BaseModel):
    user_id: int
    image: str

@app.post("/api/share/upload")
async def share_upload(req: ShareUpload, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    try:
        raw = base64.b64decode(req.image.split(",")[-1])
    except Exception:
        raise HTTPException(status_code=400, detail="Неверная картинка")
    if len(raw) > 900_000 or raw[:3] != b"\xff\xd8\xff":
        raise HTTPException(status_code=400, detail="Нужен JPEG до 900 КБ")
    now = time.time()
    for k in [k for k, (_, t) in SHARES.items() if now - t > SHARE_TTL]:
        SHARES.pop(k, None)
    while len(SHARES) >= SHARE_MAX:
        SHARES.pop(min(SHARES, key=lambda k: SHARES[k][1]), None)
    sid = secrets.token_urlsafe(10)
    SHARES[sid] = (raw, now)
    return {"id": sid, "url": f"{BASE_URL}/share/{sid}.jpg"}

@app.get("/share/{sid}.jpg")
async def share_image(sid: str):
    item = SHARES.get(sid)
    if not item:
        raise HTTPException(status_code=404, detail="Не найдено")
    return Response(item[0], media_type="image/jpeg", headers={"Cache-Control": "public, max-age=21600"})

class SharePrepare(BaseModel):
    user_id: int
    share_id: str
    caption: str
    button_url: str = ""

@app.post("/api/share/prepare")
async def share_prepare(req: SharePrepare, x_telegram_init_data: str = Header(default="")):
    """Готовит сообщение с картинкой для tg.shareMessage: игрок выбирает чат и отправляет от своего имени."""
    require_auth(req.user_id, x_telegram_init_data)
    if req.share_id not in SHARES:
        raise HTTPException(status_code=400, detail="Картинка устарела, попробуйте ещё раз")
    url = f"{BASE_URL}/share/{req.share_id}.jpg"
    result = {"type": "photo", "id": req.share_id[:60], "photo_url": url, "thumbnail_url": url, "photo_width": 1080, "photo_height": 1080,
              "caption": req.caption[:900]}
    if req.button_url.startswith("https://t.me/"):
        result["reply_markup"] = {"inline_keyboard": [[{"text": "🎰 Играть", "url": req.button_url}]]}
    data = await tg_api("savePreparedInlineMessage", {"user_id": req.user_id, "result": result, "allow_user_chats": True,
                                                       "allow_bot_chats": False, "allow_group_chats": True, "allow_channel_chats": True})
    if not data.get("ok"):
        logger.warning(f"savePreparedInlineMessage: {data}")
        raise HTTPException(status_code=502, detail="Telegram не принял сообщение")
    return {"prepared_id": data["result"]["id"]}


# ----------------- API: ЧЕСТНАЯ ИГРА -----------------
_SEED_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")

@app.get("/api/fair/{user_id}")
async def fair_info(user_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    hist = []
    for r in database.fair_history(user_id, 30):
        hist.append({"id": r["id"], "game": r["game"], "hash": r["seed_hash"], "client_seed": r["client_seed"], "nonce": r["nonce"], "params": r["params"],
                     "result": r["result"], "at": r["created_at"].isoformat(), "server_seed": r["revealed_seed"]})
    return {"seeds": database.fair_state(user_id), "revealed": database.fair_revealed_list(user_id), "history": hist,
            "crash": {"round": CR["id"], "hash": CR["hash"], "recent": CR["history"][:10]}}

class FairClient(BaseModel):
    user_id: int
    game: str
    client_seed: str

@app.post("/api/fair/client-seed")
async def fair_client_seed(req: FairClient, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    if req.game not in database.FAIR_GAMES:
        raise HTTPException(status_code=400, detail="Неизвестная игра")
    if not _SEED_RE.match(req.client_seed):
        raise HTTPException(status_code=400, detail="Сид клиента: 1–32 символа (латиница, цифры, - и _)")
    database.fair_set_client(req.user_id, req.game, req.client_seed)
    return {"ok": True}

class FairRotate(BaseModel):
    user_id: int
    game: str

@app.post("/api/fair/rotate")
async def fair_rotate_api(req: FairRotate, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    if req.game not in database.FAIR_GAMES:
        raise HTTPException(status_code=400, detail="Неизвестная игра")
    if req.game == "mines" and database.game_active(req.user_id, "mines"):
        raise HTTPException(status_code=400, detail="Сначала завершите текущую игру в «Мины»: иначе сид раскрыл бы положение мин")
    return database.fair_rotate(req.user_id, req.game)


# ----------------- API: ОНЛАЙН -----------------
ONLINE = {}
ONLINE_TTL = 75

class PingReq(BaseModel):
    user_id: int

@app.post("/api/ping")
async def ping(req: PingReq, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    remember_profile(req.user_id, verify_init_data(x_telegram_init_data))
    now = time.time()
    ONLINE[req.user_id] = now
    if len(ONLINE) > 5000:
        for u in [u for u, t in ONLINE.items() if now - t > ONLINE_TTL]:
            ONLINE.pop(u, None)
    return {"online": sum(1 for t in ONLINE.values() if now - t <= ONLINE_TTL)}


# ----------------- API: ЗАДАНИЯ -----------------
TASKS_MIN_DEPOSIT = float(os.getenv("TASKS_MIN_DEPOSIT", "100"))
TASK_REWARD_RUB = float(os.getenv("TASK_REWARD_RUB", "10"))
TASK_VISIT_SECONDS = 20
TASKS = [
    {"id": "sub_channel", "title": "Подписаться на канал", "icon": "📢", "url": "https://t.me/RollVS", "kind": "check", "chat": REQUIRED_CHANNEL},
    {"id": "sub_chat", "title": "Вступить в чат", "icon": "💬", "url": "https://t.me/RollVSchat", "kind": "check", "chat": "@RollVSchat"},
    {"id": "join_bot", "title": "Запустить бота", "icon": "🤖", "url": os.getenv("TASK_BOT_URL", "https://t.me/StFlow_bot?start=_tgr_4CwjyisxNDky"), "kind": "visit"},
]

def _tasks_unlocked(user_id: int) -> bool:
    """Задания засчитываются, если за последние 7 дней пополнено не меньше TASKS_MIN_DEPOSIT ₽."""
    return database.get_week_deposits(user_id) >= TASKS_MIN_DEPOSIT

@app.get("/api/tasks/{user_id}")
async def get_tasks(user_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    done = database.completed_task_ids(user_id)
    total = database.get_week_deposits(user_id)
    return {"unlocked": _tasks_unlocked(user_id), "need": TASKS_MIN_DEPOSIT, "deposited": total, "reward": TASK_REWARD_RUB,
            "tasks": [{"id": t["id"], "title": t["title"], "icon": t["icon"], "url": t["url"], "kind": t["kind"], "done": t["id"] in done} for t in TASKS]}

class TaskRef(BaseModel):
    user_id: int
    task_id: str

def _task(task_id: str):
    for t in TASKS:
        if t["id"] == task_id:
            return t
    raise HTTPException(status_code=404, detail="Задание не найдено")

@app.post("/api/tasks/start")
async def task_start_api(req: TaskRef, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    t = _task(req.task_id)
    if t["kind"] == "visit":
        database.task_start(req.user_id, t["id"])
    return {"ok": True}

@app.post("/api/tasks/claim")
async def task_claim(req: TaskRef, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    t = _task(req.task_id)
    if not _tasks_unlocked(req.user_id):
        raise HTTPException(status_code=403, detail=f"Нужно пополнение от {TASKS_MIN_DEPOSIT:g} ₽ за последние 7 дней")
    if t["id"] in database.completed_task_ids(req.user_id):
        raise HTTPException(status_code=400, detail="Награда уже получена")
    if t["kind"] == "check":
        if not bot:
            raise HTTPException(status_code=500, detail="Бот не инициализирован")
        try:
            member = await bot.get_chat_member(chat_id=t["chat"], user_id=req.user_id)
            # restricted + is_member — участник чата с ограничениями (например, без права писать до капчи)
            ok = member.status in ("member", "administrator", "creator") or (member.status == "restricted" and getattr(member, "is_member", False))
            logger.info(f"Задание {t['id']}: пользователь {req.user_id} статус {member.status}")
        except Exception as e:
            logger.error(f"Проверка задания {t['id']}: {e}")
            raise HTTPException(status_code=400, detail="Не удалось проверить. Бот должен быть администратором канала/чата.")
        if not ok and req.user_id in ADMIN_IDS:
            ok = True   # владелец чата пишет анонимно от имени группы — его членство через API может не определиться
        if not ok:
            raise HTTPException(status_code=400, detail="Вы ещё не выполнили задание")
    else:
        ago = database.task_started_ago(req.user_id, t["id"])
        if ago is None or ago < TASK_VISIT_SECONDS:
            left = TASK_VISIT_SECONDS if ago is None else int(TASK_VISIT_SECONDS - ago) + 1
            raise HTTPException(status_code=400, detail=("Сначала откройте ссылку. " if ago is None else "") + f"Подождите ещё {left} сек.")
    bal = database.task_complete(req.user_id, t["id"], TASK_REWARD_RUB)
    if bal is None:
        raise HTTPException(status_code=400, detail="Награда уже получена")
    return {"success": True, "reward": TASK_REWARD_RUB, "balance": bal}


# ----------------- LIVE-ЛЕНТА -----------------

@app.get("/api/live-feed")
def get_live_feed_endpoint():
    try:
        return database.get_live_feed()
    except Exception:
        return []


# ----------------- API: СОЗДАНИЕ СЧЕТОВ -----------------

STARS_INVOICE_MAX = int(os.getenv("STARS_INVOICE_MAX", "0"))   # 0 = без нашего ограничения (лимит самого Telegram может действовать)

class InvoiceRequest(BaseModel):
    user_id: int
    stars: int

@app.post("/api/deposit/stars-invoice")
async def create_stars_invoice(req: InvoiceRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    if not bot:
        raise HTTPException(status_code=500, detail="Бот не инициализирован")
    if req.stars < 10:
        raise HTTPException(status_code=400, detail="Минимум 10 звезд")
    if req.stars > 999999:
        raise HTTPException(status_code=400, detail="Максимум 999999 звезд за один инвойс")
    if STARS_INVOICE_MAX and req.stars > STARS_INVOICE_MAX:
        raise HTTPException(status_code=400, detail=f"Максимум {STARS_INVOICE_MAX} звезд за раз")

    try:
        title = f"Пополнение на {req.stars} ⭐"
        description = f"Зачисление средств на игровой баланс Lucky Stars"
        payload = f"stars_{req.stars}"
        currency = "XTR"
        prices = [LabeledPrice(label="Telegram Stars", amount=req.stars)]

        invoice_link = await bot.create_invoice_link(
            title=title, description=description, payload=payload, currency=currency, prices=prices
        )
        return {"invoice_link": invoice_link}
    except Exception as e:
        logger.error(f"Ошибка создания инвойса Stars: {e}")
        raise HTTPException(status_code=500, detail="Ошибка инвойса")



# ----------------- API: ПОПОЛНЕНИЕ GRAM (TON Connect) -----------------
# Игрок платит Gram (бывший Toncoin) на наш кошелёк из своего (Tonkeeper, Telegram Wallet и др.) через TON Connect.
# Сервер создаёт «намерение» с курсом, уникальным комментарием и уникальным хвостом суммы, затем ищет входящую
# транзакцию в сети (toncenter) и зачисляет рубли. Одна транзакция = одно зачисление.
GRAM_WALLET_ADDRESS = os.getenv("GRAM_WALLET_ADDRESS", "UQAHfid_YdFqo4rXdyNZvwblY_Jp9RwKOjlv0A5Jx88UQ_KN")
TONCENTER_URL = os.getenv("TONCENTER_URL", "https://toncenter.com/api/v2")
TONCENTER_API_KEY = os.getenv("TONCENTER_API_KEY", "")
GRAM_MIN = float(os.getenv("GRAM_MIN", "0.5"))                  # минимальное пополнение, GRAM
GRAM_MARGIN = float(os.getenv("GRAM_MARGIN", "0.03"))           # скидка к рыночному курсу (волатильность, комиссии)
GRAM_INTENT_TTL_MIN = int(os.getenv("GRAM_INTENT_TTL_MIN", "30"))
GRAM_RATE_STALE_SEC = 900                                       # старый курс (до 15 минут) допустим, если API недоступны
_GRAM_RATE = {"v": 0.0, "t": 0.0}
_GRAM_CHECK = {"t": 0.0}
_GRAM_WAKE = asyncio.Event()

_USD_RUB = {"v": 0.0, "t": 0.0}

async def _get_json(c, url, **params):
    r = await c.get(url, params=params)
    r.raise_for_status()
    return r.json()

async def _usd_rub(c, diag: dict) -> float:
    """Курс доллара в рублях (ЦБ РФ, запасной — open.er-api), кэш 1 час."""
    now = time.time()
    if _USD_RUB["v"] and now - _USD_RUB["t"] < 3600:
        return _USD_RUB["v"]
    for name, url, pick in (
        ("usdrub:cbr", "https://www.cbr-xml-daily.ru/daily_json.js", lambda j: j["Valute"]["USD"]["Value"]),
        ("usdrub:er-api", "https://open.er-api.com/v6/latest/USD", lambda j: j["rates"]["RUB"]),
    ):
        try:
            v = float(pick(await _get_json(c, url)))
            if 30 < v < 300:
                _USD_RUB.update(v=v, t=now)
                diag[name] = f"ok {v:.2f}"
                return v
        except Exception as e:
            diag[name] = f"{type(e).__name__}: {str(e)[:90]}"
    return _USD_RUB["v"]

# С 15.06.2026 Toncoin переименован в Gram: тикер GRAM (пары GRAM/USDT), на CoinGecko id = "gram".
_GRAM_USDT_SOURCES = (
    ("okx", "https://www.okx.com/api/v5/market/ticker", {"instId": "GRAM-USDT"}, lambda j: j["data"][0]["last"]),
    ("gate", "https://api.gateio.ws/api/v4/spot/tickers", {"currency_pair": "GRAM_USDT"}, lambda j: j[0]["last"]),
    ("mexc", "https://api.mexc.com/api/v3/ticker/price", {"symbol": "GRAMUSDT"}, lambda j: j["price"]),
    ("binance", "https://api.binance.com/api/v3/ticker/price", {"symbol": "GRAMUSDT"}, lambda j: j["price"]),
    ("bybit", "https://api.bybit.com/v5/market/tickers", {"category": "spot", "symbol": "GRAMUSDT"}, lambda j: j["result"]["list"][0]["lastPrice"]),
    ("kucoin", "https://api.kucoin.com/api/v1/market/orderbook/level1", {"symbol": "GRAM-USDT"}, lambda j: j["data"]["price"]),
)

async def collect_gram_rate(diag: dict, probe_all: bool = False) -> float:
    """Курс 1 GRAM в рублях. Источники по очереди: CoinGecko (сразу в ₽), затем биржи GRAM/USDT × курс USD/RUB."""
    result = 0.0
    async with httpx.AsyncClient(timeout=8, headers={"User-Agent": "Mozilla/5.0"}) as c:
        for coin in ("gram", "the-open-network"):
            try:
                j = await _get_json(c, "https://api.coingecko.com/api/v3/simple/price", ids=coin, vs_currencies="rub")
                rate = float(j[coin]["rub"])
                diag[f"coingecko:{coin}"] = f"ok {rate:.2f}"
                if 10 <= rate <= 5000 and not result:
                    result = rate
                    if not probe_all:
                        return result
            except Exception as e:
                diag[f"coingecko:{coin}"] = f"{type(e).__name__}: {str(e)[:90]}"
        usd = await _usd_rub(c, diag)
        if usd:
            for name, url, params, pick in _GRAM_USDT_SOURCES:
                try:
                    rate = float(pick(await _get_json(c, url, **params))) * usd
                    diag[name] = f"ok {rate:.2f}"
                    if 10 <= rate <= 5000 and not result:
                        result = rate
                        if not probe_all:
                            return result
                except Exception as e:
                    diag[name] = f"{type(e).__name__}: {str(e)[:90]}"
    return result

async def get_gram_rate() -> float:
    """Рыночный курс 1 GRAM в рублях (кэш 60 с)."""
    now = time.time()
    if _GRAM_RATE["v"] and now - _GRAM_RATE["t"] < 60:
        return _GRAM_RATE["v"]
    diag = {}
    rate = await collect_gram_rate(diag)
    if rate:
        _GRAM_RATE.update(v=rate, t=now)
        return rate
    logger.warning(f"Курс GRAM недоступен: {diag}")
    if _GRAM_RATE["v"] and now - _GRAM_RATE["t"] < GRAM_RATE_STALE_SEC:
        return _GRAM_RATE["v"]
    raise HTTPException(status_code=503, detail="Курс GRAM временно недоступен, попробуйте позже")

@app.get("/api/gram/rate/debug")
async def gram_rate_debug(x_telegram_init_data: str = Header(default="")):
    """Административная диагностика источников курса."""
    tg_user = verify_init_data(x_telegram_init_data)
    if not tg_user or not is_admin(int(tg_user.get("id", 0))):
        raise HTTPException(status_code=403, detail="forbidden")
    diag = {}
    rate = await collect_gram_rate(diag, probe_all=True)
    return {"rate_rub": round(rate, 2), "sources": diag, "cached": round(_GRAM_RATE["v"], 2)}

def ton_text_comment_boc(text: str) -> str:
    """Комментарий к переводу в виде BOC (ячейка: 32 нулевых бита + UTF-8) в base64 — формат payload для TON Connect."""
    data = b"\x00\x00\x00\x00" + text.encode("utf-8")
    cell = bytes([0, len(data) * 2]) + data
    boc = bytes.fromhex("b5ee9c72") + bytes([0x01, 0x01, 0x01, 0x01, 0x00, len(cell), 0x00]) + cell
    return base64.b64encode(boc).decode()

def _icon_png() -> bytes:
    w = h = 128
    rows = b"".join(b"\x00" + bytes([245, 196 - y // 4, 67, 255]) * w for y in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))

@app.get("/tonconnect-manifest.json")
async def tonconnect_manifest():
    return JSONResponse({"url": BASE_URL, "name": "Lucky Stars", "iconUrl": f"{BASE_URL}/tonconnect-icon.png"},
                        headers={"Access-Control-Allow-Origin": "*"})

@app.get("/tonconnect-icon.png")
async def tonconnect_icon():
    return Response(_icon_png(), media_type="image/png", headers={"Access-Control-Allow-Origin": "*"})

@app.get("/api/gram/rate")
async def gram_rate_api():
    rate = await get_gram_rate()
    return {"rate_rub": round(rate * (1 - GRAM_MARGIN), 2), "market_rub": round(rate, 2), "min": GRAM_MIN}

class GramIntentRequest(BaseModel):
    user_id: int
    gram: float

@app.post("/api/deposit/gram-intent")
async def create_gram_intent(req: GramIntentRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    if not (GRAM_MIN <= req.gram <= 1_000_000):
        raise HTTPException(status_code=400, detail=f"Минимум {GRAM_MIN:g} GRAM")
    database.get_or_create_user(req.user_id)
    rate = await get_gram_rate() * (1 - GRAM_MARGIN)
    row = database.gram_create_intent(req.user_id, int(round(req.gram * 1e9)), rate, GRAM_INTENT_TTL_MIN)
    # Будим фоновую проверку сразу после создания намерения платежа.
    _GRAM_WAKE.set()
    return {
        "id": row["id"], "address": GRAM_WALLET_ADDRESS, "amount_nano": str(row["amount_nano"]),
        "payload": ton_text_comment_boc(row["comment"]), "rub": round(row["amount_nano"] / 1e9 * rate, 2),
        "valid_until": int(time.time()) + GRAM_INTENT_TTL_MIN * 60,
    }

async def fetch_ton_incoming(limit: int = 40):
    headers = {"X-API-Key": TONCENTER_API_KEY} if TONCENTER_API_KEY else {}
    async with httpx.AsyncClient(timeout=12) as c:
        r = await c.get(f"{TONCENTER_URL}/getTransactions", params={"address": GRAM_WALLET_ADDRESS, "limit": limit}, headers=headers)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"toncenter: {str(data)[:200]}")
    out = []
    for tx in data.get("result", []):
        im = tx.get("in_msg") or {}
        value = int(im.get("value") or 0)
        if not im.get("source") or value <= 0:
            continue   # исходящие и служебные
        text = (im.get("message") or "").strip()
        md = im.get("msg_data") or {}
        if not text and md.get("@type") == "msg.dataText":
            try:
                text = base64.b64decode(md.get("text", "")).decode("utf-8", "ignore").strip()
            except Exception:
                text = ""
        out.append({"hash": tx["transaction_id"]["hash"], "value": value, "comment": text})
    return out

async def process_gram_incoming():
    _GRAM_CHECK["t"] = time.time()
    pend = database.gram_pending()
    if not pend:
        return False
    by_comment = {p["comment"]: p for p in pend}
    for tx in reversed(await fetch_ton_incoming()):
        # Сумма не является идентификатором: платёж принимается только с уникальным комментарием.
        p = by_comment.get(tx["comment"])
        if not p:
            continue
        if int(tx["value"]) != int(p["amount_nano"]):
            logger.warning("Gram payment amount mismatch for intent %s; transaction ignored", p["id"])
            continue
        rate = float(p["rate_rub"])
        if p["expired"]:   # платёж пришёл после окна: берём меньший из зафиксированного и текущего курса
            try:
                rate = min(rate, await get_gram_rate() * (1 - GRAM_MARGIN))
            except Exception:
                pass
        rub = round(tx["value"] / 1e9 * rate, 2)
        credit = database.gram_credit(p["id"], tx["hash"], tx["value"], rub)
        by_comment.pop(p["comment"], None)
        if not credit:
            continue
        uid = credit["user_id"]
        bonus, was_first = credit["bonus"], credit["was_first"]
        logger.info(f"Gram: пользователь {uid} +{rub} ₽ (tx {tx['hash'][:10]}), бонус {bonus}")
        if bot:
            bonus_msg = f"\n🎁 <b>+{bonus:.2f} ₽</b> бонуса за {'первое пополнение' if was_first else 'пополнение'}!" if bonus > 0 else ""
            try:
                await bot.send_message(uid, f"💎 <b>Пополнение Gram получено!</b>\n\nЗачислено: <b>+{rub:.2f} ₽</b> ({tx['value'] / 1e9:.4f} GRAM){bonus_msg}", parse_mode="HTML")
            except Exception as e:
                logger.warning(f"Не удалось уведомить {uid} о Gram-пополнении: {e}")

    # Оставшиеся в локальном списке платежи требуют частой проверки; без лишнего запроса к БД.
    return bool(by_comment)

async def gram_poll_loop():
    """Редко проверяет БД в простое; новый платёж немедленно будит проверку."""
    while True:
        try:
            pending = await process_gram_incoming()
        except Exception as e:
            logger.warning(f"Gram poll: {e}")
            # При ошибке не уходим в длительный idle: повторяем попытку через 30 секунд.
            await asyncio.sleep(30)
            continue
        if pending:
            await asyncio.sleep(12)
        else:
            # Событие от create_gram_intent прерывает ожидание сразу после нового платежа.
            try:
                await asyncio.wait_for(_GRAM_WAKE.wait(), timeout=360)
            except asyncio.TimeoutError:
                pass
            _GRAM_WAKE.clear()

@app.get("/api/gram/status/{user_id}/{intent_id}")
async def gram_status(user_id: int, intent_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    row = database.gram_get(intent_id)
    if not row or row["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="Платёж не найден")
    if row["status"] == "pending" and time.time() - _GRAM_CHECK["t"] > 30:
        # Отмечаем запуск до await, чтобы параллельные запросы не запускали
        # несколько одинаковых проверок Toncenter и Neon одновременно.
        _GRAM_CHECK["t"] = time.time()
        try:
            await process_gram_incoming()
        except Exception as e:
            logger.warning(f"Gram status check: {e}")
        row = database.gram_get(intent_id)
    out = {"status": row["status"]}
    if row["status"] == "done":
        out["credited"] = float(row["credited_rub"] or 0)
        out["balance"] = database.get_balance(user_id)
    return out


# ----------------- API: ПРОМОКОДЫ -----------------

PROMO_FAILS = {}   # user_id -> (число неудач, начало окна): защита от подбора кодов

class PromoRequest(BaseModel):
    user_id: int
    code: str

@app.post("/api/promo/redeem")
async def redeem_promo_api(req: PromoRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    now = time.time()
    fails, since = PROMO_FAILS.get(req.user_id, (0, now))
    if now - since > 3600:
        fails, since = 0, now
    if fails >= 10:
        raise HTTPException(status_code=429, detail="Слишком много попыток, попробуйте позже")
    database.get_or_create_user(req.user_id)
    res = await asyncio.to_thread(database.redeem_promo, req.user_id, req.code)
    if not res.get("success"):
        PROMO_FAILS[req.user_id] = (fails + 1, since)
        raise HTTPException(status_code=400, detail=res.get("error", "Ошибка"))
    return res


@dp.message(Command("promo_add"))
async def promo_add_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 4:
        await message.answer(
            "⚠️ Формат: <code>/promo_add КОД билеты рубли [макс_активаций] [дней]</code>\n"
            "Пример: <code>/promo_add WELCOME 5 0 100 7</code>", parse_mode="HTML")
        return
    try:
        code = parts[1].upper()
        tickets = int(parts[2]); rub = float(parts[3].replace(",", "."))
        max_uses = int(parts[4]) if len(parts) > 4 else 0
        days = int(parts[5]) if len(parts) > 5 else None
        if tickets < 0 or rub < 0 or max_uses < 0 or not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
            raise ValueError
    except ValueError:
        await message.answer("❌ Неверные параметры. Код: 3–32 символа (A–Z, 0–9, _ -).")
        return
    database.create_promo(code, tickets, rub, max_uses, days)
    await message.answer(
        f"✅ Промокод <code>{h(code)}</code>: {tickets} 🎟 + {rub:g} ₽, "
        f"лимит {max_uses or '∞'}, срок {str(days) + ' дн.' if days else 'без срока'}", parse_mode="HTML")


@dp.message(Command("promo_off"))
async def promo_off_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("⚠️ Формат: <code>/promo_off КОД</code>", parse_mode="HTML")
        return
    ok = database.set_promo_active(parts[1], False)
    await message.answer("✅ Отключён" if ok else "❌ Промокод не найден")


@dp.message(Command("promo_list"))
async def promo_list_handler(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    rows = database.list_promos()
    if not rows:
        await message.answer("Промокодов пока нет.")
        return
    lines = [f"{'🟢' if r['active'] else '⚪'} <code>{h(r['code'])}</code> — {r['tickets']} 🎟 + {r['rub']:g} ₽, "
             f"использовано {r['used']}/{r['max_uses'] or '∞'}" for r in rows]
    await message.answer("🎁 <b>Промокоды</b>\n\n" + "\n".join(lines), parse_mode="HTML")


# ----------------- API: МАГАЗИН ПОДАРКОВ -----------------

class ShopBuyRequest(BaseModel):
    user_id: int
    username: str
    gift_name: str
    ticket_cost: int = 0  # игнорируется: цена берётся из SHOP_PRICES на сервере

@app.post("/api/shop/buy")
async def buy_shop_gift(req: ShopBuyRequest, x_telegram_init_data: str = Header(default="")):
    req.username = require_auth(req.user_id, x_telegram_init_data, req.username)
    price = SHOP_PRICES.get(req.gift_name)
    if price is None:
        raise HTTPException(status_code=400, detail="Такого товара нет в магазине")

    database.get_or_create_user(req.user_id, req.username)
    order = database.create_shop_order_atomic(req.user_id, req.username, req.gift_name, price)
    if not order:
        raise HTTPException(status_code=400, detail=f"Не хватает билетов! Нужно {price} 🎟")
    order_id = order["order_id"]
    updated_user = {"tickets": order["tickets"]}

    gift_icon = "🎁"
    if "Сердечко" in req.gift_name: gift_icon = "💖"
    elif "Мишка" in req.gift_name: gift_icon = "🧸"
    elif "Роза" in req.gift_name: gift_icon = "🌹"
    elif "Торт" in req.gift_name: gift_icon = "🎂"
    elif "Кольцо" in req.gift_name: gift_icon = "💍"
    
    try:
        database.log_live_drop(req.user_id, req.username, "buy_gift", req.gift_name, gift_icon)
    except Exception:
        pass

    clean_user = req.username.strip().lstrip("@")
    if bot and order_id:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Выдано вручную", callback_data=f"shop_confirm:{order_id}")],
                [InlineKeyboardButton(text="❌ Отклонить (вернуть билеты)", callback_data=f"shop_cancel:{order_id}")]
            ]
        )

        for admin_id in ADMIN_IDS:
            try:
                alert_text = (
                    "🛍 <b>НОВЫЙ ЗАКАЗ В МАГАЗИНЕ ПОДАРКОВ!</b>\n\n"
                    f"🆔 Заказ: <code>#{order_id}</code>\n"
                    f"👤 Игрок: <b>@{h(clean_user)}</b> (ID: <code>{req.user_id}</code>)\n"
                    f"🎁 Товар: <b>{req.gift_name}</b>\n"
                    f"🎟 Списано билетов: <b>{price} шт.</b>\n"
                    f"📊 Остаток: <b>{updated_user['tickets']} шт.</b>\n\n"
                    f"👉 <a href='{player_link(clean_user, req.user_id)}'>Диалог с игроком</a>"
                )
                await bot.send_message(admin_id, alert_text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True)
            except Exception:
                pass

    return {
        "success": True,
        "gift_name": req.gift_name,
        "new_tickets": updated_user["tickets"]
    }


# ----------------- API РУЛЕТКИ -----------------

class SpinRequest(BaseModel):
    user_id: int
    username: str
    stars: int
    chance: int
    recipient: str

@app.post("/api/spin")
async def make_spin(req: SpinRequest, x_telegram_init_data: str = Header(default="")):
    req.username = require_auth(req.user_id, x_telegram_init_data, req.username)
    if not (MIN_CHANCE <= req.chance <= MAX_CHANCE):
        raise HTTPException(status_code=400, detail=f"Шанс должен быть от {MIN_CHANCE}% до {MAX_CHANCE}%")
    req.recipient = clean_recipient(req.recipient)
    if req.stars > MAX_STARS_WIN:
        raise HTTPException(status_code=400, detail=f"Максимальный размер выигрыша — {MAX_STARS_WIN} ⭐")
    if req.stars < MIN_STARS_WIN:
        raise HTTPException(status_code=400, detail=f"Минимальный размер выигрыша — {MIN_STARS_WIN} ⭐")

    database.get_or_create_user(req.user_id, req.username)

    full_cost = req.stars * STAR_PRICE_RUB
    cost = round((full_cost * (req.chance / 100.0)) * HOUSE_MARGIN, 2)

    # Атомарное списание: два одновременных запроса не уведут баланс в минус
    if database.try_spend_balance(req.user_id, cost) is None:
        raise HTTPException(status_code=400, detail="Недостаточно средств на балансе")
    
    ref_id, ref_bonus = database.reward_referrer_on_bet(req.user_id, cost, REF_PERCENT)
    if ref_id and ref_bonus > 0 and bot:
        try:
            await bot.send_message(
                ref_id,
                f"💰 <b>Партнерский бонус!</b>\n"
                f"Ваш реферал сделал ставку в рулетке на сумму <b>{cost:.2f} ₽</b>.\n"
                f"Вам начислено {REF_PERCENT * 100:g}%: <b>+{ref_bonus:.2f} ₽</b>!",
                parse_mode="HTML"
            )
        except Exception:
            pass
    
    stream, fmeta = fair_begin(req.user_id, "lucky")
    roll = int(next(stream) * 10000) / 100
    is_win = roll < req.chance
    fair_record(fmeta, req.user_id, "lucky", {"chance": req.chance, "stars": req.stars}, {"roll": roll, "win": is_win})
    
    tickets_won = 0
    payout_id = None
    
    if is_win:
        stars_won = req.stars
        try:
            database.log_live_drop(req.user_id, req.username, "win_stars", f"+{req.stars} ⭐", "⭐")
        except Exception:
            pass

        with database.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO payout_requests (user_id, username, recipient, stars, cost, status)
                    VALUES (%s, %s, %s, %s, %s, 'pending') RETURNING id;
                """, (req.user_id, req.username, req.recipient, stars_won, cost))
                row = cur.fetchone()
                payout_id = row["id"] if isinstance(row, dict) else row[0]
                conn.commit()
    else:
        stars_won = 0
        # Утешительный билет — только за ставку от MIN_COST_FOR_TICKET, иначе билеты фармятся за копейки
        if cost >= MIN_COST_FOR_TICKET:
            tickets_won = 1
            database.add_user_tickets(req.user_id, 1)

    database.log_game(req.user_id, req.username, req.stars, req.chance, cost, is_win, req.recipient, tickets_won)
    
    if is_win and bot and payout_id:
        clean_user = req.username.strip().lstrip("@")
        clean_recip = req.recipient.strip().lstrip("@")
        
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Отправить через StarsFlow", callback_data=f"payout_sf:{payout_id}")],
                [InlineKeyboardButton(text="✅ Выдано вручную", callback_data=f"payout_manual:{payout_id}")],
                [InlineKeyboardButton(text="❌ Отклонить (вернуть ставку)", callback_data=f"payout_cancel:{payout_id}")]
            ]
        )

        for admin_id in ADMIN_IDS:
            try:
                alert_text = (
                    "🔔 <b>НОВЫЙ ВЫИГРЫШ (Ожидает подтверждения)!</b>\n\n"
                    f"🆔 Заявка: <code>#{payout_id}</code>\n"
                    f"👤 Игрок: <b>@{h(clean_user)}</b> (ID: <code>{req.user_id}</code>)\n"
                    f"🎁 Выигрыш: <b>{req.stars} ⭐ Звёзд</b>\n"
                    f"🎯 Шанс: <b>{req.chance}%</b> (оплачено: {cost:.2f} ₽)\n"
                    f"📤 <b>Получатель:</b> @{clean_recip}"
                )
                await bot.send_message(admin_id, alert_text, parse_mode="HTML", reply_markup=keyboard)
            except Exception:
                pass

    updated_user = database.get_or_create_user(req.user_id)
    
    return {
        "success": True,
        "is_win": is_win,
        "reward_type": "stars" if is_win else "ticket",
        "stars_won": stars_won,
        "tickets_won": tickets_won,
        "new_balance": round(updated_user["balance"], 2),
        "new_tickets": updated_user["tickets"],
        "cost_paid": round(cost, 2)
    }


# ----------------- API: ЕЖЕДНЕВНЫЙ БОНУС -----------------

class DailyClaimRequest(BaseModel):
    user_id: int

@app.post("/api/daily/claim")
async def claim_daily(req: DailyClaimRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    database.get_or_create_user(req.user_id)
    res = database.claim_daily_bonus(req.user_id, DAILY_REWARDS)
    if res.get("success"):
        res["daily"] = database.get_daily_status(req.user_id, DAILY_REWARDS)
    return res


# ----------------- API: КЕЙСЫ -----------------

PUBLIC_PRIZE_KEYS = ("type", "amount", "title", "icon", "chance", "rarity", "value", "image", "is_nft")

@app.get("/api/cases")
def list_cases():
    """Витрина сохраняет NFT и исходные шансы; отсутствие остатка создаёт обязательство закупки."""
    out = []
    for c in ACTIVE_CASES.values():
        prizes = database.stock_adjusted_prizes(c["prizes"], {})
        out.append({
            "id": c["id"], "title": c["title"], "icon": c["icon"], "price": c["price"],
            "badge": c["badge"], "theme": c["theme"],
            "prizes": [{k: p[k] for k in PUBLIC_PRIZE_KEYS} for p in prizes],
        })
    return out


class CaseOpenRequest(BaseModel):
    user_id: int
    username: str
    case_id: str

@app.post("/api/cases/open")
async def open_case(req: CaseOpenRequest, x_telegram_init_data: str = Header(default="")):
    req.username = require_auth(req.user_id, x_telegram_init_data, req.username)
    case = ACTIVE_CASES.get(req.case_id)
    if not case:
        raise HTTPException(status_code=400, detail="Такого кейса нет")
    # Звёзды уходят на аккаунт игрока, поэтому без @username открывать кейс со Stars нельзя — проверяем ДО списания
    if case["has_stars"] and not _USERNAME_RE.match(req.username):
        raise HTTPException(status_code=400, detail="Чтобы открывать кейсы, задайте @username в настройках Telegram")

    database.get_or_create_user(req.user_id, req.username)
    price = round(float(case["price"]), 2)

    stream, fmeta = fair_begin(req.user_id, "cases")
    u = next(stream)
    roll = int(u * 10000)
    try:
        opened = database.open_case_atomic(
            req.user_id, req.username, case["id"], price, case["prizes"], roll, daily=False,
            fair_meta=fmeta
        )
    except database.InsufficientCaseBalance:
        fair_record(fmeta, req.user_id, "cases", {"case": req.case_id}, {"roll": roll, "error": "insufficient_balance"})
        raise HTTPException(status_code=400, detail="Недостаточно средств на балансе")
    except database.NoEligibleCasePrizes as e:
        fair_record(fmeta, req.user_id, "cases", {"case": req.case_id}, {"roll": roll, "error": "no_eligible_prizes"})
        raise HTTPException(status_code=503, detail=str(e))
    except database.NftStockRace:
        fair_record(fmeta, req.user_id, "cases", {"case": req.case_id}, {"roll": roll, "error": "stock_race"})
        raise HTTPException(status_code=409, detail="Остаток NFT изменился. Обновите кейс и попробуйте снова")
    except Exception as e:
        fair_record(fmeta, req.user_id, "cases", {"case": req.case_id}, {"roll": roll, "error": "transaction_failed"})
        logger.error(f"Ошибка атомарного открытия кейса: {e}")
        raise HTTPException(status_code=500, detail="Не удалось открыть кейс, деньги не списаны")

    prize = opened["prize"]
    gift_id = opened["gift_id"]
    payout_id = opened["payout_id"]
    # Успешный fair_log записан внутри той же транзакции, что и выдача приза.

    # Открытие и case_opens уже зафиксированы одной транзакцией в open_case_atomic.

    try:
        ref_id, ref_bonus = database.reward_referrer_on_bet(req.user_id, price, REF_PERCENT)
        if ref_id and ref_bonus > 0 and bot:
            await bot.send_message(
                ref_id,
                f"💰 <b>Партнерский бонус!</b>\n"
                f"Ваш реферал открыл кейс на <b>{price:.2f} ₽</b>.\n"
                f"Вам начислено {REF_PERCENT * 100:g}%: <b>+{ref_bonus:.2f} ₽</b>!",
                parse_mode="HTML"
            )
    except Exception:
        pass

    if prize["type"] in ("stars", "gift"):
        try:
            live_title = f"+{prize['amount']} ⭐" if prize["type"] == "stars" else prize["title"]
            database.log_live_drop(req.user_id, req.username, "case_win", live_title, prize["icon"] if prize["type"] == "gift" else case["icon"])
        except Exception:
            pass

    # Крупный подарок (NFT и т.п.) — предупреждаем админов заранее
    if prize["type"] == "gift" and prize["value"] >= 500:
        await notify_admins(
            f"💠 <b>Ценный подарок из кейса «{h(case['title'])}»!</b>\n"
            f"👤 @{h(req.username.lstrip('@'))} (ID: <code>{req.user_id}</code>)\n"
            f"🎁 {h(prize['title'])} (≈{prize['value']:.0f} ₽). Он в инвентаре игрока, заявка на вывод придёт отдельно."
        )

    if payout_id and bot:
        clean_user = req.username.strip().lstrip("@")
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Отправить через StarsFlow", callback_data=f"payout_sf:{payout_id}")],
                [InlineKeyboardButton(text="✅ Выдано вручную", callback_data=f"payout_manual:{payout_id}")],
                [InlineKeyboardButton(text="❌ Отклонить (вернуть цену кейса)", callback_data=f"payout_cancel:{payout_id}")]
            ]
        )
        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(
                    admin_id,
                    "📦 <b>ВЫИГРЫШ ИЗ КЕЙСА (Ожидает подтверждения)!</b>\n\n"
                    f"🆔 Заявка: <code>#{payout_id}</code>\n"
                    f"👤 Игрок: <b>@{h(clean_user)}</b> (ID: <code>{req.user_id}</code>)\n"
                    f"{case['icon']} Кейс: <b>{h(case['title'])}</b> ({price:.0f} ₽)\n"
                    f"🎁 Выигрыш: <b>{prize['amount']} ⭐ Звёзд</b>\n"
                    f"📤 <b>Получатель:</b> @{h(clean_user)}",
                    parse_mode="HTML", reply_markup=keyboard
                )
            except Exception:
                pass

    return {
        "success": True, "gift_id": gift_id,
        "prize": {**{k: prize[k] for k in ("type", "amount", "title", "icon", "rarity")},
                  "image": prize.get("image"), "is_nft": bool(prize.get("is_nft")), "conditions": False},
        "price": price,
        "new_balance": opened["balance"],
        "new_tickets": opened["tickets"],
    }


# ----------------- АВТООТПРАВКА ОБЫЧНЫХ ПОДАРКОВ (sendGift) -----------------

_gift_ids_cache = {"ts": 0.0, "map": {}}

async def tg_api(method: str, payload: dict, timeout: float = 15.0) -> dict:
    """Прямой вызов Bot API (не зависит от версии aiogram)."""
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload)
        return r.json()

async def fetch_available_gifts() -> list:
    data = await tg_api("getAvailableGifts", {})
    return data["result"]["gifts"] if data.get("ok") else []

async def resolve_tg_gift_ids(force: bool = False) -> dict:
    """Сопоставляет наш каталог (heart, bear...) с gift_id Telegram: по цене в звёздах и эмодзи, лимитированные пропускает."""
    override = os.getenv("GIFT_IDS_JSON", "").strip()
    if override:
        try:
            return {str(k): str(v) for k, v in json.loads(override).items()}
        except Exception:
            logger.error("GIFT_IDS_JSON: неверный JSON")
    if not force and time.time() - _gift_ids_cache["ts"] < 600 and _gift_ids_cache["map"]:
        return _gift_ids_cache["map"]
    mapping = {}
    try:
        gifts = await fetch_available_gifts()
        for key, (_name, _icon, stars) in GIFT_CATALOG.items():
            for g in gifts:
                emoji = (g.get("sticker") or {}).get("emoji")
                if g.get("star_count") == stars and emoji in GIFT_EMOJI_CANDIDATES[key] and g.get("total_count") is None:
                    mapping[key] = g["id"]
                    break
    except Exception as e:
        logger.error(f"getAvailableGifts: {e}")
    if mapping:
        _gift_ids_cache.update(ts=time.time(), map=mapping)
    return mapping

async def auto_send_gift(user_id: int, gift_name: str):
    """Отправляет обычный подарок с баланса Stars бота. Возвращает (успех, причина_неудачи)."""
    key = REGULAR_GIFT_NAMES.get(gift_name)
    if not key:
        return False, "NFT / не из каталога: выдаётся вручную"
    gid = (await resolve_tg_gift_ids()).get(key)
    if not gid:
        return False, "подарок не найден в getAvailableGifts (см. /gifts)"
    try:
        res = await tg_api("sendGift", {"user_id": user_id, "gift_id": gid, "text": "Приз из кейса Lucky Stars 🎁"})
    except Exception as e:
        return False, f"сеть/таймаут ({e}). Проверьте, не дошёл ли подарок, прежде чем выдавать вручную"
    if res.get("ok"):
        return True, ""
    return False, res.get("description", "ошибка Telegram")

def is_regular_gift(name: str) -> bool:
    return name in REGULAR_GIFT_NAMES


# ----------------- API: ЕЖЕДНЕВНЫЙ КЕЙС И ПОДАРКИ -----------------


@app.get("/api/daily-case/{user_id}")
def daily_case_info(user_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    if not DAILY_CASE:
        raise HTTPException(status_code=503, detail="Ежедневный кейс временно недоступен")
    database.get_or_create_user(user_id)
    st = database.get_daily_case_status(user_id)
    counts = database.nft_stock_counts()
    prizes = database.stock_adjusted_prizes(DAILY_CASE["prizes"], counts)
    return {
        "title": DAILY_CASE["title"], "icon": DAILY_CASE["icon"],
        "prizes": [{k: p[k] for k in PUBLIC_PRIZE_KEYS} for p in prizes],
        "can_open": st["can_open"], "seconds_left": st["seconds_left"],
    }


class DailyCaseOpenRequest(BaseModel):
    user_id: int
    username: str = ""

@app.post("/api/daily-case/open")
async def open_daily_case(req: DailyCaseOpenRequest, x_telegram_init_data: str = Header(default="")):
    req.username = require_auth(req.user_id, x_telegram_init_data, req.username)
    if not DAILY_CASE:
        raise HTTPException(status_code=503, detail="Ежедневный кейс временно недоступен")
    database.get_or_create_user(req.user_id, req.username)

    stream, fmeta = fair_begin(req.user_id, "cases")
    u = next(stream)
    roll = int(u * 10000)
    try:
        opened = database.open_case_atomic(
            req.user_id, req.username, "daily", 0, DAILY_CASE["prizes"], roll,
            daily=True, ttl_hours=NFT_CLAIM_HOURS, fair_meta=fmeta
        )
    except database.DailyCaseUnavailable:
        fair_record(fmeta, req.user_id, "cases", {"case": "daily"}, {"roll": roll, "error": "already_claimed"})
        raise HTTPException(status_code=400, detail="Кейс уже открыт. Следующий будет доступен через 24 часа после открытия")
    except database.NoEligibleCasePrizes as e:
        fair_record(fmeta, req.user_id, "cases", {"case": "daily"}, {"roll": roll, "error": "no_eligible_prizes"})
        raise HTTPException(status_code=503, detail=str(e))
    except database.NftStockRace:
        fair_record(fmeta, req.user_id, "cases", {"case": "daily"}, {"roll": roll, "error": "stock_race"})
        raise HTTPException(status_code=409, detail="Остаток NFT изменился. Попробуйте снова")
    except Exception as e:
        fair_record(fmeta, req.user_id, "cases", {"case": "daily"}, {"roll": roll, "error": "transaction_failed"})
        logger.error(f"Ошибка атомарного открытия ежедневного кейса: {e}")
        raise HTTPException(status_code=500, detail="Не удалось открыть кейс, открытие не засчитано")

    prize = opened["prize"]
    gift_id = opened["gift_id"]
    is_nft = bool(prize.get("is_nft"))
    has_cond = is_nft and bool(prize.get("conditions"))
    # Успешный fair_log записан внутри той же транзакции, что и выдача приза.

    try:
        if prize["type"] == "gift":
            database.log_live_drop(req.user_id, req.username, "case_win", prize["title"], prize["icon"])
    except Exception as e:
        logger.error(f"Ошибка live-ленты ежедневного кейса: {e}")

    # Дорогой приз — сразу сообщаем админам, чтобы были готовы выдать
    if prize["type"] == "gift" and prize["value"] >= 100:
        await notify_admins(
            f"💠 <b>Ценный приз из ежедневного кейса!</b>\n"
            f"👤 @{h(req.username.lstrip('@'))} (ID: <code>{req.user_id}</code>)\n"
            f"🎁 {h(prize['title'])} (≈{prize['value']:.0f} ₽). Подарок лежит у игрока в инвентаре, "
            f"заявка на вывод придёт отдельно."
            + (f"\n⏳ На вывод у игрока {NFT_CLAIM_HOURS:g} ч, иначе приз сгорит." if has_cond else "")
        )

    # Игроку сразу объясняем условия вывода NFT и срок
    if has_cond and bot:
        try:
            await bot.send_message(
                req.user_id,
                f"💠 <b>Тебе выпал NFT: {h(prize['name'])}</b> (≈{prize['value']:.0f} ₽)\n\n"
                f"Чтобы вывести его, у тебя {NFT_CLAIM_HOURS:g} ч:\n"
                f"• подписаться на {h(REQUIRED_CHANNEL)}\n"
                f"• пригласить {NFT_FRIENDS_NEEDED} друзей с Telegram Premium и рейтингом {NFT_MIN_LEVEL}+\n\n"
                f"Не успеешь — приз сгорит 🔥",
                parse_mode="HTML", reply_markup=open_app_keyboard()
            )
        except Exception:
            pass

    return {
        "success": True, "gift_id": gift_id,
        "prize": {**{k: prize[k] for k in ("type", "amount", "title", "icon", "rarity")},
                  "image": prize.get("image"), "is_nft": is_nft, "conditions": has_cond},
        "new_balance": opened["balance"], "new_tickets": opened["tickets"],
    }


async def gift_conditions(user_id: int) -> dict:
    """Условия вывода/продажи бесплатного подарка: подписка + (свой депозит ИЛИ N друзей с депозитом)."""
    subscribed = False
    if bot:
        try:
            m = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
            subscribed = m.status in ("member", "administrator", "creator")
        except Exception as e:
            logger.error(f"Проверка подписки для подарка: {e}")
    user = database.get_or_create_user(user_id)
    friends = database.count_deposited_friends(user_id)
    deposited = bool(user.get("has_deposited"))
    return {
        "subscribed": subscribed, "deposited": deposited,
        "friends": friends, "friends_needed": GIFT_FRIENDS_NEEDED,
        "can_withdraw": subscribed and (deposited or friends >= GIFT_FRIENDS_NEEDED),
    }

async def _check_subscribed(user_id: int) -> bool:
    if not bot:
        return False
    try:
        mem = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
        return mem.status in ("member", "administrator", "creator")
    except Exception as e:
        logger.error(f"Проверка подписки для NFT: {e}")
        return False

async def _fetch_tg_level(friend_id: int):
    """Рейтинг (уровень) пользователя из Bot API: getChat отдаёт поле rating для личных чатов.
    None — если уровень недоступен (друг не запускал бота или у него нет рейтинга)."""
    try:
        data = await tg_api("getChat", {"chat_id": friend_id}, timeout=10.0)
        rating = ((data or {}).get("result") or {}).get("rating") or {}
        return int(rating["level"]) if "level" in rating else None
    except Exception as e:
        logger.warning(f"getChat({friend_id}) для проверки уровня: {e}")
        return None

async def refresh_friend_levels(referrer_id: int):
    """Строгое условие: друг засчитывается, только если у него Telegram Premium И рейтинг не ниже NFT_MIN_LEVEL.
    Premium запоминается из initData друга, уровень берётся из Bot API. Засчитанный друг остаётся засчитанным."""
    ids = await asyncio.to_thread(database.list_friends_to_check, referrer_id)
    if not ids:
        return
    levels = await asyncio.gather(*[_fetch_tg_level(i) for i in ids])
    for fid, level in zip(ids, levels):
        await asyncio.to_thread(database.save_level_check, fid, level, level is not None and level >= NFT_MIN_LEVEL)

async def nft_conditions(user_id: int) -> dict:
    """Условия вывода NFT: подписка на канал + NFT_FRIENDS_NEEDED друзей (Premium и рейтинг NFT_MIN_LEVEL+)."""
    subscribed = await _check_subscribed(user_id)
    await refresh_friend_levels(user_id)
    friends = await asyncio.to_thread(database.count_qualified_friends, user_id)
    return {
        "kind": "nft", "subscribed": subscribed,
        "friends": friends, "friends_needed": NFT_FRIENDS_NEEDED, "min_level": NFT_MIN_LEVEL,
        "can_withdraw": subscribed and friends >= NFT_FRIENDS_NEEDED,
    }

@app.get("/api/gifts/{user_id}")
def my_gifts(user_id: int, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    gifts = database.list_user_gifts(user_id)
    for g in gifts:
        rate = PAID_GIFT_SELL_RATE if g["source"] == "paid" else GIFT_SELL_RATE
        g["sell_price"] = round(g["value"] * rate, 2)
        g["sellable"] = is_regular_gift(g["name"])   # NFT не продаются, только выводятся
        g["is_nft"] = not g["sellable"]
    return {"gifts": gifts}

@app.get("/api/gifts/{user_id}/conditions")
async def my_gift_conditions(user_id: int, gift_id: int = 0, x_telegram_init_data: str = Header(default="")):
    require_auth(user_id, x_telegram_init_data)
    if gift_id:
        info = database.get_user_gift(gift_id, user_id)
        if info and info["source"] == "user_deposit":
            return {"kind": "nft_deposit", "can_withdraw": True, "conditions_required": False}
        if info and info["source"] != "paid" and not is_regular_gift(info["name"]):
            return await nft_conditions(user_id)
    return await gift_conditions(user_id)


class GiftActionRequest(BaseModel):
    user_id: int
    gift_id: int
    username: str = ""

@app.post("/api/gifts/sell")
async def sell_gift(req: GiftActionRequest, x_telegram_init_data: str = Header(default="")):
    require_auth(req.user_id, x_telegram_init_data)
    info = database.get_user_gift(req.gift_id, req.user_id)
    if not info or info["status"] != "owned":
        raise HTTPException(status_code=400, detail="Подарок не найден или уже обработан")
    if not is_regular_gift(info["name"]):
        raise HTTPException(status_code=400, detail="Этот подарок нельзя продать, его можно только вывести")
    if info["source"] != "paid":   # условия касаются только бесплатных подарков
        cond = await gift_conditions(req.user_id)
        if not cond["can_withdraw"]:
            raise HTTPException(status_code=403, detail="Сначала выполните условия")
    rate = PAID_GIFT_SELL_RATE if info["source"] == "paid" else GIFT_SELL_RATE
    result = database.sell_gift_atomic(req.gift_id, req.user_id, rate)
    if not result:
        raise HTTPException(status_code=400, detail="Подарок не найден или уже обработан")
    return {"success": True, "price": result["price"], "new_balance": result["balance"]}

@app.post("/api/gifts/withdraw")
async def withdraw_gift(req: GiftActionRequest, x_telegram_init_data: str = Header(default="")):
    username = require_auth(req.user_id, x_telegram_init_data, req.username)
    info = database.get_user_gift(req.gift_id, req.user_id)
    if not info or info["status"] != "owned":
        raise HTTPException(status_code=400, detail="Подарок не найден или уже обработан")
    if info.get("seconds_left") is not None and info["seconds_left"] <= 0:
        database.expire_overdue_gifts(req.user_id)
        raise HTTPException(status_code=400, detail="Время на вывод вышло, приз сгорел 🔥")
    if info["source"] not in ("paid", "user_deposit"):   # условия касаются только бесплатных призов; свой NFT-депозит выводится без них
        cond = await (gift_conditions(req.user_id) if is_regular_gift(info["name"]) else nft_conditions(req.user_id))
        if not cond["can_withdraw"]:
            raise HTTPException(status_code=403, detail="Сначала выполните условия")
    gift = database.take_gift(req.gift_id, "owned", "requested", user_id=req.user_id)
    if not gift:
        raise HTTPException(status_code=400, detail="Подарок не найден или уже обработан")

    clean_user = username.strip().lstrip("@")

    # Обычные подарки бот отправляет сам. Любая неудача (или NFT) — ручная заявка админу, подарок не теряется.
    auto_ok, reason = False, "NFT: выдайте вручную"
    if BOT_TOKEN and is_regular_gift(gift["gift_name"]):
        auto_ok, reason = await auto_send_gift(req.user_id, gift["gift_name"])
    if auto_ok:
        database.take_gift(gift["id"], "requested", "delivered")
        if bot:
            try:
                await bot.send_message(req.user_id, f"🎉 <b>Подарок отправлен!</b>\n\n🎁 {h(gift['gift_name'])} {gift['icon']} уже у вас в Telegram.", parse_mode="HTML")
            except Exception:
                pass
        await notify_admins(f"🤖 Автоотправка: <b>{h(gift['gift_name'])}</b> {gift['icon']} → @{h(clean_user)} (ID: <code>{req.user_id}</code>), подарок #{gift['id']}.")
        return {"success": True, "auto": True}

    if bot:
        keyboard_rows = []
        if not info.get("awaiting_stock"):
            keyboard_rows.append([InlineKeyboardButton(text="✅ Выдано вручную", callback_data=f"ugift_done:{gift['id']}")])
        keyboard_rows.append([InlineKeyboardButton(text="❌ Отклонить (вернуть в инвентарь)", callback_data=f"ugift_cancel:{gift['id']}")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
        procurement_note = (
            "\n⏳ <b>НУЖНА ЗАКУПКА:</b> NFT отсутствует на складе. После покупки добавьте его через /nftadd; "
            f"затем подтвердите выдачу командой <code>/nftdeliver {gift['id']}</code>."
            if info.get("awaiting_stock") else ""
        )
        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(
                    admin_id,
                    "🎒 <b>ВЫВОД ПОДАРКА ИЗ ИНВЕНТАРЯ</b>\n\n"
                    f"🆔 Подарок: <code>#{gift['id']}</code>\n"
                    f"👤 Игрок: <b>@{h(clean_user)}</b> (ID: <code>{req.user_id}</code>)\n"
                    f"🎁 Подарок: <b>{h(gift['gift_name'])}</b> {gift['icon']} (≈{float(gift['value_rub']):.0f} ₽)\n"
                    f"💳 Источник: {'платный кейс' if info['source'] == 'paid' else 'бесплатный кейс'}\n"
                    f"🤖 Автоотправка: {h(reason)}{procurement_note}\n\n"
                    f"👉 <a href='{player_link(clean_user, req.user_id)}'>Диалог с игроком</a>",
                    parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True
                )
            except Exception:
                pass
    return {"success": True, "auto": False}


# ----------------- API: ВНЕШНИЙ CRON ДЛЯ НАПОМИНАНИЙ -----------------

@app.get("/api/cron/daily")
async def cron_daily(key: str = ""):
    """Дёргается внешним cron раз в день (будит бесплатный Render). Защищён секретом CRON_SECRET."""
    if not CRON_SECRET or not hmac.compare_digest(key, CRON_SECRET):
        raise HTTPException(status_code=403, detail="forbidden")
    spawn(run_daily_reminder())  # отвечаем сразу, рассылка идёт в фоне
    return {"ok": True}
