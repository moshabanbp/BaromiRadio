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

# Active Gemini models ordered from fastest/primary to proven high-availability fallbacks
FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3-flash",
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


def generate_outfit_preview(client: genai.Client, weather_info: str, date_str: str) -> bytes | None:
    """Generates a realistic women's semi-casual office outfit preview matched to today's Budapest weather."""
    outfit_prompt = (
        f"Editorial street-style fashion lookbook photograph of a stylish European woman wearing a chic "
        f"semi-casual office outfit tailored specifically for today's Budapest weather on {date_str}: {weather_info}. "
        f"Smart-casual workplace attire (such as tailored trousers or midi skirt, knitwear or blouse, "
        f"weather-appropriate blazer, trench coat, or wool coat, leather ankle boots or loafers, structured handbag, "
        f"and umbrella only if precipitation is likely). Full-body natural daylight portrait on a clean, understated "
        f"European city street background in Budapest, crisp editorial photography, no text or watermarks."
    )

    # 1. Try Imagen 3 first
    try:
        img_result = client.models.generate_images(
            model="imagen-3.0-generate-002",
            prompt=outfit_prompt,
            config=types.GenerateImagesConfig(
                number_of_images=1,
                aspect_ratio="3:4",
                output_mime_type="image/jpeg",
            ),
        )
        if img_result.generated_images:
            print("   -> Generated outfit preview with imagen-3.0-generate-002")
            return img_result.generated_images[0].image.image_bytes
    except Exception as e:
        print(f"   -> Imagen 3 skipped ({e}), trying Gemini native image generation...")

    # 2. Fallback to Gemini native image generation
    for img_model in ("gemini-2.5-flash-image", "gemini-2.0-flash-exp-image-generation"):
        try:
            resp = client.models.generate_content(
                model=img_model,
                contents=outfit_prompt,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                ),
            )
            for candidate in resp.candidates or []:
                for part in candidate.content.parts or []:
                    if getattr(part, "inline_data", None) and part.inline_data.data:
                        print(f"   -> Generated outfit preview with {img_model}")
                        return part.inline_data.data
        except Exception as e:
            print(f"   -> {img_model} skipped: {e}")

    return None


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
            "Since this is Day 1 (no previous lesson saved yet),
