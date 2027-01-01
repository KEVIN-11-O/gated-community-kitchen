"""Flask backend for Gated Community Kitchen (Emerald Heights)."""

from __future__ import annotations

import base64
import calendar as cal_mod
import csv
import hashlib
import ipaddress
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import quote
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable, Dict, List, Optional

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from db import (
    COLLECTIONS,
    DatabaseManager,
    get_db_manager,
    is_placeholder_avatar,
    resolve_default_human_avatar,
    resolve_default_user_id,
    resolve_food_category_mapping,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gck.app")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DISH_UPLOADS_DIR = os.path.join(STATIC_DIR, "uploads", "dishes")
ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}


class _Rows(list):
    """Rows already in memory, usable like a database cursor."""

    def sort(self, key: str, direction: int = 1) -> "_Rows":  # type: ignore[override]
        return _Rows(sorted(self, key=lambda d: (d.get(key) is not None, d.get(key)), reverse=direction < 0))

    def limit(self, n: int) -> "_Rows":
        return _Rows(self[:n]) if n else self


class _CollectionOnce:
    """One collection for the length of one request: read at most once, and read again after any change to it."""

    def __init__(self, col: Any) -> None:
        self._col = col
        self._rows: Optional[List[Dict[str, Any]]] = None
        self._by_email: Optional[Dict[Any, Dict[str, Any]]] = None
        self._ones: Dict[str, Optional[Dict[str, Any]]] = {}

    def load(self) -> List[Dict[str, Any]]:
        if self._rows is None:
            self._rows = list(self._col.find({}))
        return self._rows

    def find(self, filt: Optional[Dict[str, Any]] = None, *args: Any, **kwargs: Any) -> Any:
        if filt or args or kwargs:
            return self._col.find(filt or {}, *args, **kwargs)
        return _Rows(dict(d) for d in self.load())

    def find_one(self, filt: Optional[Dict[str, Any]] = None, *args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
        if args or kwargs:
            return self._col.find_one(filt or {}, *args, **kwargs)
        filt = filt or {}
        if self._rows is not None and not filt:
            found = self._rows[0] if self._rows else None
        elif self._rows is not None and set(filt) == {"email"} and isinstance(filt["email"], str):
            if self._by_email is None:
                self._by_email = {}
                for d in self._rows:
                    self._by_email.setdefault(d.get("email"), d)
            found = self._by_email.get(filt["email"])
        else:
            key = repr(filt)
            if key not in self._ones:
                self._ones[key] = self._col.find_one(filt)
            found = self._ones[key]
        return dict(found) if found else None

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._col, name)
        if not callable(target) or name in ("count_documents", "distinct", "aggregate"):
            return target

        def changed(*args: Any, **kwargs: Any) -> Any:
            try:
                return target(*args, **kwargs)
            finally:
                self._rows, self._by_email, self._ones = None, None, {}

        return changed


_read_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gck-read")


class RequestReads:
    """The database as one request sees it. The database is in another city, so every question costs a round trip
    (about 60 ms): opening the site asked 40 to 100 of them one after another, the same lists again and again.
    Here each list is fetched once, and preload() fetches several at the same time."""

    def __init__(self, dbm: DatabaseManager) -> None:
        self._dbm = dbm
        self._cols: Dict[str, _CollectionOnce] = {}

    def collection(self, name: str) -> _CollectionOnce:
        if name not in self._cols:
            self._cols[name] = _CollectionOnce(self._dbm.collection(name))
        return self._cols[name]

    def preload(self, *names: str) -> "RequestReads":
        cols = [self.collection(n) for n in names]
        if self._dbm.connected:  # the local file database is in memory already
            list(_read_pool.map(lambda col: col.load(), cols))
        return self

    def __getattr__(self, name: str) -> Any:
        return getattr(self._dbm, name)


def _ensure_persistent_user_avatar(dbm: DatabaseManager, user_doc: Optional[Dict[str, Any]]) -> str:
    """Return a consistent realistic human portrait for a user, persisting it on first assignment."""
    if not user_doc:
        return resolve_default_human_avatar("", "", "customer")
    email = str(user_doc.get("email") or "").strip().lower()
    role = str(user_doc.get("role") or "customer").strip().lower()
    name = str(user_doc.get("name") or "").strip()
    gender = str(user_doc.get("gender") or "").strip().lower()

    role_col_name = "chefs" if role == "chef" else ("delivery_partners" if role == "delivery" else "customers")
    role_doc = dbm.collection(role_col_name).find_one({"email": email}) if email else None
    db_user = dbm.collection("users").find_one({"email": email}) if email else None

    candidates = [
        user_doc.get("profile_picture"),
        user_doc.get("profile_pic"),
        (db_user or {}).get("profile_picture"),
        (db_user or {}).get("profile_pic"),
        (role_doc or {}).get("profile_picture"),
        (role_doc or {}).get("profile_pic"),
    ]
    chosen = next((str(c).strip() for c in candidates if not is_placeholder_avatar(str(c or ""))), "")
    if not chosen:
        chosen = resolve_default_human_avatar(name or (role_doc or {}).get("name", ""), email, role, gender)

    if email:
        if db_user and (
            is_placeholder_avatar(str(db_user.get("profile_picture") or ""))
            or is_placeholder_avatar(str(db_user.get("profile_pic") or ""))
        ):
            dbm.collection("users").update_one(
                {"email": email},
                {"$set": {"profile_picture": chosen, "profile_pic": chosen}},
            )
        if role == "chef" and role_doc and is_placeholder_avatar(str(role_doc.get("profile_pic") or "")):
            dbm.collection("chefs").update_one({"email": email}, {"$set": {"profile_pic": chosen, "profile_picture": chosen}})
        elif role == "delivery" and role_doc and is_placeholder_avatar(str(role_doc.get("profile_picture") or "")):
            dbm.collection("delivery_partners").update_one({"email": email}, {"$set": {"profile_picture": chosen}})
        elif role == "customer" and role_doc and is_placeholder_avatar(str(role_doc.get("profile_picture") or "")):
            dbm.collection("customers").update_one({"email": email}, {"$set": {"profile_picture": chosen}})
    return chosen


def _ensure_user_id(dbm: DatabaseManager, user_doc: Optional[Dict[str, Any]]) -> str:
    """Ensure every user account has a stable canonical user_id persisted in DB."""
    if not user_doc:
        return ""
    email = str(user_doc.get("email") or "").strip().lower()
    role = str(user_doc.get("role") or "customer").strip().lower()
    uid = str(user_doc.get("user_id") or "").strip()
    if not uid and email:
        uid = resolve_default_user_id(email, role)
        dbm.collection("users").update_one({"email": email}, {"$set": {"user_id": uid}})
        if role == "chef":
            dbm.collection("chefs").update_one({"email": email}, {"$set": {"user_id": uid}})
        elif role == "delivery":
            dbm.collection("delivery_partners").update_one({"email": email}, {"$set": {"user_id": uid}})
        else:
            dbm.collection("customers").update_one({"email": email}, {"$set": {"user_id": uid}})
    return uid


def _parse_bool_flag(val: Any) -> Optional[bool]:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "available"):
        return True
    if s in ("false", "0", "no", "unavailable", "sold_out", "sold out"):
        return False
    return None


def _normalize_dish_availability(dish_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize dish availability & stock fields cleanly without falsely blocking valid available items."""
    doc = dict(dish_doc)
    pub_flag = _parse_bool_flag(doc.get("published"))
    doc["published"] = True if pub_flag is None else pub_flag

    accept_pre = bool(_parse_bool_flag(doc.get("acceptPreorder")) or False)
    doc["acceptPreorder"] = accept_pre

    raw_avail = _parse_bool_flag(doc.get("available"))
    if raw_avail is None and doc.get("status") is not None:
        raw_avail = _parse_bool_flag(doc.get("status"))

    raw_qty = doc.get("availableQty")
    has_qty = raw_qty is not None and str(raw_qty).strip() != ""
    qty_num: Optional[int] = None
    if has_qty:
        try:
            qty_num = max(0, int(float(raw_qty)))
        except (TypeError, ValueError):
            qty_num = None
            has_qty = False

    if raw_avail is False:
        doc["available"] = False
        doc["availableQty"] = qty_num if qty_num is not None else 0
    elif raw_avail is True:
        doc["available"] = True
        doc["availableQty"] = qty_num if (qty_num is not None and qty_num > 0) else 15
    else:
        if has_qty and qty_num is not None:
            doc["availableQty"] = qty_num
            doc["available"] = (qty_num > 0) or accept_pre
        else:
            doc["availableQty"] = 15
            doc["available"] = True
    return doc


def _find_food_item(dbm: DatabaseManager, raw_id: Any, fallback_name: str = "") -> Optional[Dict[str, Any]]:
    """Locate a dish in food_items matching int/string id or exact fallback name."""
    if raw_id is not None and str(raw_id).strip() != "":
        found = dbm.collection("food_items").find_one({"id": raw_id})
        if found:
            return found
        try:
            int_id = int(str(raw_id).strip())
            found = dbm.collection("food_items").find_one({"id": int_id})
            if found:
                return found
        except (TypeError, ValueError):
            pass
        found = dbm.collection("food_items").find_one({"id": str(raw_id).strip()})
        if found:
            return found
    fname = str(fallback_name or "").strip().lower()
    if fname:
        for d in dbm.collection("food_items").find({}):
            if str(d.get("name") or "").strip().lower() == fname:
                return d
    return None


def _filter_orders_for_chef(dbm: DatabaseManager, user: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return all orders belonging to this Home Chef by email, user_id, kitchen_name, or line items.
    The kitchen name only counts where no chef email is stored: names can be changed and reused by another chef."""
    u_email = str(user.get("email") or "").strip().lower()
    u_id = _ensure_user_id(dbm, user)
    kitchen_name = str(user.get("kitchen_name") or "").strip().lower()
    all_orders = _clean_docs(dbm.collection("orders").find({}))
    if not kitchen_name and not u_email:
        return all_orders
    matched: List[Dict[str, Any]] = []
    for o in all_orders:
        o_em = str(o.get("chef_email") or "").strip().lower()
        o_cid = str(o.get("chef_id") or "").strip()
        o_kn = str(o.get("chefName") or "").strip().lower()
        items_match = any(
            (u_email and str(it.get("chef_email") or "").strip().lower() == u_email)
            or (kitchen_name and not it.get("chef_email") and str(it.get("chef") or "").strip().lower() == kitchen_name)
            for it in (o.get("items") or [])
        )
        if (
            (u_email and o_em == u_email)
            or (u_id and o_cid == u_id)
            or (kitchen_name and not o_em and o_kn == kitchen_name)
            or items_match
        ):
            matched.append(o)
    matched.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return matched


def _ensure_admin_and_usernames(dbm: DatabaseManager) -> None:
    """Backfill missing usernames/avatars/user_ids on existing accounts and initialize an Admin account if absent."""
    users_col = dbm.collection("users")
    for u in users_col.find({}):
        email = str(u.get("email") or "").strip().lower()
        if not u.get("username") and email:
            base_un = email.split("@")[0].split(".")[0].lower()
            users_col.update_one({"email": email}, {"$set": {"username": base_un}})
        _ensure_user_id(dbm, u)
        _ensure_persistent_user_avatar(dbm, u)

    for d in dbm.collection("food_items").find({}):
        norm = _normalize_dish_availability(d)
        updates: Dict[str, Any] = {}
        if d.get("published") is None:
            updates["published"] = norm["published"]
        if d.get("available") is None or isinstance(d.get("available"), str):
            updates["available"] = norm["available"]
        if d.get("availableQty") is None or (norm["available"] is True and d.get("availableQty") == 0):
            updates["availableQty"] = norm["availableQty"]
        if updates:
            dbm.collection("food_items").update_one({"id": d["id"]}, {"$set": updates})

    existing_admin = users_col.find_one({"role": "admin"})
    if not existing_admin:
        admin_email = (os.getenv("ADMIN_DEFAULT_EMAIL") or "admin@emeraldheights.in").strip().lower()
        admin_password = os.getenv("ADMIN_DEFAULT_PASSWORD") or "Admin@123"
        admin_username = (os.getenv("ADMIN_DEFAULT_USERNAME") or "admin").strip().lower()
        now = _utc_now_iso()
        users_col.insert_one({
            "username": admin_username,
            "email": admin_email,
            "name": "Emerald Heights Admin",
            "role": "admin",
            "flat_no": "Mgmt-01",
            "block": "Clubhouse",
            "kitchen_name": "",
            "password_hash": generate_password_hash(admin_password),
            "active": True,
            "profile_pic": "",
            "created_at": now,
        })
        logger.info("Initialized missing Admin account: %s (username=%s)", admin_email, admin_username)
    elif existing_admin.get("active") is False:
        # Ensure primary Clubhouse admin isn't inadvertently locked out unless explicitly re-disabled via UI
        if not existing_admin.get("username"):
            users_col.update_one({"email": existing_admin["email"]}, {"$set": {"username": "admin"}})


def _build_food_image_prompt(name: str, category: str = "", diet: str = "", description: str = "") -> str:
    """Build a crisp food-photography prompt tailored to the dish name and description."""
    dish_name = name.strip()
    details = [
        f"Authentic homemade {dish_name}",
        f"({diet} {category})".strip() if (diet or category) else "",
        f"Details: {description.strip()}" if description.strip() else "",
    ]
    base_spec = ", ".join(p for p in details if p)
    groq_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if groq_key:
        try:
            from groq import Groq
            client = Groq(api_key=groq_key)
            resp = client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[{
                    "role": "user",
                    "content": (
                        f"Write a single vivid 35-word food photography image prompt for: {base_spec}. "
                        "Focus purely on plated dish appearance, authentic garnishes, warm natural window light, ceramic plate, "
                        "shallow depth of field. Output only the prompt string."
                    ),
                }],
                temperature=0.4,
                max_tokens=90,
            )
            text = (resp.choices[0].message.content or "").strip().strip('"')
            if text:
                return text
        except Exception as exc:
            logger.debug("Groq prompt enhancement skipped: %s", exc)
    return (
        f"Professional overhead appetizing food photography of freshly cooked {base_spec}, "
        "served warm on an artisanal ceramic plate on a clean dining table, natural soft daylight, "
        "crisp textures, authentic Indian home-kitchen presentation, 4k photorealistic, no text or watermark."
    )


def _http_json_post(url: str, body: Dict[str, Any], headers: Dict[str, str], timeout: int = 45) -> bytes:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _image_provider_configured() -> bool:
    """True when an AI image key is set (same keys _generate_food_image_bytes uses)."""
    return any(
        (os.getenv(k) or "").strip()
        for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "HF_TOKEN", "HUGGINGFACE_API_KEY")
    )


def _generate_food_image_bytes(prompt: str) -> tuple[bytes, str, str]:
    """Generate dish image bytes via configured AI provider (Gemini, OpenAI, or Hugging Face).

    Returns (image_bytes, extension, provider_name).
    Raises RuntimeError with code='no_provider_configured' if no AI image key is set.
    """
    gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    hf_token = (os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_API_KEY") or "").strip()

    if not (gemini_key or openai_key or hf_token):
        raise RuntimeError("NO_IMAGE_PROVIDER")

    errors: List[str] = []

    if gemini_key:
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"imagen-3.0-generate-002:predict?key={gemini_key}"
            )
            raw = _http_json_post(
                url,
                {"instances": [{"prompt": prompt}], "parameters": {"sampleCount": 1, "aspectRatio": "4:3"}},
                {},
            )
            data = json.loads(raw.decode("utf-8"))
            b64 = ((data.get("predictions") or [{}])[0]).get("bytesBase64Encoded")
            if b64:
                return base64.b64decode(b64), "png", "gemini-imagen-3"
        except Exception as exc:
            errors.append(f"Gemini Imagen: {exc}")
        try:
            flash_url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.0-flash-preview-image-generation:generateContent?key={gemini_key}"
            )
            raw = _http_json_post(
                flash_url,
                {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
                },
                {},
            )
            data = json.loads(raw.decode("utf-8"))
            parts = (((data.get("candidates") or [{}])[0]).get("content") or {}).get("parts") or []
            for part in parts:
                inline = part.get("inlineData") or part.get("inline_data") or {}
                b64 = inline.get("data")
                if b64:
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                    ext_val = mime.split("/")[-1].lower()
                    return base64.b64decode(b64), ("jpg" if ext_val == "jpeg" else ext_val), "gemini-2.0-flash-image"
        except Exception as exc:
            errors.append(f"Gemini Flash Image: {exc}")

    if openai_key:
        try:
            raw = _http_json_post(
                "https://api.openai.com/v1/images/generations",
                {"model": "gpt-image-1", "prompt": prompt, "size": "1024x1024"},
                {"Authorization": f"Bearer {openai_key}"},
            )
            data = json.loads(raw.decode("utf-8"))
            b64 = ((data.get("data") or [{}])[0]).get("b64_json")
            if b64:
                return base64.b64decode(b64), "png", "openai-gpt-image-1"
            img_url = ((data.get("data") or [{}])[0]).get("url")
            if img_url:
                with urllib.request.urlopen(img_url, timeout=30) as img_resp:
                    return img_resp.read(), "png", "openai-gpt-image-1"
        except Exception as exc:
            errors.append(f"OpenAI Images: {exc}")

    if hf_token:
        try:
            img_bytes = _http_json_post(
                "https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell",
                {"inputs": prompt},
                {"Authorization": f"Bearer {hf_token}", "Accept": "image/png"},
                timeout=60,
            )
            if img_bytes and len(img_bytes) > 512:
                return img_bytes, "png", "huggingface-flux"
        except Exception as exc:
            errors.append(f"HuggingFace FLUX: {exc}")

    raise RuntimeError("; ".join(errors) or "AI image generation failed.")


def _save_dish_image_bytes(dish_name: str, raw_bytes: bytes, ext: str = "png") -> str:
    """Persist generated or uploaded dish image under static/uploads/dishes and return its URL path."""
    os.makedirs(DISH_UPLOADS_DIR, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", dish_name.lower()).strip("-") or "dish"
    clean_ext = ext.lower().lstrip(".")
    if clean_ext not in ALLOWED_IMAGE_EXTENSIONS:
        clean_ext = "png"
    filename = f"dish_{slug[:32]}_{uuid.uuid4().hex[:8]}.{clean_ext}"
    abs_path = os.path.join(DISH_UPLOADS_DIR, filename)
    with open(abs_path, "wb") as fh:
        fh.write(raw_bytes)
    return f"/static/uploads/dishes/{filename}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_doc(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if doc is None:
        return None
    out = dict(doc)
    if "_id" in out:
        out["_id"] = str(out["_id"])
    return out


def _clean_docs(cursor: Any) -> List[Dict[str, Any]]:
    return [_clean_doc(d) for d in cursor if d is not None]


def _parse_order_items(o: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract normalized {name, qty, price} items from an order document."""
    items = o.get("items") or []
    if items:
        parsed: List[Dict[str, Any]] = []
        for it in items:
            qty = max(1, int(it.get("qty", 1)))
            price = int(it.get("price", 0))
            entry = {"name": str(it.get("name") or "").strip(), "qty": qty, "price": price}
            if it.get("revenue") is not None:  # set by _kitchen_share_orders: the item's share of the paid total
                entry["revenue"] = int(it["revenue"])
            parsed.append(entry)
        return parsed
    summary = str(o.get("itemsSummary") or "")
    out: List[Dict[str, Any]] = []
    if summary:
        parts = [p.strip() for p in summary.split(",") if p.strip()]
        total = int(o.get("total", 0))
        per_part_rev = round(total / max(1, len(parts)))
        for part in parts:
            if "x " in part:
                q_str, dname = part.split("x ", 1)
                try:
                    q_val = max(1, int(q_str.strip()))
                except ValueError:
                    q_val = 1
                out.append({"name": dname.strip(), "qty": q_val, "price": round(per_part_rev / q_val)})
            else:
                out.append({"name": part, "qty": 1, "price": per_part_rev})
    return out


# The community is in India: "today", "yesterday" and every sales day run from midnight to midnight there,
# whatever time zone the server uses (Render runs on UTC).
INDIA_TZ = timezone(timedelta(hours=5, minutes=30))


def _india_now() -> datetime:
    return datetime.now(INDIA_TZ)


def _doc_date_str(doc: Dict[str, Any], fallback_date: str) -> str:
    """The Indian calendar day of an order. Older orders stored the UTC day, which put anything placed between
    midnight and 5:30 AM on the day before, so that day is worked out again from created_at."""
    stored = str(doc.get("order_date") or "").strip()[:10]
    created = str(doc.get("created_at") or "").strip()
    if len(created) > 10 and (not stored or created[:10] == stored) and not doc.get("date"):
        created_dt = _parse_iso_dt(created)
        if created_dt:
            return created_dt.astimezone(INDIA_TZ).strftime("%Y-%m-%d")
    raw = str(doc.get("order_date") or doc.get("date") or doc.get("created_at") or "").strip()
    if len(raw) >= 10 and raw[4:5] == "-" and raw[7:8] == "-":
        return raw[:10]
    return fallback_date


def _chef_review_stats(dbm: DatabaseManager) -> Dict[str, Dict[str, Any]]:
    """Real kitchen ratings: the average food_rating of the reviews in the "reviews" collection, per kitchen name."""
    sums: Dict[str, List[float]] = {}
    for r in dbm.collection("reviews").find({}):
        kitchen = str(r.get("chef_name") or "").strip()
        if not kitchen or r.get("food_rating") is None:
            continue
        try:
            value = float(r["food_rating"])
        except (TypeError, ValueError):
            continue
        entry = sums.setdefault(kitchen, [0.0, 0])
        entry[0] += value
        entry[1] += 1
    return {k: {"rating": round(total / count, 2), "review_count": count} for k, (total, count) in sums.items()}


def _with_real_rating(chef: Optional[Dict[str, Any]], stats: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Copy of a chef document for the browser: rating/review_count come from real reviews only.
    A kitchen with no reviews gets rating None and review_count 0 (the stored seed "rating" field is left untouched)."""
    if not chef:
        return chef
    kitchen = str(chef.get("kitchen_name") or chef.get("name") or "").strip()
    real = stats.get(kitchen)
    out = dict(chef)
    out["rating"] = real["rating"] if real else None
    out["review_count"] = real["review_count"] if real else 0
    return out


# ----------------------------------------------------------------------------- the one sales rule
ADMIN_NO_ORDERING = "Admins cannot use the cart, checkout or place orders. Sign in with a resident account to order."
NON_SALE_STATUSES = ("Cancelled", "Rejected by Home Chef")


def _order_counts_as_sale(order: Dict[str, Any]) -> bool:
    """An order counts as a sale from the moment it is placed, while it is accepted, cooked, packed and on its
    way, and once delivered. Only rejected and cancelled orders (both refunded) never count."""
    return order.get("status") not in NON_SALE_STATUSES


def _split_by_weight(amount: int, weights: List[int]) -> List[int]:
    """Split an integer amount over weights so the parts always add up to exactly `amount`."""
    if not weights:
        return []
    if sum(weights) <= 0:
        weights = [1] * len(weights)
    total_w, cum, prev, parts = sum(weights), 0, 0, []
    for w in weights:
        cum += w
        cur = round(amount * cum / total_w)
        parts.append(cur - prev)
        prev = cur
    return parts


def _kitchen_share_orders(orders: List[Dict[str, Any]], kitchen_name: str = "", chef_email: str = "") -> List[Dict[str, Any]]:
    """Every order reduced to one kitchen's part (no kitchen = whole orders): only that kitchen's items, and their
    share of the paid (discounted) total and of the platform commission. Checkout makes one order per kitchen now,
    but an old order whose chefName is another kitchen can still hold this kitchen's dishes. Each item gets a "revenue" (its share
    of the paid total), so item revenues always add up to the order's total."""
    kitchen_lc = str(kitchen_name or "").strip().lower()
    email_lc = str(chef_email or "").strip().lower()
    out: List[Dict[str, Any]] = []
    for o in orders:
        order_kitchen = str(o.get("chefName") or "").strip().lower()
        order_email = str(o.get("chef_email") or "").strip().lower()
        raw_items = [it for it in (o.get("items") or []) if isinstance(it, dict)]
        if raw_items:
            items = [dict(it) for it in raw_items]
        else:  # old orders without item lines: rebuild them from the summary; they belong to the order's kitchen
            items = [{"name": it["name"], "qty": it["qty"], "price": it["price"]} for it in _parse_order_items(o)]

        def mine(it: Dict[str, Any]) -> bool:
            if not kitchen_lc and not email_lc:
                return True
            it_kitchen = str(it.get("chef") or "").strip().lower()
            it_email = str(it.get("chef_email") or "").strip().lower()
            if it_kitchen or it_email:
                return bool((kitchen_lc and it_kitchen == kitchen_lc) or (email_lc and it_email == email_lc))
            return bool((kitchen_lc and order_kitchen == kitchen_lc) or (email_lc and order_email == email_lc))

        if not items:
            if mine({}):
                out.append(dict(o))
            continue
        flags = [mine(it) for it in items]
        if not any(flags):
            continue
        total = int(o.get("total", 0) or 0)
        comm = int(o.get("platform_commission", round(total * 0.10)) or 0)
        weights = [max(1, int(it.get("qty", 1) or 1)) * max(0, int(it.get("price", 0) or 0)) for it in items]
        rev_parts = _split_by_weight(total, weights)
        comm_parts = _split_by_weight(comm, weights)
        for it, rev in zip(items, rev_parts):
            it["revenue"] = rev
        part = dict(o)
        if all(flags):
            part["items"] = items
        else:
            kept = [it for it, f in zip(items, flags) if f]
            part["items"] = kept
            part["total"] = sum(r for r, f in zip(rev_parts, flags) if f)
            part["platform_commission"] = sum(c for c, f in zip(comm_parts, flags) if f)
            part["chef_net_earning"] = part["total"] - part["platform_commission"]
            part["itemsSummary"] = ", ".join(f"{max(1, int(it.get('qty', 1) or 1))}x {it.get('name', '')}" for it in kept)
            part["kitchen_share"] = True
        out.append(part)
    return out


def _chef_sales_orders(orders: List[Dict[str, Any]], kitchen_name: str = "", chef_email: str = "") -> List[Dict[str, Any]]:
    """THE helper for a kitchen's sales: its part of every order that counts as a sale. The earnings cards, the
    sales chart (sales_by_day), the demand list and the top items are all computed from this one list."""
    return [o for o in _kitchen_share_orders(orders, kitchen_name, chef_email) if _order_counts_as_sale(o)]


def _compute_period_earnings(orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    counted = [o for o in orders if _order_counts_as_sale(o)]
    gross = sum(int(o.get("total", 0)) for o in counted)
    comm = sum(int(o.get("platform_commission", round(int(o.get("total", 0)) * 0.10))) for o in counted)
    active_count = len(counted)
    return {
        "total_sales": gross,
        "platform_commission": comm,
        "chef_net_earnings": max(0, gross - comm),
        "commission_rate_pct": 10,
        "orders_count": active_count,
    }


def _compute_calendar_report(
    dbm: DatabaseManager,
    month_str: Optional[str] = None,
    selected_date: Optional[str] = None,
    kitchen_name: str = "",
) -> Dict[str, Any]:
    """Compute daily calendar grid, selected day orders/items, and Daily/Weekly/Monthly summaries."""
    now_dt = _india_now()
    today_str = now_dt.strftime("%Y-%m-%d")
    if not month_str or not re.match(r"^\d{4}-\d{2}$", month_str):
        month_str = now_dt.strftime("%Y-%m")
    if not selected_date or not re.match(r"^\d{4}-\d{2}-\d{2}$", selected_date):
        selected_date = today_str if today_str.startswith(month_str) else f"{month_str}-01"

    year, month = int(month_str[:4]), int(month_str[5:7])
    days_in_month = cal_mod.monthrange(year, month)[1]
    first_weekday = cal_mod.monthrange(year, month)[0]  # 0=Mon .. 6=Sun

    all_orders = _clean_docs(dbm.collection("orders").find({}))
    if kitchen_name:
        # A kitchen's calendar uses its part of every order (mixed carts included), like its other sales figures;
        # rejected/cancelled ones stay listed but never count (_compute_period_earnings applies the sales rule).
        chef_doc = dbm.collection("chefs").find_one({"kitchen_name": kitchen_name})
        scoped_orders = _kitchen_share_orders(all_orders, kitchen_name, str((chef_doc or {}).get("email") or ""))
    else:
        scoped_orders = all_orders

    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for o in scoped_orders:
        dstr = _doc_date_str(o, today_str)
        by_date.setdefault(dstr, []).append(o)

    day_cells: List[Dict[str, Any]] = []
    for day_num in range(1, days_in_month + 1):
        dstr = f"{month_str}-{day_num:02d}"
        d_orders = by_date.get(dstr, [])
        metrics = _compute_period_earnings(d_orders)
        day_cells.append({
            "date": dstr,
            "day": day_num,
            "orders_count": metrics["orders_count"],
            "total_sales": metrics["total_sales"],
            "chef_net_earnings": metrics["chef_net_earnings"],
        })

    selected_orders = by_date.get(selected_date, [])
    selected_summary = _compute_period_earnings(selected_orders)
    item_sales_map: Dict[str, Dict[str, Any]] = {}
    for o in selected_orders:
        if not _order_counts_as_sale(o):
            continue
        for it in _parse_order_items(o):
            name = it["name"] or "Homemade Dish"
            entry = item_sales_map.setdefault(name, {"dish_name": name, "qty": 0, "revenue": 0})
            entry["qty"] += it["qty"]
            entry["revenue"] += it["revenue"] if it.get("revenue") is not None else it["qty"] * (it["price"] or 0)
    selected_day_item_sales = sorted(item_sales_map.values(), key=lambda x: (-x["revenue"], -x["qty"]))

    try:
        sel_dt = datetime.strptime(selected_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        sel_dt = now_dt
    week_start_str = (sel_dt - timedelta(days=6)).strftime("%Y-%m-%d")

    weekly_orders = [
        o for o in scoped_orders
        if week_start_str <= _doc_date_str(o, today_str) <= selected_date
    ]
    monthly_orders = [
        o for o in scoped_orders
        if _doc_date_str(o, today_str).startswith(month_str)
    ]

    return {
        "month": month_str,
        "month_label": datetime(year, month, 1).strftime("%B %Y"),
        "first_weekday": first_weekday,
        "selected_date": selected_date,
        "days": day_cells,
        "selected_day_summary": selected_summary,
        "selected_day_orders": selected_orders,
        "selected_day_item_sales": selected_day_item_sales,
        "period_summaries": {
            "daily": _compute_period_earnings(by_date.get(today_str, [])),
            "weekly": _compute_period_earnings(weekly_orders),
            "monthly": _compute_period_earnings(monthly_orders),
        },
    }


def _compute_chef_sales(
    dbm: DatabaseManager,
    kitchen_name: str,
    chef_email: str,
    month_str: str = "",
    date_from: str = "",
    date_to: str = "",
    order_limit: int = 200,
) -> Dict[str, Any]:
    """One kitchen's "My Sales" page: the quick periods, one month as a calendar, and the chosen day or range."""
    now = _india_now()
    day = lambda n: (now - timedelta(days=n)).strftime("%Y-%m-%d")
    today = day(0)
    month_start = now.replace(day=1)
    last_month_end = month_start - timedelta(days=1)

    def valid(d: str) -> str:
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return ""

    date_from = valid(date_from) or today
    date_to = valid(date_to) or date_from
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    if not valid(f"{month_str}-01"):
        month_str = today[:7]

    rows = [
        (_doc_date_str(o, today), o)
        for o in _kitchen_share_orders(_clean_docs(dbm.collection("orders").find({})), kitchen_name, chef_email)
    ]

    def figures(orders: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Sales of some orders, with what is really delivered kept apart from what is still on its way."""
        out = _compute_period_earnings(orders)
        done = _compute_period_earnings([o for o in orders if o.get("status") in DELIVERED_STATUSES])
        out["delivered"] = {"orders_count": done["orders_count"], "total_sales": done["total_sales"], "chef_net_earnings": done["chef_net_earnings"]}
        out["in_progress"] = {
            "orders_count": out["orders_count"] - done["orders_count"],
            "total_sales": out["total_sales"] - done["total_sales"],
            "chef_net_earnings": out["chef_net_earnings"] - done["chef_net_earnings"],
        }
        out["not_counted"] = len(orders) - out["orders_count"]
        out["average_order"] = round(out["total_sales"] / out["orders_count"]) if out["orders_count"] else 0
        return out

    def period(key: str, label: str, first: str, last: str) -> Dict[str, Any]:
        return {"key": key, "label": label, "from": first, "to": last,
                **figures([o for d, o in rows if first <= d <= last])}

    def placed_at(o: Dict[str, Any]) -> Optional[datetime]:
        dt = _parse_iso_dt(o.get("created_at"))
        return dt.astimezone(INDIA_TZ) if dt else None

    def compare() -> Dict[str, Any]:
        """The same stretch of time just before. A period that runs up to now is compared up to the same time of
        day, so a morning is never measured against a whole day."""
        first, last = datetime.strptime(date_from, "%Y-%m-%d"), datetime.strptime(date_to, "%Y-%m-%d")
        month_end = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        if first.day == 1 and first < last and last <= month_end and (last == month_end or date_to == today):
            prev_end = first - timedelta(days=1)
            p_first = prev_end.replace(day=1)
            p_last = prev_end if last == month_end else min(prev_end, p_first + (last - first))
            label = "the month before" if last == month_end else "the same days last month"
        else:
            length = (last - first).days + 1
            p_first, p_last = first - timedelta(days=length), first - timedelta(days=1)
            label = "the day before" if length == 1 else f"the {length} days before"
        a, b = p_first.strftime("%Y-%m-%d"), p_last.strftime("%Y-%m-%d")
        orders = []
        for d, o in rows:
            if not a <= d <= b:
                continue
            at = placed_at(o)
            if date_to == today and d == b and at and at.time() > now.time():
                continue
            orders.append(o)
        if date_from == date_to == today:
            label = "yesterday by this time"
        m = _compute_period_earnings(orders)
        return {"label": label, "from": a, "to": b, "chef_net_earnings": m["chef_net_earnings"], "orders_count": m["orders_count"]}

    def trend() -> List[Dict[str, Any]]:
        """Bars for the chart: each day of the range, or the 7 days that show one chosen day in context."""
        last = datetime.strptime(date_to, "%Y-%m-%d")
        length = (last - datetime.strptime(date_from, "%Y-%m-%d")).days + 1
        if length == 1:
            last = min(last + timedelta(days=3), datetime.strptime(max(today, date_to), "%Y-%m-%d"))
            length = 7
        out = []
        for n in range(min(length, 31) - 1, -1, -1):
            d = (last - timedelta(days=n)).strftime("%Y-%m-%d")
            f = figures(by_day.get(d, []))
            out.append({"date": d, "earned": f["delivered"]["chef_net_earnings"], "in_progress": f["in_progress"]["chef_net_earnings"],
                        "orders_count": f["orders_count"], "selected": date_from <= d <= date_to})
        return out

    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for d, o in rows:
        by_day.setdefault(d, []).append(o)
    year, month = int(month_str[:4]), int(month_str[5:7])
    first_weekday, days_in_month = cal_mod.monthrange(year, month)
    days = []
    for n in range(1, days_in_month + 1):
        d = f"{month_str}-{n:02d}"
        m = _compute_period_earnings(by_day.get(d, []))
        days.append({"date": d, "day": n, "orders_count": m["orders_count"], "total_sales": m["total_sales"], "chef_net_earnings": m["chef_net_earnings"]})

    chosen = sorted(((d, o) for d, o in rows if date_from <= d <= date_to), key=lambda x: str(x[1].get("created_at") or x[0]), reverse=True)
    dishes: Dict[str, Dict[str, Any]] = {}
    for _, o in chosen:
        if not _order_counts_as_sale(o):
            continue
        for it in _parse_order_items(o):
            e = dishes.setdefault(it["name"] or "Homemade Dish", {"dish_name": it["name"] or "Homemade Dish", "qty": 0, "revenue": 0})
            e["qty"] += it["qty"]
            e["revenue"] += it["revenue"] if it.get("revenue") is not None else it["qty"] * (it["price"] or 0)
    hours: Dict[int, int] = {}
    for _, o in chosen:
        at = placed_at(o)
        if at and _order_counts_as_sale(o):
            hours[at.hour] = hours.get(at.hour, 0) + 1
    # With fewer than 5 orders a "busiest time" would only be chance.
    busiest = max(hours, key=lambda h: (hours[h], -h)) if sum(hours.values()) >= 5 else None

    return {
        "today": today,
        "periods": [
            period("today", "Today", today, today),
            period("yesterday", "Yesterday", day(1), day(1)),
            period("day_before", "Day before yesterday", day(2), day(2)),
            period("week", "Last 7 days", day(6), today),
            period("month", "This month", f"{today[:7]}-01", today),
            period("last_month", "Last month", last_month_end.strftime("%Y-%m-01"), last_month_end.strftime("%Y-%m-%d")),
        ],
        "month": month_str,
        "month_label": datetime(year, month, 1).strftime("%B %Y"),
        "month_summary": period("calendar", "", f"{month_str}-01", f"{month_str}-{days_in_month:02d}"),
        "first_weekday": first_weekday,
        "days": days,
        "selected": {
            **period("selected", "", date_from, date_to),
            "previous": compare(),
            "trend": trend(),
            "busiest_hour": busiest,
            "dishes": sorted(dishes.values(), key=lambda x: (-x["revenue"], -x["qty"])),
            "orders": [
                {
                    "id": o.get("id"),
                    "date": d,
                    "time": o.get("order_time") or "",
                    "created_at": o.get("created_at") or "",
                    "items": o.get("itemsSummary") or "",
                    "customer": o.get("customerName") or "Resident",
                    "status": o.get("status") or "",
                    "total": int(o.get("total", 0) or 0),
                    "earning": _compute_period_earnings([o])["chef_net_earnings"],
                    "counts": _order_counts_as_sale(o),
                    "delivered": o.get("status") in DELIVERED_STATUSES,
                }
                for d, o in (chosen[:order_limit] if order_limit else chosen)
            ],
            "orders_listed": min(len(chosen), order_limit or len(chosen)),
            "orders_all": len(chosen),
        },
    }


def _compute_dish_sales_metrics(
    dishes: List[Dict[str, Any]],
    all_orders: List[Dict[str, Any]],
    waste_docs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compute actual item-level prepared, sold, remaining, waste, sales %, unsold %, and revenue."""
    now_dt = _india_now()
    today_str = now_dt.strftime("%Y-%m-%d")
    week_start_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")

    dish_price_map = {str(d.get("name") or ""): int(d.get("price", 0)) for d in dishes if d.get("name")}
    dish_id_map = {d.get("id"): d for d in dishes if d.get("id") is not None}

    sold_by_id: Dict[Any, int] = {}
    rev_by_id: Dict[Any, int] = {}
    sold_by_name: Dict[str, int] = {}
    rev_by_name: Dict[str, int] = {}
    daily_sold_by_name: Dict[str, int] = {}
    weekly_sold_by_name: Dict[str, int] = {}

    for o in all_orders:
        if not _order_counts_as_sale(o):
            continue
        odate = _doc_date_str(o, today_str)
        is_today = odate == today_str
        is_week = week_start_str <= odate <= today_str
        for it in _parse_order_items(o):
            did = it.get("id")
            dname = str(it.get("name") or "").strip()
            qty = int(it.get("qty", 1) or 0)
            unit_price = int(it.get("price") or dish_price_map.get(dname, 0) or (dish_id_map.get(did, {}).get("price", 0) if did in dish_id_map else 0))
            # Kitchen-share orders carry each item's part of the paid total; older paths fall back to list price.
            rev = int(it["revenue"]) if it.get("revenue") is not None else qty * unit_price
            if did is not None:
                sold_by_id[did] = sold_by_id.get(did, 0) + qty
                rev_by_id[did] = rev_by_id.get(did, 0) + rev
            if dname:
                sold_by_name[dname] = sold_by_name.get(dname, 0) + qty
                rev_by_name[dname] = rev_by_name.get(dname, 0) + rev
                if is_today:
                    daily_sold_by_name[dname] = daily_sold_by_name.get(dname, 0) + qty
                if is_week:
                    weekly_sold_by_name[dname] = weekly_sold_by_name.get(dname, 0) + qty

    waste_by_name: Dict[str, int] = {}
    for w in waste_docs:
        wname = str(w.get("dish_name") or "").strip()
        if wname:
            waste_by_name[wname] = waste_by_name.get(wname, 0) + int(w.get("leftover_qty", 0) or 0)

    items_perf: List[Dict[str, Any]] = []
    tot_prepared = 0
    tot_sold = 0
    tot_remaining = 0
    tot_discarded = 0
    tot_revenue = 0

    for d in dishes:
        did = d.get("id")
        dname = str(d.get("name") or "").strip()
        sold_qty = sold_by_id.get(did, 0) if (did in sold_by_id) else sold_by_name.get(dname, 0)
        revenue = rev_by_id.get(did, 0) if (did in rev_by_id) else rev_by_name.get(dname, 0)
        remaining_qty = max(0, int(d.get("availableQty", 0) or 0))
        confirmed_waste = waste_by_name.get(dname, 0)
        batch_base = int(d.get("maxDailyQty") or 0)
        prepared_qty = max(sold_qty + remaining_qty + confirmed_waste, batch_base)

        sales_pct = round((sold_qty / prepared_qty) * 100, 1) if prepared_qty > 0 else 0.0
        unsold_pct = round((remaining_qty / prepared_qty) * 100, 1) if prepared_qty > 0 else 0.0

        if sold_qty > 0 and sales_pct >= 65.0:
            perf_status = "High Sales"
        elif sold_qty > 0 and sales_pct >= 30.0:
            perf_status = "Medium Sales"
        else:
            perf_status = "Low Sales"

        is_healthy = bool(d.get("is_healthy", False))
        display_cat = str(d.get("healthy_subcategory") or d.get("category") or "Normal Food")

        items_perf.append({
            "dish_id": did,
            "dish_name": dname,
            "category": str(d.get("category") or "Breakfast"),
            "display_category": display_cat,
            "food_type": "Healthy" if is_healthy else "Normal",
            "is_healthy": is_healthy,
            "healthy_subcategory": str(d.get("healthy_subcategory") or ""),
            "chef": str(d.get("chef") or ""),
            "price": int(d.get("price", 0) or 0),
            "published": bool(d.get("published", True)),
            "available": bool(d.get("available", remaining_qty > 0)),
            "prepared_qty": prepared_qty,
            "sold_qty": sold_qty,
            "daily_sold_qty": daily_sold_by_name.get(dname, 0),
            "weekly_sold_qty": weekly_sold_by_name.get(dname, 0),
            "remaining_qty": remaining_qty,
            "discarded_qty": confirmed_waste,
            "sales_pct": sales_pct,
            "unsold_pct": unsold_pct,
            "revenue": revenue,
            "performance_status": perf_status,
            "created_date": _doc_date_str(d, today_str),
        })

        tot_prepared += prepared_qty
        tot_sold += sold_qty
        tot_remaining += remaining_qty
        tot_discarded += confirmed_waste
        tot_revenue += revenue

    high_selling = sorted([x for x in items_perf if x["performance_status"] == "High Sales"], key=lambda x: (-x["sold_qty"], -x["revenue"]))
    low_selling = sorted([x for x in items_perf if x["performance_status"] == "Low Sales"], key=lambda x: (x["sales_pct"], x["sold_qty"]))

    overall_sales_pct = round((tot_sold / tot_prepared) * 100, 1) if tot_prepared > 0 else 0.0
    overall_unsold_pct = round((tot_remaining / tot_prepared) * 100, 1) if tot_prepared > 0 else 0.0

    return {
        "food_performance": items_perf,
        "high_selling_foods": high_selling,
        "low_selling_foods": low_selling,
        "totals": {
            "total_prepared": tot_prepared,
            "total_sold": tot_sold,
            "total_remaining": tot_remaining,
            "total_discarded_waste": tot_discarded,
            "total_revenue": tot_revenue,
            "sales_pct": overall_sales_pct,
            "unsold_pct": overall_unsold_pct,
        },
    }


def _compute_chef_insights(dbm: DatabaseManager, kitchen_name: str = "") -> Dict[str, Any]:
    """Compute daily/weekly/monthly earnings, actual dish sales %, waste vs remaining stock, and demand."""
    now_dt = _india_now()
    today_str = now_dt.strftime("%Y-%m-%d")
    week_start_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    month_str = now_dt.strftime("%Y-%m")

    all_orders = list(dbm.collection("orders").find({}))
    chef_doc = dbm.collection("chefs").find_one({"kitchen_name": kitchen_name}) if kitchen_name else None
    chef_email = str((chef_doc or {}).get("email") or "")
    # One list for every figure below: this kitchen's part of each order that counts as a sale.
    active_chef_orders = _chef_sales_orders(all_orders, kitchen_name, chef_email)

    today_orders = [o for o in active_chef_orders if _doc_date_str(o, today_str) == today_str]
    week_orders = [o for o in active_chef_orders if week_start_str <= _doc_date_str(o, today_str) <= today_str]
    month_orders = [o for o in active_chef_orders if _doc_date_str(o, today_str).startswith(month_str)]

    overall_earnings = _compute_period_earnings(active_chef_orders)
    today_earnings = _compute_period_earnings(today_orders)
    weekly_earnings = _compute_period_earnings(week_orders)
    monthly_earnings = _compute_period_earnings(month_orders)

    dishes = list(dbm.collection("food_items").find({}))
    if kitchen_name:
        dishes = [d for d in dishes if d.get("chef") == kitchen_name]

    waste_docs = list(dbm.collection("food_waste_records").find({}))
    if kitchen_name:
        scoped_waste = [w for w in waste_docs if w.get("chef_name") == kitchen_name]
    else:
        scoped_waste = waste_docs

    perf_bundle = _compute_dish_sales_metrics(dishes, active_chef_orders, scoped_waste)
    perf_items = perf_bundle["food_performance"]
    totals = perf_bundle["totals"]

    demand_predictions = []
    for item in perf_items:
        sold_qty = item["sold_qty"]
        max_cap = item["prepared_qty"]
        recommended_prep = sold_qty if sold_qty > 0 else item["remaining_qty"]
        demand_predictions.append({
            "dish_id": item["dish_id"],
            "dish_name": item["dish_name"],
            "historical_orders": sold_qty,
            "current_ready_qty": item["remaining_qty"],
            "max_daily_qty": max_cap,
            "predicted_demand": sold_qty,
            "recommended_max_daily_qty": recommended_prep,
            "revenue": item["revenue"],
            "sales_pct": item["sales_pct"],
            "trend": item["performance_status"],
        })

    top_revenue_items = sorted(
        [
            {
                "dish_name": item["dish_name"],
                "qty_sold": item["sold_qty"],
                "revenue": item["revenue"],
                "sales_pct": item["sales_pct"],
                "performance_status": item["performance_status"],
            }
            for item in perf_items
        ],
        key=lambda x: (-x["revenue"], -x["qty_sold"]),
    )[:8]

    return {
        # "Daily" means today only (same sales rule: cancelled/rejected orders never count).
        "daily_earnings": {
            "total_sales": today_earnings["total_sales"],
            "platform_commission": today_earnings["platform_commission"],
            "chef_net_earnings": today_earnings["chef_net_earnings"],
            "commission_rate_pct": 10,
            "orders_count": today_earnings["orders_count"],
            "today_sales": today_earnings["total_sales"],
            "today_orders_count": today_earnings["orders_count"],
        },
        "all_time_earnings": overall_earnings,
        # The "Sales vs Net Earnings" chart: same sales list, per day.
        "sales_by_day": [
            {"date": day, "gross": m["total_sales"], "net": m["chef_net_earnings"], "orders_count": m["orders_count"]}
            for day, m in sorted(
                (d, _compute_period_earnings([o for o in active_chef_orders if _doc_date_str(o, today_str) == d]))
                for d in {_doc_date_str(o, today_str) for o in active_chef_orders}
            )
        ],
        "weekly_earnings": weekly_earnings,
        "monthly_earnings": monthly_earnings,
        "top_revenue_items": top_revenue_items,
        "food_performance": perf_items,
        "high_selling_foods": perf_bundle["high_selling_foods"],
        "low_selling_foods": perf_bundle["low_selling_foods"],
        "waste_summary": {
            "total_prepared": totals["total_prepared"],
            "total_sold": totals["total_sold"],
            "total_remaining": totals["total_remaining"],
            "total_leftover": totals["total_discarded_waste"],
            "sales_pct": totals["sales_pct"],
            "unsold_pct": totals["unsold_pct"],
            "waste_pct": round((totals["total_discarded_waste"] / totals["total_prepared"]) * 100, 1) if totals["total_prepared"] else 0.0,
            "efficiency_pct": totals["sales_pct"],
        },
        "demand_prediction": demand_predictions,
    }


def _compute_delivery_insights(dbm: DatabaseManager, partner_email: str = "") -> Dict[str, Any]:
    """Compute delivery partner order queues, transparent charges/commission, daily/weekly/monthly earnings, and ratings."""
    now_dt = _india_now()
    today_str = now_dt.strftime("%Y-%m-%d")
    week_start_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    month_str = now_dt.strftime("%Y-%m")

    all_orders = _clean_docs(dbm.collection("orders").find({}))
    dispatch_statuses = {
        "Order Accepted by Home Chef",
        "Food Preparation Started",
        "Food Ready for Delivery",
        "Delivery Partner Assigned",
        "Picked Up",
        "Out for Delivery",
        "Delivered",
        "Order Delivered",
    }
    relevant_orders = [
        o for o in all_orders
        if o.get("status") in dispatch_statuses
        and (
            not partner_email
            or not o.get("deliveryPartnerEmail")
            or o.get("deliveryPartnerEmail") == partner_email
            or o.get("status") in ("Order Accepted by Home Chef", "Food Preparation Started", "Food Ready for Delivery")
        )
    ]

    pending_cnt = sum(1 for o in relevant_orders if o.get("status") in ("Order Accepted by Home Chef", "Food Preparation Started", "Food Ready for Delivery"))
    accepted_cnt = sum(1 for o in relevant_orders if o.get("status") == "Delivery Partner Assigned")
    picked_up_cnt = sum(1 for o in relevant_orders if o.get("status") in ("Picked Up", "Out for Delivery"))
    delivered_orders = [o for o in relevant_orders if o.get("status") in ("Delivered", "Order Delivered")]

    def _charge(o: Dict[str, Any]) -> int:
        return int(o.get("delivery_charge", 25))

    def _comm(o: Dict[str, Any]) -> int:
        if o.get("delivery_commission") is not None:
            return int(o["delivery_commission"])
        pct = int(o.get("delivery_commission_pct", 80))
        return round(_charge(o) * pct / 100)

    def _sum_delivery(olist: List[Dict[str, Any]]) -> Dict[str, Any]:
        tot_charges = sum(_charge(o) for o in olist)
        tot_comm = sum(_comm(o) for o in olist)
        return {
            "completed_count": len(olist),
            "total_delivery_charges": tot_charges,
            "total_commission": tot_comm,
            "platform_share": max(0, tot_charges - tot_comm),
        }

    today_del = [o for o in delivered_orders if _doc_date_str(o, today_str) == today_str]
    week_del = [o for o in delivered_orders if week_start_str <= _doc_date_str(o, today_str) <= today_str]
    month_del = [o for o in delivered_orders if _doc_date_str(o, today_str).startswith(month_str)]

    charges_breakdown = [
        {
            "order_id": o.get("id"),
            "customer_name": o.get("customerName"),
            "customer_flat": o.get("customerFlat"),
            "status": o.get("status"),
            "order_amount": int(o.get("total", 0)),
            "delivery_charge": _charge(o),
            "commission_pct": int(o.get("delivery_commission_pct", 80)),
            "commission_earned": _comm(o),
            "platform_share": max(0, _charge(o) - _comm(o)),
            "order_date": _doc_date_str(o, today_str),
        }
        for o in relevant_orders
    ]

    all_reviews = _clean_docs(dbm.collection("reviews").find({}))
    delivery_reviews = [
        r for r in all_reviews
        if (r.get("delivery_rating") is not None or r.get("delivery_comment"))
        and (not partner_email or not r.get("delivery_partner_email") or r.get("delivery_partner_email") == partner_email)
    ]
    avg_del_rating = (
        round(sum(float(r.get("delivery_rating", r.get("rating", 5.0))) for r in delivery_reviews) / len(delivery_reviews), 2)
        if delivery_reviews
        else 0.0
    )

    return {
        "counts": {
            "pending": pending_cnt,
            "accepted": accepted_cnt,
            "picked_up": picked_up_cnt,
            "delivered": len(delivered_orders),
            "total_assigned": len(relevant_orders),
        },
        "overall_earnings": _sum_delivery(delivered_orders),
        "daily_earnings": _sum_delivery(today_del),
        "weekly_earnings": _sum_delivery(week_del),
        "monthly_earnings": _sum_delivery(month_del),
        "charges_breakdown": charges_breakdown,
        "delivery_reviews": delivery_reviews,
        "average_delivery_rating": avg_del_rating,
    }


def _compute_delivery_calendar_report(
    dbm: DatabaseManager,
    month_str: Optional[str] = None,
    selected_date: Optional[str] = None,
    partner_email: str = "",
) -> Dict[str, Any]:
    """Compute calendar-based completed deliveries & commission earnings report for Delivery Partners."""
    now_dt = _india_now()
    today_str = now_dt.strftime("%Y-%m-%d")
    if not month_str or not re.match(r"^\d{4}-\d{2}$", month_str):
        month_str = now_dt.strftime("%Y-%m")
    if not selected_date or not re.match(r"^\d{4}-\d{2}-\d{2}$", selected_date):
        selected_date = today_str if today_str.startswith(month_str) else f"{month_str}-01"

    year, month = int(month_str[:4]), int(month_str[5:7])
    days_in_month = cal_mod.monthrange(year, month)[1]
    first_weekday = cal_mod.monthrange(year, month)[0]

    all_orders = _clean_docs(dbm.collection("orders").find({}))
    completed = [
        o for o in all_orders
        if o.get("status") in ("Delivered", "Order Delivered")
        and (not partner_email or not o.get("deliveryPartnerEmail") or o.get("deliveryPartnerEmail") == partner_email)
    ]

    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for o in completed:
        dstr = _doc_date_str(o, today_str)
        by_date.setdefault(dstr, []).append(o)

    def _calc(olist: List[Dict[str, Any]]) -> Dict[str, Any]:
        tot_chg = sum(int(x.get("delivery_charge", 25)) for x in olist)
        tot_com = sum(int(x.get("delivery_commission", round(int(x.get("delivery_charge", 25)) * int(x.get("delivery_commission_pct", 80)) / 100))) for x in olist)
        return {
            "orders_count": len(olist),
            "total_sales": tot_com,
            "total_delivery_charges": tot_chg,
            "total_commission": tot_com,
        }

    day_cells: List[Dict[str, Any]] = []
    for day_num in range(1, days_in_month + 1):
        dstr = f"{month_str}-{day_num:02d}"
        m = _calc(by_date.get(dstr, []))
        day_cells.append({
            "date": dstr,
            "day": day_num,
            "orders_count": m["orders_count"],
            "total_sales": m["total_commission"],
            "total_delivery_charges": m["total_delivery_charges"],
            "total_commission": m["total_commission"],
        })

    sel_orders = by_date.get(selected_date, [])
    sel_sum = _calc(sel_orders)

    try:
        sel_dt = datetime.strptime(selected_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        sel_dt = now_dt
    week_start_str = (sel_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    weekly_orders = [o for o in completed if week_start_str <= _doc_date_str(o, today_str) <= selected_date]
    monthly_orders = [o for o in completed if _doc_date_str(o, today_str).startswith(month_str)]

    return {
        "month": month_str,
        "month_label": datetime(year, month, 1).strftime("%B %Y"),
        "first_weekday": first_weekday,
        "selected_date": selected_date,
        "days": day_cells,
        "selected_day_summary": sel_sum,
        "selected_day_orders": sel_orders,
        "selected_day_item_sales": [],
        "period_summaries": {
            "daily": _calc(by_date.get(today_str, [])),
            "weekly": _calc(weekly_orders),
            "monthly": _calc(monthly_orders),
        },
    }


def _ensure_subscription_plans(dbm: DatabaseManager) -> None:
    """Ensure Weekly and Monthly chef subscription plan documents exist without inventing prices."""
    col = dbm.collection("subscription_plans")
    defaults = [
        {
            "package_id": "weekly",
            "package_name": "Weekly Plan",
            "duration_days": 7,
            "price": None,
            "benefits": [
                "Active storefront listing on Community Food Menu for 7 days",
                "Real-time customer order approvals & 7-stage preparation tracking",
                "Zero-waste batch tracking & daily demand forecasting insights",
            ],
            "updated_at": _utc_now_iso(),
        },
        {
            "package_id": "monthly",
            "package_name": "Monthly Plan",
            "duration_days": 30,
            "price": None,
            "benefits": [
                "30-day uninterrupted Home Chef storefront & hybrid pre-orders",
                "Featured eligibility in Today's Specials & festival collections",
                "Full monthly revenue, waste prevention & calendar analytics",
            ],
            "updated_at": _utc_now_iso(),
        },
    ]
    for plan in defaults:
        if not col.find_one({"package_id": plan["package_id"]}):
            col.insert_one(plan)


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _enrich_chef_subscription(sub: Dict[str, Any], dbm: Optional[DatabaseManager] = None) -> Dict[str, Any]:
    """Compute remaining days, real-time status (Active / Expiring Soon / Expired / Pending Payment), and expiry notice."""
    out = _clean_doc(sub) or {}
    now = datetime.now(timezone.utc)
    pay_status = out.get("payment_status", "Pending Payment")
    start_dt = _parse_iso_dt(out.get("start_date"))
    expiry_dt = _parse_iso_dt(out.get("expiry_date"))

    remaining_days = 0
    if pay_status != "Paid":
        status = "Pending Payment"
    elif expiry_dt:
        delta_sec = (expiry_dt - now).total_seconds()
        if delta_sec <= 0:
            status = "Expired"
            remaining_days = 0
        else:
            remaining_days = max(1, math.ceil(delta_sec / 86400))
            status = "Expiring Soon" if remaining_days <= 2 else "Active"
            if status == "Expiring Soon" and dbm is not None and not out.get("expiry_notified"):
                dbm.collection("notifications").insert_one({
                    "role": "chef",
                    "recipient_email": out.get("chef_email") or out.get("chef_id", ""),
                    "title": f"{out.get('package_name', 'Chef Subscription')} Expiring Soon",
                    "message": (
                        f"Your {out.get('package_name')} expires in {remaining_days} day(s) "
                        f"on {expiry_dt.strftime('%Y-%m-%d')}. Renew to avoid menu interruption."
                    ),
                    "read": False,
                    "created_at": _utc_now_iso(),
                })
                dbm.collection("chef_subscriptions").update_one(
                    {"subscription_id": out.get("subscription_id")},
                    {"$set": {"expiry_notified": True}},
                )
                out["expiry_notified"] = True
    else:
        status = "Pending Payment"

    if out.get("subscription_status") != status and dbm is not None and out.get("subscription_id"):
        dbm.collection("chef_subscriptions").update_one(
            {"subscription_id": out["subscription_id"]},
            {"$set": {"subscription_status": status}},
        )

    out["subscription_status"] = status
    out["remaining_days"] = remaining_days
    out["start_date_fmt"] = start_dt.strftime("%Y-%m-%d") if start_dt else "—"
    out["expiry_date_fmt"] = expiry_dt.strftime("%Y-%m-%d") if expiry_dt else "—"
    return out


def _compute_admin_insights(dbm: DatabaseManager) -> Dict[str, Any]:
    """Compute live MongoDB-backed admin analytics across all modules, revenue, and subscriptions."""
    all_orders = list(dbm.collection("orders").find({}))
    all_dishes = list(dbm.collection("food_items").find({}))
    all_chefs = list(dbm.collection("chefs").find({}))
    all_users = list(dbm.collection("users").find({}, {"password_hash": 0}))
    all_reviews = list(dbm.collection("reviews").find({}))
    all_waste = list(dbm.collection("food_waste_records").find({}))
    all_customers = list(dbm.collection("customers").find({}))
    del_partners = _clean_docs(dbm.collection("delivery_partners").find({}))
    raw_chef_subs = list(dbm.collection("chef_subscriptions").find({}))
    chef_subs = [_enrich_chef_subscription(s, dbm) for s in raw_chef_subs]

    now = datetime.now(timezone.utc)
    today_key = now.astimezone(INDIA_TZ).strftime("%Y-%m-%d")
    week_cutoff = now - timedelta(days=7)
    month_cutoff = now - timedelta(days=30)

    order_revenue = sum(int(o.get("total", 0)) for o in all_orders)
    commission_revenue = sum(
        int(o.get("platform_commission", round(int(o.get("total", 0)) * 0.10)))
        for o in all_orders
    )
    chef_earnings_total = sum(
        int(o.get("chef_net_earning", int(o.get("total", 0)) - int(o.get("platform_commission", round(int(o.get("total", 0)) * 0.10)))))
        for o in all_orders
        if o.get("status") not in ("Cancelled", "Rejected by Home Chef")
    )
    bulk_revenue = sum(int(o.get("total", 0)) for o in all_orders if o.get("order_type") == "bulk")
    special_revenue = sum(int(o.get("total", 0)) for o in all_orders if o.get("order_type") == "special")

    cust_sub_revenue = sum(
        int((c.get("active_subscription") or {}).get("price", 0))
        for c in all_customers
        if c.get("active_subscription")
    )
    paid_chef_subs = [s for s in chef_subs if s.get("payment_status") == "Paid"]
    chef_sub_revenue = sum(int(s.get("amount") or 0) for s in paid_chef_subs)
    sub_revenue = cust_sub_revenue + chef_sub_revenue

    pending_orders = sum(1 for o in all_orders if o.get("status") not in ("Delivered", "Order Delivered", "Cancelled", "Rejected by Home Chef"))
    accepted_orders = sum(
        1 for o in all_orders
        if o.get("status") in (
            "Order Accepted by Home Chef",
            "Food Preparation Started",
            "Food Ready for Delivery",
            "Delivery Partner Assigned",
            "Picked Up",
            "Out for Delivery",
            "Delivered",
            "Order Delivered",
        )
    )
    rejected_orders = sum(1 for o in all_orders if o.get("status") == "Rejected by Home Chef")
    completed_orders = sum(1 for o in all_orders if o.get("status") in ("Delivered", "Order Delivered"))
    cancelled_orders = sum(1 for o in all_orders if o.get("status") in ("Cancelled", "Rejected by Home Chef"))

    # Customer Analytics
    cust_users = [u for u in all_users if u.get("role") == "customer"]
    active_cust_count = sum(1 for u in cust_users if u.get("active", True) is not False)
    inactive_cust_count = max(0, len(cust_users) - active_cust_count)

    growth_buckets: Dict[str, int] = {}
    for u in cust_users or all_customers:
        dt = _parse_iso_dt(u.get("created_at")) or now
        key = dt.strftime("%Y-%m-%d")
        growth_buckets[key] = growth_buckets.get(key, 0) + 1
    growth_labels = sorted(growth_buckets.keys())
    running = 0
    growth_counts: List[int] = []
    for lbl in growth_labels:
        running += growth_buckets[lbl]
        growth_counts.append(running)

    cust_order_counts: Dict[str, int] = {str(c.get("email") or c.get("name")): 0 for c in all_customers}
    for o in all_orders:
        ck = str(o.get("customerEmail") or o.get("customerName") or "Resident")
        cust_order_counts[ck] = cust_order_counts.get(ck, 0) + 1
    freq_bins = {"0 Orders": 0, "1 Order": 0, "2 Orders": 0, "3+ Orders": 0}
    for cnt in cust_order_counts.values():
        if cnt == 0:
            freq_bins["0 Orders"] += 1
        elif cnt == 1:
            freq_bins["1 Order"] += 1
        elif cnt == 2:
            freq_bins["2 Orders"] += 1
        else:
            freq_bins["3+ Orders"] += 1

    cust_order_stats: Dict[str, Dict[str, Any]] = {}
    for c in all_customers:
        ek = str(c.get("email") or c.get("name") or "").lower()
        cust_order_stats[ek] = {"orders": 0, "spent": 0, "last_order": ""}
    for o in all_orders:
        ek = str(o.get("customerEmail") or o.get("customerName") or "resident").lower()
        st_rec = cust_order_stats.setdefault(ek, {"orders": 0, "spent": 0, "last_order": ""})
        st_rec["orders"] += 1
        st_rec["spent"] += int(o.get("total", 0))
        odt_s = _doc_date_str(o, today_key)
        if odt_s > st_rec["last_order"]:
            st_rec["last_order"] = odt_s

    cust_user_active = {str(u.get("email") or "").lower(): u.get("active", True) for u in cust_users}
    customer_details: List[Dict[str, Any]] = []
    for c in all_customers:
        ek = str(c.get("email") or "").lower()
        ost = cust_order_stats.get(ek, {"orders": 0, "spent": 0, "last_order": ""})
        sub_obj = c.get("active_subscription") or {}
        customer_details.append({
            "name": c.get("name", "Resident"),
            "email": c.get("email", ""),
            "flat_no": c.get("flat_no", ""),
            "block": c.get("block", ""),
            "phone": c.get("phone", "—"),
            "wallet_balance": int(c.get("wallet_balance", 2000)),
            "active_plan": sub_obj.get("name") or "Regular",
            "active_plan_price": int(sub_obj.get("price", 0)) if sub_obj else 0,
            "orders_count": ost["orders"],
            "total_spent": ost["spent"],
            "last_order_date": ost["last_order"] or "—",
            "active": cust_user_active.get(ek, True) is not False,
        })

    # Home Chef Analytics
    review_stats = _chef_review_stats(dbm)
    chef_stats: Dict[str, Dict[str, Any]] = {}
    for ch in all_chefs:
        kname = ch.get("kitchen_name") or ch.get("name")
        chef_stats[kname] = {
            "kitchen_name": kname,
            "name": ch.get("name"),
            "email": ch.get("email"),
            "flat_no": ch.get("flat_no"),
            "specialty": ch.get("specialty", "Homemade Meals"),
            "rating": (review_stats.get(kname) or {}).get("rating"),
            "review_count": (review_stats.get(kname) or {}).get("review_count", 0),
            "availability_status": ch.get("availability_status", "available"),
            "approval_status": ch.get("approval_status", "approved"),
            "orders_count": 0,
            "total_sales": 0,
            "net_earnings": 0,
            "commission_generated": 0,
            "available_dishes_count": 0,
            "dishes_total_count": 0,
        }
    for d in all_dishes:
        kname = d.get("chef")
        if kname in chef_stats:
            chef_stats[kname]["dishes_total_count"] += 1
            if d.get("available", int(d.get("availableQty", 0)) > 0 or bool(d.get("acceptPreorder"))):
                chef_stats[kname]["available_dishes_count"] += 1

    for o in all_orders:
        kname = o.get("chefName", "")
        if not kname:
            continue
        if kname not in chef_stats:
            chef_stats[kname] = {
                "kitchen_name": kname,
                "name": kname,
                "email": "",
                "flat_no": o.get("pickupFlat", ""),
                "rating": (review_stats.get(kname) or {}).get("rating"),
                "review_count": (review_stats.get(kname) or {}).get("review_count", 0),
                "availability_status": "available",
                "approval_status": "approved",
                "orders_count": 0,
                "total_sales": 0,
                "net_earnings": 0,
                "commission_generated": 0,
                "available_dishes_count": 0,
            }
        tot = int(o.get("total", 0))
        comm = int(o.get("platform_commission", round(tot * 0.10)))
        net = int(o.get("chef_net_earning", tot - comm))
        chef_stats[kname]["orders_count"] += 1
        chef_stats[kname]["total_sales"] += tot
        chef_stats[kname]["net_earnings"] += net
        chef_stats[kname]["commission_generated"] += comm

    best_chefs = sorted(chef_stats.values(), key=lambda x: (x["total_sales"], x["orders_count"]), reverse=True)
    user_active_map = {u["email"]: u.get("active", True) for u in all_users}
    inactive_chefs = [
        c for c in chef_stats.values()
        if c["availability_status"] == "unavailable"
        or user_active_map.get(c["email"], True) is False
        or c["orders_count"] == 0
    ]
    approved_chefs_count = sum(1 for c in chef_stats.values() if c.get("approval_status", "approved") == "approved")
    pending_chefs_count = sum(1 for c in chef_stats.values() if c.get("approval_status") == "pending")
    pending_chef_order_approvals = sum(1 for o in all_orders if o.get("status") == "Order Placed")

    # Food Analytics
    item_totals: Dict[str, Dict[str, Any]] = {}
    for o in all_orders:
        for it in o.get("items") or []:
            nm = it.get("name", "Dish")
            qty = int(it.get("qty", 1))
            rev = qty * int(it.get("price", 0))
            entry = item_totals.setdefault(nm, {"name": nm, "qty": 0, "revenue": 0})
            entry["qty"] += qty
            entry["revenue"] += rev
    most_ordered_items = sorted(item_totals.values(), key=lambda x: x["qty"], reverse=True)

    available_dishes = [d for d in all_dishes if d.get("available", int(d.get("availableQty", 0)) > 0 or bool(d.get("acceptPreorder")))]
    unavailable_dishes = [d for d in all_dishes if d not in available_dishes]
    preorder_dishes = [d for d in all_dishes if bool(d.get("acceptPreorder"))]

    cat_counts: Dict[str, int] = {}
    veg_count = 0
    non_veg_count = 0
    for d in all_dishes:
        cat = str(d.get("category") or "Other")
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        if str(d.get("diet") or "Veg").lower() == "non-veg":
            non_veg_count += 1
        else:
            veg_count += 1

    # Food wastage & actual dish performance metrics
    perf_bundle = _compute_dish_sales_metrics(all_dishes, all_orders, all_waste)
    perf_totals = perf_bundle["totals"]
    tot_prepared = perf_totals["total_prepared"]
    tot_sold = perf_totals["total_sold"]
    tot_leftover = perf_totals["total_discarded_waste"]
    waste_pct = round((tot_leftover / tot_prepared) * 100, 1) if tot_prepared > 0 else 0.0
    published_dishes_cnt = sum(1 for d in all_dishes if d.get("published", True) is True)
    unpublished_dishes_cnt = max(0, len(all_dishes) - published_dishes_cnt)
    healthy_dishes_cnt = sum(1 for d in all_dishes if bool(d.get("is_healthy", False)))
    normal_dishes_cnt = max(0, len(all_dishes) - healthy_dishes_cnt)

    # Satisfaction & Rating Histogram
    food_reviews = [
        r for r in all_reviews
        if (r.get("food_rating") is not None or (r.get("comment") and str(r.get("comment")).strip()))
    ]
    avg_rating = (
        round(sum(float(r.get("food_rating", r.get("rating", 5.0))) for r in food_reviews) / len(food_reviews), 2)
        if food_reviews
        else 0.0
    )
    delivery_reviews = [
        _clean_doc(r) for r in all_reviews
        if r.get("delivery_rating") is not None or r.get("delivery_comment")
    ]
    avg_del_rating = (
        round(sum(float(r.get("delivery_rating", r.get("rating", 5.0))) for r in delivery_reviews) / len(delivery_reviews), 2)
        if delivery_reviews
        else 0.0
    )
    food_stars = [0, 0, 0, 0, 0]
    del_stars = [0, 0, 0, 0, 0]
    for r in all_reviews:
        fr = max(1, min(5, round(float(r.get("rating", 5)))))
        food_stars[fr - 1] += 1
        if r.get("delivery_rating") is not None:
            dr = max(1, min(5, round(float(r.get("delivery_rating", 5)))))
            del_stars[dr - 1] += 1

    # Delivery Analytics
    delivered_all = [o for o in all_orders if o.get("status") in ("Delivered", "Order Delivered")]
    picked_up_all = [o for o in all_orders if o.get("status") in ("Picked Up", "Out for Delivery")]
    tot_del_charges = sum(int(o.get("delivery_charge", 25)) for o in delivered_all)
    tot_del_comm = sum(int(o.get("delivery_commission", round(int(o.get("delivery_charge", 25)) * 0.80))) for o in delivered_all)

    partner_stats: Dict[str, Dict[str, Any]] = {}
    for p in del_partners:
        pname = p.get("name") or "Delivery Partner"
        partner_stats[pname] = {
            "name": pname,
            "email": p.get("email", ""),
            "phone": p.get("phone", "+91 98409 11223"),
            "vehicle": p.get("vehicle", "Community E-Cart"),
            "online": p.get("online", True),
            "deliveries": 0,
            "active_deliveries": 0,
            "fees_collected": 0,
            "earnings": 0,
            "rating": float(p.get("rating", avg_del_rating)),
        }
    for o in all_orders:
        st = o.get("status", "")
        pname = o.get("deliveryPartner") or (del_partners[0]["name"] if del_partners else "")
        if not pname:
            continue
        entry = partner_stats.setdefault(pname, {
            "name": pname,
            "email": o.get("deliveryPartnerEmail", ""),
            "phone": o.get("deliveryPartnerPhone", ""),
            "vehicle": "Community Delivery",
            "online": True,
            "deliveries": 0,
            "active_deliveries": 0,
            "fees_collected": 0,
            "earnings": 0,
            "rating": avg_del_rating,
        })
        chg = int(o.get("delivery_charge", 25))
        comm = int(o.get("delivery_commission", round(chg * 0.80)))
        if st in ("Delivered", "Order Delivered"):
            entry["deliveries"] += 1
            entry["fees_collected"] += chg
            entry["earnings"] += comm
        elif st in ("Delivery Partner Assigned", "Picked Up", "Out for Delivery"):
            entry["active_deliveries"] += 1

    # Order & Revenue Time-Series Analytics (100% live from orders & subscriptions)
    daily_orders_cnt = 0
    weekly_orders_cnt = 0
    monthly_orders_cnt = 0
    daily_order_rev = 0
    weekly_order_rev = 0
    monthly_order_rev = 0
    status_counts_map: Dict[str, int] = {}
    pay_mode_map: Dict[str, int] = {}
    day_order_buckets: Dict[str, Dict[str, int]] = {}

    for o in all_orders:
        st = str(o.get("status") or "Order Placed")
        status_counts_map[st] = status_counts_map.get(st, 0) + 1
        ps = str(o.get("paymentStatus") or "UPI")
        mode_key = "UPI QR" if "upi" in ps.lower() else ("Wallet" if "wallet" in ps.lower() else "COD")
        pay_mode_map[mode_key] = pay_mode_map.get(mode_key, 0) + 1

        odt = _parse_iso_dt(o.get("created_at") or o.get("updated_at")) or now
        okey = odt.astimezone(INDIA_TZ).strftime("%Y-%m-%d")
        tot = int(o.get("total", 0))
        day_b = day_order_buckets.setdefault(okey, {"count": 0, "revenue": 0, "commission": 0})
        day_b["count"] += 1
        day_b["revenue"] += tot
        day_b["commission"] += int(o.get("platform_commission", round(tot * 0.10)))
        if okey == today_key:
            daily_orders_cnt += 1
            daily_order_rev += tot
        if odt >= week_cutoff:
            weekly_orders_cnt += 1
            weekly_order_rev += tot
        if odt >= month_cutoff:
            monthly_orders_cnt += 1
            monthly_order_rev += tot

    trend_dates = sorted(day_order_buckets.keys())
    trend_counts = [day_order_buckets[d]["count"] for d in trend_dates]
    trend_revenue = [day_order_buckets[d]["revenue"] for d in trend_dates]
    trend_commission = [day_order_buckets[d]["commission"] for d in trend_dates]

    # Subscription Analytics
    sub_status_counts = {"Active": 0, "Expiring Soon": 0, "Expired": 0, "Pending Payment": 0}
    weekly_sub_cnt = 0
    monthly_sub_cnt = 0
    weekly_sub_rev = 0
    monthly_sub_rev = 0
    sub_day_rev: Dict[str, int] = {}
    for s in chef_subs:
        sst = s.get("subscription_status", "Pending Payment")
        sub_status_counts[sst] = sub_status_counts.get(sst, 0) + 1
        if s.get("package_id") == "weekly":
            weekly_sub_cnt += 1
            if s.get("payment_status") == "Paid":
                weekly_sub_rev += int(s.get("amount") or 0)
        elif s.get("package_id") == "monthly":
            monthly_sub_cnt += 1
            if s.get("payment_status") == "Paid":
                monthly_sub_rev += int(s.get("amount") or 0)
        if s.get("payment_status") == "Paid":
            sdt = _parse_iso_dt(s.get("start_date") or s.get("created_at")) or now
            sk = sdt.strftime("%Y-%m-%d")
            sub_day_rev[sk] = sub_day_rev.get(sk, 0) + int(s.get("amount") or 0)

    return {
        "summary": {
            "total_customers": max(len(cust_users), len(all_customers)),
            "total_chefs": len(all_chefs),
            "total_delivery": len(del_partners),
            "total_food_listings": len(all_dishes),
            "total_orders": len(all_orders),
            "active_orders": pending_orders,
            "accepted_orders": accepted_orders,
            "rejected_orders": rejected_orders,
            "completed_orders": completed_orders,
            "cancelled_orders": cancelled_orders,
            "published_dishes": published_dishes_cnt,
            "unpublished_dishes": unpublished_dishes_cnt,
            "normal_dishes_count": normal_dishes_cnt,
            "healthy_dishes_count": healthy_dishes_cnt,
            "total_revenue": order_revenue + sub_revenue,
            "subscription_revenue": sub_revenue,
            "chef_subscription_revenue": chef_sub_revenue,
            "pending_chef_approvals": pending_chef_order_approvals + pending_chefs_count,
        },
        "revenue_streams": {
            "order_revenue": order_revenue,
            "commission_revenue": commission_revenue,
            "subscription_revenue": sub_revenue,
            "chef_subscription_revenue": chef_sub_revenue,
            "customer_subscription_revenue": cust_sub_revenue,
            "bulk_order_revenue": bulk_revenue,
            "special_order_revenue": special_revenue,
            "total_platform_volume": order_revenue + sub_revenue,
        },
        "orders_split": {
            "pending": pending_orders,
            "accepted": accepted_orders,
            "rejected": rejected_orders,
            "completed": completed_orders,
            "cancelled": cancelled_orders,
            "total": len(all_orders),
        },
        "customer_analytics": {
            "total_registered": max(len(cust_users), len(all_customers)),
            "active_count": active_cust_count,
            "inactive_count": inactive_cust_count,
            "growth_labels": growth_labels,
            "growth_counts": growth_counts,
            "order_freq_labels": list(freq_bins.keys()),
            "order_freq_counts": list(freq_bins.values()),
            "details": customer_details,
        },
        "chef_analytics": {
            "total_registered": len(all_chefs),
            "approved_count": approved_chefs_count,
            "pending_count": pending_chefs_count,
            "chef_names": [c["kitchen_name"] for c in best_chefs],
            "chef_orders": [c["orders_count"] for c in best_chefs],
            "chef_gross_sales": [c["total_sales"] for c in best_chefs],
            "chef_net_earnings": [c["net_earnings"] for c in best_chefs],
        },
        "delivery_analytics": {
            "total_partners": len(del_partners),
            "completed_deliveries": len(delivered_all),
            "active_deliveries": len(picked_up_all),
            "pending_deliveries": max(0, pending_orders - len(picked_up_all)),
            "partner_names": [p["name"] for p in partner_stats.values()],
            "partner_deliveries": [p["deliveries"] for p in partner_stats.values()],
            "partner_earnings": [p["earnings"] for p in partner_stats.values()],
            "partner_ratings": [p["rating"] for p in partner_stats.values()],
            "partner_details": list(partner_stats.values()),
        },
        "food_analytics": {
            "category_labels": list(cat_counts.keys()),
            "category_counts": list(cat_counts.values()),
            "veg_count": veg_count,
            "non_veg_count": non_veg_count,
            "available_count": len(available_dishes),
            "unavailable_count": len(unavailable_dishes),
            "top_item_names": [it["name"] for it in most_ordered_items[:8]],
            "top_item_qty": [it["qty"] for it in most_ordered_items[:8]],
            "top_item_revenue": [it["revenue"] for it in most_ordered_items[:8]],
        },
        "order_analytics": {
            "daily_orders": daily_orders_cnt,
            "weekly_orders": weekly_orders_cnt,
            "monthly_orders": monthly_orders_cnt,
            "completed": completed_orders,
            "pending": pending_orders,
            "cancelled": cancelled_orders,
            "status_labels": list(status_counts_map.keys()),
            "status_counts": list(status_counts_map.values()),
            "trend_dates": trend_dates,
            "trend_counts": trend_counts,
        },
        "revenue_analytics": {
            "total_food_sales": order_revenue,
            "platform_commission": commission_revenue,
            "delivery_charges": tot_del_charges,
            "chef_earnings": chef_earnings_total,
            "delivery_partner_earnings": tot_del_comm,
            "subscription_revenue": sub_revenue,
            "chef_subscription_revenue": chef_sub_revenue,
            "customer_subscription_revenue": cust_sub_revenue,
            "avg_order_value": round(order_revenue / len(all_orders)) if all_orders else 0,
            "daily_revenue": daily_order_rev,
            "weekly_revenue": weekly_order_rev,
            "monthly_revenue": monthly_order_rev,
            "trend_dates": trend_dates,
            "trend_food_revenue": trend_revenue,
            "trend_commission": trend_commission,
            "payment_mode_labels": list(pay_mode_map.keys()),
            "payment_mode_counts": list(pay_mode_map.values()),
        },
        "subscription_analytics": {
            "active": sub_status_counts["Active"],
            "expiring_soon": sub_status_counts["Expiring Soon"],
            "expired": sub_status_counts["Expired"],
            "pending_payment": sub_status_counts["Pending Payment"],
            "weekly_count": weekly_sub_cnt,
            "monthly_count": monthly_sub_cnt,
            "weekly_revenue": weekly_sub_rev,
            "monthly_revenue": monthly_sub_rev,
            "total_revenue": chef_sub_revenue,
            "trend_dates": sorted(sub_day_rev.keys()),
            "trend_revenue": [sub_day_rev[d] for d in sorted(sub_day_rev.keys())],
        },
        "ratings_analytics": {
            "star_labels": ["1 ★", "2 ★", "3 ★", "4 ★", "5 ★"],
            "food_star_counts": food_stars,
            "delivery_star_counts": del_stars,
            "avg_food_rating": avg_rating,
            "avg_delivery_rating": avg_del_rating,
        },
        "best_chefs": best_chefs,
        "inactive_chefs": inactive_chefs,
        "most_ordered_items": most_ordered_items,
        "food_performance": perf_bundle["food_performance"],
        "high_selling_foods": perf_bundle["high_selling_foods"],
        "low_selling_foods": perf_bundle["low_selling_foods"],
        "food_availability": {
            "available_count": len(available_dishes),
            "unavailable_count": len(unavailable_dishes),
            "published_count": published_dishes_cnt,
            "unpublished_count": unpublished_dishes_cnt,
            "normal_count": normal_dishes_cnt,
            "healthy_count": healthy_dishes_cnt,
            "preorder_count": len(preorder_dishes),
            "unavailable_items": [{"id": d["id"], "name": d["name"], "chef": d["chef"]} for d in unavailable_dishes],
        },
        "wastage_report": {
            "total_prepared": tot_prepared,
            "total_sold": tot_sold,
            "total_remaining": perf_totals["total_remaining"],
            "total_leftover": tot_leftover,
            "sales_pct": perf_totals["sales_pct"],
            "unsold_pct": perf_totals["unsold_pct"],
            "waste_pct": waste_pct,
        },
        "satisfaction_report": {
            "average_rating": avg_rating,
            "total_reviews": len(all_reviews),
            "five_star_count": sum(1 for r in all_reviews if float(r.get("rating", 0)) >= 4.8),
            "average_delivery_rating": avg_del_rating,
            "delivery_reviews_count": len(delivery_reviews),
        },
        "delivery_performance": {
            "partners": del_partners,
            "completed_deliveries": len(delivered_all),
            "active_deliveries": len(picked_up_all),
            "total_delivery_charges": tot_del_charges,
            "total_delivery_commission": tot_del_comm,
            "average_delivery_rating": avg_del_rating,
            "delivery_reviews": delivery_reviews,
        },
    }


def _sync_dynamic_festival_promotions(dbm: DatabaseManager) -> List[Dict[str, Any]]:
    """Auto-activate promotions within today's date window and deactivate expired offers."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    current_month = datetime.now(timezone.utc).month
    promos = list(dbm.collection("promotions").find({}))
    active_list: List[Dict[str, Any]] = []
    for p in promos:
        start_d = p.get("start_date")
        end_d = p.get("end_date")
        is_active = bool(p.get("active", True))
        if start_d and end_d:
            should_be_active = (start_d <= today_str <= end_d)
            if p.get("manual_override") is True:
                should_be_active = is_active and (today_str <= end_d)
            if should_be_active != is_active:
                dbm.collection("promotions").update_one(
                    {"id": p["id"]},
                    {"$set": {"active": should_be_active}},
                )
                p["active"] = should_be_active
        elif p.get("festival_month") and int(p["festival_month"]) == current_month:
            p["active"] = True
        if p.get("active"):
            active_list.append(_clean_doc(p))
    active_list.sort(key=lambda x: int(x.get("id", 0)))
    return active_list


def _parse_search_fallback(query: str) -> Dict[str, Any]:
    """Deterministic fallback parser for natural-language food craving queries."""
    q = (query or "").strip().lower()
    diet: Optional[str] = None
    if "non-veg" in q or "non veg" in q or "chicken" in q or "mutton" in q or "fish" in q:
        diet = "Non-Veg"
    elif "veg" in q or "vegetarian" in q or "paneer" in q:
        diet = "Veg"

    category: Optional[str] = None
    if "healthy breakfast" in q:
        category = "Healthy Breakfast"
    elif "healthy lunch" in q:
        category = "Healthy Lunch"
    elif "healthy drinks" in q or "drinks" in q:
        category = "Healthy Drinks"
    elif "protein snacks" in q:
        category = "Protein Snacks"
    elif "protein-rich" in q or "protein rich" in q:
        category = "Protein-Rich Foods"
    elif "healthy" in q:
        category = "Healthy"
    else:
        for cat in ("breakfast", "lunch", "dinner", "snacks"):
            if cat in q:
                category = cat.capitalize()
                break

    max_price: Optional[int] = None
    price_match = re.search(r"(?:under|below|less than|<=?|₹|rs\.?)\s*(\d+)", q) or re.search(r"(\d+)", q)
    if price_match:
        max_price = int(price_match.group(1))

    stop_words = {
        "veg", "vegetarian", "non", "non-veg", "breakfast", "lunch", "dinner",
        "snacks", "under", "below", "less", "than", "rs", "inr", "for", "with", "and",
    }
    tokens = [
        tok for tok in re.findall(r"[a-z]+", q)
        if tok not in stop_words
    ]
    return {
        "diet": diet,
        "category": category,
        "max_price": max_price,
        "keywords": tokens,
        "source": "deterministic_parser",
    }


def parse_craving_with_groq(query: str) -> Dict[str, Any]:
    """Use Groq llama-3.3-70b-versatile to extract structured search filters, with fallback."""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key or not query.strip():
        return _parse_search_fallback(query)

    try:
        from groq import Groq

        client = Groq(api_key=api_key)
        completion = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            temperature=0,
            max_tokens=150,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Extract food search filters from user text as JSON with keys: "
                        "diet ('Veg' | 'Non-Veg' | null), "
                        "category ('Breakfast' | 'Lunch' | 'Dinner' | 'Snacks' | null), "
                        "max_price (integer or null), keywords (list of strings). "
                        "Return ONLY valid JSON."
                    ),
                },
                {"role": "user", "content": query},
            ],
        )
        raw = (completion.choices[0].message.content or "").strip()
        parsed = json.loads(raw)
        return {
            "diet": parsed.get("diet"),
            "category": parsed.get("category"),
            "max_price": parsed.get("max_price"),
            "keywords": parsed.get("keywords") or [],
            "source": "groq",
        }
    except Exception:
        return _parse_search_fallback(query)


def _build_customer_peer_lookup(dbm: DatabaseManager) -> Dict[str, Dict[str, str]]:
    """Build sanitized {email: {name, profile_picture}} lookup for authorized peer headers."""
    peers: Dict[str, Dict[str, str]] = {}
    for c in dbm.collection("customers").find({}):
        em = str(c.get("email") or "").strip().lower()
        if em:
            peers[em] = {
                "name": str(c.get("name") or "Customer").strip(),
                "profile_picture": str(c.get("profile_picture") or c.get("avatar") or "").strip(),
            }
    for u in dbm.collection("users").find({"role": "customer"}):
        em = str(u.get("email") or "").strip().lower()
        if em and em not in peers:
            peers[em] = {
                "name": str(u.get("name") or "Customer").strip(),
                "profile_picture": str(u.get("profile_picture") or "").strip(),
            }
    return peers


def _build_avatar_lookup(dbm: DatabaseManager) -> Dict[str, str]:
    """Build {email_lower: avatar_url} lookup for chat participants."""
    avatars: Dict[str, str] = {}
    for c in dbm.collection("customers").find({}):
        em = str(c.get("email") or "").strip().lower()
        if em:
            avatars[em] = _ensure_persistent_user_avatar(dbm, {"email": em, "name": c.get("name", ""), "role": "customer", "profile_picture": c.get("profile_picture") or c.get("avatar", "")})
    for ch in dbm.collection("chefs").find({}):
        em = str(ch.get("email") or "").strip().lower()
        if em:
            avatars[em] = _ensure_persistent_user_avatar(dbm, {"email": em, "name": ch.get("name", ""), "role": "chef", "profile_pic": ch.get("profile_pic", "")})
    for dp in dbm.collection("delivery_partners").find({}):
        em = str(dp.get("email") or "").strip().lower()
        if em:
            avatars[em] = _ensure_persistent_user_avatar(dbm, {"email": em, "name": dp.get("name", ""), "role": "delivery", "profile_picture": dp.get("profile_picture", "")})
    for u in dbm.collection("users").find({}):
        em = str(u.get("email") or "").strip().lower()
        if em and (em not in avatars or is_placeholder_avatar(avatars[em])):
            avatars[em] = _ensure_persistent_user_avatar(dbm, u)
    return avatars


def _resolve_chef_for_chat(
    dbm: DatabaseManager,
    chef_email: str = "",
    chef_name: str = "",
    order_doc: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Resolve canonical chef email & kitchen name for strict 1-to-1 Customer<->Chef chat isolation."""
    ce = str(chef_email or "").strip().lower()
    cn = str(chef_name or (order_doc.get("chefName") if order_doc else "") or "").strip()
    chefs = _clean_docs(dbm.collection("chefs").find({}))
    matched = None
    if ce:
        matched = next((c for c in chefs if str(c.get("email") or "").strip().lower() == ce), None)
    if not matched and cn:
        cn_low = cn.lower()
        matched = next(
            (
                c for c in chefs
                if str(c.get("kitchen_name") or "").strip().lower() == cn_low
                or str(c.get("name") or "").strip().lower() == cn_low
            ),
            None,
        )
    if not matched and chefs:
        matched = next(
            (c for c in chefs if str(c.get("email") or "").strip().lower() == "priya.chef@emeraldheights.in"),
            chefs[0],
        )
    if matched:
        resolved_email = str(matched.get("email") or "").strip().lower()
        resolved_name = str(matched.get("kitchen_name") or matched.get("name") or "Home Chef").strip()
        resolved_avatar = _ensure_persistent_user_avatar(dbm, {**matched, "role": "chef"})
        return {"email": resolved_email, "name": resolved_name, "avatar": resolved_avatar}
    return {"email": ce or "priya.chef@emeraldheights.in", "name": cn or "Home Chef", "avatar": resolve_default_human_avatar(cn or "Priya", ce, "chef")}


def _resolve_user_record(dbm: DatabaseManager, email: str = "", role: str = "customer") -> Dict[str, str]:
    """Return canonical {user_id, email, name, kitchen_name, avatar, role} for an authenticated participant."""
    em = str(email or "").strip().lower()
    u = dbm.collection("users").find_one({"email": em}) if em else None
    r_val = str((u or {}).get("role") or role or "customer").strip().lower()
    uid = _ensure_user_id(dbm, u) if u else resolve_default_user_id(em or "unknown", r_val)
    role_doc = None
    if em:
        if r_val == "chef":
            role_doc = dbm.collection("chefs").find_one({"email": em})
        elif r_val == "delivery":
            role_doc = dbm.collection("delivery_partners").find_one({"email": em})
        else:
            role_doc = dbm.collection("customers").find_one({"email": em})
    name = str((role_doc or {}).get("name") or (u or {}).get("name") or "Resident").strip()
    kitchen_name = str((role_doc or {}).get("kitchen_name") or (u or {}).get("kitchen_name") or "").strip()
    avatar = _ensure_persistent_user_avatar(dbm, u or {"email": em, "name": name, "role": r_val})
    return {
        "user_id": uid,
        "email": em,
        "name": name,
        "kitchen_name": kitchen_name,
        "avatar": avatar,
        "role": r_val,
    }


def _format_msg_date_time(dt_val: Optional[datetime] = None) -> tuple[str, str, str]:
    """Return (iso_str, message_date, message_time) e.g. ('09 December 2026', '10:30 AM')."""
    dt = dt_val or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(INDIA_TZ)
    return (
        dt.isoformat(),
        local_dt.strftime("%d %B %Y"),
        local_dt.strftime("%I:%M %p").lstrip("0"),
    )


def _upsert_order_conversation(
    dbm: DatabaseManager,
    channel: str,
    order_doc: Optional[Dict[str, Any]],
    last_message: str = "",
    last_message_at: str = "",
    extra_cust_email: str = "",
    extra_chef_email: str = "",
    extra_chef_name: str = "",
) -> Dict[str, Any]:
    """Create or update an order-linked private conversation record in `conversations`."""
    oid = str((order_doc or {}).get("id") or "GENERAL").strip()
    cust_email = str((order_doc or {}).get("customerEmail") or extra_cust_email or "").strip().lower()
    cust_info = _resolve_user_record(dbm, cust_email, "customer") if cust_email else {
        "user_id": "", "email": "", "name": (order_doc or {}).get("customerName", "Customer"), "avatar": resolve_default_human_avatar("Customer", "", "customer"),
    }
    chef_info_raw = _resolve_chef_for_chat(
        dbm,
        str((order_doc or {}).get("chef_email") or extra_chef_email or "").strip().lower(),
        str((order_doc or {}).get("chefName") or extra_chef_name or "").strip(),
        order_doc,
    )
    chef_rec = _resolve_user_record(dbm, chef_info_raw["email"], "chef")
    del_email = str((order_doc or {}).get("deliveryPartnerEmail") or "").strip().lower()
    del_rec = _resolve_user_record(dbm, del_email, "delivery") if del_email else {
        "user_id": "", "email": "", "name": str((order_doc or {}).get("deliveryPartner") or "").strip(), "avatar": "",
    }
    food_summary = str((order_doc or {}).get("itemsSummary") or "Order Conversation").strip()

    if channel == "customer_chef":
        conv_id = f"customer_chef::{oid}::{cust_info['user_id'] or cust_email}::{chef_rec['user_id'] or chef_rec['email']}" if oid != "GENERAL" else f"customer_chef::{cust_email}::{chef_rec['email']}"
        p_ids = [x for x in (cust_info["user_id"], chef_rec["user_id"]) if x]
        p_emails = [x for x in (cust_email, chef_rec["email"]) if x]
    elif channel == "customer_delivery":
        conv_id = f"customer_delivery::{oid}::{cust_info['user_id'] or cust_email}::{del_rec['user_id'] or del_email}"
        p_ids = [x for x in (cust_info["user_id"], del_rec["user_id"]) if x]
        p_emails = [x for x in (cust_email, del_email) if x]
    elif channel == "delivery_chef":
        conv_id = f"delivery_chef::{oid}::{del_rec['user_id'] or del_email}::{chef_rec['user_id'] or chef_rec['email']}"
        p_ids = [x for x in (del_rec["user_id"], chef_rec["user_id"]) if x]
        p_emails = [x for x in (del_email, chef_rec["email"]) if x]
    else:
        conv_id = f"customer_support::{cust_email or 'general'}::SUPPORT"
        p_ids = [x for x in (cust_info["user_id"],) if x]
        p_emails = [x for x in (cust_email,) if x]

    now_iso = _utc_now_iso()
    existing = dbm.collection("conversations").find_one({"conversation_id": conv_id})
    doc = {
        "conversation_id": conv_id,
        "channel": channel,
        "order_id": oid,
        "food_summary": food_summary,
        "customer_id": cust_info["user_id"],
        "customer_email": cust_email,
        "customer_name": cust_info["name"],
        "customer_avatar": cust_info["avatar"],
        "chef_id": chef_rec["user_id"],
        "chef_email": chef_rec["email"],
        "chef_name": chef_rec["name"],
        "chef_kitchen_name": chef_rec["kitchen_name"] or chef_info_raw["name"],
        "chef_avatar": chef_rec["avatar"],
        "delivery_partner_id": del_rec["user_id"],
        "delivery_partner_email": del_email,
        "delivery_partner_name": del_rec["name"],
        "delivery_partner_avatar": del_rec["avatar"],
        "participant_ids": p_ids,
        "participant_emails": p_emails,
        "last_message": last_message or (existing or {}).get("last_message", ""),
        "last_message_at": last_message_at or (existing or {}).get("last_message_at", now_iso),
        "updated_at": now_iso,
    }
    if existing:
        dbm.collection("conversations").update_one({"conversation_id": conv_id}, {"$set": doc})
    else:
        doc["created_at"] = now_iso
        dbm.collection("conversations").insert_one(doc)
    return _clean_doc(doc)


def _sync_missing_order_conversations(dbm: DatabaseManager) -> None:
    """Ensure every order has its authorized Customer<->Chef (and assigned Delivery) conversations."""
    # Only the missing ones: rewriting every conversation of every order made each page load slower with each order.
    have = {
        (c.get("channel"), c.get("order_id"), "" if c.get("channel") == "customer_chef" else str(c.get("delivery_partner_email") or "").lower())
        for c in dbm.collection("conversations").find({})
    }
    for ord_doc in dbm.collection("orders").find({}):
        oid = str(ord_doc.get("id") or "").strip()
        if not oid:
            continue
        rider = str(ord_doc.get("deliveryPartnerEmail") or "").strip().lower()
        wanted = [("customer_chef", "")] + ([("customer_delivery", rider), ("delivery_chef", rider)] if rider else [])
        for channel, who in wanted:
            if (channel, oid, who) not in have:
                _upsert_order_conversation(dbm, channel, ord_doc)


def _filter_conversations_for_user(dbm: DatabaseManager, user: Optional[Dict[str, Any]], admin_monitor: bool = False) -> List[Dict[str, Any]]:
    """Return ONLY conversations that the authenticated user is explicitly authorized to access."""
    if not user:
        return []
    role = str(user.get("role") or "").strip().lower()
    user_email = str(user.get("email") or "").strip().lower()
    user_id = _ensure_user_id(dbm, user)
    convs = _clean_docs(dbm.collection("conversations").find({}))
    out: List[Dict[str, Any]] = []
    for c in convs:
        ch = str(c.get("channel") or "").strip().lower()
        if role == "admin":
            if not admin_monitor and ch != "customer_support":
                continue
            out.append(c)
            continue
        p_ids = [str(x).strip() for x in (c.get("participant_ids") or []) if x]
        p_emails = [str(x).strip().lower() for x in (c.get("participant_emails") or []) if x]
        if role == "customer":
            if ch not in ("customer_chef", "customer_delivery", "customer_support"):
                continue
            if (user_id and c.get("customer_id") == user_id) or c.get("customer_email") == user_email or user_email in p_emails or user_id in p_ids:
                out.append(c)
        elif role == "chef":
            if ch not in ("customer_chef", "delivery_chef"):
                continue
            if ch == "delivery_chef" and not c.get("delivery_partner_email"):
                continue
            if (user_id and c.get("chef_id") == user_id) or c.get("chef_email") == user_email or user_email in p_emails or user_id in p_ids:
                out.append(c)
        elif role == "delivery":
            if ch not in ("customer_delivery", "delivery_chef"):
                continue
            if (user_id and c.get("delivery_partner_id") == user_id) or c.get("delivery_partner_email") == user_email:
                out.append(c)
    out.sort(key=lambda x: str(x.get("last_message_at") or x.get("updated_at") or ""), reverse=True)
    return out


def _filter_chat_messages_for_user(
    dbm: DatabaseManager,
    user: Optional[Dict[str, Any]],
    filt_extra: Optional[Dict[str, Any]] = None,
    admin_monitor: bool = False,
) -> List[Dict[str, Any]]:
    """Enforce strict role, user_id, per-order, and 1-to-1 participant isolation on chat messages."""
    if not user:
        return []
    role = user.get("role", "")
    user_email = (user.get("email") or "").strip().lower()
    user_id = _ensure_user_id(dbm, user)
    chef_kitchen_low = str(user.get("kitchen_name") or "").strip().lower()
    filt_query = dict(filt_extra or {})
    chef_email_filter = str(filt_query.pop("chef_email", "") or "").strip().lower()

    raw_msgs = _clean_docs(dbm.collection("chat_messages").find(filt_query))
    allowed_channels = {
        "customer": {"customer_chef", "customer_delivery", "customer_support"},
        "chef": {"customer_chef", "delivery_chef"},
        "delivery": {"customer_delivery", "delivery_chef"},
        "admin": {"customer_chef", "customer_delivery", "delivery_chef", "customer_support"} if admin_monitor else {"customer_support"},
    }.get(role, set())
    peer_lookup = _build_customer_peer_lookup(dbm) if role in ("chef", "delivery", "admin") else {}
    avatar_lookup = _build_avatar_lookup(dbm)
    orders_by_id = {str(o.get("id") or ""): o for o in _clean_docs(dbm.collection("orders").find({}))}

    result: List[Dict[str, Any]] = []
    for m in raw_msgs:
        ch = (m.get("channel") or "").strip().lower()
        if ch not in allowed_channels:
            continue
        cleared_by = [str(e).strip().lower() for e in (m.get("cleared_by") or [])]
        if user_email and user_email in cleared_by:
            continue
        msg_cust = (m.get("customer_email") or "").strip().lower()
        msg_cust_id = str(m.get("customer_id") or "").strip()
        msg_chef_email = (m.get("chef_email") or "").strip().lower()
        msg_chef_id = str(m.get("chef_id") or "").strip()
        msg_chef_name = (m.get("chef_name") or "").strip().lower()
        msg_del_email = (m.get("delivery_partner_email") or "").strip().lower()
        msg_del_id = str(m.get("delivery_partner_id") or "").strip()
        s_email = (m.get("sender_email") or "").strip().lower()
        r_email = (m.get("recipient_email") or "").strip().lower()
        s_id = str(m.get("sender_id") or "").strip()
        r_id = str(m.get("receiver_id") or "").strip()
        ord_doc = orders_by_id.get(str(m.get("order_id") or "").strip())

        if role == "customer":
            if msg_cust_id and user_id and msg_cust_id != user_id:
                continue
            if msg_cust:
                if msg_cust != user_email:
                    continue
            elif user_email not in (s_email, r_email) and user_id not in (s_id, r_id):
                continue
            if chef_email_filter and ch == "customer_chef":
                if msg_chef_email and msg_chef_email != chef_email_filter:
                    continue
        elif role == "chef":
            if ch == "delivery_chef":
                # Only show delivery_chef messages for orders assigned to this chef AND an assigned delivery partner
                if not ord_doc or not str(ord_doc.get("deliveryPartnerEmail") or "").strip():
                    if msg_del_email == "" and msg_chef_email != user_email:
                        continue
                ord_chef_em = str((ord_doc or {}).get("chef_email") or "").strip().lower()
                ord_chef_nm = str((ord_doc or {}).get("chefName") or "").strip().lower()
                if msg_chef_email and msg_chef_email != user_email:
                    continue
                if ord_chef_em and ord_chef_em != user_email:
                    continue
                if not msg_chef_email and not ord_chef_em and chef_kitchen_low and ord_chef_nm and ord_chef_nm != chef_kitchen_low:
                    continue
            else:
                if msg_chef_id and user_id and msg_chef_id != user_id:
                    continue
                if msg_chef_email:
                    if msg_chef_email != user_email:
                        continue
                elif msg_chef_name and chef_kitchen_low and msg_chef_name != chef_kitchen_low:
                    continue
        elif role == "delivery":
            ord_del_em = str((ord_doc or {}).get("deliveryPartnerEmail") or "").strip().lower()
            if msg_del_id and user_id and msg_del_id != user_id:
                continue
            if msg_del_email:
                if msg_del_email != user_email:
                    continue
            elif ord_del_em:
                if ord_del_em != user_email:
                    continue
            elif s_email != user_email and r_email != user_email:
                continue

        if role in ("chef", "delivery", "admin") and ch != "delivery_chef":
            cust_key = msg_cust or (s_email if m.get("sender_role") == "customer" else r_email)
            peer = peer_lookup.get(cust_key, {})
            if peer:
                m = {**m, "customer_name": peer["name"], "customer_avatar": peer["profile_picture"]}

        s_avatar = str(m.get("sender_avatar") or "").strip()
        if is_placeholder_avatar(s_avatar):
            s_role = str(m.get("sender_role") or "customer").strip().lower()
            s_avatar = avatar_lookup.get(s_email) or (
                avatar_lookup.get(msg_cust) if s_role == "customer" and msg_cust else ""
            ) or (
                avatar_lookup.get(msg_chef_email) if s_role == "chef" and msg_chef_email else ""
            ) or resolve_default_human_avatar(str(m.get("sender_name") or ""), s_email, s_role)

        # Ensure formatted message_date & message_time always present
        if not m.get("message_date") or not m.get("message_time"):
            try:
                parsed_dt = datetime.fromisoformat(str(m.get("created_at") or "").replace("Z", "+00:00"))
            except ValueError:
                parsed_dt = datetime.now(timezone.utc)
            _, d_str, t_str = _format_msg_date_time(parsed_dt)
            m = {**m, "message_date": d_str, "message_time": t_str}

        m = {**m, "sender_avatar": s_avatar}
        result.append(m)
    result.sort(key=lambda x: str(x.get("created_at") or ""))
    return result


def _sanitize_customer_profile(cust: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Expose only non-sensitive profile summary fields unless needed for delivery checkout."""
    if not cust:
        return None
    doc = _clean_doc(cust)
    pic = doc.get("profile_picture") or doc.get("avatar") or ""
    return {
        "id": doc.get("id"),
        "name": doc.get("name", "Resident"),
        "avatar": pic,
        "profile_picture": pic,
        "wallet_balance": doc.get("wallet_balance", 2000),
        "active_subscription": doc.get("active_subscription"),
        "diet_preference": doc.get("diet_preference", ""),
        "spice_preference": doc.get("spice_preference", ""),
        "delivery_notes": doc.get("delivery_notes", ""),
        "verified_resident": bool(doc.get("verified_resident", True)),
        "total_orders": int(doc.get("total_orders", 0)),
        "total_spent": int(doc.get("total_spent", 0)),
        # The customer's own WhatsApp settings (this summary only goes to the customer themself / admin).
        "whatsapp_number": doc.get("whatsapp_number", ""),
        "whatsapp_enabled": bool(doc.get("whatsapp_enabled", False)),
    }


# ---------------------------------------------------------------------------
# Security / business-rule helpers
# ---------------------------------------------------------------------------

ORDER_STAGES = (
    "Order Placed",
    "Order Accepted by Home Chef",
    "Food Preparation Started",
    "Packing",
    "Food Ready for Delivery",
    "Handed to Delivery Partner",
    "Out for Delivery",
    "Order Delivered",
)
# Older orders may still carry these statuses from the previous flow.
LEGACY_ORDER_STATUSES = {"Delivery Partner Assigned", "Picked Up", "Delivered"}
ALL_ORDER_STATUSES = set(ORDER_STAGES) | LEGACY_ORDER_STATUSES | {"Rejected by Home Chef", "Cancelled"}
DELIVERED_STATUSES = {"Delivered", "Order Delivered"}
CLOSED_STATUSES = DELIVERED_STATUSES | {"Cancelled", "Rejected by Home Chef"}
DISPATCHED_STATUSES = {"Handed to Delivery Partner", "Picked Up", "Out for Delivery"} | DELIVERED_STATUSES
# The kitchen moves an order one step at a time, never skipping or going back.
CHEF_NEXT_STAGE = {
    "Order Placed": "Order Accepted by Home Chef",
    "Order Accepted by Home Chef": "Food Preparation Started",
    "Food Preparation Started": "Packing",
    "Packing": "Food Ready for Delivery",
    "Food Ready for Delivery": "Handed to Delivery Partner",
    "Delivery Partner Assigned": "Handed to Delivery Partner",  # legacy
}
CHEF_SETTABLE_STATUSES = set(CHEF_NEXT_STAGE.values()) | {"Rejected by Home Chef"}
DELIVERY_SETTABLE_STATUSES = {"Out for Delivery"}
# Delivery Partners can accept from Packing on, so a rider is on the way while the food is packed.
DELIVERY_CLAIMABLE_STATUSES = {"Packing", "Food Ready for Delivery", "Delivery Partner Assigned"}
# The pickup OTP (chef -> rider) is entered once the food is ready.
PICKUP_OTP_STATUSES = {"Food Ready for Delivery", "Delivery Partner Assigned"}

# Canonical customer meal plans (must match SUBSCRIPTION_PLANS in index.html).
CUSTOMER_SUBSCRIPTION_PLANS: Dict[str, Dict[str, Any]] = {
    "sub-daily": {
        "id": "sub-daily", "name": "Daily All-Day Meal Plan",
        "duration": "1 Day (Breakfast + Lunch + Dinner)", "price": 249, "savePct": "15% OFF", "badge": "Daily Plan",
        "perks": ["3 Fresh Homemade Meals Today", "Zero Delivery Charges", "Flexible Flat Delivery"],
    },
    "sub-weekly": {
        "id": "sub-weekly", "name": "Weekly Homestyle Lunch Plan",
        "duration": "7 Days (Mon–Sun)", "price": 899, "savePct": "18% OFF", "badge": "Most Popular",
        "perks": ["7 Fresh Homemade Thalis / Biryani Bowls", "Zero Delivery Charges", "Pause or Skip Any Day"],
    },
    "sub-monthly": {
        "id": "sub-monthly", "name": "Monthly Lunch + Dinner Combo",
        "duration": "30 Days (60 Meals)", "price": 3299, "savePct": "25% OFF", "badge": "Best Value",
        "perks": ["60 Homemade Lunch & Dinner Meals", "Priority Doorstep Delivery", "Free Weekend Sweet Treat"],
    },
}

BULK_DISCOUNT_PCT = 10
BULK_MIN_QTY = 10
MAX_ITEM_QTY = 50
MAX_BULK_QTY = 1000
DEFAULT_DELIVERY_CHARGE = 25
DEFAULT_DELIVERY_COMMISSION_PCT = 80
MAX_PARTNER_DELIVERY_CHARGE = 100
MAX_WALLET_TOPUP = 25000
MAX_WALLET_BALANCE = 100000

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
ORDER_ID_RE = re.compile(r"^#[A-Z]{2,4}-?\d{3,8}$")
PROMO_CODE_RE = re.compile(r"^[A-Z0-9]{3,20}$")
_UNSAFE_TEXT_RE = re.compile(r"[<>`\x00-\x08\x0b\x0c\x0e-\x1f]")

# Serialises money / stock mutations inside one process. Conditional updates
# (optimistic checks) additionally protect against races across processes.
_MONEY_LOCK = threading.RLock()


def _demo_payments_enabled() -> bool:
    """When true, simulated payments (free wallet top-ups, unverified UPI) are allowed. Never enable in production."""
    return (os.getenv("GCK_DEMO_PAYMENTS") or "").strip().lower() in ("1", "true", "yes", "on")


def _clean_text(val: Any, max_len: int = 500) -> str:
    """Strip characters that could inject HTML/JS when the frontend renders text with innerHTML."""
    s = _UNSAFE_TEXT_RE.sub("", str(val if val is not None else ""))
    s = s.replace('"', "”")
    return s.strip()[:max_len]


def _sanitize_output(obj: Any) -> Any:
    """Recursively neutralise HTML-significant characters in every string sent to the browser."""
    if isinstance(obj, str):
        if not obj or not any(ch in obj for ch in '<>`"'):
            return obj
        return obj.replace("<", "").replace(">", "").replace("`", "").replace('"', "”")
    if isinstance(obj, list):
        return [_sanitize_output(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_output(v) for k, v in obj.items()}
    return obj


def _drop_key(obj: Any, key: str) -> Any:
    """Recursively remove one key from every dict (used to keep the delivery OTP away from chefs/partners)."""
    if isinstance(obj, list):
        return [_drop_key(v, key) for v in obj]
    if isinstance(obj, dict):
        return {k: _drop_key(v, key) for k, v in obj.items() if k != key}
    return obj


def _round_half_up(x: float) -> int:
    """Round like JavaScript's Math.round (6.5 -> 7), so server totals match what the page shows."""
    return int(math.floor(x + 0.5))


def _safe_int(val: Any, default: int = 0, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    try:
        num = int(float(val))
    except (TypeError, ValueError):
        num = default
    if lo is not None:
        num = max(lo, num)
    if hi is not None:
        num = min(hi, num)
    return num


def _is_safe_image_url(url: str) -> bool:
    u = (url or "").strip()
    if not u:
        return True
    low = u.lower()
    if low.startswith(("https://", "http://", "/static/")):
        return not any(ch in u for ch in '<>"`\' ')
    return bool(re.match(r"^data:image/(png|jpe?g|webp|gif);base64,[A-Za-z0-9+/=]+$", u))


def _looks_like_image(raw: bytes, ext: str) -> bool:
    if ext == "png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return raw.startswith(b"\xff\xd8\xff")
    if ext == "webp":
        return raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return False


def _new_otp() -> str:
    return f"{secrets.randbelow(10000):04d}"


def _new_otp_pair() -> tuple:
    """(delivery OTP for the customer, pickup OTP for the chef): two different random 4-digit codes."""
    otp = _new_otp()
    pickup = _new_otp()
    while pickup == otp:
        pickup = _new_otp()
    return otp, pickup


def _with_stage_time(order_doc: Dict[str, Any], status: str, when: str) -> Dict[str, str]:
    """order.stage_times plus the time this status was reached (shown as ticks on the tracking page)."""
    times = dict(order_doc.get("stage_times") or {})
    times[status] = when
    return times


def _status_stamp(order_doc: Dict[str, Any], status: str, when: str) -> Dict[str, Any]:
    """Fields to $set on every status change: stage_times plus status_history [{status, at}] (one entry per change)."""
    history = [h for h in (order_doc.get("status_history") or []) if isinstance(h, dict)]
    if not history or history[-1].get("status") != status:
        history.append({"status": status, "at": when})
    return {"stage_times": _with_stage_time(order_doc, status, when), "status_history": history}


def _notify(dbm: DatabaseManager, role: str, email: str, title: str, message: str, order_id: str = "") -> None:
    """One notification. email "" = every user of that role (see _notification_filter). Never put an OTP here."""
    dbm.collection("notifications").insert_one({
        "role": role,
        "recipient_email": (email or "").strip().lower(),
        "title": title,
        "message": message,
        "order_id": order_id,
        "read": False,
        "created_at": _utc_now_iso(),
    })


# ---------------------------------------------------------------- WhatsApp
INDIAN_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")


def _normalize_whatsapp_number(raw: Any) -> str:
    """'' when empty, '+91XXXXXXXXXX' for a valid Indian mobile (10 digits starting 6-9), else ValueError."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if not digits:
        return ""
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not INDIAN_MOBILE_RE.match(digits):
        raise ValueError("Enter a valid 10-digit Indian mobile number (starting with 6, 7, 8 or 9) for WhatsApp.")
    return "+91" + digits


def _whatsapp_fields_from(payload: Dict[str, Any], existing: Dict[str, Any]) -> Dict[str, Any]:
    """whatsapp_number / whatsapp_enabled from a profile form (ValueError with a friendly message if invalid)."""
    out: Dict[str, Any] = {}
    number = existing.get("whatsapp_number") or ""
    if "whatsapp_number" in payload:
        number = _normalize_whatsapp_number(payload.get("whatsapp_number"))
        out["whatsapp_number"] = number
    if "whatsapp_enabled" in payload:
        enabled = bool(_parse_bool_flag(payload.get("whatsapp_enabled")))
        if enabled and not number:
            raise ValueError("Add your WhatsApp number to allow WhatsApp contact.")
        out["whatsapp_enabled"] = enabled
    elif "whatsapp_number" in payload and not number:
        out["whatsapp_enabled"] = False
    return out


def _run_in_background(fn: Callable[..., Any], *args: Any) -> None:
    """Start fn in a daemon thread (tests replace this to run it at once)."""
    threading.Thread(target=fn, args=args, daemon=True).start()


def _whatsapp_api_settings() -> Optional[Dict[str, str]]:
    """Meta WhatsApp Cloud API settings from .env, or None when automatic WhatsApp messages are off."""
    if os.getenv("WHATSAPP_ENABLED", "0").strip() != "1":
        return None
    cfg = {
        "token": os.getenv("WHATSAPP_TOKEN", "").strip(),
        "phone_number_id": os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip(),
        "template": os.getenv("WHATSAPP_TEMPLATE_ORDER_UPDATE", "").strip(),
        "language": os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en").strip() or "en",
    }
    if not (cfg["token"] and cfg["phone_number_id"] and cfg["template"]):
        logger.warning("WHATSAPP_ENABLED=1 but WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID / WHATSAPP_TEMPLATE_ORDER_UPDATE is missing.")
        return None
    return cfg


def _send_whatsapp_template(cfg: Dict[str, str], to_number: str, params: List[str]) -> None:
    """POST one template message. Runs in a background thread: errors are logged, never raised."""
    try:
        import requests  # optional dependency, only needed when WHATSAPP_ENABLED=1

        resp = requests.post(
            f"https://graph.facebook.com/v20.0/{cfg['phone_number_id']}/messages",
            headers={"Authorization": f"Bearer {cfg['token']}", "Content-Type": "application/json"},
            json={
                "messaging_product": "whatsapp",
                "to": to_number.lstrip("+"),
                "type": "template",
                "template": {
                    "name": cfg["template"],
                    "language": {"code": cfg["language"]},
                    "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}],
                },
            },
            timeout=5,
        )
        if resp.status_code >= 300:
            logger.warning("WhatsApp send failed (%s): %s", resp.status_code, str(resp.text)[:300])
    except Exception as exc:  # noqa: BLE001 - a WhatsApp problem must never affect the order
        logger.warning("WhatsApp send failed: %s", exc)


WHATSAPP_UPDATE_STATUSES = {
    "Order Accepted by Home Chef", "Food Preparation Started", "Packing", "Out for Delivery", "Order Delivered", "Delivered",
}


def _queue_whatsapp_order_update(dbm: DatabaseManager, order_doc: Dict[str, Any], status: str, text: str) -> None:
    """When WHATSAPP_ENABLED=1, also send this order update to a customer who allowed WhatsApp. Never blocks."""
    if status not in WHATSAPP_UPDATE_STATUSES:
        return
    cfg = _whatsapp_api_settings()
    if not cfg:
        return
    cust = dbm.collection("customers").find_one({"email": order_doc.get("customerEmail")}) or {}
    number = cust.get("whatsapp_number") or ""
    if not (cust.get("whatsapp_enabled") and number):
        return
    _run_in_background(_send_whatsapp_template, cfg, number, [str(order_doc.get("id") or ""), text])


def _first_name(name: Any, default: str) -> str:
    parts = str(name or "").split()
    return parts[0] if parts else default


def _order_chef_emails(order_doc: Dict[str, Any]) -> List[str]:
    emails = {str(order_doc.get("chef_email") or "").strip().lower()}
    emails |= {str(it.get("chef_email") or "").strip().lower() for it in (order_doc.get("items") or []) if isinstance(it, dict)}
    return sorted(emails - {""})


def _order_block(dbm: DatabaseManager, order_doc: Dict[str, Any]) -> str:
    cust = dbm.collection("customers").find_one({"email": order_doc.get("customerEmail")}) or {}
    block = str(cust.get("block") or "").strip()
    if not block:
        block = str(order_doc.get("customerFlat") or "").split(",")[0].strip()
    return block or "Emerald Heights"


def _notify_order_stage(dbm: DatabaseManager, order_doc: Dict[str, Any], status: str) -> None:
    """The notifications for one step of the order, each only to the people it concerns."""
    oid = order_doc.get("id", "")
    kitchen = order_doc.get("chefName") or "the Home Kitchen"
    rider = _first_name(order_doc.get("deliveryPartner"), "your delivery partner")
    customer = order_doc.get("customerEmail") or ""
    rider_email = str(order_doc.get("deliveryPartnerEmail") or "").strip().lower()
    customer_msgs = {
        "Order Accepted by Home Chef": f"Your order {oid} was accepted by {kitchen}",
        "Food Preparation Started": f"Your order {oid} is being prepared",
        "Packing": f"Your order {oid} is being packed",
        "Food Ready for Delivery": f"Your order {oid} is ready for pickup",
        "Handed to Delivery Partner": f"Your order {oid} was handed to {rider} for delivery",
        "Out for Delivery": f"Your order {oid} is out for delivery",
        "Order Delivered": f"Your order {oid} was delivered",
        "Delivered": f"Your order {oid} was delivered",
    }
    if customer and status in customer_msgs:
        detail = {
            "Handed to Delivery Partner": f"{rider} has collected your order {oid} from {kitchen}.",
            "Order Delivered": "Please share your rating!",
            "Delivered": "Please share your rating!",
        }.get(status, f"Status: {status}.")
        _notify(dbm, "customer", customer, customer_msgs[status], detail, oid)
        _queue_whatsapp_order_update(dbm, order_doc, status, customer_msgs[status])  # off unless WHATSAPP_ENABLED=1
    if status == "Packing" and not rider_email:
        _notify(dbm, "delivery", "", f"New pickup available: {oid} ({_order_block(dbm, order_doc)})",
                f"{order_doc.get('itemsSummary', '')} from {kitchen}. Accept it to collect when ready.", oid)
    if status == "Food Ready for Delivery":
        where = order_doc.get("pickupFlat") or "the kitchen"
        where = where if str(where).lower().startswith("flat") else f"Flat {where}" if re.match(r"^[A-Z]-\d+", str(where)) else where
        _notify(dbm, "delivery", rider_email, f"Order {oid} is packed and ready at {where}",
                f"Collect it from {kitchen} and enter the chef's pickup OTP.", oid)


def _new_order_id(dbm: DatabaseManager, prefix: str = "GK", requested: Any = None) -> str:
    """Use the client's suggested id only if it is well-formed and unused; otherwise mint a unique one."""
    req = str(requested or "").strip().upper()
    if req and ORDER_ID_RE.match(req) and not dbm.collection("orders").find_one({"id": req}):
        return req
    for _ in range(50):
        cand = f"#{prefix}{secrets.randbelow(900000) + 100000}"
        if not dbm.collection("orders").find_one({"id": cand}):
            return cand
    return f"#{prefix}{uuid.uuid4().hex[:10].upper()}"


def _dish_belongs_to_chef(user: Dict[str, Any], dish: Dict[str, Any]) -> bool:
    if user.get("role") == "admin":
        return True
    email = str(user.get("email") or "").strip().lower()
    d_email = str(dish.get("chef_email") or "").strip().lower()
    if d_email:
        return d_email == email
    kname = str(user.get("kitchen_name") or "").strip().lower()
    return bool(kname) and str(dish.get("chef") or "").strip().lower() == kname


def _order_belongs_to_chef(dbm: DatabaseManager, user: Dict[str, Any], order: Dict[str, Any]) -> bool:
    if user.get("role") == "admin":
        return True
    return any(o.get("id") == order.get("id") for o in _filter_orders_for_chef(dbm, user))


def _chef_runs_order(dbm: DatabaseManager, user: Dict[str, Any], order: Dict[str, Any]) -> bool:
    """May this chef accept, reject or move the order on? Only the kitchen the order was placed with. An old order
    can hold dishes of a second kitchen: that chef still sees the order (_order_belongs_to_chef) but cannot change it."""
    if user.get("role") == "admin":
        return True
    order_email = str(order.get("chef_email") or "").strip().lower()
    if order_email:
        return order_email == str(user.get("email") or "").strip().lower()
    order_kitchen = str(order.get("chefName") or "").strip().lower()
    if order_kitchen:
        return order_kitchen == str(user.get("kitchen_name") or "").strip().lower()
    return _order_belongs_to_chef(dbm, user, order)


def _order_assigned_to(order: Dict[str, Any], email: str) -> bool:
    return str(order.get("deliveryPartnerEmail") or "").strip().lower() == (email or "").strip().lower()


CART_HOLD_SECONDS = 15 * 60  # a cart line stops counting as "in carts" after 15 minutes without a change


def _reserved_qty_by_dish(dbm: DatabaseManager) -> Dict[str, int]:
    """Plates per dish id sitting in customers' carts, changed within the last 15 minutes.
    Only a count: real stock (food_items.availableQty) still drops only when an order is placed."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=CART_HOLD_SECONDS)
    reserved: Dict[str, int] = {}
    for doc in dbm.collection("cart").find({}):
        for it in doc.get("items") or []:
            if not isinstance(it, dict):
                continue
            ts = _parse_iso_dt(it.get("updated_at"))
            if not ts or ts < cutoff:
                continue
            key = str(it.get("id"))
            reserved[key] = reserved.get(key, 0) + _safe_int(it.get("qty"), 0, lo=0, hi=MAX_ITEM_QTY)
    return reserved


def _is_own_dish(dish: Dict[str, Any], user: Dict[str, Any]) -> bool:
    return user.get("role") == "chef" and _dish_belongs_to_chef(user, dish)


def _attach_reserved_qty(dbm: DatabaseManager, user: Optional[Dict[str, Any]], dishes: List[Dict[str, Any]]) -> None:
    """Chefs see reservedQty ("in carts") on their own dishes only; nobody else gets other customers' carts."""
    if not user or user.get("role") != "chef":
        return
    reserved = _reserved_qty_by_dish(dbm)
    for d in dishes:
        if _is_own_dish(d, user):
            d["reservedQty"] = reserved.get(str(d.get("id")), 0)


def _active_delivery_order_id(dbm: DatabaseManager, email: str) -> Optional[str]:
    """Newest order assigned to this Delivery Partner that is not delivered, cancelled or rejected (None if none).
    delivery_partners.current_order_id is not used: it kept an old demo value (#GK1025)."""
    if not (email or "").strip():
        return None
    active = [
        o for o in dbm.collection("orders").find({})
        if _order_assigned_to(o, email) and o.get("status") not in CLOSED_STATUSES
    ]
    if not active:
        return None
    newest = max(active, key=lambda o: str(o.get("updated_at") or o.get("created_at") or ""))
    return newest.get("id")


def _orders_visible_to(dbm: DatabaseManager, user: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Orders a user may see, with fields they must not see removed (OTP, other people's phone numbers)."""
    role = user.get("role")
    email = str(user.get("email") or "").strip().lower()
    # Codes: the customer sees the delivery "otp", the chef the "pickup_otp", the rider neither, the admin both.
    if role == "customer":
        docs = _clean_docs(dbm.collection("orders").find({"customerEmail": user["email"]}))
        return [{k: v for k, v in o.items() if k != "pickup_otp"} for o in docs]
    if role == "chef":
        docs = _filter_orders_for_chef(dbm, user)
        return [{k: v for k, v in o.items() if k != "otp"} for o in docs]
    if role == "delivery":
        out = []
        for o in _clean_docs(dbm.collection("orders").find({})):
            partner = str(o.get("deliveryPartnerEmail") or "").strip().lower()
            if partner and partner != email:
                continue
            o = {k: v for k, v in o.items() if k not in ("otp", "pickup_otp")}
            if not partner:
                o.pop("customerPhone", None)
            out.append(o)
        return out
    return _clean_docs(dbm.collection("orders").find({}))


def _notification_filter(user: Dict[str, Any]) -> Dict[str, Any]:
    """A user's own notifications plus broadcasts to their role (no recipient set)."""
    return {"$or": [
        {"recipient_email": user["email"]},
        {"role": user["role"], "recipient_email": {"$in": ["", None]}},
    ]}


def _user_notifications(dbm: DatabaseManager, user: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The user's notifications, newest first. A role broadcast is shared by everyone in that role,
    so its read state is per reader (read_by), never one flag for all."""
    items = _clean_docs(dbm.collection("notifications").find(_notification_filter(user)))
    for n in items:
        if not n.get("recipient_email"):
            n["read"] = user["email"] in (n.get("read_by") or [])
        n.pop("read_by", None)
    items.sort(key=lambda n: str(n.get("created_at") or ""), reverse=True)
    return items


def _mark_notifications_read(dbm: DatabaseManager, user: Dict[str, Any]) -> int:
    """Mark everything this user can see as read, for this user only. Returns how many changed."""
    own_ids, broadcast_ids = [], []
    for n in dbm.collection("notifications").find(_notification_filter(user)):
        if n.get("recipient_email"):
            if not n.get("read"):
                own_ids.append(n["_id"])
        elif user["email"] not in (n.get("read_by") or []):
            broadcast_ids.append(n["_id"])
    # Two writes in all, however many notifications there are (the bell must clear at once).
    if own_ids:
        dbm.collection("notifications").update_many({"_id": {"$in": own_ids}}, {"$set": {"read": True}})
    if broadcast_ids:
        dbm.collection("notifications").update_many({"_id": {"$in": broadcast_ids}}, {"$push": {"read_by": user["email"]}})
    return len(own_ids) + len(broadcast_ids)


def _cancel_refund_restock(dbm: DatabaseManager, order_doc: Dict[str, Any], new_status: str, reason: str = "") -> Dict[str, Any]:
    """Close an order, refunding wallet payments and returning stock exactly once."""
    order_id = order_doc["id"]
    now_iso = _utc_now_iso()
    with _MONEY_LOCK:
        claim = dbm.collection("orders").update_one(
            {"id": order_id, "stock_restored": {"$ne": True}},
            {"$set": {"stock_restored": True, "status": new_status, "decision_reason": reason or order_doc.get("decision_reason", ""), "updated_at": now_iso,
                      **_status_stamp(order_doc, new_status, now_iso)}},
        )
        if claim.matched_count == 0:
            dbm.collection("orders").update_one({"id": order_id}, {"$set": {"status": new_status, "updated_at": now_iso, **_status_stamp(order_doc, new_status, now_iso)}})
            return _clean_doc(dbm.collection("orders").find_one({"id": order_id})) or {}
        restock_items = [] if order_doc.get("order_type") == "bulk" else (order_doc.get("items") or [])
        for it in restock_items:
            qty = _safe_int(it.get("qty"), 0, lo=0)
            if not qty or it.get("id") is None:
                continue
            dish = _find_food_item(dbm, it.get("id"))
            if not dish:
                continue
            new_qty = _safe_int(dish.get("availableQty"), 0, lo=0) + qty
            dbm.collection("food_items").update_one(
                {"id": dish["id"]},
                {"$set": {"availableQty": new_qty, "available": True, "updated_at": now_iso}},
            )
            dbm.collection("food_inventory").update_one(
                {"dish_id": dish["id"]}, {"$set": {"remaining_qty": new_qty, "updated_at": now_iso}}, upsert=True,
            )
        total = _safe_int(order_doc.get("total"), 0, lo=0)
        pay_updates: Dict[str, Any] = {}
        if order_doc.get("paymentMethod") == "Wallet" and total > 0 and order_doc.get("customerEmail"):
            dbm.collection("customers").update_one({"email": order_doc["customerEmail"]}, {"$inc": {"wallet_balance": total}})
            pay_updates = {"paymentStatus": "Refunded to Wallet", "refunded": True}
            dbm.collection("payments").insert_one({
                "order_id": order_id, "user_email": order_doc["customerEmail"], "method": "Wallet",
                "amount": -total, "status": "Refunded to Wallet", "created_at": now_iso,
            })
        elif order_doc.get("paymentMethod") == "UPI" and total > 0:
            pay_updates = {"paymentStatus": "Refund Pending (UPI)"}
        elif order_doc.get("paymentMethod") == "COD":
            pay_updates = {"paymentStatus": "Not Collected (Cancelled)"}
        if pay_updates:
            dbm.collection("orders").update_one({"id": order_id}, {"$set": pay_updates})
        if total > 0:
            dbm.collection("marketing_analytics").update_one(
                {"metric_key": "dashboard_summary"},
                {"$inc": {"total_gross_revenue": -total, "net_profit": -int(total * 0.45)}},
            )
    return _clean_doc(dbm.collection("orders").find_one({"id": order_id})) or {}


# ---------------------------------------------------------------- checkout: one cart, one order per kitchen
CHECKOUT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,80}$")
CHECKOUT_FAILED = "Your order could not be placed. No money was taken and nothing was ordered. Please try again."


def _checkout_id(user: Dict[str, Any], key: Any) -> str:
    """The id that links the orders of one checkout. The page sends one key per Pay attempt, so a second click or a
    retry gives the same id and is recognised. Without a usable key every request is its own checkout."""
    raw = str(key or "").strip()
    if not CHECKOUT_KEY_RE.match(raw):
        return f"CHK-{uuid.uuid4().hex[:20].upper()}"
    return f"CHK-{hashlib.sha256((user['email'] + '|' + raw).encode('utf-8')).hexdigest()[:20].upper()}"


def _dish_owner(dbm: DatabaseManager, dish: Dict[str, Any]) -> str:
    """Who cooks this dish, from the database: the chef's email (old dishes without one: found by kitchen name)."""
    email = str(dish.get("chef_email") or "").strip().lower()
    kitchen = str(dish.get("chef") or "").strip()
    if not email and kitchen:
        chef = next((c for c in dbm.collection("chefs").find({}) if str(c.get("kitchen_name") or "").strip().lower() == kitchen.lower()), {})
        email = str(chef.get("email") or "").strip().lower()
    return email or kitchen.lower()


def _checkout_reply(dbm: DatabaseManager, user: Dict[str, Any], orders: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    """What the customer gets back. The pickup OTPs are for the chefs only."""
    cust = dbm.collection("customers").find_one({"email": user["email"]}) or {}
    seen = [{k: v for k, v in (_clean_doc(o) or {}).items() if k != "pickup_otp"} for o in orders]
    return {
        "ok": True, "checkout_id": orders[0]["checkout_id"], "total": sum(o["total"] for o in orders),
        "order": seen[0], "orders": seen, "walletBalance": cust.get("wallet_balance", 2000), **extra,
    }


def _find_checkout(dbm: DatabaseManager, user: Dict[str, Any], checkout_id: str) -> List[Dict[str, Any]]:
    """The orders of a checkout that is already placed ([] if there is none, or if it is not complete yet)."""
    found = list(dbm.collection("orders").find({"customerEmail": user["email"], "checkout_id": checkout_id}))
    found.sort(key=lambda o: o.get("checkout_index", 1))
    return found if found and len(found) == found[0].get("checkout_count", 1) else []


def _return_stock(dbm: DatabaseManager, taken: List[Dict[str, Any]]) -> None:
    for t in taken:
        dbm.collection("food_items").update_one({"id": t["id"]}, {"$inc": {"availableQty": t["qty"]}, "$set": {"available": t["available"]}})
        dish = dbm.collection("food_items").find_one({"id": t["id"]}) or {}
        dbm.collection("food_inventory").update_one({"dish_id": t["id"]}, {"$set": {"remaining_qty": dish.get("availableQty", 0)}})


def _place_checkout(dbm: DatabaseManager, user: Dict[str, Any], payload: Dict[str, Any]) -> tuple:
    """Turn one cart into one order per kitchen, paid once. Returns (answer, http code).
    All or nothing: everything is checked and prepared first; if taking the money, taking the stock or saving an
    order then fails, what was already done is undone. The lock makes a double click wait and then find the orders."""
    order_data = payload.get("order") or {}
    if not isinstance(order_data, dict):
        return {"error": "Invalid order."}, 400
    checkout_id = _checkout_id(user, order_data.get("checkout_key"))
    with _MONEY_LOCK:
        placed = _find_checkout(dbm, user, checkout_id)
        if placed:
            return _checkout_reply(dbm, user, placed, conversations=[], updatedDishes=[], duplicate=True), 200
        orders, error, code = _prepare_checkout(dbm, user, payload, checkout_id)
        if error:
            return {"error": error}, code
        return _commit_checkout(dbm, user, orders, checkout_id, _clean_text(order_data.get("customerAddress"), 200))


def _prepare_checkout(dbm: DatabaseManager, user: Dict[str, Any], payload: Dict[str, Any], checkout_id: str) -> tuple:
    """Check the cart and build the orders without changing anything. Returns (orders, error, http code)."""
    order_data = payload.get("order") or {}
    order_type = "bulk" if str(order_data.get("order_type") or "").strip().lower() == "bulk" else "regular"
    cart_items = payload.get("cart") or []
    if not cart_items and order_type == "bulk":
        # The bulk/event form sends its single line item inside the order.
        cart_items = order_data.get("items") or []
    if not isinstance(cart_items, list) or not cart_items:
        return [], "Your cart is empty. Please add food items before placing an order.", 400
    if len(cart_items) > 50:
        return [], "Too many items in one order.", 400
    method = str(order_data.get("paymentMethod") or "UPI").strip()
    if method not in ("UPI", "Wallet", "COD"):
        method = "UPI"

    # Merge duplicate lines, then validate every dish against the live menu.
    merged: Dict[str, Dict[str, Any]] = {}
    for item in cart_items:
        if not isinstance(item, dict):
            return [], "Invalid cart item.", 400
        key = str(item.get("id") if item.get("id") is not None else item.get("name") or "")
        if key in merged:
            merged[key]["qty"] += _safe_int(item.get("qty"), 1, lo=1)
        else:
            merged[key] = {"id": item.get("id"), "name": item.get("name"), "qty": _safe_int(item.get("qty"), 1, lo=1)}

    kitchens: Dict[str, List[tuple]] = {}  # owner in the database -> [(qty, dish)], in cart order
    for item in merged.values():
        if order_type == "bulk":
            qty = _safe_int(item["qty"], BULK_MIN_QTY, lo=BULK_MIN_QTY, hi=MAX_BULK_QTY)
        else:
            qty = _safe_int(item["qty"], 1, lo=1, hi=MAX_ITEM_QTY)
        dish_raw = _find_food_item(dbm, item.get("id"), str(item.get("name") or ""))
        if not dish_raw:
            return [], f"{_clean_text(item.get('name') or 'Selected food item', 80)} is no longer in the menu.", 400
        dish_doc = _normalize_dish_availability(dish_raw)
        if dish_doc.get("published", True) is False:
            return [], f"{dish_doc['name']} is currently unpublished and cannot be ordered.", 400
        chef_em = str(dish_doc.get("chef_email") or "").strip().lower()
        if chef_em:
            chef_state = dbm.collection("chefs").find_one({"email": chef_em}) or {}
            if chef_state.get("approval_status", "approved") in ("pending", "rejected"):
                return [], f"{dish_doc['name']} is currently unavailable (kitchen paused).", 400
        curr_qty = _safe_int(dish_doc.get("availableQty", 0), 0, lo=0)
        can_preorder = bool(dish_doc.get("acceptPreorder", False))
        # Bulk/event orders are cooked for a future date on the chef's approval, so today's stock does not limit them.
        if order_type != "bulk":
            if dish_doc.get("available", True) is False or (not can_preorder and curr_qty <= 0):
                return [], f"{dish_doc['name']} is currently unavailable (0 stock).", 400
            if not can_preorder and qty > curr_qty:
                return [], f"Only {curr_qty} left for {dish_doc['name']}.", 400
        kitchens.setdefault(_dish_owner(dbm, dish_doc), []).append((qty, dish_doc))

    # The server alone decides the price: menu prices, a validated coupon, or the fixed bulk discount.
    # The discount is worked out once for the whole cart, then shared between the orders to the exact rupee.
    subtotals = [sum(_safe_int(d.get("price", 0), 0, lo=0) * qty for qty, d in lines) for lines in kitchens.values()]
    cart_subtotal = sum(subtotals)
    cart_discount = 0
    promo_code = ""
    if order_type == "bulk":
        cart_discount = cart_subtotal - _round_half_up(cart_subtotal * (100 - BULK_DISCOUNT_PCT) / 100)
    else:
        promo_code = str(order_data.get("promoCode") or "").strip().upper()
        if promo_code:
            promo = next(
                (p for p in _sync_dynamic_festival_promotions(dbm) if str(p.get("code", "")).upper() == promo_code),
                None,
            )
            if not promo:
                return [], f"Coupon '{_clean_text(promo_code, 20)}' is invalid or expired.", 400
            pct = _safe_int(promo.get("discount"), 0, lo=0, hi=90)
            cart_discount = _round_half_up(cart_subtotal * pct / 100)
    discounts = _split_by_weight(cart_discount, subtotals)
    # One delivery fee per checkout, shared too (it pays the riders; customers are not charged for delivery).
    del_charges = _split_by_weight(DEFAULT_DELIVERY_CHARGE, [1] * len(kitchens))
    del_comms = _split_by_weight(round(DEFAULT_DELIVERY_CHARGE * DEFAULT_DELIVERY_COMMISSION_PCT / 100), del_charges)

    if method == "Wallet":
        payment_status = "Paid via Wallet"
    elif method == "COD":
        payment_status = "Cash on Delivery"
    else:
        payment_status = "Paid via UPI QR" if _demo_payments_enabled() else "UPI Payment Pending Verification"

    cust_doc = dbm.collection("customers").find_one({"email": user["email"]}) or {}
    fallback_flat = f"{user.get('block', 'Resident')}, {user.get('flat_no', '')}".strip(", ")
    delivery_loc = _clean_text(order_data.get("customerAddress") or cust_doc.get("saved_address") or "", 200) or fallback_flat or "Community Delivery"
    cust_phone = re.sub(r"[^0-9+\-\s()]", "", str(order_data.get("customerPhone") or ""))[:20].strip()
    special_inst = _clean_text(order_data.get("special_instructions") or order_data.get("specialInstructions") or "", 500)
    event_date = _clean_text(order_data.get("event_date"), 20) or None
    order_cust_id = _ensure_user_id(dbm, user)
    placed_dt = datetime.now(timezone.utc)

    orders: List[Dict[str, Any]] = []
    used_ids: set = set()
    used_otps: set = set()
    for n, lines in enumerate(kitchens.values()):
        first_dish = lines[0][1]
        chef_info = _resolve_chef_for_chat(
            dbm, str(first_dish.get("chef_email") or "").strip().lower(), str(first_dish.get("chef") or "").strip(), None,
        )
        chef_email = str(first_dish.get("chef_email") or "").strip().lower() or chef_info["email"]
        items = [{
            "id": d["id"],
            "name": d["name"],
            "img": str(d.get("img") or "").strip(),
            "qty": qty,
            "price": _safe_int(d.get("price", 0), 0, lo=0),
            "subtotal": qty * _safe_int(d.get("price", 0), 0, lo=0),
            "category": d.get("category", ""),
            "food_type": "Healthy" if d.get("is_healthy") else d.get("food_type", "Normal"),
            "chef": d.get("chef", ""),
            "chef_email": d.get("chef_email", ""),
        } for qty, d in lines]
        summary = ", ".join(f"{it['qty']}x {it['name']}" for it in items)
        if order_type == "bulk" and event_date:
            summary += f" (Bulk Event: {event_date})"
        order_id = _new_order_id(dbm, "BLK" if order_type == "bulk" else "GK", order_data.get("id") if n == 0 else None)
        while order_id in used_ids:
            order_id = _new_order_id(dbm, "BLK" if order_type == "bulk" else "GK")
        used_ids.add(order_id)
        delivery_otp, pickup_otp = _new_otp_pair()
        while {delivery_otp, pickup_otp} & used_otps:  # no code of one order works for another one of this checkout
            delivery_otp, pickup_otp = _new_otp_pair()
        used_otps |= {delivery_otp, pickup_otp}
        total = max(0, subtotals[n] - discounts[n])
        commission_amt = round(total * 0.10)
        orders.append({
            "id": order_id,
            "checkout_id": checkout_id,  # the same on every order of this checkout
            "checkout_index": n + 1,
            "checkout_count": len(kitchens),
            "customer_id": order_cust_id,
            "customerName": user.get("name", "Resident"),
            "customerEmail": user["email"],
            "customerFlat": delivery_loc,
            "customerAddress": delivery_loc,
            "customerPhone": cust_phone,
            "chef_id": _resolve_user_record(dbm, chef_email, "chef")["user_id"],
            "chef_email": chef_email,
            "chefName": first_dish.get("chef") or chef_info["name"] or "Home Kitchen",
            "pickupFlat": first_dish.get("flat") or "Ground Floor Kitchen",
            "itemsSummary": summary,
            "items": items,
            "order_type": order_type,
            "event_date": event_date,
            "special_instructions": special_inst,
            "subtotal": subtotals[n],
            "promo_code": promo_code,
            "total": total,
            "platform_commission": commission_amt,
            "chef_net_earning": max(0, total - commission_amt),
            "delivery_charge": del_charges[n],
            "delivery_commission_pct": DEFAULT_DELIVERY_COMMISSION_PCT,
            "delivery_commission": del_comms[n],
            "discount": discounts[n],
            "paymentMethod": method,
            "paymentStatus": payment_status,
            "status": "Order Placed",
            "otp": delivery_otp,  # customer -> rider at the door (customer and admin only)
            "pickup_otp": pickup_otp,  # chef -> rider at the kitchen (chef and admin only)
            "pickup_otp_verified": False,
            "stage_times": {"Order Placed": placed_dt.isoformat()},
            "status_history": [{"status": "Order Placed", "at": placed_dt.isoformat()}],
            "delivery_partner_id": "",
            "deliveryPartner": "",
            "deliveryPartnerEmail": "",
            "deliveryPartnerPhone": "",
            "estimated_delivery_time": "",
            "estimated_arrival_msg": "",
            "estimated_delivery": "15-20 mins",
            "order_date": placed_dt.astimezone(INDIA_TZ).strftime("%Y-%m-%d"),
            "order_time": placed_dt.astimezone(INDIA_TZ).strftime("%I:%M %p"),
            "created_at": placed_dt.isoformat(),
        })
    return orders, "", 200


def _commit_checkout(dbm: DatabaseManager, user: Dict[str, Any], orders: List[Dict[str, Any]], checkout_id: str, address: str) -> tuple:
    """Take the money once, take the stock and save every order, or leave everything as it was."""
    total = sum(o["total"] for o in orders)
    method = orders[0]["paymentMethod"]
    customers = dbm.collection("customers")
    me = {"email": user["email"]}
    # A second server process does not share the lock: only one request can write this id on the customer.
    if customers.find_one(me):
        if customers.update_one({**me, "last_checkout_id": {"$ne": checkout_id}}, {"$set": {"last_checkout_id": checkout_id}}).matched_count == 0:
            return {"error": "This order is already being placed. Please check My Orders before trying again."}, 409

    charged = False
    taken: List[Dict[str, Any]] = []
    error, code = "", 409
    try:
        if method == "Wallet":
            charged = customers.update_one(
                {**me, "wallet_balance": {"$gte": total}}, {"$inc": {"wallet_balance": -total}},
            ).matched_count > 0
            if not charged:
                error, code = "Insufficient Wallet Balance", 400
        if not error and orders[0]["order_type"] != "bulk":
            error = _take_stock(dbm, orders, taken)
        if not error:
            for o in orders:
                dbm.collection("orders").insert_one(o)
                dbm.collection("payments").insert_one({
                    "order_id": o["id"], "checkout_id": checkout_id, "user_email": user["email"], "method": method,
                    "amount": o["total"], "status": o["paymentStatus"], "created_at": _utc_now_iso(),
                })
    except Exception:
        logger.exception("Checkout %s failed and is undone", checkout_id)
        error, code = CHECKOUT_FAILED, 500
    if error:
        dbm.collection("orders").delete_many({"checkout_id": checkout_id, "customerEmail": user["email"]})
        dbm.collection("payments").delete_many({"checkout_id": checkout_id, "user_email": user["email"]})
        _return_stock(dbm, taken)
        undo: Dict[str, Any] = {"$set": {"last_checkout_id": ""}}
        if charged:
            undo["$inc"] = {"wallet_balance": total}
        customers.update_one(me, undo)
        return {"error": error}, code

    # The orders are placed. A problem in the follow-up work below is logged, it must not look like a failed order.
    conversations: List[Dict[str, Any]] = []
    try:
        dbm.collection("cart").update_one(
            {"user_email": user["email"]}, {"$set": {"items": [], "updated_at": _utc_now_iso()}}, upsert=True,
        )
        saved: Dict[str, Any] = {"updated_at": _utc_now_iso()}
        if address:
            saved["saved_address"] = address
        if orders[0]["customerPhone"]:
            saved["phone"] = orders[0]["customerPhone"]
        customers.update_one(me, {"$set": saved})
        for o in orders:
            _notify(dbm, "chef", o["chef_email"], f"New order {o['id']}: {o['itemsSummary']}",
                    f"{o['customerName']} ({o['customerFlat']}) placed this order.", o["id"])
            conversations.append(_upsert_order_conversation(dbm, "customer_chef", o))
        dbm.collection("marketing_analytics").update_one(
            {"metric_key": "dashboard_summary"},
            {"$inc": {"total_gross_revenue": total, "net_profit": sum(int(o["total"] * 0.45) for o in orders)}},
        )
    except Exception:
        logger.exception("Follow-up work of checkout %s failed (the orders are placed)", checkout_id)
    # Delivery Partners are told when an order reaches Packing (they cannot take it before that).
    dish_ids = [it["id"] for o in orders for it in o["items"]]
    updated_dishes = [_clean_doc(_normalize_dish_availability(d)) for d in (dbm.collection("food_items").find_one({"id": i}) for i in dish_ids) if d]
    return _checkout_reply(dbm, user, orders, conversation=conversations[0] if conversations else None,
                           conversations=conversations, updatedDishes=updated_dishes), 201


def _take_stock(dbm: DatabaseManager, orders: List[Dict[str, Any]], taken: List[Dict[str, Any]]) -> str:
    """Take every dish of every order out of stock, noting each in `taken`. Returns an error text, or ""."""
    for it in (it for o in orders for it in o["items"]):
        fresh = dbm.collection("food_items").find_one({"id": it["id"]})
        if not fresh:
            return f"{it['name']} is no longer in the menu."
        norm = _normalize_dish_availability(dict(fresh))
        left = _safe_int(norm.get("availableQty", 0), 0, lo=0)
        can_pre = bool(norm.get("acceptPreorder", False))
        if not can_pre and it["qty"] > left:
            return f"Only {left} left for {it['name']}."
        new_qty = max(0, left - it["qty"])
        stock_filter: Dict[str, Any] = {"id": it["id"]}
        if "availableQty" in fresh:  # only if nobody changed it since it was read
            stock_filter["availableQty"] = fresh["availableQty"]
        now_iso = _utc_now_iso()
        res = dbm.collection("food_items").update_one(
            stock_filter, {"$set": {"availableQty": new_qty, "available": new_qty > 0 or can_pre, "updated_at": now_iso}},
        )
        if res.matched_count == 0:
            return "Stock changed while ordering. Please try again."
        taken.append({"id": it["id"], "qty": left - new_qty, "available": norm.get("available", True)})
        dbm.collection("food_inventory").update_one(
            {"dish_id": it["id"]}, {"$set": {"remaining_qty": new_qty, "updated_at": now_iso}}, upsert=True,
        )
    return ""


class _RateLimiter:
    """Small in-memory sliding-window limiter (per process)."""

    def __init__(self) -> None:
        self._hits: Dict[str, deque] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, window: float) -> deque:
        q = self._hits.setdefault(key, deque())
        cutoff = time.monotonic() - window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key: str, limit: int, window: float) -> bool:
        with self._lock:
            return len(self._prune(key, window)) >= limit

    def hit(self, key: str, window: float) -> None:
        with self._lock:
            self._prune(key, window).append(time.monotonic())

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


def _proxy_count() -> int:
    raw = (os.getenv("PROXY_COUNT") or "1").strip()
    if not re.fullmatch(r"[0-9]{1,2}", raw):
        raise RuntimeError("PROXY_COUNT must be a whole number, for example 1 or 3.")
    return int(raw)


def _addresses_only(value: Optional[str]) -> str:
    """For the log: keep IP addresses. A visitor can write anything in the header, so other text is not logged."""
    def clean(part: str) -> str:
        try:
            return str(ipaddress.ip_address(part.strip()))
        except ValueError:
            return "not-an-ip"
    return ", ".join(clean(part) for part in value.split(",")) if value else "-"


def create_app(db_manager: Optional[DatabaseManager] = None) -> Flask:
    app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
    if os.getenv("RENDER"):
        # Behind Render's proxy: take the visitor's address from X-Forwarded-For, PROXY_COUNT entries from the
        # right. Never do this elsewhere: without a proxy anyone could send that header and dodge the sign-in limit.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxy_count(), x_proto=1)
    log_proxy_info = (os.getenv("LOG_PROXY_INFO") or "").strip() == "1"
    secret = (os.getenv("FLASK_SECRET_KEY") or "").strip()
    if not secret:
        secret = secrets.token_hex(32)
        logger.warning("FLASK_SECRET_KEY is not set: using a random key (all sessions end when the server restarts).")
    app.secret_key = secret
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = (os.getenv("SESSION_COOKIE_SECURE") or "").strip().lower() in ("1", "true", "yes")
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
    limiter = _RateLimiter()

    dbm = db_manager or get_db_manager()
    _ensure_admin_and_usernames(dbm)
    _ensure_subscription_plans(dbm)
    db_status = dbm.get_status()
    logger.info(
        "Backend initialized | db_connected=%s | db_mode=%s | db_name=%s | db_url=%s",
        db_status["connected"],
        db_status["mode"],
        db_status["db_name"],
        db_status["url"],
    )

    def require_auth(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not session.get("user"):
                return jsonify({"error": "Authentication required"}), 401
            return fn(*args, **kwargs)
        return wrapper

    def require_roles(*allowed_roles: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            @wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                user = session.get("user")
                if not user:
                    return jsonify({"error": "Authentication required"}), 401
                if user.get("role") not in allowed_roles:
                    return jsonify({"error": "Forbidden for current role"}), 403
                return fn(*args, **kwargs)
            return wrapper
        return decorator

    def _client_ip() -> str:
        return (request.remote_addr or "unknown").strip()

    @app.before_request
    def _security_gate() -> Any:
        # CSRF defence: state-changing requests must come from this site.
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            source = request.headers.get("Origin") or request.headers.get("Referer") or ""
            if source:
                src_host = re.sub(r"^[a-z]+://", "", source.strip().lower()).split("/")[0]
                if src_host and src_host != (request.host or "").lower():
                    return jsonify({"error": "Cross-site request blocked."}), 403
        # Accounts disabled by the Administrator lose their session immediately.
        sess_user = session.get("user")
        if sess_user and request.path.startswith("/api/") and request.path not in ("/api/auth/logout", "/api/health"):
            db_user = dbm.collection("users").find_one({"email": sess_user.get("email")})
            if not db_user or db_user.get("active") is False or db_user.get("role") != sess_user.get("role"):
                session.clear()
                return jsonify({"error": "Account is currently disabled by Administrator."}), 401
        return None

    @app.after_request
    def _harden_response(resp: Response) -> Response:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        # The page and its scripts must never be served from a stale browser cache:
        # an old index.html/backend_sync.js against a newer server breaks cart and stock updates.
        if request.path == "/" or request.path.endswith((".js", ".css", ".html")):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        if resp.mimetype == "application/json" and not resp.direct_passthrough:
            try:
                data = json.loads(resp.get_data(as_text=True))
            except ValueError:
                return resp
            data = _sanitize_output(data)
            # The doorstep OTP is the customer's proof of delivery: chefs and delivery
            # partners must never receive it, whichever endpoint returns the order.
            # Likewise the pickup OTP is the chef's proof of hand-over: only the chef and the admin get it.
            resp_role = (session.get("user") or {}).get("role")
            if resp_role != "admin":
                if resp_role != "customer":
                    data = _drop_key(data, "otp")
                if resp_role != "chef":
                    data = _drop_key(data, "pickup_otp")
            resp.set_data(json.dumps(data, ensure_ascii=False))
        return resp

    @app.errorhandler(413)
    def _too_large(_err: Any) -> Any:
        return jsonify({"error": "Upload is too large."}), 413

    @app.errorhandler(500)
    def _server_error(err: Any) -> Any:
        logger.exception("Unhandled server error: %s", err)
        return jsonify({"error": "Something went wrong. Please try again."}), 500

    @app.get("/")
    def serve_index() -> Response:
        index_path = os.path.join(BASE_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        bridge_tag = '<script src="/backend_sync.js"></script>'
        if bridge_tag not in html:
            html = html.replace("</body>", f"  {bridge_tag}\n</body>")
        return Response(html, mimetype="text/html")

    @app.get("/backend_sync.js")
    def serve_backend_sync() -> Response:
        return send_from_directory(STATIC_DIR, "backend_sync.js", mimetype="application/javascript")

    @app.get("/api/health")
    def health_check() -> Any:
        col_names = dbm.db.list_collection_names()
        db_status = dbm.get_status()
        is_admin = (session.get("user") or {}).get("role") == "admin"
        return jsonify({
            "status": "ok",
            "service": "Gated Community Kitchen",
            "database_connected": db_status["connected"],
            "database_mode": db_status["mode"],
            "database_name": db_status["db_name"],
            # Connection details are only shown to a signed-in Administrator.
            "database_url": db_status["url"] if is_admin else None,
            "database_fallback_target": db_status["fallback_target"] if is_admin else None,
            "database_error": db_status["error"] if is_admin else None,
            "collections_expected": len(COLLECTIONS),
            "collections": COLLECTIONS,
            "active_collections": col_names,
            "timestamp": _utc_now_iso(),
        })

    @app.post("/api/auth/login")
    def auth_login() -> Any:
        if log_proxy_info:
            # Addresses only: never add emails, passwords or cookies here.
            original = request.environ.get("werkzeug.proxy_fix.orig", {}).get("REMOTE_ADDR", request.remote_addr)
            logger.info(
                "Login proxy info | x_forwarded_for=%s | original_remote_addr=%s | remote_addr=%s",
                _addresses_only(request.headers.get("X-Forwarded-For")),
                _addresses_only(original),
                _addresses_only(request.remote_addr),
            )
        payload = request.get_json(silent=True) or {}
        role = (payload.get("role") or "").strip().lower()
        identifier = (
            payload.get("username")
            or payload.get("email")
            or payload.get("name")
            or ""
        ).strip()
        flat_no = (payload.get("flat_no") or "").strip()
        password = payload.get("password") or ""

        # The role tile the person picked is only a hint: a correct email/name + password signs them in with the
        # role stored on their account (a chef who left the Customer tile selected still lands on the chef dashboard).
        if not identifier or not password:
            return jsonify({"error": "Name/username or email, and password are required."}), 400

        id_lower = identifier.lower()
        rl_keys = (f"login-ip:{_client_ip()}", f"login-id:{id_lower}")
        if limiter.blocked(rl_keys[0], 20, 600) or limiter.blocked(rl_keys[1], 8, 600):
            return jsonify({"error": "Too many failed sign-in attempts. Please wait 10 minutes and try again."}), 429

        def _fail(msg: str, code: int = 401) -> Any:
            for k in rl_keys:
                limiter.hit(k, 600)
            return jsonify({"error": msg}), code

        once = RequestReads(dbm)
        user = once.collection("users").find_one({"email": id_lower})
        if not user:
            matches = []
            for candidate in once.collection("users").find({}):
                cand_email = str(candidate.get("email") or "").strip().lower()
                cand_user = str(candidate.get("username") or "").strip().lower()
                cand_name = str(candidate.get("name") or "").strip().lower()
                cand_prefix = cand_email.split("@")[0].split(".")[0].lower() if cand_email else ""
                if id_lower in {cand_user, cand_name, cand_prefix} - {""}:
                    matches.append(candidate)
            if len(matches) > 1 and role:
                # The same name in two roles: the selected tile decides which account is meant.
                matches = [m for m in matches if m.get("role") == role] or matches
            if len(matches) > 1:
                return _fail("More than one account matches that name. Please sign in with your email address.")
            user = matches[0] if matches else None
        # "admin" / "administrator" signs in the Administrator when exactly one exists (with or without a role).
        if not user and role in ("", "admin") and id_lower in ("admin", "administrator", "emerald heights admin"):
            admins = list(once.collection("users").find({"role": "admin"}))
            user = admins[0] if len(admins) == 1 else None
        if not user or user.get("role") not in ("customer", "chef", "delivery", "admin"):
            return _fail("Invalid sign-in details.")

        password_hash = user.get("password_hash") or ""
        if not password_hash or not check_password_hash(password_hash, password):
            return _fail("Invalid sign-in details.")

        if user.get("active") is False:
            return jsonify({"error": "Account is currently disabled by Administrator."}), 403

        registered_flat = (user.get("flat_no") or "").strip().lower()
        if flat_no and registered_flat and flat_no.lower() != registered_flat:
            return _fail("Flat verification failed for this account.")

        for k in rl_keys:
            limiter.reset(k)
        session.clear()
        session.permanent = True
        role = user["role"]  # the account's own role, never the tile that was selected

        chef_profile = None
        if role == "chef":
            chef_profile = once.collection("chefs").find_one({"email": user["email"]})
        avatar_url = _ensure_persistent_user_avatar(once, user)
        uid_val = _ensure_user_id(once, user)

        session_user = {
            "user_id": uid_val,
            "email": user["email"],
            "username": user.get("username") or user["email"].split("@")[0].lower(),
            "name": user["name"],
            "role": user["role"],
            "flat_no": user["flat_no"],
            "block": user.get("block", ""),
            "kitchen_name": user.get("kitchen_name", ""),
            "gender": user.get("gender", ""),
            "profile_pic": avatar_url,
            "profile_picture": avatar_url,
        }
        session["user"] = session_user

        wallet_balance = 2000
        active_subscription = None
        if role in ("customer", "admin"):
            cust = once.collection("customers").find_one({"email": user["email"]})
            if cust:
                wallet_balance = cust.get("wallet_balance", 2000)
                active_subscription = cust.get("active_subscription")

        return jsonify({
            "ok": True,
            "user": session_user,
            "walletBalance": wallet_balance,
            "activeSubscription": active_subscription,
        })

    @app.post("/api/auth/register")
    def auth_register() -> Any:
        payload = request.get_json(silent=True) or {}
        role = (payload.get("role") or "").strip().lower()
        name = _clean_text(payload.get("name"), 80)
        email = (payload.get("email") or "").strip().lower()
        block = _clean_text(payload.get("block") or "Block A", 40)
        flat_no = _clean_text(payload.get("flat_no"), 30)
        kitchen_name = _clean_text(payload.get("kitchen_name"), 80)
        password = payload.get("password") or ""
        confirm_password = payload.get("confirm_password")

        if limiter.blocked(f"register-ip:{_client_ip()}", 10, 3600):
            return jsonify({"error": "Too many sign-ups from this device. Please try again later."}), 429
        if role == "admin":
            return jsonify({"error": "Administrator accounts cannot be created by sign-up. Please contact the existing Administrator."}), 403
        if role not in ("customer", "chef", "delivery"):
            return jsonify({"error": "Invalid role. Choose Customer, Home Chef, or Delivery Partner."}), 400
        if len(name) < 2:
            return jsonify({"error": "Full name must be at least 2 characters."}), 400
        if len(email) > 120 or not EMAIL_RE.match(email):
            return jsonify({"error": "Please enter a valid email address."}), 400
        if not flat_no:
            return jsonify({"error": "Flat / Unit number is required."}), 400
        if len(password) < 6:
            return jsonify({"error": "Password must be at least 6 characters."}), 400
        if len(password) > 128:
            return jsonify({"error": "Password is too long."}), 400
        if confirm_password is not None and password != confirm_password:
            return jsonify({"error": "Passwords do not match."}), 400

        if dbm.collection("users").find_one({"email": email}):
            return jsonify({"error": "An account with this email already exists. Please sign in."}), 409

        now = _utc_now_iso()
        resolved_kitchen = kitchen_name or (f"{name}'s Home Kitchen" if role == "chef" else "")
        if role == "chef":
            for ch in dbm.collection("users").find({"role": "chef"}):
                if str(ch.get("kitchen_name") or "").strip().lower() == resolved_kitchen.lower():
                    return jsonify({"error": "A Home Kitchen with this name already exists. Please choose a different kitchen name."}), 409
        username_val = re.sub(r"[^a-z0-9._-]", "", str(payload.get("username") or email.split("@")[0]).strip().lower())[:40]
        gender_val = _clean_text(payload.get("gender"), 20).lower()
        limiter.hit(f"register-ip:{_client_ip()}", 3600)
        avatar_url = resolve_default_human_avatar(name, email, role, gender_val)
        uid_val = resolve_default_user_id(email, role)
        user_doc = {
            "user_id": uid_val,
            "email": email,
            "username": username_val,
            "name": name,
            "role": role,
            "gender": gender_val,
            "flat_no": flat_no,
            "block": block,
            "kitchen_name": resolved_kitchen,
            "profile_pic": avatar_url,
            "profile_picture": avatar_url,
            "password_hash": generate_password_hash(password),
            "active": True,
            "created_at": now,
        }
        dbm.collection("users").insert_one(user_doc)

        wallet_balance = 2000
        if role in ("customer", "admin"):
            dbm.collection("customers").insert_one({
                "email": email,
                "name": name,
                "gender": gender_val,
                "profile_picture": avatar_url,
                "flat_no": flat_no,
                "block": block,
                "wallet_balance": wallet_balance,
                "active_subscription": None,
                "verified_resident": True,
                "created_at": now,
            })
        elif role == "chef":
            dbm.collection("chefs").insert_one({
                "email": email,
                "username": username_val,
                "name": name,
                "gender": gender_val,
                "kitchen_name": resolved_kitchen,
                "flat_no": f"Flat {flat_no}",
                "block": block,
                "rating": 5.0,
                "verified": True,
                "availability_status": "available",
                "specialty": "Homemade Resident Meals",
                "profile_pic": avatar_url,
                "profile_picture": avatar_url,
                "bio": "Resident home chef serving fresh meals.",
                "created_at": now,
            })
        elif role == "delivery":
            dbm.collection("delivery_partners").insert_one({
                "email": email,
                "name": name,
                "gender": gender_val,
                "profile_picture": avatar_url,
                "flat_no": flat_no,
                "block": block,
                "online": True,
                "current_order_id": "",
                "delivery_stage": 1,
                "kpi": {"new_orders": 0, "picked_up": 0, "in_delivery": 0, "completed": 0},
                "updated_at": now,
            })

        dbm.collection("notifications").insert_one({
            "role": role,
            "recipient_email": email,
            "title": "Welcome to Emerald Heights Kitchen",
            "message": f"Account verified for {block}, {flat_no}.",
            "read": False,
            "created_at": now,
        })

        session_user = {
            "user_id": uid_val,
            "email": email,
            "username": username_val,
            "name": name,
            "role": role,
            "gender": gender_val,
            "flat_no": flat_no,
            "block": block,
            "kitchen_name": resolved_kitchen,
            "profile_pic": avatar_url,
            "profile_picture": avatar_url,
        }
        session.clear()
        session.permanent = True
        session["user"] = session_user

        return jsonify({
            "ok": True,
            "user": session_user,
            "walletBalance": wallet_balance if role in ("customer", "admin") else 0,
            "activeSubscription": None,
        }), 201

    @app.post("/api/auth/logout")
    def auth_logout() -> Any:
        session.clear()
        return jsonify({"ok": True})

    @app.get("/api/auth/me")
    @require_auth
    def auth_me() -> Any:
        return jsonify({"user": session["user"]})

    @app.get("/api/bootstrap")
    def api_bootstrap() -> Any:
        user = session.get("user")
        needed = ["food_items", "promotions", "reviews", "chefs", "delivery_partners", "subscription_plans"]
        if user:
            needed += ["users", "customers", "orders", "conversations", "chat_messages"]
            if user["role"] in ("chef", "admin"):
                needed += ["food_waste_records", "chef_subscriptions"]
        once = RequestReads(dbm).preload(*needed)
        all_dishes = [_normalize_dish_availability(d) for d in _clean_docs(once.collection("food_items").find({}).sort("id", 1))]
        for d in all_dishes:
            mapped = resolve_food_category_mapping(
                d.get("name", ""),
                d.get("food_type", ""),
                d.get("category", ""),
                bool(d.get("is_healthy", False)),
                d.get("healthy_subcategory", ""),
            )
            d.setdefault("food_type", mapped["food_type"])
            if str(d.get("name") or "").strip().lower() in (
                "idly", "dosai", "poori", "chapathi", "pongal",
                "veg meals", "non-veg meals", "lemon rice", "tomato rice", "curd rice",
                "chicken biryani", "mutton biryani", "parotta", "samosa", "veg puffs", "egg puffs",
                "ragi idly", "oats idly", "millet dosa", "wheat dosa", "chickpea salad",
                "sprouts salad", "ragi cookies", "sprouts chaat",
                "abc juice (apple, beetroot, carrot)", "abc juice", "lemon juice", "buttermilk",
            ):
                d["food_type"] = mapped["food_type"]
                d["category"] = mapped["category"]
                d["is_healthy"] = mapped["is_healthy"]
                d["is_drink"] = mapped["is_drink"]
                d["healthy_subcategory"] = mapped["healthy_subcategory"]
            else:
                d["is_drink"] = bool(d.get("is_drink", mapped["is_drink"]))
        if not user or user["role"] == "customer":
            dishes = [d for d in all_dishes if d.get("published", True) is not False]
        elif user["role"] == "chef":
            dishes = [d for d in all_dishes if _dish_belongs_to_chef(user, d)]
            _attach_reserved_qty(once, user, dishes)
        else:
            dishes = all_dishes
        promotions = _sync_dynamic_festival_promotions(once)
        analytics = _clean_doc(once.collection("marketing_analytics").find_one({"metric_key": "dashboard_summary"}))
        all_reviews = _clean_docs(once.collection("reviews").find({}))
        if not user:
            reviews = []
        elif user["role"] == "delivery":
            reviews = [r for r in all_reviews if r.get("delivery_rating") is not None or r.get("delivery_comment")]
        elif user["role"] == "chef":
            reviews = [
                r for r in all_reviews
                if r.get("food_rating") is not None or (r.get("comment") and str(r.get("comment")).strip())
            ]
        else:
            reviews = all_reviews
        if user and user["role"] != "admin":
            reviews = [
                r if r.get("customer_email") == user["email"] else {k: v for k, v in r.items() if k != "customer_email"}
                for r in reviews
            ]
        review_stats = _chef_review_stats(once)
        chefs_list = [_with_real_rating(c, review_stats) for c in _clean_docs(once.collection("chefs").find({}))]
        if not user or user.get("role") != "admin":
            # Everyone gets this list: no phone numbers in it (WhatsApp links come from /api/orders/<id>/whatsapp).
            private = {"phone", "whatsapp_number"}
            chefs_list = [
                c if (user and c.get("email") == user.get("email")) else {k: v for k, v in c.items() if k not in private}
                for c in chefs_list
            ]
        delivery_partner = None
        if user and user.get("role") == "delivery":
            delivery_partner = _clean_doc(once.collection("delivery_partners").find_one({"email": user["email"]}))
        if not delivery_partner:
            delivery_partner = _clean_doc(once.collection("delivery_partners").find_one({}))

        orders: List[Dict[str, Any]] = []
        wallet_balance = 2000
        active_subscription = None
        cart_items: List[Dict[str, Any]] = []
        notifications: List[Dict[str, Any]] = []
        waste_records: List[Dict[str, Any]] = []
        customer_profile: Optional[Dict[str, Any]] = None
        chef_profile: Optional[Dict[str, Any]] = None
        admin_overview: Optional[Dict[str, Any]] = None
        chef_insights: Optional[Dict[str, Any]] = None
        delivery_insights: Optional[Dict[str, Any]] = None
        admin_insights: Optional[Dict[str, Any]] = None
        calendar_report: Optional[Dict[str, Any]] = None
        chat_messages: List[Dict[str, Any]] = []
        conversations: List[Dict[str, Any]] = []
        chef_sub_plans: List[Dict[str, Any]] = _clean_docs(
            once.collection("subscription_plans").find({}).sort("duration_days", 1)
        )
        chef_subscriptions: List[Dict[str, Any]] = []
        chef_current_subscription: Optional[Dict[str, Any]] = None
        chat_customer_peers: Dict[str, Dict[str, str]] = {}

        if user:
            role = user["role"]
            _sync_missing_order_conversations(once)
            persisted_avatar = _ensure_persistent_user_avatar(once, user)
            user["user_id"] = _ensure_user_id(once, user)
            user["profile_pic"] = persisted_avatar
            user["profile_picture"] = persisted_avatar
            session["user"] = user
            chat_messages = _filter_chat_messages_for_user(once, user)
            conversations = _filter_conversations_for_user(once, user)
            if role in ("chef", "delivery", "admin"):
                all_peers = _build_customer_peer_lookup(once)
                rel_emails = {
                    str(o.get("customerEmail") or "").strip().lower()
                    for o in _orders_visible_to(once, user)
                    if o.get("customerEmail")
                }
                for m in chat_messages:
                    ce = str(m.get("customer_email") or "").strip().lower()
                    if ce:
                        rel_emails.add(ce)
                for em in rel_emails:
                    if em in all_peers:
                        chat_customer_peers[em] = all_peers[em]
            if role == "customer":
                orders = _orders_visible_to(once, user)
                cust = once.collection("customers").find_one({"email": user["email"]})
                if cust:
                    wallet_balance = cust.get("wallet_balance", 2000)
                    active_subscription = cust.get("active_subscription")
                    customer_profile = _sanitize_customer_profile(cust)
                else:
                    customer_profile = _sanitize_customer_profile({
                        "name": user.get("name", "Resident"),
                        "profile_picture": persisted_avatar,
                        "wallet_balance": wallet_balance,
                    })
                cart_doc = once.collection("cart").find_one({"user_email": user["email"]})
                if cart_doc:
                    cart_items = cart_doc.get("items", [])
            elif role == "chef":
                kitchen_name = user.get("kitchen_name") or ""
                chef_profile = _with_real_rating(_clean_doc(once.collection("chefs").find_one({"email": user["email"]})), review_stats)
                orders = _orders_visible_to(once, user)
                waste_records = _clean_docs(once.collection("food_waste_records").find({}))
                chef_insights = _compute_chef_insights(once, kitchen_name)
                calendar_report = _compute_calendar_report(once, None, None, kitchen_name)
                raw_subs = list(once.collection("chef_subscriptions").find({"chef_email": user["email"]}))
                chef_subscriptions = sorted(
                    [_enrich_chef_subscription(s, once) for s in raw_subs],
                    key=lambda x: x.get("created_at", ""),
                    reverse=True,
                )
                chef_current_subscription = next(
                    (s for s in chef_subscriptions if s.get("subscription_status") in ("Active", "Expiring Soon")),
                    chef_subscriptions[0] if chef_subscriptions else None,
                )
            elif role == "delivery":
                orders = _orders_visible_to(once, user)
                delivery_insights = _compute_delivery_insights(once, user["email"])
                calendar_report = _compute_delivery_calendar_report(once, None, None, user["email"])
            elif role == "admin":
                orders = _clean_docs(once.collection("orders").find({}))
                cust = once.collection("customers").find_one({"email": user["email"]})
                if cust:
                    wallet_balance = cust.get("wallet_balance", 2000)
                    active_subscription = cust.get("active_subscription")
                    customer_profile = _sanitize_customer_profile(cust)
                cart_doc = once.collection("cart").find_one({"user_email": user["email"]})
                if cart_doc:
                    cart_items = cart_doc.get("items", [])
                waste_records = _clean_docs(once.collection("food_waste_records").find({}))
                chef_insights = _compute_chef_insights(once, "")
                delivery_insights = _compute_delivery_insights(once, "")
                admin_insights = _compute_admin_insights(once)
                calendar_report = _compute_calendar_report(once, None, None, "")
                chef_subscriptions = sorted(
                    [_enrich_chef_subscription(s, once) for s in once.collection("chef_subscriptions").find({})],
                    key=lambda x: x.get("created_at", ""),
                    reverse=True,
                )
                admin_overview = {
                    "users": _clean_docs(once.collection("users").find({}, {"password_hash": 0})),
                    "customers": _clean_docs(once.collection("customers").find({})),
                    "chefs": chefs_list,
                    "deliveryPartners": _clean_docs(once.collection("delivery_partners").find({})),
                    "allPromotions": _clean_docs(once.collection("promotions").find({}).sort("id", 1)),
                    "campaigns": _clean_docs(once.collection("marketing_campaigns").find({})),
                    "payments": _clean_docs(once.collection("payments").find({})),
                    "chefSubscriptions": chef_subscriptions,
                    "chefSubscriptionPlans": chef_sub_plans,
                    "conversations": _filter_conversations_for_user(once, user, admin_monitor=True),
                    "monitorMessages": _filter_chat_messages_for_user(once, user, {}, admin_monitor=True),
                }

            notifications = _user_notifications(once, user)  # newest first, read state per user
        else:
            orders = []

        return jsonify({
            "sessionUser": user,
            "currentMonth": datetime.now(timezone.utc).strftime("%B"),
            "currentMonthNum": datetime.now(timezone.utc).month,
            "dishes": dishes,
            "chefs": chefs_list,
            "promotions": promotions,
            "orders": orders,
            "cart": cart_items,
            "walletBalance": wallet_balance,
            "activeSubscription": active_subscription,
            "customerProfile": customer_profile,
            "chefProfile": chef_profile,
            "reviews": reviews,
            "chatMessages": chat_messages,
            "conversations": conversations,
            "chatCustomerPeers": chat_customer_peers,
            "notifications": notifications,
            "wasteRecords": waste_records,
            "chefInsights": chef_insights,
            "deliveryInsights": delivery_insights,
            "adminOverview": admin_overview,
            "adminInsights": admin_insights,
            "calendarReport": calendar_report,
            "chefSubscriptionPlans": chef_sub_plans,
            "chefSubscriptions": chef_subscriptions,
            "chefCurrentSubscription": chef_current_subscription,
            # Lets the Add Dish form skip the automatic AI photo call (a 503) when no image key is configured.
            "imageGenerationAvailable": _image_provider_configured() if (user or {}).get("role") in ("chef", "admin") else False,
            "deliveryState": {
                "online": delivery_partner.get("online", True) if delivery_partner else True,
                "stage": delivery_partner.get("delivery_stage", 3) if delivery_partner else 3,
                "kpi": delivery_partner.get("kpi", {}) if delivery_partner else {},
                "currentOrderId": _active_delivery_order_id(once, delivery_partner.get("email", "")) if delivery_partner else None,
                "partnerName": delivery_partner.get("name", "Arun Kumar") if delivery_partner else "Arun Kumar",
                "partnerPhone": delivery_partner.get("phone", "+91 98409 11223") if delivery_partner else "+91 98409 11223",
                "partnerEmail": delivery_partner.get("email", "arun.delivery@emeraldheights.in") if delivery_partner else "arun.delivery@emeraldheights.in",
                "partnerAvatar": (
                    delivery_partner.get("profile_picture")
                    or resolve_default_human_avatar(
                        delivery_partner.get("name", "Arun Kumar") if delivery_partner else "Arun Kumar",
                        delivery_partner.get("email", "arun.delivery@emeraldheights.in") if delivery_partner else "arun.delivery@emeraldheights.in",
                        "delivery",
                    )
                ) if delivery_partner else resolve_default_human_avatar("Arun Kumar", "arun.delivery@emeraldheights.in", "delivery"),
                "vehicle": delivery_partner.get("vehicle", "Community E-Cart #2") if delivery_partner else "Community E-Cart #2",
            },
            "analytics": analytics,
        })

    def _chef_is_paused(user: Dict[str, Any]) -> bool:
        if user.get("role") != "chef":
            return False
        chef_doc = dbm.collection("chefs").find_one({"email": user["email"]}) or {}
        return chef_doc.get("approval_status", "approved") in ("pending", "rejected")

    def _unique_dish_id(requested: Any) -> int:
        req = _safe_int(requested, 0, lo=0)
        if req and not dbm.collection("food_items").find_one({"id": req}):
            return req
        while True:
            cand = int(datetime.now(timezone.utc).timestamp() * 1000) + secrets.randbelow(1000)
            if not dbm.collection("food_items").find_one({"id": cand}):
                return cand

    def _change_order_status(user: Dict[str, Any], order_id: str, status: str) -> tuple:
        """Apply a status change with per-role rules. Returns (json_body, http_code)."""
        role = user.get("role")
        if status not in ALL_ORDER_STATUSES:
            return {"error": "Unknown order status."}, 400
        order_doc = dbm.collection("orders").find_one({"id": order_id})
        if not order_doc:
            return {"error": "Order not found"}, 404
        current = order_doc.get("status")
        extra: Dict[str, Any] = {}
        if role == "chef":
            if not _chef_runs_order(dbm, user, order_doc):
                return {"error": "This order belongs to another Home Chef."}, 403
            if status not in CHEF_SETTABLE_STATUSES:
                return {"error": "Home Chefs can only move their orders through the kitchen steps or reject them."}, 403
            if current in CLOSED_STATUSES or current in DISPATCHED_STATUSES:
                return {"error": f"Order is already {current}."}, 409
            if status != "Rejected by Home Chef":
                expected = CHEF_NEXT_STAGE.get(current)
                if status != expected:
                    return {"error": f"Order {order_id} is at '{current}'. The next step is '{expected}'; steps cannot be skipped or undone."}, 400
                if status == "Handed to Delivery Partner":
                    rider = str(order_doc.get("deliveryPartnerEmail") or "").strip()
                    if not rider:
                        return {"error": "No delivery partner has accepted this order yet"}, 409
                    # The hand-over is confirmed by the rider entering the chef's pickup OTP (verify_pickup_otp).
                    return {"error": f"Give the pickup OTP to {order_doc.get('deliveryPartner') or 'the delivery partner'}. The order is handed over when they enter it."}, 409
        elif role == "delivery":
            if not _order_assigned_to(order_doc, user["email"]):
                return {"error": "Accept this delivery before updating it."}, 403
            if status not in DELIVERY_SETTABLE_STATUSES:
                return {"error": "Pickup needs the chef's OTP and delivery needs the customer's OTP."}, 403
            if current in CLOSED_STATUSES:
                return {"error": f"Order is already {current}."}, 409
            if current not in ("Handed to Delivery Partner", "Picked Up"):
                return {"error": "Confirm pickup with the chef's OTP first."}, 409
        elif role != "admin":
            return {"error": "Insufficient permissions to update order status"}, 403
        elif status == "Handed to Delivery Partner":
            extra["pickup_otp_verified"] = True  # the Administrator confirms the hand-over by hand

        now_iso = _utc_now_iso()
        if status in ("Cancelled", "Rejected by Home Chef") and current not in CLOSED_STATUSES:
            _cancel_refund_restock(dbm, order_doc, status)
            dbm.collection("orders").update_one({"id": order_id}, {"$set": _status_stamp(order_doc, status, now_iso)})
            if status == "Rejected by Home Chef":
                _notify_rejection(dbm, order_doc)
        else:
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {"status": status, "updated_at": now_iso, **_status_stamp(order_doc, status, now_iso), **extra}},
            )
            _notify_order_stage(dbm, {**order_doc, "status": status}, status)
        return {"ok": True, "id": order_id, "status": status}, 200

    def _notify_rejection(dbm: DatabaseManager, order_doc: Dict[str, Any], reason: str = "") -> None:
        if not order_doc.get("customerEmail"):
            return
        paid = str(order_doc.get("paymentMethod") or "").upper() != "COD" and str(order_doc.get("paymentStatus") or "").lower().startswith("paid")
        title = f"Your order {order_doc['id']} was rejected" + (" — refund issued" if paid else "")
        _notify(dbm, "customer", order_doc["customerEmail"], title, reason or "The Home Chef could not take this order.", order_doc["id"])

    def _check_pickup_otp(user: Dict[str, Any], order_doc: Dict[str, Any], otp_input: str) -> Optional[tuple]:
        """Return (error, code) if the pickup OTP check fails, else None. Same lockout style as the delivery OTP."""
        order_id = order_doc.get("id")
        if user.get("role") != "delivery" or not _order_assigned_to(order_doc, user["email"]):
            return ("Only the delivery partner assigned to this order can confirm pickup.", 403)
        if order_doc.get("status") not in PICKUP_OTP_STATUSES:
            if order_doc.get("pickup_otp_verified") or order_doc.get("status") in DISPATCHED_STATUSES:
                return ("Pickup is already confirmed for this order.", 409)
            return ("The kitchen has not marked this order ready for pickup yet.", 409)
        expected = str(order_doc.get("pickup_otp") or "")
        if not expected:
            return ("This order has no pickup OTP. Please ask the Administrator.", 400)
        rl_key = f"pickup-otp:{order_id}"
        if limiter.blocked(rl_key, 5, 900):
            return ("Too many wrong pickup OTP attempts for this order. Please wait 15 minutes.", 429)
        if not otp_input or not hmac.compare_digest(otp_input, expected):
            limiter.hit(rl_key, 900)
            return ("Invalid pickup OTP. Please check with the chef.", 400)
        limiter.reset(rl_key)
        return None

    def _confirm_pickup(user: Dict[str, Any], order_doc: Dict[str, Any], eta_input: Any = None) -> Dict[str, Any]:
        """The rider entered the right pickup OTP: the order is handed over and the ETA set."""
        order_id = order_doc["id"]
        now_iso = _utc_now_iso()
        eta_time = _clean_text(eta_input, 20)
        eta_at = ""  # exact ETA (ISO) when the server picks it; a rider-typed "7:30 PM" is read in local time by the page
        if not eta_time:
            eta_dt = datetime.now(timezone.utc) + timedelta(minutes=15)
            eta_time, eta_at = eta_dt.strftime("%I:%M %p").lstrip("0"), eta_dt.isoformat()
        eta_msg = f"Your order is expected to arrive by {eta_time}."
        status = "Handed to Delivery Partner"
        dbm.collection("orders").update_one(
            {"id": order_id},
            {"$set": {
                "status": status,
                "pickup_otp_verified": True,
                "picked_up_at": now_iso,
                "pickup_at": now_iso,
                "estimated_delivery_time": eta_time,
                "eta_at": eta_at,
                "estimated_arrival_msg": eta_msg,
                **_status_stamp(order_doc, status, now_iso),
                "updated_at": now_iso,
            }},
        )
        dbm.collection("delivery_partners").update_one(
            {"email": user["email"]},
            {"$set": {"current_order_id": order_id, "delivery_stage": 3, "updated_at": now_iso}},
            upsert=True,
        )
        _notify_order_stage(dbm, order_doc, status)
        for chef_em in _order_chef_emails(order_doc):
            _notify(dbm, "chef", chef_em, f"Pickup confirmed for {order_id}",
                    f"{order_doc.get('deliveryPartner') or 'The delivery partner'} collected {order_doc.get('itemsSummary', '')}.", order_id)
        updated = _clean_doc(dbm.collection("orders").find_one({"id": order_id}))
        _upsert_order_conversation(dbm, "customer_delivery", updated)
        _upsert_order_conversation(dbm, "delivery_chef", updated)
        return {"ok": True, "order": updated, "estimated_delivery_time": eta_time, "estimated_arrival_msg": eta_msg}

    def _check_delivery_otp(user: Dict[str, Any], order_doc: Dict[str, Any], otp_input: str) -> Optional[tuple]:
        """Return (error, code) if the OTP check fails, else None. Limits wrong guesses per order."""
        order_id = order_doc.get("id")
        if order_doc.get("status") in CLOSED_STATUSES:
            return (f"Order is already {order_doc.get('status')}.", 409)
        if user.get("role") == "delivery" and not _order_assigned_to(order_doc, user["email"]):
            return ("Accept this delivery before completing it.", 403)
        # Orders with a pickup OTP must be collected (chef's code) before they can be delivered (customer's code).
        # Older orders created before pickup OTPs existed have none and are not blocked.
        if order_doc.get("pickup_otp") and not order_doc.get("pickup_otp_verified"):
            return ("Confirm pickup with the chef's OTP first.", 409)
        expected = str(order_doc.get("otp") or "")
        if not expected:
            return ("This order has no delivery OTP. Please ask the Administrator to close it.", 400)
        rl_key = f"otp:{order_id}"
        if limiter.blocked(rl_key, 5, 900):
            return ("Too many wrong OTP attempts for this order. Please wait 15 minutes.", 429)
        if not otp_input or not hmac.compare_digest(otp_input, expected):
            limiter.hit(rl_key, 900)
            return (f"Invalid OTP for {order_id}. Please check with resident.", 400)
        limiter.reset(rl_key)
        return None

    @app.post("/api/sync")
    @require_auth
    def api_sync() -> Any:
        try:
            return _api_sync_impl()
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.warning("Rejected malformed /api/sync request: %s", exc)
            return jsonify({"error": "Invalid request data."}), 400

    def _api_sync_impl() -> Any:
        payload = request.get_json(silent=True) or {}
        action = payload.get("action", "state_sync")
        user = session["user"]
        role = user["role"]

        if action == "publish_dish":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs can publish dishes"}), 403
            if _chef_is_paused(user):
                return jsonify({"error": "Your Home Kitchen is paused by the Administrator. Publishing is disabled."}), 403
            dish = payload.get("dish") or {}
            if not _clean_text(dish.get("name")) or dish.get("price") is None:
                return jsonify({"error": "Dish name and price are required"}), 400
            img_val = str(dish.get("img") or "").strip()
            if not _is_safe_image_url(img_val):
                return jsonify({"error": "Invalid dish image URL."}), 400
            avail_qty = _safe_int(dish.get("availableQty", 10), 10, lo=0, hi=10000)
            max_daily_qty = max(avail_qty, _safe_int(dish.get("maxDailyQty", avail_qty or 15), 15, lo=0, hi=10000))
            accept_preorder = bool(dish.get("acceptPreorder", False))
            mapped = resolve_food_category_mapping(
                _clean_text(dish["name"], 100),
                _clean_text(dish.get("food_type"), 40),
                _clean_text(dish.get("category"), 40),
                bool(dish.get("is_healthy")),
                _clean_text(dish.get("healthy_subcategory"), 40),
            )
            is_healthy = mapped["is_healthy"]
            published_flag = bool(dish.get("published", True))
            new_dish = {
                "id": _unique_dish_id(dish.get("id")),
                "name": _clean_text(dish["name"], 100),
                "description": _clean_text(dish.get("description"), 1000),
                "subtitle": _clean_text(dish.get("subtitle") or dish.get("description") or "Homemade kitchen dish", 200),
                "category": mapped["category"],
                "food_type": mapped["food_type"],
                "is_drink": mapped["is_drink"],
                "diet": _clean_text(dish.get("diet", "Veg"), 20),
                "price": _safe_int(dish["price"], 0, lo=1, hi=100000),
                "chef": user.get("kitchen_name") or dish.get("chef", "Priya's Home Kitchen"),
                "chef_email": user["email"],
                "flat": f"Flat {user.get('flat_no', 'A-204')}",
                "availableQty": avail_qty,
                "maxDailyQty": max_daily_qty,
                "available": avail_qty > 0 or accept_preorder,
                "published": published_flag,
                "is_special": bool(dish.get("is_special", False)),
                "acceptPreorder": accept_preorder,
                "preorderLimit": _safe_int(dish.get("preorderLimit", 20 if accept_preorder else 0), 0, lo=0, hi=1000),
                "prep_time": _clean_text(dish.get("prep_time"), 40),
                "rating": 0.0,  # ratings come only from customer reviews
                "img": img_val,
                "is_healthy": is_healthy,
                "healthy_subcategory": mapped["healthy_subcategory"],
                "ingredients": [_clean_text(x, 60) for x in (dish.get("ingredients") or []) if isinstance(x, (str, int, float))][:40],
                "nutrition": {(_clean_text(k, 40)): _clean_text(v, 40) for k, v in (dish.get("nutrition") or {}).items()} if isinstance(dish.get("nutrition"), dict) else {},
                "protein_grams": _clean_text(dish.get("protein_grams"), 20),
                "health_benefits": [_clean_text(x, 100) for x in (dish.get("health_benefits") or []) if isinstance(x, (str, int, float))][:20],
                "ideal_for": _clean_text(dish.get("ideal_for"), 100),
                "created_at": _utc_now_iso(),
            }
            dbm.collection("food_items").insert_one(new_dish)
            dbm.collection("food_inventory").insert_one({
                "dish_id": new_dish["id"],
                "dish_name": new_dish["name"],
                "chef": new_dish["chef"],
                "batch_qty": max_daily_qty,
                "remaining_qty": new_dish["availableQty"],
                "updated_at": _utc_now_iso(),
            })
            return jsonify({"ok": True, "dish": _clean_doc(new_dish)}), 201

        if action == "update_cart":
            if role != "customer":  # admins (also in resident-site preview), chefs and riders never have a cart
                return jsonify({"error": ADMIN_NO_ORDERING if role == "admin" else "Only customers can update cart"}), 403
            cart_items = [
                {
                    **{k: (_clean_text(v, 200) if isinstance(v, str) else v) for k, v in it.items() if isinstance(k, str) and k != "updated_at"},
                    "qty": _safe_int(it.get("qty"), 1, lo=1, hi=MAX_ITEM_QTY),
                }
                for it in (payload.get("cart") or [])[:100]
                if isinstance(it, dict)
            ]
            # Each line keeps the server time it last changed (the browser cannot set it). The chef's "in carts"
            # count ignores lines older than 15 minutes; an unchanged line keeps its old time.
            now_iso = _utc_now_iso()
            prev_doc = dbm.collection("cart").find_one({"user_email": user["email"]}) or {}
            prev_lines = {str(p.get("id")): p for p in (prev_doc.get("items") or []) if isinstance(p, dict)}
            for it in cart_items:
                prev = prev_lines.get(str(it.get("id")))
                same = prev is not None and _safe_int(prev.get("qty"), 0) == it["qty"] and prev.get("updated_at")
                it["updated_at"] = prev["updated_at"] if same else now_iso
            dbm.collection("cart").update_one(
                {"user_email": user["email"]},
                {"$set": {"items": cart_items, "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            return jsonify({"ok": True})

        if action == "place_order":
            if role != "customer":
                return jsonify({"error": ADMIN_NO_ORDERING if role == "admin" else "Only customers can place orders"}), 403
            body, code = _place_checkout(dbm, user, payload)
            return jsonify(body), code

        if action == "activate_subscription":
            if role != "customer":  # a meal-plan purchase is a checkout
                return jsonify({"error": ADMIN_NO_ORDERING if role == "admin" else "Only customers can subscribe"}), 403
            raw_plan = payload.get("plan")
            plan_id = str((raw_plan or {}).get("id") if isinstance(raw_plan, dict) else raw_plan or "").strip()
            plan = CUSTOMER_SUBSCRIPTION_PLANS.get(plan_id)
            if not plan:
                return jsonify({"error": "Subscription plan is required"}), 400
            price = int(plan["price"])
            with _MONEY_LOCK:
                if _demo_payments_enabled():
                    pay_status = "Demo (no payment taken)"
                else:
                    charged = dbm.collection("customers").update_one(
                        {"email": user["email"], "wallet_balance": {"$gte": price}},
                        {"$inc": {"wallet_balance": -price}},
                    )
                    if charged.matched_count == 0:
                        return jsonify({"error": f"Insufficient Wallet Balance for {plan['name']} (₹{price})."}), 400
                    pay_status = "Paid via Wallet"
                dbm.collection("customers").update_one(
                    {"email": user["email"]},
                    {"$set": {"active_subscription": dict(plan), "updated_at": _utc_now_iso()}},
                    upsert=True,
                )
            dbm.collection("payments").insert_one({
                "user_email": user["email"],
                "type": "customer_subscription",
                "plan_id": plan["id"],
                "amount": price,
                "status": pay_status,
                "created_at": _utc_now_iso(),
            })
            dbm.collection("marketing_analytics").update_one(
                {"metric_key": "dashboard_summary"},
                {"$inc": {"active_subscriptions": 1, "total_gross_revenue": price}},
            )
            cust_after = dbm.collection("customers").find_one({"email": user["email"]}) or {}
            return jsonify({"ok": True, "activeSubscription": dict(plan), "walletBalance": cust_after.get("wallet_balance", 0)})

        if action == "update_order_status":
            order_id = str(payload.get("orderId") or "").strip()
            status = str(payload.get("status") or "").strip()
            if not order_id or not status:
                return jsonify({"error": "orderId and status are required"}), 400
            body, code = _change_order_status(user, order_id, status)
            return jsonify(body), code

        if action == "update_delivery_state":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners can update dispatch state"}), 403
            updates: Dict[str, Any] = {"updated_at": _utc_now_iso()}
            if "online" in payload:
                updates["online"] = bool(payload["online"])
            if "stage" in payload:
                updates["delivery_stage"] = _safe_int(payload["stage"], 1, lo=1, hi=4)
            if isinstance(payload.get("kpi"), dict):
                updates["kpi"] = {
                    k: _safe_int(payload["kpi"].get(k), 0, lo=0, hi=100000)
                    for k in ("new_orders", "picked_up", "in_delivery", "completed")
                }
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": updates},
                upsert=True,
            )
            # Orders are only marked delivered through OTP verification, never from this dashboard state.
            return jsonify({"ok": True})

        if action == "update_dish_stock":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can update stock"}), 403
            dish_doc = _find_food_item(dbm, payload.get("dishId"), str(payload.get("dishName") or ""))
            if not dish_doc:
                return jsonify({"error": "Dish not found"}), 404
            if not _dish_belongs_to_chef(user, dish_doc):
                return jsonify({"error": "You can only manage your own dishes."}), 403
            dish_id = dish_doc["id"]
            qty = _safe_int(payload.get("availableQty", dish_doc.get("availableQty", 0)) or 0, 0, lo=0, hi=10000)
            max_daily = max(qty, _safe_int(payload.get("maxDailyQty", dish_doc.get("maxDailyQty", max(qty, 15))) or 15, 15, lo=0, hi=10000))
            accept_preorder = (
                bool(payload["acceptPreorder"])
                if "acceptPreorder" in payload
                else bool(dish_doc.get("acceptPreorder", False))
            )
            if "available" in payload:
                is_available = bool(_parse_bool_flag(payload["available"]))
                if is_available and qty <= 0 and not accept_preorder:
                    qty = max(10, int(dish_doc.get("maxDailyQty") or 10))
                elif not is_available:
                    accept_preorder = False
            else:
                is_available = qty > 0 or accept_preorder
            update_fields: Dict[str, Any] = {
                "availableQty": qty,
                "maxDailyQty": max_daily,
                "acceptPreorder": accept_preorder,
                "available": is_available,
                "updated_at": _utc_now_iso(),
            }
            if "is_special" in payload:
                update_fields["is_special"] = bool(payload["is_special"])
            if "published" in payload:
                update_fields["published"] = bool(payload["published"])
            if payload.get("price") is not None:
                update_fields["price"] = _safe_int(payload["price"], dish_doc.get("price", 1), lo=1, hi=100000)
            dbm.collection("food_items").update_one({"id": dish_id}, {"$set": update_fields})
            dbm.collection("food_inventory").update_one(
                {"dish_id": dish_id},
                {"$set": {"batch_qty": max_daily, "remaining_qty": qty, "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            updated_dish = _clean_doc(_normalize_dish_availability(dbm.collection("food_items").find_one({"id": dish_id}) or dish_doc))
            return jsonify({
                "ok": True,
                "dishId": dish_id,
                "dish": updated_dish,
                "price": update_fields.get("price", dish_doc.get("price")),
                "availableQty": qty,
                "maxDailyQty": max_daily,
                "available": is_available,
                "published": update_fields.get("published", dish_doc.get("published", True)),
                "acceptPreorder": accept_preorder,
            })

        if action == "chef_order_decision":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can approve or reject orders"}), 403
            order_id = (payload.get("orderId") or "").strip()
            decision = (payload.get("decision") or "").strip().lower()
            reason = (payload.get("reason") or "").strip()
            if decision not in ("approve", "reject") or not order_id:
                return jsonify({"error": "orderId and decision (approve/reject) are required"}), 400
            reason = _clean_text(reason, 300)
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            if not _chef_runs_order(dbm, user, order_doc):
                return jsonify({"error": "This order belongs to another Home Chef."}), 403
            if order_doc.get("status") in CLOSED_STATUSES or order_doc.get("status") in DISPATCHED_STATUSES:
                return jsonify({"error": f"Order is already {order_doc.get('status')}."}), 409
            if decision == "approve" and order_doc.get("status") != "Order Placed":
                return jsonify({"error": f"Order {order_id} is already at '{order_doc.get('status')}'."}), 400
            new_status = "Order Accepted by Home Chef" if decision == "approve" else "Rejected by Home Chef"
            now_iso = _utc_now_iso()
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {"chef_decision": decision, "decision_reason": reason, "updated_at": now_iso,
                          **_status_stamp(order_doc, new_status, now_iso)}},
            )
            if decision == "reject":
                _cancel_refund_restock(dbm, order_doc, new_status, reason)
                _notify_rejection(dbm, order_doc, reason)
            else:
                dbm.collection("orders").update_one({"id": order_id}, {"$set": {"status": new_status}})
                _notify_order_stage(dbm, order_doc, new_status)
            return jsonify({"ok": True, "orderId": order_id, "status": new_status, "decision": decision})

        if action == "delivery_accept_order":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can accept deliveries"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            if order_doc.get("status") in CLOSED_STATUSES or order_doc.get("status") in DISPATCHED_STATUSES:
                return jsonify({"error": f"Order is already {order_doc.get('status')}."}), 409
            if order_doc.get("status") not in DELIVERY_CLAIMABLE_STATUSES:
                return jsonify({"error": "This order can be accepted once the Home Chef starts packing it."}), 409
            current_partner = str(order_doc.get("deliveryPartnerEmail") or "").strip().lower()
            if role == "delivery" and current_partner and current_partner != user["email"].lower():
                return jsonify({"error": "This delivery is already assigned to another Delivery Partner."}), 409
            if role == "delivery" and current_partner == user["email"].lower():
                return jsonify({"error": "You have already accepted this delivery."}), 409
            partner_doc = dbm.collection("delivery_partners").find_one({"email": user["email"]}) or {}
            partner_name = partner_doc.get("name") or user.get("name", "Delivery Partner")
            partner_phone = partner_doc.get("phone") or _clean_text(payload.get("partnerPhone"), 20) or ""
            if role == "admin":
                del_charge = _safe_int(payload.get("deliveryCharge", order_doc.get("delivery_charge", DEFAULT_DELIVERY_CHARGE)), DEFAULT_DELIVERY_CHARGE, lo=0, hi=10000)
                comm_pct = _safe_int(payload.get("commissionPct", order_doc.get("delivery_commission_pct", DEFAULT_DELIVERY_COMMISSION_PCT)), DEFAULT_DELIVERY_COMMISSION_PCT, lo=0, hi=100)
            else:
                del_charge = _safe_int(order_doc.get("delivery_charge", DEFAULT_DELIVERY_CHARGE), DEFAULT_DELIVERY_CHARGE, lo=0)
                comm_pct = _safe_int(order_doc.get("delivery_commission_pct", DEFAULT_DELIVERY_COMMISSION_PCT), DEFAULT_DELIVERY_COMMISSION_PCT, lo=0, hi=100)
            del_comm = round(del_charge * comm_pct / 100)
            if role == "delivery":  # the share set at checkout, so linked orders still add up to one fee
                del_comm = _safe_int(order_doc.get("delivery_commission"), del_comm, lo=0)
            # Claim the order atomically so two partners cannot both accept it.
            claim_filter: Dict[str, Any] = {"id": order_id}
            if role == "delivery":
                claim_filter["deliveryPartnerEmail"] = order_doc.get("deliveryPartnerEmail") if current_partner else {"$in": ["", None]}
            # The kitchen status is kept (Packing / Ready): the rider is assigned, the food is not handed over yet.
            updates = {
                "delivery_partner_id": _ensure_user_id(dbm, user),
                "deliveryPartner": partner_name,
                "deliveryPartnerEmail": user["email"],
                "deliveryPartnerPhone": partner_phone,
                "delivery_charge": del_charge,
                "delivery_commission_pct": comm_pct,
                "delivery_commission": del_comm,
                "updated_at": _utc_now_iso(),
            }
            claimed = dbm.collection("orders").update_one(claim_filter, {"$set": updates})
            if claimed.matched_count == 0:
                return jsonify({"error": "This delivery was just accepted by another Delivery Partner."}), 409
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": {"current_order_id": order_id, "delivery_stage": 2, "updated_at": _utc_now_iso()}},
                upsert=True,
            )
            if order_doc.get("customerEmail"):
                _notify(dbm, "customer", order_doc["customerEmail"], f"Delivery Partner Assigned ({order_id})",
                        f"{partner_name} will collect your order when it is ready.", order_id)
            for chef_em in _order_chef_emails(order_doc):
                _notify(dbm, "chef", chef_em, f"{_first_name(partner_name, 'A delivery partner')} accepted delivery of {order_id}",
                        f"{partner_name} will collect it. Give them the pickup OTP at hand-over.", order_id)
            updated = _clean_doc(dbm.collection("orders").find_one({"id": order_id}))
            _upsert_order_conversation(dbm, "customer_delivery", updated)
            _upsert_order_conversation(dbm, "delivery_chef", updated)
            return jsonify({"ok": True, "order": updated})

        if action == "delivery_update_charges":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can update delivery charges"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            if role == "delivery" and not _order_assigned_to(order_doc, user["email"]):
                return jsonify({"error": "You can only set charges for deliveries assigned to you."}), 403
            if role == "delivery" and order_doc.get("status") in DELIVERED_STATUSES:
                return jsonify({"error": "Charges cannot be changed after delivery."}), 409
            max_charge = 10000 if role == "admin" else MAX_PARTNER_DELIVERY_CHARGE
            del_charge = _safe_int(payload.get("deliveryCharge", order_doc.get("delivery_charge", DEFAULT_DELIVERY_CHARGE)), DEFAULT_DELIVERY_CHARGE, lo=0, hi=max_charge)
            comm_pct = _safe_int(payload.get("commissionPct", order_doc.get("delivery_commission_pct", DEFAULT_DELIVERY_COMMISSION_PCT)), DEFAULT_DELIVERY_COMMISSION_PCT, lo=0, hi=100)
            if role == "admin" and payload.get("deliveryCommission") is not None:
                del_comm = _safe_int(payload["deliveryCommission"], 0, lo=0, hi=del_charge)
            else:
                del_comm = round(del_charge * comm_pct / 100)
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {
                    "delivery_charge": del_charge,
                    "delivery_commission_pct": comm_pct,
                    "delivery_commission": del_comm,
                    "updated_at": _utc_now_iso(),
                }},
            )
            return jsonify({
                "ok": True,
                "orderId": order_id,
                "delivery_charge": del_charge,
                "delivery_commission_pct": comm_pct,
                "delivery_commission": del_comm,
            })

        if action == "delivery_pickup_order":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can update pickup status"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            if order_doc.get("status") in CLOSED_STATUSES:
                return jsonify({"error": f"Order is already {order_doc.get('status')}."}), 409
            if order_doc.get("status") not in DELIVERY_CLAIMABLE_STATUSES | DISPATCHED_STATUSES:
                return jsonify({"error": "This order is not ready for a delivery partner yet."}), 409
            if role == "delivery" and not _order_assigned_to(order_doc, user["email"]):
                return jsonify({"error": "Accept this delivery before updating it."}), 403
            # Picking up needs the chef's pickup OTP (same check as verify_pickup_otp). Without a code this
            # action only updates the ETA; it never moves the order to picked up.
            pickup_code = str(payload.get("pickupOtp") or payload.get("otp") or "").strip()
            if pickup_code:
                err = _check_pickup_otp(user, order_doc, pickup_code)
                if err:
                    return jsonify({"error": err[0]}), err[1]
                return jsonify(_confirm_pickup(user, order_doc, payload.get("etaTime")))
            eta_time = _clean_text(payload.get("etaTime"), 20)
            eta_at = ""
            if not eta_time:
                eta_dt = datetime.now(timezone.utc) + timedelta(minutes=15)
                eta_time, eta_at = eta_dt.strftime("%I:%M %p").lstrip("0"), eta_dt.isoformat()
            eta_msg = f"Your order is expected to arrive by {eta_time}."
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {"estimated_delivery_time": eta_time, "eta_at": eta_at, "estimated_arrival_msg": eta_msg, "updated_at": _utc_now_iso()}},
            )
            updated = _clean_doc(dbm.collection("orders").find_one({"id": order_id}))
            return jsonify({"ok": True, "order": updated, "estimated_delivery_time": eta_time, "estimated_arrival_msg": eta_msg})

        if action == "verify_pickup_otp":
            order_id = str(payload.get("orderId") or "").strip()
            otp_input = str(payload.get("otp") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            if order_doc.get("status") in CLOSED_STATUSES:
                return jsonify({"error": f"Order is already {order_doc.get('status')}."}), 409
            err = _check_pickup_otp(user, order_doc, otp_input)
            if err:
                return jsonify({"error": err[0]}), err[1]
            return jsonify(_confirm_pickup(user, order_doc, payload.get("etaTime")))

        if action == "delivery_mark_delivered":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can complete delivery"}), 403
            order_id = (payload.get("orderId") or "").strip()
            otp_input = str(payload.get("otp") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            otp_err = _check_delivery_otp(user, order_doc, otp_input)
            if otp_err:
                return jsonify({"error": otp_err[0]}), otp_err[1]
            now_iso = _utc_now_iso()
            partner_doc = dbm.collection("delivery_partners").find_one({"email": user["email"]}) or {}
            partner_name = order_doc.get("deliveryPartner") or partner_doc.get("name") or user.get("name", "Arun Kumar")
            del_charge = int(order_doc.get("delivery_charge", 25))
            del_comm_pct = int(order_doc.get("delivery_commission_pct", 80))
            del_comm = int(order_doc.get("delivery_commission", round(del_charge * del_comm_pct / 100)))
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {
                    "status": "Delivered",
                    "deliveryPartner": partner_name,
                    "deliveryPartnerEmail": order_doc.get("deliveryPartnerEmail") or user["email"],
                    "delivery_charge": del_charge,
                    "delivery_commission_pct": del_comm_pct,
                    "delivery_commission": del_comm,
                    "otp_verified": True,
                    "delivered_at": now_iso,
                    "estimated_arrival_msg": f"Delivered safely by {partner_name}.",
                    **_status_stamp(order_doc, "Order Delivered", now_iso),
                    "updated_at": now_iso,
                }},
            )
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": {"delivery_stage": 4, "updated_at": now_iso}},
                upsert=True,
            )
            _notify_order_stage(dbm, order_doc, "Delivered")
            updated = _clean_doc(dbm.collection("orders").find_one({"id": order_id}))
            return jsonify({"ok": True, "order": updated, "delivery_commission": del_comm})

        if action == "send_chat_message":
            raw_channel = (payload.get("channel") or "customer_delivery").strip().lower()
            channel = "customer_support" if raw_channel == "customer_admin" else raw_channel
            order_id = _clean_text(payload.get("orderId") or ("SUPPORT" if channel == "customer_support" else "GENERAL"), 40)
            message = _clean_text(payload.get("message"), 1000)
            if channel not in ("customer_chef", "customer_delivery", "delivery_chef", "customer_support"):
                return jsonify({"error": "Invalid chat channel."}), 400
            order_doc = dbm.collection("orders").find_one({"id": order_id}) if order_id and order_id not in ("SUPPORT", "GENERAL") else None
            sender_email_low = user["email"].strip().lower()
            sender_uid = _ensure_user_id(dbm, user)

            if role == "chef":
                if channel == "delivery_chef":
                    if not order_doc or not str(order_doc.get("deliveryPartnerEmail") or "").strip():
                        return jsonify({"error": "Home Chefs can only message an Assigned Delivery Partner for a specific order."}), 403
                elif channel != "customer_chef":
                    return jsonify({"error": "Home Chefs can only message Customers or Assigned Delivery Partners."}), 403
            elif role == "customer" and channel not in ("customer_chef", "customer_delivery", "customer_support"):
                return jsonify({"error": "Customers can only message Home Chef, Assigned Delivery Partner, or Support."}), 403
            elif role == "delivery" and channel not in ("customer_delivery", "delivery_chef"):
                return jsonify({"error": "Delivery Partners can only message Customers or Home Chefs for assigned orders."}), 403
            if not message:
                return jsonify({"error": "Message text is required."}), 400

            # Enforce strict per-order participant authorization using authenticated user_id/email
            if order_doc:
                ord_cust_em = str(order_doc.get("customerEmail") or "").strip().lower()
                ord_chef_em = str(order_doc.get("chef_email") or "").strip().lower()
                ord_chef_nm = str(order_doc.get("chefName") or "").strip().lower()
                ord_del_em = str(order_doc.get("deliveryPartnerEmail") or "").strip().lower()
                if role == "customer" and ord_cust_em and ord_cust_em != sender_email_low:
                    return jsonify({"error": "Unauthorized: you can only access chat for your own orders."}), 403
                if role == "chef":
                    chef_k = str(user.get("kitchen_name") or "").strip().lower()
                    if ord_chef_em and ord_chef_em != sender_email_low:
                        return jsonify({"error": "Unauthorized: order belongs to another Home Chef."}), 403
                    if not ord_chef_em and ord_chef_nm and chef_k and ord_chef_nm != chef_k:
                        return jsonify({"error": "Unauthorized: order belongs to another Home Chef."}), 403
                if role == "delivery":
                    if ord_del_em and ord_del_em != sender_email_low:
                        return jsonify({"error": "Unauthorized: order is assigned to another Delivery Partner."}), 403
                    if channel == "customer_delivery" and not ord_del_em:
                        return jsonify({"error": "Accept delivery assignment before chatting directly with customer."}), 403
            elif role in ("chef", "delivery"):
                # Without an order, chefs / partners may only reply in a thread the customer started with them.
                target_cust = str(payload.get("customerEmail") or payload.get("recipientEmail") or "").strip().lower()
                mine_key = "chef_email" if role == "chef" else "delivery_partner_email"
                prior = dbm.collection("chat_messages").find_one({
                    "customer_email": target_cust,
                    mine_key: sender_email_low,
                    "sender_role": "customer",
                }) if target_cust else None
                if not prior:
                    return jsonify({"error": "You can only message customers about their orders."}), 403

            customer_email = (
                sender_email_low
                if role == "customer"
                else (
                    payload.get("customerEmail")
                    or (order_doc.get("customerEmail") if order_doc else "")
                    or payload.get("recipientEmail")
                    or ""
                ).strip().lower()
            )
            cust_rec = _resolve_user_record(dbm, customer_email, "customer") if customer_email else {"user_id": "", "email": "", "name": "Customer", "avatar": ""}
            chef_email_val = ""
            chef_name_val = ""
            chef_uid_val = ""
            chef_avatar_val = ""
            if channel in ("customer_chef", "delivery_chef"):
                if role == "chef":
                    chef_info = _resolve_chef_for_chat(
                        dbm,
                        sender_email_low,
                        user.get("kitchen_name") or user.get("name", ""),
                        order_doc,
                    )
                else:
                    # A message about an order goes to a kitchen of that order, whatever the browser sent.
                    order_chefs = {
                        str(x or "").strip().lower()
                        for x in [(order_doc or {}).get("chef_email"), *[it.get("chef_email") for it in ((order_doc or {}).get("items") or []) if isinstance(it, dict)]]
                    } - {""}
                    if order_chefs and str(payload.get("chefEmail") or "").strip().lower() not in order_chefs:
                        payload = {**payload, "chefEmail": "", "chefName": ""}
                    chef_info = _resolve_chef_for_chat(
                        dbm,
                        str(payload.get("chefEmail") or (order_doc.get("chef_email") if order_doc else "") or "").strip().lower(),
                        str(payload.get("chefName") or (order_doc.get("chefName") if order_doc else "") or "").strip(),
                        order_doc,
                    )
                chef_rec = _resolve_user_record(dbm, chef_info["email"], "chef")
                chef_email_val = chef_rec["email"]
                chef_name_val = chef_rec["kitchen_name"] or chef_info["name"]
                chef_uid_val = chef_rec["user_id"]
                chef_avatar_val = chef_rec["avatar"]

            del_email_val = ""
            del_uid_val = ""
            del_name_val = ""
            del_avatar_val = ""
            if channel in ("customer_delivery", "delivery_chef"):
                del_email_val = (
                    sender_email_low if role == "delivery"
                    else str((order_doc or {}).get("deliveryPartnerEmail") or payload.get("deliveryPartnerEmail") or "").strip().lower()
                )
                if del_email_val:
                    del_rec = _resolve_user_record(dbm, del_email_val, "delivery")
                    del_uid_val = del_rec["user_id"]
                    del_name_val = del_rec["name"]
                    del_avatar_val = del_rec["avatar"]

            if channel == "customer_delivery" and role == "customer" and not del_email_val:
                return jsonify({"error": "No delivery partner has accepted your order yet. You can message the Home Chef or Admin Support."}), 409

            # Determine explicit receiver metadata
            if channel == "customer_chef":
                if role == "customer":
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = chef_uid_val, chef_email_val, chef_name_val, chef_avatar_val, "chef"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = cust_rec["user_id"], cust_rec["email"], cust_rec["name"], cust_rec["avatar"], "customer"
            elif channel == "customer_delivery":
                if role == "customer":
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = del_uid_val, del_email_val, (del_name_val or "Delivery Partner"), del_avatar_val, "delivery"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = cust_rec["user_id"], cust_rec["email"], cust_rec["name"], cust_rec["avatar"], "customer"
            elif channel == "delivery_chef":
                if role == "delivery":
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = chef_uid_val, chef_email_val, chef_name_val, chef_avatar_val, "chef"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = del_uid_val, del_email_val, (del_name_val or "Delivery Partner"), del_avatar_val, "delivery"
            else:
                if role == "customer":
                    adm_doc = dbm.collection("users").find_one({"role": "admin"}) or {"email": "admin@emeraldheights.in", "name": "Emerald Heights Admin", "role": "admin"}
                    adm_rec = _resolve_user_record(dbm, adm_doc.get("email", "admin@emeraldheights.in"), "admin")
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = adm_rec["user_id"], adm_rec["email"], adm_rec["name"], adm_rec["avatar"], "admin"
                else:
                    receiver_id, receiver_email, receiver_name, receiver_avatar, receiver_role = cust_rec["user_id"], cust_rec["email"], cust_rec["name"], cust_rec["avatar"], "customer"

            conv_doc = _upsert_order_conversation(
                dbm,
                channel,
                order_doc or {"id": order_id, "customerEmail": customer_email, "chef_email": chef_email_val, "chefName": chef_name_val, "deliveryPartnerEmail": del_email_val, "itemsSummary": "Order Conversation" if order_id != "GENERAL" else "General Kitchen Inquiry"},
                last_message=message,
                extra_cust_email=customer_email,
                extra_chef_email=chef_email_val,
                extra_chef_name=chef_name_val,
            )
            sender_avatar = _ensure_persistent_user_avatar(dbm, user)
            now_iso, msg_date_str, msg_time_str = _format_msg_date_time()
            sender_display_name = user.get("kitchen_name") if role == "chef" and user.get("kitchen_name") else user.get("name", "Resident")
            chat_doc = {
                "conversation_id": conv_doc["conversation_id"],
                "order_id": order_id,
                "channel": channel,
                "food_summary": conv_doc.get("food_summary", ""),
                "customer_id": cust_rec["user_id"] if channel != "delivery_chef" else "",
                "customer_email": customer_email if channel != "delivery_chef" else "",
                "chef_id": chef_uid_val,
                "chef_email": chef_email_val,
                "chef_name": chef_name_val,
                "delivery_partner_id": del_uid_val,
                "delivery_partner_email": del_email_val,
                "sender_id": sender_uid,
                "sender_role": role,
                "sender_name": sender_display_name,
                "sender_email": sender_email_low,
                "sender_avatar": sender_avatar,
                "receiver_id": receiver_id,
                "receiver_role": receiver_role,
                "receiver_name": receiver_name,
                "receiver_email": receiver_email,
                "receiver_avatar": receiver_avatar,
                "recipient_email": receiver_email,
                "message": message,
                "message_date": msg_date_str,
                "message_time": msg_time_str,
                "cleared_by": [],
                "created_at": now_iso,
            }
            dbm.collection("chat_messages").insert_one(chat_doc)
            if channel == "customer_support":
                target_role = "admin" if role == "customer" else "customer"
                notif_title = f"Support Chat ({chat_doc['sender_name']})" if target_role == "admin" else "Reply from Admin Support"
                notif_recipient = "" if target_role == "admin" else receiver_email
            elif channel == "delivery_chef":
                target_role = "chef" if role == "delivery" else "delivery"
                notif_title = f"Dispatch Coordination ({order_id})"
                notif_recipient = receiver_email
            else:
                target_role = (
                    "chef" if (role == "customer" and channel == "customer_chef")
                    else "delivery" if (role == "customer" and channel == "customer_delivery")
                    else "customer"
                )
                notif_title = f"New Chat ({order_id})"
                notif_recipient = receiver_email or customer_email
            dbm.collection("notifications").insert_one({
                "role": target_role,
                "recipient_email": notif_recipient,
                "title": notif_title,
                "message": f"{chat_doc['sender_name']}: {message[:90]}",
                "read": False,
                "created_at": now_iso,
            })
            return jsonify({"ok": True, "chatMessage": _clean_doc(chat_doc), "conversation": conv_doc}), 201

        if action == "update_chef_availability":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can update chef availability"}), 403
            status_val = (payload.get("status") or "available").strip().lower()
            if status_val not in ("available", "busy", "unavailable"):
                return jsonify({"error": "Status must be available, busy, or unavailable"}), 400
            target_email = (payload.get("email") or user["email"]).strip().lower() if role == "admin" else user["email"].lower()
            dbm.collection("chefs").update_one(
                {"email": target_email},
                {"$set": {"availability_status": status_val, "updated_at": _utc_now_iso()}},
            )
            return jsonify({"ok": True, "email": target_email, "availability_status": status_val})

        if action == "delete_dish":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can remove dishes"}), 403
            dish_doc = _find_food_item(dbm, payload.get("dishId"))
            if not dish_doc:
                return jsonify({"error": "Dish not found"}), 404
            if not _dish_belongs_to_chef(user, dish_doc):
                return jsonify({"error": "You can only remove your own dishes."}), 403
            dish_id = dish_doc["id"]
            dbm.collection("food_items").delete_one({"id": dish_id})
            dbm.collection("food_inventory").delete_one({"dish_id": dish_id})
            return jsonify({"ok": True, "dishId": dish_id})

        if action == "log_waste":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can log batch waste"}), 403
            prepared = _safe_int(payload.get("preparedQty", 0), 0, lo=0, hi=100000)
            sold = _safe_int(payload.get("soldQty", 0), 0, lo=0, hi=100000)
            leftover = max(0, prepared - sold)
            record = {
                "dish_id": payload.get("dishId"),
                "dish_name": _clean_text(payload.get("dishName") or "Homemade Batch", 100),
                "chef_name": user.get("kitchen_name") or _clean_text(payload.get("chefName"), 80) or "Home Kitchen",
                "prepared_qty": prepared,
                "sold_qty": sold,
                "leftover_qty": leftover,
                "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "created_at": _utc_now_iso(),
            }
            dbm.collection("food_waste_records").insert_one(record)
            return jsonify({"ok": True, "record": _clean_doc(record)}), 201

        if action == "submit_review":
            if role not in ("customer", "admin"):
                return jsonify({"error": "Only customers or admin can submit reviews"}), 403
            order_id = (payload.get("orderId") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id}) if order_id else None
            if order_id and not order_doc:
                return jsonify({"error": "Order not found"}), 404
            if order_doc and role == "customer" and order_doc.get("customerEmail") != user["email"]:
                return jsonify({"error": "You can only review your own orders."}), 403
            comment = _clean_text(payload.get("comment"), 1000)
            delivery_comment = _clean_text(payload.get("deliveryComment"), 1000)
            has_food_rating = payload.get("rating") is not None or payload.get("foodQualityRating") is not None
            delivery_rating_raw = payload.get("deliveryRating")
            if not comment and not delivery_comment and payload.get("rating") is None and delivery_rating_raw is None:
                return jsonify({"error": "Review feedback or rating is required"}), 400
            rating = min(5.0, max(1.0, float(payload.get("rating", 5)))) if (comment or has_food_rating) else None
            delivery_rating = (
                min(5.0, max(1.0, float(delivery_rating_raw)))
                if delivery_rating_raw is not None
                else None
            )
            food_quality_rating = (
                min(5.0, max(1.0, float(payload.get("foodQualityRating"))))
                if payload.get("foodQualityRating") is not None
                else rating
            )
            taste_rating = (
                min(5.0, max(1.0, float(payload.get("tasteRating"))))
                if payload.get("tasteRating") is not None
                else rating
            )
            packaging_rating = (
                min(5.0, max(1.0, float(payload.get("packagingRating"))))
                if payload.get("packagingRating") is not None
                else rating
            )
            del_behaviour_rating = (
                min(5.0, max(1.0, float(payload.get("deliveryBehaviourRating"))))
                if payload.get("deliveryBehaviourRating") is not None
                else delivery_rating
            )
            del_pkg_rating = (
                min(5.0, max(1.0, float(payload.get("deliveryPackagingRating"))))
                if payload.get("deliveryPackagingRating") is not None
                else delivery_rating
            )
            review_doc = {
                "order_id": order_id,
                "dish_id": payload.get("dishId"),
                "dish_name": _clean_text((order_doc.get("itemsSummary") if order_doc else "") or payload.get("dishName") or "", 200),
                "chef_name": _clean_text((order_doc.get("chefName") if order_doc else "") or payload.get("chefName") or "", 80),
                "customer_name": user.get("name", "Resident"),
                "customer_email": user.get("email", ""),
                "rating": rating if rating is not None else (delivery_rating or 5.0),
                "food_rating": rating,
                "food_quality_rating": food_quality_rating,
                "taste_rating": taste_rating,
                "packaging_rating": packaging_rating,
                "comment": comment,
                "delivery_rating": delivery_rating,
                "delivery_behaviour_rating": del_behaviour_rating,
                "delivery_packaging_rating": del_pkg_rating,
                "delivery_comment": delivery_comment,
                "delivery_partner_name": (order_doc.get("deliveryPartner") if order_doc else None) or "",
                "delivery_partner_email": (order_doc.get("deliveryPartnerEmail") if order_doc else None) or "",
                "feedback_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "created_at": _utc_now_iso(),
            }
            dbm.collection("reviews").insert_one(review_doc)
            if order_id:
                ord_updates: Dict[str, Any] = {}
                if rating is not None or comment:
                    ord_updates["reviewed"] = True
                    ord_updates["customerRating"] = rating
                if delivery_rating is not None or delivery_comment:
                    ord_updates["delivery_reviewed"] = True
                    ord_updates["delivery_rating"] = delivery_rating
                if ord_updates:
                    dbm.collection("orders").update_one({"id": order_id}, {"$set": ord_updates})
            return jsonify({"ok": True, "review": _clean_doc(review_doc)}), 201

        if action == "reply_review":
            if role not in ("chef", "admin"):
                return jsonify({"error": "Only Home Chefs or Admin can reply to reviews"}), 403
            reply_text = _clean_text(payload.get("reply"), 1000)
            order_id = (payload.get("orderId") or "").strip()
            if not reply_text:
                return jsonify({"error": "Reply text is required"}), 400
            filt: Dict[str, Any] = {"order_id": order_id} if order_id else {"customer_name": payload.get("customerName", "")}
            if role == "chef":
                target_review = dbm.collection("reviews").find_one(filt)
                if not target_review:
                    return jsonify({"error": "Review not found"}), 404
                rev_order = dbm.collection("orders").find_one({"id": target_review.get("order_id")}) if target_review.get("order_id") else None
                kname = str(user.get("kitchen_name") or "").strip().lower()
                owns = (rev_order and _order_belongs_to_chef(dbm, user, rev_order)) or (
                    not rev_order and kname and str(target_review.get("chef_name") or "").strip().lower() == kname
                )
                if not owns:
                    return jsonify({"error": "You can only reply to reviews of your own kitchen."}), 403
            res = dbm.collection("reviews").update_one(
                filt,
                {"$set": {"chef_reply": reply_text, "replied_at": _utc_now_iso()}},
            )
            if res.matched_count == 0:
                return jsonify({"error": "Review not found"}), 404
            return jsonify({"ok": True, "orderId": order_id, "chef_reply": reply_text})

        if action == "verify_delivery_otp":
            if role not in ("delivery", "admin"):
                return jsonify({"error": "Only Delivery Partners or Admin can verify OTP"}), 403
            order_id = (payload.get("orderId") or "").strip()
            otp_input = str(payload.get("otp") or "").strip()
            order_doc = dbm.collection("orders").find_one({"id": order_id})
            if not order_doc:
                return jsonify({"error": "Order not found"}), 404
            otp_err = _check_delivery_otp(user, order_doc, otp_input)
            if otp_err:
                return jsonify({"error": otp_err[0]}), otp_err[1]
            now_iso = _utc_now_iso()
            dbm.collection("orders").update_one(
                {"id": order_id},
                {"$set": {"status": "Order Delivered", "otp_verified": True, "delivered_at": now_iso, "updated_at": now_iso,
                          **_status_stamp(order_doc, "Order Delivered", now_iso)}},
            )
            dbm.collection("delivery_partners").update_one(
                {"email": user["email"]},
                {"$set": {"delivery_stage": 4, "updated_at": now_iso}},
            )
            _notify_order_stage(dbm, order_doc, "Order Delivered")
            return jsonify({"ok": True, "orderId": order_id, "status": "Order Delivered"})

        if action == "mark_notifications_read":
            changed = _mark_notifications_read(dbm, user)
            return jsonify({"ok": True, "marked": changed, "unread": 0})

        if action == "state_sync":
            return jsonify({"ok": True, "action": action})
        return jsonify({"error": f"Unknown action: {_clean_text(action, 40)}"}), 400

    @app.get("/api/dishes")
    def list_dishes() -> Any:
        user = session.get("user")
        all_dishes = [_normalize_dish_availability(d) for d in _clean_docs(dbm.collection("food_items").find({}).sort("id", 1))]
        if not user or user["role"] == "customer":
            all_dishes = [d for d in all_dishes if d.get("published", True) is not False]
        elif user["role"] == "chef":
            all_dishes = [d for d in all_dishes if _dish_belongs_to_chef(user, d)]
            _attach_reserved_qty(dbm, user, all_dishes)
        return jsonify({"dishes": all_dishes})

    @app.get("/api/chef/stock")
    @require_roles("chef")
    def chef_stock() -> Any:
        """Small poll for the chef dashboard: real stock and plates in customers' carts, own dishes only."""
        user = session["user"]
        own = [
            _normalize_dish_availability(d) for d in _clean_docs(dbm.collection("food_items").find({}).sort("id", 1))
            if _is_own_dish(d, user)
        ]
        _attach_reserved_qty(dbm, user, own)
        return jsonify({"stock": [
            {"id": d.get("id"), "availableQty": d.get("availableQty", 0), "available": d.get("available"), "reservedQty": d.get("reservedQty", 0)}
            for d in own
        ]})

    @app.post("/api/dishes")
    @require_roles("chef", "admin")
    def create_dish() -> Any:
        payload = request.get_json(silent=True) or {}
        if not _clean_text(payload.get("name")) or payload.get("price") is None:
            return jsonify({"error": "Dish name and price are required"}), 400
        user = session["user"]
        if _chef_is_paused(user):
            return jsonify({"error": "Your Home Kitchen is paused by the Administrator. Publishing is disabled."}), 403
        img_val = str(payload.get("img") or "").strip()
        if not _is_safe_image_url(img_val):
            return jsonify({"error": "Invalid dish image URL."}), 400
        avail_qty = _safe_int(payload.get("availableQty", 10), 10, lo=0, hi=10000)
        accept_preorder = bool(payload.get("acceptPreorder", False))
        mapped = resolve_food_category_mapping(
            _clean_text(payload["name"], 100),
            _clean_text(payload.get("food_type"), 40),
            _clean_text(payload.get("category"), 40),
            bool(payload.get("is_healthy", False)),
            _clean_text(payload.get("healthy_subcategory"), 40),
        )
        new_dish = {
            "id": _unique_dish_id(payload.get("id")),
            "name": _clean_text(payload["name"], 100),
            "description": _clean_text(payload.get("description"), 1000),
            "category": mapped["category"],
            "food_type": mapped["food_type"],
            "is_drink": mapped["is_drink"],
            "diet": _clean_text(payload.get("diet", "Veg"), 20),
            "price": _safe_int(payload["price"], 1, lo=1, hi=100000),
            "chef": user.get("kitchen_name") or _clean_text(payload.get("chef"), 80) or "Home Kitchen",
            "chef_email": user["email"],
            "flat": f"Flat {user.get('flat_no', '')}",
            "availableQty": avail_qty,
            "maxDailyQty": max(avail_qty, _safe_int(payload.get("maxDailyQty", avail_qty or 15), 15, lo=0, hi=10000)),
            "available": avail_qty > 0 or accept_preorder,
            "published": bool(payload.get("published", True)),
            "acceptPreorder": accept_preorder,
            "prep_time": _clean_text(payload.get("prep_time"), 40),
            "rating": 0.0,
            "img": img_val,
            "is_healthy": mapped["is_healthy"],
            "healthy_subcategory": mapped["healthy_subcategory"],
            "ingredients": [_clean_text(x, 60) for x in (payload.get("ingredients") or []) if isinstance(x, (str, int, float))][:40],
            "nutrition": {_clean_text(k, 40): _clean_text(v, 40) for k, v in (payload.get("nutrition") or {}).items()} if isinstance(payload.get("nutrition"), dict) else {},
            "protein_grams": _clean_text(payload.get("protein_grams"), 20),
            "health_benefits": [_clean_text(x, 100) for x in (payload.get("health_benefits") or []) if isinstance(x, (str, int, float))][:20],
            "ideal_for": _clean_text(payload.get("ideal_for"), 100),
            "created_at": _utc_now_iso(),
        }
        dbm.collection("food_items").insert_one(new_dish)
        return jsonify({"ok": True, "dish": _clean_doc(new_dish)}), 201

    @app.get("/api/orders")
    @require_auth
    def list_orders() -> Any:
        return jsonify({"orders": _orders_visible_to(dbm, session["user"])})

    @app.patch("/api/orders/<order_id>/status")
    @require_roles("chef", "delivery", "admin")
    def patch_order_status(order_id: str) -> Any:
        payload = request.get_json(silent=True) or {}
        status = str(payload.get("status") or "").strip()
        if not status:
            return jsonify({"error": "status is required"}), 400
        body, code = _change_order_status(session["user"], order_id, status)
        return jsonify(body), code

    @app.post("/api/search/parse")
    def smart_search_parse() -> Any:
        payload = request.get_json(silent=True) or {}
        query = str(payload.get("query", ""))[:200]
        rl_key = f"search:{_client_ip()}"
        if limiter.blocked(rl_key, 30, 60):
            return jsonify({"error": "Too many searches. Please wait a minute."}), 429
        limiter.hit(rl_key, 60)
        return jsonify(parse_craving_with_groq(query))

    @app.get("/api/analytics")
    @require_roles("chef", "admin")
    def get_analytics() -> Any:
        summary = _clean_doc(dbm.collection("marketing_analytics").find_one({"metric_key": "dashboard_summary"}))
        return jsonify({"analytics": summary})

    @app.get("/api/reviews")
    @require_auth
    def list_reviews() -> Any:
        reviews = _clean_docs(dbm.collection("reviews").find({}))
        if session["user"]["role"] != "admin":
            # Other customers' email addresses are private.
            reviews = [{k: v for k, v in r.items() if k != "customer_email"} for r in reviews]
        return jsonify({"reviews": reviews})

    @app.get("/api/notifications")
    @require_auth
    def list_notifications() -> Any:
        items = _user_notifications(dbm, session["user"])  # newest first, read state per user
        return jsonify({"notifications": items})

    @app.get("/api/admin/overview")
    @require_roles("admin")
    def admin_overview() -> Any:
        review_stats = _chef_review_stats(dbm)
        return jsonify({
            "users": _clean_docs(dbm.collection("users").find({}, {"password_hash": 0})),
            "customers": _clean_docs(dbm.collection("customers").find({})),
            "chefs": [_with_real_rating(c, review_stats) for c in _clean_docs(dbm.collection("chefs").find({}))],
            "deliveryPartners": _clean_docs(dbm.collection("delivery_partners").find({})),
            "promotions": _clean_docs(dbm.collection("promotions").find({}).sort("id", 1)),
            "campaigns": _clean_docs(dbm.collection("marketing_campaigns").find({})),
            "wasteRecords": _clean_docs(dbm.collection("food_waste_records").find({})),
            "reviews": _clean_docs(dbm.collection("reviews").find({})),
            "payments": _clean_docs(dbm.collection("payments").find({})),
        })

    @app.post("/api/admin/promotions")
    @require_roles("admin")
    def admin_create_promotion() -> Any:
        payload = request.get_json(silent=True) or {}
        title = _clean_text(payload.get("title"), 80)
        code = (payload.get("code") or "").strip().upper()
        discount = _safe_int(payload.get("discount", 10), 0)
        if not title or not code or discount <= 0 or discount > 90:
            return jsonify({"error": "Valid title, code, and discount (1-90%) are required"}), 400
        if not PROMO_CODE_RE.match(code):
            return jsonify({"error": "Promo code must be 3-20 letters or digits."}), 400
        if payload.get("description"):
            payload["description"] = _clean_text(payload.get("description"), 300)
        if payload.get("bg") and not re.match(r"^[#(),.%\w\s-]{1,200}$", str(payload.get("bg"))):
            payload.pop("bg", None)
        if dbm.collection("promotions").find_one({"code": code}):
            return jsonify({"error": "Promo code already exists"}), 409
        existing = list(dbm.collection("promotions").find({}))
        next_id = max((int(p.get("id", 0)) for p in existing), default=0) + 1
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        promo = {
            "id": next_id,
            "title": title,
            "description": (payload.get("description") or f"Limited-period {title} offer inside Emerald Heights.").strip(),
            "discount": discount,
            "code": code,
            "festival_month": int(payload.get("festival_month") or datetime.now(timezone.utc).month),
            "collection_category": payload.get("collection_category", "All"),
            "start_date": payload.get("start_date") or today_str,
            "end_date": payload.get("end_date") or f"{datetime.now(timezone.utc).year}-12-31",
            "bg": payload.get("bg", "linear-gradient(135deg,#0F3D2E,#0A2B20)"),
            "active": True,
        }
        dbm.collection("promotions").insert_one(promo)
        dbm.collection("marketing_campaigns").insert_one({
            "id": f"camp-{code.lower()}",
            "name": title,
            "promo_code": code,
            "channel": "Admin Promo Studio",
            "status": "Active",
            "conversions": 0,
        })
        return jsonify({"ok": True, "promotion": _clean_doc(promo)}), 201

    @app.patch("/api/admin/promotions/<int:promo_id>")
    @require_roles("admin")
    def admin_toggle_promotion(promo_id: int) -> Any:
        promo = dbm.collection("promotions").find_one({"id": promo_id})
        if not promo:
            return jsonify({"error": "Promotion not found"}), 404
        new_active = not bool(promo.get("active", True))
        dbm.collection("promotions").update_one(
            {"id": promo_id},
            {"$set": {"active": new_active, "manual_override": True}},
        )
        return jsonify({"ok": True, "id": promo_id, "active": new_active})

    @app.get("/api/promotions/active")
    def get_active_promotions() -> Any:
        return jsonify({
            "month": datetime.now(timezone.utc).strftime("%B"),
            "promotions": _sync_dynamic_festival_promotions(dbm),
        })

    @app.post("/api/promotions/validate")
    def validate_coupon() -> Any:
        payload = request.get_json(silent=True) or {}
        code = (payload.get("code") or "").strip().upper()
        if not code:
            return jsonify({"error": "Coupon code is required"}), 400
        active_promos = _sync_dynamic_festival_promotions(dbm)
        match = next((p for p in active_promos if str(p.get("code", "")).upper() == code), None)
        if not match:
            return jsonify({"error": f"Coupon '{code}' is invalid or expired."}), 404
        return jsonify({"ok": True, "promotion": match})

    @app.patch("/api/customer/profile")
    @require_roles("customer", "admin")
    def update_customer_profile() -> Any:
        payload = request.get_json(silent=True) or {}
        user = session["user"]
        existing_cust = dbm.collection("customers").find_one({"email": user["email"]}) or {}

        def _pick(key: str, fallback: Any, max_len: int) -> str:
            raw = payload.get(key) if payload.get(key) is not None else fallback
            return _clean_text(raw or "", max_len)

        name = _clean_text(payload.get("name") or existing_cust.get("name") or user.get("name") or "", 80)
        phone = re.sub(r"[^0-9+\-\s()]", "", str(payload.get("phone") if payload.get("phone") is not None else existing_cust.get("phone") or ""))[:20].strip()
        block = _clean_text(payload.get("block") or existing_cust.get("block") or user.get("block") or "Block B", 40)
        flat_no = _clean_text(payload.get("flat_no") or existing_cust.get("flat_no") or user.get("flat_no") or "", 30)
        saved_address = _clean_text(
            payload.get("saved_address") or existing_cust.get("saved_address") or f"{block}, Flat {flat_no}, Emerald Heights",
            200,
        )
        profile_picture = str(
            payload.get("profile_picture")
            if payload.get("profile_picture") is not None
            else existing_cust.get("profile_picture") or user.get("profile_picture") or ""
        ).strip()
        if len(profile_picture) > 2_500_000 or not _is_safe_image_url(profile_picture):
            return jsonify({"error": "Invalid profile picture. Use an image URL or upload a PNG/JPG/WEBP under 2.5 MB."}), 400
        diet_preference = _pick("diet_preference", existing_cust.get("diet_preference") or "Veg & Non-Veg", 40)
        spice_preference = _pick("spice_preference", existing_cust.get("spice_preference") or "Medium", 40)
        delivery_notes = _pick("delivery_notes", existing_cust.get("delivery_notes") or "", 300)
        try:
            whatsapp_updates = _whatsapp_fields_from(payload, existing_cust)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        wallet_topup = 0
        if payload.get("wallet_topup") is not None:
            try:
                wallet_topup = max(0, int(payload.get("wallet_topup") or 0))
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid wallet top-up amount."}), 400
            if wallet_topup > MAX_WALLET_TOPUP:
                return jsonify({"error": "Single top-up cannot exceed ₹25,000."}), 400
            if wallet_topup and not _demo_payments_enabled():
                return jsonify({
                    "error": "Wallet top-up needs an online payment gateway, which is not set up. Please ask the Administrator to credit your wallet.",
                }), 402

        with _MONEY_LOCK:
            cur_user_doc = dbm.collection("users").find_one({"email": user["email"]}) or {}
            current_wallet = int(
                existing_cust.get("wallet_balance", cur_user_doc.get("wallet_balance", user.get("wallet_balance", 2000))) or 0
            )
            if current_wallet + wallet_topup > MAX_WALLET_BALANCE:
                return jsonify({"error": f"Wallet balance cannot exceed ₹{MAX_WALLET_BALANCE:,}."}), 400

            user_updates: Dict[str, Any] = {
                "name": name,
                "block": block,
                "flat_no": flat_no,
                "updated_at": _utc_now_iso(),
            }
            if profile_picture:
                user_updates["profile_picture"] = profile_picture

            dbm.collection("users").update_one(
                {"email": user["email"]},
                {"$set": user_updates},
            )
            dbm.collection("customers").update_one(
                {"email": user["email"]},
                {"$set": {
                    "name": name,
                    "phone": phone,
                    "block": block,
                    "flat_no": flat_no,
                    "saved_address": saved_address,
                    "profile_picture": profile_picture,
                    "diet_preference": diet_preference,
                    "spice_preference": spice_preference,
                    "delivery_notes": delivery_notes,
                    **whatsapp_updates,
                    "updated_at": _utc_now_iso(),
                }},
                upsert=True,
            )
            if "wallet_balance" not in existing_cust:
                dbm.collection("customers").update_one({"email": user["email"]}, {"$set": {"wallet_balance": current_wallet}})
            if wallet_topup:
                # $inc keeps concurrent order payments intact.
                dbm.collection("customers").update_one({"email": user["email"]}, {"$inc": {"wallet_balance": wallet_topup}})
                dbm.collection("payments").insert_one({
                    "user_email": user["email"], "type": "wallet_topup", "amount": wallet_topup,
                    "status": "Demo (no payment taken)", "created_at": _utc_now_iso(),
                })
            new_wallet = int((dbm.collection("customers").find_one({"email": user["email"]}) or {}).get("wallet_balance", current_wallet))
        updated_user = dict(user)
        updated_user.update({
            "name": name,
            "block": block,
            "flat_no": flat_no,
            "wallet_balance": new_wallet,
        })
        if profile_picture:
            updated_user["profile_picture"] = profile_picture
        session["user"] = updated_user
        profile = _clean_doc(dbm.collection("customers").find_one({"email": user["email"]}))
        return jsonify({
            "ok": True,
            "user": updated_user,
            "profile": profile,
            "walletBalance": new_wallet,
        })

    @app.get("/api/orders/<order_id>/whatsapp")
    @require_auth
    def order_whatsapp_link(order_id: str) -> Any:
        """A wa.me click-to-chat link between the customer and the Home Chef of one order, only when both allowed it.
        Phone numbers are never sent anywhere else; delivery partners use the in-app chat; no OTP in the text."""
        user = session["user"]
        role = user.get("role")
        if role not in ("customer", "chef"):
            return jsonify({"error": "WhatsApp contact is only between a customer and their Home Chef. Please use the in-app chat."}), 403
        order_doc = dbm.collection("orders").find_one({"id": order_id})
        if not order_doc:
            return jsonify({"error": "Order not found"}), 404
        if role == "customer" and str(order_doc.get("customerEmail") or "").lower() != user["email"].lower():
            return jsonify({"error": "This is not your order."}), 403
        if role == "chef" and not _order_belongs_to_chef(dbm, user, order_doc):
            return jsonify({"error": "This order belongs to another Home Chef."}), 403
        status = order_doc.get("status")
        if status in ("Cancelled", "Rejected by Home Chef"):
            return jsonify({"error": "WhatsApp contact is closed for cancelled or rejected orders."}), 403
        if status in DELIVERED_STATUSES:
            times = order_doc.get("stage_times") or {}
            delivered = _parse_iso_dt(order_doc.get("delivered_at") or times.get("Order Delivered") or times.get("Delivered") or order_doc.get("updated_at"))
            if not delivered or datetime.now(timezone.utc) - delivered > timedelta(hours=24):
                return jsonify({"error": "WhatsApp contact closes 24 hours after delivery. Please use the in-app chat."}), 403
        chef_emails = _order_chef_emails(order_doc)
        # Mixed orders: the customer may pick one kitchen of this order (?chef=<email>); anything else falls back to the first.
        wanted = str(request.args.get("chef") or "").strip().lower()
        if role == "chef":
            wanted = user["email"].lower()
        pick = wanted if wanted in chef_emails else (chef_emails[0] if chef_emails else "")
        chef_doc = dbm.collection("chefs").find_one({"email": pick}) if pick else None
        chef_doc = chef_doc or {}
        cust_doc = dbm.collection("customers").find_one({"email": order_doc.get("customerEmail")}) or {}
        chef_ok = bool(chef_doc.get("whatsapp_enabled") and chef_doc.get("whatsapp_number"))
        cust_ok = bool(cust_doc.get("whatsapp_enabled") and cust_doc.get("whatsapp_number"))
        kitchen = (chef_doc.get("kitchen_name") if len(chef_emails) > 1 else "") or order_doc.get("chefName") or chef_doc.get("kitchen_name") or "Home Kitchen"
        if len(chef_emails) > 1 and pick:
            mine = [it for it in (order_doc.get("items") or []) if str(it.get("chef_email") or "").strip().lower() == pick]
            if mine:
                order_doc = {**order_doc, "itemsSummary": ", ".join(f"{_safe_int(it.get('qty'), 1)}x {it.get('name', '')}" for it in mine)}
        cust_first = _first_name(order_doc.get("customerName") or cust_doc.get("name"), "Resident")
        if role == "customer":
            if not chef_ok:
                return jsonify({"error": "Chef hasn't enabled WhatsApp"}), 403
            if not cust_ok:
                return jsonify({"error": "Turn on \"Allow WhatsApp contact for my orders\" in your profile first."}), 403
            flat = cust_doc.get("flat_no") or user.get("flat_no") or ""
            text = f"Hi {kitchen}, this is {cust_first}{f' ({flat})' if flat else ''} about order {order_id} ({order_doc.get('itemsSummary', '')})."
            number = chef_doc["whatsapp_number"]
        else:
            if not cust_ok:
                return jsonify({"error": "Customer hasn't enabled WhatsApp"}), 403
            if not chef_ok:
                return jsonify({"error": "Turn on \"Allow WhatsApp contact for my orders\" in your Kitchen Profile first."}), 403
            text = f"Hi {cust_first}, {kitchen} here about your order {order_id}."
            number = cust_doc["whatsapp_number"]
        return jsonify({"ok": True, "link": f"https://wa.me/{number.lstrip('+')}?text={quote(text, safe='')}"})

    @app.post("/api/orders/<order_id>/cancel")
    @require_roles("customer", "admin")
    def cancel_order(order_id: str) -> Any:
        user = session["user"]
        order_doc = dbm.collection("orders").find_one({"id": order_id})
        if not order_doc:
            return jsonify({"error": "Order not found"}), 404
        if user["role"] == "customer" and order_doc.get("customerEmail") != user["email"]:
            return jsonify({"error": "Forbidden"}), 403
        if order_doc.get("status") in DISPATCHED_STATUSES:
            return jsonify({"error": "Order cannot be cancelled after dispatch."}), 400
        if order_doc.get("status") in CLOSED_STATUSES:
            return jsonify({"error": f"Order is already {order_doc.get('status')}."}), 400
        updated = _cancel_refund_restock(dbm, order_doc, "Cancelled", "Cancelled by customer" if user["role"] == "customer" else "Cancelled by Administrator")
        for chef_em in {str(it.get("chef_email") or "").strip().lower() for it in (order_doc.get("items") or [])} | {str(order_doc.get("chef_email") or "").strip().lower()}:
            if chef_em:
                dbm.collection("notifications").insert_one({
                    "role": "chef", "recipient_email": chef_em,
                    "title": f"Order {order_id} Cancelled",
                    "message": f"{order_doc.get('customerName', 'Customer')} cancelled {order_doc.get('itemsSummary', '')}.",
                    "read": False, "created_at": _utc_now_iso(),
                })
        cust_after = dbm.collection("customers").find_one({"email": order_doc.get("customerEmail")}) or {}
        return jsonify({
            "ok": True, "id": order_id, "status": "Cancelled",
            "order": updated, "walletBalance": cust_after.get("wallet_balance"),
        })

    @app.post("/api/admin/wallet/credit")
    @require_roles("admin")
    def admin_credit_wallet() -> Any:
        """Administrator credits a resident's wallet after receiving payment offline."""
        payload = request.get_json(silent=True) or {}
        email = str(payload.get("email") or "").strip().lower()
        amount = _safe_int(payload.get("amount"), 0)
        if not email or amount <= 0 or amount > MAX_WALLET_TOPUP:
            return jsonify({"error": "A customer email and an amount between ₹1 and ₹25,000 are required."}), 400
        with _MONEY_LOCK:
            cust = dbm.collection("customers").find_one({"email": email})
            if not cust:
                return jsonify({"error": "Customer not found."}), 404
            if _safe_int(cust.get("wallet_balance"), 0) + amount > MAX_WALLET_BALANCE:
                return jsonify({"error": f"Wallet balance cannot exceed ₹{MAX_WALLET_BALANCE:,}."}), 400
            dbm.collection("customers").update_one({"email": email}, {"$inc": {"wallet_balance": amount}})
        dbm.collection("payments").insert_one({
            "user_email": email, "type": "wallet_credit", "amount": amount, "status": "Credited by Admin",
            "reference": _clean_text(payload.get("reference"), 80), "credited_by": session["user"]["email"],
            "created_at": _utc_now_iso(),
        })
        bal = (dbm.collection("customers").find_one({"email": email}) or {}).get("wallet_balance", 0)
        return jsonify({"ok": True, "email": email, "walletBalance": bal})

    @app.patch("/api/admin/users/toggle")
    @require_roles("admin")
    def admin_toggle_user() -> Any:
        payload = request.get_json(silent=True) or {}
        email = (payload.get("email") or "").strip().lower()
        user_doc = dbm.collection("users").find_one({"email": email})
        if not user_doc:
            return jsonify({"error": "User not found"}), 404
        if email == session["user"]["email"].lower():
            return jsonify({"error": "You cannot disable your own Administrator account."}), 400
        new_active = not bool(user_doc.get("active", True))
        dbm.collection("users").update_one({"email": email}, {"$set": {"active": new_active}})
        return jsonify({"ok": True, "email": email, "active": new_active})

    @app.get("/api/chef/insights")
    @require_roles("chef", "admin")
    def get_chef_insights() -> Any:
        user = session["user"]
        kitchen_name = "" if user["role"] == "admin" else (user.get("kitchen_name") or "")
        chef_doc = _clean_doc(dbm.collection("chefs").find_one({"email": user["email"]}))
        insights = _compute_chef_insights(dbm, kitchen_name)
        return jsonify({
            "availability_status": chef_doc.get("availability_status", "available") if chef_doc else "available",
            **insights,
        })

    @app.get("/api/chef/sales")
    @require_roles("chef")
    def get_chef_sales() -> Any:
        """The signed-in chef's own sales only: the kitchen comes from the session, never from the request."""
        user = session["user"]
        return jsonify(_compute_chef_sales(
            dbm,
            user.get("kitchen_name") or "",
            user["email"],
            (request.args.get("month") or "").strip(),
            (request.args.get("from") or "").strip(),
            (request.args.get("to") or "").strip(),
        ))

    @app.get("/api/chef/sales.csv")
    @require_roles("chef")
    def download_chef_sales() -> Any:
        """The chosen period as a spreadsheet file, every order included."""
        user = session["user"]
        sel = _compute_chef_sales(
            dbm, user.get("kitchen_name") or "", user["email"], "",
            (request.args.get("from") or "").strip(), (request.args.get("to") or "").strip(), order_limit=0,
        )["selected"]

        def cell(val: Any) -> Any:  # text starting like a formula must stay text in Excel
            return f"'{val}" if isinstance(val, str) and val[:1] in ("=", "+", "-", "@", "\t", "\r") else val

        buf = io.StringIO()
        out = csv.writer(buf)
        out.writerow(["Date", "Time", "Order", "Customer", "Items", "Status", "Sale (Rs)", "Platform fee (Rs)", "You earn (Rs)"])
        for o in sel["orders"]:
            at = _parse_iso_dt(o["created_at"])
            clock = at.astimezone(INDIA_TZ).strftime("%I:%M %p") if at else o["time"]
            sale, earn = (o["total"], o["earning"]) if o["counts"] else (0, 0)
            out.writerow([cell(v) for v in (o["date"], clock, o["id"], o["customer"], o["items"], o["status"], sale, sale - earn, earn)])
        out.writerow([])
        out.writerow(["Total", "", "", "", "", "", sel["total_sales"], sel["platform_commission"], sel["chef_net_earnings"]])
        name = sel["from"] if sel["from"] == sel["to"] else f"{sel['from']}_to_{sel['to']}"
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename=my-sales_{name}.csv"})

    @app.get("/api/admin/insights")
    @require_roles("admin")
    def get_admin_insights() -> Any:
        return jsonify(_compute_admin_insights(dbm))

    @app.get("/api/chef/subscriptions")
    @require_roles("chef", "admin")
    def get_chef_subscriptions() -> Any:
        user = session["user"]
        plans = _clean_docs(dbm.collection("subscription_plans").find({}).sort("duration_days", 1))
        filt = {} if user["role"] == "admin" else {"chef_email": user["email"]}
        history = sorted(
            [_enrich_chef_subscription(s, dbm) for s in dbm.collection("chef_subscriptions").find(filt)],
            key=lambda x: x.get("created_at", ""),
            reverse=True,
        )
        current_sub = next(
            (s for s in history if s.get("subscription_status") in ("Active", "Expiring Soon")),
            history[0] if history else None,
        )
        return jsonify({
            "plans": plans,
            "current_subscription": current_sub,
            "history": history,
            "razorpay_configured": bool(
                (os.getenv("RAZORPAY_KEY_ID") or "").strip()
                and (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
            ),
        })

    @app.post("/api/chef/subscriptions/checkout")
    @require_roles("chef", "admin")
    def checkout_chef_subscription() -> Any:
        user = session["user"]
        payload = request.get_json(silent=True) or {}
        package_id = str(payload.get("package_id") or "").strip().lower()
        plan = dbm.collection("subscription_plans").find_one({"package_id": package_id})
        if not plan:
            return jsonify({"error": "Invalid subscription package selected."}), 404
        price = plan.get("price")
        if price is None or float(price) <= 0:
            return jsonify({
                "error": f"{plan['package_name']} price has not been configured by the Administrator yet.",
                "price_not_configured": True,
            }), 400

        amount = int(round(float(price)))
        sub_id = f"CSUB-{uuid.uuid4().hex[:8].upper()}"
        now_iso = _utc_now_iso()
        rzp_key = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
        rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()

        gateway_order_id = ""
        gateway_configured = bool(rzp_key and rzp_secret)
        if gateway_configured:
            try:
                auth_b64 = base64.b64encode(f"{rzp_key}:{rzp_secret}".encode("utf-8")).decode("ascii")
                raw = _http_json_post(
                    "https://api.razorpay.com/v1/orders",
                    {
                        "amount": amount * 100,
                        "currency": "INR",
                        "receipt": sub_id,
                        "notes": {"chef_id": user["email"], "package_id": package_id},
                    },
                    {"Authorization": f"Basic {auth_b64}"},
                    timeout=20,
                )
                gateway_order_id = str(json.loads(raw.decode("utf-8")).get("id") or "")
            except Exception as exc:
                return jsonify({"error": f"Payment gateway order creation failed: {exc}"}), 502

        sub_doc = {
            "subscription_id": sub_id,
            "chef_id": user["email"],
            "chef_email": user["email"],
            "chef_name": user.get("name", ""),
            "kitchen_name": user.get("kitchen_name") or user.get("name", ""),
            "package_id": package_id,
            "package_name": plan["package_name"],
            "duration_days": int(plan["duration_days"]),
            "amount": amount,
            "start_date": None,
            "expiry_date": None,
            "payment_status": "Pending Payment",
            "subscription_status": "Pending Payment",
            "transaction_reference": "",
            "gateway": "razorpay" if gateway_configured else "manual_verification",
            "gateway_order_id": gateway_order_id,
            "expiry_notified": False,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        dbm.collection("chef_subscriptions").insert_one(sub_doc)
        return jsonify({
            "ok": True,
            "subscription": _enrich_chef_subscription(sub_doc),
            "gateway_configured": gateway_configured,
            "razorpay_key_id": rzp_key if gateway_configured else "",
            "gateway_order_id": gateway_order_id,
            "message": (
                "Proceed to complete Razorpay payment to activate subscription."
                if gateway_configured
                else "Subscription created in Pending Payment state. Submit your payment UTR/reference below for Admin verification before activation."
            ),
        }), 201

    @app.post("/api/chef/subscriptions/confirm-payment")
    @require_roles("chef", "admin")
    def confirm_chef_subscription_payment() -> Any:
        user = session["user"]
        payload = request.get_json(silent=True) or {}
        sub_id = str(payload.get("subscription_id") or "").strip()
        sub = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        if not sub:
            return jsonify({"error": "Subscription record not found."}), 404
        if user["role"] != "admin" and sub.get("chef_email") != user["email"]:
            return jsonify({"error": "Forbidden"}), 403
        if sub.get("payment_status") == "Paid":
            return jsonify({"ok": True, "subscription": _enrich_chef_subscription(sub, dbm)})

        rzp_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
        rzp_order_id = str(payload.get("razorpay_order_id") or "").strip()
        rzp_payment_id = str(payload.get("razorpay_payment_id") or "").strip()
        rzp_signature = str(payload.get("razorpay_signature") or "").strip()
        tx_ref = str(payload.get("transaction_reference") or rzp_payment_id or "").strip()

        if rzp_secret and rzp_order_id and rzp_payment_id and rzp_signature:
            expected_sig = hmac.new(
                rzp_secret.encode("utf-8"),
                f"{rzp_order_id}|{rzp_payment_id}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected_sig, rzp_signature):
                return jsonify({"error": "Payment signature verification failed. Subscription remains Pending Payment."}), 400
            if sub.get("gateway_order_id") and sub["gateway_order_id"] != rzp_order_id:
                return jsonify({"error": "Order ID mismatch during payment verification."}), 400

            now_dt = datetime.now(timezone.utc)
            expiry_dt = now_dt + timedelta(days=int(sub.get("duration_days") or 7))
            updates = {
                "payment_status": "Paid",
                "subscription_status": "Active",
                "start_date": now_dt.isoformat(),
                "expiry_date": expiry_dt.isoformat(),
                "transaction_reference": rzp_payment_id,
                "verified_by": "razorpay_hmac",
                "updated_at": now_dt.isoformat(),
            }
            dbm.collection("chef_subscriptions").update_one({"subscription_id": sub_id}, {"$set": updates})
            dbm.collection("payments").insert_one({
                "payment_id": rzp_payment_id,
                "subscription_id": sub_id,
                "chef_email": sub["chef_email"],
                "amount": int(sub.get("amount") or 0),
                "type": "chef_subscription",
                "status": "Paid",
                "created_at": now_dt.isoformat(),
            })
            updated = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
            return jsonify({"ok": True, "subscription": _enrich_chef_subscription(updated, dbm)})

        if not tx_ref or len(tx_ref) < 6:
            return jsonify({
                "error": "A valid payment transaction reference (min 6 characters) or verified Razorpay signature is required."
            }), 400

        # Without a configured gateway signature, NEVER auto-mark Paid or Active; hold for Admin confirmation
        dbm.collection("chef_subscriptions").update_one(
            {"subscription_id": sub_id},
            {"$set": {
                "transaction_reference": tx_ref,
                "payment_status": "Pending Payment",
                "subscription_status": "Pending Payment",
                "payment_verification_note": "Reference submitted by chef; awaiting Admin payment verification.",
                "updated_at": _utc_now_iso(),
            }},
        )
        dbm.collection("notifications").insert_one({
            "role": "admin",
            "recipient_email": "",
            "title": "Chef Subscription Payment Verification Needed",
            "message": f"{sub.get('kitchen_name')} submitted ref {tx_ref} for {sub.get('package_name')} (₹{sub.get('amount')}).",
            "read": False,
            "created_at": _utc_now_iso(),
        })
        updated = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        return jsonify({
            "ok": True,
            "pending_verification": True,
            "subscription": _enrich_chef_subscription(updated, dbm),
            "message": "Transaction reference recorded. Subscription will activate after Admin confirms payment.",
        }), 202

    @app.get("/api/admin/subscriptions")
    @require_roles("admin")
    def get_admin_subscriptions() -> Any:
        plan_filter = (request.args.get("plan") or "").strip().lower()
        status_filter = (request.args.get("status") or "").strip().lower()
        plans = _clean_docs(dbm.collection("subscription_plans").find({}).sort("duration_days", 1))
        all_subs = [
            _enrich_chef_subscription(s, dbm)
            for s in dbm.collection("chef_subscriptions").find({})
        ]
        all_subs.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        filtered = all_subs
        if plan_filter and plan_filter != "all":
            filtered = [s for s in filtered if str(s.get("package_id", "")).lower() == plan_filter]
        if status_filter and status_filter != "all":
            filtered = [s for s in filtered if str(s.get("subscription_status", "")).lower() == status_filter]
        total_revenue = sum(int(s.get("amount") or 0) for s in all_subs if s.get("payment_status") == "Paid")
        return jsonify({
            "plans": plans,
            "subscriptions": filtered,
            "all_count": len(all_subs),
            "total_revenue": total_revenue,
            "insights": _compute_admin_insights(dbm)["subscription_analytics"],
        })

    @app.post("/api/admin/subscriptions/plans")
    @require_roles("admin")
    def update_admin_subscription_plans() -> Any:
        payload = request.get_json(silent=True) or {}
        weekly_price = payload.get("weekly_price")
        monthly_price = payload.get("monthly_price")
        if weekly_price is None and monthly_price is None:
            return jsonify({"error": "Provide weekly_price and/or monthly_price."}), 400

        col = dbm.collection("subscription_plans")
        now_iso = _utc_now_iso()
        updates_map = [("weekly", weekly_price), ("monthly", monthly_price)]
        for pkg_id, val in updates_map:
            if val is not None and str(val).strip() != "":
                num = float(val)
                if num <= 0:
                    return jsonify({"error": f"{pkg_id.title()} plan price must be greater than 0."}), 400
                col.update_one(
                    {"package_id": pkg_id},
                    {"$set": {"price": int(round(num)), "updated_at": now_iso}},
                )
        return jsonify({
            "ok": True,
            "plans": _clean_docs(col.find({}).sort("duration_days", 1)),
        })

    @app.post("/api/admin/subscriptions/<sub_id>/verify-payment")
    @require_roles("admin")
    def admin_verify_chef_subscription(sub_id: str) -> Any:
        payload = request.get_json(silent=True) or {}
        decision = str(payload.get("decision") or "approve").strip().lower()
        sub = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        if not sub:
            return jsonify({"error": "Subscription not found."}), 404

        now_dt = datetime.now(timezone.utc)
        if decision == "approve":
            tx_ref = str(payload.get("transaction_reference") or sub.get("transaction_reference") or "").strip()
            if not tx_ref:
                return jsonify({"error": "Cannot verify payment without a transaction reference."}), 400
            expiry_dt = now_dt + timedelta(days=int(sub.get("duration_days") or 7))
            dbm.collection("chef_subscriptions").update_one(
                {"subscription_id": sub_id},
                {"$set": {
                    "payment_status": "Paid",
                    "subscription_status": "Active",
                    "start_date": now_dt.isoformat(),
                    "expiry_date": expiry_dt.isoformat(),
                    "transaction_reference": tx_ref,
                    "verified_by": session["user"]["email"],
                    "updated_at": now_dt.isoformat(),
                }},
            )
            dbm.collection("payments").insert_one({
                "payment_id": tx_ref,
                "subscription_id": sub_id,
                "chef_email": sub["chef_email"],
                "amount": int(sub.get("amount") or 0),
                "type": "chef_subscription",
                "status": "Paid",
                "created_at": now_dt.isoformat(),
            })
            dbm.collection("notifications").insert_one({
                "role": "chef",
                "recipient_email": sub["chef_email"],
                "title": f"{sub['package_name']} Activated",
                "message": f"Your {sub['package_name']} payment ({tx_ref}) is verified and active until {expiry_dt.strftime('%Y-%m-%d')}.",
                "read": False,
                "created_at": now_dt.isoformat(),
            })
        else:
            dbm.collection("chef_subscriptions").update_one(
                {"subscription_id": sub_id},
                {"$set": {
                    "payment_status": "Rejected",
                    "subscription_status": "Expired",
                    "updated_at": now_dt.isoformat(),
                }},
            )

        updated = dbm.collection("chef_subscriptions").find_one({"subscription_id": sub_id})
        return jsonify({"ok": True, "subscription": _enrich_chef_subscription(updated, dbm)})

    @app.patch("/api/admin/chefs/<path:chef_email>/approval")
    @require_roles("admin")
    def admin_toggle_chef_approval(chef_email: str) -> Any:
        payload = request.get_json(silent=True) or {}
        decision = str(payload.get("approval_status") or "approved").strip().lower()
        if decision not in ("approved", "pending", "rejected"):
            return jsonify({"error": "Invalid approval status."}), 400
        chef = dbm.collection("chefs").find_one({"email": chef_email.lower()})
        if not chef:
            return jsonify({"error": "Home chef not found."}), 404
        updates: Dict[str, Any] = {"approval_status": decision, "updated_at": _utc_now_iso()}
        if decision == "approved" and chef.get("availability_status") == "unavailable":
            updates["availability_status"] = "available"
        dbm.collection("chefs").update_one({"email": chef_email.lower()}, {"$set": updates})
        return jsonify({"ok": True, "email": chef_email.lower(), "approval_status": decision})

    @app.get("/api/admin/sales-report")
    @require_roles("admin")
    def download_admin_sales_report() -> Any:
        fmt = (request.args.get("format") or "csv").lower()
        orders = _clean_docs(dbm.collection("orders").find({}))
        if fmt == "json":
            return jsonify({"report_generated_at": _utc_now_iso(), "orders": orders})

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Order ID",
            "Order Type",
            "Customer Name",
            "Flat",
            "Home Chef",
            "Items",
            "Gross Total (INR)",
            "Platform Commission 10% (INR)",
            "Chef Net Earning (INR)",
            "Payment Status",
            "Delivery Status",
            "Created At",
        ])
        def _csv_cell(val: Any) -> Any:
            # Stop spreadsheet apps from running user text as a formula (CSV injection).
            s = str(val if val is not None else "")
            return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s

        for o in orders:
            tot = _safe_int(o.get("total", 0), 0)
            comm = _safe_int(o.get("platform_commission", round(tot * 0.10)), 0)
            net = _safe_int(o.get("chef_net_earning", max(0, tot - comm)), 0)
            writer.writerow([
                _csv_cell(o.get("id", "")),
                _csv_cell(o.get("order_type", "regular")),
                _csv_cell(o.get("customerName", "")),
                _csv_cell(o.get("customerFlat", "")),
                _csv_cell(o.get("chefName", "")),
                _csv_cell(o.get("itemsSummary", "")),
                tot,
                comm,
                net,
                _csv_cell(o.get("paymentStatus", "")),
                _csv_cell(o.get("status", "")),
                _csv_cell(o.get("created_at", "")),
            ])

        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": 'attachment; filename="emerald_kitchen_sales_report.csv"'},
        )

    @app.post("/api/chef/profile")
    @require_roles("chef", "admin")
    def update_chef_profile() -> Any:
        user = session["user"]
        payload = request.get_json(silent=True) or {}
        target_email = (payload.get("email") or user["email"]).strip().lower() if user["role"] == "admin" else user["email"].lower()
        if not dbm.collection("users").find_one({"email": target_email, "role": "chef"}) and target_email != user["email"].lower():
            return jsonify({"error": "Home chef not found."}), 404
        updates: Dict[str, Any] = {"updated_at": _utc_now_iso()}
        try:
            updates.update(_whatsapp_fields_from(payload, dbm.collection("chefs").find_one({"email": target_email}) or {}))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        user_updates: Dict[str, Any] = {}
        limits = {"name": 80, "kitchen_name": 80, "specialty": 120, "bio": 600}
        for field in ("name", "kitchen_name", "specialty", "bio", "profile_pic"):
            if field in payload and payload[field] is not None:
                if field == "profile_pic":
                    val = str(payload[field]).strip()
                    if len(val) > 2_500_000:
                        return jsonify({"error": "Profile image exceeds 2.5 MB limit"}), 400
                    if not _is_safe_image_url(val):
                        return jsonify({"error": "Invalid profile image."}), 400
                else:
                    val = _clean_text(payload[field], limits[field])
                if field == "kitchen_name":
                    if not val:
                        return jsonify({"error": "Kitchen name cannot be empty."}), 400
                    for other in dbm.collection("users").find({"role": "chef"}):
                        if other.get("email") != target_email and str(other.get("kitchen_name") or "").strip().lower() == val.lower():
                            return jsonify({"error": "Another Home Kitchen already uses this name."}), 409
                updates[field] = val
                if field in ("name", "kitchen_name", "profile_pic"):
                    user_updates[field] = val
        dbm.collection("chefs").update_one({"email": target_email}, {"$set": updates}, upsert=True)
        if user_updates:
            dbm.collection("users").update_one({"email": target_email}, {"$set": user_updates})
        if target_email == user["email"]:
            for k, v in user_updates.items():
                session["user"][k] = v
            session.modified = True
        chef_doc = _with_real_rating(_clean_doc(dbm.collection("chefs").find_one({"email": target_email})), _chef_review_stats(dbm))
        return jsonify({"ok": True, "chef": chef_doc, "user": session["user"]})

    @app.get("/api/chat/messages")
    @require_auth
    def get_chat_messages() -> Any:
        user = session["user"]
        order_id = (request.args.get("orderId") or "").strip()
        channel = (request.args.get("channel") or "").strip().lower()
        customer_email = (request.args.get("customerEmail") or "").strip().lower()
        chef_email = (request.args.get("chefEmail") or "").strip().lower()
        conversation_id = (request.args.get("conversationId") or "").strip()
        filt: Dict[str, Any] = {}
        if conversation_id:
            filt["conversation_id"] = conversation_id
        if order_id:
            filt["order_id"] = order_id
        if channel:
            filt["channel"] = channel
        if customer_email and user["role"] in ("chef", "delivery", "admin"):
            filt["customer_email"] = customer_email
        if chef_email and user["role"] in ("customer", "admin"):
            filt["chef_email"] = chef_email
        once = RequestReads(dbm).preload("chat_messages", "orders", "users", "customers", "chefs", "delivery_partners")
        msgs = _filter_chat_messages_for_user(once, user, filt)
        return jsonify({"messages": msgs})

    @app.get("/api/conversations")
    @require_auth
    def get_user_conversations() -> Any:
        once = RequestReads(dbm).preload("orders", "conversations")
        _sync_missing_order_conversations(once)
        user = session["user"]
        convs = _filter_conversations_for_user(dbm, user, admin_monitor=False)
        return jsonify({"conversations": convs})

    @app.get("/api/admin/conversations")
    @require_roles("admin")
    def get_admin_conversations_monitor() -> Any:
        once = RequestReads(dbm).preload("orders", "conversations")
        _sync_missing_order_conversations(once)
        user = session["user"]
        order_id = (request.args.get("orderId") or "").strip()
        channel = (request.args.get("channel") or "").strip().lower()
        filt: Dict[str, Any] = {}
        if order_id:
            filt["order_id"] = order_id
        if channel:
            filt["channel"] = channel
        convs = _filter_conversations_for_user(dbm, user, admin_monitor=True)
        msgs = _filter_chat_messages_for_user(dbm, user, filt, admin_monitor=True)
        return jsonify({"conversations": convs, "messages": msgs})

    @app.post("/api/chat/clear")
    @require_auth
    def clear_chat_history() -> Any:
        """Clear authorized user's view of a conversation without affecting other users or analytics."""
        user = session["user"]
        user_email = (user.get("email") or "").strip().lower()
        payload = request.get_json(silent=True) or {}
        channel = (payload.get("channel") or "").strip().lower()
        order_id = (payload.get("orderId") or "").strip()
        customer_email = (payload.get("customerEmail") or "").strip().lower()
        filt: Dict[str, Any] = {}
        if channel:
            filt["channel"] = channel
        if order_id:
            filt["order_id"] = order_id
        if user["role"] == "customer":
            filt["customer_email"] = user_email
        elif customer_email:
            filt["customer_email"] = customer_email
        msgs = _filter_chat_messages_for_user(dbm, user, filt)
        cleared_cnt = 0
        for m in msgs:
            mid = m.get("_id")
            cleared_list = list({*(m.get("cleared_by") or []), user_email})
            if mid:
                dbm.collection("chat_messages").update_one({"_id": mid}, {"$set": {"cleared_by": cleared_list}})
                cleared_cnt += 1
        return jsonify({"ok": True, "clearedCount": cleared_cnt})

    @app.get("/api/delivery/insights")
    @require_roles("delivery", "admin")
    def get_delivery_insights() -> Any:
        user = session["user"]
        partner_email = "" if user["role"] == "admin" else user["email"]
        insights = _compute_delivery_insights(dbm, partner_email)
        return jsonify(insights)

    @app.post("/api/chef/generate-food-image")
    @require_roles("chef", "admin")
    def generate_chef_food_image() -> Any:
        payload = request.get_json(silent=True) or {}
        name = str(payload.get("name") or "").strip()
        category = str(payload.get("category") or "").strip()
        diet = str(payload.get("diet") or "").strip()
        description = str(payload.get("description") or "").strip()
        if not name:
            return jsonify({"error": "Please enter a food name before generating an image."}), 400

        prompt = _build_food_image_prompt(name, category, diet, description)
        try:
            img_bytes, ext, provider = _generate_food_image_bytes(prompt)
        except RuntimeError as exc:
            if str(exc) == "NO_IMAGE_PROVIDER":
                return jsonify({
                    "error": "AI image generation requires GEMINI_API_KEY, OPENAI_API_KEY, or HF_TOKEN in .env. Add a key and restart the server, or use Manual Image Upload below.",
                    "configuration_required": True,
                    "missing_keys": ["GEMINI_API_KEY", "OPENAI_API_KEY", "HF_TOKEN"],
                    "prompt": prompt,
                }), 503
            logger.warning("AI food image generation failed for %s: %s", name, exc)
            return jsonify({
                "error": f"AI image generation failed: {exc}",
                "prompt": prompt,
            }), 502

        img_url = _save_dish_image_bytes(name, img_bytes, ext)
        return jsonify({
            "ok": True,
            "image_url": img_url,
            "prompt": prompt,
            "provider": provider,
        })

    @app.post("/api/chef/upload-food-image")
    @require_roles("chef", "admin")
    def upload_chef_food_image() -> Any:
        file_obj = request.files.get("image")
        dish_name = str(request.form.get("name") or "dish").strip()
        if not file_obj or not file_obj.filename:
            return jsonify({"error": "Please choose an image file to upload."}), 400
        safe_name = secure_filename(file_obj.filename)
        ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            return jsonify({"error": "Supported image formats: PNG, JPG, JPEG, WEBP."}), 400
        raw_bytes = file_obj.read()
        if not raw_bytes:
            return jsonify({"error": "Uploaded image file is empty."}), 400
        if len(raw_bytes) > 5 * 1024 * 1024:
            return jsonify({"error": "Image file exceeds 5 MB limit."}), 400
        if not _looks_like_image(raw_bytes, ext):
            return jsonify({"error": "The file is not a valid PNG, JPG or WEBP image."}), 400
        img_url = _save_dish_image_bytes(dish_name, raw_bytes, ext)
        return jsonify({"ok": True, "image_url": img_url})

    @app.get("/api/reports/calendar")
    @require_roles("chef", "delivery", "admin")
    def get_calendar_reports() -> Any:
        user = session["user"]
        month_str = (request.args.get("month") or "").strip() or None
        selected_date = (request.args.get("date") or "").strip() or None
        scope = (request.args.get("scope") or user["role"]).strip().lower()
        if user["role"] != "admin":
            scope = user["role"]  # only an Administrator may pick another role's report
        if scope == "delivery":
            partner_email = "" if user["role"] == "admin" else user["email"]
            return jsonify(_compute_delivery_calendar_report(dbm, month_str, selected_date, partner_email))
        kitchen_name = "" if (user["role"] == "admin" and scope == "admin") else (user.get("kitchen_name") or "")
        report = _compute_calendar_report(dbm, month_str, selected_date, kitchen_name)
        return jsonify(report)

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    # Listen only on this computer unless HOST is set (e.g. HOST=0.0.0.0 to share on your network).
    host = os.getenv("HOST", "127.0.0.1")
    # The Werkzeug debugger lets anyone who can reach it run code, so it needs an explicit opt-in.
    debug = (os.getenv("FLASK_DEBUG") or "").strip() == "1" and host in ("127.0.0.1", "localhost")
    app.run(host=host, port=port, debug=debug)
