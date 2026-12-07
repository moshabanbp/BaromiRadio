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

STATE_FILE = "persian_state.json"

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()

WMO_WEATHER_CODES = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Foggy",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    95: "Thunderstorm",
}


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


def is_8am_budapest() -> bool:
    """Ensures exact 8:00 AM Europe/Budapest execution across winter (CET) and summer (CEST)."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    budapest_now = datetime.now(ZoneInfo("Europe/Budapest"))
    return budapest_now.hour == 8


def fetch_budapest_weather() -> str:
    """Fetches today's Budapest weather forecast via Open-Meteo (100% free, no API key)."""
    url = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude=47.4979&longitude=19.0402"
        "&daily=weathercode,temperature_2m_max,temperature_2m_min,precipitation_probability_max,windspeed_10m_max"
        "&timezone=Europe%2FBudapest&forecast_days=1"
    )
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        daily = resp.json()["daily"]
        code = daily["weathercode"][0]
        condition = WMO_WEATHER_CODES.get(code, "Variable clouds")
        t_min = daily["temperature_2m_min"][0]
        t_max = daily["temperature_2m_max"][0]
        rain_prob = daily["precipitation_probability_max"][0]
        wind_max = daily["windspeed_10m_max"][0]
        return (
            f"Condition: {condition} | Low: {t_min}°C, High: {t_max}°C | "
            f"Precipitation chance: {rain_prob}% | Max wind: {wind_max} km/h"
        )
    except Exception as e:
        print(f"Warning: weather fetch failed: {e}")
        return "Weather data temporarily unavailable — base outfit advice on typical seasonal Budapest weather for today's date."


def load_persian_state() -> dict:
    """Loads yesterday's Persian lesson and history of covered topics."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: could not read {STATE_FILE}: {e}")
    return {"yesterday_lesson": None, "covered_topics": []}


def save_persian_state(state: dict):
    """Saves today's Persian lesson so tomorrow's run can quiz on it."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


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
        time.sleep(1.5)

    text_block = "\n".join(articles) if articles else "No recent articles found."
    return text_block, images


def generate_unified_digest(
    client: genai.Client,
    news_data: dict[str, str],
    weather_info: str,
    persian_state: dict,
    date_str: str,
    weekday_str: str,
) -> tuple[str, dict | None, dict | None]:
    yesterday_lesson = persian_state.get("yesterday_lesson")
    covered_topics = persian_state.get("covered_topics", [])

    if yesterday_lesson:
        yesterday_block = f"""
[YESTERDAY'S PERSIAN LESSON — MUST BE TESTED IN TODAY'S QUIZ]
Topic: {yesterday_lesson.get('topic', '')}
Summary & Examples Taught Yesterday:
{yesterday_lesson.get('summary', '')}
"""
        quiz_instruction = (
            "Generate 4 practice questions (and the Telegram Quiz Poll at the end) that strictly test "
            "<b>YESTERDAY'S PERSIAN LESSON</b> shown above! Do NOT test today's new lesson yet—today's new lesson will be tested tomorrow."
        )
    else:
        yesterday_block = "[NO PREVIOUS LESSON SAVED YET — FIRST DAY RUN]"
        quiz_instruction = (
            "Since this is Day 1 (no previous lesson saved yet), test a foundational A2–B1 everyday Persian expression "
            "in the 4 practice questions and Telegram Quiz Poll, while introducing today's new lesson to be tested tomorrow."
        )

    prompt = f"""
Today is {weekday_str}, {date_str} (Europe/Budapest timezone).
Create ONE well-structured daily Telegram digest containing the 7 sections below, PLUS a JSON block at the very end for the interactive Telegram Quiz Poll and saving today's Persian lesson for tomorrow.

=== RAW INPUTS ===
[TODAY'S BUDAPEST WEATHER FORECAST]
{weather_info}

[BUDAPEST & HUNGARY HEADLINES]
{news_data['budapest_news']}

[IRAN & TEHRAN HEADLINES]
{news_data['iran_news']}

[BUDAPEST EVENTS & CONCERTS HEADLINES]
{news_data['budapest_events']}

{yesterday_block}

[ALREADY COVERED PERSIAN TOPICS (DO NOT REPEAT)]
{", ".join(covered_topics[-25:]) if covered_topics else "None yet"}
==================

REQUIRED TELEGRAM HTML POST STRUCTURE:

<b>☀️ Daily Pulse — {weekday_str}, {date_str}</b>

<b>1. 🌤️ Budapesti időjárás és öltözködési tipp</b>
- <b>CRITICAL: Write this entire Section 1 in natural, warm, fluent Hungarian!</b>
- Summarize today's Budapest forecast (temperature range in °C, sky/precipitation, wind) in 1–2 crisp Hungarian sentences.
- Suggest a stylish, practical women's outfit in Hungarian tailored specifically to today's weather conditions.
- End this section on its own line with the exact Hungarian sentence: <i>Gyönyörű vagy ma, Dorti.</i>

<b>2. 📅 Calendar, Holidays &amp; Name Day</b>
- <b>Hungarian Name Day (Névnap):</b> State the official Hungarian name day(s) for {date_str}.
- <b>Holidays &amp; Special Observances (Hungary, Iran &amp; Turkey):</b> Check whether {date_str} is a public holiday, national day, or notable cultural/observance day in Hungary, Iran (including Solar Hijri calendar observances if applicable), or Turkey. Explain briefly if there is one, or state clearly if it is a regular day across all three countries.

<b>3. 🇭🇺 Budapest &amp; Hungary News</b>
- Pick 2–3 notable or interesting news stories from Hungary/Budapest based strictly on the headlines above.
- Summarize each in 1–2 clear English sentences with <a href="URL">Read more</a> at the end.

<b>4. 🇮🇷 Irán és Teherán — Hírek (Magyarul)</b>
- Pick 2–3 important political, economic, or general news items about Iran/Tehran from the headlines above.
- <b>CRITICAL: Write this entire section in natural, fluent Hungarian!</b>
- Summarize each item in 1–2 sentences in Hungarian, ending with <a href="URL">Bővebben</a>.

<b>5. 💡 Did You Know? (Fact of the Day)</b>
- Share 1 genuinely surprising, funny, or fascinating science, history, or nature fact in 2–3 engaging English sentences.

<b>6. 🇮🇷 Pre-Intermediate Persian (A2–B1): Today's Lesson &amp; Yesterday's Quiz</b>
- <b>Part A — Today's New Lesson (To be tested tomorrow!):</b> Teach ONE new practical pre-intermediate (A2–B1) Persian concept not in the covered list (e.g., everyday spoken vs. formal structure, useful compound verbs, connectors like «با اینکه» / «هرچند», subjunctive mood «التزامی», or natural conversational expressions). Keep the explanation clear and concise, with 2 natural example sentences (Persian script + phonetic transliteration + English translation).
- <b>Part B — Quiz on Yesterday's Lesson (Tap blurred text to reveal answers):</b>
  {quiz_instruction}
  1) Question 1 — <tg-spoiler>Answer 1</tg-spoiler>
  2) Question 2 — <tg-spoiler>Answer 2</tg-spoiler>
  3) Question 3 — <tg-spoiler>Answer 3</tg-spoiler>
  4) Question 4 — <tg-spoiler>Answer 4</tg-spoiler>

<b>7. 🎶 Budapest Concerts &amp; Events (Next 7 Days)</b>
- Pick 2–3 interesting concerts, exhibitions, or cultural events happening in Budapest within the next 7 days based on the headlines above. Include the date, venue (if mentioned), and <a href="URL">Details</a>.

STRICT FORMATTING RULES:
1. Never invent news facts or URLs. Use only the provided URLs for sections 3, 4, and 7.
2. Use ONLY Telegram-safe HTML tags: <b>bold</b>, <i>italic</i>, <code>code</code>, <tg-spoiler>spoiler</tg-spoiler>, and <a href="URL">text</a>.
3. NEVER use Markdown (**, ##, *, [text](url)). Escape any stray '&' as '&amp;'.
4. Keep the HTML post concise (around 3,500–3,900 characters) so every section is crisp and easy to read.

METADATA JSON (APPEND AT THE VERY END):
After the HTML post, output a separator line `===QUIZ_JSON===` followed by valid JSON containing BOTH the interactive Telegram Quiz Poll (testing YESTERDAY'S lesson) AND today's new Persian lesson (saved for tomorrow's quiz):
{{
  "poll": {{
    "question": "Short question under 250 chars testing YESTERDAY'S lesson (include Persian script + transliteration)",
    "options": ["Option A", "Option B", "Option C", "Option D"],
    "correct_option_id": 0,
    "explanation": "Brief 1-sentence explanation under 180 chars"
  }},
  "today_lesson": {{
    "topic": "Short title of today's new Persian lesson",
    "summary": "Concise summary of the rule, key vocabulary, and both example sentences taught today so tomorrow's run can quiz on it accurately."
  }}
}}
"""

    last_error = None
    pass_backoffs = [5, 15, 30]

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
                        parsed = json.loads(json_clean)
                        poll_data = parsed.get("poll")
                        today_lesson = parsed.get("today_lesson")
                        return html_part.strip(), poll_data, today_lesson
                    except json.JSONDecodeError:
                        return html_part.strip(), None, None

                return raw_text, None, None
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
    """Sends cover image (optional), unified 7-section digest, and interactive Persian quiz poll."""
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
    if not is_8am_budapest():
        print("Skipping run: not 8:00 AM in Budapest yet.")
        raise SystemExit(0)

    client = genai.Client(api_key=GEMINI_API_KEY)
    now_budapest = datetime.now(ZoneInfo("Europe/Budapest"))
    today_str = now_budapest.strftime("%B %d, %Y")
    weekday_str = now_budapest.strftime("%A")

    print("1/4 Fetching Budapest weather & yesterday's Persian lesson...")
    weather_info = fetch_budapest_weather()
    persian_state = load_persian_state()

    print("2/4 Fetching live news & resolving article images...")
    news_data = {}
    all_images = []
    for category, feeds in NEWS_FEEDS.items():
        text_block, imgs = fetch_category_news(feeds)
        news_data[category] = text_block
        all_images.extend(imgs)

    hero_image = all_images[0] if all_images else None

    print("3/4 Generating unified 7-section digest + Persian quiz...")
    digest_html, quiz_data, today_lesson = generate_unified_digest(
        client, news_data, weather_info, persian_state, today_str, weekday_str
    )

    print("4/4 Publishing to Telegram & saving today's Persian lesson for tomorrow...")
    send_telegram_digest(digest_html, hero_image, quiz_data)

    if today_lesson and today_lesson.get("topic"):
        covered = persian_state.get("covered_topics", [])
        covered.append(today_lesson["topic"])
        save_persian_state({
            "date": today_str,
            "yesterday_lesson": today_lesson,
            "covered_topics": covered[-40:],
        })

    print("Done! Unified daily digest + interactive quiz published.")
