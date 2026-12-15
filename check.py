import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# 기본 실행 경로(초고속 모드)는 브라우저를 쓰지 않는다. 예약창이 열렸는지는 네이버가
# 장소 상세 HTML 첫 응답에 실어 보내는 서버 데이터(naverBooking)만으로 판정된다.
# 그래서 Playwright·chromium 설치 없이 표준 라이브러리 요청 한 번(약 1.5~2초)이면 끝난다.
# 브라우저가 정말 필요할 때(USE_BROWSER=true, 또는 달력까지 읽는 모드)만
# load_browser_stack()이 아래 두 이름을 채운다. 그전에는 'playwright'를 import하지 않는다.
PlaywrightError = Exception  # 브라우저 경로에서 playwright의 Error 클래스로 교체된다.
sync_playwright = None       # 브라우저 경로에서 playwright.sync_api.sync_playwright로 교체된다.

PLACE_URL = "https://map.naver.com/p/entry/place/13258169"

# 빠른 감시 모드는 지도(map.naver.com)를 거치지 않고 장소 상세 페이지로 바로 들어간다.
# 지도 전체를 불러오면 entryIframe이 다시 붙기를 기다려야 해서 확인 한 번에 10초 넘게 걸린다.
PLACE_ID = "13258169"
PLACE_HOME_URL = "https://pcmap.place.naver.com/hospital/13258169/home"
PLACE_MOBILE_HOME_URL = "https://m.place.naver.com/hospital/13258169/home"
BOOKING_CALENDAR_URL = "https://m.booking.naver.com/booking/13/bizes/1359557/items/6566444"

# 알림 메시지에 함께 넣는 진입 링크. 사용자가 알림을 받자마자 달력으로 바로 들어가고,
# 막히면 모바일 홈으로 백업 진입할 수 있게 두 개를 같이 남긴다.
BOOKING_LINKS = (
    f"달력 직행: {BOOKING_CALENDAR_URL}\n"
    f"모바일 홈: {PLACE_MOBILE_HOME_URL}"
)

# 네이버 예약 달력은 로그인 상태에서만 열린다. GitHub Actions Secrets의
# NAVER_NID_AUT / NAVER_NID_SES 값을 .naver.com 쿠키(NID_AUT / NID_SES)로 주입한다.
# 쿠키 값은 어떤 경우에도 출력/로그/커밋에 남기지 않는다.
NAVER_COOKIE_ENVS = (("NID_AUT", "NAVER_NID_AUT"), ("NID_SES", "NAVER_NID_SES"))
LOGIN_URL_MARKERS = ("nidlogin", "nid.naver.com")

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
CALENDAR_WAIT_MS = 20000

# 빠른 감시 모드(기본): 로그인 확인·달력 클릭 없이 장소 상세 페이지의 예약 신호만 본다.
FAST_GOTO_TIMEOUT_MS = 20000
FAST_DECISION_TIMEOUT_MS = 10000
FAST_POLL_MS = 100

# ---------------------------------------------------------------------------
# 중복 알림 방지: 예약창 열림/닫힘 상태 유지
# ---------------------------------------------------------------------------
# 직전 실행의 판정을 .watch_state/state.json에 남기고, 워크플로우가 GitHub Actions
# 캐시로 그 디렉터리를 다음 실행에 넘긴다. 예약창이 '닫힘 → 열림'으로 바뀔 때만
# 텔레그램 알림을 보내고, 열림 상태가 이어지는 동안에는 다시 보내지 않는다.
STATE_DIR = ".watch_state"
STATE_PATH = os.path.join(STATE_DIR, "state.json")
ALERT_SKIP_LOG = "[알림 생략] 이미 열림 상태가 유지되어 중복 알림을 보내지 않습니다"


def _now_iso() -> str:
    """상태 파일에 남길 현재 시각(Asia/Seoul, ISO 8601)."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Seoul")
    except Exception:  # tzdata가 없는 환경에서도 상태 기록은 계속되게 한다.
        tz = timezone.utc
    return datetime.now(tz).isoformat(timespec="seconds")


def short_error(exc: BaseException) -> str:
    """로그에 남길 한 줄짜리 오류 설명."""
    first = str(exc).strip().splitlines()
    return first[0] if first else exc.__class__.__name__


def load_watch_state() -> dict:
    """직전 실행의 상태 파일을 읽는다. 없거나 망가졌으면 '닫힘'에서 시작한다."""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except FileNotFoundError:
        print(f"[상태] 이전 상태 파일이 없습니다({STATE_PATH}). '닫힘' 상태에서 시작합니다.")
        return {"open": False}
    except (OSError, ValueError) as exc:
        print(f"[상태] 상태 파일을 읽지 못했습니다({short_error(exc)}). '닫힘' 상태에서 시작합니다.")
        return {"open": False}

    if isinstance(data, dict) and isinstance(data.get("open"), bool):
        return data
    print("[상태] 상태 파일 형식이 올바르지 않아 '닫힘' 상태에서 시작합니다.")
    return {"open": False}


def save_watch_state(is_open: bool) -> None:
    """이번 판정을 상태 파일에 남긴다. Actions 캐시가 이 디렉터리를 다음 실행으로 넘긴다."""
    payload = {"open": bool(is_open), "updated_at": _now_iso()}
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False)
            fp.write("\n")
        print(f"[상태] 저장: open={payload['open']} updated_at={payload['updated_at']}")
    except OSError as exc:
        # 상태를 남기지 못하면 다음 실행이 같은 알림을 또 보낼 수 있다. 그래도 감시는 계속한다.
        print(f"[상태] 상태 파일을 쓰지 못했습니다: {short_error(exc)}")


def judge_reservation_open(logged_in: bool, found, link_present: bool = False,
                           login_url: str = "") -> bool:
    """관찰한 증거만으로 예약창 열림 여부를 판정한다(판정 보류는 다루지 않는다).

    - 로그인 상태: 달력에 예약 가능한 날짜(found)가 하나라도 있으면 열림.
    - 비로그인 상태: 달력을 읽을 수 없으므로 예약하기 링크가 보이거나 로그인 화면으로
      넘어갔다면 예약창이 열린 신호로 본다.
    판정을 보류해야 하는 경우(로그인 확인 실패, 페이지 렌더링 오류 등)는 이 함수를 쓰지 않고
    finish_watch_run(state, None, ...)으로 이전 상태를 그대로 둔다."""
    if logged_in:
        return bool(found)
    return bool(link_present or login_url)


def finish_watch_run(state: dict, is_open, reason: str, open_message: str = "",
                     test_message: str = "", test_notify: bool = False) -> int:
    """이번 실행의 판정을 상태에 반영하고, '닫힘 → 열림'으로 바뀔 때만 알림을 보낸다.

    is_open: True(열림) / False(닫힘) / None(판정 보류 — 이전 상태를 그대로 유지)
    반환: 종료 코드(항상 0).
    """
    was_open = state.get("open") is True

    if is_open is None:
        print(
            f"[상태] 판정 보류({reason}): 이전 상태({'열림' if was_open else '닫힘'})를 그대로 유지합니다."
        )
        if test_notify and test_message:
            send_telegram(test_message)
        return 0

    is_open = bool(is_open)

    if is_open and not was_open:
        print(f"[알림] 예약창이 닫힘 → 열림으로 바뀌었습니다({reason}). 텔레그램 알림을 보냅니다.")
        if open_message:
            print(open_message)
            send_telegram(open_message)
    elif is_open and was_open:
        print(ALERT_SKIP_LOG)
    elif not is_open and was_open:
        print(
            f"[상태] 예약창이 열림 → 닫힘으로 바뀌었습니다({reason}). 알림은 보내지 않고, "
            "다시 열릴 때 알립니다."
        )
    else:
        print(f"[상태] 예약창 닫힘 유지({reason}). 알림 없음.")

    if test_notify:
        # 테스트 실행은 실제 상태를 덮어쓰지 않는다(상태와 무관하게 테스트 알림만 보낸다).
        print("[상태] TEST_NOTIFY=true 실행이므로 상태 파일을 덮어쓰지 않습니다.")
        if test_message:
            send_telegram(test_message)
        return 0

    save_watch_state(is_open)
    return 0


# ---------------------------------------------------------------------------
# 초고속 모드 (기본): 브라우저 없이 HTTP 조회 한 번으로 예약창 열림/닫힘 판정
# ---------------------------------------------------------------------------
# 네이버 장소 상세 페이지는 첫 HTML 응답 안에 장소 상세 JSON을 그대로 실어 보낸다.
# 브라우저에서 보이는 '예약' 버튼은 그 JSON의 naverBooking 값이 채워질 때 붙으므로,
# 화면을 그리지 않고 같은 값을 읽어도 판정이 같다.
#   bookingBusinessId 또는 naverBookingUrl에 값이 있음 → 예약 채널 열림(예약 버튼 있음)
#   둘 다 null                                      → 예약 채널 닫힘(예약 버튼 없음)
#   naverBooking 자체가 없음/HTTP 오류/타임아웃/차단 화면 → 판정 보류(이전 상태 유지)
HTTP_TIMEOUT_S = 20
# 1분 주기 실행 한 번 안에서 20초 간격으로 최대 3회 확인한다(0초 → 20초 → 40초, 총 45초 안팎).
# 예약창이 열리면 그 회차에서 바로 알림을 보내고 남은 대기는 건너뛴다.
HTTP_ROUNDS = 3
HTTP_ROUND_INTERVAL_S = 20

PLACE_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Connection": "close",
}

NAVER_BOOKING_RE = re.compile(r'"naverBooking"\s*:\s*\{')
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
# 차단·점검 화면에서 흔히 나오는 문구. 판정 보류의 원인을 구분해 남길 때만 쓴다.
BLOCK_MARKERS = ("자동입력 방지", "captcha", "비정상적인 접근", "서비스 접근이 제한", "요청이 많", "잠시 후")


def _extract_json_object(text: str, open_index: int):
    """open_index의 '{'에서 시작하는 JSON 객체를 문자열 경계를 지키며 잘라낸다."""
    depth = 0
    in_string = False
    escaped = False
    for i in range(open_index, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_index:i + 1]
    return None


def _valid_booking_value(value) -> str:
    """bookingBusinessId / naverBookingUrl 값이 실제로 채워졌는지 본다.
    None·빈 문자열·문자열 'null'은 값이 없는 것으로 처리한다."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        out = value.strip()
        if out and out.lower() not in ("null", "none", "undefined"):
            return out
    return ""


def parse_naver_booking(html: str) -> list[dict]:
    """HTML에서 naverBooking 객체를 모두 찾아 dict 목록으로 돌려준다. 없으면 빈 목록."""
    found = []
    for match in NAVER_BOOKING_RE.finditer(html or ""):
        chunk = _extract_json_object(html, match.end() - 1)
        if not chunk:
            continue
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(data, dict):
            found.append(data)
    return found


def judge_booking_objects(objects: list[dict]):
    """naverBooking 객체 목록으로 예약창 열림 여부를 판정한다.
    반환: (True/False/None, 근거) — None은 '판정 보류'.
    하나라도 값이 채워져 있으면 열림으로 본다(알림을 놓치는 쪽이 더 큰 손실이다)."""
    if not objects:
        return None, "장소 상세 데이터(naverBooking)를 찾지 못함"

    for data in objects:
        business_id = _valid_booking_value(data.get("bookingBusinessId"))
        booking_url = _valid_booking_value(data.get("naverBookingUrl"))
        if business_id or booking_url:
            return True, f"예약 채널 열림(bookingBusinessId={business_id or '-'})"

    first = objects[0]
    return False, (
        "예약 채널 닫힘(bookingBusinessId·naverBookingUrl 모두 null, "
        f"bookingButtonName={first.get('bookingButtonName')!r})"
    )


def describe_page(html: str) -> str:
    """naverBooking을 못 읽었을 때 원인 추정에 쓸 짧은 진단 문구."""
    title = ""
    match = TITLE_RE.search(html or "")
    if match:
        title = " ".join(match.group(1).split())[:80]
    sample = (html or "")[:300000].lower()
    if any(marker.lower() in sample for marker in BLOCK_MARKERS):
        hint = "차단·점검 화면 의심"
    elif not (html or ""):
        hint = "본문 없음"
    else:
        hint = "구조 변경 또는 로딩 실패 의심"
    return f"title: {title or '?'} / {len(html or '')}자 / {hint}"


def fetch_place_page(url: str = None):
    """장소 상세 HTML을 표준 라이브러리 요청 한 번으로 가져온다.
    반환: (상태 코드, 최종 URL, HTML). 실패는 예외로 올린다."""
    url = url or PLACE_HOME_URL
    request = urllib.request.Request(url, headers=PLACE_FETCH_HEADERS, method="GET")
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
        status = getattr(response, "status", None) or response.getcode()
        final_url = response.geturl() or url
        charset = response.headers.get_content_charset() or "utf-8"
        body = response.read()
    return status, final_url, body.decode(charset, "replace")


def run_http_watch(state: dict, test_notify: bool) -> int:
    """초고속 모드(기본): HTTP 조회로 예약창 열림/닫힘을 판정한다.

    일반 실행은 20초 간격으로 최대 3회 확인한다(0초 → 20초 → 40초).
    - 어느 회차든 '닫힘 → 열림'이면 그 자리에서 알림을 보내고 상태를 저장한 뒤 바로 끝낸다.
    - 3회 모두 닫힘이면 마지막 판정을 저장하고 끝낸다.
    - 판정 보류(HTTP 오류·429 차단·naverBooking 누락)면 원인을 남기고 이전 상태를 그대로 둔 채 끝낸다.
    TEST_NOTIFY=true(테스트 실행)는 한 번만 확인한다.
    """
    rounds = 1 if test_notify else HTTP_ROUNDS
    print(
        "[모드] 초고속: 브라우저 없이 장소 상세 데이터(naverBooking)로 판정합니다 "
        f"(확인 {rounds}회 / 간격 {HTTP_ROUND_INTERVAL_S}초)."
    )
    started = time.monotonic()

    closed_reason = "예약 채널 닫힘"
    last_reason = closed_reason

    for round_index in range(1, rounds + 1):
        if round_index > 1:
            target = started + HTTP_ROUND_INTERVAL_S * (round_index - 1)
            delay = target - time.monotonic()
            if delay > 0:
                print(f"[대기] {delay:.0f}초 뒤 {round_index}/{rounds}회차 확인을 시작합니다.")
                time.sleep(delay)

        round_started = time.monotonic()
        print(f"[회차 {round_index}/{rounds}] 장소 상세 페이지 확인")
        verdict = None
        detail = ""

        try:
            status, final_url, html = fetch_place_page()
        except urllib.error.HTTPError as exc:
            status, final_url, html = exc.code, PLACE_HOME_URL, ""
            detail = f"HTTP {exc.code}"
            print(f"[실패] 장소 상세 페이지가 HTTP {exc.code}로 응답했습니다. 마감으로 판정하지 않습니다.")
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            status, final_url, html = None, PLACE_HOME_URL, ""
            detail = short_error(exc)
            print(f"[실패] 장소 상세 페이지를 열지 못했습니다: {detail}")
        else:
            took = time.monotonic() - round_started
            print(f"[속도] 장소 상세 페이지 응답: HTTP {status} / {len(html)}자 / {took:.2f}초")
            if status is not None and status >= 400:
                detail = f"HTTP {status}"
                print(f"[실패] 차단·서버 오류 응답(HTTP {status})입니다. 마감으로 판정하지 않습니다.")
            elif "nidlogin" in (final_url or "").lower() or "nid.naver.com" in (final_url or "").lower():
                detail = f"로그인 화면({host_path(final_url)})"
                print(f"[로그인 필요] 장소 상세 페이지가 로그인 화면으로 넘어갔습니다 ({host_path(final_url)}).")
            else:
                verdict, why = judge_booking_objects(parse_naver_booking(html))
                last_reason = why
                if verdict is None:
                    detail = describe_page(html)
                    print(f"[실패] 장소 상세 데이터를 읽지 못했습니다 ({detail}).")

        if verdict is None:
            # 판정 보류: 마감으로 단정하지도, 다음 회차로 넘어가지도 않고 이전 상태를 그대로 둔다.
            print(
                f"[상태] 판정 보류({detail or '원인 미상'}): 마감으로 판정하지 않고, "
                f"이전 상태({'열림' if state.get('open') is True else '닫힘'})를 그대로 둔 채 끝냅니다. "
                "반복되면 차단(429)·구조 변경 여부를 확인하세요."
            )
            print(f"[속도] 확인 완료: 총 {time.monotonic() - started:.2f}초")
            return finish_watch_run(
                state, None, f"초고속 HTTP: 장소 상세 데이터를 읽지 못함({detail or '원인 미상'})",
                test_message="⚠️ 대추밭 감시 테스트: 장소 상세 데이터를 읽지 못했습니다 (마감 판정 안 함)",
                test_notify=test_notify,
            )

        if verdict is True:
            print(f"[확인] 예약 신호 감지: {why} / 확인까지 {time.monotonic() - started:.2f}초")
            msg = (
                "🔔 대추밭백한의원 예약창이 열렸습니다!\n"
                f"{BOOKING_LINKS}"
            )
            print(f"[속도] 확인 완료: 총 {time.monotonic() - started:.2f}초")
            return finish_watch_run(
                state, True, f"초고속 HTTP: {why}",
                open_message=msg,
                test_message=(
                    "🧪 대추밭 감시 테스트: 현재 예약 신호 열림 상태 (정상 동작 확인)\n"
                    f"{BOOKING_LINKS}"
                ),
                test_notify=test_notify,
            )

        # 닫힘: 다음 회차를 확인한다.
        print(f"[확인] 예약 신호 없음: {why}")

    print(
        f"[확인] {rounds}회 모두 예약 신호 없음({last_reason}). "
        f"총 {time.monotonic() - started:.2f}초"
    )
    print(f"[속도] 확인 완료: 총 {time.monotonic() - started:.2f}초")
    return finish_watch_run(
        state, False, f"초고속 HTTP: {last_reason}({rounds}회 확인)",
        test_message="🧪 GitHub Actions 감시 테스트: 현재 예약 신호 없음 (정상 동작 확인)",
        test_notify=test_notify,
    )


# ---------------------------------------------------------------------------
# 빠른 감시 모드 (브라우저 경로: USE_BROWSER=true)
# ---------------------------------------------------------------------------
# 비로그인 감시에서는 '예약 버튼이 화면에 보이는가'만 알면 된다. 그래서
#   - 지도(map.naver.com) 대신 장소 상세 페이지(pcmap)로 바로 들어가고,
#   - 네이버 로그인 페이지를 따로 열어 세션을 확인하지 않고(ENABLE_CALENDAR_LOGIN_CHECK=true일 때만),
#   - 예약 신호가 보이면 클릭·대기 없이 그 자리에서 열림으로 판정한다.
# 예약 신호가 없을 때 '마감'으로 단정해도 되는 근거는 페이지에 서버가 실어 보낸 장소 상세
# 데이터(naverBooking)다. bookingBusinessId / naverBookingUrl이 둘 다 null이면 예약 채널이
# 닫힌 상태(예약 버튼 없음)이고, 값이 있으면 예약 버튼이 붙는다. 이 데이터가 아예 없으면
# (로딩 실패·에러 화면·차단) 마감으로 단정하지 않고 판정을 보류한다.
HEAVY_RESOURCE_TYPES = ("image", "media", "font")

# 한 번의 evaluate로 '예약 신호'와 '장소 상세 데이터'를 같이 읽는다(왕복 최소화).
FAST_PLACE_PROBE_JS = r"""
() => {
  const visible = el => !!(el.offsetWidth || el.offsetHeight);
  let reserve = false;
  let where = '';
  for (const el of document.querySelectorAll('a, button, [role="button"]')) {
    if (!visible(el)) continue;
    const text = (el.innerText || '').trim().replace(/\s+/g, '');
    const href = el.getAttribute('href') || '';
    if (text === '예약' || text === '예약하기' || text === '네이버예약') { reserve = true; where = '예약 버튼'; break; }
    if (href.includes('booking.naver.com')) { reserve = true; where = '예약 링크'; break; }
    if (/\/hospital\/\d+\/booking(?:$|\?)/.test(href)) { reserve = true; where = '예약 탭'; break; }
  }

  let booking = null;
  const html = document.documentElement.innerHTML;
  const idx = html.indexOf('"naverBooking":{');
  if (idx >= 0) {
    const chunk = html.slice(idx, idx + 800);
    const id = chunk.match(/"bookingBusinessId":(null|"[^"]*")/);
    const url = chunk.match(/"naverBookingUrl":(null|"[^"]*")/);
    booking = {
      hasId: !!(id && id[1] !== 'null'),
      hasUrl: !!(url && url[1] !== 'null'),
    };
  }

  return {
    reserve: reserve,
    where: where,
    booking: booking,
    title: document.title || '',
    url: location.href,
    textLen: document.body ? (document.body.innerText || '').length : 0,
  };
}
"""


def block_heavy_resources(context) -> None:
    """이미지·미디어·폰트 요청을 끊어 페이지 로딩을 앞당긴다.
    CSS/스크립트/XHR은 그대로 두어 예약 버튼이 정상적으로 그려지게 한다."""

    def handler(route):
        try:
            if route.request.resource_type in HEAVY_RESOURCE_TYPES:
                route.abort()
            else:
                route.continue_()
        except PlaywrightError:
            pass

    context.route("**/*", handler)
    print("[속도] 이미지·미디어·폰트 요청을 차단했습니다(CSS/스크립트/XHR은 유지).")


def run_fast_watch(browser, context, state: dict, test_notify: bool) -> int:
    """빠른 감시 모드: 장소 상세 페이지의 예약 신호만 보고 즉시 판정한다."""
    print("[모드] 빠른 감시: 로그인 확인·달력 클릭 없이 예약 신호만 확인합니다.")
    page = context.new_page()
    started = time.monotonic()

    def elapsed() -> float:
        return time.monotonic() - started

    try:
        response = page.goto(
            PLACE_HOME_URL, wait_until="domcontentloaded", timeout=FAST_GOTO_TIMEOUT_MS
        )
    except PlaywrightError as exc:
        print(f"[실패] 장소 상세 페이지를 열지 못했습니다: {short_error(exc)}")
        browser.close()
        return finish_watch_run(
            state, None, "장소 상세 페이지 로딩 실패",
            test_message=f"⚠️ 테스트 실패: 장소 상세 페이지 로딩 실패 ({short_error(exc)})",
            test_notify=test_notify,
        )

    status = response.status if response is not None else None
    print(f"[속도] 장소 상세 페이지 응답: HTTP {status} / 도달 {elapsed():.2f}초")

    try:
        current_url = page.url or ""
    except PlaywrightError:
        current_url = ""

    if status is not None and status >= 400:
        # 차단(429)·서버 오류 화면은 예약 상태를 알려 주지 않는다.
        print(f"[실패] 장소 상세 페이지가 HTTP {status}로 응답했습니다. 마감으로 판정하지 않습니다.")
        browser.close()
        return finish_watch_run(
            state, None, f"장소 상세 페이지 HTTP {status}",
            test_message=f"⚠️ 테스트 실패: 장소 상세 페이지 HTTP {status}",
            test_notify=test_notify,
        )

    if "nidlogin" in current_url.lower() or "nid.naver.com" in current_url.lower():
        report_login_needed("장소 상세 페이지 진입", host_path(current_url), test_notify)
        browser.close()
        return finish_watch_run(state, None, "장소 상세 페이지가 로그인 화면으로 넘어감")

    deadline = started + FAST_DECISION_TIMEOUT_MS / 1000
    probe = None
    last_probe = None
    while True:
        try:
            last_probe = page.evaluate(FAST_PLACE_PROBE_JS)
        except PlaywrightError as exc:
            last_probe = None
            if not is_transient_frame_error(exc) and "Execution context was destroyed" not in str(exc):
                print(f"[진단] 페이지 상태를 읽지 못했습니다: {short_error(exc)}")
        if last_probe:
            probe = last_probe
            if probe.get("reserve"):
                break
            booking = probe.get("booking")
            if booking is not None and (booking.get("hasId") or booking.get("hasUrl")):
                # 예약 버튼이 아직 DOM에 안 붙었어도, 서버가 예약 채널을 열어 둔 상태다.
                print("[확인] 장소 상세 데이터에 예약 채널이 열려 있습니다(예약 버튼과 같은 신호).")
                break
            if booking is not None:
                break
        if time.monotonic() >= deadline:
            break
        page.wait_for_timeout(FAST_POLL_MS)

    if probe is None:
        print("[실패] 장소 상세 페이지를 읽지 못했습니다. 마감으로 판정하지 않습니다.")
        browser.close()
        return finish_watch_run(
            state, None, "장소 상세 페이지를 읽지 못함",
            test_message="⚠️ 테스트 실패: 장소 상세 페이지를 읽지 못했습니다 (마감 판정 안 함)",
            test_notify=test_notify,
        )

    booking = probe.get("booking")
    if probe.get("reserve") or (booking is not None and (booking.get("hasId") or booking.get("hasUrl"))):
        where = probe.get("where") or "장소 상세 데이터(예약 채널 열림)"
        print(f"[확인] 예약 신호 감지: {where} / 감지까지 {elapsed():.2f}초")
        msg = (
            "🔔 대추밭백한의원 예약창이 열렸습니다!\n"
            f"{BOOKING_LINKS}"
        )
        browser.close()
        print(f"[속도] 확인 완료: 총 {elapsed():.2f}초")
        return finish_watch_run(
            state, True, f"빠른 감시: {where}",
            open_message=msg, test_notify=test_notify,
        )

    if booking is not None:
        # 예약 채널이 닫힌 상태(bookingBusinessId·naverBookingUrl 모두 null) = 예약 버튼 없음.
        print(
            f"[확인] 예약 신호 없음: 예약 버튼/링크 없음, 장소 상세 데이터도 예약 채널 닫힘 "
            f"(bookingBusinessId=없음) / 감지까지 {elapsed():.2f}초"
        )
        browser.close()
        print(f"[속도] 확인 완료: 총 {elapsed():.2f}초")
        return finish_watch_run(
            state, False, "빠른 감시: 예약 신호 없음(예약 채널 닫힘)",
            test_message="🧪 GitHub Actions 감시 테스트: 현재 예약 신호 없음 (정상 동작 확인)",
            test_notify=test_notify,
        )

    # 페이지가 그려지지 않았거나 예약 정보가 실려 오지 않았다 → 판정 보류(오탐 방지).
    print(
        f"[상태] 판정 보류: 예약 신호도, 장소 상세 데이터도 읽지 못했습니다 "
        f"(title: {probe.get('title') or '?'} / url: {host_path(probe.get('url') or '')} / "
        f"본문 길이: {probe.get('textLen')})"
    )
    browser.close()
    print(f"[속도] 확인 완료: 총 {elapsed():.2f}초")
    return finish_watch_run(
        state, None, "빠른 감시: 장소 상세 데이터를 읽지 못함",
        test_message="⚠️ 대추밭 감시 테스트: 장소 상세 데이터를 읽지 못했습니다 (마감 판정 안 함)",
        test_notify=test_notify,
    )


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


# ---------------------------------------------------------------------------
# 네이버 로그인 쿠키 주입 / 로그인 리다이렉트 판별
# ---------------------------------------------------------------------------

def inject_naver_cookies(context) -> int:
    """NAVER_NID_AUT / NAVER_NID_SES 환경변수를 .naver.com 쿠키로 주입한다.
    값은 절대 출력하지 않고, 주입한 쿠키 이름/개수만 남긴다."""
    cookies = []
    missing = []
    suspicious = []
    for cookie_name, env_name in NAVER_COOKIE_ENVS:
        value = (os.environ.get(env_name) or "").strip()
        if not value:
            missing.append(env_name)
            continue
        # 워크플로 env가 시크릿으로 치환되지 않은 상태(${{ ... }})면 쿠키로 쓸 수 없다.
        if "${{" in value or value.startswith("secrets."):
            suspicious.append(env_name)
            continue
        cookies.append({
            "name": cookie_name,
            "value": value,
            "domain": ".naver.com",
            "path": "/",
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        })

    if cookies:
        context.add_cookies(cookies)
        # 값은 절대 출력하지 않는다. 길이만 남겨 시크릿이 잘렸는지/비었는지 판단한다.
        lengths = ", ".join(f"{c['name']}={len(c['value'])}자" for c in cookies)
        print(
            f"[쿠키] 네이버 로그인 쿠키 {len(cookies)}개를 .naver.com에 주입했습니다 "
            f"(이름: {', '.join(c['name'] for c in cookies)} / 길이: {lengths} / 값은 출력하지 않음)"
        )
    if missing:
        print(f"[쿠키] {', '.join(missing)} 환경변수가 비어 있어 주입하지 못했습니다. 비로그인 상태로 확인합니다.")
    if suspicious:
        print(f"[쿠키] {', '.join(suspicious)} 값이 시크릿으로 치환되지 않았습니다(설정 오류로 보임). 비로그인 상태로 확인합니다.")
    return len(cookies)


def check_login_state(context) -> str:
    """주입한 쿠키가 실제로 통하는지 네이버 로그인 페이지로 확인한다.
    반환: '로그인됨(...)' / '비로그인(...)' / '판단 보류'
    쿠키 값은 읽지도 출력하지도 않고, 로그인 페이지가 로그인 폼을 보여 주는지만 본다."""
    probe = None
    try:
        probe = context.new_page()
        probe.goto("https://nid.naver.com/nidlogin.login", wait_until="domcontentloaded", timeout=25000)
        probe.wait_for_timeout(1500)
        url = probe.url or ""
        has_password = False
        try:
            has_password = probe.locator("input[type=password]").count() > 0
        except PlaywrightError:
            pass
        if "nidlogin.login" in url and has_password:
            return "비로그인(로그인 폼 표시)"
        if "nidlogin" not in url:
            return f"로그인됨(→ {host_path(url)})"
        return "판단 보류"
    except PlaywrightError as exc:
        return f"확인 실패({short_error(exc)})"
    finally:
        if probe is not None:
            try:
                probe.close()
            except PlaywrightError:
                pass


def host_path(url: str) -> str:
    """로그에 남길 주소(호스트+경로). 쿼리스트링은 토큰이 섞일 수 있어 버린다."""
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    return f"{parts.netloc}{parts.path}"


def find_login_redirect(context) -> str:
    """네이버 로그인 페이지로 실제로 넘어갔는지 확인한다.

    탭 자체가 로그인 주소가 되었거나(예약 페이지가 nidlogin으로 리다이렉트),
    어느 프레임이든 nidlogin 화면을 싣고 있으면 로그인이 필요한 상태로 본다.
    지도·장소 페이지에 숨어 있는 네이버 계정 관련 iframe을 잘못 잡지 않도록
    프레임은 'nidlogin' 화면일 때만 인정한다.
    반환: 로그인 주소(호스트+경로) 또는 빈 문자열."""
    for pg in context.pages:
        try:
            page_url = pg.url or ""
            frame_urls = [f.url or "" for f in pg.frames]
        except PlaywrightError:
            continue

        low_page = page_url.lower()
        if "nid.naver.com" in low_page or "nidlogin" in low_page:
            return host_path(page_url)

        for frame_url in frame_urls:
            if "nidlogin" in frame_url.lower():
                return host_path(frame_url)
    return ""


def report_login_needed(where: str, evidence: str, test_notify: bool, cookies_injected: int = 0) -> None:
    """로그인 리다이렉트를 '마감'과 구분해 명확히 남긴다."""
    print(
        f"[로그인 필요(쿠키 만료 또는 무효)] {where}: 네이버 로그인 페이지로 넘어갔습니다 ({evidence}). "
        "예약 달력은 로그인 상태에서만 열리므로 이번 실행은 예약 여부를 판정하지 않습니다. "
        "NAVER_NID_AUT / NAVER_NID_SES 시크릿을 새 쿠키로 갱신해야 합니다."
    )
    if cookies_injected == 0:
        print("[로그인 필요] 이번 실행에는 네이버 쿠키가 주입되지 않았습니다(시크릿 미설정 또는 빈 값).")
    if test_notify:
        send_telegram(
            "⚠️ 대추밭 감시 테스트: 네이버 로그인 필요(쿠키 만료 또는 무효). "
            "예약 달력을 열지 못해 마감으로 판정하지 않았습니다. 쿠키 갱신이 필요합니다."
        )


# ---------------------------------------------------------------------------
# 예약 달력 읽기 (프레임/페이지 공통)
# ---------------------------------------------------------------------------

def classify_day_cell(btn) -> tuple[str, str]:
    """달력 칸 하나를 (라벨, 상태)로 분류한다.
    상태: 가능 / 마감 / 휴무 / 비활성 / 오늘 / 라벨없음"""
    try:
        label = (btn.get_attribute("aria-label") or btn.inner_text() or "").strip()
    except PlaywrightError:
        try:
            label = (btn.inner_text() or "").strip()
        except PlaywrightError:
            label = ""
    label = " ".join(label.split())
    if not label:
        return "", "라벨없음"

    try:
        disabled = btn.is_disabled()
    except PlaywrightError:
        disabled = False

    if "마감" in label:
        return label, "마감"
    if "휴무" in label or "설날" in label or "추석" in label:
        return label, "휴무"
    if disabled:
        return label, "비활성"
    if "오늘" in label:
        # 기존 동작 유지: 오늘 칸은 예약 가능 목록에서 제외하고 따로 표시한다.
        return label, "오늘"
    return label, "가능"


def scan_calendar_buttons(target) -> list[str]:
    """target(Frame 또는 Page)의 달력에서 예약 가능 날짜 라벨을 모은다."""
    open_dates = []
    buttons = target.locator("table button")
    count = buttons.count()
    for i in range(count):
        label, state = classify_day_cell(buttons.nth(i))
        if state == "가능":
            open_dates.append(label)
    return open_dates


def log_calendar_dump(target, label: str, limit: int = 60) -> None:
    """달력 칸을 상태별로 로그에 남긴다(실제 달력까지 읽었는지 확인용)."""
    try:
        buttons = target.locator("table button")
        count = buttons.count()
    except PlaywrightError as exc:
        print(f"[달력] {label}: 달력 칸을 읽지 못했습니다 ({short_error(exc)})")
        return

    stats = {}
    rows = []
    for i in range(min(count, limit)):
        cell_label, state = classify_day_cell(buttons.nth(i))
        stats[state] = stats.get(state, 0) + 1
        if state != "라벨없음":
            rows.append(f"{cell_label}={state}")
    print(f"[달력] {label}: 칸 {count}개 / 상태별 {dict(sorted(stats.items()))}")
    if rows:
        print(f"[달력] {label} 칸 목록: " + " | ".join(rows))


MONTH_LABEL_JS = """
() => {
  const re = /^\\d{4}\\s*[.\\-/]\\s*\\d{1,2}$/;
  const els = document.querySelectorAll('span, strong, em, b, h2, h3, p, div, button');
  for (const el of els) {
    const t = (el.textContent || '').trim().replace(/\\s+/g, '');
    if (re.test(t)) return t;
  }
  return '';
}
"""


def month_from_cells(target) -> str:
    """달력 칸 라벨에 연·월이 들어 있으면(예: '2026.12.15') 그 달을 돌려준다."""
    try:
        buttons = target.locator("table button")
        count = min(buttons.count(), 45)
    except PlaywrightError:
        return "?"
    for i in range(count):
        try:
            label = buttons.nth(i).get_attribute("aria-label") or buttons.nth(i).inner_text() or ""
        except PlaywrightError:
            continue
        m = re.search(r"(\d{4})\s*[.\-/년]\s*(\d{1,2})", label)
        if m:
            return f"{m.group(1)}.{int(m.group(2))}"
    return "?"


def read_month_label(target) -> str:
    """달력이 보여 주는 달 표시(예: 2026.12)를 읽는다. 못 읽으면 '?'."""
    # 달 표시는 '2026.12'처럼 그 자체가 한 요소의 글자인 경우가 많아 그 형태만 찾는다.
    try:
        text = target.evaluate(MONTH_LABEL_JS)
    except PlaywrightError:
        text = ""
    if text:
        return text

    # 달 표시 요소를 못 찾으면 달력 칸 라벨의 날짜에서 달을 읽는다.
    from_cells = month_from_cells(target)
    if from_cells != "?":
        return from_cells

    try:
        body_text = target.locator("body").inner_text(timeout=4000)
    except PlaywrightError:
        return "?"
    if not body_text:
        return "?"
    m = re.search(r"(\d{4})\s*[.\-/년]\s*(\d{1,2})(?!\d)", body_text)
    if not m:
        return "?"
    return f"{m.group(1)}.{int(m.group(2))}"


def scan_calendar_target(target, label: str, wait_ms: int = ELEMENT_WAIT_MS) -> list[str]:
    """target의 달력을 프레임 재시도와 함께 읽고, 칸 상태를 로그로 남긴다.
    읽지 못하면 예외를 올려 '마감'으로 잘못 판정하지 않게 한다."""
    last_exc = None
    for attempt in range(1, FRAME_RETRIES + 1):
        try:
            locator_attached(target.locator("table button"), wait_ms)
            result = scan_calendar_buttons(target)
            log_calendar_dump(target, label)
            return result
        except PlaywrightError as exc:
            if not is_transient_frame_error(exc):
                raise
            last_exc = exc
            print(f"[재시도 {attempt}/{FRAME_RETRIES}] {label}: {short_error(exc)}")
        if attempt < FRAME_RETRIES:
            time.sleep(FRAME_RETRY_DELAY_MS / 1000)

    print(f"[실패] {label}: {FRAME_RETRIES}회 재시도 후에도 달력을 읽지 못했습니다 ({short_error(last_exc)})")
    raise last_exc if last_exc is not None else PlaywrightError(f"{label}: 달력을 읽지 못했습니다")


def next_month_button(target, wait_ms: int = 1500):
    """다음달 버튼(표기가 '다음달'/'다음 달' 등일 수 있다)을 찾는다."""
    for name in ("다음달", "다음 달", "다음"):
        loc = target.get_by_role("button", name=name)
        if locator_attached(loc, wait_ms):
            return loc
    return None


def press_next_month_target(target, label: str = "다음달 버튼 클릭", wait_ms: int = ELEMENT_WAIT_MS) -> bool:
    """다음달 버튼이 활성이면 한 번만 누른다. 반환값: 눌렀으면 True."""
    next_btn = next_month_button(target, wait_ms)
    if next_btn is None:
        print(f"[확인] {label}: 다음달 버튼을 찾지 못했습니다. 다음 달은 읽지 않습니다.")
        return False
    try:
        if next_btn.first.is_disabled():
            print(f"[확인] {label}: 다음달 버튼이 비활성입니다. 다음 달은 아직 열려 있지 않습니다.")
            return False
    except PlaywrightError:
        pass
    next_btn.first.click(timeout=ENTER_TIMEOUT_MS)
    print(f"[확인] {label}: 다음달 버튼을 눌렀습니다.")
    return True


def calendar_ready(target, wait_ms: int = 1500) -> bool:
    """target에 달력 칸(table button)이 실제로 있는지 확인한다."""
    try:
        return locator_attached(target.locator("table button"), wait_ms)
    except PlaywrightError:
        return False


def is_booking_url(url: str) -> bool:
    low = (url or "").lower()
    return "booking.naver.com" in low or "/booking" in low


def wait_calendar_target(page, context, timeout_ms: int = CALENDAR_WAIT_MS):
    """예약 달력이 실제로 그려진 대상(Frame 또는 Page)을 찾는다.
    반환: (설명, target) — 못 찾으면 (None, None)."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        candidates = []
        frame = get_entry_frame(page)
        if frame is not None:
            candidates.append(("장소 상세 프레임", frame))
        try:
            page_url = page.url or ""
        except PlaywrightError:
            page_url = ""
        if is_booking_url(page_url):
            candidates.append((f"예약 페이지({host_path(page_url)})", page))
        for pg in context.pages:
            if pg is page:
                continue
            try:
                pg_url = pg.url or ""
            except PlaywrightError:
                continue
            if pg_url.startswith("http"):
                candidates.append((f"예약 페이지({host_path(pg_url)})", pg))

        for label, target in candidates:
            if calendar_ready(target):
                return label, target

        if time.monotonic() >= deadline:
            return None, None
        page.wait_for_timeout(500)


# ---------------------------------------------------------------------------
# 프레임 분리(Frame was detached) 대응 도우미
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------

def log_page_state(page, context=None) -> None:
    """예약 요소를 찾지 못했을 때 원인을 로그로 남긴다(진단용, 동작에는 영향 없음)."""
    if context is not None:
        login = find_login_redirect(context)
        if login:
            print(f"[진단] 네이버 로그인 페이지로 넘어갔습니다: {login}")
    try:
        frame = wait_entry_frame(page, timeout_ms=5000)
        if frame is None:
            try:
                print("[진단] entryIframe 없음. url=", host_path(page.url), "title=", page.title())
            except PlaywrightError as exc:
                print("[진단] entryIframe 없음. 페이지 상태를 읽지 못했습니다:", short_error(exc))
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
        print(f"[진단] url={host_path(frame.url)} title={page.title()} buttons={btn_count} labels={labels}")
    except PlaywrightError as exc:
        print("[진단] 페이지 상태를 읽지 못했습니다:", short_error(exc))


# ---------------------------------------------------------------------------

def load_browser_stack() -> bool:
    """브라우저 경로가 필요할 때만 playwright를 불러온다. 없으면 False.
    기본(초고속) 실행에서는 이 함수를 부르지 않으므로 playwright 패키지가 없어도 된다."""
    global PlaywrightError, sync_playwright
    if sync_playwright is not None:
        return True
    try:
        from playwright.sync_api import Error as _PlaywrightError
        from playwright.sync_api import sync_playwright as _sync_playwright
    except Exception as exc:  # ImportError 포함
        print(f"[브라우저] Playwright를 불러오지 못했습니다: {short_error(exc)}")
        return False
    PlaywrightError = _PlaywrightError
    sync_playwright = _sync_playwright
    return True


def run_browser_watch(state: dict, test_notify: bool) -> int:
    """브라우저 경로(USE_BROWSER=true / ENABLE_CALENDAR_LOGIN_CHECK=true).
    장소 상세 화면을 직접 그려 예약 신호를 보거나, 로그인 상태로 예약 달력까지 읽는다.
    브라우저를 띄우지 못하면(설치본 없음 등) 감시를 멈추지 않고 HTTP 단독으로 판정한다."""
    try:
        return _run_browser_watch(state, test_notify)
    except Exception as exc:  # 브라우저 실행·드라이버 오류
        print(
            f"[브라우저] 브라우저 경로를 실행하지 못했습니다({short_error(exc)}). "
            "초고속(HTTP 단독) 모드로 확인합니다."
        )
        return run_http_watch(state, test_notify)


def _run_browser_watch(state: dict, test_notify: bool) -> int:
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
        # 브라우저 context 생성 직후 네이버 로그인 쿠키를 주입한다.
        injected = inject_naver_cookies(context)

        # 기본은 빠른 감시 모드다. 예약 달력까지 읽어야 할 때만(로그인 쿠키를 새로 넣었을 때 등)
        # ENABLE_CALENDAR_LOGIN_CHECK=true로 두면 기존 로그인·달력 확인 경로를 그대로 탄다.
        enable_calendar_check = os.environ.get(
            "ENABLE_CALENDAR_LOGIN_CHECK", ""
        ).strip().lower() in ("true", "1", "yes")
        if not enable_calendar_check:
            block_heavy_resources(context)
            return run_fast_watch(browser, context, state, test_notify)

        print("[모드] 달력 확인 모드: 네이버 로그인 상태를 확인하고 예약 달력까지 읽습니다.")

        login_state = check_login_state(context)
        logged_in = login_state.startswith("로그인됨")
        # 로그인 여부 자체를 확인하지 못한 경우(프로브 오류). 이런 실행은 '닫힘'을 단정하지 않는다.
        login_unknown = login_state == "판단 보류" or login_state.startswith("확인 실패")
        print(f"[로그인 상태] 네이버 세션: {login_state}")
        if not logged_in:
            report_login_needed("로그인 상태 확인", login_state, test_notify, injected)
            print(
                "[로그인 필요] 비로그인 상태로 계속 진행합니다. 장소 페이지에 예약창이 열려 있는지만 확인하고, "
                "예약 달력은 읽을 수 없으므로 '전체 마감'으로 단정하지 않습니다."
            )

        page = context.new_page()
        page.goto(PLACE_URL, wait_until="domcontentloaded", timeout=30000)

        login_url = find_login_redirect(context)
        if login_url:
            report_login_needed("장소 페이지 진입", login_url, test_notify, injected)
            browser.close()
            return finish_watch_run(state, None, "장소 페이지가 로그인 화면으로 넘어감")

        try:
            page.wait_for_selector("iframe#entryIframe", timeout=ENTRY_FRAME_TIMEOUT_MS)
            page.wait_for_timeout(2000)
        except PlaywrightError:
            pass

        entry_frame = wait_entry_frame(page)
        if entry_frame is None:
            frame_urls = [host_path(f.url) for f in page.frames]
            print("장소 상세 iframe을 찾지 못했습니다. title=", page.title(), "frames=", frame_urls)
            login_url = find_login_redirect(context)
            if login_url:
                report_login_needed("장소 상세 iframe 진입", login_url, test_notify)
            try:
                page_title = page.title()
            except PlaywrightError:
                page_title = "?"
            browser.close()
            return finish_watch_run(
                state, None, "장소 상세 iframe을 찾지 못함",
                test_message="" if login_url else f"⚠️ 테스트 실패: iframe 미탐지 (title: {page_title})",
                test_notify=test_notify,
            )

        if wait_frame_rendered(page) is None:
            print("장소 상세 페이지가 제때 그려지지 않았습니다. 마감으로 판정하지 않습니다.")
            log_page_state(page, context)
            login_url = find_login_redirect(context)
            if login_url:
                report_login_needed("장소 상세 페이지 렌더링", login_url, test_notify)
            try:
                page_title = page.title()
            except PlaywrightError:
                page_title = "?"
            browser.close()
            return finish_watch_run(
                state, None, "장소 상세 페이지 렌더링 지연",
                test_message="" if login_url else f"⚠️ 테스트 실패: 장소 페이지 렌더링 지연 (title: {page_title})",
                test_notify=test_notify,
            )

        if count_element(page, reserve_button_locator, "예약 버튼 확인", wait_ms=RESERVE_WAIT_MS) == 0:
            if logged_in:
                print("예약 버튼 없음 (전체 마감)")
            else:
                print(
                    "[로그인 필요] 예약 버튼도 없고 네이버 세션도 비로그인 상태입니다. "
                    "예약창이 열린 신호가 없어 '닫힘'으로 기록하되, 날짜 확인은 로그인 후에만 가능합니다."
                )
            log_page_state(page, context)
            login_url = find_login_redirect(context)
            if login_url:
                report_login_needed("예약 버튼 확인", login_url, test_notify)
                browser.close()
                return finish_watch_run(state, None, "예약 버튼 확인 중 로그인 화면으로 넘어감")
            browser.close()
            if logged_in:
                # 로그인 상태에서 예약 버튼이 없다 = 예약창이 닫혀 있다는 확실한 신호.
                return finish_watch_run(
                    state, False, "로그인 상태에서 예약 버튼 없음",
                    test_message="🧪 GitHub Actions 감시 테스트: 현재 예약 버튼 없음 (정상 동작 확인)",
                    test_notify=test_notify,
                )
            if login_unknown:
                # 로그인 확인 자체가 실패했으면 화면을 믿고 '닫힘'을 남기지 않는다.
                return finish_watch_run(
                    state, None, "로그인 확인 실패 + 예약 버튼 없음",
                    test_message="🧪 GitHub Actions 감시 테스트: 현재 예약 버튼 없음 (정상 동작 확인)",
                    test_notify=test_notify,
                )
            return finish_watch_run(
                state, False, "비로그인 상태에서 예약 버튼 없음",
                test_message="🧪 GitHub Actions 감시 테스트: 현재 예약 버튼 없음 (정상 동작 확인)",
                test_notify=test_notify,
            )

        if not click_element(page, reserve_button_locator, "예약 버튼 클릭", done_check=has_reserve_link):
            # 버튼이 사라졌다. 예약하기 링크 유무로 상태를 이어서 판단한다.
            print("예약 버튼이 더 이상 보이지 않습니다. 예약하기 링크로 상태를 확인합니다.")
        page.wait_for_timeout(2500)

        if not logged_in:
            # 비로그인 상태에서는 달력을 읽을 수 없다. 다만 예약 버튼이 나타났거나
            # 클릭이 로그인 화면으로 넘어갔다면 예약창(취소표 포함)이 열린 신호다.
            login_url = find_login_redirect(context)
            link_present = count_element(page, reserve_link_locator, "예약하기 링크 확인", wait_ms=3000) > 0
            print(
                "[로그인 필요] 비로그인 상태여서 예약 달력을 읽지 못합니다 "
                f"(예약하기 링크: {'있음' if link_present else '없음'}, 로그인 리다이렉트: {login_url or '없음'})."
            )
            is_open = judge_reservation_open(
                logged_in=False, found=[], link_present=link_present, login_url=login_url
            )
            browser.close()
            if is_open:
                print("[확인] 예약창이 열린 것으로 보입니다. 날짜는 확인하지 못했습니다.")
                msg = (
                    "🔔 대추밭백한의원 예약창이 열린 것으로 보입니다!\n"
                    "(감시 봇이 네이버 비로그인 상태라 날짜까지는 확인하지 못했습니다. 지금 직접 확인해 보세요.)\n"
                    f"{BOOKING_LINKS}"
                )
                return finish_watch_run(
                    state, True, "비로그인 상태에서 예약창 열림 신호(예약하기 링크/로그인 리다이렉트)",
                    open_message=msg, test_notify=test_notify,
                )
            return finish_watch_run(state, False, "비로그인 상태에서 예약창 열림 신호 없음", test_notify=test_notify)

        login_url = find_login_redirect(context)
        if login_url:
            report_login_needed("예약 버튼 클릭 후", login_url, test_notify)
            browser.close()
            return finish_watch_run(state, None, "예약 버튼 클릭 후 로그인 화면으로 넘어감")

        if count_element(page, reserve_link_locator, "예약하기 링크 확인") == 0:
            if logged_in:
                print("예약하기 링크 없음 (전체 마감)")
            else:
                print("예약하기 링크 없음 (비로그인 상태여서 마감으로 단정하지 않음)")
            log_page_state(page, context)
            browser.close()
            if logged_in:
                return finish_watch_run(
                    state, False, "예약하기 링크 없음",
                    test_message="🧪 GitHub Actions 감시 테스트: 예약하기 링크 없음 (정상 동작 확인)",
                    test_notify=test_notify,
                )
            return finish_watch_run(
                state, None, "비로그인 상태에서 예약하기 링크 없음",
                test_message="🧪 GitHub Actions 감시 테스트: 예약하기 링크 없음 (정상 동작 확인)",
                test_notify=test_notify,
            )

        pages_before = list(context.pages)
        if not click_element(page, reserve_link_locator, "예약하기 링크 클릭", done_check=has_reserve_calendar):
            print("예약하기 링크가 더 이상 보이지 않습니다. 예약 캘린더로 상태를 확인합니다.")
        page.wait_for_timeout(2500)

        login_url = find_login_redirect(context)
        if login_url:
            report_login_needed("예약하기 링크 클릭 후", login_url, test_notify)
            browser.close()
            return finish_watch_run(state, None, "예약하기 링크 클릭 후 로그인 화면으로 넘어감")

        # 예약하기가 새 탭(booking.naver.com)을 열 수도, 장소 상세 프레임 안에서
        # 달력을 열 수도 있다. 달력 칸이 실제로 있는 쪽을 대상으로 삼는다.
        target_label, target = wait_calendar_target(page, context)
        if target is None:
            login_url = find_login_redirect(context)
            if login_url:
                report_login_needed("예약 달력 열기", login_url, test_notify)
                browser.close()
                return finish_watch_run(state, None, "예약 달력을 여는 중 로그인 화면으로 넘어감")
            opened = [host_path(pg.url) for pg in context.pages if pg not in pages_before]
            print("예약 달력을 찾지 못했습니다. 마감으로 판정하지 않습니다.", "새 탭:", opened)
            log_page_state(page, context)
            browser.close()
            return finish_watch_run(
                state, None, "예약 달력을 열지 못함",
                test_message="⚠️ 대추밭 감시 테스트: 예약 달력을 열지 못했습니다 (마감 판정 안 함)",
                test_notify=test_notify,
            )

        print(f"[달력] 달력을 읽을 대상: {target_label}")
        if target_label.startswith("예약 페이지"):
            try:
                target.wait_for_load_state("domcontentloaded", timeout=10000)
            except PlaywrightError:
                pass

        found = []

        # 이번 달 확인
        this_month_label = read_month_label(target)
        print(f"[달력] 이번 달 표시: {this_month_label}")
        this_month = scan_calendar_target(target, "이번달 캘린더 확인")
        for d in this_month:
            found.append(f"이번달 {d}")

        # 다음 달 확인
        if press_next_month_target(target):
            before_label = this_month_label
            after_label = before_label
            for _ in range(12):
                time.sleep(0.5)
                after_label = read_month_label(target)
                if after_label != before_label:
                    break
            print(f"[달력] 다음 달 표시: {after_label}")
            if after_label == before_label:
                print("[확인] 다음달 버튼을 눌렀지만 달 표시가 바뀌지 않았습니다. 지금 보이는 달을 다시 읽습니다.")
            next_month = scan_calendar_target(target, "다음달 캘린더 확인")
            for d in next_month:
                found.append(f"다음달 {d}")

        # 로그인 상태로 달력까지 읽었는지 남긴다(테스트 확인용).
        print(
            f"[확인] 로그인 상태로 예약 달력 확인 완료: {this_month_label} {len(this_month)}건, "
            f"다음달 {len(found) - len(this_month)}건"
        )

        browser.close()

    is_open = judge_reservation_open(logged_in=True, found=found)
    if is_open:
        msg = (
            "🚨 경주 대추밭백한의원 취소표 오픈!\n"
            f"예약 가능 날짜: {', '.join(found)}\n"
            f"{BOOKING_LINKS}"
        )
        reason = f"로그인 상태에서 달력 확인 ({len(found)}건 예약 가능)"
    else:
        print("이번달·다음달 전 날짜 마감/휴무")
        msg = ""
        reason = "로그인 상태에서 달력 확인 (전 날짜 마감/휴무)"

    return finish_watch_run(
        state, is_open, reason,
        open_message=msg,
        test_message="🧪 GitHub Actions 감시 테스트: 전 날짜 마감 확인 완료! (정상 동작 중)",
        test_notify=test_notify,
    )


def browser_mode_requested() -> bool:
    """브라우저 경로로 돌릴지 결정한다(기본은 초고속 HTTP 단독).
    USE_BROWSER=true: 화면을 그려 예약 신호를 보는 이전 빠른 감시 경로
    ENABLE_CALENDAR_LOGIN_CHECK=true: 로그인 상태로 예약 달력까지 읽는 경로"""
    for env_name in ("USE_BROWSER", "ENABLE_CALENDAR_LOGIN_CHECK"):
        if os.environ.get(env_name, "").strip().lower() in ("true", "1", "yes"):
            return True
    return False


def main() -> int:
    test_notify = os.environ.get("TEST_NOTIFY", "").lower() == "true"

    # 직전 실행의 판정(예약창 열림/닫힘)을 먼저 읽는다. 이번에 새로 열렸을 때만 알림을 보낸다.
    state = load_watch_state()
    print(
        f"[상태] 직전 판정: {'열림' if state.get('open') is True else '닫힘'} "
        f"(updated_at: {state.get('updated_at', '기록 없음')})"
    )

    if browser_mode_requested():
        if load_browser_stack():
            return run_browser_watch(state, test_notify)
        # 브라우저를 못 쓰면 같은 판정을 HTTP로 대신한다(감시를 멈추지 않는다).
        print(
            "[모드] 브라우저 경로를 요청했지만 Playwright를 쓸 수 없어 "
            "초고속(HTTP 단독) 모드로 이어서 확인합니다. "
            "화면·달력까지 읽으려면 pip install playwright 로 설치한 환경에서 다시 실행하세요."
        )

    return run_http_watch(state, test_notify)


if __name__ == "__main__":
    sys.exit(main())
