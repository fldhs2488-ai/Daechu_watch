import json
import os
import sys
import time
import urllib.parse
import urllib.request

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

PLACE_URL = "https://map.naver.com/p/entry/place/13258169"

# 네이버 지도는 장소 상세 iframe(entryIframe)을 다시 붙이는 동안 기존 프레임
# 참조가 끊긴다(예: "Locator.count: Frame was detached"). 그래서 프레임을 한 번
# 잡아 두고 계속 쓰지 않고, 확인·클릭이 필요한 단계마다 지금 붙어 있는 프레임을
# 새로 잡는다. 그 사이에 끊기면 잠시 기다렸다가 최대 FRAME_RETRIES회까지 다시 시도한다.
FRAME_RETRIES = 3
FRAME_RETRY_DELAY_MS = 1800
ENTRY_FRAME_TIMEOUT_MS = 15000
ELEMENT_WAIT_MS = 5000
PAGE_READY_TIMEOUT_MS = 25000
RESERVE_WAIT_MS = 20000
ENTER_TIMEOUT_MS = 10000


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


# ---------------------------------------------------------------------------
# 프레임 분리(Frame was detached) 대응 도우미
# ---------------------------------------------------------------------------

def short_error(exc: BaseException) -> str:
    first = str(exc).strip().splitlines()
    return first[0] if first else exc.__class__.__name__


def frame_ready(frame) -> bool:
    """프레임이 붙어 있고 실제 문서(about:blank 아님)를 싣고 있는지 확인한다.
    iframe은 먼저 about:blank로 생겼다가 내용이 채워지므로, 빈 프레임을 붙잡아
    '예약 버튼 없음'으로 잘못 판정하는 것을 막는다."""
    try:
        if frame is None or frame.is_detached():
            return False
        url = frame.url or ""
    except PlaywrightError:
        return False
    return url.startswith("http://") or url.startswith("https://")


def get_entry_frame(page):
    """지금 붙어 있는 장소 상세(entryIframe) 프레임을 새로 찾는다. 없으면 None."""
    try:
        frame = page.frame(name="entryIframe")
        if frame_ready(frame):
            return frame
    except PlaywrightError:
        pass

    try:
        frames = list(page.frames)
    except PlaywrightError:
        return None

    for frame in frames:
        try:
            url = frame.url or ""
            if ("place.naver.com" in url or "booking.naver.com" in url) and frame_ready(frame):
                return frame
        except PlaywrightError:
            continue
    return None


def wait_entry_frame(page, timeout_ms: int = ENTRY_FRAME_TIMEOUT_MS):
    """entryIframe이 다시 붙을 때까지 기다렸다가 반환한다. 없으면 None."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        frame = get_entry_frame(page)
        if frame is not None:
            return frame
        if time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(300)


def wait_frame_rendered(page, timeout_ms: int = PAGE_READY_TIMEOUT_MS):
    """장소 상세 프레임이 실제로 그려질 때까지 기다린다.
    프레임이 붙었어도 내용이 비어 있으면 '예약 버튼 없음(마감)'으로 잘못 읽을 수 있다.
    그려지지 않으면 None을 돌려주고, 호출한 곳에서 마감으로 단정하지 않는다."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        frame = wait_entry_frame(page, timeout_ms=ELEMENT_WAIT_MS)
        if frame is not None:
            try:
                # 네이버 장소 페이지는 <button> 대신 role=button 요소를 많이 쓴다.
                if frame.get_by_role("button").count() > 0:
                    return frame
            except PlaywrightError:
                pass
        if time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(500)


def is_transient_frame_error(exc: BaseException) -> bool:
    """프레임이 다시 붙는 동안 생기는 일시적 오류인지 판단한다."""
    msg = str(exc).lower()
    return (
        "frame was detached" in msg
        or "detached" in msg
        or "execution context was destroyed" in msg
        or "navigating and changing the document" in msg
        or "element is not attached" in msg
    )


def log_retry(attempt: int, retries: int, label: str, exc: BaseException) -> None:
    print(
        f"[재시도 {attempt}/{retries}] {label}: 프레임이 분리되었습니다. "
        f"{FRAME_RETRY_DELAY_MS / 1000:.1f}초 기다렸다가 다시 시도합니다 "
        f"({short_error(exc)})"
    )


def run_with_frame_retry(page, step, label: str, retries: int = FRAME_RETRIES):
    """step(frame)을 실행하되, 프레임이 분리되면 새 프레임을 잡아 다시 시도한다.
    step은 값을 반환할 수 있고, 모든 재시도가 실패하면 마지막 오류를 올린다."""
    last_exc = None
    for attempt in range(1, retries + 1):
        frame = wait_entry_frame(page)
        if frame is None:
            last_exc = PlaywrightError("entryIframe을 찾지 못했습니다")
            print(f"[재시도 {attempt}/{retries}] {label}: entryIframe이 아직 없습니다.")
        else:
            try:
                return step(frame)
            except PlaywrightError as exc:
                if not is_transient_frame_error(exc):
                    raise
                last_exc = exc
                log_retry(attempt, retries, label, exc)
        if attempt < retries:
            page.wait_for_timeout(FRAME_RETRY_DELAY_MS)

    print(f"[실패] {label}: {retries}회 재시도 후에도 프레임을 잡지 못했습니다 ({short_error(last_exc)})")
    raise last_exc


def locator_attached(locator, timeout_ms: int = ELEMENT_WAIT_MS) -> bool:
    """요소가 화면/DOM에 붙어 있는지 잠깐 기다려 확인한다."""
    try:
        locator.first.wait_for(state="attached", timeout=timeout_ms)
        return True
    except PlaywrightError:
        return False


def count_element(page, finder, label: str, wait_ms: int = ELEMENT_WAIT_MS) -> int:
    """finder(frame)로 잡은 요소의 개수를 프레임 재시도와 함께 센다."""

    def step(frame):
        loc = finder(frame)
        locator_attached(loc, wait_ms)
        return loc.count()

    return run_with_frame_retry(page, step, label)


def click_element(page, finder, label: str, done_check=None, retries: int = FRAME_RETRIES,
                  wait_ms: int = ELEMENT_WAIT_MS) -> bool:
    """finder(frame) 요소를 한 번만 클릭한다.

    클릭 직후 프레임이 분리될 수 있는데, 그때 같은 클릭을 두 번 하면 패널이 닫히는 등
    상태가 달라지므로 done_check(이미 반영됐는지 확인)로 먼저 판단한 뒤 필요할 때만 다시 누른다.
    반환값: True(클릭했거나 이미 반영됨) / False(누를 요소가 없음)"""

    clicked = False
    last_exc = None
    for attempt in range(1, retries + 1):
        frame = wait_entry_frame(page)
        if frame is None:
            last_exc = PlaywrightError("entryIframe을 찾지 못했습니다")
            print(f"[재시도 {attempt}/{retries}] {label}: entryIframe이 아직 없습니다.")
        else:
            try:
                if clicked and done_check is not None and done_check(frame, wait_ms):
                    print(f"[확인] {label}: 앞선 시도의 클릭이 이미 반영되었습니다.")
                    return True

                loc = finder(frame)
                if not locator_attached(loc, wait_ms):
                    # 요소가 사라졌다 = 앞선 클릭이 반영된 것으로 본다.
                    return clicked

                clicked = True
                loc.first.click(timeout=ENTER_TIMEOUT_MS)
                return True
            except PlaywrightError as exc:
                if not is_transient_frame_error(exc):
                    raise
                last_exc = exc
                log_retry(attempt, retries, label, exc)
        if attempt < retries:
            page.wait_for_timeout(FRAME_RETRY_DELAY_MS)

    print(f"[실패] {label}: {retries}회 재시도 후에도 클릭하지 못했습니다 ({short_error(last_exc)})")
    raise last_exc


def reserve_button_locator(frame):
    return frame.get_by_role("button", name="예약", exact=True)


def reserve_link_locator(frame):
    return frame.locator("a", has_text="예약하기")


def has_reserve_link(frame, wait_ms: int = ELEMENT_WAIT_MS) -> bool:
    """예약 버튼 클릭 결과(예약하기 링크 노출)가 반영됐는지 확인한다."""
    return locator_attached(reserve_link_locator(frame), wait_ms)


def has_reserve_calendar(frame, wait_ms: int = ELEMENT_WAIT_MS) -> bool:
    """예약하기 링크 클릭 결과(예약 캘린더 노출)가 반영됐는지 확인한다."""
    return locator_attached(frame.locator("table button"), wait_ms)


def scan_calendar(page, label: str, wait_ms: int = ELEMENT_WAIT_MS) -> list[str]:
    """예약 캘린더의 예약 가능 날짜를 프레임 재시도와 함께 읽는다."""

    def step(frame):
        locator_attached(frame.locator("table button"), wait_ms)
        return scan_calendar_buttons(frame)

    return run_with_frame_retry(page, step, label)


def press_next_month(page, retries: int = FRAME_RETRIES, wait_ms: int = ELEMENT_WAIT_MS) -> bool:
    """다음달 버튼이 활성이면 한 번만 누른다. 반환값: 눌렀으면 True."""
    clicked = False
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            frame = wait_entry_frame(page)
            if frame is None:
                raise PlaywrightError("entryIframe을 찾지 못했습니다")

            next_btn = frame.get_by_role("button", name="다음달")
            if not locator_attached(next_btn, wait_ms):
                return clicked
            if next_btn.first.is_disabled():
                return clicked
            if clicked:
                # 이미 눌렀다면 두 번 넘기지 않는다(한 달 건너뛰기 방지).
                return True
            clicked = True
            next_btn.first.click(timeout=ENTER_TIMEOUT_MS)
            return True
        except PlaywrightError as exc:
            if not is_transient_frame_error(exc):
                raise
            last_exc = exc
            log_retry(attempt, retries, "다음달 버튼 클릭", exc)
            if attempt < retries:
                page.wait_for_timeout(FRAME_RETRY_DELAY_MS)

    print(f"[실패] 다음달 버튼 클릭: {retries}회 재시도 후에도 누르지 못했습니다 ({short_error(last_exc)})")
    raise last_exc


# ---------------------------------------------------------------------------

def log_page_state(page) -> None:
    """예약 요소를 찾지 못했을 때 원인을 로그로 남긴다(진단용, 동작에는 영향 없음)."""
    try:
        frame = wait_entry_frame(page, timeout_ms=5000)
        if frame is None:
            print("[진단] entryIframe 없음. title=", page.title())
            return
        if "nidlogin" in (frame.url or ""):
            print("[진단] 네이버 로그인 페이지로 넘어갔습니다. 예약 캘린더는 로그인해야 볼 수 있습니다.")
        buttons = frame.get_by_role("button")
        btn_count = buttons.count()
        labels = []
        for i in range(min(btn_count, 15)):
            btn = buttons.nth(i)
            label = (btn.get_attribute("aria-label") or btn.inner_text() or "").strip()
            labels.append(" ".join(label.split()) or "(라벨없음)")
        print(f"[진단] url={frame.url} title={page.title()} buttons={btn_count} labels={labels}")
    except PlaywrightError as exc:
        print("[진단] 페이지 상태를 읽지 못했습니다:", short_error(exc))


# ---------------------------------------------------------------------------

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
            page.wait_for_selector("iframe#entryIframe", timeout=ENTRY_FRAME_TIMEOUT_MS)
            page.wait_for_timeout(2000)
        except PlaywrightError:
            pass

        entry_frame = wait_entry_frame(page)
        if entry_frame is None:
            frame_urls = [f.url for f in page.frames]
            print("장소 상세 iframe을 찾지 못했습니다. title=", page.title(), "frames=", frame_urls)
            browser.close()
            if test_notify:
                send_telegram(f"⚠️ 테스트 실패: iframe 미탐지 (title: {page.title()})")
            return 0

        if wait_frame_rendered(page) is None:
            print("장소 상세 페이지가 제때 그려지지 않았습니다. 마감으로 판정하지 않습니다.")
            log_page_state(page)
            browser.close()
            if test_notify:
                send_telegram(f"⚠️ 테스트 실패: 장소 페이지 렌더링 지연 (title: {page.title()})")
            return 0

        if count_element(page, reserve_button_locator, "예약 버튼 확인", wait_ms=RESERVE_WAIT_MS) == 0:
            print("예약 버튼 없음 (전체 마감)")
            log_page_state(page)
            browser.close()
            if test_notify:
                send_telegram("🧪 GitHub Actions 감시 테스트: 현재 예약 버튼 없음 (정상 동작 확인)")
            return 0

        if not click_element(page, reserve_button_locator, "예약 버튼 클릭", done_check=has_reserve_link):
            # 버튼이 사라졌다. 예약하기 링크 유무로 상태를 이어서 판단한다.
            print("예약 버튼이 더 이상 보이지 않습니다. 예약하기 링크로 상태를 확인합니다.")
        page.wait_for_timeout(2500)

        if count_element(page, reserve_link_locator, "예약하기 링크 확인") == 0:
            print("예약하기 링크 없음 (전체 마감)")
            log_page_state(page)
            browser.close()
            if test_notify:
                send_telegram("🧪 GitHub Actions 감시 테스트: 예약하기 링크 없음 (정상 동작 확인)")
            return 0

        if not click_element(page, reserve_link_locator, "예약하기 링크 클릭", done_check=has_reserve_calendar):
            print("예약하기 링크가 더 이상 보이지 않습니다. 예약 캘린더로 상태를 확인합니다.")
        page.wait_for_timeout(2500)

        found = []

        # 이번 달 확인
        this_month = scan_calendar(page, "이번달 캘린더 확인")
        for d in this_month:
            found.append(f"이번달 {d}")

        # 다음 달 확인
        if press_next_month(page):
            page.wait_for_timeout(1500)
            next_month = scan_calendar(page, "다음달 캘린더 확인")
            for d in next_month:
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
