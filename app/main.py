"""Carnet de recettes — serveur FastAPI.

- Stocke les recettes dans SQLite et les photos sur disque (dossier DATA_DIR).
- Gère plusieurs comptes (e-mail + mot de passe). Chaque compte a ses recettes, ses menus et sa liste
  de courses. Les nouveaux comptes se créent avec un code d'invitation donné par l'administrateur.
- Importe une recette depuis un lien (TikTok, YouTube, Instagram, site web) :
  récupère la description et la miniature de la vidéo, puis demande à Claude
  (API Anthropic) d'en faire une fiche recette.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as html_lib
import io
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps

from .free_import import OCR_AVAILABLE, ocr_image, parse_ingredient, parse_recipe_text
from . import nutrition
from .shopping import AISLES, aisle_of, display_qty, key_of, to_base
VIDEO_MODE = os.getenv("GEMINI_VIDEO_MODE", "fast").strip().lower()   # fast = son + images, full = vidéo entière
from .video_ai import GEMINI_API_KEY, GeminiError, extract_media, gemini_generate, ytdlp_fetch

log = logging.getLogger("carnet")
logging.basicConfig(level=logging.INFO)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
PHOTOS_DIR = DATA_DIR / "photos"
PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "recettes.db"
STATIC_DIR = Path(__file__).parent / "static"

APP_PASSWORD = os.getenv("APP_PASSWORD", "")
SECRET_KEY = os.getenv("SECRET_KEY", "") or hashlib.sha256(("carnet:" + APP_PASSWORD).encode()).hexdigest()
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")

COOKIE = "carnet_session"
SESSION_DAYS = 365
MAX_UPLOAD = 15 * 1024 * 1024
MAX_SHOTS = 6

SEASONS = ["printemps", "ete", "automne", "hiver"]
CATEGORIES = ["Apéro", "Entrée", "Plat", "Accompagnement", "Dessert", "Petit-déj", "Boisson", "Sauce"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

OWNER_EMAIL = os.getenv("OWNER_EMAIL", "amandine.mutz766@gmail.com").strip().lower()
if GEMINI_API_KEY:
    log.info("GEMINI_API_KEY présent : import par Gemini (vidéo + son + captures).")
elif not ANTHROPIC_API_KEY:
    log.info("ANTHROPIC_API_KEY absent : import gratuit (lecture de la description + OCR %s).",
             "actif" if OCR_AVAILABLE else "indisponible")

# --------------------------------------------------------------------------
# Base de données
# --------------------------------------------------------------------------
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


with db() as _c:
    _c.execute("""CREATE TABLE IF NOT EXISTS recipes(
        id TEXT PRIMARY KEY, data TEXT NOT NULL,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
    _c.execute("""CREATE TABLE IF NOT EXISTS menu(
        id TEXT PRIMARY KEY, day TEXT NOT NULL, meal TEXT NOT NULL, recipe_id TEXT, text TEXT NOT NULL DEFAULT '',
        servings INTEGER, created_at INTEGER NOT NULL)""")
    _c.execute("CREATE INDEX IF NOT EXISTS menu_day ON menu(day)")
    _c.execute("""CREATE TABLE IF NOT EXISTS shopping(
        id TEXT PRIMARY KEY, key TEXT NOT NULL, name TEXT NOT NULL, qty REAL, unit TEXT NOT NULL DEFAULT '',
        aisle TEXT NOT NULL, recipes TEXT NOT NULL DEFAULT '[]', checked INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL)""")
    _c.execute("""CREATE TABLE IF NOT EXISTS users(
        id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, pw TEXT NOT NULL DEFAULT '',
        is_admin INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)""")
    _c.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    # chaque recette, repas et article appartient à un compte
    for _t in ("recipes", "menu", "shopping"):
        if "user_id" not in [r[1] for r in _c.execute(f"PRAGMA table_info({_t})")]:
            _c.execute(f"ALTER TABLE {_t} ADD COLUMN user_id TEXT")
        _c.execute(f"CREATE INDEX IF NOT EXISTS {_t}_user ON {_t}(user_id)")


def now_ms() -> int:
    return int(time.time() * 1000)


def row_to_recipe(row: sqlite3.Row) -> dict:
    d = json.loads(row["data"])
    d["id"] = row["id"]
    d["createdAt"] = row["created_at"]
    d["updatedAt"] = row["updated_at"]
    return d


def get_recipe(rid: str, uid: str) -> dict | None:
    with db() as c:
        row = c.execute("SELECT * FROM recipes WHERE id=? AND user_id=?", (rid, uid)).fetchone()
    return row_to_recipe(row) if row else None


# --------------------------------------------------------------------------
# Nettoyage des données reçues
# --------------------------------------------------------------------------
def _s(v, n=500) -> str:
    return str(v or "").strip()[:n]


def _int(v):
    try:
        n = int(round(float(v)))
        return n if 0 <= n < 100000 else None
    except (TypeError, ValueError):
        return None


def _num(v):
    try:
        n = float(v)
        return n if 0 <= n < 1e6 else None
    except (TypeError, ValueError):
        return None


def _url(v) -> str:
    u = _s(v, 1000)
    return u if re.match(r"^https?://", u, re.I) else ""


def clean_recipe(d: dict) -> dict:
    photo = d.get("photo") if isinstance(d.get("photo"), dict) else None
    pid = photo.get("id") if photo else None
    return {
        "title": _s(d.get("title"), 160) or "Sans titre",
        "description": _s(d.get("description"), 400),
        "category": d.get("category") if d.get("category") in CATEGORIES else "Plat",
        "seasons": [s for s in SEASONS if s in (d.get("seasons") or [])],
        "prepMin": _int(d.get("prepMin")),
        "cookMin": _int(d.get("cookMin")),
        "servings": _int(d.get("servings")) or None,
        "ingredients": [
            {"qty": _num(i.get("qty")), "unit": _s(i.get("unit"), 30), "name": _s(i.get("name"), 200),
             **({"food": int(i["food"])} if str(i.get("food") or "").isdigit() else {}),
             **({"g1": round(float(_num(i.get("g1"))), 2)} if _num(i.get("g1")) else {})}
            for i in (d.get("ingredients") or [])[:80]
            if isinstance(i, dict) and _s(i.get("name"))
        ],
        "steps": [_s(s, 2000) for s in (d.get("steps") or [])[:60] if _s(s)],
        "tips": _s(d.get("tips"), 2000),
        "tags": [_s(t, 40).lstrip("#") for t in (d.get("tags") or [])[:10] if _s(t)],
        "sourceUrl": _url(d.get("sourceUrl")),
        "favorite": bool(d.get("favorite")),
        "photo": {"id": pid} if isinstance(pid, str) and re.fullmatch(r"[a-f0-9]{32}", pid) else None,
    }


# --------------------------------------------------------------------------
# Photos
# --------------------------------------------------------------------------
def save_image(raw: bytes, max_side: int = 1600) -> str:
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, "Image illisible.") from e
    img.thumbnail((max_side, max_side))
    pid = uuid.uuid4().hex
    img.save(PHOTOS_DIR / f"{pid}.jpg", "JPEG", quality=84, optimize=True)
    return pid


def crop_video_frame(raw: bytes) -> bytes:
    """Sur une capture de téléphone (TikTok description ouverte), l'image de la vidéo est en haut :
    on garde cette zone pour la photo de la fiche plutôt que le texte."""
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    except Exception:  # noqa: BLE001
        return raw
    w, h = img.size
    if h / w > 1.6:
        img = img.crop((0, int(h * 0.06), w, int(h * 0.38)))
        cw, ch = img.size
        target = int(cw * 3 / 4)          # format 4:3 centré
        if ch > target:
            top = (ch - target) // 2
            img = img.crop((0, top, cw, top + target))
        elif ch < target:
            nw = int(ch * 4 / 3)
            left = (cw - nw) // 2
            img = img.crop((left, 0, left + nw, ch))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def image_b64(raw: bytes, max_side: int = 1200) -> str:
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return base64.b64encode(buf.getvalue()).decode()


def delete_photo(photo: dict | None) -> None:
    if photo and photo.get("id"):
        p = PHOTOS_DIR / f"{photo['id']}.jpg"
        p.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------
def hash_pw(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        test = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(test.hex(), h)
    except (ValueError, TypeError):
        return False


def make_token(uid: str) -> str:
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    sig = hmac.new(SECRET_KEY.encode(), f"{uid}.{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{uid}.{exp}.{sig}"


def current_user(request: Request) -> sqlite3.Row | None:
    parts = request.cookies.get(COOKIE, "").split(".")
    if len(parts) != 3:
        return None
    uid, exp, sig = parts
    if not exp.isdigit() or int(exp) < time.time():
        return None
    good = hmac.new(SECRET_KEY.encode(), f"{uid}.{exp}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, good):
        return None
    with db() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def new_invite_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # sans 0/O ni 1/I
    code = "".join(alphabet[b % len(alphabet)] for b in os.urandom(8))
    return code[:4] + "-" + code[4:]


def get_setting(k: str) -> str | None:
    with db() as c:
        row = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return row["v"] if row else None


def set_setting(k: str, v: str) -> None:
    with db() as c:
        c.execute("INSERT INTO settings(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def migrate_accounts() -> None:
    """Premier démarrage avec les comptes : les données existantes vont au compte du propriétaire,
    avec l'ancien mot de passe de l'appli (APP_PASSWORD)."""
    with db() as c:
        n_users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        orphans = sum(c.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id IS NULL").fetchone()[0]
                      for t in ("recipes", "menu", "shopping"))
        if n_users == 0 and (orphans or APP_PASSWORD):
            c.execute("INSERT INTO users(id, email, pw, is_admin, created_at) VALUES (?,?,?,1,?)",
                      (uuid.uuid4().hex[:12], OWNER_EMAIL, hash_pw(APP_PASSWORD) if APP_PASSWORD else "", now_ms()))
            log.info("Compte %s créé (administrateur) avec le mot de passe actuel de l'appli", OWNER_EMAIL)
        admin = c.execute("SELECT id, email FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1").fetchone()
        if admin and orphans:
            for t in ("recipes", "menu", "shopping"):
                c.execute(f"UPDATE {t} SET user_id=? WHERE user_id IS NULL", (admin["id"],))
            log.info("%s élément(s) existant(s) rattaché(s) au compte %s", orphans, admin["email"])
    if not get_setting("invite_code"):
        set_setting("invite_code", new_invite_code())


migrate_accounts()
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def set_session(resp: Response, request: Request, uid: str) -> None:
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(COOKIE, make_token(uid), max_age=SESSION_DAYS * 86400, httponly=True,
                    secure=secure, samesite="lax", path="/")


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------
app = FastAPI(title="Carnet de recettes", docs_url=None, redoc_url=None)

PUBLIC_API = {"/api/login", "/api/signup", "/api/logout", "/api/config"}


@app.middleware("http")
async def auth_mw(request: Request, call_next):
    p = request.url.path
    protected = (p.startswith("/api/") and p not in PUBLIC_API) or p.startswith("/photos/")
    if protected:
        user = current_user(request)
        if not user:
            return JSONResponse({"detail": "Connexion requise."}, status_code=401)
        request.state.uid = user["id"]
        request.state.user = user
    return await call_next(request)


def uid_of(request: Request) -> str:
    return request.state.uid


@app.get("/api/config")
async def config(request: Request):
    provider = "gemini" if GEMINI_API_KEY else ("claude" if ANTHROPIC_API_KEY else "")
    user = current_user(request)
    with db() as c:
        has_users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
    return {"ai": bool(provider), "provider": provider, "ocr": OCR_AVAILABLE, "auth": True,
            "loggedIn": bool(user), "email": user["email"] if user else None,
            "isAdmin": bool(user and user["is_admin"]), "firstAccount": not has_users}


@app.post("/api/login")
async def login(request: Request):
    body = await request.json()
    email = _s(body.get("email"), 200).lower()
    pwd = str(body.get("password", ""))
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not user or not user["pw"] or not check_pw(pwd, user["pw"]):
        await asyncio.sleep(1.2)
        raise HTTPException(401, "E-mail ou mot de passe incorrect.")
    resp = JSONResponse({"ok": True, "email": user["email"]})
    set_session(resp, request, user["id"])
    return resp


@app.post("/api/signup")
async def signup(request: Request):
    body = await request.json()
    email = _s(body.get("email"), 200).lower()
    pwd = str(body.get("password", ""))
    code = _s(body.get("code"), 20).upper().replace(" ", "")
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Cette adresse e-mail n'est pas valide.")
    if len(pwd) < 6:
        raise HTTPException(400, "Choisis un mot de passe d'au moins 6 caractères.")
    with db() as c:
        n_users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        existing = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if existing and existing["pw"]:
            raise HTTPException(409, "Un compte existe déjà avec cet e-mail. Connecte-toi.")
        invite = (get_setting("invite_code") or "").replace("-", "")
        if n_users > 0 and not existing and code.replace("-", "") != invite:
            await asyncio.sleep(1.2)
            raise HTTPException(403, "Code d'invitation incorrect. Demande-le à la personne qui t'a invité.")
        if existing:          # compte propriétaire créé sans mot de passe : on le complète
            uid = existing["id"]
            c.execute("UPDATE users SET pw=? WHERE id=?", (hash_pw(pwd), uid))
        else:
            uid = uuid.uuid4().hex[:12]
            c.execute("INSERT INTO users(id, email, pw, is_admin, created_at) VALUES (?,?,?,?,?)",
                      (uid, email, hash_pw(pwd), 1 if n_users == 0 else 0, now_ms()))
    log.info("Nouveau compte : %s", email)
    resp = JSONResponse({"ok": True, "email": email})
    set_session(resp, request, uid)
    return resp


@app.post("/api/logout")
async def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/api/account")
async def account(request: Request):
    u = request.state.user
    out = {"email": u["email"], "isAdmin": bool(u["is_admin"])}
    if u["is_admin"]:
        with db() as c:
            out["users"] = [r["email"] for r in c.execute("SELECT email FROM users ORDER BY created_at")]
        out["inviteCode"] = get_setting("invite_code")
    return out


@app.post("/api/account/password")
async def change_password(request: Request):
    body = await request.json()
    u = request.state.user
    if not check_pw(str(body.get("current", "")), u["pw"]):
        await asyncio.sleep(1)
        raise HTTPException(400, "Le mot de passe actuel est incorrect.")
    new = str(body.get("new", ""))
    if len(new) < 6:
        raise HTTPException(400, "Choisis un mot de passe d'au moins 6 caractères.")
    with db() as c:
        c.execute("UPDATE users SET pw=? WHERE id=?", (hash_pw(new), u["id"]))
    return {"ok": True}


@app.post("/api/account/invite")
async def regenerate_invite(request: Request):
    if not request.state.user["is_admin"]:
        raise HTTPException(403, "Réservé à l'administrateur.")
    code = new_invite_code()
    set_setting("invite_code", code)
    return {"inviteCode": code}


# ---- Recettes ----------------------------------------------------------------
# --------------------------------------------------------------------------
# Calories et macros (table Ciqual)
# --------------------------------------------------------------------------
@app.post("/api/nutrition")
async def api_nutrition(request: Request):
    data = await request.json()
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise HTTPException(400, "Liste d'ingrédients attendue")
    items = [i for i in items if isinstance(i, dict)]
    return {"items": await asyncio.to_thread(nutrition.analyse, items), "source": nutrition.SOURCE}


@app.get("/api/nutrition/search")
async def api_nutrition_search(q: str = ""):
    return {"items": await asyncio.to_thread(nutrition.search, q[:80])}


@app.get("/api/recipes")
async def list_recipes(request: Request):
    with db() as c:
        rows = c.execute("SELECT * FROM recipes WHERE user_id=? ORDER BY created_at DESC", (uid_of(request),)).fetchall()
    return [row_to_recipe(r) for r in rows]


@app.post("/api/recipes")
async def create_recipe(request: Request):
    data = clean_recipe(await request.json())
    rid, ts = uuid.uuid4().hex[:12], now_ms()
    with db() as c:
        c.execute("INSERT INTO recipes(id, data, created_at, updated_at, user_id) VALUES (?,?,?,?,?)",
                  (rid, json.dumps(data, ensure_ascii=False), ts, ts, uid_of(request)))
    return get_recipe(rid, uid_of(request))


@app.put("/api/recipes/{rid}")
async def replace_recipe(rid: str, request: Request):
    old = get_recipe(rid, uid_of(request))
    if not old:
        raise HTTPException(404, "Recette introuvable.")
    data = clean_recipe(await request.json())
    if (old.get("photo") or {}).get("id") != (data.get("photo") or {}).get("id"):
        delete_photo(old.get("photo"))
    with db() as c:
        c.execute("UPDATE recipes SET data=?, updated_at=? WHERE id=? AND user_id=?",
                  (json.dumps(data, ensure_ascii=False), now_ms(), rid, uid_of(request)))
    return get_recipe(rid, uid_of(request))


@app.patch("/api/recipes/{rid}")
async def patch_recipe(rid: str, request: Request):
    old = get_recipe(rid, uid_of(request))
    if not old:
        raise HTTPException(404, "Recette introuvable.")
    body = await request.json()
    if "favorite" in body:
        old["favorite"] = bool(body["favorite"])
    if isinstance(body.get("ingredients"), list):
        old["ingredients"] = body["ingredients"]
    data = clean_recipe(old)
    with db() as c:
        c.execute("UPDATE recipes SET data=?, updated_at=? WHERE id=? AND user_id=?",
                  (json.dumps(data, ensure_ascii=False), now_ms(), rid, uid_of(request)))
    return get_recipe(rid, uid_of(request))


@app.delete("/api/recipes/{rid}")
async def delete_recipe(rid: str, request: Request):
    uid = uid_of(request)
    old = get_recipe(rid, uid)
    if old:
        delete_photo(old.get("photo"))
        with db() as c:
            c.execute("DELETE FROM recipes WHERE id=? AND user_id=?", (rid, uid))
            c.execute("DELETE FROM menu WHERE recipe_id=? AND user_id=?", (rid, uid))
    return Response(status_code=204)


# ---- Liste de courses ------------------------------------------------------------
AISLE_ORDER = [a for a, _ in AISLES] + ["Autres"]


def shopping_list(uid: str) -> list[dict]:
    with db() as c:
        rows = c.execute("SELECT * FROM shopping WHERE user_id=? ORDER BY created_at", (uid,)).fetchall()
    items = []
    for r in rows:
        q, u = display_qty(r["qty"], r["unit"])
        items.append({"id": r["id"], "name": r["name"], "qty": q, "unit": u, "aisle": r["aisle"],
                      "recipes": json.loads(r["recipes"]), "checked": bool(r["checked"])})
    items.sort(key=lambda i: (AISLE_ORDER.index(i["aisle"]) if i["aisle"] in AISLE_ORDER else 99))
    return items


def add_to_shopping(c: sqlite3.Connection, uid: str, name: str, qty, unit: str, recipe: str = "") -> None:
    name = _s(name, 200)
    if not name:
        return
    qty = _num(qty)
    bq, bu = to_base(qty, _s(unit, 30))
    k = key_of(name) + "|" + bu
    row = c.execute("SELECT * FROM shopping WHERE key=? AND checked=0 AND user_id=?", (k, uid)).fetchone()
    if row:
        recipes = json.loads(row["recipes"])
        if recipe and recipe not in recipes:
            recipes.append(recipe)
        new_q = row["qty"]
        if bq is not None:
            new_q = (new_q or 0) + bq
        c.execute("UPDATE shopping SET qty=?, recipes=? WHERE id=?", (new_q, json.dumps(recipes, ensure_ascii=False), row["id"]))
    else:
        c.execute("INSERT INTO shopping(id, key, name, qty, unit, aisle, recipes, checked, created_at, user_id) "
                  "VALUES (?,?,?,?,?,?,?,0,?,?)",
                  (uuid.uuid4().hex[:12], k, name, bq, bu, aisle_of(name),
                   json.dumps([recipe] if recipe else [], ensure_ascii=False), now_ms(), uid))


@app.get("/api/shopping")
async def get_shopping(request: Request):
    return shopping_list(uid_of(request))


@app.post("/api/shopping/add")
async def shopping_add(request: Request):
    body = await request.json()
    recipe = _s(body.get("recipeTitle"), 160)
    items = [i for i in (body.get("items") or [])[:100] if isinstance(i, dict)]
    with db() as c:
        for i in items:
            add_to_shopping(c, uid_of(request), i.get("name"), i.get("qty"), i.get("unit") or "",
                            _s(i.get("recipe"), 160) or recipe)
    return shopping_list(uid_of(request))


@app.post("/api/shopping/item")
async def shopping_item(request: Request):
    """Article ajouté à la main : « 2 kg pommes », « lessive »."""
    text = _s((await request.json()).get("text"), 200)
    if not text:
        raise HTTPException(400, "Écris le nom de l'article.")
    ing = parse_ingredient(text)
    with db() as c:
        add_to_shopping(c, uid_of(request), ing["name"], ing["qty"], ing["unit"])
    return shopping_list(uid_of(request))


@app.patch("/api/shopping/{iid}")
async def shopping_check(iid: str, request: Request):
    body = await request.json()
    with db() as c:
        c.execute("UPDATE shopping SET checked=? WHERE id=? AND user_id=?",
                  (1 if body.get("checked") else 0, iid, uid_of(request)))
    return shopping_list(uid_of(request))


@app.delete("/api/shopping/{iid}")
async def shopping_delete(iid: str, request: Request):
    with db() as c:
        c.execute("DELETE FROM shopping WHERE id=? AND user_id=?", (iid, uid_of(request)))
    return shopping_list(uid_of(request))


@app.post("/api/shopping/clear")
async def shopping_clear(request: Request):
    mode = (await request.json()).get("mode")
    with db() as c:
        if mode == "all":
            c.execute("DELETE FROM shopping WHERE user_id=?", (uid_of(request),))
        else:
            c.execute("DELETE FROM shopping WHERE checked=1 AND user_id=?", (uid_of(request),))
    return shopping_list(uid_of(request))


# ---- Menus de la semaine ----------------------------------------------------------
MEALS = ("midi", "soir")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@app.get("/api/menu")
async def get_menu(start: str, end: str, request: Request):
    if not (DAY_RE.match(start) and DAY_RE.match(end)):
        raise HTTPException(400, "Dates invalides.")
    with db() as c:
        rows = c.execute("SELECT * FROM menu WHERE user_id=? AND day BETWEEN ? AND ? ORDER BY day, meal, created_at",
                         (uid_of(request), start, end)).fetchall()
    return [{"id": r["id"], "day": r["day"], "meal": r["meal"], "recipeId": r["recipe_id"], "text": r["text"],
             "servings": r["servings"]} for r in rows]


@app.post("/api/menu")
async def add_menu(request: Request):
    b = await request.json()
    day, meal = str(b.get("day", "")), str(b.get("meal", ""))
    if not DAY_RE.match(day) or meal not in MEALS:
        raise HTTPException(400, "Choisis un jour et un repas.")
    rid = _s(b.get("recipeId"), 40) or None
    text = _s(b.get("text"), 120)
    if rid and not get_recipe(rid, uid_of(request)):
        raise HTTPException(404, "Recette introuvable.")
    if not rid and not text:
        raise HTTPException(400, "Choisis une recette ou écris ce que tu manges.")
    mid = uuid.uuid4().hex[:12]
    with db() as c:
        c.execute("INSERT INTO menu(id, day, meal, recipe_id, text, servings, created_at, user_id) VALUES (?,?,?,?,?,?,?,?)",
                  (mid, day, meal, rid, text, _int(b.get("servings")), now_ms(), uid_of(request)))
    return {"id": mid}


@app.patch("/api/menu/{mid}")
async def edit_menu(mid: str, request: Request):
    b = await request.json()
    with db() as c:
        row = c.execute("SELECT * FROM menu WHERE id=? AND user_id=?", (mid, uid_of(request))).fetchone()
        if not row:
            raise HTTPException(404, "Repas introuvable.")
        day = b.get("day") if DAY_RE.match(str(b.get("day", ""))) else row["day"]
        meal = b.get("meal") if b.get("meal") in MEALS else row["meal"]
        serv = _int(b["servings"]) if "servings" in b else row["servings"]
        c.execute("UPDATE menu SET day=?, meal=?, servings=? WHERE id=?", (day, meal, serv, mid))
    return {"ok": True}


@app.delete("/api/menu/{mid}")
async def delete_menu(mid: str, request: Request):
    with db() as c:
        c.execute("DELETE FROM menu WHERE id=? AND user_id=?", (mid, uid_of(request)))
    return Response(status_code=204)


# ---- Photos ------------------------------------------------------------------
@app.post("/api/photos")
async def upload_photo(file: UploadFile = File(...)):
    raw = await file.read(MAX_UPLOAD + 1)
    if len(raw) > MAX_UPLOAD:
        raise HTTPException(413, "Image trop lourde (15 Mo maximum).")
    return {"id": save_image(raw)}


@app.get("/photos/{pid}")
async def get_photo(pid: str):
    pid = pid.removesuffix(".jpg")
    if not re.fullmatch(r"[a-f0-9]{32}", pid):
        raise HTTPException(404)
    p = PHOTOS_DIR / f"{pid}.jpg"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=31536000, immutable"})


# ---- Import depuis un lien ------------------------------------------------------
async def _public_host(host: str) -> bool:
    """Refuse les adresses internes (localhost, réseau privé…). Résolution asynchrone, 5 s maximum."""
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(loop.getaddrinfo(host, None, family=socket.AF_INET), timeout=5)
    except (OSError, asyncio.TimeoutError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def _platform(host: str) -> str:
    h = host.lower()
    for key, name in (("tiktok", "TikTok"), ("instagram", "Instagram"), ("youtu", "YouTube"),
                      ("facebook", "Facebook"), ("fb.watch", "Facebook"), ("pinterest", "Pinterest"), ("pin.it", "Pinterest")):
        if key in h:
            return name
    return h.removeprefix("www.")


def _meta(html: str, prop: str) -> str:
    for pat in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]+content=["\']([^"\']*)',
                rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+(?:property|name)=["\']{prop}["\']'):
        m = re.search(pat, html, re.I)
        if m:
            return html_lib.unescape(m.group(1)).strip()
    return ""


async def _get_limited(client: httpx.AsyncClient, url: str, limit: int) -> bytes | None:
    """Télécharge au plus `limit` octets, uniquement depuis une adresse publique."""
    host = urlparse(url).hostname or ""
    if not host or not await _public_host(host):
        return None
    async with client.stream("GET", url) as r:
        if r.status_code >= 400:
            return None
        chunks, size = [], 0
        async for chunk in r.aiter_bytes():
            size += len(chunk)
            if size > limit:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def _text(raw: bytes | None) -> str:
    return raw.decode("utf-8", errors="replace") if raw else ""


def _tiktok_from_html(html: str) -> dict:
    """Lit la légende et la miniature dans le HTML d'une page TikTok."""
    res = {"caption": "", "author": "", "thumb_url": "", "play_url": ""}
    m = re.search(r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            item = data["__DEFAULT_SCOPE__"]["webapp.video-detail"]["itemInfo"]["itemStruct"]
            res["caption"] = item.get("desc", "") or ""
            res["author"] = (item.get("author") or {}).get("uniqueId", "")
            video = item.get("video") or {}
            res["thumb_url"] = video.get("originCover") or video.get("cover") or video.get("dynamicCover") or ""
            play = video.get("playAddr") or video.get("downloadAddr") or ""
            if not play:
                for br in video.get("bitrateInfo") or []:
                    urls = ((br.get("PlayAddr") or {}).get("UrlList") or [])
                    if urls:
                        play = urls[0]
                        break
            res["play_url"] = play
            if not res["thumb_url"]:
                imgs = ((item.get("imagePost") or {}).get("images") or [])
                if imgs:
                    res["thumb_url"] = (imgs[0].get("imageURL") or {}).get("urlList", [""])[0]
        except (ValueError, KeyError, TypeError, IndexError):
            pass
    if not res["caption"]:
        res["caption"] = _meta(html, "og:description") or _meta(html, "description")
    if not res["thumb_url"]:
        res["thumb_url"] = _meta(html, "og:image")
    return res


async def tiktok_info(c: httpx.AsyncClient, url: str, out: dict, want_video: bool = False) -> str:
    """Récupère légende, auteur et miniature d'une vidéo TikTok. Renvoie l'URL de la miniature."""

    async def oembed(u: str) -> dict | None:
        try:
            r = await c.get("https://www.tiktok.com/oembed", params={"url": u})
        except httpx.HTTPError as e:
            log.info("TikTok oEmbed %s : erreur réseau %s", u, e)
            return None
        log.info("TikTok oEmbed %s : HTTP %s", u, r.status_code)
        if r.status_code == 200:
            try:
                j = r.json()
            except ValueError:
                return None
            if j.get("title") or j.get("thumbnail_url"):
                return j
        return None

    # 1. oEmbed directement avec le lien partagé
    j = await oembed(url)
    html = ""
    if not j:
        # 2. on suit le lien court jusqu'à la vraie page de la vidéo
        try:
            r = await c.get(url)
            final = str(r.url)
            html = r.text if r.status_code < 400 else ""
            log.info("TikTok lien %s -> %s (HTTP %s, %s octets)", url, final.split("?")[0], r.status_code, len(r.content))
        except httpx.HTTPError as e:
            final = url
            log.info("TikTok lien %s : erreur réseau %s", url, e)
        m = re.search(r"tiktok\.com/@([\w.\-]+)/(?:video|photo)/(\d+)", final)
        if m:
            out["url"] = f"https://www.tiktok.com/@{m.group(1)}/video/{m.group(2)}"
            j = await oembed(out["url"])
        elif final != url:
            out["url"] = final.split("?")[0]
            j = await oembed(out["url"])
    if want_video:
        if not html:
            try:
                r = await c.get(out["url"] if "/video/" in out["url"] else url)
                html = r.text if r.status_code < 400 else ""
            except httpx.HTTPError:
                html = ""
        play = _tiktok_from_html(html)["play_url"] if html else ""
        if play:
            try:
                t0 = time.time()
                vr = await c.get(play, headers={"Referer": "https://www.tiktok.com/", "Range": "bytes=0-"})
                if vr.status_code < 400 and 0 < len(vr.content) <= 14 * 1024 * 1024:
                    out["video"] = vr.content
                log.info("TikTok vidéo (page) : HTTP %s, %s Ko en %.1f s", vr.status_code, len(vr.content) // 1000, time.time() - t0)
            except httpx.HTTPError as e:
                log.info("TikTok vidéo (page) : erreur %s", e)
        else:
            log.info("TikTok : adresse de la vidéo absente de la page")
    if j:
        out["caption"], out["author"] = j.get("title", "") or "", j.get("author_name", "") or ""
        if not out["caption"] and html:
            out["caption"] = _tiktok_from_html(html)["caption"]
        return j.get("thumbnail_url", "") or ""
    # 3. dernier recours : lire la page elle-même
    if html:
        res = _tiktok_from_html(html)
        log.info("TikTok page : légende %s, miniature %s", "trouvée" if res["caption"] else "absente",
                 "trouvée" if res["thumb_url"] else "absente")
        out["caption"], out["author"] = res["caption"], res["author"]
        return res["thumb_url"]
    log.info("TikTok : rien de lisible pour %s", url)
    return ""


FB_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"


async def instagram_info(c: httpx.AsyncClient, url: str, out: dict) -> str:
    """Instagram ne montre la légende qu'aux robots d'aperçu de lien (Facebook, WhatsApp…)."""
    clean = url.split("?")[0]
    try:
        r = await c.get(clean, headers={"User-Agent": FB_UA, "Accept-Language": "fr-FR,fr;q=0.9"})
    except httpx.HTTPError as e:
        log.info("Instagram %s : erreur réseau %s", clean, e)
        return ""
    html = r.text[:3_000_000] if r.status_code < 400 else ""
    log.info("Instagram %s : HTTP %s, %s octets", clean, r.status_code, len(r.content))
    if not html:
        return ""
    desc = _meta(html, "og:description") or _meta(html, "description")
    # « 1 234 likes, 56 comments - auteur le 3 novembre 2026: "la légende" »
    m = re.match(r'^.*?(?:comments?|commentaires?)\s*-\s*([\w.]+)[^:]*:\s*["“](.*)["”]\.?\s*$', desc, re.S)
    if m:
        out["author"], desc = m.group(1), m.group(2)
    if not out["author"]:
        t = _meta(html, "og:title")
        m2 = re.match(r"^(.+?) (?:on|sur) Instagram", t)
        if m2:
            out["author"] = m2.group(1)
    out["caption"] = desc
    log.info("Instagram : légende %s", "trouvée" if desc else "absente")
    return _meta(html, "og:image")


async def fetch_link_info(url: str, want_video: bool = False) -> dict:
    """Récupère la légende, l'auteur et la miniature d'une vidéo ou d'une page."""
    out = {"caption": "", "author": "", "thumb": None, "platform": "", "url": url, "video": None}
    if not re.match(r"^https?://", url, re.I):
        return out
    # IPv4 forcé : dans Docker, une route IPv6 absente fait attendre chaque requête jusqu'au délai maximum
    transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=1)
    timeout = httpx.Timeout(10.0, connect=5.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, transport=transport,
                                 headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"}) as c:
        try:
            host = (urlparse(url).hostname or "").lower()
            out["platform"] = _platform(host)
            thumb_url = ""
            if "tiktok" in host:
                thumb_url = await tiktok_info(c, url, out, want_video)
            elif "youtu" in host:
                r = await c.get("https://www.youtube.com/oembed", params={"url": url, "format": "json"})
                if r.status_code == 200:
                    j = r.json()
                    out["caption"], out["author"], thumb_url = j.get("title", ""), j.get("author_name", ""), j.get("thumbnail_url", "")
                page = _text(await _get_limited(c, url, 3_000_000))
                if page:
                    desc = _meta(page, "og:description") or _meta(page, "description")
                    if desc:
                        out["caption"] = f"{out['caption']}\n\n{desc}".strip()
            elif "instagram" in host:
                thumb_url = await instagram_info(c, url, out)
            else:
                t = _text(await _get_limited(c, url, 3_000_000))
                if t:
                    title = _meta(t, "og:title")
                    desc = _meta(t, "og:description") or _meta(t, "description")
                    out["caption"] = "\n\n".join(x for x in (title, desc) if x)
                    thumb_url = _meta(t, "og:image")
                    # Recette structurée (schema.org) présente sur la plupart des sites de cuisine
                    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', t, re.S | re.I):
                        if '"Recipe"' in m.group(1):
                            out["caption"] += "\n\nDonnées structurées de la page :\n" + m.group(1)[:15000]
                            break
            if thumb_url and re.match(r"^https?://", thumb_url):
                raw = await _get_limited(c, thumb_url, 8_000_000)
                if raw:
                    out["thumb"] = raw
        except (httpx.HTTPError, ValueError) as e:
            log.info("Lecture du lien impossible (%s) : %s", url, e)
    return out


IMPORT_PROMPT = """Tu aides à remplir un carnet de recettes personnel, en français.
À partir des éléments ci-dessous (légende d'une vidéo de recette TikTok, Instagram, YouTube ou d'une page web, texte collé par l'utilisateur, et images), retranscris la recette.

{images_desc}

Règles :
- Si une vidéo est jointe, regarde-la ET écoute-la : les ingrédients, quantités et étapes peuvent être dits à l'oral ou écrits à l'écran. Croise avec la légende.
- Sur les captures d'écran, ignore l'interface de l'appli (boutons, « Ajoutez un commentaire », likes, dates, hashtags) : ne garde que la recette.
- N'invente pas de quantité absente : mets "qty": null. Une quantité lisible dans le texte ou sur une image doit être reprise.
- "qty" est un nombre (0.5 pour un demi). "unit" est court : g, kg, ml, cl, l, c. à s., c. à c., pincée, gousse, tranche, sachet, botte… ou "" pour une pièce (ex. 3 œufs).
- "name" est l'ingrédient seul, sans "de" au début.
- Étapes courtes et claires, à l'impératif, dans l'ordre. Corrige les fautes, retire emojis, hashtags et appels à s'abonner.
- Si la légende ne donne que les ingrédients, déduis des étapes simples et logiques, et signale-le dans "notes".
- "seasons" : parmi ["printemps","ete","automne","hiver"] selon la saisonnalité en France des ingrédients frais principaux ; tableau vide si la recette se cuisine toute l'année.
- "category" : une valeur parmi {categories}.
- "prepMin", "cookMin", "servings" : entiers, estime-les raisonnablement s'ils sont absents.
- "coverImageIndex" : numéro de l'image qui montre le mieux le PLAT FINI, terminé et dressé (dans l'assiette, le plat ou la casserole), net et appétissant. Jamais une image d'ingrédients crus, de préparation en cours ou de texte. null s'il n'y a aucune image du plat fini.
- "notes" : une phrase courte sur ce qui manquait ou a été déduit, ou "".
- "tags" : 1 à 4 mots-clés courts en minuscules.

Réponds uniquement avec un objet JSON de cette forme :
{{"title":"Velouté de potimarron","description":"Une phrase qui donne envie.","category":"Entrée","seasons":["automne"],"prepMin":15,"cookMin":30,"servings":4,"ingredients":[{{"qty":1,"unit":"","name":"potimarron"}},{{"qty":20,"unit":"cl","name":"crème liquide"}}],"steps":["Coupe le potimarron en cubes."],"tips":"","tags":["soupe"],"coverImageIndex":0,"notes":""}}
Si les éléments ne contiennent aucune recette exploitable, réponds {{"error":"explication courte en français"}}.

Lien : {url}
Auteur : {author}

Légende de la vidéo / texte de la page :
\"\"\"
{caption}
\"\"\"

Texte ajouté par l'utilisateur :
\"\"\"
{user_text}
\"\"\"
"""


def parse_json_reply(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        a, b = text.find("{"), text.rfind("}")
        if a >= 0 and b > a:
            return json.loads(text[a:b + 1])
        raise


@app.post("/api/import")
async def import_recipe(url: str = Form(""), caption: str = Form(""), source: str = Form(""),
                        images: list[UploadFile] | None = File(None)):
    url = url.strip()
    log.info("Import demandé : lien=%s, texte=%s car., captures=%s", url or "-", len(caption), len(images or []))
    shots: list[bytes] = []
    for f in (images or [])[:MAX_SHOTS]:
        raw = await f.read(MAX_UPLOAD + 1)
        if raw and len(raw) <= MAX_UPLOAD:
            shots.append(raw)

    empty = {"caption": "", "author": "", "thumb": None, "platform": "", "url": url}
    info, video = empty, None
    if url:
        t0 = time.time()
        host = (urlparse(url).hostname or "").lower()
        if any(k in host for k in ("tiktok", "instagram", "youtu", "facebook", "fb.watch")):
            try:
                yd = await asyncio.wait_for(asyncio.to_thread(ytdlp_fetch, url, bool(GEMINI_API_KEY)), timeout=75)
            except asyncio.TimeoutError:
                log.info("yt-dlp abandonné après 75 s : %s", url)
                yd = None
            if yd and (yd["caption"] or yd["thumb_url"] or yd["video"]):
                info = {"caption": yd["caption"], "author": yd["author"], "thumb": None,
                        "platform": _platform(host), "url": yd["url"] or url, "duration": yd.get("duration")}
                video = yd["video"]
                if yd["thumb_url"]:
                    info["thumb"] = await download_image(yd["thumb_url"])
        need_video = bool(GEMINI_API_KEY) and not video and "tiktok" in host
        if need_video or not (info["caption"] or info["thumb"] or video):
            try:
                page = await asyncio.wait_for(fetch_link_info(url, want_video=need_video), timeout=40)
            except asyncio.TimeoutError:
                log.info("Lecture du lien abandonnée après 40 s : %s", url)
                page = {**empty, "platform": _platform(host), "video": None}
            video = video or page.get("video")
            if not (info["caption"] or info["thumb"]):
                info = page
            elif not info["thumb"] and page["thumb"]:
                info["thumb"] = page["thumb"]
        log.info("Lecture du lien en %.1f s (légende %s, miniature %s, vidéo %s)", time.time() - t0,
                 "oui" if info["caption"] else "non", "oui" if info["thumb"] else "non", "oui" if video else "non")
    all_imgs = shots + ([info["thumb"]] if info["thumb"] else [])

    if not (info["caption"].strip() or caption.strip() or all_imgs or video):
        raise HTTPException(422, "Je n'ai rien pu lire depuis ce lien. Colle la description de la vidéo ou ajoute des captures d'écran.")

    if GEMINI_API_KEY:
        return await gemini_import(info, video, url, caption, shots, source)

    if not ANTHROPIC_API_KEY:
        return await free_import(info, url, caption, shots, source)

    lines = []
    for i in range(len(shots)):
        lines.append(f"Image {i} : capture d'écran de la vidéo envoyée par l'utilisateur.")
    if info["thumb"]:
        lines.append(f"Image {len(shots)} : miniature de la vidéo.")
    images_desc = "\n".join(lines) if lines else "Aucune image."

    content: list[dict] = []
    for raw in all_imgs:
        try:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image_b64(raw)}})
        except Exception:  # noqa: BLE001
            content.append({"type": "text", "text": "(image illisible)"})
    content.append({"type": "text", "text": IMPORT_PROMPT.format(
        images_desc=images_desc, categories=json.dumps(CATEGORIES, ensure_ascii=False),
        url=info["url"] or url or "(aucun)", author=info["author"] or "(inconnu)",
        caption=(info["caption"] or "(rien trouvé)")[:20000], user_text=(caption or "(rien)")[:12000])})

    try:
        async with httpx.AsyncClient(timeout=180) as c:
            r = await c.post(f"{ANTHROPIC_BASE_URL}/v1/messages",
                             headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                                      "content-type": "application/json"},
                             json={"model": ANTHROPIC_MODEL, "max_tokens": 4096,
                                   "messages": [{"role": "user", "content": content}]})
    except httpx.HTTPError as e:
        raise HTTPException(502, "Impossible de joindre Claude. Réessaie dans un instant.") from e
    if r.status_code != 200:
        log.warning("API Anthropic %s : %s", r.status_code, r.text[:500])
        msg = {401: "La clé API Anthropic est refusée. Vérifie ANTHROPIC_API_KEY.",
               404: f"Le modèle « {ANTHROPIC_MODEL} » est introuvable. Vérifie ANTHROPIC_MODEL.",
               429: "Trop de demandes envoyées à Claude. Réessaie dans une minute.",
               529: "Claude est surchargé. Réessaie dans une minute."}.get(r.status_code, "Claude n'a pas pu répondre. Réessaie.")
        raise HTTPException(502, msg)

    text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
    try:
        res = parse_json_reply(text)
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(502, "La réponse de Claude était incomplète. Relance l'import.")
    if not isinstance(res, dict) or res.get("error"):
        raise HTTPException(422, f"Pas de recette trouvée : {res.get('error') if isinstance(res, dict) else 'réponse vide'}")

    idx = res.get("coverImageIndex")
    cover = all_imgs[idx] if isinstance(idx, int) and 0 <= idx < len(all_imgs) else (info["thumb"] or (shots[-1] if shots else None))
    photo = None
    if cover:
        try:
            photo = {"id": save_image(cover)}
        except HTTPException:
            photo = None

    res["sourceUrl"] = info["url"] or url or source
    res["photo"] = photo
    draft = clean_recipe(res)
    draft["favorite"] = False
    return {"draft": draft, "notes": _s(res.get("notes"), 400),
            "captionFound": bool(info["caption"].strip()), "platform": info["platform"]}


def caption_needs_video(text: str) -> bool:
    """Faut-il regarder la vidéo, ou la description contient-elle déjà la recette ?"""
    pre = parse_recipe_text(text, "", [], "")
    return not (len(pre["ingredients"]) >= 3 and len(pre["steps"]) >= 2)


async def download_image(img_url: str) -> bytes | None:
    if not re.match(r"^https?://", img_url or ""):
        return None
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(10.0, connect=5.0),
                                     transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
                                     headers={"User-Agent": UA}) as c:
            return await _get_limited(c, img_url, 8_000_000)
    except httpx.HTTPError:
        return None


def jpeg_bytes(raw: bytes, max_side: int = 1600) -> bytes:
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


async def gemini_import(info: dict, video: bytes | None, url: str, caption: str, shots: list[bytes], source: str) -> dict:
    # 1. la description contient déjà la recette : Gemini lit le texte + quelques images de fin (photo)
    # 2. sinon : bande-son + images réparties, bien plus rapide que la vidéo entière
    audio, frames, mode = None, [], "texte"
    if video:
        pre = parse_recipe_text(info["caption"], caption, [], info["author"])
        complete = len(pre["ingredients"]) >= 3 and len(pre["steps"]) >= 2
        if VIDEO_MODE == "full" and not complete:
            mode = "vidéo complète"
        else:
            audio, frames = await asyncio.to_thread(
                extract_media, video, info.get("duration"), not complete, 0 if complete else 6, 4 if complete else 3)
            if complete:
                log.info("Recette complète dans la description : texte + images de fin pour la photo")
                video = None
            elif audio or frames:
                video, mode = None, "son + images"
            else:
                mode = "vidéo complète"
    send_thumb = info["thumb"] and not video and not frames
    imgs = []
    for raw in shots + frames + ([info["thumb"]] if send_thumb else []):
        try:
            imgs.append(jpeg_bytes(raw, 768))
        except Exception:  # noqa: BLE001
            pass
    if video:
        lines = ["Une vidéo est jointe (avec le son)."]
    elif audio:
        lines = ["La bande-son de la vidéo est jointe : écoute ce qui est dit (ingrédients, quantités, étapes)."]
    else:
        lines = ["Pas de vidéo jointe."]
    lines += [f"Image {i} : capture d'écran envoyée par l'utilisateur." for i in range(len(shots))]
    lines += [f"Image {len(shots) + i} : image extraite de la vidéo ({i + 1}/{len(frames)}, dans l'ordre chronologique"
              f"{', vers la fin' if i >= len(frames) - 3 else ''})." for i in range(len(frames))]
    if send_thumb:
        lines.append(f"Image {len(shots)} : miniature de la vidéo.")
    prompt = IMPORT_PROMPT.format(
        images_desc="\n".join(lines), categories=json.dumps(CATEGORIES, ensure_ascii=False),
        url=info["url"] or url or source or "(aucun)", author=info["author"] or "(inconnu)",
        caption=(info["caption"] or "(rien trouvé)")[:20000], user_text=(caption or "(rien)")[:12000])
    log.info("Gemini : envoi en mode %s", mode)
    t0 = time.time()
    try:
        # texte seul : réponse attendue en quelques secondes ; son/vidéo : plus long
        res = await gemini_generate(prompt, video, imgs, audio,
                                    per_model_timeout=25.0 if mode == "texte" else (60.0 if mode == "son + images" else 120.0))
    except GeminiError as e:
        log.info("Gemini indisponible (%s) : import sans IA", e)
        out = await free_import(info, url, caption, shots, source)
        out["notes"] = f"{e} Fiche pré-remplie sans IA : vérifie-la bien."
        return out
    log.info("Gemini a répondu en %.1f s", time.time() - t0)
    if not isinstance(res, dict) or res.get("error"):
        if shots or caption or info["caption"]:
            out = await free_import(info, url, caption, shots, source)
            out["notes"] = "Gemini n'a pas trouvé de recette claire : fiche pré-remplie sans IA, vérifie-la."
            return out
        raise HTTPException(422, f"Pas de recette trouvée : {res.get('error') if isinstance(res, dict) else 'réponse vide'}")
    idx = res.get("coverImageIndex")
    photo = None
    try:
        n = len(shots)
        if isinstance(idx, int) and n <= idx < n + len(frames):
            photo = {"id": save_image(frames[idx - n])}                 # plat fini choisi par Gemini
        elif isinstance(idx, int) and 0 <= idx < n:
            photo = {"id": save_image(crop_video_frame(shots[idx]))}
        elif frames:
            photo = {"id": save_image(frames[-1])}                      # fin de vidéo = plat dressé, en général
        elif info["thumb"]:
            photo = {"id": save_image(info["thumb"])}
        elif shots:
            photo = {"id": save_image(crop_video_frame(shots[0]))}
        log.info("Photo de la fiche : image %s choisie par Gemini", idx)
    except HTTPException:
        photo = None
    res["sourceUrl"] = info["url"] or url or source
    res["photo"] = photo
    draft = clean_recipe(res)
    draft["favorite"] = False
    return {"draft": draft, "notes": _s(res.get("notes"), 400), "platform": info["platform"],
            "captionFound": bool(info["caption"].strip()), "ai": True, "provider": "gemini",
            "video": mode != "texte"}


async def free_import(info: dict, url: str, caption: str, shots: list[bytes], source: str = "") -> dict:
    """Import sans IA : on découpe la légende et le texte lu sur les captures."""
    t0 = time.time()
    texts = await asyncio.gather(*(asyncio.to_thread(ocr_image, raw) for raw in shots))
    ocr_text = "\n".join(t for t in texts if t)
    if shots:
        log.info("OCR de %s capture(s) en %.1f s : %s caractères lus", len(shots), time.time() - t0, len(ocr_text))
    res = parse_recipe_text(info["caption"], caption, [t for t in texts if t], info["author"])
    photo = None
    try:
        if info["thumb"]:
            photo = {"id": save_image(info["thumb"])}
        elif shots:
            photo = {"id": save_image(crop_video_frame(shots[0]))}
    except HTTPException:
        photo = None
    notes = res.pop("notes")
    if info["platform"] and not info["caption"] and not caption and not ocr_text:
        notes = (f"Je n'ai pas pu lire la description sur {info['platform']}. "
                 "Colle-la dans « Texte en plus » ou ajoute des captures d'écran.")
    res["sourceUrl"] = info["url"] or url or source
    res["photo"] = photo
    draft = clean_recipe(res)
    draft["favorite"] = False
    return {"draft": draft, "notes": notes, "captionFound": bool(info["caption"].strip()),
            "platform": info["platform"], "ai": False}


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------
@app.get("/share")
async def share_page():
    # Cible du menu « Partager » (Android) : on sert l'appli, qui lit les paramètres
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
async def service_worker():
    return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/healthz")
async def health():
    return {"ok": True}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
