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
