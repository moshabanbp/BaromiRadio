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
    "gemini-2.5-flash-lite",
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

# Curated stack of women's smart-casual office outfit photos by weather (0 API tokens used)
OUTFIT_PHOTO_STACK = {
    "cold": [
        "https://images.unsplash.com/photo-1539533018447-63fcce2678e3?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1548624313-0396c75e4b1a?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1551488831-00ddcb6c6bd3?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1485968579580-b6d095142e6e?auto=format&fit=crop&w=900&q=85",
    ],
    "rain": [
        "https://images.unsplash.com/photo-1591047139829-d91aecb6caea?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1520975954732-35dd22299614?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1544441893-675973e31985?auto=format&fit=crop&w=900&q=85",
    ],
    "mild": [
        "https://images.unsplash.com/photo-1515886657613-9f3515b0c78f?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1483985988355-763728e1935b?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1594633312681-425c7b97ccd1?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1584917865442-de89df76afd3?auto=format&fit=crop&w=900&q=85",
    ],
    "warm": [
        "https://images.unsplash.com/photo-1509631179647-0177331693ae?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1496747611176-843222e1e57c?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1581044777550-4cfa60707c03?auto=format&fit=crop&w=900&q=85",
        "https://images.unsplash.com/photo-1572804013309-59a88b7e92f1?auto=format&fit=crop&w=900&q=85",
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
    """Ensures exact 8:00 AM Europe/Budapest execution across winter (CET) and summer (CEST)."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    budapest_now = datetime.now(ZoneInfo("Europe/Budapest"))
    return budapest_now.hour == 8


def fetch_budapest_weather() -> tuple[str, dict]:
    """
    Combines two high-resolution European weather engines (100% free, no API key):
      1) DWD ICON-EU (7 km high-res European model) for daytime hours (07:00–20:00)
      2) MET Norway / Yr.no (api.met.no) for cross-verified temperature & precipitation
    """
    budapest_tz = ZoneInfo("Europe/Budapest")
    today_iso = datetime.now(budapest_tz).strftime("%Y-%m-%d")

    icon_temps, icon_feels, icon_rain_probs, icon_winds = [], [], [], []
    condition = "Variable clouds"

    # 1. DWD ICON-EU high-resolution hourly forecast (filtered to daytime 07:00–20:00)
    try:
        icon_url = (
            "https://api.open-meteo.com/v1/forecast"
            "?latitude=47.4979&longitude=19.0402"
            "&models=icon_eu"
            "&hourly=temperature_2m,apparent_temperature,precipitation_probability,weathercode,windspeed_10m"
            "&timezone=Europe%2FBudapest&forecast_days=1"
        )
        resp = requests.get(icon_url, timeout=15)
        resp.raise_for_status()
        hourly = resp.json()["hourly"]

        daytime_codes = []
        for idx, ts in enumerate(hourly["time"]):
            if ts.startswith(today_iso):
                hour = int(ts.split("T")[1].split(":")[0])
                if 7 <= hour <= 20:
                    if hourly["temperature_2m"][idx] is not None:
                        icon_temps.append(hourly["temperature_2m"][idx])
                    if hourly["apparent_temperature"][idx] is not None:
                        icon_feels.append(hourly["apparent_temperature"][idx])
                    if hourly["precipitation_probability"][idx] is not None:
                        icon_rain_probs.append(hourly["precipitation_probability"][idx])
                    if hourly["windspeed_10m"][idx] is not None:
                        icon_winds.append(hourly["windspeed_10m"][idx])
                    if hourly["weathercode"][idx] is not None:
                        daytime_codes.append(hourly["weathercode"][idx])

        if daytime_codes:
            # Pick the most dominant / significant daytime weather condition
            dominant_code = max(set(daytime_codes), key=daytime_codes.count)
            condition = WMO_WEATHER_CODES.get(dominant_code, "Variable clouds")
    except Exception as e:
        print(f"Warning: DWD ICON-EU fetch failed: {e}")

    # 2. MET Norway (Yr.no) cross-check for Central Europe
    met_temps, met_precip_mm = [], []
    try:
        met_url = "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat=47.4979&lon=19.0402"
        met_headers = {"User-Agent": "BaromiRadioBudapest/1.0 github.com/BaromiRadio"}
        m_resp = requests.get(met_url, headers=met_headers, timeout=15)
        m_resp.raise_for_status()
        timeseries = m_resp.json()["properties"]["timeseries"]

        for entry in timeseries:
            utc_dt = datetime.fromisoformat(entry["time"].replace("Z", "+00:00"))
            local_dt = utc_dt.astimezone(budapest_tz)
            if local_dt.strftime("%Y-%m-%d") == today_iso and 7 <= local_dt.hour <= 20:
                details = entry["data"]["instant"]["details"]
                met_temps.append(details["air_temperature"])
                next_1h = entry["data"].get("next_1_hours", {}).get("details", {})
                if "precipitation_amount" in next_1h:
                    met_precip_mm.append(next_1h["precipitation_amount"])
    except Exception as e:
        print(f"Warning: MET Norway (Yr.no) fetch failed: {e}")

    # Blend both models cleanly
    if icon_temps and met_temps:
        t_min = round((min(icon_temps) + min(met_temps)) / 2, 1)
        t_max = round((max(icon_temps) + max(met_temps)) / 2, 1)
    elif icon_temps:
        t_min, t_max = round(min(icon_temps), 1), round(max(icon_temps), 1)
    elif met_temps:
        t_min, t_max = round(min(met_temps), 1), round(max(met_temps), 1)
    else:
        return (
            """Weather data temporarily unavailable — base outfit advice on typical seasonal Budapest weather for today's date.""",
            {"t_max": 12, "rain_prob": 20},
        )

    feels_min = round(min(icon_feels), 1) if icon_feels else t_min
    feels_max = round(max(icon_feels), 1) if icon_feels else t_max
    rain_prob = max(icon_rain_probs) if icon_rain_probs else (70 if sum(met_precip_mm) >= 0.5 else 10)
    total_rain_mm = round(sum(met_precip_mm), 1)
    wind_max = round(max(icon_winds)) if icon_winds else 15

    summary = (
        f"Source: DWD ICON-EU + MET Norway (Yr.no) Daytime Consensus (07:00–20:00) | "
        f"Condition: {condition} | Daytime Temp: {t_min}°C to {t_max}°C "
        f"(Feels like: {feels_min}°C to {feels_max}°C) | "
        f"Precipitation chance: {rain_prob}% (~{total_rain_mm} mm) | Max wind: {wind_max} km/h"
    )
    print(f"   -> {summary}")
    return summary, {"t_max": feels_max, "rain_prob": rain_prob}


def pick_outfit_from_stack(weather_meta: dict) -> str:
    """Selects a random women's smart-casual office outfit photo from the curated weather stack."""
    t_max = weather_meta.get("t_max", 12)
    rain_prob = weather_meta.get("rain_prob", 0)

    if rain_prob >= 50:
        bucket = "rain"
    elif t_max <= 9:
        bucket = "cold"
    elif t_max <= 20:
        bucket = "mild"
    else:
        bucket = "warm"

    chosen_url = random.choice(OUTFIT_PHOTO_STACK[bucket])
    print(f"   -> Selected '{bucket}' outfit photo from stack")
    return chosen_url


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
    persian_state: dict,
    date_str: str,
    weekday_str: str,
    compliment_hu: str,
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
        quiz_instruction = """Generate 4 practice questions (and the Telegram Quiz Poll at the end) that strictly test <b>YESTERDAY'S PERSIAN LESSON</b> shown above! Do NOT test today's new lesson yet—today's new lesson will be tested tomorrow."""
    else:
        yesterday_block = "[NO PREVIOUS LESSON SAVED YET — FIRST DAY RUN]"
        quiz_instruction = """Since this is Day 1 (no previous lesson saved yet), test a foundational A2–B1 everyday Persian expression in the 4 practice questions and Telegram Quiz Poll, while introducing today's new lesson to be tested tomorrow."""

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
- Summarize today's daytime Budapest forecast (temperature range in °C, feels-like temperature, sky/precipitation, wind) in 1–2 crisp Hungarian sentences.
- Suggest a stylish, practical women's semi-casual office outfit in Hungarian tailored specifically to today's weather conditions.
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
After the HTML post, output a separator line `===QUIZ_JSON===` followed by valid JSON containing BOTH the interactive Telegram Quiz Poll (testing YESTERDAY'S lesson) AND today's new Persian lesson (saved for tomorrow's quiz).
CRITICAL FOR POLL RANDOMIZATION: Put ONLY the single right answer in "correct_answer" and put 3 plausible wrong answers in "distractors" (do NOT include the right answer inside "distractors"):
{{
  "poll": {{
    "question": "Short question under 250 chars testing YESTERDAY'S lesson (include Persian script + transliteration)",
    "correct_answer": "The single right option under 95 chars",
    "distractors": ["Wrong option 1", "Wrong option 2", "Wrong option 3"],
    "explanation": "Brief 1-sentence explanation under 180 chars"
  }},
  "today_lesson": {{
    "topic": "Short title of today's new Persian lesson",
    "summary": "Concise summary of the rule, key vocabulary, and both example sentences taught today so tomorrow's run can quiz on it accurately."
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
    caption = "👗 Mai szett-inspiráció (Budapesti időjáráshoz igazítva)"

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
        print("Skipping run: not 8:00 AM in Budapest yet.")
        raise SystemExit(0)

    client = genai.Client(api_key=GEMINI_API_KEY)
    now_budapest = datetime.now(ZoneInfo("Europe/Budapest"))
    today_str = now_budapest.strftime("%B %d, %Y")
    weekday_str = now_budapest.strftime("%A")
    today_compliment = random.choice(DORTI_COMPLIMENTS_HU)

    print("1/5 Fetching Budapest weather (ICON-EU + MET Norway) & yesterday's Persian lesson...")
    weather_info, weather_meta = fetch_budapest_weather()
    persian_state = load_persian_state()

    print("2/5 Selecting weather-matched women's smart-casual office outfit from stack...")
    outfit_photo_url = pick_outfit_from_stack(weather_meta)

    print("3/5 Fetching live news...")
    news_data = {}
    for category, feeds in NEWS_FEEDS.items():
        news_data[category] = fetch_category_news(feeds)

    print("4/5 Generating unified 7-section digest + Persian quiz...")
    digest_html, quiz_data, today_lesson = generate_unified_digest(
        client, news_data, weather_info, persian_state, today_str, weekday_str, today_compliment
    )

    print("5/5 Publishing to Telegram & saving today's Persian lesson for tomorrow...")
    send_telegram_digest(digest_html, outfit_photo_url, quiz_data)

    if today_lesson and today_lesson.get("topic"):
        covered = persian_state.get("covered_topics", [])
        covered.append(today_lesson["topic"])
        save_persian_state({
            "date": today_str,
            "yesterday_lesson": today_lesson,
            "covered_topics": covered[-40:],
        })

    print("Done! Unified daily digest + stack outfit photo + randomized quiz published.")
