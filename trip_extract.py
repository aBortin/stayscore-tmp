# trip_extract.py
# Достаёт отзывы Trip.com, зашитые в HTML в виде JSON (поля "ratingAll", "commentLevel" и т.д.).
# Не зависит от Playwright: на вход строка HTML, на выход список отзывов.
import html as _html
import json
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

KEY = "ratingAll"
_dec = json.JSONDecoder()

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

# Приоритетные ключи для даты публикации отзыва
F_PUB_DATE = [
    "publishdate", "postdate", "publishtime", "createtime",
    "commentdate", "reviewdate", "creationdate", "date",
]
# Запасные ключи (например, дата проживания), если дата публикации не найдена
F_STAY_DATE = [
    "checkindate", "checkoutdate", "staydate", "livedate", "traveldate",
]
F_TEXT = [
    "content", "commentcontent", "reviewcontent", "reviewtext",
    "comment", "text", "translatedcontent",
]
F_AUTHOR = [
    "nickname", "username", "usernickname", "displayname",
    "membername", "author",
]
F_ANSWER = [
    "hotelreply", "replycontent", "hotelresponse", "ownerreply",
    "responsecontent", "reply", "feedback",
]
F_ID = ["commentid", "reviewid", "id"]


def _objects_with_key(text: str, max_back: int = 300) -> List[Dict]:
    found, seen_starts = [], set()
    pat = '"' + KEY + '"'
    for m in re.finditer(re.escape(pat), text):
        pos = m.start()
        brace = text.rfind("{", 0, pos)
        tries = 0
        while brace != -1 and tries < max_back:
            try:
                obj, end = _dec.raw_decode(text, brace)
                if isinstance(obj, dict) and KEY in obj and end > pos:
                    if brace not in seen_starts:
                        seen_starts.add(brace)
                        found.append(obj)
                    break
            except ValueError:
                pass
            brace = text.rfind("{", 0, brace)
            tries += 1
    return found


def find_review_objects(html_text: str) -> List[Dict]:
    variants = [html_text]
    t = html_text
    if "&quot;" in t:
        t = _html.unescape(t)
        variants.append(t)
    for _ in range(2):
        if ('\\"' + KEY + '\\"') in t:
            t = t.replace('\\"', '"').replace("\\\\", "\\")
            variants.append(t)
        else:
            break

    best: List[Dict] = []
    for v in variants:
        if ('"' + KEY + '"') not in v:
            continue
        objs = _objects_with_key(v)
        if len(objs) > len(best):
            best = objs
    return best


def _walk_items(obj: Any, depth: int = 0) -> List[Tuple[str, Any]]:
    """Собирает плоский список (ключ_lower, значение) с ограничением глубины."""
    if depth > 4:
        return []
    acc: List[Tuple[str, Any]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            acc.append((str(k).lower(), v))
            if isinstance(v, (dict, list)):
                acc.extend(_walk_items(v, depth + 1))
    elif isinstance(obj, list):
        for v in obj[:20]:
            acc.extend(_walk_items(v, depth + 1))
    return acc


def _pick_from_pairs(pairs: List[Tuple[str, Any]], names: List[str], want=str) -> Any:
    for name in names:
        target = name.lower()
        for k, v in pairs:
            if k != target or v in (None, "", [], {}):
                continue
            if want is str and isinstance(v, (str, int, float)):
                return str(v)
            if want is any:
                return v
    return None


def parse_any_date(v: Any) -> Optional[date]:
    if v is None or v == "":
        return None

    # Число или строка из 10-13 цифр (timestamp в сек или мс)
    if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\d{10,13}", v.strip())):
        try:
            n = int(float(v))
            if n > 10**11:
                n //= 1000
            d = datetime.fromtimestamp(n, tz=timezone.utc).date()
            if 2000 <= d.year <= datetime.now(timezone.utc).year + 1:
                return d
        except (OverflowError, OSError, ValueError):
            return None

    s = str(v).strip()
    if not s:
        return None

    # /Date(1714176000000+0800)/
    m = re.search(r"/Date\((\d{10,13})", s)
    if m:
        return parse_any_date(m.group(1))

    # YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD
    m = re.search(r"\b(\d{4})[-./](\d{1,2})[-./](\d{1,2})\b", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    # DD.MM.YYYY / DD/MM/YYYY
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None

    low = s.lower()

    # Русский формат: "27 апреля 2026"
    m = re.search(r"\b(\d{1,2})\s+([а-яё]+)\s+(\d{4})\b", low)
    if m and m.group(2) in MONTHS_RU:
        try:
            return date(int(m.group(3)), MONTHS_RU[m.group(2)], int(m.group(1)))
        except ValueError:
            return None

    # Английский формат: "July 24, 2026" / "24 July 2026"
    m = re.search(r"\b([a-z]+)\s+(\d{1,2}),?\s+(\d{4})\b", low)
    if m and m.group(1) in MONTHS_EN:
        try:
            return date(int(m.group(3)), MONTHS_EN[m.group(1)], int(m.group(2)))
        except ValueError:
            return None

    m = re.search(r"\b(\d{1,2})\s+([a-z]+),?\s+(\d{4})\b", low)
    if m and m.group(2) in MONTHS_EN:
        try:
            return date(int(m.group(3)), MONTHS_EN[m.group(2)], int(m.group(1)))
        except ValueError:
            return None

    return None


def _normalize_rating(raw_val: Any) -> float:
    if raw_val is None:
        return 0.0
    try:
        val = float(str(raw_val).replace(",", ".").strip())
    except (TypeError, ValueError):
        return 0.0
    if val < 0:
        return 0.0
    # Если оценка задана по 100-балльной шкале (например, 90 / 100)
    if val > 10.0:
        val = round(val / 10.0, 1)
    return round(val, 1)


def normalize_review(obj: Dict, hotel_name: str = "") -> Dict:
    pairs = _walk_items(obj)

    text = _pick_from_pairs(pairs, F_TEXT, want=str) or ""
    answer = _pick_from_pairs(pairs, F_ANSWER, want=any)
    if isinstance(answer, (dict, list)):
        answer = ""
    answer_str = re.sub(r"\s+", " ", str(answer or "")).strip()

    raw_pub = _pick_from_pairs(pairs, F_PUB_DATE, want=any)
    d = parse_any_date(raw_pub)
    date_source = "published"
    raw_date = raw_pub

    if d is None:
        raw_stay = _pick_from_pairs(pairs, F_STAY_DATE, want=any)
        d_stay = parse_any_date(raw_stay)
        if d_stay is not None:
            d = d_stay
            raw_date = raw_stay
            date_source = "stayed"

    rating = _normalize_rating(obj.get(KEY))
    author = (_pick_from_pairs(pairs, F_AUTHOR, want=str) or "Гость").strip()
    rid = str(_pick_from_pairs(pairs, F_ID, want=str) or "").strip()

    clean_text = re.sub(r"\n{3,}", "\n\n", str(text)).strip()
    clean_text = re.sub(r"[ \t]+", " ", clean_text)

    return {
        "platform": "tripcom",
        "hotel": hotel_name,
        "name": author,
        "rating": rating,
        "text": clean_text,
        "answer": answer_str,
        "dateText": str(raw_date) if raw_date not in (None, "") else "",
        "parsed_date": d.isoformat() if d else "",
        "date_type": date_source,
        "_id": rid,
    }


def extract_trip_reviews(html_text: str, hotel_name: str = "") -> List[Dict]:
    out, seen = [], set()
    for obj in find_review_objects(html_text):
        r = normalize_review(obj, hotel_name)
        if not r["text"] and not (r["_id"] and r["parsed_date"]):
            continue
        key = r["_id"] or (r["name"], r["parsed_date"], r["text"][:50])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)

    out.sort(key=lambda r: r["parsed_date"] or "", reverse=True)
    for r in out:
        r.pop("_id", None)
    return out


def raw_samples(html_text: str, n: int = 3) -> List[Dict]:
    return find_review_objects(html_text)[:n]