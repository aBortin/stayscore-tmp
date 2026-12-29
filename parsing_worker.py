# parsing_worker.py
# ==============================================================================
# МОДУЛЬ СБОРА ОТЗЫВОВ, ТАЙМИНГОВОГО ПЛАНИРОВЩИКА, ПРОГРЕССА И ИИ-АНАЛИТИКИ
# ==============================================================================

import asyncio
import json
import os
import random
import re
import sys
import httpx
from datetime import date, datetime, timedelta
from pathlib import Path
from aiohttp import web

from core.db_manager import Database, date_span
from core.logger import log
from parsers.yandex_maps import YandexParser
from parsers.two_gis_api import TwoGisParser
from parsers.sutochno import SutochnoParser
from parsers.ostrovok import OstrovokParser
from utils.date_parser import normalize_date
from auth_billing import ALL_PLATFORMS, auto_settings, get_tariff_for_user
import config

ROOT = Path(__file__).parent.resolve()
PROXIES_PATH = ROOT / "config" / "proxies.json"
TRIP_RUNNER = ROOT / "trip_runner.py"
TRIP_OUT_FILE = ROOT / "data" / "trip_reviews.json"
TRIP_TIMEOUT = 600

state = {
    'phase': 'idle',
    'current': '',
    'idx': 0,
    'total': 0,
    'percent': 0,
    'reviews': [],
    'log': [],
    'error': None,
    'new_count': 0,
    'updated_count': 0,
    'deleted_count': 0,
    'overwrite': False,
    'owner': None,
}


def load_proxies():
    try:
        with open(PROXIES_PATH, 'r', encoding='utf-8') as f:
            proxies = json.load(f)
            if not proxies or (len(proxies) > 0 and proxies[0].get('server', '').startswith('http://YOUR')):
                return []
            return proxies
    except FileNotFoundError:
        return []


def to_date(r: dict):
    p = r.get('parsed_date')
    if p:
        try:
            return date.fromisoformat(str(p)[:10])
        except ValueError:
            pass
    return normalize_date(r.get('dateText'))


def in_period(r: dict, dfrom, dto) -> bool:
    a, b = date_span(r.get('platform'), r.get('dateText'), r.get('parsed_date'), r.get('date_precision'))
    if not a:
        d = to_date(r)
        if not d:
            return False
        a = b = d.isoformat()
        r['parsed_date'] = a
    return a <= dto.isoformat() and b >= dfrom.isoformat()


async def safe_collect(parser, link, name, dfrom, dto):
    label = type(parser).__name__.replace('Parser', '')
    try:
        return await parser.collect_reviews(link, name, dfrom, dto) or []
    except Exception as e:
        log(f'   ⚠️ {label}: ссылка не сработала ({type(e).__name__}: {e}) — пропускаю')
        return []


def _calc_percent(done_steps: int, total_steps: int) -> int:
    if total_steps <= 0:
        return 0
    return min(99, int((done_steps / total_steps) * 100))


async def run_task(user_id, hotel_list, dfrom, dto, platforms, overwrite=False):
    platforms = [p.lower() for p in platforms]
    total_steps = max(1, len(hotel_list) * max(1, len(platforms)))
    done_steps = 0

    state.update(
        phase='parsing', owner=user_id, reviews=[], log=[], error=None,
        total=len(hotel_list), idx=0, percent=0, current='',
        new_count=0, updated_count=0, deleted_count=0, overwrite=overwrite
    )
    db = Database()
    all_collected = []
    proxies = load_proxies()

    try:
        for i, hotel in enumerate(hotel_list):
            name = hotel['name']
            state['idx'] = i
            state['current'] = name
            proxy = random.choice(proxies) if proxies else None

            if 'yandex' in platforms:
                if hotel.get('yandex'):
                    log(f'> {name} (Яндекс)')
                    revs = await safe_collect(YandexParser(proxy_config=proxy), hotel['yandex'], name, dfrom, dto)
                    for r in revs:
                        r['platform'] = 'yandex'
                        r['hotel'] = name
                    all_collected.extend(revs)
                    log(f'   OK Яндекс: +{len(revs)}')
                done_steps += 1
                state['percent'] = _calc_percent(done_steps, total_steps)

            if '2gis' in platforms or '2гис' in platforms:
                if hotel.get('gis_id'):
                    log(f'> {name} (2ГИС)')
                    revs = await safe_collect(TwoGisParser(), hotel['gis_id'], name, dfrom, dto)
                    for r in revs:
                        r['platform'] = '2gis'
                        r['hotel'] = name
                    all_collected.extend(revs)
                    log(f'   OK 2ГИС: +{len(revs)}')
                done_steps += 1
                state['percent'] = _calc_percent(done_steps, total_steps)

            if 'ostrovok' in platforms:
                if hotel.get('ostrovok'):
                    log(f'> {name} (Островок)')
                    revs = await safe_collect(OstrovokParser(proxy_config=proxy), hotel['ostrovok'], name, dfrom, dto)
                    for r in revs:
                        r['platform'] = 'ostrovok'
                        r['hotel'] = name
                    all_collected.extend(revs)
                    log(f'   OK Островок: +{len(revs)}')
                done_steps += 1
                state['percent'] = _calc_percent(done_steps, total_steps)

            if 'sutochno' in platforms:
                if hotel.get('sutochno'):
                    log(f'> {name} (Суточно)')
                    revs = await safe_collect(SutochnoParser(proxy_config=proxy), hotel['sutochno'], name, dfrom, dto)
                    for r in revs:
                        r['platform'] = 'sutochno'
                        r['hotel'] = name
                    all_collected.extend(revs)
                    log(f'   OK Суточно: +{len(revs)}')
                done_steps += 1
                state['percent'] = _calc_percent(done_steps, total_steps)

            await asyncio.sleep(random.uniform(1, 3))

        if 'trip' in platforms or 'tripcom' in platforms:
            for hotel in hotel_list:
                if hotel.get('trip'):
                    name = hotel['name']
                    state['current'] = f"{name} (Trip.com)"
                    log(f'> {name} (Trip.com)')
                    try:
                        if TRIP_OUT_FILE.exists():
                            TRIP_OUT_FILE.unlink()
                        proc = await asyncio.create_subprocess_exec(
                            sys.executable, str(TRIP_RUNNER), hotel['trip'], name,
                            dfrom.isoformat(), dto.isoformat(),
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.STDOUT,
                            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
                        )

                        async def _pump():
                            async for raw in proc.stdout:
                                line = raw.decode('utf-8', errors='replace').rstrip()
                                if line:
                                    log(f'   | {line}')

                        try:
                            await asyncio.wait_for(_pump(), timeout=TRIP_TIMEOUT)
                            await proc.wait()
                        except asyncio.TimeoutError:
                            proc.kill()
                            await proc.wait()

                        if TRIP_OUT_FILE.exists():
                            revs = json.loads(TRIP_OUT_FILE.read_text(encoding='utf-8'))
                        else:
                            revs = []
                        for r in revs:
                            r['platform'] = 'tripcom'
                            r['hotel'] = name
                        all_collected.extend(revs)
                        log(f'   OK Trip: +{len(revs)}')
                    except Exception as e:
                        log(f'   ERR Trip: {e}')
                done_steps += 1
                state['percent'] = _calc_percent(done_steps, total_steps)

        if all_collected:
            valid = [r for r in all_collected if in_period(r, dfrom, dto)]
            log(f'FILTER: {len(all_collected)} → {len(valid)} (в диапазоне)')
            if overwrite and valid:
                got = {r['platform'] for r in valid}
                n = db.delete_range(user_id, got, [h['name'] for h in hotel_list], dfrom.isoformat(), dto.isoformat())
                state['deleted_count'] = n
            saved = 0
            for r in valid:
                if db.save_review(r, user_id):
                    saved += 1
            state['new_count'] = len(valid)
            state['updated_count'] = saved
            log(f'SAVE: {saved}')
        state['percent'] = 100
        log('DONE')
    except Exception as e:
        state['error'] = str(e)
        log(f'ERR: {e}')
    finally:
        db.close()
        state['phase'] = 'done'


async def scheduler_loop():
    """Тайминговый планировщик: запускает задачи ровно в заданное у пользователя время HH:MM."""
    fired_today = set()
    current_day = date.today()
    while True:
        now = datetime.now()
        if now.date() != current_day:
            current_day = now.date()
            fired_today.clear()

        hhmm = now.strftime('%H:%M')
        db = Database()
        try:
            users = db.get_users_with_auto_update()
            due_jobs = []
            for u in users:
                cfg = auto_settings(u['auto_settings'])
                target_time = cfg.get('run_time') or '06:00'
                run_key = f"{u['id']}:{target_time}"
                if target_time == hhmm and run_key not in fired_today:
                    fired_today.add(run_key)
                    hotels = db.get_hotels(u['id'])
                    if cfg['hotels']:
                        hotels = [h for h in hotels if h['name'] in cfg['hotels']]
                    if hotels:
                        due_jobs.append((u['id'], target_time, hotels, cfg['platforms'] or ALL_PLATFORMS))
        finally:
            db.close()

        for user_id, target_time, hotels, platforms in due_jobs:
            log(f"--- ТАЙМИНГОВЫЙ ПАРСИНГ [{target_time}] ---")
            while state['phase'] == 'parsing':
                await asyncio.sleep(20)
            log(f"Тайминг {target_time}: пользователь {user_id}, отелей: {len(hotels)}")
            await run_task(user_id, hotels, date.today() - timedelta(days=3), date.today(), platforms, overwrite=False)

        await asyncio.sleep(20)


# --- API Парсинга и ИИ-Агента ---
async def handle_status(r):
    if state.get('owner') == r['user_id']:
        return web.json_response(state)
    return web.json_response({
        'phase': 'busy' if state['phase'] == 'parsing' else 'idle',
        'current': '', 'idx': 0, 'total': 0, 'percent': 0,
        'log': [], 'new_count': 0, 'updated_count': 0
    })


async def handle_parse(r):
    user_id = r['user_id']
    if state['phase'] == 'parsing':
        msg = 'уже идёт парсинг' if state.get('owner') == user_id else 'Сервер сейчас занят сбором другого пользователя. Попробуй через пару минут.'
        return web.json_response({'ok': False, 'error': msg})
    d = await r.json()
    try:
        dfrom = date.fromisoformat(d['from'])
        dto = date.fromisoformat(d['to'])
        platforms = d.get('platforms', ALL_PLATFORMS)
    except Exception:
        return web.json_response({'ok': False, 'error': 'даты'})
    if dfrom > dto:
        dfrom, dto = dto, dfrom
    overwrite = bool(d.get('overwrite'))
    names = [h.get('name', '') if isinstance(h, dict) else str(h) for h in (d.get('hotels') or [])]
    db = Database()
    try:
        hotel_list = db.get_hotels_by_names(user_id, names)
    finally:
        db.close()
    if not hotel_list:
        return web.json_response({'ok': False, 'error': 'Отели не найдены в твоём списке'})
    state.update(phase='parsing', owner=user_id, percent=0)
    asyncio.create_task(run_task(user_id, hotel_list, dfrom, dto, platforms, overwrite))
    return web.json_response({'ok': True})


async def _call_deepseek(messages: list, max_tokens: int = 1200, temperature: float = 0.25) -> tuple[bool, str]:
    api_key = (getattr(config, 'DEEPSEEK_API_KEY', '') or os.getenv('DEEPSEEK_API_KEY') or '').strip()
    if not api_key or api_key.startswith('YOUR_'):
        return False, 'Не задан DEEPSEEK_API_KEY в config.py / .env'

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.deepseek.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": "deepseek-chat",
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                },
            )
            data = resp.json()
            if resp.status_code != 200 or "choices" not in data:
                err_msg = (data.get("error") or {}).get("message") if isinstance(data, dict) else "Ошибка API DeepSeek"
                return False, err_msg or 'Ошибка API DeepSeek'
            content = (data["choices"][0]["message"].get("content") or "").strip()
            if not content:
                return False, 'Пустой ответ от DeepSeek'
            return True, content
    except Exception as e:
        return False, f'Ошибка запроса к DeepSeek: {str(e)}'


async def api_ai_chat(r):
    user_id = r.get('user_id')
    if not user_id:
        return web.json_response({'ok': False, 'error': 'Не авторизован'}, status=401)

    d = await r.json()
    prompt = (d.get('prompt') or '').strip()[:1200]
    hotel_filter = (d.get('hotel') or '').strip()

    if not prompt:
        return web.json_response({'ok': False, 'error': 'Пустой запрос'})

    db = Database()
    try:
        user = db.get_user_by_id(user_id)
        tariff = get_tariff_for_user(user)
        if not tariff.get('ai_enabled'):
            return web.json_response({
                'ok': False,
                'error': f"ИИ-аналитик недоступен на текущем тарифе («{tariff['name']}»)"
            }, status=403)
        hotels = [hotel_filter] if hotel_filter else None
        res = db.query_reviews(user_id=user_id, hotels=hotels, limit=50, sort='date_desc')
    finally:
        db.close()

    if not res['items']:
        return web.json_response({'ok': True, 'answer': 'В базе пока нет отзывов для анализа. Сначала собери отзывы по нужному отелю.'})

    compact_lines = []
    for idx, item in enumerate(res['items'][:50], start=1):
        txt = re.sub(r'\s+', ' ', str(item.get('text') or '')).strip()[:320]
        rating = item.get('rating', '-')
        plat = item.get('platform') or '-'
        dt = item.get('parsed_date') or item.get('dateText') or '-'
        hotel_nm = item.get('hotel') or '-'
        compact_lines.append(f"{idx}. [{hotel_nm} | {plat} | {dt} | оценка {rating}] {txt}")

    reviews_text = "\n".join(compact_lines)

    system_prompt = (
        "Ты — жёсткий аналитический ИИ-ассистент сервиса StayScore для отельеров. "
        "ЖЁСТКИЕ ПРАВИЛА:\n"
        "1. Опирайся ТОЛЬКО на переданные отзывы. Запрещено выдумывать жалобы, факты, причины, рейтинги или цифры, которых нет в тексте отзывов.\n"
        "2. Если данных не хватает для точного вывода — прямо напиши, чего именно не хватает в выборке.\n"
        "3. Не используй воду и общие фразы. Пиши конкретно, по делу, с опорой на цитаты/номера отзывов из списка.\n"
        "4. Если просят ответ на плохой отзыв — дай вежливый, деловой ответ без обещаний того, что не подтверждено отзывами."
    )
    user_prompt = f"Выборка отзывов ({len(compact_lines)} шт.):\n{reviews_text}\n\nЗадача пользователя: {prompt}"

    ok, answer = await _call_deepseek(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=1400,
        temperature=0.2,
    )
    if not ok:
        return web.json_response({'ok': False, 'error': answer}, status=502)
    return web.json_response({'ok': True, 'answer': answer})


async def api_support_chat(r):
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Неверный формат данных'}, status=400)

    msg = (d.get('message') or '').strip()[:1000]
    page_ctx = (d.get('page') or '').strip()[:120]
    if not msg:
        return web.json_response({'ok': False, 'error': 'Напиши вопрос в поддержку'})

    system_prompt = (
        "Ты — бот моментальной поддержки сервиса StayScore. Отвечай коротко, чётко и по делу на русском языке. "
        "Актуальные тарифы: Старт (500 ₽, до 3 отелей), Бизнес (1000 ₽, до 10 отелей, автообновление), "
        "Профи (1500 ₽, до 20 отелей, автообновление), Мега (3500 ₽, безлимит отелей, моментальная поддержка, без доступа к API). "
        "Если вопрос касается нестандартного сотрудничества, индивидуальных условий или ручной проверки аккаунта — "
        "подскажи воспользоваться кнопкой связи по сотрудничеству и вопросам (Telegram @gghejji) прямо в этом окне. "
        "Не выдумывай несуществующие кнопки или настройки."
    )
    user_prompt = f"Экран: {page_ctx or '/'}\nВопрос пользователя: {msg}"

    ok, answer = await _call_deepseek(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=700,
        temperature=0.25,
    )
    if not ok:
        return web.json_response({'ok': False, 'error': answer}, status=502)
    return web.json_response({'ok': True, 'answer': answer})


def register_parsing_routes(app: web.Application):
    app.router.add_get('/status', handle_status)
    app.router.add_post('/parse', handle_parse)
    app.router.add_post('/api/ai/chat', api_ai_chat)
    app.router.add_post('/api/support/chat', api_support_chat)