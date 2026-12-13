import os
import sys
import urllib.parse
import urllib.request
import json
from playwright.sync_api import sync_playwright

PLACE_URL = "https://map.naver.com/p/entry/place/13258169"


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID 시크릿이 설정되지 않았습니다.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        print("Telegram sent:", res.get("ok"))


def scan_calendar_buttons(frame) -> list[str]:
    open_dates = []
    buttons = frame.locator("table button")
    count = buttons.count()
    for i in range(count):
        btn = buttons.nth(i)
        if btn.is_disabled():
            continue
        label = (btn.get_attribute("aria-label") or btn.inner_text() or "").strip()
        label_clean = " ".join(label.split())
        if not label_clean:
            continue
        if any(skip in label_clean for skip in ("마감", "휴무", "오늘", "설날")):
            continue
        open_dates.append(label_clean)
    return open_dates


def main() -> int:
    test_notify = os.environ.get("TEST_NOTIFY", "").lower() == "true"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="ko-KR",
            timezone_id="Asia/Seoul",
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        page.goto(PLACE_URL, wait_until="domcontentloaded", timeout=30000)

        try:
            page.wait_for_selector("iframe#entryIframe", timeout=15000)
            page.wait_for_timeout(2000)
        except Exception:
            pass

        entry_frame = page.frame(name="entryIframe")
        if entry_frame is None:
            for frame in page.frames:
                if "place.naver.com" in frame.url:
                    entry_frame = frame
                    break

        if entry_frame is None:
            frame_urls = [f.url for f in page.frames]
            print("장소 상세 iframe을 찾지 못했습니다. title=", page.title(), "frames=", frame_urls)
            browser.close()
            if test_notify:
                send_telegram(f"⚠️ 테스트 실패: iframe 미탐지 (title: {page.title()})")
            return 0

        reserve_btn = entry_frame.get_by_role("button", name="예약", exact=True)
        if reserve_btn.count() == 0:
            print("예약 버튼 없음 (전체 마감)")
            browser.close()
            if test_notify:
                send_telegram("🧪 GitHub Actions 감시 테스트: 현재 예약 버튼 없음 (정상 동작 확인)")
            return 0

        reserve_btn.first.click()
        page.wait_for_timeout(2500)

        reserve_link = entry_frame.locator("a", has_text="예약하기")
        if reserve_link.count() == 0:
            print("예약하기 링크 없음 (전체 마감)")
            browser.close()
            if test_notify:
                send_telegram("🧪 GitHub Actions 감시 테스트: 예약하기 링크 없음 (정상 동작 확인)")
            return 0

        reserve_link.first.click()
        page.wait_for_timeout(2500)

        found = []

        # 이번 달 확인
        dec_open = scan_calendar_buttons(entry_frame)
        for d in dec_open:
            found.append(f"이번달 {d}")

        # 다음 달 확인
        next_btn = entry_frame.get_by_role("button", name="다음달")
        if next_btn.count() > 0 and not next_btn.first.is_disabled():
            next_btn.first.click()
            page.wait_for_timeout(1500)
            jan_open = scan_calendar_buttons(entry_frame)
            for d in jan_open:
                found.append(f"다음달 {d}")

        browser.close()

    if found:
        msg = (
            "🚨 경주 대추밭백한의원 취소표 오픈!\n"
            f"예약 가능 날짜: {', '.join(found)}\n"
            f"바로 예약하기: {PLACE_URL}"
        )
        print(msg)
        send_telegram(msg)
    else:
        print("이번달·다음달 전 날짜 마감/휴무")
        if test_notify:
            send_telegram("🧪 GitHub Actions 감시 테스트: 전 날짜 마감 확인 완료! (정상 동작 중)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
