"""Coffee shop: settings, database, Telegram helpers and pricing."""
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
import urllib.parse
from contextlib import contextmanager

import httpx

log = logging.getLogger("uslub")

# ---------- settings (all come from .env) ----------
DATA_DIR = os.getenv("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "uslub.db")
IMG_DIR = os.path.join(DATA_DIR, "images")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BASE_URL = os.getenv("BASE_URL", "").strip().rstrip("/")
TG_DISABLED = os.getenv("TG_DISABLED", "") == "1"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or hashlib.sha256(("wh" + BOT_TOKEN).encode()).hexdigest()[:32]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}
# Owners see the customers panel. Default: the first id in ADMIN_IDS.
_own = [int(x) for x in os.getenv("OWNER_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()]
_adm = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()]
OWNER_IDS = set(_own or _adm[:1])

SHOP_NAME = os.getenv("SHOP_NAME", "GoldStar").strip() or "GoldStar"
PROMO_CODE = os.getenv("PROMO_CODE", "FIRST10").strip().upper()
PROMO_PERCENT = int(os.getenv("PROMO_PERCENT", "10"))
COURIER_FEE = int(os.getenv("COURIER_FEE", "10000"))
FREE_SHIPPING_FROM = int(os.getenv("FREE_SHIPPING_FROM", "100000"))

CLICK_SERVICE_ID = os.getenv("CLICK_SERVICE_ID", "").strip()
CLICK_MERCHANT_ID = os.getenv("CLICK_MERCHANT_ID", "").strip()
CLICK_SECRET_KEY = os.getenv("CLICK_SECRET_KEY", "").strip()
CLICK_ENABLED = bool(CLICK_SERVICE_ID and CLICK_MERCHANT_ID and CLICK_SECRET_KEY)

STATUSES = ["new", "accepted", "shipping", "done", "cancelled"]

COLORS = {"std": {"h": "#6b4a35", "uz": "Standart", "ru": "Стандарт"}}
# Default menu settings; the admin can change them (stored in the settings table)
DEFAULT_CATS = [
    {"key": "coffee", "uz": "Kofe", "ru": "Кофе"},
    {"key": "cold", "uz": "Sovuq ichimliklar", "ru": "Холодные напитки"},
    {"key": "tea", "uz": "Choy", "ru": "Чай"},
    {"key": "dessert", "uz": "Shirinliklar", "ru": "Десерты"},
    {"key": "food", "uz": "Sendvichlar", "ru": "Сэндвичи"},
]
BUILTIN_KINDS = [
    {"key": "espresso", "uz": "Espresso (chashka)", "ru": "Эспрессо (чашка)"},
    {"key": "latte", "uz": "Sutli kofe (chashka)", "ru": "Кофе с молоком (чашка)"},
    {"key": "iced", "uz": "Sovuq ichimlik (stakan)", "ru": "Холодный напиток (стакан)"},
    {"key": "tea", "uz": "Choy (choynak)", "ru": "Чай (чайник)"},
    {"key": "croissant", "uz": "Kruassan", "ru": "Круассан"},
    {"key": "cake", "uz": "Tort", "ru": "Торт, десерт"},
    {"key": "cookie", "uz": "Pechenye", "ru": "Печенье"},
    {"key": "sandwich", "uz": "Sendvich", "ru": "Сэндвич"},
]
DEFAULT_SIZES = ["250 ml", "350 ml", "450 ml"]
LEGACY_CATS = ("tee", "shirt", "pants", "hoodie", "jacket", "shoes")


class ApiError(Exception):
    def __init__(self, code, status=400, **extra):
        super().__init__(code)
        self.code = code
        self.status = status
        self.extra = extra


# ---------- database ----------
@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(IMG_DIR, exist_ok=True)
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS products(
              id INTEGER PRIMARY KEY AUTOINCREMENT, cat TEXT, kind TEXT,
              name TEXT, descr TEXT, mat TEXT, price INTEGER, old INTEGER DEFAULT 0,
              colors TEXT, sizes TEXT, out TEXT DEFAULT '[]', hot INTEGER DEFAULT 0,
              active INTEGER DEFAULT 1, image TEXT DEFAULT '', extra TEXT DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS orders(
              id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, name TEXT, phone TEXT,
              addr TEXT, note TEXT, delivery TEXT, pay TEXT, lang TEXT DEFAULT 'uz',
              status TEXT DEFAULT 'new', paid INTEGER DEFAULT 0,
              subtotal INTEGER, discount INTEGER, shipping INTEGER, total INTEGER,
              created INTEGER, paid_ts INTEGER DEFAULT 0, items TEXT,
              click_trans_id TEXT DEFAULT '', click_paydoc_id TEXT DEFAULT '', prepare_id INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS orders_tg ON orders(tg_id);
            """
        )
        # migrate databases created by older versions
        cols = {r[1] for r in c.execute("PRAGMA table_info(products)")}
        if "extra" not in cols:
            c.execute("ALTER TABLE products ADD COLUMN extra TEXT DEFAULT '{}'")
        c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, percent INTEGER, first_only INTEGER DEFAULT 1, active INTEGER DEFAULT 1, pos INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS seen_customers(tg_id INTEGER PRIMARY KEY)")
        c.execute("""CREATE TABLE IF NOT EXISTS broadcasts(id INTEGER PRIMARY KEY AUTOINCREMENT, created INTEGER, by_id INTEGER,
            text_uz TEXT, text_ru TEXT DEFAULT '', image TEXT DEFAULT '', button INTEGER DEFAULT 1, audience TEXT,
            status TEXT DEFAULT 'sending', total INTEGER DEFAULT 0, sent INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0, cursor INTEGER DEFAULT 0, finished INTEGER DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS users(tg_id INTEGER PRIMARY KEY, username TEXT DEFAULT '', first_name TEXT DEFAULT '',
            last_name TEXT DEFAULT '', lang TEXT DEFAULT '', premium INTEGER DEFAULT 0, phone TEXT DEFAULT '', phone_src TEXT DEFAULT '',
            first_seen INTEGER, last_seen INTEGER, started INTEGER DEFAULT 0, opened_app INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0)""")
        if not c.execute("SELECT 1 FROM settings WHERE key='users_backfilled'").fetchone():
            c.execute("""INSERT OR IGNORE INTO users(tg_id, first_name, phone, phone_src, first_seen, last_seen, opened_app)
                SELECT tg_id, name, phone, 'order', MIN(created), MAX(created), 1 FROM orders GROUP BY tg_id""")
            c.execute("INSERT INTO settings(key, value) VALUES('users_backfilled', '1')")
        ocols = {r[1] for r in c.execute("PRAGMA table_info(orders)")}
        pcols = {r[1] for r in c.execute("PRAGMA table_info(promos)")}
        if "min_sum" not in pcols:
            c.execute("ALTER TABLE promos ADD COLUMN min_sum INTEGER DEFAULT 0")
        if "promo" not in ocols:
            c.execute("ALTER TABLE orders ADD COLUMN promo TEXT DEFAULT ''")
        if not c.execute("SELECT value FROM settings WHERE key='promos_seeded'").fetchone():
            if PROMO_CODE and PROMO_PERCENT > 0:
                c.execute("INSERT OR IGNORE INTO promos(code, percent, first_only, active, pos) VALUES(?,?,1,1,0)", (PROMO_CODE, PROMO_PERCENT))
            c.execute("INSERT INTO settings(key, value) VALUES('promos_seeded', '1')")
        c.execute(f"DELETE FROM products WHERE cat IN ({','.join('?' * len(LEGACY_CATS))})", LEGACY_CATS)
        if c.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            for p in SEED:
                put_product(c, None, p)


def get_settings(c):
    rows = dict(c.execute("SELECT key, value FROM settings").fetchall())
    cats = json.loads(rows["cats"]) if "cats" in rows else [dict(x) for x in DEFAULT_CATS]
    kinds = [dict(x, builtin=True, image="") for x in BUILTIN_KINDS]
    names = {k["key"]: k for k in json.loads(rows.get("kind_names", "[]"))}
    for k in kinds:
        if k["key"] in names:
            k["uz"], k["ru"] = names[k["key"]]["uz"], names[k["key"]]["ru"]
    kinds += [dict(x, builtin=False) for x in json.loads(rows.get("custom_kinds", "[]"))]
    sizes = json.loads(rows["sizes"]) if "sizes" in rows else list(DEFAULT_SIZES)
    return {"cats": cats, "kinds": kinds, "sizes": sizes}


def set_setting(c, key, value):
    c.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (key, json.dumps(value, ensure_ascii=False)))


def put_product(c, pid, p):
    vals = (
        p["cat"], p["kind"], json.dumps(p["n"], ensure_ascii=False), json.dumps(p["d"], ensure_ascii=False),
        json.dumps(p["m"], ensure_ascii=False), int(p["price"]), int(p.get("old", 0)),
        json.dumps(p["colors"]), json.dumps(p["sizes"]), json.dumps(p.get("out", [])),
        int(p.get("hot", 0)), 1 if p.get("active", True) else 0, json.dumps(p.get("extra", {})),
    )
    if pid is None:
        cur = c.execute(
            "INSERT INTO products(cat,kind,name,descr,mat,price,old,colors,sizes,out,hot,active,extra) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", vals)
        return cur.lastrowid
    c.execute(
        "UPDATE products SET cat=?,kind=?,name=?,descr=?,mat=?,price=?,old=?,colors=?,sizes=?,out=?,hot=?,active=?,extra=? WHERE id=?",
        vals + (pid,))
    return pid


def product_dict(r):
    return {
        "id": r["id"], "cat": r["cat"], "kind": r["kind"], "n": json.loads(r["name"]), "d": json.loads(r["descr"]),
        "m": json.loads(r["mat"]), "price": r["price"], "old": r["old"], "colors": json.loads(r["colors"]),
        "sizes": json.loads(r["sizes"]), "out": json.loads(r["out"]), "hot": r["hot"], "active": r["active"],
        "image": r["image"] or "", "extra": json.loads((r["extra"] if "extra" in r.keys() else "") or "{}"),
    }


def order_no(oid):
    return 10000 + oid


def click_pay_url(r):
    q = urllib.parse.urlencode({
        "service_id": CLICK_SERVICE_ID, "merchant_id": CLICK_MERCHANT_ID, "amount": r["total"],
        "transaction_param": order_no(r["id"]), "return_url": BASE_URL,
    })
    return "https://my.click.uz/services/pay?" + q


def order_dict(r):
    unpaid_click = r["pay"] == "click" and not r["paid"] and r["status"] != "cancelled" and CLICK_ENABLED
    return {
        "no": order_no(r["id"]), "status": r["status"], "paid": bool(r["paid"]), "pay": r["pay"], "delivery": r["delivery"],
        "subtotal": r["subtotal"], "discount": r["discount"], "shipping": r["shipping"], "total": r["total"],
        "created": r["created"], "name": r["name"], "phone": r["phone"], "addr": r["addr"], "note": r["note"],
        "items": json.loads(r["items"]), "promo": (r["promo"] if "promo" in r.keys() else "") or "", "pay_url": click_pay_url(r) if unpaid_click else "",
    }


# ---------- Telegram ----------
def check_init_data(init_data, max_age=86400):
    """Validates Telegram WebApp initData and returns the user dict, or None."""
    if not init_data or not BOT_TOKEN:
        return None
    data = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    got = data.pop("hash", None)
    if not got:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got):
        return None
    try:
        if time.time() - int(data.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(data["user"])
        user["id"] = int(user["id"])
        return user
    except Exception:
        return None


async def tg(method, **payload):
    if TG_DISABLED or not BOT_TOKEN:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as cl:
            r = await cl.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload)
            return r.json()
    except Exception:
        log.exception("telegram call failed: %s", method)
        return None


async def notify_admins(text):
    for i in ADMIN_IDS:
        await tg("sendMessage", chat_id=i, text=text)


def money(n):
    return f"{n:,}".replace(",", " ") + " сум"


def admin_order_text(o):
    lines = [f"Новый заказ #{o['no']}", f"{o['name']}, {o['phone']}"]
    lines.append("Доставка: " + (f"курьер, {o['addr']}" if o["delivery"] == "courier" else "самовывоз"))
    if o["note"]:
        lines.append("Комментарий: " + o["note"])
    for it in o["items"]:
        lines.append(f"- {it['n']['ru']}" + (f" · {it['size']}" if it['size'] != "std" else "") + f" × {it['qty']} = {money(it['sum'])}")
    lines.append(f"Итого: {money(o['total'])}")
    lines.append("Оплата: Click" + (" (оплачено)" if o["paid"] else " (ожидается)") if o["pay"] == "click" else "Оплата: наличными при получении")
    return "\n".join(lines)


STATUS_TEXT = {
    "uz": {"accepted": "Buyurtma #{no} tayyorlanmoqda.", "shipping": "Buyurtma #{no} yoʻlda (kuryer).",
           "shipping_pickup": "Buyurtma #{no} olib ketishga tayyor.", "done": "Buyurtma #{no} yakunlandi. Rahmat!",
           "cancelled": "Buyurtma #{no} bekor qilindi.", "paid": "Buyurtma #{no} uchun toʻlov qabul qilindi. Rahmat!"},
    "ru": {"accepted": "Заказ #{no} готовится.", "shipping": "Заказ #{no} в пути.",
           "shipping_pickup": "Заказ #{no} готов к выдаче.", "done": "Заказ #{no} завершён. Спасибо!",
           "cancelled": "Заказ #{no} отменён.", "paid": "Оплата заказа #{no} получена. Спасибо!"},
}


async def notify_customer(o, tg_id, lang, key):
    texts = STATUS_TEXT.get(lang, STATUS_TEXT["uz"])
    if key == "shipping" and o["delivery"] == "pickup":
        key = "shipping_pickup"
    if key in texts:
        await tg("sendMessage", chat_id=tg_id, text=texts[key].format(no=o["no"]))


# ---------- bot users ----------
def track_user(c, u, source="", phone="", phone_src=""):
    """Remember a Telegram user. source: 'bot' (wrote to the bot) or 'app' (opened the Mini App)."""
    if not u or not u.get("id"):
        return
    now = int(time.time())
    c.execute("""INSERT INTO users(tg_id, username, first_name, last_name, lang, premium, first_seen, last_seen)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name,
        last_name=excluded.last_name, lang=excluded.lang, premium=excluded.premium, last_seen=excluded.last_seen, blocked=0""",
              (u["id"], u.get("username") or "", u.get("first_name") or "", u.get("last_name") or "",
               u.get("language_code") or "", 1 if u.get("is_premium") else 0, now, now))
    if source == "bot":
        c.execute("UPDATE users SET started=1 WHERE tg_id=?", (u["id"],))
    elif source == "app":
        c.execute("UPDATE users SET opened_app=1 WHERE tg_id=?", (u["id"],))
    if phone:
        # a phone shared through Telegram is verified, it always wins over one typed in an order
        if phone_src == "telegram":
            c.execute("UPDATE users SET phone=?, phone_src='telegram' WHERE tg_id=?", (phone, u["id"]))
        else:
            c.execute("UPDATE users SET phone=?, phone_src=? WHERE tg_id=? AND phone_src!='telegram'", (phone, phone_src, u["id"]))


# ---------- promo codes ----------
def list_promos(c, active_only=False):
    q = "SELECT * FROM promos" + (" WHERE active=1" if active_only else "") + " ORDER BY pos, code"
    return [{"code": r["code"], "percent": r["percent"], "first_only": bool(r["first_only"]), "active": bool(r["active"]),
             "min_sum": r["min_sum"] or 0} for r in c.execute(q)]


def check_promo(c, code, tg_id, subtotal=None):
    """Returns (percent, min_sum). Raises promo_bad, promo_used or promo_min."""
    r = c.execute("SELECT * FROM promos WHERE code=? AND active=1", ((code or "").strip().upper(),)).fetchone()
    if not r:
        raise ApiError("promo_bad")
    if r["first_only"]:
        had = c.execute("SELECT 1 FROM orders WHERE tg_id=? AND status!='cancelled' LIMIT 1", (tg_id,)).fetchone()
        seen = c.execute("SELECT 1 FROM seen_customers WHERE tg_id=?", (tg_id,)).fetchone()
        if had or seen:
            raise ApiError("promo_used")
    min_sum = r["min_sum"] or 0
    if subtotal is not None and subtotal < min_sum:
        raise ApiError("promo_min", min_sum=min_sum, percent=r["percent"])
    return r["percent"], min_sum


# ---------- delivery settings ----------
def get_delivery(c):
    row = c.execute("SELECT value FROM settings WHERE key='delivery'").fetchone()
    d = {"courier_on": True, "pickup_on": True, "courier_fee": COURIER_FEE, "free_from": FREE_SHIPPING_FROM,
         "time_uz": "30–60 daqiqada", "time_ru": "За 30–60 минут"}
    if row:
        d.update(json.loads(row[0]))
    return d


# ---------- pricing (the server is the only source of truth) ----------
def price_cart(c, items, delivery, promo, tg_id):
    if not items or len(items) > 30:
        raise ApiError("bad_items")
    out, subtotal = [], 0
    for it in items:
        r = c.execute("SELECT * FROM products WHERE id=? AND active=1", (it.id,)).fetchone()
        if not r:
            raise ApiError("product_gone")
        p = product_dict(r)
        if it.color not in p["colors"] or it.size not in p["sizes"]:
            raise ApiError("bad_items")
        if it.size in p["out"]:
            raise ApiError("out_of_stock")
        s = (p["price"] + int(p["extra"].get(it.size, 0))) * it.qty
        subtotal += s
        out.append({"id": p["id"], "color": it.color, "size": it.size, "qty": it.qty, "sum": s, "n": p["n"]})
    discount = 0
    promo = (promo or "").strip().upper()
    if promo:
        discount = round(subtotal * check_promo(c, promo, tg_id, subtotal)[0] / 100)
    dv = get_delivery(c)
    if not dv["courier_on" if delivery == "courier" else "pickup_on"]:
        raise ApiError("delivery_off")
    free = dv["free_from"] > 0 and subtotal >= dv["free_from"]
    shipping = 0 if delivery == "pickup" or free else dv["courier_fee"]
    return out, subtotal, discount, shipping, subtotal - discount + shipping


# ---------- sample products (editable later in /admin) ----------
def _p(cat, kind, uz, ru, price, old, colors, sizes, out, hot, duz, dru, muz, mru):
    return {"cat": cat, "kind": kind, "n": {"uz": uz, "ru": ru}, "price": price, "old": old, "colors": colors, "sizes": sizes,
            "out": out, "hot": hot, "d": {"uz": duz, "ru": dru}, "m": {"uz": muz, "ru": mru}}


def _c(cat, kind, uz, ru, price, sizes, extra, hot, duz, dru, old=0):
    return {"cat": cat, "kind": kind, "n": {"uz": uz, "ru": ru}, "price": price, "old": old, "colors": ["std"], "sizes": sizes,
            "extra": extra, "out": [], "hot": hot, "d": {"uz": duz, "ru": dru}, "m": {"uz": "", "ru": ""}}


_V = DEFAULT_SIZES
_ONE = ["std"]
SEED = [
    _c("coffee", "espresso", "Espresso", "Эспрессо", 12000, _ONE, {}, 5, "Quyuq va boy ta'm, 30 ml.", "Насыщенный вкус, 30 мл."),
    _c("coffee", "latte", "Americano", "Американо", 15000, _V[:2], {"350 ml": 4000}, 6, "Espresso va issiq suv.", "Эспрессо с горячей водой."),
    _c("coffee", "latte", "Kapuchino", "Капучино", 20000, _V, {"350 ml": 4000, "450 ml": 8000}, 10, "Espresso, sut va yumshoq koʻpik.", "Эспрессо, молоко и нежная пенка."),
    _c("coffee", "latte", "Latte", "Латте", 22000, _V, {"350 ml": 4000, "450 ml": 8000}, 9, "Koʻp sutli yumshoq kofe.", "Мягкий кофе с большим количеством молока."),
    _c("coffee", "latte", "Flat white", "Флэт уайт", 24000, _ONE, {}, 4, "Qoʻsh espresso va shoʻrva sut.", "Двойной эспрессо и бархатное молоко."),
    _c("coffee", "latte", "Raf kofe", "Раф", 28000, _V[1:], {"450 ml": 5000}, 7, "Qaymoq va vanil bilan.", "Со сливками и ванилью."),
    _c("cold", "iced", "Aysed latte", "Айс латте", 25000, _V[1:], {"450 ml": 5000}, 6, "Muz, sut va espresso.", "Лёд, молоко и эспрессо."),
    _c("cold", "iced", "Aysed americano", "Айс американо", 18000, _V[1:], {"450 ml": 4000}, 3, "Muzli yengil kofe.", "Лёгкий кофе со льдом."),
    _c("cold", "iced", "Limonad", "Лимонад", 20000, _V[1:], {"450 ml": 4000}, 2, "Yangi limon va yalpiz.", "Свежий лимон и мята."),
    _c("tea", "tea", "Qora choy", "Чёрный чай", 10000, _ONE, {}, 1, "Choynak, 400 ml.", "Чайник, 400 мл."),
    _c("tea", "tea", "Koʻk choy", "Зелёный чай", 10000, _ONE, {}, 1, "Choynak, 400 ml.", "Чайник, 400 мл."),
    _c("tea", "tea", "Matcha latte", "Матча латте", 28000, _V[:2], {"350 ml": 4000}, 5, "Yaponcha matcha va sut.", "Японская матча и молоко."),
    _c("dessert", "croissant", "Kruassan", "Круассан", 15000, _ONE, {}, 6, "Yangi pishirilgan, sariyogʻli.", "Свежая выпечка, сливочный вкус."),
    _c("dessert", "cake", "Chizkeyk", "Чизкейк", 25000, _ONE, {}, 8, "Nozik qaymoqli tort boʻlagi.", "Кусочек нежного сливочного торта."),
    _c("dessert", "cake", "Brauni", "Брауни", 18000, _ONE, {}, 4, "Shokoladli, ichi yumshoq.", "Шоколадный, мягкий внутри."),
    _c("dessert", "cookie", "Shokoladli pechenye", "Шоколадное печенье", 8000, _ONE, {}, 3, "Uy pechenyesi.", "Домашнее печенье."),
    _c("food", "sandwich", "Tovuqli sendvich", "Сэндвич с курицей", 30000, _ONE, {}, 5, "Tovuq, bargak va sous.", "Курица, зелень и соус."),
]
