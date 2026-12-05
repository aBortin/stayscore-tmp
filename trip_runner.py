# trip_runner.py
# Trip.com: сбор отзывов + прокси + сохранение в JSON
import asyncio
import json
import os
import random
import re
import sys
from datetime import date, datetime, timedelta
from playwright.async_api import async_playwright

try:
    from trip_extract import extract_trip_reviews, parse_any_date, raw_samples
except Exception:
    extract_trip_reviews = None
    parse_any_date = None
    raw_samples = None

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

FIRST_JS = """() => {
    const b = document.querySelector('[data-exposure*="writingid"]');
    const el = b || document.querySelector('[role="dialog"]') || document.body;
    return (el.innerText || '').trim().slice(0, 120);
}"""

ROOT = os.path.dirname(os.path.abspath(__file__))
COOKIES_FILE = os.path.join(ROOT, "data", "tripcom_cookies.json")
LEARNED_FILE = os.path.join(ROOT, "data", "trip_learned.json")
OUT_FILE = os.path.join(ROOT, "data", "trip_reviews.json")
PROXIES_FILE = os.path.join(ROOT, "config", "proxies.json")
CREDS_FILE = os.path.join(ROOT, "config", "trip_credentials.json")

MONTHS_RU = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
MONTHS_EN = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def parse_human_date(text: str):
    if not text:
        return None
    if parse_any_date is not None:
        d = parse_any_date(text)
        if d:
            return d

    low = text.lower().strip()
    today = date.today()
    if "сегодня" in low or "today" in low:
        return today
    if "вчера" in low or "yesterday" in low:
        return today - timedelta(days=1)

    m = re.search(r"\b(\d{1,2})\s+([а-яё]+)\s+(\d{4})\b", low)
    if m and m.group(2) in MONTHS_RU:
        try:
            return date(int(m.group(3)), MONTHS_RU[m.group(2)], int(m.group(1)))
        except ValueError:
            pass

    # Формат без года ("24 июля") — подставляем текущий год, а если дата ушла в будущее, берём прошлый
    m_noyear = re.search(r"\b(\d{1,2})\s+([а-яё]+)\b", low)
    if m_noyear and m_noyear.group(2) in MONTHS_RU:
        day, mon = int(m_noyear.group(1)), MONTHS_RU[m_noyear.group(2)]
        yr = today.year
        try:
            cand = date(yr, mon, day)
            if cand > today + timedelta(days=2):
                cand = date(yr - 1, mon, day)
            return cand
        except ValueError:
            pass

    m_en = re.search(r"\b([a-z]+)\s+(\d{1,2}),?\s+(\d{4})\b", low)
    if m_en and m_en.group(1) in MONTHS_EN:
        try:
            return date(int(m_en.group(3)), MONTHS_EN[m_en.group(1)], int(m_en.group(2)))
        except ValueError:
            pass

    return None


def load_json_file(filename):
    if os.path.exists(filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_json_file(filename, data):
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


_cred = load_json_file(CREDS_FILE)
TRIP_LOGIN = os.getenv("TRIP_LOGIN") or _cred.get("login", "")
TRIP_PASS = os.getenv("TRIP_PASS") or _cred.get("password", "")


def load_proxies():
    try:
        with open(PROXIES_FILE, "r", encoding="utf-8") as f:
            proxies = json.load(f)
            if not proxies or (len(proxies) > 0 and proxies[0].get("server", "").startswith("http://YOUR")):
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


async def handle_login(page):
    try:
        if await page.is_visible("div.user-avatar, span.user-name", timeout=1000):
            print("   ✅ Уже залогинен")
            return True
    except Exception:
        pass

    if not TRIP_LOGIN or not TRIP_PASS:
        print("   ⚠️ Нет логина/пароля — работаю как гость")
        return False

    try:
        email_input = await page.wait_for_selector(
            'input[placeholder*="почты"], input[placeholder*="email"], input[type="email"]',
            timeout=2000,
        )
        print("   🔐 Быстрый вход...")
        await email_input.click()
        await email_input.fill("")
        await type_like_human(email_input, TRIP_LOGIN)

        try:
            btn = page.locator(
                'button:has-text("Продолжить"), button:has-text("Continue"), button:has-text("Далее"), button:has-text("Next")'
            ).first
            if await btn.is_visible(timeout=1000):
                await btn.click()
            else:
                await email_input.press("Enter")
        except Exception:
            await email_input.press("Enter")

        await asyncio.sleep(1.5)

        try:
            link = page.locator(
                'span:has-text("Войти с помощью пароля"), span:has-text("Sign in with password"), a:has-text("пароля")'
            ).first
            if await link.is_visible(timeout=1500):
                await link.click()
                await asyncio.sleep(1)
        except Exception:
            pass

        pass_input = await page.wait_for_selector('input[type="password"]', timeout=3000)
        await pass_input.click()
        await pass_input.fill("")
        await type_like_human(pass_input, TRIP_PASS)

        try:
            btn = page.locator('button:has-text("Войти"), button:has-text("Sign in")').first
            if await btn.is_visible(timeout=1500):
                await btn.click()
            else:
                await pass_input.press("Enter")
        except Exception:
            await pass_input.press("Enter")

        await asyncio.sleep(2)
        if await page.is_visible("div.user-avatar, span.user-name", timeout=2000):
            await save_cookies(page.context)
            print("   ✅ Вход выполнен")
            return True
        print("   ⚠️ Не удалось войти быстро, продолжаю как гость")
        return False
    except Exception:
        return False


async def apply_sort_newest(page):
    for trig_sel in ("text=/Наиболее подходящие/", "text=/Most relevant/", "text=/Сортировать/", "text=/Sort by/"):
        try:
            trig = page.locator(trig_sel).first
            await trig.scroll_into_view_if_needed(timeout=3000)
            await trig.click(timeout=3000)
            await asyncio.sleep(1)

            for opt_sel in ('li:has-text("Самые новые")', 'li:has-text("Most Recent")'):
                opt = page.locator(opt_sel).first
                if await opt.is_visible(timeout=1000):
                    await opt.click(timeout=3000)
                    await asyncio.sleep(2.5)
                    ok = await page.evaluate("() => /Самые новые|Most Recent/.test(document.body.innerText)")
                    if ok:
                        return True
            print("       ⚠️ Клик прошел, но заголовок не изменился")
        except Exception:
            try:
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.5)
            except Exception:
                pass
    return False


async def collect_reviews_manual(page, dfrom, dto):
    print("   🕷️ Парсинг отзывов (фильтр по датам + ответы)...")
    learned = load_json_file(LEARNED_FILE)
    found_reviews = {}
    current_page = 1
    max_pages = 50
    prev_sig = None
    no_date = 0
    stale_pages = 0

    print("       Открываю отзывы...")
    clicked = False
    if learned.get("review_btn_selector"):
        try:
            btn = page.locator(learned["review_btn_selector"]).first
            if await btn.is_visible(timeout=1500):
                await btn.click()
                clicked = True
        except Exception:
            pass
    if not clicked:
        try:
            review_btn = page.locator('[role="button"]').filter(has_text=re.compile(r"отзыв|review", re.IGNORECASE)).first
            if await review_btn.is_visible(timeout=2000):
                box = await review_btn.bounding_box()
                if box:
                    await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    clicked = True
        except Exception:
            pass
    if not clicked and learned.get("review_btn_coords"):
        try:
            await page.mouse.click(*learned["review_btn_coords"])
            clicked = True
        except Exception:
            pass
    if not clicked:
        print("      ❌ Не смог открыть отзывы")
        return []

    print("       Жду модалку...")
    try:
        await page.wait_for_selector('text="Отзывы гостей", text="Guest Reviews"', timeout=8000)
    except Exception:
        print("      ⚠️ Модалка не появилась, но пробую парсить...")
    await asyncio.sleep(1)

    print("       Сортировка...")
    sort_success = await apply_sort_newest(page)
    print(f"       Сортировка по новизне: {'применена' if sort_success else 'НЕ применена'}")
    await asyncio.sleep(1.5)

    while current_page <= max_pages:
        print(f"       Страница {current_page}...")

        for _ in range(3):
            await page.keyboard.press("PageDown")
            await asyncio.sleep(random.uniform(0.8, 1.2))

        batch = await page.evaluate(r"""() => {
            const out = [];
            let blocks = document.querySelectorAll('[data-exposure*="writingid"]');
            if (blocks.length === 0) {
                const allDivs = Array.from(document.querySelectorAll('div'));
                blocks = allDivs.filter(div =>
                    (div.innerText.includes('Опубликован') || div.innerText.includes('Posted') || div.innerText.includes('Проживал')) &&
                    div.innerText.length > 100
                );
            }

            for (const block of blocks) {
                const fullText = block.innerText || '';
                const lines = fullText.split('\n').map(l => l.trim()).filter(l => l.length > 0);

                let name = 'Гость';
                for (let i = 0; i < Math.min(lines.length, 6); i++) {
                    const line = lines[i];
                    if (line.length > 1 && !/^(Россия|Китай|Казахстан|Украина|Беларусь|Russia|China|Platinum|Gold|Silver|Семья|Пара|Бизнес|Один|Family|Couple|Solo|Business|Участник уровня|tier member|Опубликован|Posted|Проживал|Stayed)/i.test(line)) {
                        if (!/\d/.test(line)) {
                            name = line;
                            break;
                        }
                    }
                }

                let rating = 0;
                const rm = fullText.match(/(\d+(?:[.,]\d+)?)\s*(?:\/\s*10|\/\s*5|\n)/);
                if (rm) rating = parseFloat(rm[1].replace(',', '.'));

                let dateText = '';
                const dmPub = fullText.match(/(?:Опубликован(?:о)?|Posted(?:\s+on)?)\s*[:\-]?\s*([^\n.]+)/i);
                const dmStay = fullText.match(/(?:Проживал(?:\(а\))?\s+в|Stayed\s+in)\s*[:\-]?\s*([^\n.]+)/i);
                if (dmPub) {
                    dateText = dmPub[1].trim();
                } else if (dmStay) {
                    dateText = dmStay[1].trim();
                }

                let answer = '';
                const ansMatch = fullText.match(/(?:Ответ от объекта размещения:|Response from Property:)[\s\S]*?(?=\n\n|$)/i);
                if (ansMatch) {
                    answer = ansMatch[0].replace(/^(?:Ответ от объекта размещения:|Response from Property:)/i, '').trim();
                }

                let cleanText = fullText
                    .replace(/(?:Ответ от объекта размещения:|Response from Property:)[\s\S]*/i, '')
                    .replace(/(Развернуть|Полезно|Show More|Helpful|Original Text|Translate|Report translation issue|Translation provided by \w+|Hide|Скрыть)/gi, '')
                    .replace(name, '')
                    .replace(/\d+(?:[.,]\d+)?\s*(?:\/\s*10|\/\s*5)/g, '')
                    .replace(/(Превосходно|Замечательно|Очень хорошо|Хорошо|Outstanding|Great|Excellent|Very Good)/gi, '')
                    .replace(/(Участник уровня|tier member)/gi, '')
                    .replace(/(?:Опубликован(?:о)?|Posted(?:\s+on)?)[^\n]*/gi, '')
                    .replace(/(?:Проживал(?:\(а\))?\s+в|Stayed\s+in)[^\n]*/gi, '')
                    .replace(/\d+\s+Reviews/gi, '');

                const textLines = cleanText.split('\n').map(l => l.trim()).filter(l => l.length > 15);
                if (textLines.length > 0) {
                    out.push({ name, rating, dateText, text: textLines[0], answer });
                }
            }
            return out;
        }""")

        if batch and current_page == 1:
            print("         Структура первого отзыва (для проверки):")
            sample_line = f"{batch[0].get('name', '')} | {batch[0].get('dateText', '')} | {batch[0].get('text', '')[:50]}"
            print("           |", sample_line[:90])

        new_added = 0
        page_dates = []
        for r in batch:
            d = parse_human_date(r["dateText"])
            if d:
                page_dates.append(d)
            else:
                no_date += 1

            key = (r["name"], r["dateText"], r["text"][:50])
            if key in found_reviews:
                continue
            if d and (d < dfrom or d > dto):
                continue
            clean_t = re.sub(r"\s+", " ", r["text"]).strip()
            if len(clean_t) >= 10:
                found_reviews[key] = {
                    "platform": "tripcom",
                    "name": r["name"],
                    "rating": r["rating"],
                    "text": clean_t,
                    "dateText": r["dateText"],
                    "parsed_date": d.isoformat() if d else "",
                    "answer": r["answer"],
                }
                new_added += 1

        print(f"         Найдено: {len(batch)}, в диапазоне новых: {new_added}, всего: {len(found_reviews)}")
        if batch:
            print(f"         Первый на странице: {batch[0]['name']} | {batch[0]['dateText']}")
        if page_dates:
            print(f"         Даты на странице: {min(page_dates)} … {max(page_dates)}")

        sig = tuple((r["name"], r["dateText"], r["text"][:30]) for r in batch[:3])
        if current_page > 1 and sig == prev_sig:
            print("       🛑 Страница не сменилась — отзывы закончились")
            break
        prev_sig = sig

        # Останавливаемся только если сортировка по новизне подтверждена и 2 страницы подряд все даты старше dfrom
        if sort_success and page_dates and max(page_dates) < dfrom:
            stale_pages += 1
            if stale_pages >= 2:
                print(f"       🛑 Даты на страницах стабильно старше {dfrom} — стоп")
                break
        else:
            stale_pages = 0

        next_clicked = False
        prev_first = await page.evaluate(FIRST_JS)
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
        except Exception:
            pass

        if not next_clicked:
            try:
                arrows = await page.locator('[aria-label="Next"], i[class*="arrowRight"], svg[class*="arrow"]').all()
                if arrows:
                    await arrows[-1].click()
                    next_clicked = True
            except Exception:
                pass

        if not next_clicked:
            print("         🆘 Аварийный клик (900, 750)")
            await page.mouse.click(900, 750)

        try:
            await page.wait_for_function(
                """(prev) => {
                    const b = document.querySelector('[data-exposure*="writingid"]');
                    const el = b || document.querySelector('[role="dialog"]') || document.body;
                    return (el.innerText || '').trim().slice(0, 120) !== prev;
                }""",
                arg=prev_first,
                timeout=10000,
            )
        except Exception:
            print("       🛑 Следующая страница не открылась за 10 сек — конец списка")
            break

        await asyncio.sleep(1.5)
        current_page += 1

    if no_date:
        print(f"   ⚠️ Дату не распознал у {no_date} карточек")
    print(f"   ✅ Собрано: {len(found_reviews)} отзывов")
    return list(found_reviews.values())


async def collect_from_html(page, resp, dfrom, dto):
    if extract_trip_reviews is None:
        return [], False

    sources = []
    try:
        if resp is not None:
            sources.append(("исходный HTML ответа сервера", await resp.text()))
    except Exception as e:
        print(f"   ⚠️ Не получил исходный HTML: {type(e).__name__}")
    try:
        sources.append(("HTML после загрузки страницы", await page.content()))
    except Exception:
        pass

    for label, html in sources:
        if not html:
            continue
        if "ratingAll" not in html:
            print(f"   ℹ️ {label}: слова ratingAll нет")
            continue
        items = extract_trip_reviews(html)
        print(f"   🔎 {label}: найдено отзывов в JSON: {len(items)}")

        os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
        try:
            with open(os.path.join(ROOT, "data", "trip_debug.html"), "w", encoding="utf-8") as f:
                f.write(html)
            if raw_samples:
                save_json_file(os.path.join(ROOT, "data", "trip_raw_sample.json"), raw_samples(html, 3))
        except Exception:
            pass

        if not items:
            continue

        dates = [r["parsed_date"] for r in items if r["parsed_date"]]
        undated = len(items) - len(dates)
        if undated:
            print(f"   ⚠️ У {undated} отзывов дату не распознал (посмотри data/trip_raw_sample.json)")
        covered = bool(dates) and min(dates) <= dfrom.isoformat()
        picked = [r for r in items if r["parsed_date"] and dfrom.isoformat() <= r["parsed_date"] <= dto.isoformat()]
        print(
            f"   📅 В периоде {dfrom} — {dto}: {len(picked)}; самый старый в HTML: {min(dates) if dates else '—'}"
            f"; период {'покрыт' if covered else 'НЕ покрыт (в HTML только часть отзывов)'}"
        )
        return picked, covered
    return [], False


async def run(url, hotel_name, dfrom_str, dto_str):
    dfrom = date.fromisoformat(dfrom_str)
    dto = date.fromisoformat(dto_str)
    if dfrom > dto:
        dfrom, dto = dto, dfrom

    proxy = pick_proxy()
    if proxy:
        print(f"🌐 Прокси: {proxy.get('server')}")
    else:
        print("🌐 Работаем без прокси")

    async with async_playwright() as p:
        launch_kwargs = {"headless": False}
        if proxy:
            px = {"server": proxy.get("server")}
            if proxy.get("username"):
                px["username"] = proxy.get("username")
                px["password"] = proxy.get("password", "")
            launch_kwargs["proxy"] = px

        browser = await p.chromium.launch(**launch_kwargs)
        context = await browser.new_context(locale="ru-RU", viewport={"width": 1280, "height": 800})
        await load_cookies(context)
        page = await context.new_page()

        url = url.replace("www.trip.com", "ru.trip.com")
        url = re.sub(r"locale=[a-zA-Z\-]+", "locale=ru-RU", url)
        if "locale=" not in url:
            url += ("&" if "?" in url else "?") + "locale=ru-RU"

        print("🌐 Открываю страницу (Русская версия)...")
        resp = None
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            print("   ⚠️ Таймаут, открываю принудительно...")
            resp = await page.goto(url, timeout=60000)

        print("    Закрываю календарь...")
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.5)

        success = await handle_login(page)
        if not success:
            print("⚠️ Работаем без авторизации.")

        cx = random.randint(400, 900)
        cy = random.randint(700, 780)
        await page.mouse.click(cx, cy)
        await asyncio.sleep(0.5)

        reviews, covered = await collect_from_html(page, resp, dfrom, dto)
        if not covered:
            if reviews:
                print("   ↪ Дочитываю остальное через окно отзывов...")
            else:
                print("   ↪ JSON не помог — собираю через окно отзывов")
            dom_reviews = await collect_reviews_manual(page, dfrom, dto)
            have = {re.sub(r"\s+", " ", r["text"]).strip().lower()[:60] for r in reviews}
            for r in dom_reviews:
                k = re.sub(r"\s+", " ", r["text"]).strip().lower()[:60]
                if k not in have:
                    reviews.append(r)
                    have.add(k)

        for r in reviews:
            r["hotel"] = hotel_name

        save_json_file(OUT_FILE, reviews)
        print(f"\n💾 Сохранено в {OUT_FILE}: {len(reviews)} отзывов")
        await browser.close()


if __name__ == "__main__":
    if len(sys.argv) < 5:
        print("Usage: python trip_runner.py <url> <hotel_name> <date_from> <date_to>")
        sys.exit(1)
    asyncio.run(run(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]))