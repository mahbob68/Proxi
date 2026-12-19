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

BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TARGET_CHANNEL = os.getenv("TARGET_CHANNEL", "").strip()
SOURCE_CHANNELS_RAW = os.getenv("SOURCE_CHANNELS", "").strip()

FOOTER_TEXT = os.getenv("FOOTER_TEXT", "").strip()
BLOCKED_WORDS_RAW = os.getenv(
    "BLOCKED_WORDS",
    "تبلیغ,تبلیغات,sponsored,خرید فیلترشکن,وی پی ان,vpn,فروش ممبر,سفارش تبلیغ,رزرو تبلیغ,بت,شرط بندی,casino",
).strip()

REMOVE_SOURCE_MENTIONS = os.getenv("REMOVE_SOURCE_MENTIONS", "true").lower() == "true"
REMOVE_SOURCE_LINKS = os.getenv("REMOVE_SOURCE_LINKS", "true").lower() == "true"

ONLY_PROXY_POSTS = os.getenv("ONLY_PROXY_POSTS", "true").lower() == "true"
ONLY_PROXY_BUTTONS = os.getenv("ONLY_PROXY_BUTTONS", "true").lower() == "true"
PROXY_BUTTON_TEXT = os.getenv("PROXY_BUTTON_TEXT", "").strip()

TEST_PROXIES = os.getenv("TEST_PROXIES", "true").lower() == "true"
PROXY_TEST_TIMEOUT = float(os.getenv("PROXY_TEST_TIMEOUT", "4"))
PROXY_MAX_PING_MS = int(os.getenv("PROXY_MAX_PING_MS", "2000"))
SHOW_PING_ON_BUTTON = os.getenv("SHOW_PING_ON_BUTTON", "true").lower() == "true"

MAX_POSTS_PER_RUN = int(os.getenv("MAX_POSTS_PER_RUN", "10"))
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


def normalize_button_url(href: str) -> tuple[str, bool]:
    href = (href or "").strip()
    if not href:
        return "", False

    if href.lower().startswith("tg://proxy?"):
        href = "https://t.me/proxy?" + href[len("tg://proxy?"):]
    elif href.startswith("//"):
        href = "https:" + href

    if not re.match(r"^https?://", href, flags=re.IGNORECASE):
        return "", False

    low = href.lower()
    is_proxy = ("t.me/proxy?" in low) or ("telegram.me/proxy?" in low)
    return href, is_proxy


def parse_proxy_params(url: str) -> Optional[tuple[str, int, str]]:
    try:
        qs = parse_qs(urlparse(url).query)
        server = (qs.get("server") or [""])[0].strip()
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


def test_proxy_connection(url: str) -> tuple[bool, Optional[int]]:
    params = parse_proxy_params(url)
    if not params:
        return False, None

    server, port, _ = params
    host = server.rstrip(".")
    cache_key = (host.lower(), port)

    if cache_key in PROXY_TEST_CACHE:
        return PROXY_TEST_CACHE[cache_key]

    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=PROXY_TEST_TIMEOUT):
            ping_ms = max(1, int((time.monotonic() - t0) * 1000))
        ok = ping_ms <= PROXY_MAX_PING_MS
        status_label = "PROXY OK" if ok else "PROXY SLOW"
        print(f"[{status_label}] {host}:{port} -> {ping_ms}ms", flush=True)
        result = (ok, ping_ms)
    except OSError as err:
        print(f"[PROXY FAIL] {host}:{port} -> {err}", flush=True)
        result = (False, None)

    PROXY_TEST_CACHE[cache_key] = result
    return result


def extract_inline_keyboard(msg) -> tuple[list[list[dict]], bool]:
    keyboard = []
    has_proxy_button = False

    rows = msg.select("div.tgme_widget_message_inline_row")
    if rows:
        for row in rows:
            btn_row = []
            for a_tag in row.select("a.tgme_widget_message_inline_button[href]"):
                url, is_proxy = normalize_button_url(a_tag.get("href", ""))
                if not url:
                    continue
                if ONLY_PROXY_BUTTONS and not is_proxy:
                    continue
                if is_proxy:
                    has_proxy_button = True
                btn_text = a_tag.get_text(" ", strip=True) or "Connect"
                if is_proxy and PROXY_BUTTON_TEXT:
                    btn_text = PROXY_BUTTON_TEXT
                btn_row.append({
                    "text": btn_text,
                    "url": url,
                    "is_proxy": is_proxy,
                })
            if btn_row:
                keyboard.append(btn_row)
    else:
        for a_tag in msg.select("a.tgme_widget_message_inline_button[href]"):
            url, is_proxy = normalize_button_url(a_tag.get("href", ""))
            if not url:
                continue
            if ONLY_PROXY_BUTTONS and not is_proxy:
                continue
            if is_proxy:
                has_proxy_button = True
            btn_text = a_tag.get_text(" ", strip=True) or "Connect"
            if is_proxy and PROXY_BUTTON_TEXT:
                btn_text = PROXY_BUTTON_TEXT
            keyboard.append([{
                "text": btn_text,
                "url": url,
                "is_proxy": is_proxy,
            }])

    return keyboard, has_proxy_button


def filter_working_keyboard(raw_keyboard: list[list[dict]]) -> tuple[list[list[dict]], int]:
    final_keyboard = []
    working_proxy_count = 0

    for row in raw_keyboard:
        new_row = []
        for btn in row:
            url = btn["url"]
            text = btn["text"]
            is_proxy = btn.get("is_proxy", False)

            if is_proxy:
                if TEST_PROXIES:
                    ok, ping_ms = test_proxy_connection(url)
                    if not ok:
                        continue
                    working_proxy_count += 1
                    if SHOW_PING_ON_BUTTON and ping_ms is not None:
                        text = f"{text} ({ping_ms}ms)"
                else:
                    working_proxy_count += 1

            new_row.append({"text": text, "url": url})

        if new_row:
            final_keyboard.append(new_row)

    return final_keyboard, working_proxy_count


def clean_post_text(raw_text: str) -> str:
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")

    if REMOVE_SOURCE_LINKS:
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"(?:t\.me|telegram\.me)/\S+", "", text, flags=re.IGNORECASE)

    if REMOVE_SOURCE_MENTIONS:
        text = re.sub(r"@[A-Za-z0-9_]{3,}", "", text)

    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def contains_blocked_word(text: str, blocked_words: list[str]) -> bool:
    low = text.lower()
    for word in blocked_words:
        if word and word in low:
            return True
    return False


def build_final_text(body: str, max_len: int) -> str:
    footer = FOOTER_TEXT.replace("\\n", "\n").strip()
    if not footer:
        return body[:max_len].strip()

    if not body:
        return footer[:max_len].strip()

    sep = "\n\n"
    full = f"{body}{sep}{footer}"
    if len(full) <= max_len:
        return full

    allowed_body_len = max_len - len(sep) - len(footer) - 3
    if allowed_body_len <= 0:
        return footer[:max_len].strip()
    return f"{body[:allowed_body_len].rstrip()}...{sep}{footer}"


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

        photos = []
        for a_tag in msg.select("a.tgme_widget_message_photo_wrap"):
            style = a_tag.get("style", "")
            m = re.search(r"background-image:url\(['\"]?([^'\")]+)['\"]?\)", style)
            if m:
                photos.append(m.group(1))

        video_url = None
        video_tag = msg.select_one("video.tgme_widget_message_video")
        if video_tag and video_tag.get("src"):
            video_url = video_tag["src"]

        inline_keyboard, has_proxy_button = extract_inline_keyboard(msg)

        if not raw_text.strip() and not photos and not video_url and not inline_keyboard:
            continue

        posts.append({
            "id": post_id,
            "data_post": data_post,
            "raw_text": raw_text,
            "photos": photos[:10],
            "video": video_url,
            "inline_keyboard": inline_keyboard,
            "has_proxy_button": has_proxy_button,
        })

    posts.sort(key=lambda x: x["id"])
    return posts


def tg_api_call(method: str, data: dict = None, files: dict = None) -> dict:
    url = f"{TG_API_BASE}/{method}"
    for _ in range(3):
        resp = SESSION.post(url, data=data, files=files, timeout=60)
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


def send_post_to_target(post: dict, cleaned_text: str, final_keyboard: list[list[dict]]) -> bool:
    reply_markup = (
        json.dumps({"inline_keyboard": final_keyboard}, ensure_ascii=False)
        if final_keyboard
        else None
    )

    final_msg = build_final_text(cleaned_text, 4096)
    if not final_msg:
        final_msg = "پروکسی سالم و تست‌شده 👇"

    payload = {
        "chat_id": TARGET_CHANNEL,
        "text": final_msg,
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    res = tg_api_call("sendMessage", data=payload)
    if not res.get("ok"):
        print(f"[ERR] خطا در ارسال متن: {res.get('description')}", flush=True)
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
            print(f"[INFO] پستی در پیش‌نمایش وب @{ch} یافت نشد.", flush=True)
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

            if ONLY_PROXY_POSTS and not post["has_proxy_button"]:
                print(f"[SKIP] پست {post['data_post']} دکمه پروکسی نداشت.", flush=True)
                state[ch] = post["id"]
                save_state(state)
                continue

            if contains_blocked_word(post["raw_text"], blocked_words):
                print(f"[SKIP] پست {post['data_post']} به دلیل کلمه مسدودشده رد شد.", flush=True)
                state[ch] = post["id"]
                save_state(state)
                continue

            final_keyboard, working_count = filter_working_keyboard(post["inline_keyboard"])
            if ONLY_PROXY_POSTS and working_count == 0:
                print(f"[SKIP] هیچ پروکسی سالمی در پست {post['data_post']} نبود؛ ارسال نشد.", flush=True)
                state[ch] = post["id"]
                save_state(state)
                continue

            cleaned_text = clean_post_text(post["raw_text"])
            ok = send_post_to_target(post, cleaned_text, final_keyboard)
            if ok:
                total_sent += 1
                state[ch] = post["id"]
                save_state(state)
                print(f"[OK] ارسال شد: {post['data_post']} | پروکسی سالم: {working_count}", flush=True)
                time.sleep(DELAY_BETWEEN_POSTS)
            else:
                print(f"[FAIL] ارسال {post['data_post']} ناموفق بود.", flush=True)

    print(f"\n✅ پایان اجرا | تعداد پست ارسال‌شده: {total_sent}", flush=True)


if __name__ == "__main__":
    main()
