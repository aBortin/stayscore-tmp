# trip_runner.py
# Твой рабочий скрипт Trip.com + поддержка прокси + сохранение в JSON
# Запуск: py trip_runner.py <url> <hotel_name> <date_from> <date_to>

import asyncio
import json
import os
import re
import sys
import random
from datetime import date, datetime
from playwright.async_api import async_playwright

# ===== КОНФИГУРАЦИЯ =====
TRIP_LOGIN = "dimaperstnov@gmail.com"
TRIP_PASS = "moto_fox228"

ROOT = os.path.dirname(os.path.abspath(__file__))
COOKIES_FILE = os.path.join(ROOT, "data", "tripcom_cookies.json")
LEARNED_FILE = os.path.join(ROOT, "data", "trip_learned.json")
OUT_FILE = os.path.join(ROOT, "data", "trip_reviews.json")
PROXIES_FILE = os.path.join(ROOT, "config", "proxies.json")

CURRENT_YEAR = datetime.now().year

MONTHS_RU = {'января': 1, 'февраля': 2, 'марта': 3, 'апреля': 4, 'мая': 5, 'июня': 6,
             'июля': 7, 'августа': 8, 'сентября': 9, 'октября': 10, 'ноября': 11, 'декабря': 12}


def parse_human_date(text):
    if not text: return None
    match = re.search(r'(\d{1,2})\s+([а-я]+)\s+(\d{4})', text.lower())
    if match:
        day, month_str, year = int(match.group(1)), match.group(2), int(match.group(3))
        month_num = MONTHS_RU.get(month_str)
        if month_num:
            try: return date(year, month_num, day)
            except: pass
    match_no_year = re.search(r'(\d{1,2})\s+([а-я]+)', text.lower())
    if match_no_year:
        day, month_str = int(match_no_year.group(1)), match_no_year.group(2)
        month_num = MONTHS_RU.get(month_str)
        if month_num:
            try: return date(CURRENT_YEAR, month_num, day)
            except: pass
    return None


def load_json_file(filename):
    if os.path.exists(filename):
        try:
            with open(filename, 'r', encoding='utf-8') as f:
                return json.load(f)
        except: pass
    return {}


def save_json_file(filename, data):
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    with open(filename, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ===== ПРОКСИ =====
def load_proxies():
    try:
        with open(PROXIES_FILE, 'r', encoding='utf-8') as f:
            proxies = json.load(f)
            if not proxies or (len(proxies) > 0 and proxies[0].get('server', '').startswith('http://YOUR')):
                return []
            return proxies
    except FileNotFoundError:
        return []


def pick_proxy():
    proxies = load_proxies()
    if not proxies:
        return None
    return random.choice(proxies)


async def load_cookies(context):
    cookies = load_json_file(COOKIES_FILE)
    if cookies:
        await context.add_cookies(cookies)
        return True
    return False


async def save_cookies(context):
    cookies = await context.cookies()
    save_json_file(COOKIES_FILE, cookies)


async def type_like_human(element, text, delay_min=0.03, delay_max=0.08):
    await element.focus()
    for char in text:
        await element.type(char, delay=random.uniform(delay_min, delay_max))
    await asyncio.sleep(0.2)


# ===== АВТОРИЗАЦИЯ =====
async def handle_login(page):
    try:
        if await page.is_visible('div.user-avatar, span.user-name', timeout=1000):
            print("   ✅ Уже залогинен"); return True
    except: pass

    try:
        email_input = await page.wait_for_selector('input[placeholder*="почты"], input[type="email"]', timeout=2000)
        print("   🔐 Быстрый вход...")
        await email_input.click(); await email_input.fill('')
        await type_like_human(email_input, TRIP_LOGIN)

        try:
            btn = page.locator('button:has-text("Продолжить"), button:has-text("Далее")').first
            if await btn.is_visible(timeout=1000): await btn.click()
            else: await email_input.press("Enter")
        except: await email_input.press("Enter")

        await asyncio.sleep(1.5)

        try:
            link = page.locator('span:has-text("Войти с помощью пароля"), a:has-text("пароля")').first
            if await link.is_visible(timeout=1500):
                await link.click(); await asyncio.sleep(1)
        except: pass

        pass_input = await page.wait_for_selector('input[type="password"]', timeout=3000)
        await pass_input.click(); await pass_input.fill('')
        await type_like_human(pass_input, TRIP_PASS)

        try:
            btn = page.locator('button:has-text("Войти")').first
            if await btn.is_visible(timeout=1500): await btn.click()
            else: await pass_input.press("Enter")
        except: await pass_input.press("Enter")

        await asyncio.sleep(2)
        if await page.is_visible('div.user-avatar, span.user-name', timeout=2000):
            await save_cookies(page.context); print("   ✅ Вход выполнен"); return True
        print("   ⚠️ Не удалось войти быстро, продолжаю как гость"); return False
    except:
        return False


# ===== ПАРСЕР ОТЗЫВОВ =====
async def collect_reviews_manual(page, dfrom, dto):
    print("   🕷️ Парсинг отзывов (Умная остановка + Даты + Ответы)...")
    reviews = []
    learned = load_json_file(LEARNED_FILE)
    found_reviews = {}
    current_page = 1
    max_pages = 50
    prev_count = 0

    print("       Открываю отзывы...")
    clicked = False
    if learned.get('review_btn_selector'):
        try:
            btn = page.locator(learned['review_btn_selector']).first
            if await btn.is_visible(timeout=1500):
                await btn.click(); clicked = True
        except: pass
    if not clicked:
        try:
            review_btn = page.locator('[role="button"]').filter(has_text=re.compile(r"отзыв", re.IGNORECASE)).first
            if await review_btn.is_visible(timeout=2000):
                box = await review_btn.bounding_box()
                if box:
                    await page.mouse.click(box['x']+box['width']/2, box['y']+box['height']/2)
                    clicked = True; learned['review_btn_selector'] = 'button:has-text("Все отзывы")'
        except: pass
    if not clicked and learned.get('review_btn_coords'):
        try:
            await page.mouse.click(*learned['review_btn_coords']); clicked = True
        except: pass
    if not clicked:
        print("      ❌ Не смог открыть отзывы"); return reviews

    print("       Жду модалку...")
    try: await page.wait_for_selector('text="Отзывы гостей"', timeout=8000)
    except: print("      ⚠️ Модалка не появилась, но пробую парсить...")
    await asyncio.sleep(1)

    print("       Сортировка...")
    sort_success = False
    if learned.get('sort_btn_selector') and learned.get('sort_option_selector'):
        try:
            btn = page.locator(learned['sort_btn_selector']).first
            if await btn.is_visible(timeout=1500):
                await btn.click(); await asyncio.sleep(0.8)
                opt = page.locator(learned['sort_option_selector']).first
                if await opt.is_visible(timeout=1500):
                    await opt.click(); sort_success = True
        except: pass
    if not sort_success:
        try:
            sort_btn = page.locator('text="Наиболее подходящие"').first
            if await sort_btn.is_visible(timeout=2000):
                await sort_btn.click(); await asyncio.sleep(0.8)
                new_opt = page.locator('li:has-text("Самые новые"), text="Самые новые"').first
                if await new_opt.is_visible(timeout=2000):
                    await new_opt.click(); sort_success = True
                    learned['sort_btn_selector'] = 'text="Наиболее подходящие"'
                    learned['sort_option_selector'] = 'li:has-text("Самые новые")'
                else:
                    await page.mouse.click(350, 440); sort_success = True
                    learned['sort_option_selector'] = 'coords:350,440'
        except: pass
    save_json_file(LEARNED_FILE, learned)
    await asyncio.sleep(1.5)

    while current_page <= max_pages:
        print(f"       Страница {current_page}...")

        for _ in range(3):
            await page.keyboard.press('PageDown')
            await asyncio.sleep(random.uniform(0.8, 1.2))

        batch = await page.evaluate(r"""() => {
            const out = [];
            let blocks = document.querySelectorAll('[data-exposure*="writingid"]');
            if (blocks.length === 0) {
                const allDivs = Array.from(document.querySelectorAll('div'));
                blocks = allDivs.filter(div => div.innerText.includes('Опубликован') && div.innerText.length > 100);
            }
            for (const block of blocks) {
                const fullText = block.innerText;
                let name = 'Гость';
                const nm = fullText.match(/^(Гость|Анонимный|[A-Z][a-z]+\s[A-Z][a-z]+)/m);
                if (nm) name = nm[1];
                let rating = 0;
                const rm = fullText.match(/(\d+[.,]\d+)\s*\/\s*10/);
                if (rm) rating = parseFloat(rm[1].replace(',', '.'));
                let dateText = '';
                const dm = fullText.match(/(?:Опубликован|Published)\s+(.+?)(?:\.|\n)/);
                if (dm) dateText = dm[1].trim();
                let answer = '';
                const ansMatch = fullText.match(/Ответ от объекта размещения:[\s\S]*?(?=\n\n|$)/i);
                if (ansMatch) answer = ansMatch[0].replace('Ответ от объекта размещения:', '').trim();
                let cleanText = fullText
                    .replace(/Ответ от объекта размещения:[\s\S]*/i, '')
                    .replace(/Развернуть|Полезно/g, '')
                    .replace(name, '').replace(dateText, '')
                    .replace(/\d+[.,]\d+\s*\/\s*10/, '')
                    .replace(/Превосходно|Замечательно|Очень хорошо|Хорошо/g, '')
                    .replace(/Участник уровня \w+/g, '')
                    .replace(/Проживал\(а\) в .+/g, '')
                    .replace(/Россия|Украина|Беларусь/g, '');
                const lines = cleanText.split('\n').map(l=>l.trim()).filter(l=>l.length>15);
                if (lines.length > 0) out.push({name, rating, dateText, text: lines[0], answer});
            }
            return out;
        }""")

        new_added = 0
        for r in batch:
            key = (r['name'], r['dateText'], r['text'][:50])
            if key not in found_reviews:
                d = parse_human_date(r['dateText'])
                if d and (d < dfrom or d > dto): continue
                clean_t = re.sub(r'\s+', ' ', r['text']).strip()
                if len(clean_t) >= 10:
                    found_reviews[key] = {
                        'platform': 'tripcom', 'name': r['name'], 'rating': r['rating'],
                        'text': clean_t, 'parsed_date': d.isoformat() if d else '',
                        'answer': r['answer']
                    }
                    new_added += 1

        total_now = len(found_reviews)
        print(f"         Найдено: {len(batch)}, Новых: {new_added}, Всего: {total_now}")

        if total_now == prev_count and current_page > 1:
            print("       🛑 Отзывы закончились (дубликаты на новой странице)")
            break
        prev_count = total_now

        next_clicked = False
        await page.evaluate("""() => {
            const modal = document.querySelector('[role="dialog"], .modal, [class*="review"]');
            if (modal) modal.scrollTop = modal.scrollHeight;
        }""")
        await asyncio.sleep(1)

        try:
            next_num = str(current_page + 1)
            candidates = await page.locator(f'text="{next_num}"').all()
            if candidates:
                target = candidates[-1]
                if await target.is_visible(timeout=1000):
                    await target.click()
                    next_clicked = True
        except: pass

        if not next_clicked:
            try:
                arrows = await page.locator('[aria-label="Next"], i[class*="arrowRight"], svg[class*="arrow"]').all()
                if arrows:
                    await arrows[-1].click()
                    next_clicked = True
            except: pass

        if not next_clicked:
            print("         🆘 Аварийный клик (900, 750)")
            await page.mouse.click(900, 750)
            next_clicked = True

        if not next_clicked:
            print("       Больше страниц нет")
            break
        else:
            current_page += 1
            await asyncio.sleep(2)

    print(f"   ✅ Собрано: {len(found_reviews)} отзывов со всех страниц")
    return list(found_reviews.values())


# ===== ГЛАВНАЯ ФУНКЦИЯ =====
async def run(url, hotel_name, dfrom_str, dto_str):
    dfrom = date.fromisoformat(dfrom_str)
    dto = date.fromisoformat(dto_str)

    proxy = pick_proxy()
    if proxy:
        print(f"🌐 Прокси: {proxy.get('server')}")
    else:
        print("🌐 Работаем без прокси")

    async with async_playwright() as p:
        launch_kwargs = {"headless": False}
        if proxy:
            launch_kwargs["proxy"] = {
                "server": proxy.get("server"),
                "username": proxy.get("username"),
                "password": proxy.get("password"),
            }

        browser = await p.chromium.launch(**launch_kwargs)
        context = await browser.new_context(locale="ru-RU", viewport={"width": 1280, "height": 800})
        await load_cookies(context)
        page = await context.new_page()

        print(f"🌐 Открываю страницу...")
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except:
            print("   ⚠️ Таймаут domcontentloaded, открываю принудительно...")
            await page.goto(url, timeout=60000)

        print("    Закрываю календарь...")
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.5)

        success = await handle_login(page)
        if not success: print("⚠️ Работаем без авторизации.")

        cx = random.randint(400, 900)
        cy = random.randint(700, 780)
        await page.mouse.click(cx, cy)
        await asyncio.sleep(0.5)

        reviews = await collect_reviews_manual(page, dfrom, dto)

        for r in reviews:
            r['hotel'] = hotel_name

        save_json_file(OUT_FILE, reviews)
        print(f"\n💾 Сохранено в {OUT_FILE}: {len(reviews)} отзывов")

        await browser.close()


if __name__ == "__main__":
    if len(sys.argv) < 5:
        print("Usage: python trip_runner.py <url> <hotel_name> <date_from> <date_to>")
        sys.exit(1)
    url = sys.argv[1]
    hotel_name = sys.argv[2]
    dfrom = sys.argv[3]
    dto = sys.argv[4]
    asyncio.run(run(url, hotel_name, dfrom, dto))