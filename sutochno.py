# parsers/sutochno.py
import asyncio
import re
from datetime import date
from typing import List, Dict, Optional

from .base_parser import BaseParser
from core.browser import HumanBrowser
from core.logger import log

MONTHS_RU = {
    'января': 1, 'февраля': 2, 'марта': 3, 'апреля': 4,
    'мая': 5, 'июня': 6, 'июля': 7, 'августа': 8,
    'сентября': 9, 'октября': 10, 'ноября': 11, 'декабря': 12
}

DATE_FULL_RE = re.compile(r'(\d{1,2})\s+([а-яА-ЯёЁ]+)\s+(\d{4})')


def normalize_ws(text: str) -> str:
    if not text:
        return ""
    return re.sub(r'\s+', ' ', text.replace('\xa0', ' ')).strip()


def parse_review_date(raw_date: str) -> Optional[date]:
    cleaned = normalize_ws(raw_date).lower()
    m = DATE_FULL_RE.search(cleaned)
    if not m:
        return None
    day = int(m.group(1))
    month = MONTHS_RU.get(m.group(2))
    year = int(m.group(3))
    if not month:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def clean_text(text: str) -> str:
    cleaned = normalize_ws(text)
    if not cleaned:
        return ""
    cleaned = re.sub(r'(Средняя оценка пользователя|Оценка пользователя)\s*:?\s*\d*[.,]?\d*', '', cleaned, flags=re.I)
    cleaned = re.sub(r'Показать ещё\.{0,3}|Показать еще\.{0,3}', '', cleaned, flags=re.I)
    return normalize_ws(cleaned)


class SutochnoParser(BaseParser):
    async def collect_reviews(self, url: str, hotel_name: str, dfrom: date, dto: date) -> List[Dict]:
        log(f"▶ Суточно.py: {hotel_name}")
        browser = HumanBrowser("sutochno", proxy_config=self.proxy_config)
        ctx = None
        reviews: List[Dict] = []

        try:
            ctx = await browser.launch()
            page = await ctx.new_page()

            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(2)

            # Закрываем баннер куки, чтобы не перекрывал кнопку "Показать ещё"
            for cookie_sel in ['button:has-text("Хорошо")', 'button:has-text("Принять")']:
                try:
                    cbtn = page.locator(cookie_sel).first
                    if await cbtn.is_visible(timeout=1000):
                        await cbtn.click()
                        await asyncio.sleep(0.4)
                except Exception:
                    pass

            comments = page.locator('#object-comments').first
            for _ in range(6):
                if await comments.is_visible(timeout=1000):
                    break
                await page.mouse.wheel(0, 1200)
                await asyncio.sleep(0.8)

            if not await comments.is_visible(timeout=6000):
                log(f"   ❌ Блок отзывов не найден ({page.url})")
                return []

            await comments.scroll_into_view_if_needed()
            await asyncio.sleep(1)

            # Сортировка: Сначала новые
            sorted_newest = False
            try:
                if await page.locator('#sort-comments').count() > 0:
                    sorted_newest = await page.evaluate("""() => {
                        const sel = document.querySelector('#sort-comments');
                        if (!sel) return false;
                        for (let i = 0; i < sel.options.length; i++) {
                            const txt = (sel.options[i].text || '').toLowerCase();
                            if (txt.includes('новые') || sel.options[i].value === 'date_desc') {
                                sel.selectedIndex = i;
                                sel.dispatchEvent(new Event('change', { bubbles: true }));
                                return true;
                            }
                        }
                        return false;
                    }""")
                    if sorted_newest:
                        log("   📊 Сортировка: Сначала новые")
                        await asyncio.sleep(2)
            except Exception as e:
                log(f"   ⚠️ Сортировка не применена: {e}")

            card_sel = 'div.jsn-comments-list > div.media-comment'

            # Кликаем "Показать ещё -5 отзывов" / "Показать ещё ..."
            for _ in range(30):
                count_before = await page.locator(card_sel).count()
                if count_before == 0:
                    break

                if sorted_newest:
                    last_card_text = await page.locator(card_sel).nth(count_before - 1).inner_text()
                    last_dt = parse_review_date(last_card_text)
                    if last_dt and last_dt < dfrom:
                        log(f"   🛑 Дошли до отзывов старше {dfrom} (всего карточек: {count_before})")
                        break

                clicked = False
                for btn_sel in [
                    '#object-comments button:has-text("Показать ещё")',
                    '#object-comments button:has-text("Показать еще")',
                    'button.jsn-show-more-comments',
                    'a.jsn-show-more-comments',
                    'div.comments-more button'
                ]:
                    btn = page.locator(btn_sel).first
                    try:
                        if await btn.is_visible(timeout=1000):
                            await btn.scroll_into_view_if_needed()
                            try:
                                await btn.click(timeout=3000)
                            except Exception:
                                await btn.evaluate("el => el.click()")
                            clicked = True
                            break
                    except Exception:
                        continue

                if not clicked:
                    log(f"   🛑 Больше отзывов нет (всего карточек: {count_before})")
                    break

                try:
                    await page.wait_for_function(
                        f"document.querySelectorAll('{card_sel}').length > {count_before}",
                        timeout=7000
                    )
                except Exception:
                    after = await page.locator(card_sel).count()
                    log(f"   🛑 Больше отзывов нет (всего карточек: {after})")
                    break

            cards = await page.locator(card_sel).all()
            seen_dates: List[str] = []

            for card in cards:
                item = await card.evaluate("""(el) => {
                    const norm = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();

                    // Берём только листовые текстовые узлы карточки (без вложенного блока ответа хозяина)
                    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null);
                    const rawNodes = [];
                    let node;
                    while ((node = walker.nextNode())) {
                        const parent = node.parentElement;
                        if (!parent) continue;
                        if (parent.closest('.comment-answer, .owner-answer')) continue;
                        const t = norm(node.nodeValue);
                        if (t && t !== '-' && t !== '★') rawNodes.push(t);
                    }

                    // Если есть блок ответа хозяина внутри карточки, отрезаем всё начиная с "хозяин жилья"
                    const ownerIdx = rawNodes.findIndex(t => /хозяин жилья/i.test(t));
                    const answerNodes = ownerIdx >= 0 ? rawNodes.slice(ownerIdx + 1) : [];
                    const mainNodes = ownerIdx >= 0 ? rawNodes.slice(0, ownerIdx) : rawNodes;

                    let author = 'Гость';
                    let rating = 0.0;
                    let reviewDate = '';
                    let stayDate = '';
                    const bodyParts = [];

                    for (let i = 0; i < mainNodes.length; i++) {
                        const t = mainNodes[i];

                        if (/Пользователь предпочёл скрыть свои данные/i.test(t)) {
                            author = 'Гость (скрыто)';
                            continue;
                        }
                        if (!reviewDate && /^\\d{1,2}\\s+[а-яА-ЯёЁ]+\\s+\\d{4}$/.test(t)) {
                            reviewDate = t;
                            continue;
                        }
                        if (!stayDate && /^[а-яА-ЯёЁ]+\\s+\\d{4}$/.test(t)) {
                            stayDate = t;
                            continue;
                        }
                        if (rating === 0.0 && /^\\d+[.,]\\d+$/.test(t)) {
                            rating = parseFloat(t.replace(',', '.'));
                            continue;
                        }
                        if (/^Средняя оценка пользователя/i.test(t) || /^Показать ещ[ёе]/i.test(t)) {
                            continue;
                        }
                        // Тип номера (обычно в конце перед ответом хозяина)
                        if (/^(Двухместный|Трёхместный|Трехместный|Одноместный|Семейный|Люкс|Апартаменты|Номер)/i.test(t) && t.length < 70) {
                            continue;
                        }
                        // Имя автора идёт самым первым в карточке
                        if (i === 0 && author === 'Гость' && t.length < 40 && !/\\d/.test(t)) {
                            author = t;
                            continue;
                        }
                        // Если перед "хозяин жилья" шло название отеля — не включаем его в текст отзыва
                        if (ownerIdx >= 0 && i === ownerIdx - 1) {
                            continue;
                        }

                        if (t.length > 1) {
                            bodyParts.push(t);
                        }
                    }

                    const answerText = answerNodes
                        .filter(t => !/^Показать ещ[ёе]/i.test(t))
                        .join(' ');

                    return {
                        author,
                        rating,
                        reviewDate,
                        stayDate,
                        text: bodyParts.join(' | '),
                        answer: answerText
                    };
                }""")

                parsed_dt = parse_review_date(item.get('reviewDate', ''))
                if parsed_dt:
                    seen_dates.append(parsed_dt.isoformat())

                if not parsed_dt or parsed_dt < dfrom or parsed_dt > dto:
                    continue

                body_text = clean_text(item.get('text', ''))
                rating_val = round(float(item.get('rating') or 0.0), 1)
                stay_str = normalize_ws(item.get('stayDate', ''))
                answer_str = clean_text(item.get('answer', ''))

                if not body_text and rating_val <= 0:
                    continue

                final_text = f"[Проживание: {stay_str}] {body_text}".strip() if stay_str else body_text
                reviews.append({
                    'platform': 'sutochno',
                    'hotel': hotel_name,
                    'name': normalize_ws(item.get('author') or 'Гость'),
                    'rating': rating_val,
                    'text': final_text,
                    'answer': answer_str,
                    'dateText': item.get('reviewDate', ''),
                    'parsed_date': parsed_dt.isoformat()
                })

            if seen_dates:
                log(f"   🗓 Даты на странице: от {max(seen_dates)} до {min(seen_dates)} (нужно: {dfrom} .. {dto})")
            log(f"✅ Суточно: +{len(reviews)} отзывов")

        except Exception as e:
            log(f"   ❌ Ошибка Суточно: {e}")
        finally:
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    pass

        return reviewsp: Connection closed


