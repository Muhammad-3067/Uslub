"""USLUB shop: settings, database, Telegram helpers and pricing."""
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

PROMO_CODE = os.getenv("PROMO_CODE", "USLUB10").strip().upper()
PROMO_PERCENT = int(os.getenv("PROMO_PERCENT", "10"))
COURIER_FEE = int(os.getenv("COURIER_FEE", "25000"))
FREE_SHIPPING_FROM = int(os.getenv("FREE_SHIPPING_FROM", "500000"))

CLICK_SERVICE_ID = os.getenv("CLICK_SERVICE_ID", "").strip()
CLICK_MERCHANT_ID = os.getenv("CLICK_MERCHANT_ID", "").strip()
CLICK_SECRET_KEY = os.getenv("CLICK_SECRET_KEY", "").strip()
CLICK_ENABLED = bool(CLICK_SERVICE_ID and CLICK_MERCHANT_ID and CLICK_SECRET_KEY)

STATUSES = ["new", "accepted", "shipping", "done", "cancelled"]

COLORS = {
    "black": {"h": "#1d2023", "uz": "Qora", "ru": "Чёрный"},
    "white": {"h": "#eeece5", "uz": "Oq", "ru": "Белый"},
    "sage": {"h": "#8ea58e", "uz": "Och yashil", "ru": "Шалфей"},
    "navy": {"h": "#26354f", "uz": "Toʻq koʻk", "ru": "Тёмно-синий"},
    "sand": {"h": "#cdb99b", "uz": "Qum rang", "ru": "Песочный"},
    "grey": {"h": "#8c9298", "uz": "Kulrang", "ru": "Серый"},
    "denim": {"h": "#41618b", "uz": "Moviy jinsi", "ru": "Деним"},
    "olive": {"h": "#5f6340", "uz": "Zaytun", "ru": "Оливковый"},
    "brown": {"h": "#6b4a35", "uz": "Jigarrang", "ru": "Коричневый"},
}
CATS = {"tee": "Футболки", "shirt": "Рубашки", "pants": "Брюки и джинсы", "hoodie": "Худи, свитшоты", "jacket": "Куртки", "shoes": "Обувь"}
KINDS = ["tee", "polo", "shirt", "hoodie", "jacket", "pants", "shoes"]
SIZE_SETS = {
    "clothes": ["S", "M", "L", "XL", "XXL"],
    "pants": ["30", "32", "34", "36", "38"],
    "shoes": ["40", "41", "42", "43", "44", "45"],
}


class ApiError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code = code
        self.status = status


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
              active INTEGER DEFAULT 1, image TEXT DEFAULT '');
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
        if c.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            for p in SEED:
                put_product(c, None, p)


def put_product(c, pid, p):
    vals = (
        p["cat"], p["kind"], json.dumps(p["n"], ensure_ascii=False), json.dumps(p["d"], ensure_ascii=False),
        json.dumps(p["m"], ensure_ascii=False), int(p["price"]), int(p.get("old", 0)),
        json.dumps(p["colors"]), json.dumps(p["sizes"]), json.dumps(p.get("out", [])),
        int(p.get("hot", 0)), 1 if p.get("active", True) else 0,
    )
    if pid is None:
        cur = c.execute(
            "INSERT INTO products(cat,kind,name,descr,mat,price,old,colors,sizes,out,hot,active) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", vals)
        return cur.lastrowid
    c.execute(
        "UPDATE products SET cat=?,kind=?,name=?,descr=?,mat=?,price=?,old=?,colors=?,sizes=?,out=?,hot=?,active=? WHERE id=?",
        vals + (pid,))
    return pid


def product_dict(r):
    return {
        "id": r["id"], "cat": r["cat"], "kind": r["kind"], "n": json.loads(r["name"]), "d": json.loads(r["descr"]),
        "m": json.loads(r["mat"]), "price": r["price"], "old": r["old"], "colors": json.loads(r["colors"]),
        "sizes": json.loads(r["sizes"]), "out": json.loads(r["out"]), "hot": r["hot"], "active": r["active"],
        "image": r["image"] or "",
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
        "items": json.loads(r["items"]), "pay_url": click_pay_url(r) if unpaid_click else "",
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
        lines.append(f"- {it['n']['ru']} · {it['color']} · {it['size']} × {it['qty']} = {money(it['sum'])}")
    lines.append(f"Итого: {money(o['total'])}")
    lines.append("Оплата: Click" + (" (оплачено)" if o["paid"] else " (ожидается)") if o["pay"] == "click" else "Оплата: наличными при получении")
    return "\n".join(lines)


STATUS_TEXT = {
    "uz": {"accepted": "Buyurtma #{no} tayyorlanmoqda.", "shipping": "Buyurtma #{no} yoʻlda.",
           "shipping_pickup": "Buyurtma #{no} olib ketishga tayyor.", "done": "Buyurtma #{no} yakunlandi. Rahmat!",
           "cancelled": "Buyurtma #{no} bekor qilindi.", "paid": "Buyurtma #{no} uchun toʻlov qabul qilindi. Rahmat!"},
    "ru": {"accepted": "Заказ #{no} собирается.", "shipping": "Заказ #{no} в пути.",
           "shipping_pickup": "Заказ #{no} готов к выдаче.", "done": "Заказ #{no} завершён. Спасибо!",
           "cancelled": "Заказ #{no} отменён.", "paid": "Оплата заказа #{no} получена. Спасибо!"},
}


async def notify_customer(o, tg_id, lang, key):
    texts = STATUS_TEXT.get(lang, STATUS_TEXT["uz"])
    if key == "shipping" and o["delivery"] == "pickup":
        key = "shipping_pickup"
    if key in texts:
        await tg("sendMessage", chat_id=tg_id, text=texts[key].format(no=o["no"]))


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
        s = p["price"] * it.qty
        subtotal += s
        out.append({"id": p["id"], "color": it.color, "size": it.size, "qty": it.qty, "sum": s, "n": p["n"]})
    discount = 0
    promo = (promo or "").strip().upper()
    if promo:
        if promo != PROMO_CODE:
            raise ApiError("promo_bad")
        used = c.execute("SELECT COUNT(*) FROM orders WHERE tg_id=? AND status!='cancelled'", (tg_id,)).fetchone()[0]
        if used:
            raise ApiError("promo_used")
        discount = round(subtotal * PROMO_PERCENT / 100)
    shipping = 0 if delivery == "pickup" or subtotal >= FREE_SHIPPING_FROM else COURIER_FEE
    return out, subtotal, discount, shipping, subtotal - discount + shipping


# ---------- sample products (editable later in /admin) ----------
def _p(cat, kind, uz, ru, price, old, colors, sizes, out, hot, duz, dru, muz, mru):
    return {"cat": cat, "kind": kind, "n": {"uz": uz, "ru": ru}, "price": price, "old": old, "colors": colors, "sizes": sizes,
            "out": out, "hot": hot, "d": {"uz": duz, "ru": dru}, "m": {"uz": muz, "ru": mru}}


_SZ, _PZ, _HZ = SIZE_SETS["clothes"], SIZE_SETS["pants"], SIZE_SETS["shoes"]
SEED = [
    _p("tee", "tee", "Oversayz futbolka", "Футболка оверсайз", 129000, 0, ["black", "white", "sage"], _SZ, ["S"], 9,
       "Zich paxta, erkin kesim. Kundalik kiyish uchun.", "Плотный хлопок, свободный крой. Для повседневной носки.", "100% paxta, 220 g/m²", "100% хлопок, 220 г/м²"),
    _p("tee", "polo", "Polo futbolka", "Поло классическое", 189000, 0, ["navy", "white", "olive"], _SZ, [], 6,
       "Pike toʻqimasi, yoqali. Ofis va dam olish uchun.", "Ткань пике, воротник-поло. И в офис, и на выходные.", "95% paxta, 5% elastan", "95% хлопок, 5% эластан"),
    _p("shirt", "shirt", "Oksford koʻylak", "Рубашка Оксфорд", 259000, 319000, ["white", "denim"], _SZ, ["XXL"], 8,
       "Klassik kesim, tugmali yoqa. Dazmollash oson.", "Классический крой, воротник на пуговицах. Легко гладится.", "100% paxta oksford", "100% хлопок оксфорд"),
    _p("shirt", "shirt", "Zigʻir koʻylak", "Льняная рубашка", 289000, 0, ["sand", "sage", "white"], _SZ, ["S", "M"], 4,
       "Yozgi yengil mato, nafas oladi.", "Лёгкая летняя ткань, хорошо дышит.", "70% zigʻir, 30% paxta", "70% лён, 30% хлопок"),
    _p("pants", "pants", "Toʻgʻri jinsi", "Джинсы прямые", 349000, 0, ["denim", "black"], _PZ, ["38"], 10,
       "Toʻgʻri kesim, oʻrta bel. Zich denim.", "Прямой крой, средняя посадка. Плотный деним.", "98% paxta, 2% elastan", "98% хлопок, 2% эластан"),
    _p("pants", "pants", "Chinos shim", "Брюки чинос", 299000, 0, ["sand", "navy", "olive"], _PZ, [], 5,
       "Torroq oyoq, yumshoq mato.", "Зауженная штанина, мягкая ткань.", "97% paxta, 3% elastan", "97% хлопок, 3% эластан"),
    _p("pants", "pants", "Klassik shim", "Классические брюки", 329000, 389000, ["black", "grey", "navy"], _PZ, ["30"], 3,
       "Kostyum uslubidagi shim, oʻqli bichim.", "Брюки костюмного кроя со стрелками.", "65% poliester, 35% viskoza", "65% полиэстер, 35% вискоза"),
    _p("hoodie", "hoodie", "Kapyushonli xudi", "Худи с капюшоном", 279000, 0, ["grey", "black", "sage"], _SZ, [], 9,
       "Ichi momiq, old choʻntakli.", "Мягкий начёс внутри, карман-кенгуру.", "80% paxta, 20% poliester", "80% хлопок, 20% полиэстер"),
    _p("hoodie", "tee", "Svitshot", "Свитшот", 239000, 0, ["navy", "grey", "sand"], _SZ, ["XL"], 4,
       "Kapyushonsiz, yumaloq yoqali.", "Без капюшона, круглый ворот.", "85% paxta, 15% poliester", "85% хлопок, 15% полиэстер"),
    _p("jacket", "jacket", "Bomber kurtka", "Куртка-бомбер", 499000, 599000, ["olive", "black"], _SZ, ["S"], 7,
       "Bahor va kuz uchun, zamok va rezinali manjet.", "Для весны и осени, молния и манжеты на резинке.", "Tashqi: poliester, ichki: astar", "Верх: полиэстер, подкладка"),
    _p("jacket", "jacket", "Qishki pux kurtka", "Зимний пуховик", 799000, 0, ["black", "navy"], _SZ, [], 6,
       "Sovuq kunlar uchun, suv oʻtkazmaydigan mato.", "Для холодных дней, ткань с водоотталкивающей пропиткой.", "Pux/par 80/20", "Пух/перо 80/20"),
    _p("shoes", "shoes", "Charm krossovka", "Кожаные кроссовки", 459000, 0, ["white", "black", "brown"], _HZ, ["40", "45"], 8,
       "Yumshoq tag, kundalik yurish uchun.", "Мягкая подошва, для ежедневной носки.", "Tabiiy charm, rezina tagi", "Натуральная кожа, резиновая подошва"),
]
