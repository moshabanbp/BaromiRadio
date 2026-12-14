import json
import os
import random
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
    "gemini-3.5-flash-lite",
    "gemini-3-flash",
    "gemini-3.5-flash",
]

# Natural, warm Hungarian compliments randomly rotated at the end of Section 1
DORTI_COMPLIMENTS_HU = [
    "Gyönyörű vagy ma, Dorti.",
    "Fantasztikusan nézel ki ma, Dorti!",
    "Ragyogsz ma, Dorti.",
    "Csodásan festesz ma, Dorti!",
    "Lenyűgöző vagy ma, Dorti.",
    "Elképesztően csinos vagy ma, Dorti!",
    "Mesésen nézel ki ma, Dorti.",
    "Igazán ragyogó vagy ma, Dorti!",
    "Szuperül nézel ki ma, Dorti!",
    "Varázslatos vagy ma, Dorti.",
    "Nagyon csinos vagy ma, Dorti!",
    "Káprázatosan festesz ma, Dorti!",
]

# Verified women's smart-casual office lookbook photos grouped by Budapest weather (0 API tokens)
OUTFIT_PHOTO_STACK = {
    # <= 3°C: Heavy wool coats, warm knitwear & winter office layering
    "freezing": [
        "https://images.pexels.com/photos/19315969/pexels-photo-19315969.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/19371810/pexels-photo-19371810.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/14979425/pexels-photo-14979425.jpeg?auto=compress&cs=tinysrgb&w=900",
    ],
    # 4°C - 10°C: Structured wool/tailored coats & turtleneck knits
    "cold": [
        "https://images.pexels.com/photos/19270117/pexels-photo-19270117.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/19166087/pexels-photo-19166087.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/1130752/pexels-photo-1130752.png?auto=compress&cs=tinysrgb&w=900",
    ],
    # >= 50% rain/drizzle chance: Belted trench coats & commuter-ready smart-casual layers
    "rain": [
        "https://images.pexels.com/photos/3025575/pexels-photo-3025575.png?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/18904225/pexels-photo-18904225.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/40802027/pexels-photo-40802027.jpeg?auto=compress&cs=tinysrgb&w=900",
    ],
    # 11°C - 20°C: Tailored blazers, crisp tops & smart-casual office trousers
    "mild": [
        "https://images.pexels.com/photos/5900416/pexels-photo-5900416.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/11493115/pexels-photo-11493115.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/13070045/pexels-photo-13070045.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/7139628/pexels-photo-7139628.jpeg?auto=compress&cs=tinysrgb&w=900",
    ],
    # >= 21°C: Breathable crisp blouses, tailored trousers & polished warm-weather office outfits
    "warm": [
        "https://images.pexels.com/photos/15221657/pexels-photo-15221657.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/29124228/pexels-photo-29124228.jpeg?auto=compress&cs=tinysrgb&w=900",
        "https://images.pexels.com/photos/1270000/pexels-photo-1270000.jpeg?auto=compress&cs=tinysrgb&w=900",
    ],
}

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
    """Allows morning execution between 8:00 AM and 11:59 AM Europe/Budapest time so delayed cron runs still publish."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    budapest_now = datetime.now(ZoneInfo("Europe/Budapest"))
    return 8 <= budapest_now.hour <= 11


def fetch_budapest_weather() -> tuple[str, dict]:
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
        summary = (
            f"Condition: {condition} | Low: {t_min}°C, High: {t_max}°C | "
            f"Precipitation chance: {rain_prob}% | Max wind: {wind_max} km/h"
        )
        return summary, {"t_min": t_min, "t_max": t_max, "rain_prob": rain_prob, "code": code}
    except Exception as e:
        print(f"Warning: weather fetch failed: {e}")
        return (
            "Weather data temporarily unavailable — base outfit advice on typical seasonal Budapest weather for today's date.",
            {"t_min": 4, "t_max": 12, "rain_prob": 20, "code": 2},
        )


def pick_outfit_from_stack(
    weather_meta: dict,
    used_outfit_urls: list[str] | None = None,
    last_outfit_url: str | None = None,
) -> tuple[str, str, list[str]]:
    """
    Selects a women's smart-casual office lookbook photo matched to today's Budapest weather.
    Never repeats a photo until every photo in the current weather bucket has been used.
    """
    t_max = weather_meta.get("t_max", 12)
    rain_prob = weather_meta.get("rain_prob", 0)
    code = weather_meta.get("code", 0)

    rain_codes = {51, 53, 55, 61, 63, 65, 80, 81, 82, 95}

    if (rain_prob >= 50 or code in rain_codes) and t_max > 3:
        bucket = "rain"
    elif t_max <= 3:
        bucket = "freezing"
    elif t_max <= 10:
        bucket = "cold"
    elif t_max <= 20:
        bucket = "mild"
    else:
        bucket = "warm"

    candidates = OUTFIT_PHOTO_STACK[bucket]
    used_list = list(used_outfit_urls or [])
    if last_outfit_url and last_outfit_url not in used_list:
        used_list.append(last_outfit_url)

    unused = [u for u in candidates if u not in used_list]

    if not unused:
        # All photos in this bucket have been shown: reset only this bucket's history,
        # while still excluding the very last photo shown so it doesn't repeat back-to-back.
        used_list = [u for u in used_list if u not in candidates]
        unused = [u for u in candidates if u != last_outfit_url] or candidates
        print(f"   -> All photos in '{bucket}' were used; reshuffling '{bucket}' cycle.")

    chosen_url = random.choice(unused)
    used_list.append(chosen_url)
    print(f"   -> Selected '{bucket}' lookbook photo ({len([u for u in candidates if u in used_list])}/{len(candidates)} used in cycle)")
    return chosen_url, bucket, used_list


def load_persian_state() -> dict:
    """Loads yesterday's Persian lesson, covered topics, and outfit photo history."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: could not read {STATE_FILE}: {e}")
    return {
        "yesterday_lesson": None,
        "covered_topics": [],
        "last_outfit_url": None,
        "used_outfit_urls": [],
    }


def save_persian_state(state: dict):
    """Saves today's Persian lesson and outfit photo history for tomorrow's run."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def resolve_article_url(google_rss_url: str) -> str:
    """Resolves Google News redirect to the real article URL."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = requests.head(google_rss_url, headers=headers, timeout=6, allow_redirects=True)
        return resp.url
    except Exception:
        return google_rss_url


def fetch_category_news(feeds: list[dict], max_items_per_feed: int = 5) -> str:
    """Fetches headlines gently to avoid 429 rate limits and resolves top article links."""
    articles = []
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
                    real_url = resolve_article_url(rss_link) if idx < 3 else rss_link
                    articles.append(f"- {title} ({pub_date}) | Link: {real_url}")
        except Exception as e:
            print(f"Warning: feed fetch failed for '{feed['query']}': {e}")
        time.sleep(1.5)

    return "\n".join(articles) if articles else "No recent articles found."


def generate_unified_digest(
    client: genai.Client,
    news_data: dict[str, str],
    weather_info: str,
    weather_bucket: str,
    persian_state: dict,
    date_str: str,
    weekday_str: str,
    compliment_hu: str,
) -> tuple[str, dict | None, dict | None]:
    yesterday_lesson = persian_state.get("yesterday_lesson")
    covered_topics = persian_state.get("covered_topics", [])

    bucket_style_hints = {
        "freezing": "warm wool coat, fine-knit turtleneck, tailored trousers/skirt, and ankle boots",
        "cold": "structured mid-weight wool coat, knit top, tailored trousers, and loafers/boots",
        "rain": "classic belted trench coat, layered smart-casual separates, and weather-safe leather loafers/boots",
        "mild": "tailored blazer, crisp blouse or fine knit, tailored trousers, and loafers",
        "warm": "breathable crisp shirt or silk/cotton blouse, tailored light trousers, and sleek flats/loafers",
    }
    outfit_hint = bucket_style_hints.get(weather_bucket, "smart-casual office blazer and tailored trousers")

    if yesterday_lesson:
        yesterday_block = f"""
[YESTERDAY'S PERSIAN LESSON — MUST BE TESTED IN TODAY'S QUIZ]
Topic: {yesterday_lesson.get('topic', '')}
Summary & Examples Taught Yesterday:
{yesterday_lesson.get('summary', '')}
"""
        quiz_instruction = """Generate 4 practice questions (and the Telegram Quiz Poll at the end) that strictly test <b>YESTERDAY'S PERSIAN LESSON</b> shown above using <b>informal, everyday spoken Persian (محاوره‌ای / Tehrani colloquial conjugations)</b>! Do NOT test today's new lesson yet—today's new lesson will be tested tomorrow."""
    else:
        yesterday_block = "[NO PREVIOUS LESSON SAVED YET — FIRST DAY RUN]"
        quiz_instruction = """Since this is Day 1 (no previous lesson saved yet), test a foundational A2–B1 everyday <b>spoken/colloquial</b> Persian expression (with informal conjugation) in the 4 practice questions and Telegram Quiz Poll, while introducing today's new spoken lesson to be tested tomorrow."""

    prompt = f"""
Today is {weekday_str}, {date_str} (Europe/Budapest timezone).
Create ONE well-structured daily Telegram digest containing the 7 sections below, PLUS a JSON block at the very end for the interactive Telegram Quiz Poll and saving today's Persian lesson for tomorrow.

=== RAW INPUTS ===
[TODAY'S BUDAPEST WEATHER FORECAST]
{weather_info}
(Selected outfit weather tier: {weather_bucket} — align styling advice with: {outfit_hint})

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
- Suggest a fashionable, inspiring women's smart-casual office outfit in Hungarian (matching the {weather_bucket} styling direction above: {outfit_hint}) so it aligns seamlessly with today's weather and lookbook photo.
- End this section on its own line with this exact Hungarian sentence: <i>{compliment_hu}</i>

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

<b>6. 🇮🇷 Everyday Spoken Persian (A2–B1): Today's Lesson &amp; Yesterday's Quiz</b>
- <b>CRITICAL STYLE RULE:</b> The goal is fluency in <b>daily, colloquial spoken Persian (محاوره‌ای / Tehrani)</b>—NOT stiff textbook/written Persian! Always use natural informal conjugations and contractions (e.g., «می‌رم» instead of «می‌روم», «می‌خوام» instead of «می‌خواهم», «می‌تونم» instead of «می‌توانم», «داره میاد» instead of «در حال آمدن است», «میشه» instead of «می‌شود», «اومد» instead of «آمد», «اون»/«اینا»/«یه»). You may briefly show the formal equivalent in parentheses only if helpful for contrast.
- <b>Part A — Today's New Lesson (To be tested tomorrow!):</b> Teach ONE new practical colloquial pre-intermediate (A2–B1) Persian concept not in the covered list (e.g., informal verb conjugations, spoken compound verbs, daily filler/connector phrases, relaxed subjunctive, or natural Tehrani conversational patterns). Keep the explanation clear and concise, with 2 natural spoken example sentences (colloquial Persian script + accurate spoken phonetic transliteration + English translation).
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
After the HTML post, output a separator line `===QUIZ_JSON===` followed by valid JSON containing BOTH the interactive Telegram Quiz Poll (testing YESTERDAY'S lesson in colloquial spoken Persian) AND today's new colloquial Persian lesson (saved for tomorrow's quiz).
CRITICAL FOR POLL RANDOMIZATION: Put ONLY the single right answer in "correct_answer" and put 3 plausible wrong answers in "distractors" (do NOT include the right answer inside "distractors"):
{{
  "poll": {{
    "question": "Short question under 250 chars testing YESTERDAY'S lesson in informal spoken Persian (include colloquial Persian script + transliteration)",
    "correct_answer": "The single right colloquial option under 95 chars",
    "distractors": ["Wrong option 1", "Wrong option 2", "Wrong option 3"],
    "explanation": "Brief 1-sentence explanation under 180 chars"
  }},
  "today_lesson": {{
    "topic": "Short title of today's new colloquial Persian lesson",
    "summary": "Concise summary of the informal rule/conjugation, key spoken vocabulary, and both colloquial example sentences taught today so tomorrow's run can quiz on it accurately."
  }}
}}
"""

    last_error = None
    pass_backoffs = [5, 15, 30, 45]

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
                if code == 404:
                    print(f"   -> {model_name} not found (404), trying next model...")
                    continue
                print(f"   -> [Pass {pass_num}] {model_name} unavailable ({code}), waiting {wait_sec}s...")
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


def send_telegram_digest(
    html_text: str,
    outfit_photo_url: str | None = None,
    quiz_data: dict | None = None,
):
    """Sends stack outfit photo, unified 7-section digest, and shuffled Persian quiz poll."""
    session = get_retry_session()
    caption = "👗 Mai smart-casual irodai szett-inspiráció (Budapesti időjáráshoz igazítva)"

    if outfit_photo_url:
        try:
            photo_res = session.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                json={"chat_id": CHAT_ID, "photo": outfit_photo_url, "caption": caption},
                timeout=30,
            )
            if not photo_res.ok:
                print(f"Outfit photo skipped ({photo_res.status_code}): {photo_res.text}")
        except requests.RequestException as e:
            print(f"Outfit photo error: {e}")

    msg_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    for chunk in split_html_safely(html_text):
        payload = {
            "chat_id": CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        res = session.post(msg_url, json=payload, timeout=30)
        if not res.ok:
            print(f"Telegram API error: {res.text}")
        res.raise_for_status()

    if quiz_data:
        try:
            if quiz_data.get("correct_answer") and isinstance(quiz_data.get("distractors"), list):
                correct = str(quiz_data["correct_answer"]).strip()[:95]
                distractors = [
                    str(d).strip()[:95]
                    for d in quiz_data["distractors"]
                    if str(d).strip() and str(d).strip() != correct
                ][:3]
                options = [correct, *distractors]
                random.shuffle(options)
                correct_id = options.index(correct)
            elif isinstance(quiz_data.get("options"), list) and len(quiz_data["options"]) >= 2:
                raw_opts = [str(opt).strip()[:95] for opt in quiz_data["options"][:4]]
                orig_idx = int(quiz_data.get("correct_option_id", 0))
                correct = raw_opts[orig_idx] if 0 <= orig_idx < len(raw_opts) else raw_opts[0]
                options = raw_opts[:]
                random.shuffle(options)
                correct_id = options.index(correct)
            else:
                options = []
                correct_id = 0

            if len(options) >= 2:
                poll_payload = {
                    "chat_id": CHAT_ID,
                    "question": str(quiz_data["question"])[:295],
                    "options": options,
                    "type": "quiz",
                    "correct_option_id": correct_id,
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
        print("Skipping run: not 8:00 AM–11:59 AM in Budapest yet.")
        raise SystemExit(0)

    client = genai.Client(api_key=GEMINI_API_KEY)
    now_budapest = datetime.now(ZoneInfo("Europe/Budapest"))
    today_str = now_budapest.strftime("%B %d, %Y")
    weekday_str = now_budapest.strftime("%A")
    today_compliment = random.choice(DORTI_COMPLIMENTS_HU)

    print("1/5 Fetching Budapest weather & yesterday's Persian lesson...")
    weather_info, weather_meta = fetch_budapest_weather()
    persian_state = load_persian_state()

    print("2/5 Selecting weather-matched women's smart-casual office outfit from stack...")
    outfit_photo_url, weather_bucket, updated_used_urls = pick_outfit_from_stack(
        weather_meta,
        persian_state.get("used_outfit_urls", []),
        persian_state.get("last_outfit_url"),
    )

    print("3/5 Fetching live news...")
    news_data = {}
    for category, feeds in NEWS_FEEDS.items():
        news_data[category] = fetch_category_news(feeds)

    print("4/5 Generating unified 7-section digest + colloquial Persian quiz...")
    digest_html, quiz_data, today_lesson = generate_unified_digest(
        client,
        news_data,
        weather_info,
        weather_bucket,
        persian_state,
        today_str,
        weekday_str,
        today_compliment,
    )

    print("5/5 Publishing to Telegram & saving today's state for tomorrow...")
    send_telegram_digest(digest_html, outfit_photo_url, quiz_data)

    covered = persian_state.get("covered_topics", [])
    next_yesterday = persian_state.get("yesterday_lesson")
    if today_lesson and today_lesson.get("topic"):
        covered.append(today_lesson["topic"])
        next_yesterday = today_lesson

    save_persian_state({
        "date": today_str,
        "yesterday_lesson": next_yesterday,
        "covered_topics": covered[-40:],
        "last_outfit_url": outfit_photo_url,
        "used_outfit_urls": updated_used_urls,
    })

    print("Done! Unified daily digest + weather-matched office outfit photo + colloquial quiz published.")
