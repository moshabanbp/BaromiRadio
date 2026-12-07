import os
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from google import genai
from google.genai import types
from google.genai.errors import ServerError, ClientError

# ==============================================================================
# EDIT YOUR DAILY POSTS HERE (Each item fetches live news & posts to Telegram)
# ==============================================================================
DAILY_POSTS = [
    {
        "title": "🇭🇺 Budapest & Hungary Pulse + New Eats",
        "feeds": [
            {"query": "Budapest OR Magyarország érdekes", "hl": "hu", "gl": "HU", "ceid": "HU:hu"},
            {"query": "Budapest új étterem OR bisztró OR kávézó nyílt", "hl": "hu", "gl": "HU", "ceid": "HU:hu"},
        ],
        "instructions": (
            "From the headlines below, pick:\n"
            "1) 2–3 interesting, notable, or quirky developments happening in Hungary or Budapest.\n"
            "2) 1–2 interesting new restaurants, bistros, or cafés that recently opened in Budapest "
            "(mention the district/neighborhood if stated in the headline/summary)."
        ),
    },
    {
        "title": "🎭 What's On in Budapest",
        "feeds": [
            {"query": "Budapest koncert OR kiállítás OR hétvégi program", "hl": "hu", "gl": "HU", "ceid": "HU:hu"},
            {"query": "Budapest events OR concert OR exhibition weekend", "hl": "en-US", "gl": "US", "ceid": "US:en"},
        ],
        "instructions": (
            "From the headlines below, select 3–4 of the most interesting upcoming cultural events, "
            "concerts (especially live/instrumental music), exhibitions, or weekend programs in Budapest. "
            "Include dates, venues, and any ticket prices mentioned."
        ),
    },
    {
        "title": "🌍 Tehran & Iran in World Media",
        "feeds": [
            {"query": "Tehran OR Iran economy OR politics", "hl": "en-US", "gl": "US", "ceid": "US:en"},
        ],
        "instructions": (
            "From the headlines below, pick the 2–3 most important political, economic, or financial "
            "developments concerning Tehran or Iran. Summarize each in simple, clear, jargon-free English "
            "explaining what happened and why it matters."
        ),
    },
    {
        "title": "🔬 Science & ✈️ Hungary Travel Radar",
        "feeds": [
            {"query": "scientific breakthrough OR new study discovery", "hl": "en-US", "gl": "US", "ceid": "US:en"},
            {"query": "Budapest Airport OR repülőtér új járat OR MÁV utazás", "hl": "hu", "gl": "HU", "ceid": "HU:hu"},
        ],
        "instructions": (
            "From the headlines below, pick:\n"
            "1) 1–2 fascinating scientific breakthroughs, counter-intuitive studies, or surprising facts.\n"
            "2) 1–2 travel updates, new flight routes from Budapest Airport (BUD), train/road changes, "
            "or weekend trip ideas strictly related to Budapest and Hungary."
        ),
    },
]

# Free-tier models tried in order if the primary model experiences a 503 demand spike
FALLBACK_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()


def is_10am_budapest() -> bool:
    """Ensures exact 10:00 AM Europe/Budapest execution across winter (CET) and summer (CEST)."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    budapest_now = datetime.now(ZoneInfo("Europe/Budapest"))
    return budapest_now.hour == 10


def fetch_google_news(feeds: list[dict], max_items_per_feed: int = 12) -> str:
    """Fetches real-time news headlines and links from Google News RSS for free."""
    articles = []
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
                link = item.findtext("link", default="").strip()
                pub_date = item.findtext("pubDate", default="").strip()
                if title and link:
                    articles.append(f"- {title} ({pub_date}) | Link: {link}")
        except Exception as e:
            print(f"Warning: feed fetch failed for '{feed['query']}': {e}")

    return "\n".join(articles) if articles else "No recent articles found."


def generate_post(client: genai.Client, title: str, instructions: str, raw_news: str, date_str: str) -> str:
    prompt = f"""
    Today's date is {date_str} (Budapest, Hungary).

    Task:
    {instructions}

    Raw Recent News Headlines & Links:
    {raw_news}

    Strict Rules:
    1. Base your summary strictly on the real headlines provided above—do not invent facts or URLs.
    2. Translate everything naturally into clear, fluent English (many headlines are in Hungarian).
    3. Start the post with this exact header:
       <b>{title}</b> — <i>{date_str}</i>
    4. Write concise, engaging 2–3 sentence summaries per item using bullet points (•), and attach the matching source link at the end of each bullet like: <a href="URL">Read more</a>.
    5. Use ONLY Telegram-safe HTML tags: <b>bold</b>, <i>italic</i>, and <a href="URL">text</a>.
       NEVER use Markdown symbols like **, ##, or [text](url).
    6. Keep the entire post under 2,500 characters so it reads cleanly on mobile.
    """

    last_error = None
    for model_name in FALLBACK_MODELS:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.3),
                )
                print(f"   -> Generated with {model_name}")
                return response.text.strip()
            except (ServerError, ClientError) as e:
                last_error = e
                print(f"   -> {model_name} busy/limited ({e.code}), retrying/switching...")
                time.sleep(5)

    raise RuntimeError(f"All free-tier models failed. Last error: {last_error}")


def send_telegram_message(html_text: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    chunks = [html_text[i : i + 4000] for i in range(0, len(html_text), 4000)]
    for chunk in chunks:
        res = requests.post(
            url,
            json={
                "chat_id": CHAT_ID,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=30,
        )
        if not res.ok:
            print(f"Telegram API error: {res.text}")
        res.raise_for_status()


if __name__ == "__main__":
    if not is_10am_budapest():
        print("Skipping run: not 10:00 AM in Budapest yet.")
        raise SystemExit(0)

    client = genai.Client(api_key=GEMINI_API_KEY)
    today_budapest = datetime.now(ZoneInfo("Europe/Budapest")).strftime("%B %d, %Y")

    for index, post in enumerate(DAILY_POSTS, start=1):
        print(f"[{index}/{len(DAILY_POSTS)}] Fetching & generating: {post['title']}...")
        raw_news = fetch_google_news(post["feeds"])
        content = generate_post(client, post["title"], post["instructions"], raw_news, today_budapest)
        send_telegram_message(content)
        print(f"[{index}/{len(DAILY_POSTS)}] Published successfully.")
        time.sleep(8)
