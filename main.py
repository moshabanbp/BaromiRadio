from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def get_retry_session() -> requests.Session:
    """Creates a requests session that automatically retries transient SSL/connection resets."""
    session = requests.Session()
    retry = Retry(
        total=4,
        backoff_factor=2,  # waits 2s, 4s, 8s, 16s between retries
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST", "GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    return session


def send_telegram_digest(html_text: str, hero_image_url: str | None = None):
    """Sends a hero banner image (if available) + the unified digest with automatic retries."""
    session = get_retry_session()
    first_link_match = re.search(r'<a href="(https?://[^"]+)"', html_text)
    preview_url = first_link_match.group(1) if first_link_match else None

    # 1. Optional cover image — wrapped in try/except so a photo issue never blocks the main post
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

    # 2. Send the unified 5-category post with link preview enabled and automatic retries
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
