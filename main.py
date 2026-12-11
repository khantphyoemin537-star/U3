"""BOD UNLIMITED SHOP — ONE-FILE backend: Mini App API + shop bot + card photos.

Render:   Build  pip install -r requirements.txt
          Start  uvicorn main:app --host 0.0.0.0 --port $PORT
Layout:   main.py · requirements.txt · .env (local only) · frontend/index.html
Sections: config · rules · purchase rules (port of main.py /buy) · auth · database · shop · social (harem/ranks)
          · card photos · shop bot · web API
Needs MongoDB transactions (replica set — MongoDB Atlas is one) for VLT purchases and Owner grants; see /health.
"""
import asyncio
import hashlib
import hmac
import html
import io
import json
import math
import os
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern
from telethon import Button, TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import InputPeerChannel

# ==========================================================================
# CONFIG  (environment variables; a local .env file is read if present)
# ==========================================================================
HERE = Path(__file__).resolve().parent


def _load_dotenv():
    p = HERE / ".env"
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()


def _env(name, default=None):
    return os.environ.get(name, default)


class CFG:                                    # filled by load_config() at boot, never at import time
    BOT_TOKEN, API_HASH, MONGO_URI, DB_NAME, OWNER_USERNAME, WEBAPP_URL = "", "", "", "telegram_bot", "", ""
    API_ID, OWNER_ID, STORAGE_GROUP = 0, 0, 0
    FORCE_SUB_CHAT_ID, EXCLUSIVE_CHANNEL_ID = 0, 0          # main.py FORCE_SUB_CHAT_ID / EXCLUSIVE_CHANNEL_ID (same env names)
    FORCE_SUB_LINK, EXCLUSIVE_CHANNEL_LINK = "", ""
    ADMIN_IDS = set()
    DEV_MODE = False


STATE = {"ready": False, "error": "starting"}
REQUIRED = ["BOT_TOKEN", "API_ID", "API_HASH", "MONGO_URI", "OWNER_ID", "SPECIFIC_CONTROL_GROUP", "WEBAPP_URL"]


def load_config():
    missing = [k for k in REQUIRED if not _env(k)]
    if missing:
        raise RuntimeError("Missing environment variable(s): " + ", ".join(missing))
    CFG.BOT_TOKEN, CFG.API_HASH, CFG.MONGO_URI = _env("BOT_TOKEN"), _env("API_HASH"), _env("MONGO_URI")
    CFG.API_ID, CFG.OWNER_ID, CFG.STORAGE_GROUP = int(_env("API_ID")), int(_env("OWNER_ID")), int(_env("SPECIFIC_CONTROL_GROUP"))
    CFG.DB_NAME = _env("DB_NAME", "telegram_bot")
    CFG.ADMIN_IDS = {int(x) for x in _env("ADMIN_IDS", "").replace(" ", "").split(",") if x}
    CFG.OWNER_USERNAME = _env("OWNER_USERNAME", "").lstrip("@")
    CFG.WEBAPP_URL = _env("WEBAPP_URL").rstrip("/")
    # Same env names and defaults as main.py, so the same values on both services keep the two gates identical.
    CFG.FORCE_SUB_CHAT_ID = int(_env("FORCE_SUB_CHAT_ID", "-1004478099253"))
    CFG.EXCLUSIVE_CHANNEL_ID = int(_env("EXCLUSIVE_CHANNEL_ID", "-1003993656371"))
    CFG.FORCE_SUB_LINK = _env("FORCE_SUB_INVITE_LINK", "https://t.me/BODgram_SF")
    CFG.EXCLUSIVE_CHANNEL_LINK = _env("EXCLUSIVE_CHANNEL_LINK", "https://t.me/+HS5dUIm-7J04Nzc1")
    CFG.DEV_MODE = _env("DEV_MODE", "0") == "1"      # lets a browser call the API with X-Dev-User. NEVER in production.


# --- Telegram Bot API over plain HTTPS: works with any Telethon version and needs no cached user entity ---
def _tg_api_sync(method, payload):
    req = urllib.request.Request(f"https://api.telegram.org/bot{CFG.BOT_TOKEN}/{method}", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:                      # 4xx carries a JSON explanation
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "description": f"HTTP {e.code}"}


async def tg_api(method, payload):
    return await asyncio.to_thread(_tg_api_sync, method, payload)


# ==========================================================================
# DATABASE  (same MongoDB as the main bot; the client is created at boot, after the event loop exists)
# ==========================================================================
db = SimpleNamespace()


def init_db():
    if getattr(db, "users", None) is not None:
        return
    db.mongo = AsyncIOMotorClient(CFG.MONGO_URI, maxPoolSize=10)
    d = db.mongo[CFG.DB_NAME]
    db.users, db.chars, db.ea_cards = d["users_catcher_data"], d["characters_base_data"], d["exclusive_limited_cards"]
    db.settings, db.vlt_market, db.gban = d["bot_settings"], d["vlt_market"], d["global_bans"]      # read only
    db.gwarn, db.verif = d["global_warns"], d["account_verification"]                                # read only (account gates)
    db.listings, db.orders, db.audit = d["shop_listings"], d["shop_orders"], d["shop_audit"]        # owned by the shop
    db.counters, db.meta = d["shop_counters"], d["shop_meta"]


async def ensure_indexes():
    await db.orders.create_index("idem", unique=True, partialFilterExpression={"idem": {"$type": "string"}})
    await db.orders.create_index([("user_id", 1), ("created_at", -1)])
    await db.orders.create_index([("status", 1), ("created_at", -1)])
    await db.audit.create_index([("at", -1)])


# ==========================================================================
# RULES — pure functions (mirror main.py: tiers, prices, points, harem grouping)
# ==========================================================================
RARITY_TIERS = ["ULTRA", "LEGEND", "MYTHIC", "EPIC", "INCREDIBLE", "GOLD", "RARE", "UNCOMMON", "COMMON"]
DISPLAY = {"ULTRA": "ULTRA", "LEGEND": "SUPREME", "MYTHIC": "CROSSVERSE", "EPIC": "DIVINE",
           "INCREDIBLE": "INCREDIBLE", "GOLD": "GOLDENMOON", "RARE": "RARE",
           "UNCOMMON": "UNCOMMON", "COMMON": "COMMON"}
DEFAULT_PRICE = {"ULTRA": 4800, "LEGEND": 3200, "MYTHIC": 2200, "EPIC": 1500, "INCREDIBLE": 1000,
                 "GOLD": 700, "RARE": 500, "UNCOMMON": 400, "COMMON": 300}
INQUIRY_TIERS = {"ULTRA", "LEGEND", "MYTHIC"}          # ULTRA / SUPREME / CROSSVERSE -> ask the Owner
EVENTS = {1: "Anime", 2: "Donghua", 3: "Film", 4: "Meme", 5: "Cartoon", 6: "Manga", 7: "Game", 8: "Live-Action"}

_pairs = {t: t for t in RARITY_TIERS}
_pairs.update({v.upper(): k for k, v in DISPLAY.items()})
_TOKENS = sorted(_pairs.items(), key=lambda kv: len(kv[0]), reverse=True)   # longest first: UNCOMMON before COMMON


def plain(s):
    """Fancy math-unicode ('𝖴𝖫𝖳𝖱𝖠 𝖭𝗈.𝟣') -> plain uppercase ASCII-ish text."""
    return unicodedata.normalize("NFKD", str(s or "")).upper()


def tier_of(doc):
    for src in (doc.get("rarity_tier"), doc.get("rarity")):
        p = plain(src)
        for token, tier in _TOKENS:
            if token in p:
                return tier
    return "OTHER"


def category_of(tier):
    return {"ULTRA": "ultra", "LEGEND": "supreme", "MYTHIC": "crossverse"}.get(tier, "rarity")


def norm_id(raw):
    s = str(raw or "").strip().upper()
    if s.isdigit():
        return "BOD" + str(int(s))
    if s.startswith("BOD") and s[3:].isdigit():
        return "BOD" + str(int(s[3:]))
    return s


def display_id(cid):
    s = str(cid)
    return s[3:].zfill(4) if s.upper().startswith("BOD") and s[3:].isdigit() else s


def hue_of(cid):
    return int(hashlib.md5(str(cid).encode()).hexdigest()[:4], 16) % 360


def _int(v, d=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def clean_value_overrides(values):
    """main.py load_card_value_overrides_cache(): the /setvalue bands, keeping only entries main.py itself would accept."""
    out = {}
    for key, v in (values or {}).items():
        tier, _, ev = str(key).partition(":")
        if tier not in RARITY_TIERS:
            continue
        if ev and (tier != "ULTRA" or not ev.isdigit() or int(ev) not in EVENTS):
            continue
        try:
            mn, mx = int(v["min"]), int(v["max"])
        except (KeyError, TypeError, ValueError):
            continue
        if mn < 1 or mx < mn:
            continue
        out[key] = {"min": mn, "max": mx}
    return out


def price_for(tier, event_no, overrides):
    """main.py vlt_price_for_char(): the MAX of the card's value band = the /buy auction's buy-now price.
    `overrides` must come from clean_value_overrides()."""
    ov = overrides.get(f"ULTRA:{event_no}") if tier == "ULTRA" and event_no is not None else None
    ov = ov or overrides.get(tier)
    return ov["max"] if ov else DEFAULT_PRICE.get(tier)


def card_view(doc, listing=None, overrides=None):
    cid = doc.get("char_id")
    tier = tier_of(doc)
    L = listing or {}
    ev = _int(doc.get("event_no"), None) if doc.get("event_no") not in (None, "") else None
    mode = L.get("mode") if L.get("mode") in ("fixed", "inquiry") else (
        "inquiry" if tier in INQUIRY_TIERS or tier == "OTHER" else "fixed")
    if tier in SHOW_NO_VLT_TIERS:                 # main.py never sells ULTRA / SUPREME for VLT -> always Owner inquiry
        mode = "inquiry"
    price = None
    if mode == "fixed":
        price = _int(L.get("price"), 0) if L.get("price") not in (None, "") else price_for(tier, ev, overrides or {})
        if not price:
            mode, price = "inquiry", None
    limit, sold = max(0, _int(L.get("limit"))), max(0, _int(L.get("sold")))
    msg = doc.get("storage_msg_id")
    ce = doc.get("custom_event")
    return {
        "id": cid, "num": display_id(cid), "name": doc.get("name") or cid, "series": doc.get("category") or "",
        "rarity": DISPLAY.get(tier, tier), "tier": tier, "cat": category_of(tier),
        "event": EVENTS.get(ev) or (ce if isinstance(ce, str) else ""), "event_no": ev,
        "mode": mode, "price": price, "limit": limit, "sold": sold,
        "left": max(0, limit - sold) if limit else None,
        "enabled": bool(L.get("enabled", True)), "featured": bool(L.get("featured", False)),
        "hue": hue_of(cid), "img": f"/img/{cid}?v={msg}" if msg else None,
        "_raw": doc.get("rarity") or "Unknown", "_msg": msg, "_ts": float(doc.get("created_at") or 0),
    }


def ea_view(doc, listing=None):
    L = listing or {}
    exid = doc.get("ex_id")
    limit, sold = max(0, _int(L.get("limit"))), max(0, _int(L.get("sold")))
    msg = doc.get("storage_msg_id")
    return {
        "id": exid, "num": exid, "name": doc.get("title") or exid, "series": "EA Exclusive", "rarity": "EA",
        "tier": "EA", "cat": "ea", "event": "", "event_no": None, "mode": "inquiry", "price": None,
        "limit": limit, "sold": sold, "left": max(0, limit - sold) if limit else None,
        "enabled": bool(L.get("enabled", True)), "featured": bool(L.get("featured", False)),
        "hue": hue_of(exid), "img": f"/img/{exid}?v={msg}" if msg else None, "note": doc.get("note") or "",
        "_raw": "EA", "_msg": msg, "_ts": float(doc.get("created_at") or 0),
    }


def public(card):
    return {k: v for k, v in card.items() if not k.startswith("_")}


def filter_cards(cards, cat="all", rarity=None, event=None, q="", sort="new"):
    out = [c for c in cards if c["enabled"]]
    if cat and cat != "all":
        out = [c for c in out if c["cat"] == cat]
    if rarity:
        out = [c for c in out if c["rarity"] == rarity.upper()]
    if event:
        out = [c for c in out if c["event_no"] == event]
    q = (q or "").strip().casefold()
    if q:
        out = [c for c in out if q in c["name"].casefold() or q in c["series"].casefold() or q == c["num"].casefold()]
    if sort in ("lo", "hi"):
        out.sort(key=lambda c: (c["price"] is None, c["price"] or 0 if sort == "lo" else -(c["price"] or 0)))
    else:
        out.sort(key=lambda c: (c["featured"], c["_ts"], _int(c["_msg"])), reverse=True)
    return out


# ------------------------------------------------------------------ Collector Points / titles (mirror main.py)
POINTS_DEFAULT = {"ULTRA": 2000, "LEGEND": 1500, "MYTHIC": 300, "EPIC": 120, "INCREDIBLE": 50, "GOLD": 20,
                  "RARE": 8, "UNCOMMON": 3, "COMMON": 1}
EA_POINTS_DEFAULT = {"owner": 3500, "co_owner": 3000}
TITLES = [(0, "🌱", "Rookie Collector"), (50, "📘", "Collector"), (300, "🥉", "Elite Collector"),
          (1000, "🥈", "Master Collector"), (3000, "🥇", "Grandmaster Collector"), (8000, "💎", "Epic Collector"),
          (20000, "🔥", "Legend Collector"), (50000, "👑", "Mega Collector"), (120000, "🌌", "Mythical Glory")]
# main.py VLT_RATE_CENTER / VLT_RATE_BAND / VLT_SELL_RATIO — same env names, same maths (round(center * (1 -/+ band), 2)), so the band can
# never drift from main.py again. Set the same three values on both services if main.py's are not the defaults.
VLT_CENTER = float(_env("VLT_RATE_CENTER", "56.67"))
_VLT_BAND = float(_env("VLT_RATE_BAND", "0.07"))
VLT_MIN, VLT_MAX = round(VLT_CENTER * (1 - _VLT_BAND), 2), round(VLT_CENTER * (1 + _VLT_BAND), 2)
SELL_RATIO = float(_env("VLT_SELL_RATIO", "0.90"))


def title_for(points):
    idx = 0
    for i, (need, _, _) in enumerate(TITLES):
        if points >= need:
            idx = i
    nxt = TITLES[idx + 1][0] if idx + 1 < len(TITLES) else None
    return {"emoji": TITLES[idx][1], "title": TITLES[idx][2], "next_at": nxt}


def parse_point_overrides(doc):
    """bot_settings {_id:'collector_points'} -> ({tier: pts}, {'owner'/'co_owner': pts}). Tolerant of the exact doc shape."""
    doc = doc or {}
    src = doc.get("tiers") or doc.get("values") or doc.get("points") or doc
    ok = lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1_000_000   # main.py: int, 0..1,000,000 — anything else is ignored
    tiers = {k: v for k, v in src.items() if k in RARITY_TIERS and ok(v)}
    ea = {k: v for k, v in (doc.get("ea") or {}).items() if k in EA_POINTS_DEFAULT and ok(v)}
    return tiers, ea


def harem_points(entries, table):
    return sum(table.get(tier_of({"rarity": e.get("rarity")}), 0) for e in entries)


def group_harem(entries, cards_by_id):
    """harem entries (one per copy) -> one row per character with a copy count."""
    g = {}
    for e in entries:
        cid = e.get("char_id")
        if not cid:
            continue
        x = g.setdefault(cid, {"count": 0, "last": 0.0, "first": None, "raw": e.get("rarity")})
        ts = float(e.get("caught_date") or 0)
        x["count"] += 1
        x["last"] = max(x["last"], ts)
        x["first"] = ts if x["first"] is None else min(x["first"], ts)
    out = []
    for cid, x in g.items():
        c = cards_by_id.get(cid)
        if c:
            row = public(c)
        else:                                            # card was deleted from the roster: still show the copy
            t = tier_of({"rarity": x["raw"]})
            row = {"id": cid, "num": display_id(cid), "name": "(ဖျက်ပြီးသား Card)", "series": "", "rarity": DISPLAY.get(t, t),
                   "tier": t, "cat": category_of(t), "event": "", "event_no": None, "hue": hue_of(cid), "img": None,
                   "mode": "inquiry", "price": None, "limit": 0, "sold": 0, "left": None, "enabled": False, "featured": False}
        row.update(count=x["count"], last=x["last"], first=x["first"])
        out.append(row)
    return out


def filter_harem(items, rarity=None, event=None, q="", sort="rarity"):
    out = list(items)
    if rarity:
        out = [c for c in out if c["rarity"] == rarity.upper()]
    if event:
        out = [c for c in out if c.get("event_no") == event]
    q = (q or "").strip().casefold()
    if q:
        out = [c for c in out if q in c["name"].casefold() or q in c["series"].casefold() or q == c["num"].casefold()]
    order = {t: i for i, t in enumerate(RARITY_TIERS)}
    if sort == "new":
        out.sort(key=lambda c: -c["last"])
    elif sort == "count":
        out.sort(key=lambda c: (-c["count"], c["name"].casefold()))
    elif sort == "name":
        out.sort(key=lambda c: c["name"].casefold())
    else:
        out.sort(key=lambda c: (order.get(c["tier"], 99), -c["last"]))
    return out


# ==========================================================================
# PURCHASE RULES — a port of main.py's /buy rules. main.py is the SOURCE OF TRUTH:
#   purchase_blocker()      = _star_shop_blocker()  (same checks, same order, same Owner exemption)
#   purchase_user_update()  = the buyer-side writes of execute_star_shop_purchase()
#                             (harem copy, total_caught, daily / lifetime / weekly counters,
#                              star_spent_today + the 1-day VIP auto-grant)
#   account_block()         = the gates main.py runs before ANY command (/gban, /gwarn, frozen account)
# When a number or a check changes in main.py, change it here too — each constant names its twin.
# Both functions are pure (no I/O) so they can be tested without a database.
# ==========================================================================
YANGON = timezone(timedelta(hours=6, minutes=30))      # main.py TZ = Asia/Yangon (fixed +06:30, no DST)
SHOW_NO_VLT_TIERS = {"ULTRA", "LEGEND"}                # main.py SHOW_NO_VLT_TIERS: never sold for VLT (Owner exempt)
DISABLED_BUY_TIERS_DEFAULT = {"ULTRA"}                 # main.py _cached_disabled_buy_tiers start value (/buytoggle, bot_settings "disabled_buy_tiers")
DAILY_BUY_LIMIT = 30                                   # main.py DAILY_BUY_LIMIT
LIFETIME_BUY_PER_CHAR_LIMIT = 1                        # main.py LIFETIME_BUY_PER_CHAR_LIMIT
TOP_RARITY_WEEKLY_TIERS = {"ULTRA", "LEGEND", "MYTHIC"}  # main.py TOP_RARITY_WEEKLY_TIERS
TOP_RARITY_WEEKLY_BUY_LIMIT = 2                        # main.py TOP_RARITY_WEEKLY_BUY_LIMIT (combined, rolling week)
TOP_RARITY_WEEK_SECONDS = 7 * 86400                    # main.py TOP_RARITY_WEEK_SECONDS
NEW_CARD_PROTECTION_SECONDS = 86400                    # main.py NEW_CARD_PROTECTION_SECONDS
VIP_AUTO_STAR_THRESHOLD = 100                          # main.py VIP_AUTO_STAR_THRESHOLD (💠 spent on /buy in one Yangon day)
VIP_AUTO_GRANT_DAYS = 1                                # main.py VIP_AUTO_GRANT_DAYS


def yangon_day(ts):
    return datetime.fromtimestamp(ts, YANGON).strftime("%Y-%m-%d")


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _tier_label(tier):
    num = RARITY_TIERS.index(tier) + 1 if tier in RARITY_TIERS else "?"
    return f"{DISPLAY.get(tier, tier)} (No.{num})"


def purchase_blocker(buyer_id, owner_id, char_doc, user_doc, disabled_tiers, ts):
    """main.py _star_shop_blocker(). None = buyer may buy char_doc now, else (code, plain-text Myanmar message).
    char_doc / user_doc are the raw characters_base_data / users_catcher_data documents."""
    if buyer_id == owner_id:                           # main.py: the Owner is exempt from every check below
        return None
    tier = char_doc.get("rarity_tier")
    name = char_doc.get("name") or char_doc.get("char_id") or "?"
    if tier in SHOW_NO_VLT_TIERS:
        return "top_tier", (f"{_tier_label(tier)} ကို VLT ဖြင့် မရောင်းပါ။ Owner ထံ ဈေးစုံစမ်းပြီး ဝယ်ပါ "
                            f"(သို့) collector အချင်းချင်းဆီက ပြန်ဝယ်ပါ။")
    if tier in disabled_tiers:
        return "tier_closed", (f"{_tier_label(tier)} ကို Owner Shop ကနေ ခဏပိတ်ထားပါတယ် — အရောင်းကုန်နေပါတယ်။ "
                               f"Spawn ကနေပဲ ဖမ်းလို့ရပါမယ်။ ဝယ်ချင်ရင် Owner ကို ဆက်သွယ်ပါ။")
    limit = char_doc.get("spawn_limit", 0)
    if limit and limit > 0 and _num(char_doc.get("spawn_count")) >= limit:
        return "catch_limit", (f"{name} ({DISPLAY.get(tier, tier)}) ရဲ့ Catch Limit ({limit}) ပြည့်ပြီး Locked ဖြစ်သွားပါပြီ။ "
                               f"Owner Shop ကနေရော Spawn ကနေရော ထပ်မရနိုင်တော့ပါ — /gift (သို့) /trade ဖြင့်သာ ရနိုင်ပါတော့မယ်။")
    age = ts - _num(char_doc.get("created_at"))
    if age < NEW_CARD_PROTECTION_SECONDS:
        hrs, rem = divmod(int(NEW_CARD_PROTECTION_SECONDS - age), 3600)
        return "new_card", (f"ဒီကတ်က အသစ်ထည့်ထားတာမို့ ပထမ 24 နာရီအတွင်း Owner Shop ကနေ မဝယ်ရသေးပါ။ "
                            f"Spawn ကနေပဲ ဖမ်းလို့ရပါမယ်။ ကျန်ချိန်: {hrs}h {rem // 60}m")
    u = user_doc or {}
    daily = _num(u.get("daily_buy_count")) if u.get("buy_date") == yangon_day(ts) else 0
    if daily >= DAILY_BUY_LIMIT:
        return "daily_limit", (f"ယနေ့အတွက် Owner Shop ဝယ်ယူခွင့် ပြည့်သွားပါပြီ (တစ်ရက်လျှင် {DAILY_BUY_LIMIT} ကြိမ်၊ "
                               f"Main Bot ရဲ့ /buy နဲ့ ပေါင်းရေတွက်ပါတယ်)။ မနက်ဖြန် ပြန်လာပါ။")
    if _num((u.get("lifetime_char_buys") or {}).get(char_doc.get("char_id"))) >= LIFETIME_BUY_PER_CHAR_LIMIT:
        return "lifetime_limit", (f"ဒီ Character ကို Owner Shop ကနေ တစ်သက်တာ {LIFETIME_BUY_PER_CHAR_LIMIT} ကြိမ်သာ "
                                  f"ဝယ်ခွင့်ရှိပြီး ပြည့်သွားပါပြီ။")
    if tier in TOP_RARITY_WEEKLY_TIERS:
        week_start = _num(u.get("top_rarity_week_start"))
        week_count = _num(u.get("top_rarity_buys_this_week"))
        if ts - week_start >= TOP_RARITY_WEEK_SECONDS:
            week_count = 0                             # rolling week has elapsed — fresh allowance
        if week_count >= TOP_RARITY_WEEKLY_BUY_LIMIT:
            reset_at = datetime.fromtimestamp(week_start + TOP_RARITY_WEEK_SECONDS, YANGON).strftime("%Y-%m-%d %H:%M")
            names = "/".join(DISPLAY[t] for t in RARITY_TIERS[:3])
            return "weekly_limit", (f"Rarity No.1–3 ({names}) ကို တစ်ပတ်လျှင် {TOP_RARITY_WEEKLY_BUY_LIMIT} ကတ် "
                                    f"ပေါင်းစပ်၍သာ ဝယ်နိုင်ပြီး ပြည့်သွားပါပြီ။ {reset_at} မှ ပြန်ဝယ်နိုင်ပါမယ်။")
    return None


def purchase_user_update(user_doc, char_doc, price, ts, is_owner):
    """The buyer-document writes of main.py execute_star_shop_purchase(), as ONE update (it runs inside a transaction,
    so values computed from the snapshot are safe). -> (update, new premium_until or None)."""
    cid = char_doc["char_id"]
    upd = {"$inc": {"vlt_balance": -price, "total_caught": 1},
           "$push": {"harem": {"char_id": cid, "caught_date": ts, "rarity": char_doc.get("rarity", "Unknown"),
                               "status": "vault"}}}
    if is_owner:                                       # main.py: the Owner's own purchases touch no counters and no VIP
        return upd, None
    u = user_doc or {}
    today = yangon_day(ts)
    s = {"buy_date": today,
         "daily_buy_count": (_num(u.get("daily_buy_count")) if u.get("buy_date") == today else 0) + 1}
    upd["$inc"][f"lifetime_char_buys.{cid}"] = 1
    if char_doc.get("rarity_tier") in TOP_RARITY_WEEKLY_TIERS:
        ws = u.get("top_rarity_week_start")
        if ws is None or _num(ws) <= ts - TOP_RARITY_WEEK_SECONDS:
            s.update(top_rarity_week_start=ts, top_rarity_buys_this_week=1)
        else:
            s["top_rarity_buys_this_week"] = _num(u.get("top_rarity_buys_this_week")) + 1
    # main.py _track_star_activity_and_maybe_grant_vip(buyer, "spent", price)
    if u.get("star_activity_date") != today:
        before = 0.0
        s.update(star_activity_date=today, star_bought_today=0.0)
    else:
        before = _num(u.get("star_spent_today"))
    s["star_spent_today"] = before + price
    vip_until = None
    if before < VIP_AUTO_STAR_THRESHOLD <= before + price:
        cur = _num(u.get("premium_until"))             # main.py grant_vip_days(): stacks on time still left
        vip_until = (cur if cur > ts else ts) + VIP_AUTO_GRANT_DAYS * 86400
        s["premium_until"] = vip_until
    upd["$set"] = s
    return upd, vip_until


def _fmt(x):
    return f"{float(x):,.2f}".rstrip("0").rstrip(".")


def insufficient_text(price, have):
    return f"VLT မလုံလောက်ပါ။ လိုအပ်: {_fmt(price)}💠 · လက်ရှိ: {_fmt(have)}💠 (Main Bot မှာ /buyvlt ဖြင့် ⭐ ကို 💠 လဲနိုင်ပါတယ်)"


# ==========================================================================
# AUTH — Telegram Mini App initData verification
# ==========================================================================
class AuthError(Exception):
    pass


def verify_init_data(init_data, bot_token, max_age=86400, now=None):
    if not init_data:
        raise AuthError("missing initData")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    got = pairs.pop("hash", None)
    if not got:
        raise AuthError("missing hash")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got):
        raise AuthError("bad signature")
    try:
        age = (now or time.time()) - int(pairs.get("auth_date", "0"))
    except ValueError:
        raise AuthError("bad auth_date")
    if age > max_age:
        raise AuthError("expired")
    try:
        user = json.loads(pairs.get("user", "{}"))
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError):
        raise AuthError("no user")
    name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or user.get("username") or str(uid)
    return {"id": uid, "name": name, "username": user.get("username")}


# ==========================================================================
# SHOP — catalog, atomic VLT purchase, orders, Owner grant
# ==========================================================================
TTL = float(_env("CATALOG_TTL", "20"))          # new characters appear in the shop within this many seconds
hooks = {"owner": None, "user": None}               # filled by bot.main (notify the Owner / a buyer)
_snap = {"t": 0.0, "cards": [], "by_id": {}, "ov": {}}
_lock = asyncio.Lock()
PROJ = {"_id": 0, "char_id": 1, "name": 1, "category": 1, "rarity": 1, "rarity_tier": 1,
        "event_no": 1, "custom_event": 1, "storage_msg_id": 1, "created_at": 1}
OPEN = ["PENDING", "VERIFYING", "PAID"]
MSG = {
    "insufficient": "Balance မလုံလောက်ပါ။",
    "sold_out": "ဤ Card ၏ Stock ကုန်သွားပါပြီ။",
    "error": "ဝယ်ယူမှု မအောင်မြင်ပါ။ ထပ်မံကြိုးစားပါ။",
    "not_found": "Card မတွေ့ပါ။",
    "disabled": "ဤ Card ကို လောလောဆယ် မရောင်းပါ။",
    "not_for_sale": "ဤ Card ကို Owner ထံ ဈေးမေးရပါမည်။",
    "frozen": "သင့် Account ကို Owner က ပိတ်ထားပါတယ်။ Owner ဖွင့်ပေးမှ ဝယ်နိုင်ပါမယ်။",
    "frozen_deadline": "သင့် Account ကို Verify မလုပ်ခဲ့လို့ ပိတ်ထားပါတယ်။ Main Bot မှာ /verify လုပ်ပြီးမှ ဝယ်နိုင်ပါမယ်။",
    "banned": "သင့် Account ကို Global Ban လုပ်ထားလို့ ဝယ်ယူ၍ မရပါ။",
    "warned": "သင့် Account ကို Global Warn ပေးထားလို့ ပိတ်ချိန်ကုန်မှ ဝယ်နိုင်ပါမယ်။",
    "unavailable": "Shop ဝယ်ယူမှုကို ခေတ္တ ပိတ်ထားပါတယ် (Database transaction မရနိုင်ပါ)။ Owner ကို အကြောင်းကြားပါ။",
}


def now():
    return time.time()


def err(code, message=None):
    return {"ok": False, "code": code, "message": message or MSG.get(code, code)}


async def _fire(kind, *args):
    fn = hooks.get(kind)
    if fn:
        try:
            await fn(*args)
        except Exception as e:                   # a failed notification must never break an order
            print(f"[shop] hook {kind} failed: {e!r}")


# ---------------------------------------------------------------- catalog
async def snapshot(force=False):
    if not force and _snap["cards"] and now() - _snap["t"] < TTL:
        return _snap
    async with _lock:
        if not force and _snap["cards"] and now() - _snap["t"] < TTL:
            return _snap
        chars = await db.chars.find({}, PROJ).to_list(None)
        ls = {d["_id"]: d async for d in db.listings.find({})}
        ov = clean_value_overrides(((await db.settings.find_one({"_id": "card_value_overrides"})) or {}).get("values"))
        cards = [card_view(c, ls.get(c["char_id"]), ov) for c in chars if c.get("char_id")]
        _snap.update(t=now(), cards=cards, by_id={c["id"]: c for c in cards}, ov=ov)
        return _snap


def invalidate():
    _snap["t"] = 0.0


async def get_card(raw_id):
    """Fresh (uncached) view of one card, normal or EA."""
    cid = norm_id(raw_id)
    L = await db.listings.find_one({"_id": cid})
    if cid.startswith("EA"):
        doc = await db.ea_cards.find_one({"ex_id": cid})
        return ea_view(doc, L) if doc else None
    doc = await db.chars.find_one({"char_id": cid}, PROJ)
    if not doc:
        return None
    s = await snapshot()
    return card_view(doc, L, s["ov"])


async def lookup(raw_id):
    """Cached lookup (used by the image route)."""
    cid = norm_id(raw_id)
    if cid.startswith("EA"):
        return await get_card(cid)
    return (await snapshot())["by_id"].get(cid)


async def catalog(cat="all", rarity=None, event=None, q="", sort="new", page=1, per=24):
    s = await snapshot()
    items = filter_cards(s["cards"], cat, rarity, event, q, sort)
    per, page = max(1, min(per, 48)), max(1, page)
    return {"items": [public(c) for c in items[(page - 1) * per: page * per]],
            "total": len(items), "page": page, "pages": (len(items) + per - 1) // per}


async def ea_list():
    ls = {d["_id"]: d async for d in db.listings.find({"_id": {"$regex": "^EA"}})}
    docs = await db.ea_cards.find({}).sort("created_at", -1).to_list(200)
    cards = [ea_view(d, ls.get(d.get("ex_id"))) for d in docs if d.get("ex_id")]
    return [public(c) for c in cards if c["enabled"]]


async def event_counts():
    s = await snapshot()
    n = Counter(c["event_no"] for c in s["cards"] if c["enabled"] and c["event_no"])
    return [{"no": k, "name": v, "count": n.get(k, 0)} for k, v in EVENTS.items()]


# ---------------------------------------------------------------- wallet / profile
async def wallet(uid):
    d = await db.users.find_one({"user_id": uid}, {"vlt_balance": 1, "star_balance": 1, "scrap_count": 1}) or {}
    agg = await db.users.aggregate([
        {"$match": {"user_id": uid}},
        {"$project": {"_id": 0, "n": {"$size": {"$ifNull": ["$harem", []]}},
                      "u": {"$size": {"$setUnion": [{"$map": {"input": {"$ifNull": ["$harem", []]},
                                                               "as": "h", "in": "$$h.char_id"}}, []]}}}}]).to_list(1)
    a = agg[0] if agg else {}
    return {"vlt": round(float(d.get("vlt_balance") or 0), 2), "star": round(float(d.get("star_balance") or 0), 2),
            "chars": a.get("n", 0), "unique": a.get("u", 0),
            "scrap": int(d.get("scrap_count") or 0)}      # NOTE: main.py has no scrap counter yet -> see README


# ---------------------------------------------------------------- transactions + account gates
class Refuse(Exception):
    """Raised inside a purchase transaction to abort it (nothing is written) and answer the player."""
    def __init__(self, code, message=None):
        super().__init__(code)
        self.code, self.message = code, message


async def run_txn(fn):
    """Runs `await fn(session)` as ONE MongoDB transaction: every write inside commits together or not at all.
    Motor retries the whole function on a write conflict (someone changed a document it read) — so every rule
    is re-checked against fresh data, and two requests can never both pass a limit only one of them fits in."""
    async with await db.mongo.start_session() as s:
        return await s.with_transaction(fn, read_concern=ReadConcern("snapshot"), write_concern=WriteConcern("majority"))


async def check_transactions():
    """Boot probe. Transactions need a replica set (MongoDB Atlas always is one); a standalone server can't do them."""
    async def probe(s):
        await db.meta.update_one({"_id": "tx_probe"}, {"$set": {"at": now()}}, upsert=True, session=s)
    try:
        await db.meta.update_one({"_id": "tx_probe"}, {"$set": {"at": now()}}, upsert=True)   # collection exists before the probe
        await run_txn(probe)
        STATE.update(tx=True, tx_error=None)
    except Exception as e:
        STATE.update(tx=False, tx_error=f"{type(e).__name__}: {e}")
        print(f"[shop] MongoDB transactions unavailable -> VLT purchases and Owner grants are OFF: {STATE['tx_error']}")


async def account_block(uid):
    """main.py's gates in front of every command: gban_block_gate (/gban and /gwarn) and the frozen-account gate
    (account_verification). The Owner is exempt, as in main.py. None = allowed, else (code, message)."""
    if uid == CFG.OWNER_ID:
        return None
    t = now()
    async for b in db.gban.find({"user_id": uid, "active": True}, {"expires_at": 1}):
        exp = b.get("expires_at")
        if exp is None or exp > t:
            return "banned", MSG["banned"]
    if await db.gwarn.find_one({"user_id": uid, "expires_at": {"$gt": datetime.now(timezone.utc)}}, {"_id": 1}):
        return "warned", MSG["warned"]
    v = await db.verif.find_one({"_id": uid, "frozen": True}, {"freeze_reason": 1})
    if v:
        return "frozen", MSG["frozen_deadline"] if v.get("freeze_reason") == "deadline" else MSG["frozen"]
    return None


RECIPIENT_MSG = {
    "banned": "ဒီ user ကို Global Ban လုပ်ထားလို့ Card မပေးနိုင်ပါ (Main Bot rule — ပယ်ဖျက်ထားတဲ့ profile ပြန်မဆောက်မိအောင်)။",
    "warned": "ဒီ user ကို Global Warn ပေးထားလို့ ပိတ်ချိန်ကုန်မှ Card ပေးနိုင်ပါမယ်။",
    "frozen": "ဒီ user ရဲ့ Account ကို ပိတ်ထားလို့ (Verify မလုပ်ရသေး / Owner ပိတ်ထား) Card မပေးနိုင်ပါ။ Main Bot မှာ ဘယ်သူမှ ပို့လို့မရတဲ့ rule နဲ့ တူပါတယ်။",
}


async def recipient_block(uid):
    """main.py: gift_callback_handler refuses a globally banned receiver, and the verification gate refuses to send anything to a frozen
    account ('nobody can send them a card'). The same applies to every Owner grant here — and deliver_copy upserts, so without this
    check a grant would re-create the profile main.py erased on /gban. -> None, or an err() result worded for the Owner."""
    b = await account_block(uid)
    return err(b[0], RECIPIENT_MSG.get(b[0], b[1])) if b else None


async def disabled_buy_tiers(session=None):
    """main.py load_disabled_buy_tiers_cache(): the rarities /buytoggle closed. No document yet -> main.py's default (ULTRA)."""
    doc = await db.settings.find_one({"_id": "disabled_buy_tiers"}, session=session)
    if doc is not None and isinstance(doc.get("tiers"), list):
        return {t for t in doc["tiers"] if t in RARITY_TIERS}
    return set(DISABLED_BUY_TIERS_DEFAULT)


async def _purchase_check(uid, cid, price, session=None):
    """Every main.py rule + the balance, read fresh. -> (char_doc, user_doc, None) or (.., .., (code, message))."""
    char_doc = await db.chars.find_one({"char_id": cid}, session=session)
    if not char_doc:
        return None, None, ("not_found", MSG["not_found"])
    user_doc = await db.users.find_one({"user_id": uid}, session=session)
    blocked = purchase_blocker(uid, CFG.OWNER_ID, char_doc, user_doc, await disabled_buy_tiers(session), now())
    if blocked:
        return char_doc, user_doc, blocked
    have = _num((user_doc or {}).get("vlt_balance"))
    if have < price:
        return char_doc, user_doc, ("insufficient", insufficient_text(price, have))
    return char_doc, user_doc, None


# ---------------------------------------------------------------- stock (always inside a transaction)
async def take_stock(cid, s):
    """One unit of the shop's own stock for `cid`. Unlimited (limit 0) always succeeds; `sold` is counted either way.
    -> False when a limited card is sold out (nothing written)."""
    L = await db.listings.find_one({"_id": cid}, session=s)
    if L is None:
        await db.listings.insert_one({"_id": cid, "enabled": True, "limit": 0, "sold": 1}, session=s)
        return True
    limit, sold = max(0, _int(L.get("limit"))), max(0, _int(L.get("sold")))
    if limit and sold >= limit:
        return False
    await db.listings.update_one({"_id": cid}, {"$inc": {"sold": 1}}, session=s)
    return True


# ---------------------------------------------------------------- orders
def pub_order(o, owner=False):
    keys = ["status", "kind", "char_id", "name", "price", "quoted_price", "created_at", "updated_at", "delivered_at", "tx", "ea"]
    d = {k: o.get(k) for k in keys}
    d["id"] = o["_id"]
    if owner:
        d.update(user_id=o["user_id"], user_name=o.get("user_name"), username=o.get("username"), note=o.get("note", ""))
    return d


async def _next_order_id():
    d = await db.counters.find_one_and_update({"_id": "order"}, {"$inc": {"seq": 1}}, upsert=True,
                                              return_document=ReturnDocument.AFTER)
    return "BS" + str(d["seq"]).zfill(5)


def _order_doc(oid, user, card, kind, price, idem=None, note="", status="PENDING", by=None, **extra):
    t = now()
    return {"_id": oid, "user_id": user["id"], "user_name": user.get("name", ""),
            "username": user.get("username"), "char_id": card["id"], "name": card["name"], "ea": card["cat"] == "ea",
            "kind": kind, "price": price, "status": status, "note": note, "idem": idem,
            "created_at": t, "updated_at": t,
            "history": [{"s": status, "at": t, "by": user["id"] if by is None else by, "note": note}], **extra}


async def _create_order(user, card, kind, price, idem=None, note="", status="PENDING"):
    doc = _order_doc(await _next_order_id(), user, card, kind, price, idem, note, status)
    try:
        await db.orders.insert_one(doc)
    except DuplicateKeyError:
        return None
    return doc


async def _set_status(oid, status, by=None, note="", **extra):
    return await db.orders.find_one_and_update(
        {"_id": oid},
        {"$set": {"status": status, "updated_at": now(), **extra},
         "$push": {"history": {"s": status, "at": now(), "by": by, "note": note}}},
        return_document=ReturnDocument.AFTER)


async def _audit(admin, action, **kw):
    await db.audit.insert_one({"at": now(), "by": admin, "action": action, **kw})


def _tx(p):
    return f"{p}-{int(now() * 1000):X}"[:3] + f"{int(now() * 1000):X}"[-8:]


async def deliver_copy(uid, cid, s):
    """Exactly what main.py's /buy (and the Owner's /gift) does to put a fresh copy in a harem — inside transaction `s`,
    so the harem copy and the spawn_count (catch-limit) count are written together or not at all."""
    char_doc = await db.chars.find_one({"char_id": cid}, {"rarity": 1}, session=s)
    if not char_doc:
        raise Refuse("not_found")
    await db.users.update_one(
        {"user_id": uid},
        {"$inc": {"total_caught": 1},
         "$push": {"harem": {"char_id": cid, "caught_date": now(), "rarity": char_doc.get("rarity", "Unknown"), "status": "vault"}}},
        upsert=True, session=s)
    await db.chars.update_one({"char_id": cid}, {"$inc": {"spawn_count": 1}}, session=s)


async def _prior_result(prior, uid):
    return {"ok": prior["status"] == "DELIVERED", "code": prior["status"].lower(), "order": pub_order(prior),
            "wallet": await wallet(uid)}


# ---------------------------------------------------------------- buy with VLT (fixed-price cards)
async def buy_vlt(user, raw_id, request_id):
    """main.py execute_star_shop_purchase() at the card's fixed price (= the /buy auction's buy-now price), with every
    main.py rule, as ONE transaction: stock, VLT, harem copy, spawn_count, all counters, the Owner's VLT and the order
    commit together. A crash or error anywhere = nothing happened (no refund step needed, no half-delivered card)."""
    uid = user["id"]
    idem = f"{uid}:{request_id}"
    prior = await db.orders.find_one({"idem": idem})
    if prior:                                                   # double-tap / retry -> same result, no second charge
        return await _prior_result(prior, uid)
    if not STATE.get("tx"):
        return err("unavailable")
    card = await get_card(raw_id)
    if not card or card["cat"] == "ea":
        return err("not_found")
    if not card["enabled"]:
        return err("disabled")
    if card["mode"] != "fixed" or not card["price"]:
        return err("not_for_sale")
    blocked = await account_block(uid)
    if blocked:
        return err(*blocked)
    cid, price = card["id"], card["price"]
    _, _, refused = await _purchase_check(uid, cid, price)    # quick answer for the common refusals (no order number spent)
    if refused:
        return err(*refused)
    oid = await _next_order_id()
    out = {}

    async def txn(s):
        out.clear()
        if await db.orders.find_one({"idem": idem}, {"_id": 1}, session=s):
            raise Refuse("duplicate")
        L = await db.listings.find_one({"_id": cid}, {"enabled": 1}, session=s)
        if L is not None and not L.get("enabled", True):
            raise Refuse("disabled")
        char_doc, user_doc, refused_now = await _purchase_check(uid, cid, price, session=s)   # authoritative re-check
        if refused_now:
            raise Refuse(*refused_now)
        if not await take_stock(cid, s):
            raise Refuse("sold_out")
        t = now()
        upd, vip_until = purchase_user_update(user_doc, char_doc, price, t, uid == CFG.OWNER_ID)
        r = await db.users.update_one({"user_id": uid, "vlt_balance": {"$gte": price}}, upd, session=s)
        if r.modified_count != 1:
            raise Refuse("insufficient", insufficient_text(price, _num((user_doc or {}).get("vlt_balance"))))
        await db.chars.update_one({"char_id": cid}, {"$inc": {"spawn_count": 1}}, session=s)
        await db.users.update_one({"user_id": CFG.OWNER_ID}, {"$inc": {"vlt_balance": price}}, upsert=True, session=s)
        order = _order_doc(oid, user, card, "vlt", price, idem, "paid with VLT", "DELIVERED", delivered_at=t, tx=_tx("TX"))
        await db.orders.insert_one(order, session=s)
        out.update(order=order, vip_until=vip_until)

    try:
        await run_txn(txn)
    except Refuse as r:
        if r.code == "duplicate":
            return await _prior_result(await db.orders.find_one({"idem": idem}), uid)
        return err(r.code, r.message)
    except DuplicateKeyError:                                   # the same request committed a moment earlier
        prior = await db.orders.find_one({"idem": idem})
        return await _prior_result(prior, uid) if prior else err("error")
    except Exception as e:                                      # aborted -> nothing was written
        print(f"[shop] purchase {oid} aborted: {e!r}")
        return err("error")
    order = out["order"]
    await _fire("owner", order, True)                           # FYI line for the Owner
    if out.get("vip_until"):
        await _fire("user", uid, f"👑 💠 သုံးစွဲမှု များပြားလို့ Bot VIP Mode {VIP_AUTO_GRANT_DAYS} ရက် အပိုရရှိပါပြီ!")
    return {"ok": True, "code": "ok", "order": pub_order(order), "wallet": await wallet(uid),
            "vip_until": out.get("vip_until")}


# ---------------------------------------------------------------- price inquiry (Owner DM) orders
async def create_inquiry(user, raw_id, note="", request_id=""):
    uid = user["id"]
    blocked = await account_block(uid)
    if blocked:
        return err(*blocked)
    card = await get_card(raw_id)
    if not card:
        return err("not_found")
    if not card["enabled"]:
        return err("disabled")
    if card["mode"] != "inquiry":
        return err("not_for_sale", "ဤ Card ကို VLT ဖြင့် တိုက်ရိုက်ဝယ်နိုင်ပါသည်။")
    open_ = await db.orders.find_one({"user_id": uid, "char_id": card["id"], "kind": "inquiry", "status": {"$in": OPEN}})
    if open_:
        return {"ok": True, "code": "exists", "order": pub_order(open_)}
    order = await _create_order(user, card, "inquiry", None, f"{uid}:{request_id}" if request_id else None, note[:300])
    if not order:
        return err("error")
    await _fire("owner", order, False)
    return {"ok": True, "code": "ok", "order": pub_order(order)}


async def my_orders(uid):
    docs = await db.orders.find({"user_id": uid, "status": {"$ne": "CANCELLED"}}).sort("created_at", -1).to_list(100)
    return [pub_order(o) for o in docs]


# ---------------------------------------------------------------- Owner actions
async def owner_grant(oid, admin, force=False):
    """An Owner-approved order -> DELIVERED, in ONE transaction (stock + harem copy + spawn_count + order status).
    Like main.py's Owner /gift it skips the buyer caps; a double tap delivers once (the second sees DELIVERED)."""
    o = await db.orders.find_one({"_id": oid})
    if not o or o["status"] not in OPEN:
        return err("not_open", "Order မရှိပါ / ပြီးဆုံးပြီးသား။")
    blocked = await recipient_block(o["user_id"])
    if blocked:
        return blocked
    if o.get("ea"):                                             # EA transfer logic lives in the main bot -> manual step
        o2 = await db.orders.find_one_and_update(
            {"_id": oid, "status": {"$in": OPEN}},
            {"$set": {"status": "PAID", "updated_at": now()},
             "$push": {"history": {"s": "PAID", "at": now(), "by": admin, "note": "EA: deliver with the main bot, then press Delivered"}}},
            return_document=ReturnDocument.AFTER)
        if not o2:
            return err("not_open", "Order မရှိပါ / ပြီးဆုံးပြီးသား။")
        return {"ok": True, "manual": True, "order": pub_order(o2, True)}
    if not STATE.get("tx"):
        return err("unavailable")
    card = await get_card(o["char_id"])
    if not card:
        return err("not_found")
    out = {}

    async def txn(s):
        out.clear()
        cur = await db.orders.find_one({"_id": oid}, session=s)
        if not cur or cur["status"] not in OPEN:
            raise Refuse("not_open", "Order မရှိပါ / ပြီးဆုံးပြီးသား။")
        reserved = await take_stock(card["id"], s)
        if not reserved and not force:
            raise Refuse("sold_out")
        await deliver_copy(cur["user_id"], card["id"], s)
        t = now()
        await db.orders.update_one(
            {"_id": oid},
            {"$set": {"status": "DELIVERED", "updated_at": t, "delivered_at": t, "tx": _tx("GR"), "granted_by": admin},
             "$push": {"history": {"s": "DELIVERED", "at": t, "by": admin, "note": "granted by Owner"}}}, session=s)
        out.update(user_id=cur["user_id"], reserved=reserved)

    try:
        await run_txn(txn)
    except Refuse as r:
        return err(r.code, r.message)
    except Exception as e:
        print(f"[shop] grant {oid} aborted: {e!r}")
        return err("error")
    o2 = await db.orders.find_one({"_id": oid})
    await _audit(admin, "grant", order=oid, user=out["user_id"], char=card["id"], over_limit=not out["reserved"])
    await _fire("user", out["user_id"], f"✅ <b>{card['name']}</b> ကို သင့် Harem ထဲသို့ ထည့်ပေးပြီးပါပြီ။ (Order {oid})")
    return {"ok": True, "order": pub_order(o2, True)}


async def owner_grant_direct(user_id, raw_id, admin, note=""):
    """/grant <user> <card> — no prior request; recorded as a purchase in the buyer's history. One transaction."""
    card = await get_card(raw_id)
    if not card or card["cat"] == "ea":
        return err("not_found")
    blocked = await recipient_block(user_id)
    if blocked:
        return blocked
    if not STATE.get("tx"):
        return err("unavailable")
    fullname = ((await db.users.find_one({"user_id": user_id}, {"fullname": 1})) or {}).get("fullname", "")
    oid = await _next_order_id()
    out = {}

    async def txn(s):
        out.clear()
        reserved = await take_stock(card["id"], s)               # counts toward a limit, but the Owner may exceed it
        await deliver_copy(user_id, card["id"], s)
        t = now()
        order = _order_doc(oid, {"id": user_id, "name": fullname}, card, "grant", None, None, note, "DELIVERED",
                           by=admin, delivered_at=t, tx=_tx("GR"), granted_by=admin)
        await db.orders.insert_one(order, session=s)
        out.update(order=order, reserved=reserved)

    try:
        await run_txn(txn)
    except Refuse as r:
        return err(r.code, r.message)
    except Exception as e:
        print(f"[shop] direct grant aborted: {e!r}")
        return err("error")
    o2 = out["order"]
    await _audit(admin, "grant_direct", order=oid, user=user_id, char=card["id"], over_limit=not out["reserved"])
    await _fire("user", user_id, f"🎁 <b>{card['name']}</b> ကို Owner မှ သင့် Harem ထဲသို့ ပေးပို့လိုက်ပါပြီ။")
    return {"ok": True, "order": pub_order(o2, True), "over_limit": not out["reserved"]}


async def owner_status(oid, action, admin, price=None):
    """verify / paid / cancel / done (EA delivered by hand) / price"""
    if action == "grant":
        return await owner_grant(oid, admin)
    allowed = {"verify": ("VERIFYING", OPEN), "paid": ("PAID", OPEN), "cancel": ("CANCELLED", OPEN + ["DELIVERING"]),
               "done": ("DELIVERED", ["PAID"])}
    if action == "price":
        o = await db.orders.find_one_and_update({"_id": oid, "status": {"$in": OPEN}},
                                                {"$set": {"quoted_price": price, "updated_at": now()}},
                                                return_document=ReturnDocument.AFTER)
        if not o:
            return err("not_open", "Order မရှိပါ / ပြီးဆုံးပြီးသား။")
        await _fire("user", o["user_id"], f"💬 <b>{o['name']}</b> ၏ ဈေးနှုန်း — <b>{price:g}</b> (Order {oid})။ Owner ထံ ငွေပေးချေပါ။")
        return {"ok": True, "order": pub_order(o, True)}
    if action not in allowed:
        return err("bad_action", "Unknown action")
    status, frm = allowed[action]
    o = await db.orders.find_one_and_update({"_id": oid, "status": {"$in": frm}}, {"$set": {"status": status, "updated_at": now()},
                                            "$push": {"history": {"s": status, "at": now(), "by": admin}}},
                                            return_document=ReturnDocument.AFTER)
    if not o:
        return err("not_open", "Order ၏ အခြေအနေ မကိုက်ညီပါ။")
    extra = {"delivered_at": now(), "tx": _tx("GR")} if status == "DELIVERED" else {}
    if extra:
        o = await _set_status(oid, "DELIVERED", admin, "EA delivered", **extra)
    await _audit(admin, action, order=oid)
    msgs = {"VERIFYING": "🔎 Owner က သင့်ငွေပေးချေမှုကို စစ်ဆေးနေပါသည်။", "PAID": "💰 ငွေပေးချေမှု အတည်ပြုပြီးပါပြီ။",
            "CANCELLED": "❌ Order ကို ပယ်ဖျက်လိုက်ပါသည်။", "DELIVERED": "✅ Card ပို့ပေးပြီးပါပြီ။"}
    await _fire("user", o["user_id"], f"{msgs[status]} ({o['name']} · {oid})")
    return {"ok": True, "order": pub_order(o, True)}


async def owner_orders(status=None):
    q = {"status": status} if status else {}
    return [pub_order(o, True) for o in await db.orders.find(q).sort("created_at", -1).to_list(80)]


async def owner_summary():
    s = await snapshot()
    st = {d["_id"]: d["n"] async for d in db.orders.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
    rev = [d async for d in db.orders.aggregate([{"$match": {"status": "DELIVERED", "kind": "vlt"}},
                                                  {"$group": {"_id": None, "v": {"$sum": "$price"}}}])]
    return {"listed": sum(1 for c in s["cards"] if c["enabled"]),
            "limited_left": sum(c["left"] or 0 for c in s["cards"] if c["enabled"] and c["limit"]),
            "orders": st, "pending_inquiries": await db.orders.count_documents({"kind": "inquiry", "status": {"$in": OPEN}}),
            "revenue_vlt": rev[0]["v"] if rev else 0}


async def owner_set_listing(cid, patch, admin):
    cid = norm_id(cid)
    if patch.get("mode") == "fixed" and not cid.startswith("EA"):
        doc = await db.chars.find_one({"char_id": cid}, {"rarity_tier": 1, "rarity": 1})
        if doc and tier_of(doc) in SHOW_NO_VLT_TIERS:
            return err("bad_value", "ULTRA / SUPREME ကို VLT ဖြင့် မရောင်းနိုင်ပါ (Main Bot rule) — Owner inquiry သာ ရပါမယ်။")
    allowed = {"enabled": bool, "featured": bool, "limit": int, "price": float, "mode": str}
    s = {}
    for k, cast in allowed.items():
        if k in patch and patch[k] is not None:
            v = cast(patch[k])
            if k == "mode" and v not in ("fixed", "inquiry"):
                return err("bad_value", "mode must be fixed or inquiry")
            if k in ("limit", "price") and v < 0:
                return err("bad_value", f"{k} must be >= 0")
            s[k] = int(v) if k == "price" and float(v).is_integer() else v
    unset = {"price": ""} if patch.get("clear_price") else {}
    if not s and not unset:
        return err("bad_value", "nothing to change")
    base = {k: v for k, v in {"enabled": True, "limit": 0, "sold": 0}.items() if k not in s}
    upd = {"$set": s, "$setOnInsert": base}
    if unset:
        upd["$unset"] = unset
    try:
        await db.listings.update_one({"_id": cid}, upd, upsert=True)
    except DuplicateKeyError:
        await db.listings.update_one({"_id": cid}, {"$set": s})
    invalidate()
    await _audit(admin, "listing", card=cid, patch=s)
    c = await get_card(cid)
    return {"ok": True, "card": public(c) if c else None}


# ==========================================================================
# SOCIAL — read-only ports: /harem /points /gtop /richest /market
# ==========================================================================
_cache = {}


async def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = await fn()
    _cache[key] = (time.time(), val)
    return val


async def points_tables():
    async def load():
        tiers, ea = parse_point_overrides(await db.settings.find_one({"_id": "collector_points"}))
        return {**POINTS_DEFAULT, **tiers}, {**EA_POINTS_DEFAULT, **ea}
    return await _cached("ptab", 60, load)


async def ea_points(uid, ea_table):
    owner = await db.ea_cards.count_documents({"owner_id": uid})
    co = await db.ea_cards.count_documents({"co_owners": uid, "owner_id": {"$ne": uid}})
    return owner * ea_table["owner"] + co * ea_table["co_owner"], owner, co


async def total_points(uid, entries=None):
    table, ea_table = await points_tables()
    if entries is None:
        entries = ((await db.users.find_one({"user_id": uid}, {"harem": 1})) or {}).get("harem") or []
    eap, eo, ec = await ea_points(uid, ea_table)
    return harem_points(entries, table) + eap, eo, ec


# ------------------------------------------------------------------ harem
async def harem(uid, rarity=None, event=None, q="", sort="rarity", page=1, per=24):
    entries = ((await db.users.find_one({"user_id": uid}, {"harem": 1})) or {}).get("harem") or []
    snap = await snapshot()
    items = group_harem(entries, snap["by_id"])
    by = Counter()
    for c in items:
        by[c["rarity"]] += c["count"]
    order = {DISPLAY[t]: i for i, t in enumerate(RARITY_TIERS)}
    pts, eo, ec = await total_points(uid, entries)
    rows = filter_harem(items, rarity, event, q, sort)
    per, page = max(1, min(per, 48)), max(1, page)
    return {"items": rows[(page - 1) * per: page * per], "total": len(rows), "page": page, "pages": (len(rows) + per - 1) // per,
            "stats": {"cards": len(entries), "unique": len(items), "points": pts, "title": title_for(pts),
                      "ea": {"owner": eo, "co": ec},
                      "by_rarity": [{"name": k, "count": v} for k, v in sorted(by.items(), key=lambda kv: order.get(kv[0], 99))]}}


async def harem_card(uid, raw_id):
    cid = norm_id(raw_id)
    entries = ((await db.users.find_one({"user_id": uid}, {"harem": 1})) or {}).get("harem") or []
    copies = sorted(float(e.get("caught_date") or 0) for e in entries if e.get("char_id") == cid)
    if not copies:
        return None
    c = (await snapshot())["by_id"].get(cid)
    table, _ = await points_tables()
    pts = table.get(tier_of({"rarity": next(e.get("rarity") for e in entries if e.get("char_id") == cid)}), 0)
    return {"card": public(c) if c else None, "copies": copies, "points_each": pts}


# ------------------------------------------------------------------ leaderboards
async def _banned_ids():
    now = time.time()
    return [b["user_id"] async for b in db.gban.find(
        {"active": True, "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}]}, {"user_id": 1})]


async def _gtop_rows():
    table, ea_table = await points_tables()
    snap = await snapshot()
    strings = {c["_raw"] for c in snap["cards"] if c.get("_raw")} | set(await db.users.distinct("harem.rarity"))
    mapping = {s: table.get(tier_of({"rarity": s}), 0) for s in strings if isinstance(s, str) and s}
    keys, vals = list(mapping), list(mapping.values())
    per_card = {"$let": {"vars": {"i": {"$indexOfArray": [{"$literal": keys}, "$$c.rarity"]}},
                         "in": {"$cond": [{"$gte": ["$$i", 0]}, {"$arrayElemAt": [{"$literal": vals}, "$$i"]}, 0]}}}
    cards = {"$ifNull": ["$harem", []]}
    pts = {"$sum": {"$map": {"input": cards, "as": "c", "in": per_card}}}
    ea_map = {}
    async for card in db.ea_cards.find({}, {"_id": 0, "owner_id": 1, "co_owners": 1}):
        seen = set()
        if card.get("owner_id") is not None:
            ea_map[card["owner_id"]] = ea_map.get(card["owner_id"], 0) + ea_table["owner"]
            seen.add(card["owner_id"])
        for u in card.get("co_owners") or []:
            if u is not None and u not in seen:
                seen.add(u)
                ea_map[u] = ea_map.get(u, 0) + ea_table["co_owner"]
    match = {"harem.0": {"$exists": True}}
    if ea_map:
        ids, ep = list(ea_map), list(ea_map.values())
        bonus = {"$let": {"vars": {"j": {"$indexOfArray": [{"$literal": ids}, "$user_id"]}},
                          "in": {"$cond": [{"$gte": ["$$j", 0]}, {"$arrayElemAt": [{"$literal": ep}, "$$j"]}, 0]}}}
        pts = {"$add": [pts, bonus]}
        match = {"$or": [match, {"user_id": {"$in": ids}}]}
    banned = await _banned_ids()
    pipeline = [{"$match": {"$and": [match, {"user_id": {"$nin": banned}}]}},
                {"$project": {"_id": 0, "user_id": 1, "fullname": 1, "cards": {"$size": cards}, "points": pts}},
                {"$match": {"points": {"$gt": 0}}}, {"$sort": {"points": -1, "cards": 1, "user_id": 1}}, {"$limit": 100}]
    rows = await db.users.aggregate(pipeline, allowDiskUse=True).to_list(100)
    return [{"rank": i, "user_id": r["user_id"], "name": (r.get("fullname") or f"User {r['user_id']}").strip(),
             "cards": r["cards"], "points": int(r["points"]), "title": title_for(int(r["points"]))}
            for i, r in enumerate(rows, 1)]


async def gtop(uid):
    rows = await _cached("gtop", 300, _gtop_rows)                  # same 5-minute cache as the bot's board
    mine = next((r for r in rows if r["user_id"] == uid), None)
    pts = mine["points"] if mine else (await total_points(uid))[0]
    return {"items": rows[:10], "me": {"rank": mine["rank"] if mine else None, "points": pts, "title": title_for(pts)}}


async def _rate():
    try:
        r = float((await db.vlt_market.find_one({"key": "VLT"}) or {}).get("rate"))
        if math.isfinite(r) and r > 0:
            return round(min(max(r, VLT_MIN), VLT_MAX), 2)      # main.py get_or_create_vlt_market(): a stale out-of-band rate is pulled back in
    except (TypeError, ValueError):
        pass
    return VLT_CENTER


async def _richest():
    rate = await _rate()
    num = lambda f: {"$convert": {"input": f, "to": "double", "onError": 0.0, "onNull": 0.0}}
    pipeline = [{"$match": {"$or": [{"star_balance": {"$gt": 0}}, {"vlt_balance": {"$gt": 0}}]}},
                {"$addFields": {"s": num("$star_balance"), "v": num("$vlt_balance")}},
                {"$addFields": {"wealth": {"$add": ["$s", {"$multiply": ["$v", rate]}]}}},
                {"$sort": {"wealth": -1, "s": -1, "user_id": 1}}, {"$limit": 10},
                {"$project": {"_id": 0, "user_id": 1, "fullname": 1, "wealth": 1}}]
    rows = await db.users.aggregate(pipeline).to_list(10)
    return {"rate": round(rate, 2), "items": [
        {"rank": i, "user_id": r["user_id"], "name": (r.get("fullname") or f"User {r['user_id']}").strip(),
         "vlt": round(r["wealth"] / rate, 2)} for i, r in enumerate(rows, 1)]}      # shown in 💠 like /richest


async def richest():
    return await _cached("richest", 60, _richest)


async def market():
    async def load():
        d = await db.vlt_market.find_one({"key": "VLT"}) or {}
        rate = await _rate()
        hist = [round(float(x), 2) for x in (d.get("history") or []) if isinstance(x, (int, float))][-24:] or [round(rate, 2)]
        opn = float(d.get("day_open_rate") or rate)
        return {"rate": round(rate, 2), "day_open": round(opn, 2), "change_pct": round((rate - opn) / opn * 100, 2) if opn else 0,
                "history": hist, "min": VLT_MIN, "max": VLT_MAX, "sell_ratio": SELL_RATIO}
    return await _cached("market", 30, load)


# ==========================================================================
# CARD PHOTOS — Telegram storage group -> cached JPEG
# ==========================================================================
CACHE = Path(os.environ.get("IMG_CACHE", "/tmp/bod_img"))
CACHE.mkdir(parents=True, exist_ok=True)
_sem = asyncio.Semaphore(4)           # never hammer Telegram
_locks = {}


def _resize(raw, width):
    from PIL import Image
    im = Image.open(io.BytesIO(raw))
    im.load()
    im = im.convert("RGB")
    im.thumbnail((width, int(width * 1.7)))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=82, optimize=True, progressive=True)
    return out.getvalue()


async def image_path(key, msg_id, width=640):
    width = min(max(int(width), 120), 1024)
    p = CACHE / f"{key}-{msg_id}-{width}.jpg"
    if p.exists():
        return p
    peer = storage_peer()
    if peer is None:
        return None
    lock = _locks.setdefault(p.name, asyncio.Lock())
    async with lock:
        if p.exists():
            return p
        data = None
        async with _sem:
            msg = await client.get_messages(peer, ids=int(msg_id))
            if msg and msg.media:
                for kw in ({}, {"thumb": -1}):          # photo/document first, video/gif thumbnail as a fallback
                    try:
                        raw = await client.download_media(msg, file=bytes, **kw)
                        data = await asyncio.to_thread(_resize, raw, width)
                        break
                    except Exception as e:
                        print(f"[img] {key} {kw}: {e!r}")
        if data:
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(p)
    _locks.pop(p.name, None)
    return p if p.exists() else None


# ==========================================================================
# SHOP BOT — /start, Owner buttons and commands
# ==========================================================================
client = None                                   # Telethon client, created by bot_start()
_storage = {"peer": None}
NOTIFY_SALES = _env("NOTIFY_SALES", "1") == "1"
_HANDLERS = []


def _on(make_event):
    """Collects handlers now; they are attached to the client when the bot starts."""
    def deco(fn):
        _HANDLERS.append((fn, make_event))
        return fn
    return deco


def is_admin(uid):
    return uid == CFG.OWNER_ID or uid in CFG.ADMIN_IDS


def storage_peer():
    return _storage["peer"]


def esc(x):
    return html.escape(str(x or ""))


def order_text(o):
    who = f'<a href="tg://user?id={o["user_id"]}">{esc(o.get("user_name") or o["user_id"])}</a>'
    price = f"{o['price']:g} 💠" if o.get("price") else ("— (ဈေးမေးထားသည်)" if o["kind"] == "inquiry" else "—")
    quoted = f"\n💬 ပေးထားသောဈေး: <b>{o['quoted_price']:g}</b>" if o.get("quoted_price") else ""
    note = f"\n📝 {esc(o['note'])}" if o.get("note") else ""
    return (f"🧾 <b>Order {o['_id']}</b> · <code>{o['status']}</code>\n👤 {who} (<code>{o['user_id']}</code>)\n"
            f"🃏 <b>{esc(o['name'])}</b> · <code>{o['char_id']}</code>{' · EA' if o.get('ea') else ''}\n"
            f"💠 {price}{quoted}{note}")


def order_rows(o):
    """Inline buttons as Bot-API JSON rows (used for notifications AND converted for Telethon edits)."""
    if o["status"] not in ("PENDING", "VERIFYING", "PAID"):
        return None
    oid, ea = o["_id"], o.get("ea")
    cb = lambda t, a: {"text": t, "callback_data": f"ord:{a}:{oid}"}
    rows = []
    if ea and o["status"] == "PAID":
        rows.append([cb("📦 ပို့ပြီး (Delivered)", "done")])
    rows.append([cb("💰 ငွေရပြီ" if ea else "✅ ငွေရပြီ · Card ပို့မည်", "paid" if ea else "grant")])
    rows.append([cb("🔎 စစ်ဆေးနေ", "verify"), cb("❌ ပယ်ဖျက်", "cancel")])
    rows.append([{"text": "💬 Buyer ကို DM", "url": f"tg://user?id={o['user_id']}"}])
    return rows


def order_buttons(o):
    rows = order_rows(o)
    return [[Button.url(b["text"], b["url"]) if "url" in b else Button.inline(b["text"], data=b["callback_data"].encode())
             for b in row] for row in rows] if rows else None


async def notify_owner(order, fyi=False):
    if fyi and not NOTIFY_SALES:
        return
    rows = None if fyi else order_rows(order)
    text = ("🛒 VLT ဝယ်ယူမှု\n" if fyi else "🔔 <b>ဈေးမေးမြန်းမှု အသစ်</b>\n") + order_text(order)
    await tg_api("sendMessage", {"chat_id": CFG.OWNER_ID, "text": text, "parse_mode": "HTML",
                                 **({"reply_markup": {"inline_keyboard": rows}} if rows else {})})


async def notify_user(uid, text):
    await tg_api("sendMessage", {"chat_id": uid, "text": text, "parse_mode": "HTML"})


# ------------------------------------------------------------------ player commands
@_on(lambda: events.NewMessage(pattern=r"^/start(?:@\w+)?$", func=lambda e: e.is_private))
async def on_start(e):
    await tg_api("sendMessage", {
        "chat_id": e.chat_id, "parse_mode": "HTML",
        "text": "<b>BOD UNLIMITED SHOP</b>\nသင့်အတွက် အကန့်အသတ်မရှိသော Card Marketplace။\nအောက်ပါခလုတ်ကို နှိပ်ပြီး Shop ထဲဝင်ပါ။",
        "reply_markup": {"inline_keyboard": [[{"text": "🛍️ BOD SHOP ဖွင့်မည်", "web_app": {"url": CFG.WEBAPP_URL}}]]}})


# ------------------------------------------------------------------ Owner / admin
@_on(lambda: events.CallbackQuery(pattern=rb"^ord:(\w+):(\w+)$"))
async def on_order_button(e):
    if not is_admin(e.sender_id):
        return await e.answer("Owner only", alert=True)
    action, oid = e.pattern_match.group(1).decode(), e.pattern_match.group(2).decode()
    r = await owner_status(oid, action, e.sender_id)
    if not r["ok"]:
        return await e.answer(r["message"], alert=True)
    o = await db.orders.find_one({"_id": oid})
    note = "\n\n⚠️ EA — main bot ဖြင့် ကိုယ်တိုင်ပို့ပြီးမှ “ပို့ပြီး” ကိုနှိပ်ပါ။" if r.get("manual") else ""
    await e.edit(order_text(o) + note, parse_mode="html", buttons=order_buttons(o))
    await e.answer("OK")


def _admin(handler):
    async def wrap(e):
        if is_admin(e.sender_id):
            await handler(e)
    return wrap


@_on(lambda: events.NewMessage(pattern=r"^/orders(?:@\w+)?(?:\s+(\w+))?$"))
@_admin
async def on_orders(e):
    status = (e.pattern_match.group(1) or "PENDING").upper()
    rows = await owner_orders(status)
    if not rows:
        return await e.reply(f"📭 {status} order မရှိပါ။")
    for o in rows[:10]:
        full = await db.orders.find_one({"_id": o["id"]})
        await e.respond(order_text(full), parse_mode="html", buttons=order_buttons(full))


@_on(lambda: events.NewMessage(pattern=r"^/grant(?:@\w+)?\s+(\d+)\s+(\S+)(?:\s+(.+))?$"))
@_admin
async def on_grant(e):
    uid, cid, note = int(e.pattern_match.group(1)), e.pattern_match.group(2), e.pattern_match.group(3) or ""
    r = await owner_grant_direct(uid, cid, e.sender_id, note)
    await e.reply(("✅ ပေးပို့ပြီး — " + r["order"]["id"] + ("\n⚠️ Stock limit ကျော်ပေးထားသည်။" if r.get("over_limit") else ""))
                  if r["ok"] else f"❌ {r['message']}")


@_on(lambda: events.NewMessage(pattern=r"^/price(?:@\w+)?\s+(\w+)\s+([\d.]+)$"))
@_admin
async def on_price(e):
    r = await owner_status(e.pattern_match.group(1), "price", e.sender_id, float(e.pattern_match.group(2)))
    await e.reply("✅ ဈေးနှုန်းကို Buyer ထံ ပို့ပြီး။" if r["ok"] else f"❌ {r['message']}")


@_on(lambda: events.NewMessage(pattern=r"^/shop(?:@\w+)?$"))
@_admin
async def on_summary(e):
    s = await owner_summary()
    await e.reply(f"📊 <b>BOD SHOP</b>\nListing: {s['listed']}\nLimited လက်ကျန်: {s['limited_left']}\n"
                  f"Pending ဈေးမေးမှု: {s['pending_inquiries']}\nRevenue: {s['revenue_vlt']:g} 💠\nOrders: {s['orders']}", parse_mode="html")


# ------------------------------------------------------------------ storage group (card photos)
async def _learn(e):
    peer = await e.get_input_chat()
    if isinstance(peer, InputPeerChannel):
        _storage["peer"] = peer
        await db.meta.update_one({"_id": "storage_peer"}, {"$set": {"channel_id": peer.channel_id, "access_hash": peer.access_hash}}, upsert=True)
        return True
    return False


@_on(lambda: events.NewMessage(pattern=r"^/bindstorage(?:@\w+)?$"))
@_admin
async def on_bind(e):
    if e.chat_id != CFG.STORAGE_GROUP:
        return await e.reply("ဤ command ကို Storage Group ထဲတွင် သုံးပါ။")
    await e.reply("✅ Storage group ကို ချိတ်ပြီးပါပြီ။" if await _learn(e) else "❌ Supergroup မဟုတ်ပါ။")


@_on(lambda: events.NewMessage(func=lambda e: e.chat_id == CFG.STORAGE_GROUP))
async def on_storage_msg(e):
    if _storage["peer"] is None:
        await _learn(e)


async def bot_start():
    global client
    if client is None:
        client = TelegramClient(StringSession(), CFG.API_ID, CFG.API_HASH)      # in-memory session: nothing to persist on Render
        for fn, make_event in _HANDLERS:
            client.add_event_handler(fn, make_event())
    await client.start(bot_token=CFG.BOT_TOKEN)
    try:
        _storage["peer"] = await client.get_input_entity(CFG.STORAGE_GROUP)
    except Exception:
        m = await db.meta.find_one({"_id": "storage_peer"})
        if m:
            _storage["peer"] = InputPeerChannel(m["channel_id"], m["access_hash"])
    if _storage["peer"] is None:
        print("[bot] storage group not bound yet: add the bot to the group and send /bindstorage there")
    r = await tg_api("setChatMenuButton", {"menu_button": {"type": "web_app", "text": "🛍️ SHOP", "web_app": {"url": CFG.WEBAPP_URL}}})
    if not r.get("ok"):
        print(f"[bot] menu button not set: {r}")
    hooks["owner"], hooks["user"] = notify_owner, notify_user
    print("[bot] shop bot ready")


async def bot_stop():
    if client is not None:
        await client.disconnect()


# ==========================================================================
# WEB API
# ==========================================================================
FRONTEND = HERE / "frontend"


async def _boot():
    """Runs in the background so the web port opens immediately (Render needs that); retries until everything works."""
    delay = 5
    while True:
        try:
            load_config()
            init_db()
            await ensure_indexes()
            await check_transactions()
            await bot_start()
            STATE.update(ready=True, error=None)
            print("[boot] ready")
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            STATE["error"] = f"{type(e).__name__}: {e}"
            print(f"[boot] {STATE['error']} — retrying in {delay}s")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(_boot())
    yield
    task.cancel()
    try:
        await bot_stop()
    except Exception:
        pass


app = FastAPI(title="BOD UNLIMITED SHOP", lifespan=lifespan, docs_url=None, redoc_url=None)
_last = {}


def throttle(uid, key, secs=1.0):
    t = time.monotonic()
    if t - _last.get((uid, key), 0) < secs:
        raise HTTPException(429, "Too many requests")
    _last[(uid, key)] = t


def need_ready():
    if not STATE["ready"]:
        raise HTTPException(503, STATE["error"] or "starting")


async def current_user(x_init_data: str = Header(default=""), x_dev_user: str = Header(default="")):
    need_ready()
    if CFG.DEV_MODE and x_dev_user.isdigit():
        return {"id": int(x_dev_user), "name": f"Dev {x_dev_user}", "username": None}
    try:
        return verify_init_data(x_init_data, CFG.BOT_TOKEN)      # identity ALWAYS comes from the signed initData
    except AuthError as e:
        raise HTTPException(401, str(e))


async def owner_user(u=Depends(current_user)):
    if u["id"] != CFG.OWNER_ID and u["id"] not in CFG.ADMIN_IDS:
        raise HTTPException(403, "Owner only")
    return u


# main.py force_sub_gate: /harem, /top, /gtop need FORCE_SUB_CHAT_ID; exclusive_channel_gate: /top, /gtop also need EXCLUSIVE_CHANNEL_ID.
# (/buy and /richest are in neither list, so the shop and the richest board stay open.) The Owner is exempt, as in main.py.
GATE_TTL_YES, GATE_TTL_NO = 120, 2                      # main.py FORCE_SUB_MEMBERSHIP_TTL / FORCE_SUB_MEMBERSHIP_NEGATIVE_TTL
_member_cache = {}


async def is_chat_member(chat_id, uid):
    """Only a definite 'not in the chat' answer is False; any API error fails open and is never cached (as main.py does)."""
    key, t = (chat_id, uid), time.time()
    hit = _member_cache.get(key)
    if hit and t < hit[1]:
        return hit[0]
    r = await tg_api("getChatMember", {"chat_id": chat_id, "user_id": uid})
    if not r.get("ok"):
        print(f"[gate] membership check failed for {uid} in {chat_id} (failing open): {r.get('description')}")
        return True
    m = r.get("result") or {}
    st = m.get("status")
    member = st in ("creator", "administrator", "member") or (st == "restricted" and bool(m.get("is_member", True)))
    if len(_member_cache) > 5000:
        _member_cache.clear()
    _member_cache[key] = (member, t + (GATE_TTL_YES if member else GATE_TTL_NO))
    return member


def _gate_denied(code, text, link):
    raise HTTPException(403, f"{text} {link}".strip(), headers={"X-Gate": code, "X-Gate-Link": link})


async def harem_gate(u=Depends(current_user)):
    """/harem — force-join group."""
    if u["id"] != CFG.OWNER_ID and not await is_chat_member(CFG.FORCE_SUB_CHAT_ID, u["id"]):
        _gate_denied("force_sub", "ဒီအပိုင်းကို သုံးဖို့ Official Group ကို Join ထားဖို့ လိုပါတယ်။ Join ပြီးမှ ပြန်ဖွင့်ပါ။", CFG.FORCE_SUB_LINK)
    return u


async def gtop_gate(u=Depends(current_user)):
    """/gtop — force-join group first, then the Exclusive Artwork channel (main.py checks them in that order)."""
    if u["id"] != CFG.OWNER_ID:
        if not await is_chat_member(CFG.FORCE_SUB_CHAT_ID, u["id"]):
            _gate_denied("force_sub", "ဒီအပိုင်းကို သုံးဖို့ Official Group ကို Join ထားဖို့ လိုပါတယ်။ Join ပြီးမှ ပြန်ဖွင့်ပါ။", CFG.FORCE_SUB_LINK)
        if CFG.EXCLUSIVE_CHANNEL_ID and not await is_chat_member(CFG.EXCLUSIVE_CHANNEL_ID, u["id"]):
            _gate_denied("exclusive_channel", "ဒီအပိုင်းကို သုံးဖို့ Exclusive Art Channel ကို Join ထားဖို့ လိုပါတယ်။ Join ပြီးမှ ပြန်ဖွင့်ပါ။", CFG.EXCLUSIVE_CHANNEL_LINK)
    return u


def respond(r):
    return JSONResponse(r, status_code=200 if r.get("ok") else 400)


# ------------------------------------------------------------------ public (signed-in) API
@app.get("/api/config")
async def api_config(u=Depends(current_user)):
    return {"owner_username": CFG.OWNER_USERNAME, "is_owner": u["id"] in CFG.ADMIN_IDS or u["id"] == CFG.OWNER_ID,
            "rarities": list(DISPLAY.values()), "events": EVENTS, "user": u}


@app.get("/api/me")
async def api_me(u=Depends(current_user)):
    return {"user": u, "wallet": await wallet(u["id"])}


@app.get("/api/catalog")
async def api_catalog(cat: str = "all", rarity: Optional[str] = None, event: Optional[int] = None, q: str = "",
                  sort: str = "new", page: int = Query(1, ge=1), per: int = Query(24, ge=1, le=48), u=Depends(current_user)):
    return await catalog(cat, rarity, event, q, sort, page, per)


@app.get("/api/card/{cid}")
async def api_card(cid: str, u=Depends(current_user)):
    c = await get_card(cid)
    if not c or not c["enabled"]:
        raise HTTPException(404, "not found")
    return public(c)


@app.get("/api/ea")
async def api_ea(u=Depends(current_user)):
    return {"items": await ea_list()}


@app.get("/api/events")
async def api_events(u=Depends(current_user)):
    return {"items": await event_counts()}


class BuyIn(BaseModel):
    char_id: str
    request_id: str


class InquiryIn(BaseModel):
    char_id: str
    request_id: str = ""
    note: str = ""


@app.post("/api/buy")
async def api_buy(b: BuyIn, u=Depends(current_user)):
    throttle(u["id"], "buy", 1.5)
    return respond(await buy_vlt(u, b.char_id, b.request_id[:64]))


@app.post("/api/inquiry")
async def api_inquiry(b: InquiryIn, u=Depends(current_user)):
    throttle(u["id"], "inq", 2.0)
    return respond(await create_inquiry(u, b.char_id, b.note, b.request_id[:64]))


@app.get("/api/orders")
async def api_orders(u=Depends(current_user)):
    return {"items": await my_orders(u["id"])}


# ------------------------------------------------------------------ Harem / ranks / market (read-only ports of main.py)
@app.get("/api/harem")
async def api_harem(rarity: Optional[str] = None, event: Optional[int] = None, q: str = "", sort: str = "rarity",
                page: int = Query(1, ge=1), per: int = Query(24, ge=1, le=48), u=Depends(harem_gate)):
    return await harem(u["id"], rarity, event, q, sort, page, per)


@app.get("/api/harem/{cid}")
async def api_harem_card(cid: str, u=Depends(harem_gate)):
    r = await harem_card(u["id"], cid)
    if not r:
        raise HTTPException(404, "not in your harem")
    return r


@app.get("/api/ranks/gtop")
async def api_ranks_gtop(u=Depends(gtop_gate)):
    return await gtop(u["id"])


@app.get("/api/ranks/richest")
async def api_ranks_richest(u=Depends(current_user)):
    return await richest()


@app.get("/api/market")
async def api_market(u=Depends(current_user)):
    return await market()


# ------------------------------------------------------------------ Owner API
class OrderAction(BaseModel):
    action: str
    price: Optional[float] = None


class ListingIn(BaseModel):
    enabled: Optional[bool] = None
    featured: Optional[bool] = None
    limit: Optional[int] = None
    price: Optional[float] = None
    mode: Optional[str] = None
    clear_price: bool = False


class GrantIn(BaseModel):
    user_id: int
    char_id: str
    note: str = ""


@app.get("/api/owner/summary")
async def api_o_summary(u=Depends(owner_user)):
    return await owner_summary()


@app.get("/api/owner/orders")
async def api_o_orders(status: Optional[str] = None, u=Depends(owner_user)):
    return {"items": await owner_orders(status)}


@app.post("/api/owner/orders/{oid}")
async def api_o_order(oid: str, a: OrderAction, u=Depends(owner_user)):
    return respond(await owner_status(oid, a.action, u["id"], a.price))


@app.put("/api/owner/listing/{cid}")
async def api_o_listing(cid: str, p: ListingIn, u=Depends(owner_user)):
    return respond(await owner_set_listing(cid, p.model_dump(), u["id"]))


@app.post("/api/owner/grant")
async def api_o_grant(g: GrantIn, u=Depends(owner_user)):
    return respond(await owner_grant_direct(g.user_id, g.char_id, u["id"], g.note))


# ------------------------------------------------------------------ images + health + frontend
@app.get("/img/{cid}")
async def api_img(cid: str, w: int = 640, v: str = ""):
    need_ready()
    c = await lookup(cid)
    if not c or not c.get("_msg"):
        raise HTTPException(404)
    p = await image_path(c["id"], c["_msg"], w)
    if not p:
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/health")
async def api_health():
    out = {"ok": STATE["ready"], "error": STATE["error"], "storage_ready": storage_peer() is not None,
           "transactions": STATE.get("tx", False), "tx_error": STATE.get("tx_error")}
    if STATE["ready"]:                                           # orders an older version left half-done: check them by hand
        out["stuck_delivering"] = await db.orders.count_documents({"status": "DELIVERING"})
    return out


if FRONTEND.exists():
    app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="web")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
