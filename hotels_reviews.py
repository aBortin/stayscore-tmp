# hotels_reviews.py
# ==============================================================================
# HTML-СТРАНИЦЫ, ИНСТРУКЦИЯ, УПРАВЛЕНИЕ ОТЕЛЯМИ/ССЫЛКАМИ, ОТЗЫВЫ И ЭКСПОРТ
# ==============================================================================

import io
import csv
import re
from datetime import date
from pathlib import Path
from aiohttp import web
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill

from core.db_manager import Database
from auth_billing import get_tariff_for_user

ROOT = Path(__file__).parent.resolve()
HTML_PATH = ROOT / "index.html"
BASE_HTML_PATH = ROOT / "base.html"
TARIFFS_HTML_PATH = ROOT / "tariffs.html"
CHANGELOG_HTML_PATH = ROOT / "changelog.html"
LINKS_HTML_PATH = ROOT / "links.html"
LOGIN_HTML_PATH = ROOT / "login.html"
PAYWALL_HTML_PATH = ROOT / "paywall.html"
ADMIN_HTML_PATH = ROOT / "admin.html"

PLATFORM_DOMAINS = {
    'yandex': ('yandex.', 'ya.ru'),
    'ostrovok': ('ostrovok.ru',),
    'sutochno': ('sutochno.ru',),
    'trip': ('trip.com',),
}


def _validate_platform_link(field: str, raw_val: str):
    val = raw_val.strip()
    if not val:
        return ''

    if field == 'gis_id':
        m = re.search(r'firm/(\d+)', val) or re.search(r'(\d{6,})', val)
        if m:
            return m.group(1)
        raise ValueError('Ссылка не того типа: для 2ГИС нужна ссылка с /firm/ID или числовой ID (от 6 цифр)')

    if not re.match(r'^[a-z]+://', val, re.I):
        val = 'https://' + val.lstrip('/')

    m_host = re.match(r'^https?://([^/?#]+)', val, re.I)
    if not m_host:
        raise ValueError('Ссылка не того типа: некорректный URL')

    host = m_host.group(1).lower()
    expected = PLATFORM_DOMAINS.get(field, ())
    if expected and not any(dom in host for dom in expected):
        labels = {
            'yandex': 'Яндекс Карт (yandex.ru)',
            'ostrovok': 'Островка (ostrovok.ru)',
            'sutochno': 'Суточно.ру (sutochno.ru)',
            'trip': 'Trip.com (trip.com)',
        }
        raise ValueError(f"Ссылка не того типа: ожидается {labels[field]}")

    return val


async def handle_index(r):
    return web.Response(text=HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_tariffs(r):
    return web.Response(text=TARIFFS_HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_changelog_page(r):
    return web.Response(text=CHANGELOG_HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_links_page(r):
    return web.Response(text=LINKS_HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_login_page(r):
    return web.Response(text=LOGIN_HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_paywall_page(r):
    return web.Response(text=PAYWALL_HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_admin_page(r):
    return web.Response(text=ADMIN_HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_base(r):
    if not BASE_HTML_PATH.exists():
        return web.Response(text='base.html не найден', status=404)
    return web.Response(text=BASE_HTML_PATH.read_text(encoding='utf-8'), content_type='text/html')


async def handle_instruction_page(r):
    raise web.HTTPFound('/?instruction=1')


async def handle_hotels(r):
    db = Database()
    try:
        res = db.get_hotels(r['user_id'])
    finally:
        db.close()
    return web.json_response(res)


async def handle_add_hotel(r):
    def err(msg):
        return web.json_response({'ok': False, 'error': msg})

    try:
        d = await r.json()
    except Exception:
        return err('Не удалось прочитать данные')

    name = (d.get('name') or '').strip()
    original_name = (d.get('original_name') or '').strip()
    raw_links = {k: (d.get(k) or '').strip() for k in ('yandex', 'gis_id', 'ostrovok', 'sutochno', 'trip')}

    if not name:
        return err('Укажи название отеля')
    if not any(raw_links.values()):
        return err('Добавь хотя бы одну ссылку')

    links = {}
    for k, v in raw_links.items():
        if not v:
            continue
        try:
            links[k] = _validate_platform_link(k, v)
        except ValueError as ve:
            return err(str(ve))

    db = Database()
    try:
        user = db.get_user_by_id(r['user_id'])
        tariff = get_tariff_for_user(user)
        existing_hotels = db.get_hotels(r['user_id'])
        is_edit = bool(original_name) and any(h['name'].strip().lower() == original_name.lower() for h in existing_hotels)
        if not is_edit and len(existing_hotels) >= tariff['max_hotels']:
            return err(f"Достигнут лимит отелей ({tariff['max_hotels']}) для тарифа «{tariff['name']}»")

        hotel = {'name': name}
        hotel.update(links)
        res = db.upsert_hotel(r['user_id'], hotel, original_name)
    except Exception as e:
        return err(f'Не удалось сохранить: {e}')
    finally:
        db.close()

    if res == 'duplicate':
        return err('Отель с таким названием уже есть в списке')
    return web.json_response({'ok': True, 'hotel': hotel})


async def handle_delete_hotel(r):
    try:
        d = await r.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'Данные не прочитаны'})
    names = d.get('names') or []
    if not names:
        return web.json_response({'ok': False, 'error': 'Ничего не выбрано'})
    db = Database()
    try:
        db.delete_hotels(r['user_id'], names)
        return web.json_response({'ok': True})
    except Exception as e:
        return web.json_response({'ok': False, 'error': str(e)})
    finally:
        db.close()


def _iso_or_none(v):
    try:
        return date.fromisoformat(v).isoformat() if v else None
    except ValueError:
        return None


async def handle_reviews(r):
    q = r.query
    hotels = [h for h in q.getall('hotel', []) if h]
    platforms = [p for p in q.getall('platform', []) if p] if 'platform' in q else None
    quality = [x for x in q.getall('quality', []) if x in ('bad', 'mid', 'good')] if 'quality' in q else None
    only_new = q.get('only_new') == '1'
    try:
        limit = max(1, min(int(q.get('limit', 200)), 1000))
        offset = max(0, int(q.get('offset', 0)))
    except ValueError:
        limit, offset = 200, 0

    db = Database()
    try:
        res = db.query_reviews(
            user_id=r['user_id'], hotels=hotels or None, platforms=platforms, quality=quality,
            dfrom=_iso_or_none(q.get('dfrom')), dto=_iso_or_none(q.get('dto')),
            q=(q.get('q') or '').strip() or None,
            sort=q.get('sort', 'date_desc'), limit=limit, offset=offset, only_new=only_new
        )
    finally:
        db.close()
    return web.json_response(res)


async def handle_export_excel(r):
    q = r.query
    hotels = [h for h in q.getall('hotel', []) if h]
    platforms = [p for p in q.getall('platform', []) if p] if 'platform' in q else None
    quality = [x for x in q.getall('quality', []) if x in ('bad', 'mid', 'good')] if 'quality' in q else None

    db = Database()
    try:
        res = db.query_reviews(
            user_id=r['user_id'], hotels=hotels or None, platforms=platforms, quality=quality,
            dfrom=_iso_or_none(q.get('dfrom')), dto=_iso_or_none(q.get('dto')),
            q=(q.get('q') or '').strip() or None,
            sort=q.get('sort', 'date_desc'), limit=10000, offset=0
        )
    finally:
        db.close()

    wb = Workbook()
    ws = wb.active
    ws.title = "Отзывы"
    headers = ["Площадка", "Отель", "Автор", "Рейтинг", "Дата", "Текст отзыва", "Ответ отеля"]
    ws.append(headers)
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="0D9488", end_color="0D9488", fill_type="solid")
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")

    for item in res['items']:
        ws.append([
            item.get('platform', ''), item.get('hotel', ''), item.get('name', ''),
            item.get('rating', 0), item.get('dateText', ''), item.get('text', ''), item.get('answer', '')
        ])

    ws.column_dimensions['A'].width = 15
    ws.column_dimensions['B'].width = 25
    ws.column_dimensions['C'].width = 20
    ws.column_dimensions['D'].width = 10
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 80
    ws.column_dimensions['G'].width = 80

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return web.Response(
        body=output.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=stayscore_export.xlsx"}
    )


async def handle_export_csv(r):
    q = r.query
    hotels = [h for h in q.getall('hotel', []) if h]
    platforms = [p for p in q.getall('platform', []) if p] if 'platform' in q else None
    quality = [x for x in q.getall('quality', []) if x in ('bad', 'mid', 'good')] if 'quality' in q else None

    db = Database()
    try:
        res = db.query_reviews(
            user_id=r['user_id'], hotels=hotels or None, platforms=platforms, quality=quality,
            dfrom=_iso_or_none(q.get('dfrom')), dto=_iso_or_none(q.get('dto')),
            q=(q.get('q') or '').strip() or None,
            sort=q.get('sort', 'date_desc'), limit=10000, offset=0
        )
    finally:
        db.close()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=';', quoting=csv.QUOTE_MINIMAL)
    writer.writerow(["Площадка", "Отель", "Автор", "Рейтинг", "Дата", "Текст отзыва", "Ответ отеля"])
    for item in res['items']:
        writer.writerow([
            item.get('platform', ''), item.get('hotel', ''), item.get('name', ''),
            item.get('rating', 0), item.get('dateText', ''),
            (item.get('text') or '').replace('\n', ' '), (item.get('answer') or '').replace('\n', ' ')
        ])

    csv_data = output.getvalue().encode('utf-8-sig')
    return web.Response(
        body=csv_data,
        content_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=stayscore_sheets.csv"}
    )


async def handle_facets(r):
    db = Database()
    try:
        res = db.facets(r['user_id'])
    finally:
        db.close()
    return web.json_response(res)


async def handle_data(r):
    return web.json_response([])


async def handle_all_db(r):
    db = Database()
    try:
        res = db.load_from_db(r['user_id'])
    finally:
        db.close()
    return web.json_response(res)


async def handle_db_stats(r):
    db = Database()
    try:
        res = db.get_stats(r['user_id'])
    finally:
        db.close()
    return web.json_response(res)


async def handle_changelog_api(r):
    db = Database()
    try:
        res = db.get_changelog()
    finally:
        db.close()
    return web.json_response(res)


def register_data_routes(app: web.Application):
    app.router.add_get('/', handle_index)
    app.router.add_get('/tariffs', handle_tariffs)
    app.router.add_get('/changelog', handle_changelog_page)
    app.router.add_get('/links', handle_links_page)
    app.router.add_get('/login', handle_login_page)
    app.router.add_get('/paywall', handle_paywall_page)
    app.router.add_get('/admin', handle_admin_page)
    app.router.add_get('/guide', handle_instruction_page)
    app.router.add_get('/instruction', handle_instruction_page)
    app.router.add_get('/base', handle_base)

    app.router.add_get('/hotels', handle_hotels)
    app.router.add_post('/hotels/add', handle_add_hotel)
    app.router.add_post('/hotels/delete', handle_delete_hotel)

    app.router.add_get('/data', handle_data)
    app.router.add_get('/all_db', handle_all_db)
    app.router.add_get('/reviews', handle_reviews)
    app.router.add_get('/export_excel', handle_export_excel)
    app.router.add_get('/export_csv', handle_export_csv)
    app.router.add_get('/facets', handle_facets)
    app.router.add_get('/db_stats', handle_db_stats)
    app.router.add_get('/api/changelog', handle_changelog_api)