import json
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

# Ordered from newest to proven high-availability fallbacks
FALLBACK_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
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
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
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


def fetch_category_news(feeds: list[dict], max_items_per_feed: int = 5) -> tuple[str, list[str]]:
    """Fetches headlines gently to avoid 429 rate limits and resolves top article previews."""
    articles = []
    images = []
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }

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
            items = root.findall("./channel/item")[:max_items_per_feed]
            for idx, item in enumerate(items):
                title = item.findtext("title", default="").strip()
                rss_link = item.findtext("link", default="").strip()
                pub_date = item.findtext("pubDate", default="").strip()
                if title and rss_link:
                    # Resolve real URL + cover image for top 3 items per feed to stay well below rate limits
                    if idx < 3:
                        real_url, img_url = resolve_article_preview(rss_link)
                        if img_url:
                            images.append(img_url)
                        time.sleep(0.4)
                    else:
                        real_url = rss_link
                    articles.append(f"- {title} ({pub_date}) | Link: {real_url}")
        except Exception as e:
            print(f"Warning: feed fetch failed for '{feed['query']}': {e}")
        time.sleep(1.5)  # Polite pause between Google News RSS queries

    text_block = "\n".join(articles) if articles else "No recent articles found."
    return text_block, images


def generate_unified_digest(
    client: genai.Client, news_data: dict[str, str], date_str: str, weekday_str: str
) -> tuple[str, dict | None]:
    prompt = f"""
Today is {weekday_str}, {date_str} (Europe/Budapest timezone).
Create ONE well-structured daily Telegram digest containing the 6 sections below, PLUS a JSON block at the very end for an interactive Telegram Quiz Poll.

=== RAW INPUTS ===
[BUDAPEST & HUNGARY HEADLINES]
{news_data['budapest_news']}

[IRAN & TEHRAN HEADLINES]
{news_data['iran_news']}

[BUDAPEST EVENTS & CONCERTS HEADLINES]
{news_data['budapest_events']}
==================

REQUIRED TELEGRAM HTML POST STRUCTURE:

<b>☀️ Daily Pulse — {weekday_str}, {date_str}</b>

<b>1. 📅 Calendar, Holidays &amp; Name Day</b>
• <b>Hungarian Name Day (Névnap):</b> State the official Hungarian name day(s) for {date_str}.
• <b>Holidays &amp; Special Observances (Hungary, Iran &amp; Turkey):</b> Check whether {date_str} is a public holiday, national day, or notable cultural/observance day in Hungary, Iran (including Solar Hijri calendar observances if applicable), or Turkey. Explain briefly if there is one, or state clearly if it is a regular day across all three countries.

<b>2. 🇭🇺 Budapest &amp; Hungary News</b>
• Pick 2–3 notable or interesting news stories from Hungary/Budapest based strictly on the headlines above.
• Summarize each in 1–2 clear English sentences with <a href="URL">Read more</a> at the end.

<b>3. 🇮🇷 Irán és Teherán — Hírek (Magyarul)</b>
• Pick 2–3 important political, economic, or general news items about Iran/Tehran from the headlines above.
• <b>CRITICAL: Write this entire section in natural, fluent Hungarian!</b>
• Summarize each item in 1–2 sentences in Hungarian, ending with <a href="URL">Bővebben</a>.

<b>4. 💡 Did You Know? (Fact of the Day)</b>
• Share 1 genuinely surprising, funny, or fascinating science, history, or nature fact in 2–3 engaging English sentences.

<b>5. 🇮🇷 Pre-Intermediate Persian (A2–B1) Mini-Lesson</b>
• Teach ONE practical pre-intermediate (A2–B1) Persian concept (e.g., everyday spoken vs. formal structure, useful compound verbs, connectors like «با اینکه» / «هرچند», subjunctive mood «التزامی», or natural conversational expressions). Keep the explanation clear and concise.
• Include 2 natural example sentences (Persian script + phonetic transliteration + English translation).
• <b>Practice Questions (Tap blurred text to reveal answers):</b>
  1) Question 1 (short translation or fill-in-the-blank) — <tg-spoiler>Answer 1</tg-spoiler>
  2) Question 2 (short translation or fill-in-the-blank) — <tg-spoiler>Answer 2</tg-spoiler>
  3) Question 3 (short multiple-choice or sentence completion) — <tg-spoiler>Answer 3</tg-spoiler>
  4) Question 4 (short contextual usage question) — <tg-spoiler>Answer 4</tg-spoiler>

<b>6. 🎶 Budapest Concerts &amp; Events (Next 7 Days)</b>
• Pick 2–3 interesting concerts, exhibitions, or cultural events happening in Budapest within the next 7 days based on the headlines above. Include the date, venue (if mentioned), and <a href="URL">Details</a>.

STRICT FORMATTING RULES:
1. Never invent news facts or URLs. Use only the provided URLs for sections 2, 3, and 6.
2. Use ONLY Telegram-safe HTML tags: <b>bold</b>, <i>italic</i>, <code>code</code>, <tg-spoiler>spoiler</tg-spoiler>, and <a href="URL">text</a>.
3. NEVER use Markdown (**, ##, *, [text](url)). Escape any stray '&' as '&amp;'.
4. Keep the HTML post under 3,800 characters so it fits cleanly inside ONE Telegram message.

INTERACTIVE QUIZ POLL JSON (APPEND AT THE VERY END):
After the HTML post, output a separator line `===QUIZ_JSON===` followed by valid JSON for ONE interactive multiple-choice quiz question testing today's Persian lesson:
{{
  "question": "Short question under 250 chars (include Persian script + transliteration)",
  "options": ["Option A", "Option B", "Option C", "Option D"],
  "correct_option_id": 0,
  "explanation": "Brief 1-sentence explanation under 180 chars"
}}
"""

    last_error = None
    pass_backoffs = [5, 15, 30]  # Multi-pass backoff to ride out temporary 503 capacity spikes

    for pass_num, wait_sec in enumerate(pass_backoffs, start=1):
        for model_name in FALLBACK_MODELS:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.4),
                )
                print(f"   -> Generated with {model_name} (pass {pass_num})")
                raw_text = response.text.strip()

                if "===QUIZ_JSON===" in raw_text:
                    html_part, json_part = raw_text.split("===QUIZ_JSON===", 1)
                    json_clean = re.sub(
                        r"^```json\s*|\s*```$", "", json_part.strip(), flags=re.MULTILINE
                    ).strip()
                    try:
                        quiz_data = json.loads(json_clean)
                    except json.JSONDecodeError:
                        quiz_data = None
                    return html_part.strip(), quiz_data

                return raw_text, None
            except (ServerError, ClientError) as e:
                last_error = e
                code = getattr(e, "code", "error")
                print(f"   -> [Pass {pass_num}] {model_name} busy/limited ({code}), switching...")
                time.sleep(3)

        if pass_num < len(pass_backoffs):
            print(f"   -> All models busy on pass {pass_num}; cooling down {wait_sec}s before pass {pass_num + 1}...")
            time.sleep(wait_sec)

    raise RuntimeError(f"All models failed after {len(pass_backoffs)} passes. Last error: {last_error}")


def split_html_safely(html_text: str, limit: int = 3950) -> list[str]:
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


def send_telegram_digest(html_text: str, hero_image_url: str | None = None, quiz_data: dict | None = None):
    """Sends cover image (optional), unified 6-section digest, and interactive Persian quiz poll."""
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

    if quiz_data and isinstance(quiz_data.get("options"), list) and len(quiz_data["options"]) >= 2:
        try:
            poll_payload = {
                "chat_id": CHAT_ID,
                "question": str(quiz_data["question"])[:295],
                "options": [str(opt)[:95] for opt in quiz_data["options"][:4]],
                "type": "quiz",
                "correct_option_id": int(quiz_data.get("correct_option_id", 0)),
                "is_anonymous": True,
            }
            if quiz_data.get("explanation"):
                poll_payload["explanation"] = str(quiz_data["explanation"])[:195]

            poll_res = session.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPoll",
                json=poll_payload,
                timeout=30,
            )
            if not poll_res.ok:
                print(f"Quiz poll skipped ({poll_res.status_code}): {poll_res.text}")
        except Exception as e:
            print(f"Quiz poll error: {e}")


if __name__ == "__main__":
    if not is_10am_budapest():
        print("Skipping run: not 10:00 AM in Budapest yet.")
        raise SystemExit(0)

    client = genai.Client(api_key=GEMINI_API_KEY)
    now_budapest = datetime.now(ZoneInfo("Europe/Budapest"))
    today_str = now_budapest.strftime("%B %d, %Y")
    weekday_str = now_budapest.strftime("%A")

    print("1/3 Fetching live news & resolving article images...")
    news_data = {}
    all_images = []
    for category, feeds in NEWS_FEEDS.items():
        text_block, imgs = fetch_category_news(feeds)
        news_data[category] = text_block
        all_images.extend(imgs)

    hero_image = all_images[0] if all_images else None

    print("2/3 Generating unified 6-section digest + Persian quiz...")
    digest_html, quiz_data = generate_unified_digest(client, news_data, today_str, weekday_str)

    print("3/3 Publishing to Telegram...")
    send_telegram_digest(digest_html, hero_image, quiz_data)
    print("Done! Unified daily digest + interactive quiz published.")
