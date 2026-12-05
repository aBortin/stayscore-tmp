python3 -c "import base64; b64 = '''IwlwcmludCgiaHR0cHM6Ly9zcGIuc3V0b2Nobi5ydS9ob3RlbHMvODY5NzMiKQ=='''; print('ready')" && cat << 'EOF' > /tmp/write_sut.py
import pathlib

SRC = r'''# parsers/sutochno.py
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
    return re.sub(r'\s+', ' ', (text or '').replace('\xa0', ' ')).strip()


def parse_review_date(raw_date: str) -> Optional[date]:
    m = DATE_FULL_RE.search(normalize_ws(raw_date).lower())
    if not m:
        return None
    month = MONTHS_RU.get(m.group(2))
    if not month:
        return None
    try:
        return date(int(m.group(3)), month, int(m.group(1)))
    except ValueError:
        return None


def clean_text(text: str) -> str:
    cleaned = normalize_ws(text)
    if not cleaned:
        return ''
    cleaned = re.sub(r'(Средняя оценка пользователя|Оценка пользователя)\s*:?\s*\d*[.,]?\d*', '', cleaned, flags=re.I)
    cleaned = re.sub(r'1\s+отзыв\s+о\s+проживании\s+со\s+средней\s+оценкой.*', '', cleaned, flags=re.I)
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

            for cookie_sel in ['button:has-text("Хорошо")', 'button:has-text("Принять")']:
                try:
                    cbtn = page.locator(cookie_sel).first
                    if await cbtn.is_visible(timeout=1000):
                        await cbtn.click()
                        await asyncio.sleep(0.4)
                except Exception:
                    pass

            comments = page.locator('#object-comments').first
            for _ in range(8):
                if await comments.is_visible(timeout=1000):
                    break
                await page.mouse.wheel(0, 1400)
                await asyncio.sleep(0.8)

            if not await comments.is_visible(timeout=6000):
                log(f"   ❌ Блок отзывов не найден ({page.url})")
                return []

            await comments.scroll_into_view_if_needed()
            await asyncio.sleep(1)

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

            card_sel = 'div.comment-wrapper.jsn-comments-list > div.media.media-comment[data-message-id]'

            for _ in range(40):
                count_before = await page.locator(card_sel).count()
                if count_before == 0:
                    break

                if sorted_newest:
                    last_txt = await page.locator(card_sel).nth(count_before - 1).inner_text()
                    last_dt = parse_review_date(last_txt)
                    if last_dt and last_dt < dfrom:
                        log(f"   🛑 Дошли до отзывов старше {dfrom} (всего карточек: {count_before})")
                        break

                clicked = False
                for btn_sel in [
                    'button.jsn-show-more-comments',
                    '#object-comments button:has-text("Показать ещё")',
                    '#object-comments button:has-text("Показать еще")'
                ]:
                    btn = page.locator(btn_sel).first
                    try:
                        if await btn.is_visible(timeout=1000):
                            await btn.scroll_into_view_if_needed()
                            await asyncio.sleep(0.3)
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
                        timeout=8000
                    )
                    await asyncio.sleep(0.5)
                except Exception:
                    break

            try:
                await page.evaluate("""() => {
                    document.querySelectorAll('.jsn-comments-list .show-more-str').forEach(el => {
                        try { el.click(); } catch (e) {}
                    });
                }""")
                await asyncio.sleep(0.4)
            except Exception:
                pass

            cards = await page.locator(card_sel).all()
            seen_ids = set()
            seen_dates = []

            for card in cards:
                item = await card.evaluate("""(el) => {
                    const norm = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
                    const msgId = el.getAttribute('data-message-id') || '';
                    const replyBox = el.querySelector(':scope > .media-body > .media.media-comment > .media-body, .media.media-comment .media-body');

                    let answerText = '';
                    if (replyBox) {
                        const rw = document.createTreeWalker(replyBox, NodeFilter.SHOW_TEXT, null);
                        const rParts = [];
                        let rn;
                        while ((rn = rw.nextNode())) {
                            const p = rn.parentElement;
                            if (!p || p.closest('.rating-dialog, .js-rating-dialog')) continue;
                            const t = norm(rn.nodeValue);
                            if (!t || /хозяин жилья/i.test(t) || /^Показать ещ[ёе]/i.test(t)) continue;
                            if (/1\\s+отзыв\\s+о\\s+проживании/i.test(t)) continue;
                            if (!rParts.includes(t)) rParts.push(t);
                        }
                        if (rParts.length > 1 && rParts[0].length < 60 && !/Уважаем/i.test(rParts[0])) {
                            rParts.shift();
                        }
                        answerText = rParts.join(' ');
                    }

                    const replyContainer = replyBox ? replyBox.closest('.media.media-comment') : null;
                    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null);
                    const rawNodes = [];
                    let node;
                    while ((node = walker.nextNode())) {
                        const parent = node.parentElement;
                        if (!parent) continue;
                        if (parent.closest('.rating-dialog, .js-rating-dialog, .comment-answer, .owner-answer')) continue;
                        if (replyContainer && replyContainer.contains(parent)) continue;
                        const t = norm(node.nodeValue);
                        if (t && t !== '-' && t !== '★') rawNodes.push(t);
                    }

                    let author = 'Гость';
                    let rating = 0.0;
                    let reviewDate = '';
                    let stayDate = '';
                    const bodyParts = [];

                    for (let i = 0; i < rawNodes.length; i++) {
                        const t = rawNodes[i];
                        if (/Пользователь предпоч[её]л скрыть свои данные/i.test(t)) {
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
                        if (/^(Двухместный|Трёхместный|Трехместный|Одноместный|Семейный|Люкс|Апартаменты|Номер)/i.test(t) && t.length < 70) {
                            continue;
                        }
                        if (i === 0 && author === 'Гость' && t.length < 40 && !/\\d/.test(t)) {
                            author = t;
                            continue;
                        }
                        if (t.length > 1) {
                            bodyParts.push(t);
                        }
                    }

                    return {
                        msgId,
                        author,
                        rating,
                        reviewDate,
                        stayDate,
                        text: bodyParts.join(' | '),
                        answer: answerText
                    };
                }""")

                msg_id = item.get('msgId') or ''
                if msg_id:
                    if msg_id in seen_ids:
                        continue
                    seen_ids.add(msg_id)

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

        return reviews
'''

pathlib.Path('/opt/stayscore/parsers/sutochno.py').write_text(SRC, encoding='utf-8')
print('WRITTEN /opt/stayscore/parsers/sutochno.py')
EOF
/opt/stayscore/venv/bin/python /tmp/write_sut.py