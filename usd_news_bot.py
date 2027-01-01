#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
usd_news_bot.py — ارسال خودکار اخبار دلار (بازار فارکس) به کانال تلگرام

- بدون هیچ کتابخانه‌ی اضافه‌ای کار می‌کند (فقط پایتون ۳.۸ به بالا)
- منابع: ForexLive، Investing.com، فدرال‌رزرو، WSJ، CNBC
  (+ خلاصه‌ی روزانه‌ی تقویم اقتصادی دلار از ForexFactory به‌صورت اختیاری)
- خبرهای تکراری را با فایل seen.json تشخیص می‌دهد و هر خبر را فقط یک بار می‌فرستد

دستورها:
    python3 usd_news_bot.py                    اجرای دائمی (هر چند دقیقه یک بار چک می‌کند)
    python3 usd_news_bot.py --once             فقط یک بار چک کن و خارج شو
    python3 usd_news_bot.py --dry-run          فقط نمایش در ترمینال، بدون ارسال به تلگرام
    python3 usd_news_bot.py --test             ارسال پیام تست به کانال
    python3 usd_news_bot.py --send-existing    در اجرای اول هم خبرهای موجود ارسال شوند
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

try:  # برای کنسول ویندوز
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"


# ───────────────────────────── تنظیمات ─────────────────────────────

def _load_dotenv(path: Path) -> dict:
    """خواندن ساده‌ی فایل .env بدون نیاز به کتابخانه‌ی اضافه"""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except Exception:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        values[key] = val
    return values


_ENV = {**_load_dotenv(ENV_FILE), **os.environ}


def cfg(name: str, default: str = "") -> str:
    return str(_ENV.get(name, default)).strip()


TOKEN = cfg("TELEGRAM_BOT_TOKEN")
CHAT_ID = cfg("TELEGRAM_CHAT_ID")
POLL_INTERVAL_MINUTES = float(cfg("POLL_INTERVAL_MINUTES", "10") or 10)
MAX_ITEMS_PER_CYCLE = int(cfg("MAX_ITEMS_PER_CYCLE", "8") or 8)
MAX_AGE_HOURS = float(cfg("MAX_AGE_HOURS", "12") or 12)
SEND_DELAY_SECONDS = float(cfg("SEND_DELAY_SECONDS", "3") or 3)
CALENDAR_DIGEST = cfg("CALENDAR_DIGEST", "false").lower() in ("1", "true", "yes", "on")
CALENDAR_HOUR = int(cfg("CALENDAR_HOUR", "8") or 8)
ANALYZE = cfg("ANALYZE", "true").lower() in ("1", "true", "yes", "on")
TELEGRAM_API_BASE = cfg("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
STATE_FILE = Path(cfg("STATE_FILE")) if cfg("STATE_FILE") else BASE_DIR / "seen.json"

MAX_SEEN_KEYS = 4000  # حداکثر تعداد خبرهای به‌خاطر سپرده‌شده در seen.json

try:  # منطقه‌ی زمانی تهران
    from zoneinfo import ZoneInfo

    TEHRAN = ZoneInfo("Asia/Tehran")
except Exception:  # اگر tzdata نصب نبود
    TEHRAN = timezone(timedelta(hours=3, minutes=30), "Asia/Tehran")


# ─────────────────────────── منابع خبری ───────────────────────────
# ساختار هر آیتم: (نام نمایشی، آدرس فید، آیا حتماً کلیدواژه‌ی دلار لازم است؟)
# اگر فیدی را نمی‌خواهی، سطرش را حذف یا با # کامنت کن.
FEEDS = [
    ("ForexLive",            "https://www.forexlive.com/feed/news",                                        False),
    ("Investing.com · Forex", "https://www.investing.com/rss/news_1.rss",                                  False),
    ("Investing.com · Economy", "https://www.investing.com/rss/news_14.rss",                               True),
    ("Investing.com · Indicators", "https://www.investing.com/rss/news_95.rss",                            True),
    ("Federal Reserve",      "https://www.federalreserve.gov/feeds/press_monetary.xml",                    False),
    ("WSJ Markets",          "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",                True),
    ("CNBC",                 "https://www.cnbc.com/id/100003114/device/rss/rss.html",                      True),
]

FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# کلیدواژه‌هایی که یک خبر را «مرتبط با دلار» می‌کند (برای فیدهای عمومی مثل WSJ و CNBC)
DEFAULT_KEYWORDS = [
    r"\bdollars?\b", r"\bUSD\b", r"\bgreenback\b", r"\bDXY\b", r"dollar index",
    r"\bfed\b", r"\bfomc\b", r"\bpowell\b", r"federal reserve", r"federal open market",
    r"rate (?:cut|hike|decision)", r"interest rates?", r"monetary policy",
    r"\binflation\b", r"\bCPI\b", r"\bPCE\b", r"non-?farm", r"payrolls", r"\bNFP\b",
    r"jobless claims", r"\bGDP\b", r"treasury", r"\byields?\b",
    r"tariffs?", r"trade war", r"recession", r"intervention",
]

_user_kw = cfg("KEYWORDS")
if _user_kw:  # اگر در .env واژه‌های دلخواه دادی (با کاما جدا کن)
    KEYWORD_RE = re.compile(
        "|".join(re.escape(w.strip()) for w in _user_kw.split(",") if w.strip()),
        re.IGNORECASE,
    )
else:
    KEYWORD_RE = re.compile("|".join(DEFAULT_KEYWORDS), re.IGNORECASE)

# خبرهای «مهم» با 🔥 علامت‌گذاری می‌شوند
IMPORTANT_RE = re.compile(
    r"\b(fed|fomc|powell|federal reserve|federal open market|cpi|pce|non-?farm|payrolls|"
    r"nfp|rate cut|rate hike|rate decision|interest rate decision|intervention|recession|tariffs?)\b",
    re.IGNORECASE,
)


# ─────────────────────── تحلیل خودکار خبر ───────────────────────
# فهرست نشانهها: (الگوی regex، وزن، توضیح فارسی)
# وزن مثبت = نیروی تقویتکنندهی دلار، وزن منفی = تضعیفکنندهی دلار
# چون EURUSD یعنی «ارزش یورو به دلار»، تقویت دلار ⇒ فشار نزولی روی EURUSD و برعکس.
USD_SIGNALS = [
    # ── نشانههای تقویت دلار ──────────────────────────────────
    (r"\b(?:fed|fomc|rate|rates|interest rate)\b[^.]{0,24}\b(?:hike|hikes|hiked|raise|raises|raised|tighten\w*)\b"
     r"|\bhawkish\b|\bhike bets?\b|\bhigher[- ]for[- ]longer\b",
     2.0, "سیاست انقباضی فدرالرزرو (نرخ بهره بالاتر)"),
    (r"\binflation\b[^.]{0,24}\b(?:rise|rises|rose|rising|return\w*|accelerat\w*|jump\w*|hot|hotter|higher|sticky)\b"
     r"|\bcpi\b[^.]{0,24}\b(?:rise|rises|rose|rising|hotter|higher|beat\w*|jump\w*)\b"
     r"|\bhotter[- ]than[- ]expected\b|\binflation risks?\b[^.]{0,15}\bris\w+\b",
     1.5, "تورم بالاتر از انتظار (فشار برای نرخ بهره بیشتر)"),
    (r"\bbeats?\b|\bbeat (?:expectations?|forecasts?|estimates?)\b"
     r"|\b(?:stronger|better)[- ]than[- ]expected\b"
     r"|\bstrong (?:jobs|payrolls|data|gdp|retail|ism|pmi|economy)\b"
     r"|\btops? (?:expectations?|forecasts?|estimates?)\b",
     1.0, "دادههای اقتصادی قویتر از انتظار"),
    (r"\byields?\b[^.]{0,25}\b(?:rise|rises|rose|rising|surge\w*|jump\w*|climb\w*|higher|above)\b",
     1.0, "افزایش بازده اوراق خزانه آمریکا"),
    (r"\bdollars?\b[^.]{0,25}\b(?:rise|rises|rose|rising|gain\w*|climb\w*|jump\w*|strengthen\w*|rall\w*"
     r"|best (?:year|month|week|quarter|day|performance)|higher|firm\w*)\b"
     r"|\bgreenback\b[^.]{0,20}\b(?:rise|rises|rose|rising|gain\w*|climb\w*|jump\w*|strengthen\w*|firm\w*)\b"
     r"|\bdollar index\b[^.]{0,20}\b(?:rise|rises|rose|rising|higher|gain\w*)\b",
     2.0, "قدرت گرفتن دلار (طبق متن خبر)"),
    (r"\bjobless claims\b[^.]{0,20}\b(?:fall\w*|drop\w*|decline\w*|low|lowest)\b"
     r"|\bclaims\b[^.]{0,15}\b(?:fall\w*|drop\w*|decline\w*)\b",
     1.0, "کاهش تقاضای بیمه بیکاری (اشتغال قوی)"),
    (r"\b(?:safe[- ]haven|risk[- ]off|flight to safety|risk aversion)\b"
     r"|\bstocks\b[^.]{0,20}\b(?:fall|falls|fell|slide|slides|slid|plunge\w*|tumble\w*|drop\w*|sink\w*|lower|decline\w*)\b",
     1.0, "ریسکگریزی بازار (تقاضای امن برای دلار)"),

    # ── نشانههای تضعیف دلار ──────────────────────────────────
    (r"\b(?:fed|fomc|rate|rates|interest rate)\b[^.]{0,24}\b(?:cut|cuts|cutting|lower\w*|eas(?:e|es|ed|ing))\b"
     r"|\bdovish\b|\bcut bets?\b",
     2.0, "سیاست انبساطی فدرالرزرو (نرخ بهره پایینتر)"),
    (r"\binflation\b[^.]{0,24}\b(?:cool\w*|eas(?:e|es|ed|ing)|slow\w*|fall\w*|drop\w*|lower|moderat\w*)\b"
     r"|\bcpi\b[^.]{0,24}\b(?:cool\w*|eas(?:e|es|ed|ing)|slow\w*|fall\w*|drop\w*|lower|miss\w*)\b"
     r"|\bcooler[- ]than[- ]expected\b",
     1.5, "تورم پایینتر از انتظار"),
    (r"\bmisses?\b|\bmissed\b|\b(?:weaker|softer)[- ]than[- ]expected\b|\bdisappointing\b"
     r"|\bweak (?:jobs|payrolls|data|gdp|retail|ism|pmi|economy)\b",
     1.0, "دادههای اقتصادی ضعیفتر از انتظار"),
    (r"\byields?\b[^.]{0,25}\b(?:fall|falls|fell|drop|drops|dropped|slide|slides|slid|decline\w*|lower|slip\w*)\b",
     1.0, "کاهش بازده اوراق خزانه آمریکا"),
    (r"\bdollars?\b[^.]{0,25}\b(?:fall|falls|fell|drop|drops|dropped|weak\w*|slide|slides|slid|decline\w*"
     r"|slip\w*|lower|lose\w*|worst (?:year|month|week|quarter|day))\b"
     r"|\bgreenback\b[^.]{0,20}\b(?:fall\w*|drop\w*|weak\w*|slide|slides|slid|decline\w*|slip\w*)\b",
     2.0, "ضعیف شدن دلار (طبق متن خبر)"),
    (r"\bjobless claims\b[^.]{0,20}\b(?:rise|rises|rose|rising|climb\w*|jump\w*)\b"
     r"|\bclaims\b[^.]{0,15}\b(?:rise|rises|rose|climb\w*|jump\w*)\b",
     1.0, "افزایش تقاضای بیمه بیکاری (اشتغال ضعیف)"),
    (r"\b(?:risk[- ]on|risk appetite)\b"
     r"|\bstocks\b[^.]{0,20}\b(?:rally|rallies|rallied|rise|rises|rose|surge\w*|gain\w*|higher|climb\w*)\b",
     1.0, "افزایش ریسکپذیری (به ضرر دلار)"),
    (r"\brecession\b|\bde[- ]?dollarization\b|\bsell(?:ing)? (?:the )?dollars?\b",
     1.0, "نشانههای ضعف ساختاری / رکود"),
]
_USD_SIGNALS_C = [(re.compile(p, re.IGNORECASE), w, r) for p, w, r in USD_SIGNALS]


def analyze_news(it: dict) -> dict:
    """تحلیل ساده و خودکار متن خبر: اثر بر قدرت دلار و در نتیجه EURUSD"""
    text = (it.get("title", "") + ". " + (it.get("summary") or "")).lower()
    score = 0.0
    up_reasons: list[tuple[float, str]] = []
    down_reasons: list[tuple[float, str]] = []
    for rx, weight, reason in _USD_SIGNALS_C:
        if rx.search(text):
            score += weight
            (up_reasons if weight > 0 else down_reasons).append((weight, reason))

    if score >= 1:
        direction, reasons = "up", up_reasons
    elif score <= -1:
        direction, reasons = "down", down_reasons
    else:
        direction, reasons = "neutral", []

    reasons = list(dict.fromkeys(r for _, r in sorted(reasons, key=lambda x: -abs(x[0]))))[:2]
    mixed = direction == "neutral" and bool(up_reasons and down_reasons)
    return {"score": round(score, 1), "direction": direction, "reasons": reasons, "mixed": mixed}


def format_analysis(it: dict) -> str:
    a = analyze_news(it)
    lines = ["📊 <b>تحلیل خودکار خبر</b>"]
    if a["direction"] == "up":
        lines.append("• اثر بر دلار: 🔼 تقویت دلار")
        lines.append("• اثر بر EURUSD: 🔽 نزولی (فشار فروش)")
    elif a["direction"] == "down":
        lines.append("• اثر بر دلار: 🔽 تضعیف دلار")
        lines.append("• اثر بر EURUSD: 🔼 صعودی")
    else:
        note = " (نشانههای متناقض)" if a["mixed"] else ""
        lines.append(f"• اثر بر دلار: ➖ خنثی / نامشخص{note}")
        lines.append("• اثر بر EURUSD: ➖ جهت مشخصی ندارد")
    if a["reasons"]:
        lines.append("• نشانه‌ها: " + "، ".join(a["reasons"]))
    lines.append("⚠️ تحلیل ماشینیِ مبتنی بر واژه‌های خبر است؛ توصیه‌ی معاملاتی نیست.")
    return "\n".join(lines)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


# ─────────────────────────── ابزارهای کمکی ───────────────────────────

def http_get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml, application/json, */*;q=0.8",
            "Accept-Language": "en-US,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _local(tag: str) -> str:
    """نام تگ بدون namespace"""
    return tag.rsplit("}", 1)[-1]


def strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_date(raw) -> datetime | None:
    """پارس تاریخ‌های RFC822 (RSS) و ISO8601 (Atom) → datetime با تایم‌زون UTC"""
    if not raw:
        return None
    raw = str(raw).strip()
    dt = None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_feed(xml_bytes: bytes, source_name: str) -> list[dict]:
    """پارس فید RSS 2.0 / Atom → لیستی از آیتم‌ها"""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        # بعضی فیدها BOM دارند یا انکودینگ‌شان متفاوت است
        root = ET.fromstring(xml_bytes.decode("utf-8-sig", "replace"))

    items: list[dict] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        d = {
            "source": source_name,
            "title": "",
            "link": "",
            "summary": "",
            "guid": "",
            "published": None,
        }
        for ch in el:
            t = _local(ch.tag)
            if t == "title":
                d["title"] = strip_html(ch.text or "")
            elif t == "link":
                txt = (ch.text or "").strip()
                href = (ch.get("href") or "").strip()
                if href and (not txt or ch.get("rel") in (None, "alternate")):
                    d["link"] = d["link"] or href
                elif txt and not d["link"]:
                    d["link"] = txt
            elif t in ("description", "summary", "encoded"):
                cleaned = strip_html(ch.text or "")
                if t in ("description", "summary"):
                    if cleaned:
                        d["summary"] = cleaned
                elif cleaned and not d["summary"]:
                    d["summary"] = cleaned
            elif t in ("pubDate", "published", "updated", "date"):
                dt = parse_date(ch.text)
                if dt and (t in ("pubDate", "published") or d["published"] is None):
                    d["published"] = dt
            elif t in ("guid", "id"):
                d["guid"] = (ch.text or "").strip()
        if d["title"] and d["link"]:
            items.append(d)
    return items


def item_key(it: dict) -> str:
    """کلید یکتا برای جلوگیری از ارسال تکراری (بر اساس عنوان نرمال‌شده)"""
    norm = re.sub(r"[^a-z0-9]+", "", it.get("title", "").lower()) or it.get("link", "")
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


# ─────────────────────────── وضعیت (seen.json) ───────────────────────────

def load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("keys", [])
            return data
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"⚠️ فایل وضعیت خوانده نشد ({e})؛ از نو ساخته می‌شود.")
    return {"keys": []}


def save_state(state: dict) -> None:
    state["keys"] = state.get("keys", [])[-MAX_SEEN_KEYS:]
    try:
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"⚠️ ذخیره‌ی وضعیت ناموفق بود: {e}")


# ─────────────────────────── تلگرام ───────────────────────────

def _tg_call(payload: dict) -> dict:
    """فراخوانی sendMessage در Bot API"""
    url = f"{TELEGRAM_API_BASE}/bot{TOKEN}/sendMessage"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "error_code": e.code, "description": f"HTTP {e.code}"}
    except Exception as e:  # خطای شبکه
        return {"ok": False, "description": f"network error: {e}"}


def send_to_telegram(text: str) -> bool:
    """ارسال پیام به کانال؛ در برابر محدودیت نرخ و خطای HTML مقاوم است"""
    payload = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"}
    resp = _tg_call(payload)

    # محدودیت نرخ (۴۲۹): به اندازه‌ی retry_after صبر کن و دوباره بفرست
    if not resp.get("ok") and resp.get("error_code") == 429:
        wait = 5
        try:
            wait = int((resp.get("parameters") or {}).get("retry_after", 5) or 5)
        except Exception:
            pass
        wait = max(1, min(wait, 90))
        print(f"⏳ محدودیت نرخ تلگرام؛ {wait} ثانیه صبر و تلاش دوباره…")
        time.sleep(wait)
        resp = _tg_call(payload)

    # اگر تلگرام از HTML ایراد گرفت، همین پیام را بدون فرمت بفرست
    desc = str(resp.get("description") or "")
    if not resp.get("ok") and ("entit" in desc.lower() or "parse" in desc.lower()):
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        resp = _tg_call({"chat_id": CHAT_ID, "text": plain})

    if not resp.get("ok"):
        print(
            f"❌ ارسال به تلگرام ناموفق بود: {resp.get('description', 'خطای نامشخص')} "
            f"(کد {resp.get('error_code', '?')})"
        )
        return False
    return True


def cmd_test() -> int:
    if not TOKEN or not CHAT_ID:
        print("❌ ابتدا TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID را در فایل .env تنظیم کن.")
        return 1
    ok = send_to_telegram(
        "✅ <b>ربات اخبار دلار وصل شد!</b>\n\n"
        "این یک پیام تست است؛ از این پس خبرهای مهم دلار در همین کانال ارسال می‌شود."
    )
    print("✅ پیام تست ارسال شد؛ کانال تلگرام را چک کن." if ok else "❌ ارسال پیام تست ناموفق بود.")
    return 0 if ok else 1


# ─────────────────────────── ساخت پیام‌ها ───────────────────────────

def build_message(it: dict) -> str:
    title = html.escape(it["title"])
    mark = "🔥 " if IMPORTANT_RE.search(it["title"]) else ""
    lines = [f"<b>{mark}{title}</b>"]

    summary = (it.get("summary") or "").strip()
    if summary:
        if len(summary) > 280:
            summary = summary[:280].rsplit(" ", 1)[0] + "…"
        lines += ["", html.escape(summary)]

    if ANALYZE:
        lines += ["", format_analysis(it)]

    link = html.escape(it["link"], quote=True)
    lines += ["", f'📰 {html.escape(it["source"])} — <a href="{link}">مشاهده‌ی خبر</a>']
    return "\n".join(lines)


IMPACT_ICON = {"High": "🔴", "Medium": "🟡"}


def fetch_usd_calendar() -> list[dict]:
    """رویدادهای اقتصادی مهم دلار از تقویم هفتگی ForexFactory"""
    raw = http_get(FF_CALENDAR_URL)
    data = json.loads(raw.decode("utf-8"))
    out = []
    for e in data:
        if str(e.get("country", "")).upper() != "USD":
            continue
        impact = str(e.get("impact", "")).strip()
        if impact not in IMPACT_ICON:
            continue
        dt = parse_date(e.get("date"))
        if not dt:
            continue
        out.append(
            {
                "title": str(e.get("title", "")).strip(),
                "impact": impact,
                "forecast": str(e.get("forecast") or "").strip(),
                "previous": str(e.get("previous") or "").strip(),
                "date_tehran": dt.astimezone(TEHRAN),
            }
        )
    return out


def build_calendar_digest(events: list[dict], day) -> str | None:
    todays = [e for e in events if e["date_tehran"].date() == day]
    if not todays:
        return None
    todays.sort(key=lambda e: e["date_tehran"])
    lines = [f"🗓 <b>تقویم اقتصادی دلار — {day.isoformat()}</b>", ""]
    for e in todays[:15]:
        icon = IMPACT_ICON.get(e["impact"], "•")
        line = f"{icon} <b>{e['date_tehran'].strftime('%H:%M')}</b> — {html.escape(e['title'])}"
        detail = []
        if e["forecast"]:
            detail.append(f"پیش‌بینی: {html.escape(e['forecast'])}")
        if e["previous"]:
            detail.append(f"قبلی: {html.escape(e['previous'])}")
        if detail:
            line += "\n      " + " | ".join(detail)
        lines.append(line)
    lines += ["", "⏰ ساعت‌ها به وقت تهران است"]
    return "\n".join(lines)


def maybe_send_calendar_digest(state: dict, dry_run: bool) -> None:
    """ارسال خلاصه‌ی روزانه‌ی تقویم اقتصادی دلار (اختیاری، با CALENDAR_DIGEST=true)"""
    now_tehran = datetime.now(TEHRAN)
    today = now_tehran.date().isoformat()
    if state.get("calendar_date") == today:
        return
    if now_tehran.hour < CALENDAR_HOUR:
        return

    events = fetch_usd_calendar()
    msg = build_calendar_digest(events, now_tehran.date())

    if msg is None:  # امروز رویداد مهمی نیست؛ دیگر تلاش نکن
        state["calendar_date"] = today
        if not dry_run:
            save_state(state)
        return

    if dry_run:
        print("\n🧪 [dry-run] خلاصه‌ی تقویم اقتصادی که ارسال می‌شد:\n" + "\n".join("   " + x for x in msg.splitlines()))
        return

    if send_to_telegram(msg):
        print("🗓 خلاصه‌ی تقویم اقتصادی دلار ارسال شد.")
        state["calendar_date"] = today
        save_state(state)
    else:
        print("⚠️ ارسال خلاصه‌ی تقویم ناموفق بود؛ در دور بعد دوباره تلاش می‌شود.")


# ─────────────────────────── منطق اصلی ───────────────────────────

def collect_items() -> list[dict]:
    """دریافت و فیلتر خبرها از همه‌ی فیدها"""
    items: list[dict] = []
    for name, url, need_keyword in FEEDS:
        try:
            raw = http_get(url)
            parsed = parse_feed(raw, name)
        except Exception as e:
            print(f"⚠️ دریافت فید «{name}» ناموفق بود: {e}")
            continue

        kept = 0
        for it in parsed:
            if need_keyword and not KEYWORD_RE.search(it["title"] + " " + it["summary"]):
                continue
            it["key"] = item_key(it)
            items.append(it)
            kept += 1
        print(f"📥 {name}: {len(parsed)} آیتم، {kept} مورد مرتبط با دلار")
    return items


def run_cycle(dry_run: bool = False, send_existing: bool = False) -> None:
    state = load_state()
    seen = set(state.get("keys", []))
    all_items = collect_items()
    new_items = [it for it in all_items if it["key"] not in seen]

    # اجرای اول: به‌جای پر کردن کانال با خبرهای قدیمی، فقط آن‌ها را «دیده‌شده» ثبت می‌کنیم
    if not state.get("initialized") and not send_existing and not dry_run:
        keys = list(dict.fromkeys(state.get("keys", []) + [it["key"] for it in all_items]))
        state["keys"] = keys[-MAX_SEEN_KEYS:]
        state["initialized"] = True
        save_state(state)
        print(
            f"🔰 اجرای اول: {len(all_items)} خبر فعلی ثبت شد و ارسال نشد "
            f"(از دور بعد فقط خبرهای تازه فرستاده می‌شود)."
        )
        return

    # فقط خبرهای تازه‌تر از MAX_AGE_HOURS ساعت
    cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_AGE_HOURS)
    new_items = [
        it for it in new_items if it["published"] is None or it["published"] >= cutoff
    ]
    new_items.sort(key=lambda it: it["published"] or datetime.now(timezone.utc))
    to_send = new_items[:MAX_ITEMS_PER_CYCLE]

    if not to_send:
        print("🔍 خبر جدید و مرتبطی پیدا نشد.")
    else:
        print(f"🆕 {len(new_items)} خبر جدید پیدا شد؛ {len(to_send)} مورد ارسال می‌شود:")
        sent_keys: list[str] = []
        for i, it in enumerate(to_send):
            msg = build_message(it)
            if dry_run:
                print("\n" + "─" * 50)
                print(f"🧪 [dry-run] پیامی که به کانال می‌رفت:\n")
                print(msg)
                sent_keys.append(it["key"])
            else:
                if send_to_telegram(msg):
                    sent_keys.append(it["key"])
                    print(f"   ✅ {it['title'][:90]}")
                else:
                    print(f"   ⛔ ارسال ناموفق؛ بقیه به دور بعد موکول شد: {it['title'][:90]}")
                    break
                if i < len(to_send) - 1:
                    time.sleep(SEND_DELAY_SECONDS)
        print("─" * 50)

        if not dry_run and sent_keys:
            state["keys"] = (state.get("keys", []) + sent_keys)[-MAX_SEEN_KEYS:]
            state["initialized"] = True
            save_state(state)

    if CALENDAR_DIGEST:
        try:
            maybe_send_calendar_digest(state, dry_run)
        except Exception as e:
            print(f"⚠️ بررسی تقویم اقتصادی ناموفق بود: {e}")


# ─────────────────────────── اجرا ───────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="ارسال خودکار اخبار دلار (فارکس) به کانال تلگرام"
    )
    parser.add_argument("--once", action="store_true", help="فقط یک بار بررسی کن و خارج شو")
    parser.add_argument("--dry-run", action="store_true", help="بدون ارسال به تلگرام؛ فقط در ترمینال نشان بده")
    parser.add_argument("--test", action="store_true", help="یک پیام تست به کانال بفرست")
    parser.add_argument("--send-existing", action="store_true", help="در اجرای اول هم خبرهای موجود را بفرست")
    args = parser.parse_args()

    if args.test:
        return cmd_test()

    if not args.dry_run and (not TOKEN or not CHAT_ID):
        print("❌ تنظیمات ناقص است: TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID باید در فایل .env باشند.")
        print("   راهنما: فایل .env.example را کپی کن به .env، مقادیر را پر کن (توضیح کامل در README.md).")
        return 1

    single_pass = args.once or args.dry_run

    if single_pass:
        run_cycle(dry_run=args.dry_run, send_existing=args.send_existing)
        return 0

    print("🤖 ربات اخبار دلار شروع به کار کرد — برای توقف Ctrl+C را بزن.")
    print(f"   منبع‌ها: {len(FEEDS)} فید | بازه‌ی بررسی: هر {POLL_INTERVAL_MINUTES:g} دقیقه\n")
    while True:
        try:
            run_cycle(send_existing=args.send_existing)
        except KeyboardInterrupt:
            print("\nخداحافظ 👋")
            return 0
        except Exception as e:  # یک خطا نباید ربات را بخواباند
            print(f"⚠️ خطای غیرمنتظره: {e}")

        nxt = datetime.now() + timedelta(minutes=POLL_INTERVAL_MINUTES)
        print(f"😴 بررسی بعدی: {nxt:%H:%M:%S} — برای توقف Ctrl+C\n")
        try:
            time.sleep(POLL_INTERVAL_MINUTES * 60)
        except KeyboardInterrupt:
            print("\nخداحافظ 👋")
            return 0


if __name__ == "__main__":
    sys.exit(main())
