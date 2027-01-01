"""Coffee shop API: Mini App backend, Telegram bot webhook, Click payments, admin."""
import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import core
from .core import ApiError, conn, order_dict, order_no, product_dict

STATIC = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(core.IMG_DIR, exist_ok=True)


@asynccontextmanager
async def lifespan(app):
    core.init_db()
    if core.BOT_TOKEN and core.BASE_URL and not core.TG_DISABLED:
        await core.tg("setWebhook", url=f"{core.BASE_URL}/api/tg/webhook/{core.WEBHOOK_SECRET}",
                      secret_token=core.WEBHOOK_SECRET, allowed_updates=["message", "my_chat_member"])
        await core.tg("setChatMenuButton", menu_button={"type": "web_app", "text": core.SHOP_NAME[:16], "web_app": {"url": core.BASE_URL}})
        await core.tg("setMyCommands", commands=[{"command": "start", "description": "Открыть магазин / Doʻkonni ochish"},
                                                  {"command": "id", "description": "Мой Telegram ID"}])
    # a restart (deploy, reboot) must not lose a broadcast that was in progress: continue from the saved cursor
    with conn() as c:
        for r in c.execute("SELECT id FROM broadcasts WHERE status='sending'").fetchall():
            _start_broadcast(r[0])
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/img", StaticFiles(directory=core.IMG_DIR), name="img")


@app.exception_handler(ApiError)
async def api_error(_, e: ApiError):
    return JSONResponse({"detail": e.code, **e.extra}, status_code=e.status)


# ---------- auth ----------
_last_track = {}


def auth(x_init_data: str = Header(default="")):
    user = core.check_init_data(x_init_data)
    if not user:
        raise HTTPException(401, "bad_auth")
    now = time.time()
    if now - _last_track.get(user["id"], 0) > 300:  # remember Mini App visitors, at most every 5 minutes
        _last_track[user["id"]] = now
        with conn() as c:
            core.track_user(c, user, "app")
    return user


def owner(user=Depends(auth)):
    if user["id"] not in core.OWNER_IDS:
        raise HTTPException(403, "forbidden")
    return user


def admin(user=Depends(auth)):
    if user["id"] not in core.ADMIN_IDS:
        raise HTTPException(403, "forbidden")
    return user


# ---------- pages ----------
def page(name):
    return FileResponse(os.path.join(STATIC, name), headers={"Cache-Control": "no-cache"})


THEMES = {"stride": "stride.html", "classic": "index.html"}


def get_theme():
    with conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key='ui_theme'").fetchone()
    t = json.loads(r[0]) if r else "stride"
    return t if t in THEMES else "stride"


@app.get("/", include_in_schema=False)
async def index():
    return page(THEMES[get_theme()])


@app.get("/classic", include_in_schema=False)
async def classic_page():
    return page("index.html")


@app.get("/stride", include_in_schema=False)
async def stride_page():
    return page("stride.html")


@app.get("/owner", include_in_schema=False)
async def owner_page():
    return page("owner.html")


@app.get("/admin", include_in_schema=False)
async def admin_page():
    return page("admin.html")


@app.get("/health", include_in_schema=False)
async def health():
    return {"ok": True}


# ---------- public API ----------
@app.get("/api/config")
async def config():
    with conn() as c:
        st = core.get_settings(c)
        promos = core.list_promos(c, active_only=True)
        dv = core.get_delivery(c)
    banner = promos[0] if promos else None
    return {"promo": banner, "cats": st["cats"], "kinds": [{"key": k["key"], "image": k["image"]} for k in st["kinds"]],
            "shop_name": core.SHOP_NAME, "promo_code": banner["code"] if banner else "", "promo_percent": banner["percent"] if banner else 0, "courier_fee": dv["courier_fee"],
            "free_from": dv["free_from"], "delivery": dv, "click_enabled": core.CLICK_ENABLED}


@app.get("/api/products")
async def products():
    with conn() as c:
        rows = c.execute("SELECT * FROM products WHERE active=1 ORDER BY hot DESC, id").fetchall()
    return [product_dict(r) for r in rows]


class Item(BaseModel):
    id: int
    color: str = Field(max_length=20)
    size: str = Field(max_length=10)
    qty: int = Field(ge=1, le=20)


class OrderIn(BaseModel):
    items: list[Item]
    name: str = Field(min_length=2, max_length=100)
    phone: str = Field(min_length=9, max_length=30)
    addr: str = Field(default="", max_length=300)
    note: str = Field(default="", max_length=300)
    delivery: Literal["courier", "pickup"]
    pay: Literal["click", "cash"]
    promo: str = Field(default="", max_length=30)
    lang: Literal["uz", "ru"] = "uz"


@app.post("/api/orders")
async def create_order(body: OrderIn, bg: BackgroundTasks, user=Depends(auth)):
    if sum(ch.isdigit() for ch in body.phone) < 9:
        raise ApiError("bad_phone")
    if body.delivery == "courier" and len(body.addr.strip()) < 4:
        raise ApiError("addr_required")
    if body.pay == "click" and not core.CLICK_ENABLED:
        raise ApiError("click_disabled")
    with conn() as c:
        recent = c.execute("SELECT COUNT(*) FROM orders WHERE tg_id=? AND created>?", (user["id"], int(time.time()) - 3600)).fetchone()[0]
        if recent >= 10:
            raise ApiError("too_many", 429)
        items, subtotal, discount, shipping, total = core.price_cart(c, body.items, body.delivery, body.promo, user["id"])
        cur = c.execute(
            "INSERT INTO orders(tg_id,name,phone,addr,note,delivery,pay,lang,status,paid,subtotal,discount,shipping,total,created,items,promo)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["id"], body.name.strip(), body.phone.strip(), body.addr.strip(), body.note.strip(), body.delivery, body.pay, body.lang,
             "new", 0, subtotal, discount, shipping, total, int(time.time()), json.dumps(items, ensure_ascii=False),
             body.promo.strip().upper() if discount else ""))
        row = c.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
        core.track_user(c, user, "app", body.phone.strip(), "order")
    o = order_dict(row)
    bg.add_task(core.notify_admins, core.admin_order_text(o))
    return o


class PromoIn(BaseModel):
    code: str = Field(max_length=30)
    subtotal: int | None = Field(default=None, ge=0)


@app.post("/api/promo/check")
async def promo_check(body: PromoIn, user=Depends(auth)):
    with conn() as c:
        pct, min_sum = core.check_promo(c, body.code, user["id"], body.subtotal)
    return {"code": body.code.strip().upper(), "percent": pct, "min_sum": min_sum}


@app.get("/api/orders/mine")
async def my_orders(user=Depends(auth)):
    with conn() as c:
        rows = c.execute("SELECT * FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT 30", (user["id"],)).fetchall()
    return [order_dict(r) for r in rows]


# ---------- Click (SHOP-API): prepare and complete ----------
def _md5(*parts):
    return hashlib.md5("".join(parts).encode()).hexdigest()


async def click_handle(request: Request, kind: str):
    f = dict(await request.form())
    g = lambda k: str(f.get(k, ""))
    reply = {"click_trans_id": g("click_trans_id"), "merchant_trans_id": g("merchant_trans_id"), "error": 0, "error_note": "Success"}

    def fail(code, note):
        reply["error"], reply["error_note"] = code, note
        return reply

    if not core.CLICK_ENABLED:
        return fail(-8, "Click disabled")
    parts = [g("click_trans_id"), g("service_id"), core.CLICK_SECRET_KEY, g("merchant_trans_id")]
    if kind == "complete":
        parts.append(g("merchant_prepare_id"))
    parts += [g("amount"), g("action"), g("sign_time")]
    if not hmac.compare_digest(_md5(*parts), g("sign_string")) or g("service_id") != core.CLICK_SERVICE_ID:
        return fail(-1, "SIGN CHECK FAILED!")
    if g("action") != ("0" if kind == "prepare" else "1"):
        return fail(-3, "Action not found")
    try:
        oid = int(g("merchant_trans_id")) - 10000
        amount = float(g("amount"))
    except ValueError:
        return fail(-8, "Error in request from click")
    with conn() as c:
        r = c.execute("SELECT * FROM orders WHERE id=? AND pay='click'", (oid,)).fetchone()
        if not r:
            return fail(-5, "Order does not exist")
        if abs(amount - r["total"]) > 0.01:
            return fail(-2, "Incorrect parameter amount")
        if r["paid"]:
            return fail(-4, "Already paid")
        if r["status"] == "cancelled":
            return fail(-9, "Transaction cancelled")
        if kind == "prepare":
            c.execute("UPDATE orders SET click_trans_id=?, click_paydoc_id=?, prepare_id=? WHERE id=?",
                      (g("click_trans_id"), g("click_paydoc_id"), r["id"], r["id"]))
            reply["merchant_prepare_id"] = r["id"]
            return reply
        if g("merchant_prepare_id") != str(r["prepare_id"]) or r["prepare_id"] != r["id"]:
            return fail(-6, "Transaction does not exist")
        if g("error") and int(g("error") or 0) < 0:
            c.execute("UPDATE orders SET status='cancelled' WHERE id=?", (r["id"],))
            return fail(-9, "Transaction cancelled")
        c.execute("UPDATE orders SET paid=1, paid_ts=? WHERE id=?", (int(time.time()), r["id"]))
        r = c.execute("SELECT * FROM orders WHERE id=?", (r["id"],)).fetchone()
    reply["merchant_confirm_id"] = r["id"]
    o = order_dict(r)
    asyncio.create_task(core.notify_admins(f"Заказ #{o['no']} оплачен через Click: {core.money(o['total'])}"))
    asyncio.create_task(core.notify_customer(o, r["tg_id"], r["lang"], "paid"))
    return reply


@app.post("/api/click/prepare")
async def click_prepare(request: Request):
    return await click_handle(request, "prepare")


@app.post("/api/click/complete")
async def click_complete(request: Request):
    return await click_handle(request, "complete")


# ---------- admin API ----------
@app.get("/api/admin/meta")
async def admin_meta(me=Depends(admin)):
    with conn() as c:
        st = core.get_settings(c)
        used_cats = {r[0] for r in c.execute("SELECT DISTINCT cat FROM products")}
        used_kinds = {r[0] for r in c.execute("SELECT DISTINCT kind FROM products")}
        promos = core.list_promos(c)
        dv = core.get_delivery(c)
    for x in st["cats"]:
        x["used"] = x["key"] in used_cats
    for x in st["kinds"]:
        x["used"] = x["key"] in used_kinds
    return dict(st, promos=promos, delivery=dv, theme=get_theme(), is_owner=me["id"] in core.OWNER_IDS, shop_name=core.SHOP_NAME, statuses=core.STATUSES)


class NameIn(BaseModel):
    key: str = Field(default="", max_length=20)
    uz: str = Field(default="", max_length=40)
    ru: str = Field(default="", max_length=40)


def _names(items, prefix, max_items):
    out, seen = [], set()
    if len(items) > max_items:
        raise ApiError("too_many_items")
    for it in items:
        uz, ru = it.uz.strip(), it.ru.strip()
        if not uz and not ru:
            raise ApiError("name_required")
        key = it.key.strip() or prefix + uuid.uuid4().hex[:6]
        if key in seen:
            raise ApiError("duplicate")
        seen.add(key)
        out.append({"key": key, "uz": uz or ru, "ru": ru or uz})
    return out


@app.put("/api/admin/settings/cats")
async def admin_set_cats(body: list[NameIn], _=Depends(admin)):
    cats = _names(body, "c", 20)
    if not cats:
        raise ApiError("need_one")
    with conn() as c:
        keep = {x["key"] for x in cats}
        used = {r[0] for r in c.execute("SELECT DISTINCT cat FROM products")}
        if used - keep:
            raise ApiError("cat_in_use")
        core.set_setting(c, "cats", cats)
    return {"ok": True}


@app.put("/api/admin/settings/kinds")
async def admin_set_kinds(body: list[NameIn], _=Depends(admin)):
    with conn() as c:
        st = core.get_settings(c)
        builtin = {k["key"] for k in st["kinds"] if k["builtin"]}
        images = {k["key"]: k["image"] for k in st["kinds"]}
        kinds = _names(body, "k", 40)
        keys = {k["key"] for k in kinds}
        if builtin - keys:
            raise ApiError("builtin_kind")
        used = {r[0] for r in c.execute("SELECT DISTINCT kind FROM products")}
        if used - keys:
            raise ApiError("kind_in_use")
        core.set_setting(c, "kind_names", [k for k in kinds if k["key"] in builtin])
        core.set_setting(c, "custom_kinds", [dict(k, image=images.get(k["key"], "")) for k in kinds if k["key"] not in builtin])
    return {"ok": True}


@app.post("/api/admin/kinds/{key}/icon")
async def admin_kind_icon(key: str, file: UploadFile = File(...), _=Depends(admin)):
    with conn() as c:
        custom = [k for k in core.get_settings(c)["kinds"] if not k["builtin"]]
    if key not in {k["key"] for k in custom}:
        raise ApiError("builtin_kind")
    path = await save_image(file, "kind-" + key)
    with conn() as c:
        for k in custom:
            if k["key"] == key:
                k["image"] = path
        core.set_setting(c, "custom_kinds", [{x: k[x] for x in ("key", "uz", "ru", "image")} for k in custom])
    return {"image": path}


class PromoItem(BaseModel):
    code: str = Field(max_length=20)
    percent: int = Field(ge=1, le=90)
    min_sum: int = Field(default=0, ge=0, le=100_000_000)
    first_only: bool = True
    active: bool = True


@app.put("/api/admin/settings/promos")
async def admin_set_promos(body: list[PromoItem], _=Depends(admin)):
    if len(body) > 50:
        raise ApiError("too_many_items")
    seen = set()
    for p in body:
        p.code = p.code.strip().upper()
        if not (3 <= len(p.code) <= 20) or not all(ch.isalnum() and ch.isascii() for ch in p.code):
            raise ApiError("bad_promo")
        if p.code in seen:
            raise ApiError("duplicate")
        seen.add(p.code)
    with conn() as c:
        c.execute("DELETE FROM promos")
        for i, p in enumerate(body):
            c.execute("INSERT INTO promos(code, percent, first_only, active, pos, min_sum) VALUES(?,?,?,?,?,?)",
                      (p.code, p.percent, int(p.first_only), int(p.active), i, p.min_sum))
    return {"ok": True}


def _forget_orders(c, where, args):
    c.execute(f"INSERT OR IGNORE INTO seen_customers(tg_id) SELECT tg_id FROM orders WHERE {where} AND status!='cancelled'", args)
    return c.execute(f"DELETE FROM orders WHERE {where}", args).rowcount


@app.delete("/api/admin/orders/{no}")
async def admin_delete_order(no: int, _=Depends(admin)):
    with conn() as c:
        r = c.execute("SELECT status FROM orders WHERE id=?", (no - 10000,)).fetchone()
        if not r:
            raise HTTPException(404, "not_found")
        if r["status"] not in ("done", "cancelled"):
            raise ApiError("order_active")
        _forget_orders(c, "id=?", (no - 10000,))
    return {"ok": True}


class CleanupIn(BaseModel):
    status: Literal["done", "cancelled"]


@app.post("/api/admin/orders/cleanup")
async def admin_cleanup_orders(body: CleanupIn, _=Depends(admin)):
    with conn() as c:
        n = _forget_orders(c, "status=?", (body.status,))
    return {"deleted": n}


class ThemeIn(BaseModel):
    theme: Literal["stride", "classic"]


@app.put("/api/admin/settings/theme")
async def admin_set_theme(body: ThemeIn, _=Depends(admin)):
    with conn() as c:
        core.set_setting(c, "ui_theme", body.theme)
    return {"ok": True, "theme": body.theme}


class DeliveryIn(BaseModel):
    courier_on: bool
    pickup_on: bool
    courier_fee: int = Field(ge=0, le=10_000_000)
    free_from: int = Field(ge=0, le=100_000_000)
    time_uz: str = Field(default="", max_length=40)
    time_ru: str = Field(default="", max_length=40)


@app.put("/api/admin/settings/delivery")
async def admin_set_delivery(body: DeliveryIn, _=Depends(admin)):
    if not body.courier_on and not body.pickup_on:
        raise ApiError("need_delivery")
    with conn() as c:
        core.set_setting(c, "delivery", body.model_dump())
    return {"ok": True}


class SizesIn(BaseModel):
    sizes: list[str]


@app.put("/api/admin/settings/sizes")
async def admin_set_sizes(body: SizesIn, _=Depends(admin)):
    sizes = []
    for s in body.sizes:
        s = " ".join(s.split())
        if not s or len(s) > 12 or s.lower() == "std":
            raise ApiError("bad_size")
        if s not in sizes:
            sizes.append(s)
    if len(sizes) > 12:
        raise ApiError("too_many_items")
    with conn() as c:
        core.set_setting(c, "sizes", sizes)
    return {"ok": True}


@app.get("/api/admin/orders")
async def admin_orders(_=Depends(admin)):
    with conn() as c:
        rows = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 100").fetchall()
    return [order_dict(r) for r in rows]


class StatusIn(BaseModel):
    status: Literal["new", "accepted", "shipping", "done", "cancelled"]


@app.post("/api/admin/orders/{no}/status")
async def admin_set_status(no: int, body: StatusIn, bg: BackgroundTasks, _=Depends(admin)):
    with conn() as c:
        r = c.execute("SELECT * FROM orders WHERE id=?", (no - 10000,)).fetchone()
        if not r:
            raise HTTPException(404, "not_found")
        paid = 1 if (body.status == "done" and r["pay"] == "cash") else r["paid"]
        c.execute("UPDATE orders SET status=?, paid=? WHERE id=?", (body.status, paid, r["id"]))
        r2 = c.execute("SELECT * FROM orders WHERE id=?", (r["id"],)).fetchone()
    o = order_dict(r2)
    if body.status != r["status"]:
        bg.add_task(core.notify_customer, o, r["tg_id"], r["lang"], body.status)
    return o


class ProductIn(BaseModel):
    cat: str
    kind: str
    n: dict
    d: dict
    m: dict
    price: int = Field(ge=0, le=100_000_000)
    old: int = Field(default=0, ge=0, le=100_000_000)
    colors: list[str]
    sizes: list[str]
    out: list[str] = []
    extra: dict[str, int] = {}
    hot: int = 0
    active: bool = True


def check_product(p: ProductIn):
    with conn() as c:
        st = core.get_settings(c)
    if p.cat not in {x["key"] for x in st["cats"]} or p.kind not in {x["key"] for x in st["kinds"]}:
        raise ApiError("bad_product")
    p.colors = ["std"]
    p.sizes = [" ".join(s.split())[:12] for s in p.sizes if s.strip()][:12]
    if not p.sizes:
        raise ApiError("need_size")
    if "std" in p.sizes and len(p.sizes) > 1:
        p.sizes = [s for s in p.sizes if s != "std"]
    for k in ("n", "d", "m"):
        v = getattr(p, k)
        if not isinstance(v.get("uz", ""), str) or not isinstance(v.get("ru", ""), str):
            raise ApiError("bad_product")
    nu, nr = (p.n.get("uz") or "").strip(), (p.n.get("ru") or "").strip()
    if not nu and not nr:
        raise ApiError("name_required")
    p.n = {"uz": nu or nr, "ru": nr or nu}
    return {"cat": p.cat, "kind": p.kind, "n": {k: str(p.n.get(k, ""))[:100] for k in ("uz", "ru")},
            "d": {k: str(p.d.get(k, ""))[:400] for k in ("uz", "ru")}, "m": {k: str(p.m.get(k, ""))[:150] for k in ("uz", "ru")},
            "price": p.price, "old": p.old, "colors": p.colors, "sizes": p.sizes,
            "out": [s for s in p.out if s in p.sizes],
            "extra": {k: max(0, min(int(v), 10_000_000)) for k, v in p.extra.items() if k in p.sizes}, "hot": p.hot, "active": p.active}


@app.get("/api/admin/products")
async def admin_products(_=Depends(admin)):
    with conn() as c:
        rows = c.execute("SELECT * FROM products ORDER BY id").fetchall()
    return [product_dict(r) for r in rows]


@app.post("/api/admin/products")
async def admin_add_product(body: ProductIn, _=Depends(admin)):
    with conn() as c:
        pid = core.put_product(c, None, check_product(body))
        return product_dict(c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone())


@app.put("/api/admin/products/{pid}")
async def admin_edit_product(pid: int, body: ProductIn, _=Depends(admin)):
    with conn() as c:
        if not c.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "not_found")
        core.put_product(c, pid, check_product(body))
        return product_dict(c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone())


@app.delete("/api/admin/products/{pid}")
async def admin_delete_product(pid: int, _=Depends(admin)):
    """Delete a product for good. Past orders keep their own copy of name and price."""
    with conn() as c:
        r = c.execute("SELECT image FROM products WHERE id=?", (pid,)).fetchone()
        if not r:
            raise HTTPException(404, "not_found")
        c.execute("DELETE FROM products WHERE id=?", (pid,))
    img = r["image"] or ""
    if img.startswith("/img/"):
        try:
            os.remove(os.path.join(core.IMG_DIR, os.path.basename(img)))
        except OSError:
            pass
    return {"ok": True}


async def save_image(file: UploadFile, prefix: str):
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(file.content_type or "")
    if not ext:
        raise ApiError("bad_image")
    data = await file.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise ApiError("image_too_big")
    name = f"{prefix}-{uuid.uuid4().hex[:8]}.{ext}"
    with open(os.path.join(core.IMG_DIR, name), "wb") as fh:
        fh.write(data)
    return f"/img/{name}"


@app.post("/api/admin/products/{pid}/image")
async def admin_image(pid: int, file: UploadFile = File(...), _=Depends(admin)):
    with conn() as c:
        if not c.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "not_found")
    path = await save_image(file, str(pid))
    with conn() as c:
        c.execute("UPDATE products SET image=? WHERE id=?", (path, pid))
    return {"image": path}


@app.delete("/api/admin/products/{pid}/image")
async def admin_image_remove(pid: int, _=Depends(admin)):
    with conn() as c:
        c.execute("UPDATE products SET image='' WHERE id=?", (pid,))
    return {"ok": True}


# ---------- admin: broadcasts (news to bot users) ----------
AUDIENCES = {
    "all": "1=1",
    "buyers": "u.tg_id IN (SELECT tg_id FROM orders)",
    "nonbuyers": "u.tg_id NOT IN (SELECT tg_id FROM orders)",
    "new7": "u.first_seen >= :week",
    "idle30": "u.last_seen < :month",
}
BTN_TEXT = {"uz": "☕ Menyuni ochish", "ru": "☕ Открыть меню"}
_bc_tasks = {}


def _aud_where(aud):
    return f"u.blocked=0 AND ({AUDIENCES[aud]})"


def _aud_params():
    now = int(time.time())
    return {"week": now - 7 * 86400, "month": now - 30 * 86400}


def _bc_dict(r):
    d = dict(r)
    d.pop("by_id", None)
    return d


def _bc_payload(b, lang, photo=None):
    """Telegram method + arguments for one recipient."""
    ru = (lang or "").lower().startswith("ru")
    text = (b["text_ru"] if ru and b["text_ru"] else b["text_uz"]).strip()
    kb = {"inline_keyboard": [[{"text": BTN_TEXT["ru" if ru else "uz"], "web_app": {"url": core.BASE_URL}}]]} if b["button"] and core.BASE_URL else None
    args = {}
    if kb:
        args["reply_markup"] = kb
    if b["image"]:
        return "sendPhoto", dict(args, photo=photo or (core.BASE_URL + b["image"]), caption=text)
    return "sendMessage", dict(args, text=text, link_preview_options={"is_disabled": True})


async def _send_one(cl, method, payload):
    """Returns ('ok', response) | ('blocked', None) | ('failed', None). Waits when Telegram asks to slow down."""
    for _ in range(3):
        try:
            r = (await cl.post(f"https://api.telegram.org/bot{core.BOT_TOKEN}/{method}", json=payload)).json()
        except Exception:
            await asyncio.sleep(2)
            continue
        if r.get("ok"):
            return "ok", r
        code = r.get("error_code")
        if code == 429:
            await asyncio.sleep(int((r.get("parameters") or {}).get("retry_after", 3)) + 1)
            continue
        if code == 403 or "chat not found" in (r.get("description") or "").lower():
            return "blocked", None
        return "failed", None
    return "failed", None


async def _run_broadcast(bid):
    import httpx
    photo = None
    async with httpx.AsyncClient(timeout=20) as cl:
        while True:
            with conn() as c:
                b = c.execute("SELECT * FROM broadcasts WHERE id=?", (bid,)).fetchone()
                if not b or b["status"] != "sending":
                    return
                batch = c.execute(f"SELECT u.tg_id, u.lang FROM users u WHERE {_aud_where(b['audience'])} AND u.tg_id > :cur ORDER BY u.tg_id LIMIT 50",
                                  dict(_aud_params(), cur=b["cursor"])).fetchall()
            if not batch:
                with conn() as c:
                    c.execute("UPDATE broadcasts SET status='done', finished=? WHERE id=? AND status='sending'", (int(time.time()), bid))
                return
            for u in batch:
                with conn() as c:
                    if c.execute("SELECT status FROM broadcasts WHERE id=?", (bid,)).fetchone()[0] != "sending":
                        return
                method, payload = _bc_payload(b, u["lang"], photo)
                payload["chat_id"] = u["tg_id"]
                res, r = await _send_one(cl, method, payload) if not core.TG_DISABLED else ("ok", None)
                if res == "ok" and b["image"] and not photo and r:
                    try:
                        photo = r["result"]["photo"][-1]["file_id"]  # reuse the uploaded photo for everyone else
                    except (KeyError, IndexError, TypeError):
                        pass
                col = {"ok": "sent", "blocked": "blocked", "failed": "failed"}[res]
                with conn() as c:
                    c.execute(f"UPDATE broadcasts SET {col}={col}+1, cursor=? WHERE id=?", (u["tg_id"], bid))
                    if res == "blocked":
                        c.execute("UPDATE users SET blocked=1 WHERE tg_id=?", (u["tg_id"],))
                await asyncio.sleep(0.05)  # ~20 messages a second, under Telegram's limit


def _start_broadcast(bid):
    t = _bc_tasks.get(bid)
    if t and not t.done():
        return
    _bc_tasks[bid] = asyncio.create_task(_run_broadcast(bid))


@app.get("/api/admin/broadcasts")
async def admin_broadcasts(_=Depends(admin)):
    with conn() as c:
        p = _aud_params()
        counts = {k: c.execute(f"SELECT COUNT(*) FROM users u WHERE {_aud_where(k)}", p).fetchone()[0] for k in AUDIENCES}
        rows = c.execute("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 20").fetchall()
    return {"counts": counts, "items": [_bc_dict(r) for r in rows]}


def _bc_validate(text_uz, text_ru, has_image):
    text_uz, text_ru = (text_uz or "").strip(), (text_ru or "").strip()
    if len(text_uz) < 2:
        raise ApiError("bc_empty")
    lim = 1024 if has_image else 4096
    if len(text_uz) > lim or len(text_ru) > lim:
        raise ApiError("bc_long", limit=lim)
    return text_uz, text_ru


@app.post("/api/admin/broadcasts")
async def admin_broadcast_create(text_uz: str = Form(""), text_ru: str = Form(""), audience: str = Form("all"),
                                 button: int = Form(1), test: int = Form(0), file: UploadFile | None = File(None), me=Depends(admin)):
    if audience not in AUDIENCES:
        raise ApiError("bad_audience")
    has_image = bool(file and file.filename)
    text_uz, text_ru = _bc_validate(text_uz, text_ru, has_image)
    image = await save_image(file, "news") if has_image else ""
    b = {"text_uz": text_uz, "text_ru": text_ru, "image": image, "button": 1 if button else 0}
    if test:
        import httpx
        async with httpx.AsyncClient(timeout=20) as cl:
            res = "ok"
            for lang in (["uz", "ru"] if text_ru else ["uz"]):
                method, payload = _bc_payload(b, lang)
                payload["chat_id"] = me["id"]
                if core.TG_DISABLED:
                    continue
                res, _r = await _send_one(cl, method, payload)
                if res != "ok":
                    break
        if image:
            try:
                os.remove(os.path.join(core.IMG_DIR, os.path.basename(image)))
            except OSError:
                pass
        if res != "ok":
            raise ApiError("bc_test_failed")
        return {"ok": True, "test": True}
    with conn() as c:
        if c.execute("SELECT 1 FROM broadcasts WHERE status='sending'").fetchone():
            raise ApiError("bc_busy")
        total = c.execute(f"SELECT COUNT(*) FROM users u WHERE {_aud_where(audience)}", _aud_params()).fetchone()[0]
        if not total:
            raise ApiError("bc_nobody")
        cur = c.execute("INSERT INTO broadcasts(created, by_id, text_uz, text_ru, image, button, audience, total) VALUES(?,?,?,?,?,?,?,?)",
                        (int(time.time()), me["id"], text_uz, text_ru, image, b["button"], audience, total))
        bid = cur.lastrowid
        r = c.execute("SELECT * FROM broadcasts WHERE id=?", (bid,)).fetchone()
    _start_broadcast(bid)
    return _bc_dict(r)


@app.post("/api/admin/broadcasts/{bid}/stop")
async def admin_broadcast_stop(bid: int, _=Depends(admin)):
    with conn() as c:
        c.execute("UPDATE broadcasts SET status='stopped', finished=? WHERE id=? AND status='sending'", (int(time.time()), bid))
        r = c.execute("SELECT * FROM broadcasts WHERE id=?", (bid,)).fetchone()
    if not r:
        raise HTTPException(404, "not_found")
    return _bc_dict(r)


@app.delete("/api/admin/broadcasts/{bid}")
async def admin_broadcast_delete(bid: int, _=Depends(admin)):
    with conn() as c:
        r = c.execute("SELECT * FROM broadcasts WHERE id=?", (bid,)).fetchone()
        if not r:
            raise HTTPException(404, "not_found")
        if r["status"] == "sending":
            raise ApiError("bc_running")
        c.execute("DELETE FROM broadcasts WHERE id=?", (bid,))
    if r["image"]:
        try:
            os.remove(os.path.join(core.IMG_DIR, os.path.basename(r["image"])))
        except OSError:
            pass
    return {"ok": True}


# ---------- owner: bot users ----------
@app.get("/api/owner/users")
async def owner_users(_=Depends(owner)):
    now = int(time.time())
    day = now - 86400
    with conn() as c:
        rows = c.execute("""SELECT u.*, COUNT(o.id) AS orders, COALESCE(SUM(CASE WHEN o.status!='cancelled' THEN o.total END), 0) AS spent
            FROM users u LEFT JOIN orders o ON o.tg_id=u.tg_id GROUP BY u.tg_id ORDER BY u.last_seen DESC LIMIT 5000""").fetchall()
    users = [{"id": r["tg_id"], "username": r["username"], "first_name": r["first_name"], "last_name": r["last_name"],
              "lang": r["lang"], "premium": bool(r["premium"]), "phone": r["phone"], "phone_src": r["phone_src"],
              "first_seen": r["first_seen"], "last_seen": r["last_seen"], "started": bool(r["started"]),
              "opened_app": bool(r["opened_app"]), "blocked": bool(r["blocked"]), "orders": r["orders"], "spent": r["spent"]} for r in rows]
    stats = {
        "total": len(users),
        "active_day": sum(1 for u in users if (u["last_seen"] or 0) >= day),
        "active_week": sum(1 for u in users if (u["last_seen"] or 0) >= now - 7 * 86400),
        "new_week": sum(1 for u in users if (u["first_seen"] or 0) >= now - 7 * 86400),
        "with_phone": sum(1 for u in users if u["phone"]),
        "buyers": sum(1 for u in users if u["orders"]),
        "blocked": sum(1 for u in users if u["blocked"]),
    }
    return {"stats": stats, "users": users}


# ---------- Telegram bot webhook ----------
WELCOME = {
    "uz": ("{n}. Menyuni ochib, ichimlik va shirinliklarga buyurtma bering.", "Menyuni ochish"),
    "ru": ("{n}. Откройте меню и закажите напитки и десерты.", "Открыть меню"),
}


PHONE_ASK = {
    "uz": ("Buyurtma holati haqida bogʻlanishimiz uchun telefon raqamingizni yuborishingiz mumkin (ixtiyoriy).", "📱 Raqamni yuborish", "Rahmat, raqamingiz saqlandi."),
    "ru": ("Чтобы мы могли связаться с вами по заказу, можете отправить свой номер телефона (по желанию).", "📱 Отправить номер", "Спасибо, номер сохранён."),
}


async def handle_update(u):
    cm = u.get("my_chat_member")
    if cm:  # the user blocked or unblocked the bot
        who = cm.get("from") or {}
        st = ((cm.get("new_chat_member") or {}).get("status")) or ""
        if who.get("id") and (cm.get("chat") or {}).get("type") == "private":
            with conn() as c:
                core.track_user(c, who)
                c.execute("UPDATE users SET blocked=? WHERE tg_id=?", (1 if st == "kicked" else 0, who["id"]))
        return
    m = u.get("message") or {}
    chat = (m.get("chat") or {}).get("id")
    frm = m.get("from") or {}
    if not chat or not frm or frm.get("is_bot"):
        return
    text = (m.get("text") or "").strip()
    lang = "ru" if (frm.get("language_code") or "").startswith("ru") else "uz"
    contact = m.get("contact")
    with conn() as c:
        if contact and contact.get("user_id") == frm.get("id"):
            num = contact.get("phone_number") or ""
            core.track_user(c, frm, "bot", ("+" + num) if num and not num.startswith("+") else num, "telegram")
        else:
            core.track_user(c, frm, "bot")
        has_phone = bool(c.execute("SELECT 1 FROM users WHERE tg_id=? AND phone_src='telegram'", (frm["id"],)).fetchone())
    if contact:
        if contact.get("user_id") == frm.get("id"):
            await core.tg("sendMessage", chat_id=chat, text=PHONE_ASK[lang][2], reply_markup={"remove_keyboard": True})
        return
    if text.startswith("/users") and frm.get("id") in core.OWNER_IDS:
        await core.tg("sendMessage", chat_id=chat, text="Клиенты бота " + core.SHOP_NAME,
                      reply_markup={"inline_keyboard": [[{"text": "Открыть панель клиентов", "web_app": {"url": core.BASE_URL + "/owner"}}]]})
        return
    if text.startswith("/id"):
        await core.tg("sendMessage", chat_id=chat, text=f"Telegram ID: {frm.get('id')}")
    elif text.startswith("/admin") and frm.get("id") in core.ADMIN_IDS:
        await core.tg("sendMessage", chat_id=chat, text="Админ-панель " + core.SHOP_NAME,
                      reply_markup={"inline_keyboard": [[{"text": "Открыть админку", "web_app": {"url": core.BASE_URL + "/admin"}}]]})
    else:
        msg, btn = WELCOME[lang]
        msg = msg.format(n=core.SHOP_NAME)
        await core.tg("sendMessage", chat_id=chat, text=msg,
                      reply_markup={"inline_keyboard": [[{"text": btn, "web_app": {"url": core.BASE_URL}}]]})
        if text.startswith("/start") and not has_phone:
            ask, label, _ = PHONE_ASK[lang]
            await core.tg("sendMessage", chat_id=chat, text=ask,
                          reply_markup={"keyboard": [[{"text": label, "request_contact": True}]], "resize_keyboard": True, "one_time_keyboard": True})


@app.post("/api/tg/webhook/{secret}")
async def tg_webhook(secret: str, request: Request, bg: BackgroundTasks,
                     x_telegram_bot_api_secret_token: str = Header(default="")):
    if not (hmac.compare_digest(secret, core.WEBHOOK_SECRET) and hmac.compare_digest(x_telegram_bot_api_secret_token, core.WEBHOOK_SECRET)):
        raise HTTPException(403, "forbidden")
    bg.add_task(handle_update, await request.json())
    return {"ok": True}
