import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import secrets
from datetime import datetime, timezone
from aiohttp import web
from finders import find_hotel_links
from finders.common import load_saved_links, make_cache_key


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LINKS_FILE = os.path.join(BASE_DIR, "found_links.json")
DB_FILE = os.path.join(BASE_DIR, "reviews.db")
USERS_FILE = os.path.join(BASE_DIR, "users_local.json")
SESSION_COOKIE = "stayscore_sid"
ACTIVE_SESSIONS: dict[str, dict] = {}


def _serve_html(filename: str):
    path = os.path.join(BASE_DIR, filename)
    if not os.path.exists(path):
        return web.Response(text=f"File not found: {filename}", status=404)
    return web.FileResponse(path)


def _hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()


def _load_users() -> dict:
    if not os.path.exists(USERS_FILE):
        return {}
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_users(data: dict) -> None:
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _get_session_user(request: web.Request) -> dict | None:
    sid = request.cookies.get(SESSION_COOKIE, "")
    if not sid:
        return None
    return ACTIVE_SESSIONS.get(sid)


def _list_hotels() -> list[dict]:
    raw = load_saved_links(LINKS_FILE)
    if not isinstance(raw, dict):
        return []
    items = []
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        links = entry.get("links") or {}
        gis_val = links.get("gis_id") or links.get("2gis") or entry.get("gis_id") or ""
        name = entry.get("name") or key
        items.append({
            "id": key,
            "name": name,
            "original_name": entry.get("original_name") or name,
            "city": entry.get("city") or "",
            "yandex": links.get("yandex") or entry.get("yandex") or "",
            "ostrovok": links.get("ostrovok") or entry.get("ostrovok") or "",
            "sutochno": links.get("sutochno") or entry.get("sutochno") or "",
            "trip": links.get("trip") or entry.get("trip") or "",
            "gis_id": gis_val,
            "2gis": gis_val,
            "links": links,
        })
    return items


def _save_hotel_entry(payload: dict) -> dict:
    orig_name = str(payload.get("original_name") or payload.get("orig_name") or "").strip()
    name = str(payload.get("name") or orig_name).strip()
    city = str(payload.get("city") or "").strip()

    data = load_saved_links(LINKS_FILE)
    if not isinstance(data, dict):
        data = {}

    if orig_name:
        old_key = make_cache_key(orig_name, city)
        if old_key in data and old_key != make_cache_key(name, city):
            data.pop(old_key, None)

    key = make_cache_key(name, city)
    entry = data.get(key) or {
        "name": name,
        "original_name": orig_name or name,
        "city": city,
        "links": {},
    }
    entry["name"] = name
    entry["original_name"] = orig_name or name
    if city:
        entry["city"] = city

    links = dict(entry.get("links") or {})
    for field in ("yandex", "ostrovok", "sutochno", "trip", "gis_id", "2gis", "gis"):
        val = str(payload.get(field) or "").strip()
        if val:
            if field in ("gis_id", "2gis", "gis"):
                links["gis_id"] = val
                links["2gis"] = val
            else:
                links[field] = val
        elif field in payload and field in links:
            links.pop(field, None)
            if field in ("gis_id", "2gis", "gis"):
                links.pop("gis_id", None)
                links.pop("2gis", None)

    entry["links"] = links
    data[key] = entry

    with open(LINKS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    return entry


def _delete_hotels_entry(names: list[str]) -> int:
    targets = {str(n or "").strip().lower() for n in names if str(n or "").strip()}
    if not targets:
        return 0
    data = load_saved_links(LINKS_FILE)
    if not isinstance(data, dict):
        return 0

    removed = 0
    for k in list(data.keys()):
        entry = data.get(k) or {}
        ename = str(entry.get("name") or "").strip().lower()
        eorig = str(entry.get("original_name") or "").strip().lower()
        if ename in targets or eorig in targets or str(k).lower() in targets:
            data.pop(k, None)
            removed += 1

    with open(LINKS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    return removed


def _query_reviews_from_db(params):
    if not os.path.exists(DB_FILE):
        return {"total": 0, "avg": 0, "bad": 0, "items": [], "last_update": None, "avg_rating": 0}

    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='reviews'")
        if not cur.fetchone():
            return {"total": 0, "avg": 0, "bad": 0, "items": [], "last_update": None, "avg_rating": 0}

        cols = [r[1] for r in cur.execute("PRAGMA table_info(reviews)").fetchall()]
        where = []
        args = []

        hotels = params.getall("hotel", [])
        if hotels:
            h_col = "hotel" if "hotel" in cols else ("hotel_name" if "hotel_name" in cols else None)
            if h_col:
                where.append(f"{h_col} IN ({','.join('?' * len(hotels))})")
                args.extend(hotels)

        platforms = params.getall("platform", [])
        if platforms:
            if "" in platforms and len(platforms) == 1:
                where.append("1=0")
            else:
                p_clean = [p for p in platforms if p]
                if p_clean:
                    where.append(f"platform IN ({','.join('?' * len(p_clean))})")
                    args.extend(p_clean)

        dfrom = (params.get("dfrom") or "").strip()
        dto = (params.get("dto") or "").strip()
        date_col = "parsed_date" if "parsed_date" in cols else ("dateText" if "dateText" in cols else None)
        if date_col and dfrom:
            where.append(f"{date_col} >= ?")
            args.append(dfrom)
        if date_col and dto:
            where.append(f"{date_col} <= ?")
            args.append(dto)

        limit = min(max(int(params.get("limit") or 100), 1), 1000)
        sql = "SELECT * FROM reviews"
        if where:
            sql += " WHERE " + " AND ".join(where)
        if date_col:
            sql += f" ORDER BY {date_col} DESC"
        sql += f" LIMIT {limit}"

        rows = [dict(r) for r in cur.execute(sql, args).fetchall()]
        total_row = cur.execute("SELECT COUNT(*) AS cnt, AVG(rating) AS avg_r FROM reviews").fetchone()
        total_db = int(total_row["cnt"] or 0) if total_row else 0
        avg_db = float(total_row["avg_r"] or 0) if total_row else 0.0

        return {
            "total": len(rows),
            "db_total": total_db,
            "avg": round(avg_db, 2),
            "avg_rating": avg_db,
            "bad": 0,
            "items": rows,
            "last_update": datetime.now(timezone.utc).isoformat(),
        }
    finally:
        conn.close()


def _load_changelog() -> list[dict]:
    for fname in ("changelog.json", "updates.json"):
        fpath = os.path.join(BASE_DIR, fname)
        if os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    items = data.get("items") or data.get("entries") or data.get("versions")
                    if isinstance(items, list):
                        return items
            except Exception:
                pass
    return []


async def index_handler(request):
    return _serve_html("index.html")


async def links_handler(request):
    return _serve_html("links.html")


async def changelog_handler(request):
    return _serve_html("changelog.html")


async def tariffs_handler(request):
    return _serve_html("tariffs.html")


async def login_handler(request):
    return _serve_html("login.html")


async def admin_handler(request):
    return _serve_html("admin.html")


async def paywall_handler(request):
    return _serve_html("paywall.html")


async def base_handler(request):
    return _serve_html("base.html")


async def _parse_auth_payload(request: web.Request) -> tuple[str, str]:
    content_type = request.content_type or ""
    if "application/json" in content_type:
        data = await request.json()
        username = str((data or {}).get("username") or "").strip().lower()
        password = str((data or {}).get("password") or "")
        return username, password
    form = await request.post()
    username = str(form.get("username") or "").strip().lower()
    password = str(form.get("password") or "")
    return username, password


async def api_register_handler(request: web.Request):
    try:
        username, password = await _parse_auth_payload(request)
    except Exception:
        return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)

    if not username or len(password) < 4:
        return web.json_response({"ok": False, "error": "Укажите логин и пароль (от 4 символов)"}, status=400)

    users = await asyncio.to_thread(_load_users)
    if username in users:
        return web.json_response({"ok": False, "error": "Такой пользователь уже существует"}, status=409)

    salt = secrets.token_hex(16)
    users[username] = {
        "salt": salt,
        "hash": _hash_password(password, salt),
        "is_admin": len(users) == 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await asyncio.to_thread(_save_users, users)

    sid = secrets.token_urlsafe(24)
    ACTIVE_SESSIONS[sid] = {"username": username, "is_admin": users[username]["is_admin"]}

    resp = web.json_response({"ok": True, "redirect": "/"})
    resp.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="Lax", path="/")
    return resp


async def api_login_handler(request: web.Request):
    try:
        username, password = await _parse_auth_payload(request)
    except Exception:
        return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)

    if not username or not password:
        return web.json_response({"ok": False, "error": "Введите логин и пароль"}, status=400)

    users = await asyncio.to_thread(_load_users)
    user = users.get(username)
    if not user:
        return web.json_response({"ok": False, "error": "Неверный логин или пароль"}, status=401)

    expected = _hash_password(password, user["salt"])
    if not hmac.compare_digest(expected, user["hash"]):
        return web.json_response({"ok": False, "error": "Неверный логин или пароль"}, status=401)

    sid = secrets.token_urlsafe(24)
    ACTIVE_SESSIONS[sid] = {"username": username, "is_admin": bool(user.get("is_admin"))}

    resp = web.json_response({"ok": True, "redirect": "/"})
    resp.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="Lax", path="/")
    return resp


async def login_form_handler(request: web.Request):
    res = await api_login_handler(request)
    if res.status == 200:
        return web.HTTPFound("/")
    return res


async def logout_handler(request: web.Request):
    sid = request.cookies.get(SESSION_COOKIE, "")
    if sid:
        ACTIVE_SESSIONS.pop(sid, None)
    resp = web.json_response({"ok": True})
    resp.del_cookie(SESSION_COOKIE, path="/")
    return resp


async def api_changelog_handler(request):
    items = await asyncio.to_thread(_load_changelog)
    return web.json_response({"ok": True, "items": items, "entries": items, "versions": items})


async def status_handler(request):
    return web.json_response({
        "phase": "idle",
        "current": "",
        "idx": 0,
        "total": 0,
        "new_count": 0,
        "updated_count": 0,
        "log": [],
    })


async def db_stats_handler(request):
    st = await asyncio.to_thread(_query_reviews_from_db, request.query)
    return web.json_response({
        "total": st.get("db_total", st.get("total", 0)),
        "avg_rating": st.get("avg_rating", 0),
        "last_update": st.get("last_update"),
    })


async def reviews_handler(request):
    res = await asyncio.to_thread(_query_reviews_from_db, request.query)
    return web.json_response(res)


async def api_me_handler(request: web.Request):
    session_user = _get_session_user(request)
    hotels = await asyncio.to_thread(_list_hotels)
    return web.json_response({
        "ok": True,
        "authenticated": session_user is not None,
        "username": session_user["username"] if session_user else None,
        "is_admin": bool(session_user and session_user.get("is_admin")),
        "auto_update": False,
        "auto_settings": {"hotels": [], "platforms": []},
        "hotels_count": len(hotels),
        "tariff": {"name": "Старт", "max_hotels": 10},
    })


async def hotels_list_handler(request):
    items = await asyncio.to_thread(_list_hotels)
    return web.json_response(items)


async def hotels_add_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Некорректный JSON"}, status=400)

    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Ожидался объект"}, status=400)

    name = str(data.get("name") or data.get("original_name") or data.get("orig_name") or "").strip()
    if not name:
        return web.json_response({"ok": False, "error": "Укажите название отеля"}, status=400)

    try:
        saved = await asyncio.to_thread(_save_hotel_entry, data)
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=500)

    return web.json_response({"ok": True, "hotel": saved, "item": saved})


async def hotels_delete_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Некорректный JSON"}, status=400)
    names = data.get("names") if isinstance(data, dict) else []
    removed = await asyncio.to_thread(_delete_hotels_entry, names or [])
    return web.json_response({"ok": True, "removed": removed})


async def toggle_autoupdate_handler(request):
    return web.json_response({"ok": True})


async def support_chat_handler(request):
    return web.json_response({
        "ok": True,
        "answer": "Локальный режим: вставь прямую ссылку на отель или проверь работу парсеров.",
    })


async def parse_handler(request):
    return web.json_response({
        "ok": False,
        "error": "Запуск парсинга из UI пока не подключён в main.py",
    })


async def export_stub_handler(request):
    return web.Response(text="Экспорт пока не настроен", status=501)


async def api_find_hotel_links(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Некорректный JSON"}, status=400)

    name = (data.get("name") or data.get("query") or "").strip()
    city = (data.get("city") or "").strip()
    raw_platforms = data.get("platforms")
    if isinstance(raw_platforms, list) and raw_platforms:
        platforms = [str(p).strip() for p in raw_platforms if str(p).strip()]
    else:
        platforms = ["ostrovok"]

    if not name:
        return web.json_response({"ok": False, "error": "Укажите название отеля"}, status=400)

    try:
        links = await find_hotel_links(name=name, city=city, platforms=platforms)
    except Exception as e:
        return web.json_response({
            "ok": False, "error": str(e), "links": {},
            "status": "search_error",
        }, status=500)

    # Ostrovok URLs are checked again at the API boundary. Never expose or
    # persist a catalog/search/favorites URL as a hotel property.
    from finders.ostrovok import _is_valid_hotel_card_url
    ostrovok_url = links.get("ostrovok")
    if ostrovok_url and not _is_valid_hotel_card_url(ostrovok_url):
        links.pop("ostrovok", None)

    missing = [p for p in platforms if p not in links]
    status = "found" if links else "not_found"
    reasons = {p: ("not_found_or_blocked" if p == "ostrovok" else "not_found")
               for p in missing}
    return web.json_response({
        "ok": bool(links), "links": links, "status": status,
        "reasons": reasons,
    })


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", index_handler)
    app.router.add_get("/links", links_handler)
    app.router.add_get("/changelog", changelog_handler)
    app.router.add_get("/tariffs", tariffs_handler)
    app.router.add_get("/login", login_handler)
    app.router.add_post("/login", login_form_handler)
    app.router.add_get("/admin", admin_handler)
    app.router.add_get("/paywall", paywall_handler)
    app.router.add_get("/base", base_handler)

    app.router.add_post("/api/login", api_login_handler)
    app.router.add_post("/api/register", api_register_handler)
    app.router.add_post("/logout", logout_handler)

    app.router.add_get("/api/changelog", api_changelog_handler)
    app.router.add_get("/status", status_handler)
    app.router.add_get("/db_stats", db_stats_handler)
    app.router.add_get("/reviews", reviews_handler)
    app.router.add_get("/api/me", api_me_handler)
    app.router.add_get("/hotels", hotels_list_handler)
    app.router.add_post("/hotels/add", hotels_add_handler)
    app.router.add_post("/add", hotels_add_handler)
    app.router.add_post("/links/add", hotels_add_handler)
    app.router.add_post("/hotels/delete", hotels_delete_handler)
    app.router.add_post("/api/toggle_autoupdate", toggle_autoupdate_handler)
    app.router.add_post("/api/support/chat", support_chat_handler)
    app.router.add_post("/parse", parse_handler)
    app.router.add_get("/export_excel", export_stub_handler)
    app.router.add_get("/export_csv", export_stub_handler)
    app.router.add_post("/api/find_hotel_links", api_find_hotel_links)

    static_dir = os.path.join(BASE_DIR, "static")
    if os.path.isdir(static_dir):
        app.router.add_static("/static/", path=static_dir, name="static")
    return app


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    web.run_app(create_app(), host="127.0.0.1", port=port)