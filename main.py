import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from google import genai
from google.genai import types

# ==============================================================================
# EDIT YOUR DAILY POSTS HERE (Each item becomes 1 separate Telegram post)
# ==============================================================================
DAILY_POSTS = [
    {
        "title": "🇭🇺 Budapest & Hungary Pulse + New Eats",
        "instructions": (
            "Search Hungarian and English news from the last 24–48 hours for: "
            "1) 2–3 interesting, notable, or quirky developments happening in Hungary or Budapest. "
            "2) 1–2 interesting new restaurants, bistros, or cafés that recently opened in Budapest "
            "(include district/neighborhood and what makes the food or concept special)."
        ),
    },
    {
        "title": "🎭 What's On in Budapest",
        "instructions": (
            "Search for the most interesting upcoming cultural events, concerts (especially live/instrumental music), "
            "exhibitions, pop-ups, and weekend programs in Budapest over the next few days. "
            "Include dates, venues, and approximate ticket prices in HUF where available."
        ),
    },
    {
        "title": "🌍 Tehran & Iran in World Media",
        "instructions": (
            "Search international, English, and Persian media from the last 24 hours for the most important "
            "political, economic, or financial developments concerning Tehran or Iran. "
            "Summarize 2–3 key stories in simple, clear, jargon-free English so anyone can quickly grasp what happened and why it matters."
        ),
    },
    {
        "title": "🔬 Science & ✈️ Hungary Travel Radar",
        "instructions": (
            "Search the web for: "
            "1) 1–2 fascinating new scientific breakthroughs, counter-intuitive studies, or surprising facts published recently. "
            "2) 1–2 travel updates, new flight routes from Budapest Airport (BUD), train/road changes, or inspiring weekend trip ideas strictly related to Budapest and Hungary."
        ),
    },
]

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]


def is_10am_budapest() -> bool:
    """Ensures exact 10:00 AM Europe/Budapest execution across winter (CET) and summer (CEST) time."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True  # Always run immediately when triggered manually
    budapest_now = datetime.now(ZoneInfo("Europe/Budapest"))
    return budapest_now.hour == 10


def generate_post(client: genai.Client, title: str, instructions: str, date_str: str) -> str:
    prompt = f"""
    Today's date is {date_str} (Budapest, Hungary).
    
    Task:
    {instructions}

    Strict Rules:
    1. Search the live web for real, recent, verifiable stories and translate everything naturally into clear English if the original articles are in Hungarian, Persian, or another language.
    2. Start the post with this exact header:
       <b>{title}</b> — <i>{date_str}</i>
    3. Write concise, engaging 2–3 sentence summaries per item with bullet points (•).
    4. Format using ONLY Telegram-safe HTML tags: <b>bold</b>, <i>italic</i>, and <a href="URL">Source</a>. 
       NEVER use Markdown symbols like **, ##, or [text](url).
    5. Keep the entire post under 2,500 characters so it looks crisp and easy to read on mobile.
    """

    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.3,
        ),
    )
    return response.text.strip()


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
        res.raise_for_status()


if __name__ == "__main__":
    if not is_10am_budapest():
        print("Skipping run: not 10:00 AM in Budapest yet.")
        raise SystemExit(0)

    client = genai.Client(api_key=GEMINI_API_KEY)
    today_budapest = datetime.now(ZoneInfo("Europe/Budapest")).strftime("%B %d, %Y")

    for index, post in enumerate(DAILY_POSTS, start=1):
        print(f"[{index}/{len(DAILY_POSTS)}] Generating: {post['title']}...")
        content = generate_post(client, post["title"], post["instructions"], today_budapest)
        send_telegram_message(content)
        print(f"[{index}/{len(DAILY_POSTS)}] Published successfully.")
        time.sleep(8)  # Gentle pause to stay well within free-tier RPM limits
