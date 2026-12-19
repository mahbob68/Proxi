import html
import json
import os
import re
import socket
import sys
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse
import requests
from bs4 import BeautifulSoup

# ======================= تنظیمات از متغیرهای محیطی =======================
BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TARGET_CHANNEL = os.getenv("TARGET_CHANNEL", "").strip()
SOURCE_CHANNELS_RAW = os.getenv("SOURCE_CHANNELS", "").strip()

CHANNEL_HANDLE = os.getenv("CHANNEL_HANDLE", TARGET_CHANNEL).strip()
HASHTAGS = os.getenv(
    "HASHTAGS",
    "#پروکسی #پروکسی_تلگرام #proxy #mtproto #mtproxy",
).strip()

BLOCKED_WORDS_RAW = os.getenv(
    "BLOCKED_WORDS",
    "تبلیغ,تبلیغات,sponsored,خرید فیلترشکن,وی پی ان,vpn,فروش ممبر,سفارش تبلیغ,رزرو تبلیغ,بت,شرط بندی,casino",
).strip()

ONLY_PROXY_POSTS = os.getenv("ONLY_PROXY_POSTS", "true").lower() == "true"
SHOW_SECRET = os.getenv("SHOW_SECRET", "false").lower() == "true"
MAX_BUTTONS_PER_ROW = int(os.getenv("MAX_BUTTONS_PER_ROW", "2"))

TEST_PROXIES = os.getenv("TEST_PROXIES", "true").lower() == "true"
PROXY_TEST_TIMEOUT = float(os.getenv("PROXY_TEST_TIMEOUT", "4"))
PROXY_MAX_PING_MS = int(os.getenv("PROXY_MAX_PING_MS", "2000"))
SHOW_PING_ON_BUTTON = os.getenv("SHOW_PING_ON_BUTTON", "true").lower() == "true"

MAX_POSTS_PER_RUN = int(os.getenv("MAX_POSTS_PER_RUN", "3"))
FIRST_RUN_POSTS_PER_CHANNEL = int(os.getenv("FIRST_RUN_POSTS_PER_CHANNEL", "3"))
DELAY_BETWEEN_POSTS = float(os.getenv("DELAY_BETWEEN_POSTS", "3"))

STATE_FILE = "sent_posts.json"
TG_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)
PROXY_TEST_CACHE: dict[tuple[str, int], tuple[bool, Optional[int]]] = {}


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def normalize_channel_name(raw: str) -> str:
    raw = raw.strip()
    raw = re.sub(r"^https?://(t\.me|telegram\.me)/(s/)?", "", raw, flags=re.IGNORECASE)
    raw = raw.lstrip("@").split("/")[0].split("?")[0].strip()
    return raw


def normalize_proxy_url(href: str) -> Optional[str]:
    href = (href or "").strip()
    if not href:
        return None

    if href.lower().startswith("tg://proxy?"):
        href = "https://t.me/proxy?" + href[len("tg://proxy?"):]
    elif href.startswith("//"):
        href = "https:" + href

    if not re.match(r"^https?://", href, flags=re.IGNORECASE):
        return None

    low = href.lower()
    if ("t.me/proxy?" in low) or ("telegram.me/proxy?" in low):
        return href
    return None


def parse_proxy_params(url: str) -> Optional[tuple[str, int, str]]:
    try:
        qs = parse_qs(urlparse(url).query)
        server = (qs.get("server") or [""])[0].strip().rstrip(".")
        port_raw = (qs.get("port") or [""])[0].strip()
        secret = (qs.get("secret") or [""])[0].strip()
        if not server or not port_raw or not secret:
            return None
        port = int(port_raw)
        if not (1 <= port <= 65535):
            return None
        return server, port, secret
    except Exception:
        return None


def test_proxy_connection(server: str, port: int) -> tuple[bool, Optional[int]]:
    cache_key = (server.lower(), port)
    if cache_key in PROXY_TEST_CACHE:
        return PROXY_TEST_CACHE[cache_key]

    t0 = time.monotonic()
    try:
        with socket.create_connection((server, port), timeout=PROXY_TEST_TIMEOUT):
            ping_ms = max(1, int((time.monotonic() - t0) * 1000))
        ok = ping_ms <= PROXY_MAX_PING_MS
        label = "PROXY OK" if ok else "PROXY SLOW"
        print(f"[{label}] {server}:{port} -> {ping_ms}ms", flush=True)
        result = (ok, ping_ms)
    except OSError as err:
        print(f"[PROXY FAIL] {server}:{port} -> {err}", flush=True)
        result = (False, None)

    PROXY_TEST_CACHE[cache_key] = result
    return result


def ping_indicator(ping_ms: Optional[int]) -> str:
    if ping_ms is None:
        return "⚡"
    if ping_ms <= 150:
        return "🟢"
    if ping_ms <= 350:
        return "🟡"
    return "🟠"


def contains_blocked_word(text: str, blocked_words: list[str]) -> bool:
    low = text.lower()
    return any(word and word in low for word in blocked_words)


def fetch_channel_posts(channel: str) -> list[dict]:
    url = f"https://t.me/s/{channel}"
    resp = SESSION.get(url, timeout=25)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    widgets = soup.select("div.tgme_widget_message[data-post]")
    posts = []

    for msg in widgets:
        data_post = msg.get("data-post", "")
        if "/" not in data_post:
            continue
        try:
            post_id = int(data_post.split("/")[-1])
        except ValueError:
            continue

        text_div = None
        for candidate in msg.select("div.tgme_widget_message_text"):
            if candidate.find_parent(class_="tgme_widget_message_reply") is None:
                text_div = candidate
                break

        raw_text = ""
        if text_div is not None:
            for br in text_div.find_all("br"):
                br.replace_with("\n")
            raw_text = text_div.get_text()

        proxy_links = []
        seen = set()
        for a_tag in msg.select("a.tgme_widget_message_inline_button[href]"):
            proxy_url = normalize_proxy_url(a_tag.get("href", ""))
            if not proxy_url:
                continue
            params = parse_proxy_params(proxy_url)
            if not params:
                continue
            server, port, secret = params
            dedup_key = (server.lower(), port, secret)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            proxy_links.append({
                "url": proxy_url,
                "server": server,
                "port": port,
                "secret": secret,
            })

        if not proxy_links:
            continue

        posts.append({
            "id": post_id,
            "data_post": data_post,
            "raw_text": raw_text,
            "proxies": proxy_links,
        })

    posts.sort(key=lambda x: x["id"])
    return posts


def collect_working_proxies(proxies: list[dict]) -> list[dict]:
    working = []
    for p in proxies:
        if TEST_PROXIES:
            ok, ping_ms = test_proxy_connection(p["server"], p["port"])
            if not ok:
                continue
        else:
            ping_ms = None

        item = dict(p)
        item["ping"] = ping_ms
        working.append(item)

    # مرتب‌سازی از کمترین پینگ به بیشترین
    working.sort(key=lambda x: x["ping"] if x["ping"] is not None else 999999)
    return working


def build_bilingual_message(working_proxies: list[dict]) -> str:
    lines = []

    if len(working_proxies) == 1:
        p = working_proxies[0]
        dot = ping_indicator(p["ping"])
        lines.append("⚡ <b>MTProto Proxy | پروکسی پرسرعت تلگرام</b>")
        lines.append("")
        lines.append(f"🌐 <b>Server:</b> <code>{html.escape(p['server'])}</code>")
        lines.append(f"🔌 <b>Port:</b> <code>{p['port']}</code>")
        if p["ping"] is not None:
            lines.append(f"📶 <b>Ping:</b> <code>{p['ping']}ms</code> {dot}")
        if SHOW_SECRET:
            lines.append(f"🔑 <b>Secret:</b> <code>{html.escape(p['secret'])}</code>")
        lines.append("")
        lines.append("👇 <b>Tap to connect | برای اتصال بزنید</b>")
    else:
        count = len(working_proxies)
        lines.append(f"⚡ <b>MTProto Proxy ({count} Servers) | پروکسی پرسرعت تلگرام</b>")
        lines.append("")
        for idx, p in enumerate(working_proxies, start=1):
            dot = ping_indicator(p["ping"])
            ping_part = f"<code>{p['ping']}ms</code>" if p["ping"] is not None else "<code>OK</code>"
            lines.append(f"{idx}. {dot} <b>Ping:</b> {ping_part}  |  <b>Port:</b> <code>{p['port']}</code>")
        lines.append("")
        lines.append("👇 <b>Tap any button below | برای اتصال یکی را انتخاب کنید</b>")

    footer_lines = []
    if CHANNEL_HANDLE:
        footer_lines.append(f"📢 {html.escape(CHANNEL_HANDLE)}")
    if HASHTAGS:
        footer_lines.append(html.escape(HASHTAGS))

    if footer_lines:
        lines.append("")
        lines.extend(footer_lines)

    return "\n".join(lines)


def build_clean_keyboard(working_proxies: list[dict]) -> list[list[dict]]:
    buttons = []
    for p in working_proxies:
        dot = ping_indicator(p["ping"])
        if SHOW_PING_ON_BUTTON and p["ping"] is not None:
            label = f"{dot} Connect · {p['ping']}ms"
        else:
            label = f"{dot} Connect"
        buttons.append({"text": label, "url": p["url"]})

    per_row = max(1, min(MAX_BUTTONS_PER_ROW, 2))
    return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]


def tg_api_call(method: str, data: dict) -> dict:
    url = f"{TG_API_BASE}/{method}"
    for _ in range(3):
        resp = SESSION.post(url, data=data, timeout=60)
        try:
            payload = resp.json()
        except Exception:
            payload = {"ok": False, "description": resp.text[:200]}

        if resp.status_code == 429:
            retry_after = int((payload.get("parameters") or {}).get("retry_after", 10)) + 2
            print(f"[429] محدودیت تلگرام؛ مکث {retry_after} ثانیه...", flush=True)
            time.sleep(retry_after)
            continue

        return payload
    return {"ok": False, "description": "Max retries exceeded"}


def send_proxy_post(working_proxies: list[dict]) -> bool:
    text = build_bilingual_message(working_proxies)
    keyboard = build_clean_keyboard(working_proxies)

    payload = {
        "chat_id": TARGET_CHANNEL,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": json.dumps({"inline_keyboard": keyboard}, ensure_ascii=False),
    }

    res = tg_api_call("sendMessage", data=payload)
    if not res.get("ok"):
        print(f"[ERR] خطا در ارسال پست: {res.get('description')}", flush=True)
        return False
    return True


def main() -> None:
    if not BOT_TOKEN or not TARGET_CHANNEL or not SOURCE_CHANNELS_RAW:
        print("[ERR] متغیرهای TG_BOT_TOKEN و TARGET_CHANNEL و SOURCE_CHANNELS باید تنظیم شوند.")
        sys.exit(1)

    channels = [normalize_channel_name(c) for c in SOURCE_CHANNELS_RAW.split(",")]
    channels = [c for c in channels if c]
    blocked_words = [w.strip().lower() for w in BLOCKED_WORDS_RAW.split(",") if w.strip()]

    state = load_state()
    total_sent = 0

    for ch in channels:
        if total_sent >= MAX_POSTS_PER_RUN:
            break

        print(f"\n📡 بررسی کانال مبدا: @{ch}", flush=True)
        try:
            posts = fetch_channel_posts(ch)
        except Exception as e:
            print(f"[WARN] خطا در خواندن @{ch}: {e}", flush=True)
            continue

        if not posts:
            print(f"[INFO] پست پروکسی در @{ch} یافت نشد.", flush=True)
            continue

        last_id = int(state.get(ch, 0))
        if last_id == 0:
            candidates = posts[-FIRST_RUN_POSTS_PER_CHANNEL:]
            if len(posts) > FIRST_RUN_POSTS_PER_CHANNEL:
                state[ch] = posts[-FIRST_RUN_POSTS_PER_CHANNEL - 1]["id"]
        else:
            candidates = [p for p in posts if p["id"] > last_id]

        if not candidates:
            print(f"[INFO] پست جدیدی در @{ch} نبود.", flush=True)
            continue

        for post in candidates:
            if total_sent >= MAX_POSTS_PER_RUN:
                break

            if contains_blocked_word(post["raw_text"], blocked_words):
                print(f"[SKIP] پست {post['data_post']} به دلیل کلمه تبلیغاتی رد شد.", flush=True)
                state[ch] = post["id"]
                save_state(state)
                continue

            working_proxies = collect_working_proxies(post["proxies"])
            if ONLY_PROXY_POSTS and not working_proxies:
                print(f"[SKIP] پروکسی سالمی در {post['data_post']} نبود.", flush=True)
                state[ch] = post["id"]
                save_state(state)
                continue

            if send_proxy_post(working_proxies):
                total_sent += 1
                state[ch] = post["id"]
                save_state(state)
                print(f"[OK] ارسال شد: {post['data_post']} | سالم: {len(working_proxies)}", flush=True)
                time.sleep(DELAY_BETWEEN_POSTS)
            else:
                print(f"[FAIL] ارسال {post['data_post']} ناموفق بود.", flush=True)

    print(f"\n✅ پایان اجرا | تعداد پست ارسال‌شده: {total_sent}", flush=True)


if __name__ == "__main__":
    main()
