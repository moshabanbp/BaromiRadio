import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from google import genai
from google.genai import types
from google.genai.errors import ServerError, ClientError

# ==============================================================================
# RSS FEEDS FOR THE 3 NEWS/EVENT CATEGORIES
# ==============================================================================
NEWS_FEEDS = {
    "budapest_news": [
        {"query": "Budapest OR Magyarország hírek OR érdekes", "hl": "hu", "gl": "HU", "ceid": "HU:hu"},
        {"query": "Hungary OR Budapest news", "hl": "en-US", "gl": "US", "ceid": "US:en"},
    ],
    "iran_news": [
        {"query": "Tehran OR Iran news OR economy OR politics", "hl": "en-US", "gl": "US", "ceid": "US:en"},
    ],
    "budapest_events": [
        {"query": "Budapest koncert OR kiállítás OR program héten", "hl": "hu", "gl": "HU", "ceid": "HU:hu"},
        {"query": "Budapest concert OR exhibition OR event this week", "hl": "en-US", "gl": "US", "ceid": "US:en"},
    ],
}

FALLBACK_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()


def get_retry_session() -> requests.Session:
    """Creates a requests session that automatically retries transient SSL/connection resets."""
    session = requests.Session()
    retry = Retry(
        total=4,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST", "GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    return session


def is_10am_budapest() -> bool:
    """Ensures exact 10:00 AM Europe/Budapest execution across winter (CET) and summer (CEST)."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    budapest_now = datetime.now(ZoneInfo("Europe/Budapest"))
    return budapest_now.hour == 10


def resolve_article_preview(google_rss_url: str) -> tuple[str, str | None]:
    """Resolves Google News redirect to the real article URL and extracts its og:image."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        resp = requests.get(google_rss_url, headers=headers, timeout=8, allow_redirects=True)
        final_url = resp.url
        match = re.search(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            resp.text,
            re.IGNORECASE,
        ) or re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            resp.text,
            re.IGNORECASE,
        )
        og_image = match.group(1).strip() if match else None
        if og_image and not og_image.startswith("http"):
            og_image = None
        return final_url, og_image
    except Exception:
        return google_rss_url, None


def fetch_category_news(feeds: list[dict], max_items_per_feed: int = 8) -> tuple[str, list[str]]:
    """Fetches headlines, resolves real publisher links for Telegram previews, and collects images."""
    articles = []
    images = []
    headers = {"User-Agent": "Mozilla/5.0"}

    for feed in feeds:
        q = urllib.parse.quote(feed["query"])
        url = (
            f"https://news.google.com/rss/search?q={q}+when:2d"
            f"&hl={feed['hl']}&gl={feed['gl']}&ceid={feed['ceid']}"
        )
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            for item in root.findall("./channel/item")[:max_items_per_feed]:
                title = item.findtext("title", default="").strip()
                rss_link = item.findtext("link", default="").strip()
                pub_date = item.findtext("pubDate", default="").strip()
                if title and rss_link:
                    real_url, img_url = resolve_article_preview(rss_link)
                    if img_url:
                        images.append(img_url)
                    articles.append(f"- {title} ({pub_date}) | Link: {real_url}")
        except Exception as e:
            print(f"Warning: feed fetch failed for '{feed['query']}': {e}")

    text_block = "\n".join(articles) if articles else "No recent articles found."
    return text_block, images


def generate_unified_digest(client: genai.Client, news_data: dict[str, str], date_str: str) -> str:
    prompt = f"""
Today's date is {date_str} (Budapest, Hungary).
Create ONE well-structured daily Telegram digest containing the exact 5 sections below.

=== RAW INPUTS ===
[BUDAPEST & HUNGARY HEADLINES]
{news_data['budapest_news']}

[IRAN & TEHRAN HEADLINES]
{news_data['iran_news']}

[BUDAPEST EVENTS & CONCERTS HEADLINES]
{news_data['budapest_events']}
==================

REQUIRED OUTPUT STRUCTURE (Follow this exact order and headings):

<b>☀️ Daily Pulse — {date_str}</b>

<b>1. 🇭🇺 Budapest &amp; Hungary News</b>
• Pick 2–3 notable or interesting news stories from Hungary/Budapest based strictly on the headlines above.
• Summarize each in 1–2 clear English sentences with <a href="URL">Read more</a> at the end.

<b>2. 🇮🇷 Irán és Teherán — Hírek (Magyarul)</b>
• Pick 2–3 important political, economic, or general news items about Iran/Tehran from the headlines above.
• <b>CRITICAL: Write this entire section in natural, fluent Hungarian!</b>
• Summarize each item in 1–2 sentences in Hungarian, ending with <a href="URL">Bővebben</a>.

<b>3. 💡 Did You Know? (Fact of the Day)</b>
• Share 1 genuinely surprising, funny, or fascinating science, history, or nature fact in 2–3 engaging English sentences.

<b>4. 🇮🇷 Elementary Persian (Farsi) Mini-Lesson</b>
• Create a fresh, practical mini-lesson for an elementary (A1/A2) learner of Persian.
• Include:
  - <b>Word / Phrase of the Day:</b> Persian script + phonetic transliteration + English meaning.
  - <b>Example Sentence:</b> Persian script + transliteration + English translation.
  - <b>Quick Practice Task:</b> A short 1-question fill-in-the-blank or translation prompt (put the answer inside <code>...</code> or <i>italics</i> at the bottom).

<b>5. 🎶 Budapest Concerts &amp; Events (Next 7 Days)</b>
• Pick 2–3 interesting concerts, exhibitions, or cultural events happening in Budapest within the next 7 days based on the headlines above. Include the date, venue (if mentioned), and <a href="URL">Details</a>.

STRICT FORMATTING RULES:
1. Never invent news facts or URLs. Use only the provided URLs for sections 1, 2, and 5.
2. Use ONLY Telegram-safe HTML tags: <b>bold</b>, <i>italic</i>, <code>code</code>, and <a href="URL">text</a>.
3. NEVER use Markdown (**, ##, *, [text](url)). Escape any stray '&' as '&amp;'.
4. Keep the total length between 2,200 and 3,400 characters so the entire post fits cleanly inside ONE Telegram message.
"""

    last_error = None
    for model_name in FALLBACK_MODELS:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.4),
                )
                print(f"   -> Generated with {model_name}")
                return response.text.strip()
            except (ServerError, ClientError) as e:
                last_error = e
                print(f"   -> {model_name} busy/limited ({e.code}), retrying/switching...")
                time.sleep(5)

    raise RuntimeError(f"All free-tier models failed. Last error: {last_error}")


def split_html_safely(html_text: str, limit: int = 3900) -> list[str]:
    """Splits long messages at double-newlines so HTML tags are never cut mid-tag."""
    if len(html_text) <= limit:
        return [html_text]
    chunks, current = [], ""
    for block in html_text.split("\n\n"):
        if len(current) + len(block) + 2 <= limit:
            current = f"{current}\n\n{block}" if current else block
        else:
            if current:
                chunks.append(current)
            current = block
    if current:
        chunks.append(current)
    return chunks


def send_telegram_digest(html_text: str, hero_image_url: str | None = None):
    """Sends a hero banner image (if available) + the unified digest with automatic retries."""
    session = get_retry_session()
    first_link_match = re.search(r'<a href="(https?://[^"]+)"', html_text)
    preview_url = first_link_match.group(1) if first_link_match else None

    if hero_image_url:
        try:
            photo_res = session.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                json={
                    "chat_id": CHAT_ID,
                    "photo": hero_image_url,
                    "caption": "📰 Today's Visual Highlight",
                },
                timeout=30,
            )
            if not photo_res.ok:
                print(f"Photo skipped ({photo_res.status_code}): {photo_res.text}")
        except requests.RequestException as e:
            print(f"Photo upload failed after retries, continuing to main digest: {e}")

    msg_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    for idx, chunk in enumerate(split_html_safely(html_text)):
        payload = {
            "chat_id": CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
        }
        if idx == 0 and preview_url:
            payload["link_preview_options"] = {
                "is_disabled": False,
                "url": preview_url,
                "prefer_large_media": True,
                "show_above_text": True,
            }
        res = session.post(msg_url, json=payload, timeout=30)
        if not res.ok:
            print(f"Telegram API error: {res.text}")
        res.raise_for_status()


if __name__ == "__main__":
    if not is_10am_budapest():
        print("Skipping run: not 10:00 AM in Budapest yet.")
        raise SystemExit(0)

    client = genai.Client(api_key=GEMINI_API_KEY)
    today_budapest = datetime.now(ZoneInfo("Europe/Budapest")).strftime("%B %d, %Y")

    print("1/3 Fetching live news & resolving article images...")
    news_data = {}
    all_images = []
    for category, feeds in NEWS_FEEDS.items():
        text_block, imgs = fetch_category_news(feeds)
        news_data[category] = text_block
        all_images.extend(imgs)

    hero_image = all_images[0] if all_images else None

    print("2/3 Generating unified 5-category digest...")
    digest_html = generate_unified_digest(client, news_data, today_budapest)

    print("3/3 Publishing to Telegram...")
    send_telegram_digest(digest_html, hero_image)
    print("Done! Unified daily digest published.")
