import subprocess
import sys

# ==========================================
# 0. AUTO-INSTALL DEPENDENCIES IF MISSING
# ==========================================
REQUIRED_PACKAGES = {
    "google.genai": "google-genai",
    "feedparser": "feedparser",
    "requests": "requests",
    "bs4": "beautifulsoup4",
    "googlenewsdecoder": "googlenewsdecoder",
}

missing = []
for module_name, pip_name in REQUIRED_PACKAGES.items():
    try:
        __import__(module_name)
    except ImportError:
        missing.append(pip_name)

if missing:
    print(f"Installing missing packages: {', '.join(missing)}...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *missing])

# ==========================================
# IMPORTS
# ==========================================
import os
import json
import time
import random
import datetime
import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

try:
    from googlenewsdecoder import gnewsdecoder as decode_gnews
except ImportError:
    from googlenewsdecoder import new_decoderv1 as decode_gnews

# ==========================================
# CONFIGURATION (Set via Environment / GitHub Secrets)
# ==========================================
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

client = genai.Client(api_key=GEMINI_API_KEY)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

BLOCKED_IMAGE_DOMAINS = (
    "googleusercontent.com",
    "gstatic.com",
    "google.com/images",
    "news.google.com",
)

RSS_FEEDS = {
    "Budapest & Hungary": [
        "https://dailynewshungary.com/feed/",
        "https://telex.hu/rss",
        "https://news.google.com/rss/search?q=Budapest+OR+Hungary+when:1d&hl=en-US&gl=US&ceid=US:en",
    ],
    "Geopolitics & World": [
        "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-US&gl=US&ceid=US:en",
    ],
    "Arsenal, Premier League & FPL": [
        "https://news.google.com/rss/search?q=Arsenal+FC+OR+Premier+League+OR+Fantasy+Premier+League+when:1d&hl=en-GB&gl=GB&ceid=GB:en",
    ],
    "Science, Indoor Plants & Terrariums": [
        "https://www.sciencedaily.com/rss/top/science.xml",
        "https://news.google.com/rss/search?q=botany+OR+houseplants+OR+terrarium+discovery+when:3d&hl=en-US&gl=US&ceid=US:en",
    ],
    "BUD Flights & Travel": [
        "https://news.google.com/rss/search?q=Budapest+Airport+BUD+flights+OR+Wizz+Air+OR+Ryanair+when:2d&hl=en-US&gl=US&ceid=US:en",
    ],
}


# ==========================================
# 1. FETCH RSS & EXTRACT REAL ARTICLE IMAGE
# ==========================================
def fetch_all_news() -> tuple[dict[str, list[dict]], list[str]]:
    categorized_news = {}
    candidate_links = []

    for category, urls in RSS_FEEDS.items():
        items = []
        for url in urls:
            try:
                feed = feedparser.parse(url)
                for entry in feed.entries[:5]:
                    title = entry.get("title", "").strip()
                    link = entry.get("link", "").strip()
                    if title and link:
                        items.append({"title": title, "link": link})
                        candidate_links.append(link)
            except Exception as e:
                print(f"Feed error ({url}): {e}")
        categorized_news[category] = items[:8]

    random.shuffle(candidate_links)
    return categorized_news, candidate_links


def extract_real_article_image(url: str) -> str | None:
    try:
        real_url = url
        if "news.google.com" in url:
            decoded = decode_gnews(url)
            if (decoded.get("success") or decoded.get("status")) and decoded.get("decoded_url"):
                real_url = decoded["decoded_url"]

        resp = requests.get(real_url, headers=HEADERS, timeout=10, allow_redirects=True)
        resp.raise_for_status()

        if any(b in resp.url for b in BLOCKED_IMAGE_DOMAINS):
            return None

        soup = BeautifulSoup(resp.text, "html.parser")
        for prop in ("og:image", "twitter:image", "twitter:image:src"):
            tag = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
            if tag and tag.get("content"):
                img_url = tag["content"].strip()
                if (
                    img_url.startswith("http")
                    and not any(b in img_url.lower() for b in BLOCKED_IMAGE_DOMAINS)
                    and not img_url.lower().endswith(".svg")
                ):
                    return img_url
    except Exception as e:
        print(f"Image skipped for {url}: {e}")
    return None


def find_valid_highlight_image(candidate_links: list[str]) -> str | None:
    for link in candidate_links[:18]:
        img_url = extract_real_article_image(link)
        if img_url:
            print(f"Selected valid highlight image: {img_url}")
            return img_url
    return None


def fetch_budapest_weather() -> str:
    try:
        url = (
            "https://api.open-meteo.com/v1/forecast?"
            "latitude=47.4979&longitude=19.0402"
            "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max,weathercode"
            "&timezone=Europe%2FBudapest&forecast_days=1"
        )
        data = requests.get(url, timeout=8).json()["daily"]
        t_min = data["temperature_2m_min"][0]
        t_max = data["temperature_2m_max"][0]
        precip = data["precipitation_probability_max"][0]
        return f"Budapest Today: {t_min}°C to {t_max}°C, Precipitation chance: {precip}%"
    except Exception:
        return "Budapest Weather: Unavailable today"


# ==========================================
# 2. GENERATE DIGEST + RANDOMIZED QUIZ VIA GEMINI
# ==========================================
def generate_baromi_radio_payload(news_data: dict, weather_str: str) -> dict:
    today_str = datetime.datetime.now().strftime("%A, %B %d, %Y")

    prompt = f"""
You are the editor of 'Baromi Radio', a sharp, witty, personal morning digest for a reader living in Budapest.
Today's date is {today_str}.
Weather data: {weather_str}

Here are today's raw RSS headlines:
{json.dumps(news_data, ensure_ascii=False)}

TASK 1 — MORNING DIGEST (HTML formatted for Telegram):
Write a crisp, engaging morning briefing using Telegram-compatible HTML tags ONLY (<b>, <i>, <a href="...">, bullet •). Do NOT use Markdown (** or ##) or unsupported HTML tags like <p> or <br>. Keep total length under 3,500 characters.
Include these 6 sections:
1. 🌤 <b>Budapest Weather & Local Pulse</b> (weather summary + top Budapest/Hungary news or local events)
2. 🌍 <b>Geopolitics & World</b> (key international developments)
3. ⚽ <b>Arsenal, Premier League & FPL</b> (Arsenal news, PL fixtures/results, and FPL strategy insights)
4. 🌿 <b>Science & Indoor Jungle</b> (cool science discovery + one actionable care/propagation tip for indoor plants or closed terrariums)
5. ✈️ <b>BUD Flight Radar</b> (notable routes, airline updates, or travel news from Budapest Airport)
6. 🎉 <b>Today's Calendar & Name Days</b> (official holidays, notable cultural observances, or traditional Hungarian name days / névnapok for today's date in Hungary, Iran, and Turkey)

Keep it strictly personal—do NOT include corporate/business/immigration/tax topics.

TASK 2 — PRE-INTERMEDIATE PERSIAN QUIZ (3 to 4 questions):
Create 3 or 4 pre-intermediate (A2+/B1) Persian (Farsi) learning quiz questions covering everyday idioms, verb conjugations, spoken vs. written distinctions, or useful vocabulary (include Persian script + transliteration in the question).
CRITICAL: Put the single right answer in "correct_answer" and put 3 plausible wrong answers in "distractors" (do NOT mix the right answer into distractors).

Return ONLY valid JSON matching this exact structure:
{{
  "digest_html": "Your Telegram HTML briefing string",
  "quizzes": [
    {{
      "question": "Question text (max 280 chars)",
      "correct_answer": "Right option (max 95 chars)",
      "distractors": ["Wrong 1", "Wrong 2", "Wrong 3"],
      "explanation": "Brief explanation (max 190 chars)"
    }}
  ]
}}
"""

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.7,
        ),
    )
    return json.loads(response.text)


# ==========================================
# 3. SEND TO TELEGRAM (PHOTO, DIGEST, SHUFFLED POLLS)
# ==========================================
def send_telegram_photo(photo_url: str, caption: str):
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    resp = requests.post(
        api_url,
        json={"chat_id": TELEGRAM_CHAT_ID, "photo": photo_url, "caption": caption},
        timeout=15,
    )
    if not resp.ok:
        print("sendPhoto failed:", resp.text)


def send_telegram_message(html_text: str):
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks = [html_text[i : i + 3900] for i in range(0, len(html_text), 3900)]
    for chunk in chunks:
        resp = requests.post(
            api_url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if not resp.ok:
            print("sendMessage failed:", resp.text)


def send_shuffled_quiz_poll(quiz_item: dict):
    correct = quiz_item["correct_answer"].strip()
    distractors = [d.strip() for d in quiz_item["distractors"] if d.strip() != correct][:3]

    options = [correct, *distractors]
    random.shuffle(options)
    correct_option_id = options.index(correct)

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPoll"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "question": quiz_item["question"][:300],
        "options": [opt[:100] for opt in options],
        "type": "quiz",
        "correct_option_id": correct_option_id,
        "explanation": quiz_item.get("explanation", "")[:200],
        "is_anonymous": False,
    }
    resp = requests.post(api_url, json=payload, timeout=15)
    if not resp.ok:
        print("sendPoll failed:", resp.text)


# ==========================================
# MAIN EXECUTION
# ==========================================
def main():
    print("Fetching weather and RSS feeds...")
    weather_str = fetch_budapest_weather()
    news_data, candidate_links = fetch_all_news()

    print("Extracting real publisher visual highlight...")
    highlight_img = find_valid_highlight_image(candidate_links)

    print("Generating Baromi Radio digest & Persian quizzes...")
    payload = generate_baromi_radio_payload(news_data, weather_str)

    if highlight_img:
        send_telegram_photo(highlight_img, "📰 Today's Visual Highlight")
        time.sleep(1)

    send_telegram_message(payload["digest_html"])
    time.sleep(1)

    for quiz in payload.get("quizzes", []):
        send_shuffled_quiz_poll(quiz)
        time.sleep(1)

    print("Baromi Radio sent successfully!")


if __name__ == "__main__":
    main()
