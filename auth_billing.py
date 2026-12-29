# auth_billing.py
# ==============================================================================
# АВТОРИЗАЦИЯ, БЕЗОПАСНОСТЬ, ТАРИФЫ, ЛИМИТЫ, ОПЛАТА И РЕФЕРАЛЬНАЯ СИСТЕМА
# ==============================================================================

import json
import re
import hashlib
import secrets
import bcrypt
from datetime import datetime, timedelta
from aiohttp import web

from core.db_manager import Database
import config

ALL_PLATFORMS = ['yandex', 'ostrovok', '2gis', 'sutochno', 'tripcom']

TARIFFS = {
    'start': {
        'id': 'start',
        'name': 'Старт',
        'price': 500,
        'days': 30,
        'max_hotels': 3,
        'auto_update': False,
        'ai_enabled': True,
        'api_access': False,
        'instant_support': True,
        'badge': '',
        'subtitle': 'Для небольших отелей и гостевых домов.',
    },
    'business': {
        'id': 'business',
        'name': 'Бизнес',
        'price': 1000,
        'days': 30,
        'max_hotels': 10,
        'auto_update': True,
        'ai_enabled': True,
        'api_access': False,
        'instant_support': True,
        'badge': 'Популярный',
        'subtitle': 'Для активного мониторинга и роста рейтингов.',
    },
    'pro': {
        'id': 'pro',
        'name': 'Профи',
        'price': 1500,
        'days': 30,
        'max_hotels': 20,
        'auto_update': True,
        'ai_enabled': True,
        'api_access': False,
        'instant_support': True,
        'badge': '',
        'subtitle': 'До 20 объектов и расширенная аналитика.',
    },
    'mega': {
        'id': 'mega',
        'name': 'Мега',
        'price': 3500,
        'days': 30,
        'max_hotels': 999999,
        'auto_update': True,
        'ai_enabled': True,
        'api_access': False,
        'instant_support': True,
        'badge': 'Безлимит отелей',
        'subtitle': 'Неограниченно отелей и моментальная поддержка (без API).',
    },
}

REFERRAL_DISCOUNT_PERCENT = 15
REFERRAL_BONUS_DAYS = 7

# Промокоды выдают ТОЛЬКО тариф и дни, никогда не выдают is_admin=1
PROMO_CODES = {
    "MEGA2026": {"plan": "mega", "days": 30},
    "PRO2026": {"plan": "pro", "days": 14},
    "WEEK2026": {"plan": "start", "days": 7},
}


def get_tariff_for_user(user_row) -> dict:
    if not user_row:
        return TARIFFS['start']
    if bool(user_row['is_admin']):
        return {
            'id': 'admin',
            'name': 'Админ',
            'price': 0,
            'days': 3650,
            'max_hotels': 999999,
            'auto_update': True,
            'ai_enabled': True,
            'api_access': True,
            'instant_support': True,
        }
    plan_key = (user_row['plan'] or 'start').lower()
    if plan_key == 'trial':
        return {
            'id': 'trial',
            'name': 'Триал',
            'price': 0,
            'days': 7,
            'max_hotels': 3,
            'auto_update': True,
            'ai_enabled': True,
            'api_access': False,
            'instant_support': True,
        }
    return TARIFFS.get(plan_key, TARIFFS['start'])


def auto_settings(raw) -> dict:
    try:
        s = json.loads(raw) if raw else {}
    except Exception:
        s = {}
    run_time = str(s.get('run_time') or '06:00').strip()
    if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', run_time):
        run_time = '06:00'
    return {
        'hotels': list(s.get('hotels') or []),
        'platforms': list(s.get('platforms') or []),
        'run_time': run_time,
    }


def make_ref_code(user_id: int, username: str = '') -> str:
    clean = re.sub(r'[^a-zA-Z0-9]', '', (username or 'user')).upper()[:6] or 'USER'
    digest = hashlib.sha256(f"{user_id}:{config.LEGACY_SALT}".encode()).hexdigest()[:5].upper()
    return f"{clean}{user_id}{digest}"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash:
        return False
    if stored_hash.startswith('$2'):
        try:
            return bcrypt.checkpw(password.encode('utf-8'), stored_hash.encode('utf-8'))
        except ValueError:
            return False
    legacy = hashlib.sha256((password + config.LEGACY_SALT).encode()).hexdigest()
    return secrets.compare_digest(legacy, stored_hash)


def _extend_expiry(current_expires_at, days: int) -> str:
    now = datetime.now()
    base = now
    if current_expires_at:
        try:
            parsed = datetime.fromisoformat(str(current_expires_at))
            if parsed > now:
                base = parsed
        except ValueError:
            pass
    return (base + timedelta(days=days)).isoformat()


def _check_is_paid(user_row) -> bool:
    if not user_row:
        return False
    if bool(user_row['is_admin']):
        return True
    if int(user_row['is_paid'] or 0) != 1:
        return False
    if not user_row['expires_at']:
        return True
    try:
        return datetime.fromisoformat(str(user_row['expires_at'])) > datetime.now()
    except ValueError:
        return True


@web.middleware
async def auth_middleware(request, handler):
    path = request.path
    token = request.cookies.get('session_id')
    db = Database()
    try:
        user_id = db.get_session_user_id(token)
        user = db.get_user_by_id(user_id) if user_id else None
    finally:
        db.close()

    if not user:
        user_id = None
    request['user_id'] = user_id
    request['user'] = user

    is_paid = _check_is_paid(user)
    is_admin = bool(user['is_admin']) if user else False

    def need_login():
        if request.method != 'GET' or path.startswith('/api/'):
            return web.json_response({'ok': False, 'error': 'Сессия устарела. Войди заново.', 'relogin': True}, status=401)
        raise web.HTTPFound('/login')

    if path == '/paywall' and not user_id:
        raise web.HTTPFound('/login')
    if path in ('/api/pay', '/api/apply_promo') and not user_id:
        return need_login()

    public_paths = (
        '/login', '/paywall', '/tariffs', '/guide', '/instruction',
        '/api/tariffs', '/api/login', '/api/register', '/api/pay', '/api/apply_promo'
    )
    if path.startswith('/static') or path in public_paths:
        if is_paid and path in ('/login', '/paywall'):
            raise web.HTTPFound('/')
        return await handler(request)

    if not user_id:
        return need_login()

    if not is_paid and path not in ('/tariffs', '/guide', '/instruction', '/api/tariffs', '/api/me', '/api/support/chat'):
        if request.method != 'GET' or path.startswith('/api/'):
            return web.json_response({'ok': False, 'error': 'Нужен активный тариф', 'paywall': True}, status=402)
        raise web.HTTPFound('/paywall')

    if path.startswith('/admin') or path.startswith('/api/admin'):
        if not is_admin:
            return web.json_response({'ok': False, 'error': 'Доступ запрещен'}, status=403) if path.startswith('/api/') else web.Response(text="Доступ запрещен", status=403)

    return await handler(request)


async def api_tariffs(r):
    user = r.get('user')
    has_ref_discount = bool(user and ('referred_by' in user.keys()) and user['referred_by'] and not int(user['ref_bonus_claimed'] or 0))
    items = []
    for t in TARIFFS.values():
        final_price = t['price']
        if has_ref_discount:
            final_price = max(1, round(t['price'] * (100 - REFERRAL_DISCOUNT_PERCENT) / 100))
        items.append({
            **t,
            'discounted_price': final_price,
            'discount_percent': REFERRAL_DISCOUNT_PERCENT if has_ref_discount else 0,
        })
    return web.json_response({
        'ok': True,
        'tariffs': items,
        'referral_discount_percent': REFERRAL_DISCOUNT_PERCENT,
        'referral_bonus_days': REFERRAL_BONUS_DAYS,
    })


async def api_me(r):
    user_id = r.get('user_id')
    if not user_id:
        return web.json_response({'ok': False, 'error': 'Не авторизован'}, status=401)
    db = Database()
    try:
        user = db.get_user_by_id(user_id)
        if not user:
            return web.json_response({'ok': False, 'error': 'Пользователь не найден'}, status=404)
        hotels_count = len(db.get_hotels(user_id))
        tariff = get_tariff_for_user(user)
        ref_code = make_ref_code(user['id'], user['username'])
        invited_count = db.count_referrals(user['id'])
        return web.json_response({
            'ok': True,
            'id': user['id'],
            'username': user['username'],
            'is_admin': bool(user['is_admin']),
            'is_paid': _check_is_paid(user),
            'plan': (user['plan'] or 'start').lower(),
            'tariff': tariff,
            'hotels_count': hotels_count,
            'auto_update': bool(user['auto_update']),
            'auto_settings': auto_settings(user['auto_settings']),
            'expires_at': user['expires_at'],
            'ref_code': ref_code,
            'invited_count': invited_count,
            'referral_discount_percent': REFERRAL_DISCOUNT_PERCENT,
            'referral_bonus_days': REFERRAL_BONUS_DAYS,
        })
    finally:
        db.close()


async def api_toggle_autoupdate(r):
    user_id = r.get('user_id')
    if not user_id:
        return web.json_response({'ok': False, 'error': 'Не авторизован'}, status=401)
    d = await r.json()
    status = 1 if int(d.get('status', 0)) else 0

    db = Database()
    try:
        user = db.get_user_by_id(user_id)
        tariff = get_tariff_for_user(user)
        if status and not tariff.get('auto_update'):
            return web.json_response({
                'ok': False,
                'error': f"Автообновление и тайминговый парсинг доступны на тарифе «Бизнес» и выше (сейчас «{tariff['name']}»)"
            }, status=403)

        settings = None
        if status:
            run_time = str(d.get('run_time') or '06:00').strip()
            if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', run_time):
                return web.json_response({'ok': False, 'error': 'Укажи время в формате ЧЧ:ММ (например, 06:00 или 18:30)'}, status=400)
            settings = json.dumps({
                'hotels': [str(x) for x in (d.get('hotels') or [])],
                'platforms': [p for p in (d.get('platforms') or []) if p in ALL_PLATFORMS],
                'run_time': run_time,
            }, ensure_ascii=False)
        db.set_auto_update(user_id, status, settings)
        return web.json_response({'ok': True})
    finally:
        db.close()


async def api_register(r):
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Неверный формат данных'}, status=400)
    username = (d.get('username') or '').strip()
    password = d.get('password') or ''
    remember = bool(d.get('remember', False))
    ref_code = (d.get('ref') or d.get('ref_code') or '').strip().upper()

    if not re.match(r'^[a-zA-Z0-9_.-]{3,32}$', username):
        return web.json_response({'ok': False, 'error': 'Логин: от 3 до 32 символов (латиница, цифры, _ . -)'})
    if len(password) < 6 or len(password) > 128:
        return web.json_response({'ok': False, 'error': 'Пароль должен быть от 6 до 128 символов'})

    db = Database()
    try:
        referrer_id = db.find_user_by_ref_code(ref_code, make_ref_code) if ref_code else None
        user_id = db.create_user(username, hash_password(password), is_admin=0)
        if not user_id:
            return web.json_response({'ok': False, 'error': 'Логин уже занят'})
        if referrer_id and referrer_id != user_id:
            db.set_referrer(user_id, referrer_id)
        token = db.create_session(user_id, remember)
        resp = web.json_response({'ok': True, 'ref_applied': bool(referrer_id)})
        max_age = 86400 * 30 if remember else None
        resp.set_cookie('session_id', token, httponly=True, secure=config.COOKIE_SECURE, samesite='Lax', max_age=max_age)
        return resp
    finally:
        db.close()


async def api_login(r):
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Неверный формат данных'}, status=400)
    username = (d.get('username') or '').strip()
    password = d.get('password') or ''
    remember = bool(d.get('remember', False))
    db = Database()
    try:
        user = db.get_user_by_username(username)
        if not user or not verify_password(password, user['password_hash']):
            return web.json_response({'ok': False, 'error': 'Неверный логин или пароль'})
        token = db.create_session(user['id'], remember)
        resp = web.json_response({'ok': True})
        max_age = 86400 * 30 if remember else None
        resp.set_cookie('session_id', token, httponly=True, secure=config.COOKIE_SECURE, samesite='Lax', max_age=max_age)
        return resp
    finally:
        db.close()


async def api_logout(r):
    token = r.cookies.get('session_id')
    db = Database()
    try:
        db.delete_session(token)
    finally:
        db.close()
    resp = web.json_response({'ok': True})
    resp.del_cookie('session_id')
    return resp


async def api_pay(r):
    user_id = r.get('user_id')
    if not user_id:
        return web.json_response({'ok': False, 'error': 'Сессия устарела. Войди заново.', 'relogin': True}, status=401)
    try:
        d = await r.json()
    except Exception:
        d = {}

    plan_key = (d.get('plan') or 'start').strip().lower()
    if plan_key not in TARIFFS:
        return web.json_response({'ok': False, 'error': 'Неизвестный тариф'}, status=400)

    tariff = TARIFFS[plan_key]
    db = Database()
    try:
        user = db.get_user_by_id(user_id)
        if not user:
            return web.json_response({'ok': False, 'error': 'Пользователь не найден'}, status=404)

        ref_id = user['referred_by'] if 'referred_by' in user.keys() else None
        already_paid = _check_is_paid(user)

        amount = tariff['price']
        discount_applied = 0
        if ref_id and not already_paid:
            discount_applied = REFERRAL_DISCOUNT_PERCENT
            amount = max(1, round(tariff['price'] * (100 - discount_applied) / 100))

        new_expires = _extend_expiry(user['expires_at'], tariff['days'])
        db.set_plan(user_id, plan_key, new_expires, int(user['is_admin'] or 0))

        bonus_granted = False
        if ref_id and not already_paid:
            bonus_granted = db.grant_referral_bonus(user_id, ref_id, REFERRAL_BONUS_DAYS, _extend_expiry)

        return web.json_response({
            'ok': True,
            'plan': plan_key,
            'amount_paid': amount,
            'discount_percent': discount_applied,
            'expires_at': new_expires,
            'referrer_bonus_granted': bonus_granted,
        })
    finally:
        db.close()


async def api_apply_promo(r):
    user_id = r.get('user_id')
    if not user_id:
        return web.json_response({'ok': False, 'error': 'Сессия устарела. Войди заново.', 'relogin': True}, status=401)
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Неверный формат данных'}, status=400)
    code = (d.get('code') or '').strip().upper()

    if code in PROMO_CODES:
        promo = PROMO_CODES[code]
        plan = promo['plan']
        days = int(promo.get('days') or 0)

        db = Database()
        try:
            user = db.get_user_by_id(user_id)
            current_admin = int(user['is_admin'] or 0) if user else 0
            expires_at = _extend_expiry(user['expires_at'] if user else None, days) if days > 0 else None
            db.set_plan(user_id, plan, expires_at, current_admin)
        finally:
            db.close()
        return web.json_response({'ok': True, 'plan': plan})

    return web.json_response({'ok': False, 'error': 'Неверный или просроченный промокод'})


# --- API Админ-панель (строго для админов) ---
async def api_admin_users(r):
    db = Database()
    try:
        users = db.get_all_users()
    finally:
        db.close()
    return web.json_response(users)


async def api_admin_toggle(r):
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Неверный формат данных'}, status=400)
    user_id = d.get('user_id')
    field = d.get('field', 'is_paid')
    value = 1 if int(bool(d.get('value'))) else 0
    if field not in ('is_paid', 'is_admin', 'auto_update'):
        return web.json_response({'ok': False, 'error': 'Недопустимое поле'}, status=400)
    db = Database()
    try:
        db.toggle_user_field(user_id, field, value)
    finally:
        db.close()
    return web.json_response({'ok': True})


async def api_admin_change_plan(r):
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Неверный формат данных'}, status=400)
    user_id = d.get('user_id')
    plan = (d.get('plan') or '').strip().lower()
    if plan not in ('none', 'trial', 'start', 'business', 'pro', 'mega'):
        return web.json_response({'ok': False, 'error': 'Недопустимый тариф'}, status=400)
    db = Database()
    try:
        db.set_user_plan(user_id, plan)
    finally:
        db.close()
    return web.json_response({'ok': True})


async def api_admin_grant(r):
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Неверный формат данных'}, status=400)
    user_id = d.get('user_id')
    plan = (d.get('plan') or 'start').strip().lower()
    try:
        days = int(d.get('days') or 0)
    except (TypeError, ValueError):
        days = 0
    if not user_id or plan not in ('trial', 'start', 'business', 'pro', 'mega'):
        return web.json_response({'ok': False, 'error': 'Неверные параметры'}, status=400)
    expires_at = (datetime.now() + timedelta(days=days)).isoformat() if days > 0 else None
    db = Database()
    try:
        user = db.get_user_by_id(user_id)
        current_admin = int(user['is_admin'] or 0) if user else 0
        db.set_plan(user_id, plan, expires_at, current_admin)
    finally:
        db.close()
    return web.json_response({'ok': True})


def register_auth_routes(app: web.Application):
    app.router.add_get('/api/tariffs', api_tariffs)
    app.router.add_post('/api/register', api_register)
    app.router.add_post('/api/login', api_login)
    app.router.add_post('/api/logout', api_logout)
    app.router.add_post('/api/pay', api_pay)
    app.router.add_post('/api/apply_promo', api_apply_promo)
    app.router.add_post('/api/toggle_autoupdate', api_toggle_autoupdate)

    app.router.add_get('/api/me', api_me)
    app.router.add_get('/api/admin/users', api_admin_users)
    app.router.add_post('/api/admin/toggle', api_admin_toggle)
    app.router.add_post('/api/admin/change_plan', api_admin_change_plan)
    app.router.add_post('/api/admin/grant', api_admin_grant)