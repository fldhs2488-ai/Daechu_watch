"""대추밭백한의원 네이버 예약 취소표 감시.

판정 방식
---------
장소 상세 HTML의 `naverBooking`(예약 버튼) 값만 보고 '예약창 열림'을 판정하던 초기 버전은
그 신호가 실제 예약 가능한 날짜와 무관해서, 전 날짜가 마감인데도 열림으로 잘못 알리는
오탐이 있었다.

지금은 네이버 예약이 비로그인 상태에서도 내려주는 달력 GraphQL
(`m.booking.naver.com/graphql?opName=hourlySchedule`)을 직접 조회해, 이번 달·다음 달
날짜별 예약 가능 여부를 읽고 **직전 실행의 '예약 가능 날짜 집합'과 비교해 새로 열린
날짜가 있을 때만** 텔레그램으로 알린다.

- 로그인 쿠키(NID_AUT/NID_SES)는 쓰지 않는다. 비로그인 요청만 보낸다.
- HTTP 401/403/429, 차단 페이지, GraphQL errors, 필드 누락처럼 신뢰할 수 없는 응답은
  '판정 보류'로 처리하고 상태 파일을 덮어쓰지 않는다(오탐·상태 손상 방지).
- TEST_NOTIFY=true 실행은 테스트 메시지만 보내고 상태 파일은 건드리지 않는다.

예약창(페이지) 상태
-------------------
슬롯 잔여와 별개로 예약 페이지 자체가 닫혀 있으면(업체 마감·매진으로 인한 "운영하지 않는
예약 페이지입니다") 사용자가 링크로 들어가도 예약할 수 없다. 그래서 예약창 상태를
조회(타임아웃 4초)해 열림/닫힘/확인 불가를 판별하고, 알림 상단에 그 상태와 우회
링크(기본 상품·모바일 홈)를 함께 적는다. 실패해도 알림 자체는 반드시 발송된다.

이 조회는 아래 두 경우에만 한다.
  · 새 날짜가 열려 알림을 보낼 때 1회
  · **달력 API에 빈자리가 남아 있는 회차**(`available` 1건 이상)마다 1회 — 빈자리는 그대로인데
    바깥 예약창이 닫혀 있다가 열리는 '전환'이 사용자가 실제로 예약할 수 있게 되는 순간이다.
    직전 기록(`state.page_status`)이 열림이 아니었는데 이번에 열림이면 '예약창 열림 전환'
    알림을 보낸다(한 실행 안에서 보낸 뒤 바로 끝내 중복 발송 없음). 확인 불가(차단·파싱 실패)는
    직전 기록을 덮어쓰지 않아 닫힘↔확인 불가가 오가도 거짓 전환이 생기지 않는다.
  · API 빈자리가 0건인 평상시 회차에는 조회하지 않는다(추가 요청 0회, 감시 속도 유지).
    이때 저장된 `page_status`도 비운다.

판별은 네이버 플레이스 홈(`m.place.naver.com/hospital/13258169/home`) 첫 HTML에 실려 오는
서버 데이터 `naverBooking`으로 한다(예약 버튼이 붙는 조건과 같은 값).
  `bookingBusinessId`(또는 `naverBookingUrl`)에 값이 있음 → 열림
  `naverBooking`은 있는데 두 값이 null                → 닫힘
  `naverBooking` 자체가 없음(차단·구조 변경)           → 확인 불가
  HTTP 오류(429 등)·타임아웃·예외                      → 확인 불가
예약 상품 페이지(`m.booking.naver.com/.../items/6566444`)는 예약이 닫혀 있어도 CSR 껍데기에
`__APOLLO_STATE__`를 실어 내려서 '열림'으로 오판했다(2026-12-15 취소표 알림 오탐). 그래서
판별 근거를 플레이스 홈 서버 데이터로 바꿨다.

슬롯 정렬(SLOT_OFFSET)
----------------------
러너 여러 개를 병렬로 띄워 조회 간격을 좁힐 때, 각 러너의 첫 조회 시각을 벽시계 초로
맞춘다. `SLOT_OFFSET=7`이면 `time.time() % 20`이 7초가 되는 순간까지(최대 20초) 기다린 뒤
20초 간격으로 3회 조회한다. 그래서 러너 기동 지터와 무관하게 슬롯 0·7·14초 러너의 호출이
실제로 0/7/14/20/27/34/40/47/54초에 분산된다(1분 9샘플, 실효 약 6.7초 간격).
`SLOT_OFFSET`이 없으면 정렬 없이 바로 조회한다(기존 동작). TEST_NOTIFY=true도 대기 없이
즉시 조회한다.

알림과 로그에는 그 날짜에 실제로 비어 있는 시간대까지 같이 적는다(`• 2026-12-17 (목) · 15:00`).
시간대는 이미 받아둔 달력 응답에서 꺼내므로 추가 요청이 늘지 않는다. 응답의 슬롯 시각은
UTC(`2026-12-17T06:00:00Z`)로 오기 때문에 한국시간(`15:00`)으로 바꿔 쓴다.

watch.yml과의 호환
------------------
`python check.py` + 환경변수(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TEST_NOTIFY, SLOT_OFFSET)와
`.watch_state/state.json` 상태 파일 경로는 그대로 유지한다.
"""

import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# 대상 정의 (네이버 예약: 업종 13 / 업체 1359557 / 아이템 6566444 = 진료)
# ---------------------------------------------------------------------------
BOOKING_TYPE_ID = 13
BUSINESS_ID = "1359557"
BIZ_ITEM_ID = "6566444"

CALENDAR_URL = "https://m.booking.naver.com/booking/13/bizes/1359557/items/6566444"
PLACE_MOBILE_HOME_URL = "https://m.place.naver.com/hospital/13258169/home"
GRAPHQL_URL = "https://m.booking.naver.com/graphql?opName=hourlySchedule"

# ---------------------------------------------------------------------------
# 예약창(페이지) 열림/닫힘 판별
# ---------------------------------------------------------------------------
# 달력 API는 '슬롯 잔여'를 알려주지만, 사용자가 링크로 들어갔을 때 보는 예약 페이지는
# 별개로 닫혀 있을 수 있다("운영하지 않는 예약 페이지입니다" — 업체가 예약 페이지를 닫았거나
# 매진으로 예약 서비스가 닫힌 경우). 그래서 새 날짜 알림을 보내기 직전에 1회만 조회해
# 그 상태를 알림에 함께 적는다. 평소 감시 주기·호출량은 건드리지 않는다.
#
# 조회 대상은 플레이스 홈이다. 예약 상품 페이지는 예약이 닫혀 있어도 CSR 껍데기에
# `__APOLLO_STATE__`를 실어 내려서 '열림'으로 오판했다(2026-12-15 오탐).
BOOKING_STATUS_URL = PLACE_MOBILE_HOME_URL
# 알림 직전 1회뿐이라 짧게 끊는다. 이 조회가 늦어도 알림 자체는 반드시 나가야 한다.
BOOKING_STATUS_TIMEOUT_S = 4.0

STATUS_OPEN = "open"
STATUS_CLOSED = "closed"
STATUS_UNKNOWN = "unknown"

# 알림에 그대로 쓰는 상태 문구.
STATUS_LABELS = {
    STATUS_OPEN: "🟢 예약창 열림 (플레이스에 예약 버튼 있음)",
    STATUS_CLOSED: "🔴 예약창 닫힘 (플레이스에 예약 버튼 없음)",
    STATUS_UNKNOWN: "⚪ 예약창 상태 확인 불가",
}
# '전환' 알림에 쓰는 짧은 상태 문구.
STATUS_SHORT = {
    STATUS_OPEN: "🟢 열림",
    STATUS_CLOSED: "🔴 닫힘",
    STATUS_UNKNOWN: "⚪ 확인 불가",
}

# 플레이스 홈 HTML에 실린 서버 데이터(naverBooking)에서 예약 채널 값을 읽는 패턴.
# 응답에 따라 `"naverBooking":{` 또는 JSON 문자열로 한 번 더 이스케이프된
# `\"naverBooking\":{` 형태로 내려오므로, 먼저 이스케이프를 풀고(_unescape_json_text) 본다.
NAVER_BOOKING_RE = re.compile(r'"naverBooking"\s*:\s*\{')
# 구조가 예상과 달라 json.loads가 실패할 때 쓰는 필드 단위 대체 파서(값은 원문 그대로).
BOOKING_FIELD_RES = {
    "bookingBusinessId": re.compile(r'"bookingBusinessId"\s*:\s*([^,}]*)'),
    "naverBookingUrl": re.compile(r'"naverBookingUrl"\s*:\s*([^,}]*)'),
    "bookingButtonName": re.compile(r'"bookingButtonName"\s*:\s*([^,}]*)'),
}

PAGE_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    # 플레이스 홈은 40만자(약 400KB)다. gzip으로 받으면 89KB로 줄어 전송량과 소요 시간이
    # 함께 줄어든다(2026-12-16 실측: 408KB·1.33초 → 89KB·1.01초). urllib은 압축을 자동으로
    # 풀지 않으므로 fetch_booking_status에서 직접 푼다.
    "Accept-Encoding": "gzip",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
        "Mobile/15E148 Safari/604.1"
    ),
}

WEEKDAY_KR = ("월", "화", "수", "목", "금", "토", "일")

# 달력 API 응답에서 날짜별 가용성을 만들 때 쓰는 필드만 요청한다(응답 크기 최소화).
SCHEDULE_QUERY = """
query hourlySchedule($scheduleParams: ScheduleParams) {
  schedule(input: $scheduleParams) {
    bizItemSchedule {
      hourly {
        unitStartDateTime
        isBusinessDay
        isSaleDay
        isUnitSaleDay
        isUnitBusinessDay
        isHoliday
        stock
        unitStock
        bookingCount
        occupiedBookingCount
        unitBookingCount
        minBookingCount
      }
    }
  }
}
"""

REQUEST_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": "https://m.booking.naver.com",
    "Referer": CALENDAR_URL,
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
        "Mobile/15E148 Safari/604.1"
    ),
}

HTTP_TIMEOUT_S = 20
# 오늘 날짜의 슬롯은 시작 시각이 이만큼 안으로 다가오면 예약 대상에서 뺀다.
# (이미 지난 시간대의 슬롯도 API 응답에는 잔여 수량이 그대로 남아 있어서, 시간 조건이 없으면
#  '오늘 예약 가능' 오탐이 생긴다.)
SLOT_LEAD_MINUTES = 30
# 1분 주기 실행 한 번 안에서 20초 간격으로 최대 3회 확인한다(0초 → 20초 → 40초).
# 새로 열린 날짜를 찾으면 그 회차에서 바로 알림을 보내고 남은 대기는 건너뛴다.
HTTP_ROUNDS = 3
HTTP_ROUND_INTERVAL_S = 20

# 병렬 러너의 첫 조회를 벽시계 초로 맞출 때 쓰는 주기(=회차 간격)와 허용 오차.
# 이미 슬롯 초에 거의 닿아 있으면(오차 이내) 굳이 한 바퀴(20초)를 기다리지 않는다.
SLOT_CYCLE_S = HTTP_ROUND_INTERVAL_S
SLOT_ALIGN_TOLERANCE_S = 0.15

# 응답이 정상인지 판단할 때 쓰는 최소 기준. 달력이 열려 있으면 한 달에 최소 이만큼의
# 날짜 정보가 내려온다. 이보다 적으면 '전부 마감'이 아니라 '구조 변경/부분 응답'으로 본다.
MIN_DATES_PER_MONTH = 10

STATE_DIR = ".watch_state"
STATE_PATH = os.path.join(STATE_DIR, "state.json")

THROTTLE_CODES = ("BookingAPITooManyRequests", "TOO_MANY_REQUESTS", "RATE_LIMITED")
# 차단·제한으로 보는 응답(로그에 [차단/보류]를 남기는 기준).
BLOCK_REASON_HINTS = ("요청 제한", "HTTP 429", "HTTP 403", "HTTP 401", "차단", "로그인 화면")


class CalendarFetchError(Exception):
    """달력 API를 신뢰할 수 없을 때(차단·오류·구조 변경). 판정 보류 사유가 된다."""

    def __init__(self, reason: str, status=None, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.detail = detail


class CalendarParseError(Exception):
    """응답 JSON을 날짜별 상태로 해석할 수 없을 때."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------------------
# 시간 도우미
# ---------------------------------------------------------------------------
def _seoul_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Seoul"))
    except Exception:  # tzdata가 없는 환경에서도 동작은 계속되게 한다.
        return datetime.now(timezone.utc) + timedelta(hours=9)


def now_iso() -> str:
    return _seoul_now().isoformat(timespec="seconds")


def short_error(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    return lines[0] if lines else exc.__class__.__name__


# 달력 API는 슬롯 시작 시각을 UTC(`2026-12-17T06:00:00Z`)로 내려준다(2026-12-15 실제 응답 확인).
# 사람이 읽는 알림·로그는 한국시간(+09:00)으로 적는다.
KST = timezone(timedelta(hours=9), "KST")


def slot_datetime(stamp):
    """`unitStartDateTime`을 한국시간(+09:00) aware datetime으로 바꾼다.

    해석할 수 없는 값이면 None을 돌려주고, 그 슬롯은 건너뛴다.
    UTC(`...Z`)와 오프셋 표기는 그대로 변환하고, 시간대 표기가 아예 없는 값(테스트 대역처럼
    한국시간으로 찍힌 응답)은 이미 한국시간이라고 본다.
    """
    if not isinstance(stamp, str):
        return None
    text = stamp.strip()
    if not text:
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


# ---------------------------------------------------------------------------
# 슬롯 정렬 (SLOT_OFFSET)
# ---------------------------------------------------------------------------
def _cli_slot_offset(argv):
    """`--slot-offset 7` / `--slot-offset=7` 인자 값. 없으면 None."""
    args = list(argv or [])
    for index, arg in enumerate(args):
        if arg == "--slot-offset" and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--slot-offset="):
            return arg.split("=", 1)[1]
    return None


def resolve_slot_offset(env_value=None, argv=None) -> tuple:
    """슬롯 오프셋을 정한다. 반환: (정렬된 오프셋 초, 정렬 사용 여부).

    CLI 인자(--slot-offset)가 환경변수 SLOT_OFFSET보다 우선한다. 값이 없으면 정렬하지 않고
    (기존 동작), 값이 있으면 0으로 읽히더라도 정렬한다(슬롯 0초 러너도 초를 맞춰야 한다).
    """
    raw = _cli_slot_offset(argv)
    if raw is None:
        raw = os.environ.get("SLOT_OFFSET") if env_value is None else env_value
    if raw is None or str(raw).strip() == "":
        return 0, False

    text = str(raw).strip()
    try:
        offset = int(text)
    except ValueError:
        print(f"[경고] SLOT_OFFSET 값이 정수가 아닙니다('{text}'). 0초 슬롯으로 처리합니다.")
        return 0, True

    normalized = offset % SLOT_CYCLE_S
    if normalized != offset:
        print(
            f"[경고] SLOT_OFFSET {offset} → {SLOT_CYCLE_S}초 주기 기준 "
            f"{normalized}초 슬롯으로 맞춥니다."
        )
    return normalized, True


def slot_align_wait(now: float, offset: int, cycle: int = SLOT_CYCLE_S,
                    tolerance: float = SLOT_ALIGN_TOLERANCE_S) -> float:
    """첫 조회를 슬롯 초에 맞추기 위해 기다릴 초(0 ~ cycle)."""
    target = offset % cycle
    position = now % cycle
    wait = (target - position) % cycle
    if wait <= tolerance or cycle - wait <= tolerance:
        return 0.0
    return wait


def align_to_slot(offset: int, sleep=time.sleep, wall_clock=time.time) -> float:
    """벽시계 초를 슬롯에 맞춰 대기하고, 정렬된 기준 시각(epoch)을 돌려준다.

    이후 회차는 이 기준 시각 + 20초 간격으로 예약해, 조회에 걸린 시간 때문에 간격이
    밀리지 않게 한다.
    """
    now = wall_clock()
    wait = slot_align_wait(now, offset)
    print(
        f"[정렬] 슬롯 {offset}초: 현재 위치 {now % SLOT_CYCLE_S:.2f}초 "
        f"({now_iso()}) → {wait:.2f}초 대기 후 첫 조회"
    )
    if wait > 0:
        sleep(wait)
    return wall_clock()


def second_of_minute(stamp: float) -> float:
    """로그 확인용: 그 시각의 '분 안에서의 초'(0~60)."""
    return stamp % 60.0


def watch_window(today: date):
    """감시할 날짜 범위: 이번 달 1일 ~ 다음 달 말일."""
    first_this = today.replace(day=1)
    if first_this.month == 12:
        first_next = date(first_this.year + 1, 1, 1)
    else:
        first_next = date(first_this.year, first_this.month + 1, 1)
    if first_next.month == 12:
        first_after = date(first_next.year + 1, 1, 1)
    else:
        first_after = date(first_next.year, first_next.month + 1, 1)
    return first_this, first_after - timedelta(days=1)


def month_keys(start: date, end: date):
    """범위에 들어가는 'YYYY-MM' 목록."""
    keys = []
    cur = start.replace(day=1)
    while cur <= end:
        keys.append(f"{cur.year:04d}-{cur.month:02d}")
        if cur.month == 12:
            cur = date(cur.year + 1, 1, 1)
        else:
            cur = date(cur.year, cur.month + 1, 1)
    return keys


def date_label(day_iso: str) -> str:
    """'2026-12-20' → '2026-12-20 (일)'."""
    try:
        d = datetime.strptime(day_iso, "%Y-%m-%d").date()
    except ValueError:
        return day_iso
    return f"{day_iso} ({WEEKDAY_KR[d.weekday()]})"


def date_times_label(day_iso: str, times=None) -> str:
    """'2026-12-17' + ['15:00'] → '2026-12-17 (목) · 15:00'. 시간대가 없으면 날짜만."""
    label = date_label(day_iso)
    times = [item for item in (times or []) if item]
    return f"{label} · {', '.join(times)}" if times else label


def date_link(day_iso: str) -> str:
    return f"{CALENDAR_URL}?startDate={day_iso}"


# ---------------------------------------------------------------------------
# 상태 파일
# ---------------------------------------------------------------------------
def load_watch_state() -> dict:
    """직전 실행의 상태를 읽는다. 없거나 망가졌으면 '예약 가능 날짜 없음'에서 시작한다."""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except FileNotFoundError:
        print(f"[상태] 이전 상태 파일이 없습니다({STATE_PATH}). 빈 상태에서 시작합니다.")
        return {"available_dates": [], "window_start": None, "window_end": None}
    except (OSError, ValueError) as exc:
        print(f"[상태] 상태 파일을 읽지 못했습니다({short_error(exc)}). 빈 상태에서 시작합니다.")
        return {"available_dates": [], "window_start": None, "window_end": None}

    if not isinstance(data, dict):
        print("[상태] 상태 파일 형식이 올바르지 않아 빈 상태에서 시작합니다.")
        return {"available_dates": [], "window_start": None, "window_end": None}

    dates = data.get("available_dates")
    if not isinstance(dates, list):
        # 예전 형식({"open": true/false})만 있는 경우: 날짜 정보가 없으므로 빈 집합으로 본다.
        if "open" in data:
            print("[상태] 예전 형식(open) 상태 파일입니다. 예약 가능 날짜는 빈 집합으로 시작합니다.")
        dates = []
    clean = sorted({d for d in dates if isinstance(d, str) and len(d) == 10})
    page_status = data.get("page_status")
    if page_status not in STATUS_LABELS:
        # 예전 상태 파일에는 이 기록이 없다. '기록 없음'(None)으로 두면 다음 관찰에서
        # 열림이면 전환 알림, 닫힘이면 조용히 기록만 한다.
        page_status = None
    return {
        "available_dates": clean,
        "window_start": data.get("window_start"),
        "window_end": data.get("window_end"),
        "page_status": page_status,
        "updated_at": data.get("updated_at"),
    }


def save_watch_state(state_payload: dict) -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as fp:
            json.dump(state_payload, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
        print(
            f"[상태] 저장: 예약 가능 날짜 {len(state_payload.get('available_dates') or [])}건 "
            f"({state_payload.get('window_start')} ~ {state_payload.get('window_end')}) · "
            f"예약창 {state_payload.get('page_status') or '기록 없음'}"
        )
    except OSError as exc:
        # 상태를 남기지 못하면 다음 실행이 같은 알림을 또 보낼 수 있다. 그래도 감시는 계속한다.
        print(f"[상태] 상태 파일을 쓰지 못했습니다: {short_error(exc)}")


# ---------------------------------------------------------------------------
# 달력 API 호출
# ---------------------------------------------------------------------------
def build_payload(start: date, end: date) -> dict:
    return {
        "operationName": "hourlySchedule",
        "variables": {
            "scheduleParams": {
                "businessTypeId": BOOKING_TYPE_ID,
                "businessId": BUSINESS_ID,
                "bizItemId": BIZ_ITEM_ID,
                "startDateTime": f"{start.isoformat()}T00:00:00",
                "endDateTime": f"{end.isoformat()}T23:59:59",
                "fixedTime": True,
                "includesHolidaySchedules": True,
            }
        },
        "query": SCHEDULE_QUERY,
    }


def fetch_calendar(start: date, end: date, opener=None) -> str:
    """달력 API를 한 번 호출해 본문 문자열을 돌려준다.

    신뢰할 수 없는 응답(HTTP 오류, 주소 이탈, HTML 차단 페이지)은 CalendarFetchError로 올린다.
    """
    payload = json.dumps(build_payload(start, end)).encode("utf-8")
    request = urllib.request.Request(
        GRAPHQL_URL, data=payload, headers=REQUEST_HEADERS, method="POST"
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=HTTP_TIMEOUT_S) as response:
            status = getattr(response, "status", None) or response.getcode()
            final_url = getattr(response, "geturl", lambda: GRAPHQL_URL)()
            charset = response.headers.get_content_charset() or "utf-8"
            body = response.read().decode(charset, "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise CalendarFetchError(f"HTTP {exc.code}", status=exc.code, detail=detail)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CalendarFetchError(f"요청 실패({short_error(exc)})")

    if status is not None and status >= 400:
        raise CalendarFetchError(f"HTTP {status}", status=status)
    if "nidlogin" in (final_url or "").lower():
        raise CalendarFetchError("로그인 화면으로 이동", status=status)
    head = (body or "").lstrip()[:200].lower()
    if head.startswith("<!doctype") or head.startswith("<html"):
        raise CalendarFetchError("HTML 차단/점검 페이지 응답", status=status)
    return body


# ---------------------------------------------------------------------------
# 응답 해석
# ---------------------------------------------------------------------------
def _remaining_stock(entry: dict):
    """슬롯 하나의 남은 자리 수. 계산할 수 없으면 None."""
    unit_stock = entry.get("unitStock")
    if unit_stock is None:
        unit_stock = entry.get("stock")
    if unit_stock is None:
        return None
    booked = entry.get("unitBookingCount") or 0
    try:
        return int(unit_stock) - int(booked)
    except (TypeError, ValueError):
        return None


def slot_bookable(entry: dict) -> bool:
    """슬롯 하나가 실제로 예약 가능한지 판단한다.

    네이버 예약 프런트가 쓰는 조건과 같다: 영업일·판매일·단위영업일·단위판매일이 모두
    참이고, 남은 자리가 최소 예약 수량 이상이어야 한다.
    """
    for key in ("isBusinessDay", "isSaleDay", "isUnitBusinessDay", "isUnitSaleDay"):
        if not entry.get(key):
            return False
    remain = _remaining_stock(entry)
    if remain is None:
        return False
    minimum = entry.get("minBookingCount") or 1
    try:
        minimum = int(minimum)
    except (TypeError, ValueError):
        minimum = 1
    return remain >= max(minimum, 1)


def _graphql_errors(data) -> list:
    if isinstance(data, dict):
        errors = data.get("errors")
        if isinstance(errors, list):
            return errors
    return []


def _error_codes(errors: list) -> list:
    codes = []
    for err in errors:
        if not isinstance(err, dict):
            continue
        ext = err.get("extensions")
        if isinstance(ext, dict) and ext.get("code"):
            codes.append(str(ext["code"]))
        elif err.get("message"):
            codes.append(str(err["message"]))
    return codes


def parse_schedule(body: str, start: date, end: date, min_day=None, now=None) -> dict:
    """달력 API 응답을 날짜별 상태로 해석한다.

    min_day: 예약 가능 날짜로 인정할 가장 이른 날짜(보통 오늘). 네이버는 이미 지난
    날짜의 잔여 슬롯 데이터도 함께 내려주므로, 이 값을 주지 않으면 과거 날짜가
    '예약 가능'으로 섞여 들어온다(오탐의 원인).
    now: 오늘 날짜의 슬롯 중 이미 시작 시각이 지난(또는 SLOT_LEAD_MINUTES 안으로 다가온)
    슬롯을 걸러내는 기준 시각(Asia/Seoul). None이면 시간 조건 없이 판단한다.

    반환: {
      "available": ["YYYY-MM-DD", ...],   # 실제 예약 가능한 날짜(오름차순)
      "past_bookable": [...],              # 과거라서 제외한 날짜(로그·검증용)
      "seen": {date: {"bookable": n, "closed": n, "holiday": bool}},
      "slot_times": {date: ["HH:MM", ...]},  # 예약 가능한 날짜별 빈 시간대(한국시간)
      "dates_with_data": int,
      "per_month": {"YYYY-MM": n},
      "holiday_bookable": [...],
    }
    날짜·시각은 API가 내려준 UTC(`...Z`)를 한국시간으로 바꿔 쓴다. 시간대(`slot_times`)는
    이미 받아둔 응답에서 꺼내므로 추가 요청이 늘지 않는다(2026-12-16 사용자 승인: “시간이
    늘지 않는다면”).
    응답이 오류·구조 변경 등으로 신뢰할 수 없으면 CalendarParseError를 올린다.
    """
    min_key = min_day.isoformat() if isinstance(min_day, date) else (min_day or None)
    cutoff = None
    if isinstance(now, datetime):
        cutoff = now.replace(tzinfo=None) + timedelta(minutes=SLOT_LEAD_MINUTES)
    try:
        data = json.loads(body)
    except ValueError:
        raise CalendarParseError("JSON 아님", detail=(body or "")[:200])

    errors = _graphql_errors(data)
    if errors:
        codes = _error_codes(errors) or ["알 수 없는 GraphQL 오류"]
        throttled = any(code in THROTTLE_CODES for code in codes)
        raise CalendarParseError(
            ("요청 제한(429 상당)" if throttled else "GraphQL errors"),
            detail=", ".join(codes)[:300],
        )

    if not isinstance(data, dict):
        raise CalendarParseError("응답 형식 이상", detail=str(type(data)))

    try:
        hourly = data["data"]["schedule"]["bizItemSchedule"]["hourly"]
    except (KeyError, TypeError):
        raise CalendarParseError("필수 필드 없음(data.schedule.bizItemSchedule.hourly)")

    if hourly is None:
        raise CalendarParseError("hourly가 null", detail=short_error(json.dumps(data)[:200]))
    if not isinstance(hourly, list):
        raise CalendarParseError("hourly 형식 이상", detail=str(type(hourly)))

    seen = {}
    available = []
    past_bookable = []
    holiday_bookable = []
    slot_times = {}
    for entry in hourly:
        if not isinstance(entry, dict):
            continue
        when = slot_datetime(entry.get("unitStartDateTime"))
        if when is None:
            continue
        # 슬롯 시각은 UTC로 내려오므로 한국시간으로 바꾼 뒤 날짜·시각을 함께 쓴다.
        day_date = when.date()
        if day_date < start or day_date > end:
            continue
        day = day_date.isoformat()

        bucket = seen.setdefault(day, {"bookable": 0, "closed": 0, "holiday": False})
        if entry.get("isHoliday"):
            bucket["holiday"] = True
        if slot_bookable(entry) and cutoff is not None and day == cutoff.date().isoformat():
            # 오늘 슬롯: 시작 시각이 지났거나 임박했으면 예약 대상이 아니다.
            if when.replace(tzinfo=None) <= cutoff:
                bucket["closed"] += 1
                continue
        if slot_bookable(entry):
            bucket["bookable"] += 1
            slot_times.setdefault(day, set()).add(when.strftime("%H:%M"))
            if min_key and day < min_key:
                if day not in past_bookable:
                    past_bookable.append(day)
            elif day not in available:
                available.append(day)
            if bucket["holiday"] and day not in holiday_bookable:
                holiday_bookable.append(day)
        else:
            bucket["closed"] += 1

    per_month = {}
    for day in seen:
        per_month[day[:7]] = per_month.get(day[:7], 0) + 1

    return {
        "available": sorted(available),
        "past_bookable": sorted(past_bookable),
        "seen": seen,
        "slot_times": {day: sorted(times) for day, times in sorted(slot_times.items())},
        "dates_with_data": len(seen),
        "per_month": per_month,
        "holiday_bookable": sorted(holiday_bookable),
    }


def validate_parse(parsed: dict, start: date, end: date) -> None:
    """'전부 마감'과 '응답이 비정상'을 구분한다. 비정상이면 CalendarParseError."""
    expected_months = month_keys(start, end)
    thin = {
        month: parsed["per_month"].get(month, 0)
        for month in expected_months
        if parsed["per_month"].get(month, 0) < MIN_DATES_PER_MONTH
    }
    if thin:
        detail = ", ".join(f"{m}: {n}일치" for m, n in thin.items())
        raise CalendarParseError("달력 날짜 정보가 너무 적음", detail=detail)


# ---------------------------------------------------------------------------
# 알림
# ---------------------------------------------------------------------------
def send_telegram(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[텔레그램] TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID 시크릿이 설정되지 않았습니다.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        ok = bool(res.get("ok"))
        print(f"[텔레그램] 전송 {'성공' if ok else '실패'} (ok={res.get('ok')})")
        return ok
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"[텔레그램] 전송 실패: {short_error(exc)}")
        return False


def build_open_message(new_dates: list, detected_at: str,
                       page_status: str = STATUS_UNKNOWN, slot_times=None) -> str:
    """새로 열린 날짜 알림.

    상단에 예약창(페이지) 열림/닫힘 상태를 적고, 링크를 세 가지로 병기한다.
    딥링크(?startDate=)가 에러 화면을 띄울 때를 대비해 기본 상품 페이지와 모바일 홈을 함께
    넣는다.

    slot_times: {날짜: ["HH:MM", ...]} — 그 날짜에 실제로 비어 있는 시간대(한국시간).
    날짜 줄을 `• 2026-12-17 (목) · 15:00`처럼 적어, 달력에서 어느 시간을 눌러야 하는지
    바로 알 수 있게 한다(여러 개면 `10:30, 15:00`).
    """
    ordered = sorted(new_dates)
    times_by_day = slot_times or {}
    status = page_status if page_status in STATUS_LABELS else STATUS_UNKNOWN
    link_day = ordered[0] if ordered else None
    lines = [f"🔔 대추밭백한의원 예약 가능 날짜가 새로 열렸습니다 ({len(ordered)}건)"]
    lines.append(STATUS_LABELS[status])
    for day in ordered[:10]:
        lines.append(f"• {date_times_label(day, times_by_day.get(day))}")
    if len(ordered) > 10:
        lines.append(f"• 외 {len(ordered) - 10}건")
    if link_day:
        lines.append(f"바로 예약: {date_link(link_day)}")
    lines.append(f"기본 상품: {CALENDAR_URL}")
    lines.append(f"모바일 홈: {PLACE_MOBILE_HOME_URL}")
    lines.append(f"감지 시각: {detected_at}")
    return "\n".join(lines)


def build_window_open_message(available: list, detected_at: str, slot_times=None,
                              previous_status: str = None) -> str:
    """API 빈자리는 그대로인데 바깥 예약창이 열릴 때 보내는 '예약창 열림 전환' 알림.

    `build_open_message`(새 날짜 알림)와 같은 정보를 담되, 제목과 직전 상태를 달리해
    두 알림을 구분한다. 날짜·시간대는 이미 받아둔 달력 응답에서 꺼내므로 추가 요청이 없다.

    available: 지금 예약 가능한 날짜(들) — 빈자리가 남아 있던 날이다.
    previous_status: 전환 직전에 기록해 둔 예약창 상태(None이면 기록 없음).
    """
    ordered = sorted(available)
    times_by_day = slot_times or {}
    before = STATUS_SHORT.get(previous_status, "기록 없음")
    link_day = ordered[0] if ordered else None
    lines = [f"🟢 예약창 열림 전환 — 대추밭백한의원 (빈자리 {len(ordered)}일)"]
    lines.append(f"플레이스 예약창이 열림: {before} → {STATUS_SHORT[STATUS_OPEN]}")
    for day in ordered[:10]:
        lines.append(f"• {date_times_label(day, times_by_day.get(day))}")
    if len(ordered) > 10:
        lines.append(f"• 외 {len(ordered) - 10}건")
    if link_day:
        lines.append(f"바로 예약: {date_link(link_day)}")
    lines.append(f"기본 상품: {CALENDAR_URL}")
    lines.append(f"모바일 홈: {PLACE_MOBILE_HOME_URL}")
    lines.append(f"감지 시각: {detected_at}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 예약창 상태 확인 (새 날짜 알림 직전 · 빈자리 유지 중)
# ---------------------------------------------------------------------------
def _unescape_json_text(html: str) -> str:
    """HTML 안의 서버 데이터가 JSON 문자열로 한 번 더 이스케이프된 경우를 푼다.

    플레이스 홈은 `\"naverBooking\":{...}`처럼 백슬래시로 이스케이프된 JSON을 script에
    넣어 보낸다(2026-12-15 실제 응답 확인). 이스케이프되지 않은 응답에는 영향이 없다.
    """
    return (html or "").replace('\\"', '"')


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

    None·번 문자열·문자열 'null'은 값이 없는 것으로 처리한다.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        out = value.strip()
        if out and out.lower() not in ("null", "none", "undefined"):
            return out
    return ""


def _booking_fields_by_regex(chunk: str) -> dict:
    """naverBooking 객체를 json.loads로 못 풀 때 필드만 정규식으로 건어진다."""
    data = {}
    for name, pattern in BOOKING_FIELD_RES.items():
        match = pattern.search(chunk or "")
        if not match:
            continue
        raw = match.group(1).strip()
        if raw == "null":
            data[name] = None
        elif raw.startswith('"'):
            data[name] = raw.strip('"')
        else:
            data[name] = raw
    return data


def parse_naver_booking(html) -> list:
    """HTML에서 naverBooking 객체를 모두 찾아 dict 목록으로 돌려준다. 없으면 빈 목록."""
    text = _unescape_json_text(html)
    found = []
    for match in NAVER_BOOKING_RE.finditer(text):
        chunk = _extract_json_object(text, match.end() - 1)
        if not chunk:
            continue
        try:
            data = json.loads(chunk)
        except ValueError:
            data = _booking_fields_by_regex(chunk)
        if isinstance(data, dict):
            found.append(data)
    return found


def judge_booking(objects: list) -> tuple:
    """naverBooking 객체들로 예약창 상태를 판별한다. 반환: (상태, 근거).

    플레이스에 예약 버튼이 붙는 조건과 같은 값(bookingBusinessId)을 본다.
    하나라도 값이 채워져 있으면 열림 — 알림을 놓치는 쪽이 더 큰 손실이다.
    객체는 있는데 값이 모두 null이면 닫힘.
    객체 자체가 없으면 차단·구조 변경으로 보고 확인 불가(닫힘으로 단정하지 않는다).
    """
    if not objects:
        return STATUS_UNKNOWN, "플레이스 예약 데이터(naverBooking) 미노출 — 차단·구조 변경 의심"

    for data in objects:
        business_id = _valid_booking_value(data.get("bookingBusinessId"))
        if business_id:
            return STATUS_OPEN, f"bookingBusinessId={business_id}"
    for data in objects:
        booking_url = _valid_booking_value(data.get("naverBookingUrl"))
        if booking_url:
            return STATUS_OPEN, f"naverBookingUrl={booking_url}"

    buttons = [str(data.get("bookingButtonName")) for data in objects
               if data.get("bookingButtonName")]
    extra = f", bookingButtonName={buttons[0]!r}" if buttons else ""
    return STATUS_CLOSED, f"bookingBusinessId=null{extra}"


def page_status_marker(html) -> tuple:
    """플레이스 홈 HTML에서 예약창 상태를 판별한다. 반환: (상태, 판별 근거)."""
    return judge_booking(parse_naver_booking(html))


def parse_page_status(html) -> str:
    """HTML → 'open' / 'closed' / 'unknown'."""
    return page_status_marker(html)[0]


def _status_result(status: str, reason: str = "") -> dict:
    return {"status": status, "reason": reason, "checked_at": now_iso()}


def _decompress_page_body(response, raw: bytes) -> bytes:
    """응답의 Content-Encoding이 gzip이면 본문을 푼다(urllib은 자동으로 풀지 않는다)."""
    encoding = ""
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            encoding = (headers.get("Content-Encoding") or "").strip().lower()
        except (AttributeError, TypeError):
            encoding = ""
    if encoding in ("gzip", "x-gzip"):
        return gzip.decompress(raw)
    return raw


def fetch_booking_status(opener=None, timeout=None, url: str = None) -> dict:
    """플레이스 홈 HTML을 1회 GET 해 예약창 상태를 돌려준다.

    반환: {"status": open/closed/unknown, "reason": 판별 근거, "checked_at": 시각}
    이 함수는 절대 예외를 올리지 않는다. 확인에 실패해도 취소표 알림은 그대로 나가야 한다.
    """
    timeout = BOOKING_STATUS_TIMEOUT_S if timeout is None else timeout
    target = url or BOOKING_STATUS_URL
    open_fn = opener or urllib.request.urlopen
    request = urllib.request.Request(target, headers=PAGE_HEADERS, method="GET")
    try:
        with open_fn(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            final_url = getattr(response, "geturl", lambda: target)()
            charset = response.headers.get_content_charset() or "utf-8"
            raw = _decompress_page_body(response, response.read())
            body = raw.decode(charset, "replace")
    except urllib.error.HTTPError as exc:
        return _status_result(STATUS_UNKNOWN, f"HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return _status_result(STATUS_UNKNOWN, f"요청 실패({short_error(exc)})")
    except Exception as exc:  # 예상 못 한 오류도 알림을 막지 않는다.
        return _status_result(STATUS_UNKNOWN, f"오류({exc.__class__.__name__})")

    if status is not None and status >= 400:
        return _status_result(STATUS_UNKNOWN, f"HTTP {status}")
    if "nidlogin" in (final_url or "").lower():
        return _status_result(STATUS_UNKNOWN, "로그인 화면으로 이동")

    result, reason = page_status_marker(body)
    return _status_result(result, f"{reason} / HTML {len(body)}자")


def build_test_message(available: list, window_start: date, window_end: date, at: str) -> str:
    if available:
        dates = ", ".join(available[:5]) + (" 외" if len(available) > 5 else "")
        head = f"🧪 대추밭 감시 테스트: 현재 예약 가능 날짜 {len(available)}건 ({dates})"
    else:
        head = "🧪 대추밭 감시 테스트: 이번 달·다음 달 모두 마감/휴무 (달력 API 정상 응답)"
    return "\n".join([
        head,
        f"조회 범위: {window_start.isoformat()} ~ {window_end.isoformat()}",
        f"바로 예약: {CALENDAR_URL}",
        f"모바일 홈: {PLACE_MOBILE_HOME_URL}",
        f"시각: {at}",
    ])


# ---------------------------------------------------------------------------
# 한 회차 확인
# ---------------------------------------------------------------------------
def check_once(today: date, fetch=fetch_calendar, now: datetime = None) -> dict:
    """달력 API를 한 번 조회해 날짜별 가용성을 돌려준다. 실패는 예외로 올린다."""
    start, end = watch_window(today)
    started = time.monotonic()
    body = fetch(start, end)
    took = time.monotonic() - started
    print(f"[API] 응답 {len(body)}자 / {took:.2f}초 (범위 {start} ~ {end})")

    # 지난 날짜는 잔여 슬롯이 남아 있어도 예약 대상이 아니므로 오늘부터만 인정한다.
    parsed = parse_schedule(body, start, end, min_day=today, now=now)
    validate_parse(parsed, start, end)
    parsed["window_start"] = start
    parsed["window_end"] = end
    return parsed


def log_parse_summary(parsed: dict) -> None:
    per_month = ", ".join(f"{m}: {n}일" for m, n in sorted(parsed["per_month"].items()))
    print(f"[파싱] 날짜 정보 {parsed['dates_with_data']}일 ({per_month})")
    bookable_days = [d for d, v in parsed["seen"].items() if v["bookable"] > 0]
    holiday_days = sorted(d for d, v in parsed["seen"].items() if v["holiday"])
    print(
        f"[파싱] 예약 가능 {len(parsed['available'])}일 / 슬롯 있는 마감·휴무 "
        f"{parsed['dates_with_data'] - len(bookable_days)}일 / 휴무 표시 {len(holiday_days)}일"
    )
    if parsed.get("past_bookable"):
        print(
            f"[파싱] 과거 날짜(제외) {len(parsed['past_bookable'])}일: "
            f"{', '.join(parsed['past_bookable'])}"
        )
    if parsed["available"]:
        times_by_day = parsed.get("slot_times") or {}
        print(
            "[파싱] 예약 가능 날짜: "
            + ", ".join(
                date_times_label(day, times_by_day.get(day)) for day in parsed["available"]
            )
        )
    if parsed["holiday_bookable"]:
        print(f"[경고] 휴무 표시가 있는데 예약 가능으로 보이는 날짜: {', '.join(parsed['holiday_bookable'])}")


# ---------------------------------------------------------------------------
# 감시 루프
# ---------------------------------------------------------------------------
def new_dates_since(previous: dict, current: list) -> tuple:
    """직전 상태와 비교해 새로 열린 날짜를 고른다.

    지난 실행의 감시 범위 밖 날짜(달이 바뀌며 새로 범위에 들어온 날짜)는 '새로 열린 것'이
    아니므로 알림에서 뺀다.
    """
    known = set(previous.get("available_dates") or [])
    prev_start = previous.get("window_start")
    prev_end = previous.get("window_end")

    fresh = []
    rolled = []
    for day in current:
        if day in known:
            continue
        if prev_start and prev_end:
            if day < str(prev_start) or day > str(prev_end):
                rolled.append(day)
                continue
        fresh.append(day)
    return sorted(fresh), sorted(rolled)


def log_round_result(calls: list, round_index: int, stamp: float, status: str) -> None:
    """회차마다 '몇 초에 호출했고 결과가 어땠는지'를 모아 둔다(마지막 [요약]용)."""
    calls.append({"round": round_index, "at": stamp, "second": second_of_minute(stamp),
                  "status": status})


def print_run_summary(calls: list, slot_offset: int, aligned: bool) -> None:
    """로그 한 줄만 보면 병렬 슬롯이 의도대로 어긋나 있는지 확인할 수 있게 한다."""
    if not calls:
        print("[요약] 달력 API 호출 없음")
        return
    slot = f"슬롯 {slot_offset}초" if aligned else "슬롯 미지정"
    blocked = sum(1 for item in calls if item["status"] != "OK")
    seconds = ", ".join(f"{item['second']:.2f}" for item in calls)
    rounds = ", ".join(f"{item['round']}회차 {item['status']}" for item in calls)
    print(
        f"[요약] {slot} · 호출 {len(calls)}회 · 정상 {len(calls) - blocked}회 · "
        f"차단/오류 {blocked}회 · 호출 초 {seconds}초"
    )
    print(f"[요약] 회차별 결과: {rounds}")
    if blocked:
        print("[차단/보류] 이번 실행은 차단·오류가 있어 상태를 확정하지 않았습니다.")


def is_block_reason(reason: str) -> bool:
    text = str(reason or "")
    return any(hint in text for hint in BLOCK_REASON_HINTS)


def read_page_status_safely(page_status) -> dict:
    """알림 직전 예약창 상태 조회를 감싼다. 어떤 실패도 '확인 불가'로 흡수한다."""
    try:
        result = page_status()
    except Exception as exc:
        return _status_result(STATUS_UNKNOWN, f"오류({exc.__class__.__name__})")

    if isinstance(result, str):
        return _status_result(result if result in STATUS_LABELS else STATUS_UNKNOWN, "")
    if not isinstance(result, dict):
        return _status_result(STATUS_UNKNOWN, "판별 결과 형식 이상")

    status = result.get("status")
    if status not in STATUS_LABELS:
        status = STATUS_UNKNOWN
    return _status_result(status, str(result.get("reason") or ""))


def log_page_status(info: dict, previous=None) -> None:
    """예약창 상태 조회 결과를 직전 기록과 함께 로그로 남긴다."""
    prev_label = previous if previous in STATUS_LABELS else "기록 없음"
    print(
        f"[예약창] 상태 {info['status']} (직전 {prev_label} / {info['reason'] or '근거 없음'})"
    )


def run_watch(state: dict, test_notify: bool, fetch=fetch_calendar,
              notify=send_telegram, today=None, now=None, sleep=time.sleep,
              slot_offset: int = 0, align: bool = False,
              wall_clock=time.time, page_status=fetch_booking_status) -> int:
    """감시 한 번(최대 HTTP_ROUNDS회 조회)을 수행하고 종료 코드를 돌려준다."""
    now = now or _seoul_now()
    today = today or now.date()
    start, end = watch_window(today)
    rounds = 1 if test_notify else HTTP_ROUNDS
    calls = []

    print(
        "[모드] 달력 API: 비로그인 GraphQL(hourlySchedule)로 날짜별 예약 가능 여부를 읽습니다 "
        f"(범위 {start} ~ {end} / 확인 {rounds}회 / 간격 {HTTP_ROUND_INTERVAL_S}초)."
    )
    if align:
        print(f"[모드] 슬롯 정렬: SLOT_OFFSET {slot_offset}초 (주기 {SLOT_CYCLE_S}초)")
    print(f"[상태] 직전 예약 가능 날짜 {len(state.get('available_dates') or [])}건")

    anchor = None
    if align and not test_notify:
        # 첫 조회 전에 벽시계 초를 슬롯에 맞춘다. TEST_NOTIFY는 즉시 실행한다.
        anchor = align_to_slot(slot_offset, sleep=sleep, wall_clock=wall_clock)
    elif align and test_notify:
        print("[정렬] TEST_NOTIFY=true 실행이므로 슬롯 정렬 대기 없이 즉시 조회합니다.")

    try:
        for round_index in range(1, rounds + 1):
            if round_index > 1:
                if anchor is None:
                    sleep(HTTP_ROUND_INTERVAL_S)
                else:
                    # 조회에 걸린 시간 때문에 간격이 밀리지 않도록 기준 시각에서 역산한다.
                    target = anchor + (round_index - 1) * HTTP_ROUND_INTERVAL_S
                    remaining = max(0.0, target - wall_clock())
                    print(
                        f"[대기] {remaining:.1f}초 뒤 {round_index}/{rounds}회차 "
                        f"(슬롯 {slot_offset}초 정렬)"
                    )
                    sleep(remaining)

            stamp = wall_clock()
            print(
                f"[회차 {round_index}/{rounds}] 달력 API 조회 "
                f"(호출 초 {second_of_minute(stamp):.2f}초 / {now_iso()})"
            )
            try:
                parsed = check_once(today, fetch=fetch, now=now)
            except CalendarFetchError as exc:
                last_error = f"{exc.reason}{' / ' + exc.detail if exc.detail else ''}"
                log_round_result(calls, round_index, stamp, f"실패:{exc.reason}")
                print(f"[실패] 달력 API 조회 실패: {last_error}")
                if is_block_reason(last_error):
                    print(f"[차단/보류] {exc.reason} — 이번 회차에서 즉시 중단합니다.")
                return finish(state, None, last_error, test_notify, notify, parsed=None)
            except CalendarParseError as exc:
                last_error = f"{exc.reason}{' / ' + exc.detail if exc.detail else ''}"
                log_round_result(calls, round_index, stamp, f"실패:{exc.reason}")
                print(f"[실패] 달력 응답을 해석할 수 없습니다: {last_error}")
                if is_block_reason(last_error):
                    print(f"[차단/보류] {exc.reason} — 이번 회차에서 즉시 중단합니다.")
                return finish(state, None, last_error, test_notify, notify, parsed=None)

            log_round_result(calls, round_index, stamp, "OK")
            log_parse_summary(parsed)
            available = parsed["available"]

            fresh, rolled = new_dates_since(state, available)
            if rolled:
                print(
                    f"[비교] 감시 범위가 넓어져 새로 보인 날짜 {len(rolled)}건은 알림에서 제외합니다: "
                    f"{', '.join(rolled)}"
                )

            if test_notify:
                print("[테스트] TEST_NOTIFY=true 실행이므로 상태 파일을 덮어쓰지 않습니다.")
                notify(build_test_message(available, start, end, now_iso()))
                return 0

            if fresh:
                # 알림 직전 1회만 예약창 상태를 확인한다. 실패·지연은 알림을 막지 않는다.
                info = read_page_status_safely(page_status)
                log_page_status(info, state.get("page_status"))
                message = build_open_message(fresh, now_iso(), info["status"],
                                             parsed.get("slot_times"))
                times_by_day = parsed.get("slot_times") or {}
                print(
                    f"[알림] 새로 열린 날짜 {len(fresh)}건: "
                    + ", ".join(date_times_label(day, times_by_day.get(day)) for day in fresh)
                )
                print(message)
                notify(message)
                # 이번에 본 상태를 함께 남긴다. 처음부터 열려 있던 경우 다음 회차에
                # '예약창 열림 전환'으로 같은 상황을 또 알리지 않게 하기 위해서다.
                save_watch_state({
                    "available_dates": available,
                    "window_start": start.isoformat(),
                    "window_end": end.isoformat(),
                    "page_status": info["status"],
                    "updated_at": now_iso(),
                })
                return 0

            if available:
                # 빈자리는 그대로인데 바깥 예약창이 닫혀 있다가 열리는 순간을 잡는다.
                # 이때가 링크로 들어가 실제 예약을 할 수 있게 되는 시점이다.
                info = read_page_status_safely(page_status)
                previous = state.get("page_status")
                log_page_status(info, previous)
                if info["status"] == STATUS_OPEN and previous != STATUS_OPEN:
                    message = build_window_open_message(
                        available, now_iso(), parsed.get("slot_times"), previous
                    )
                    times_by_day = parsed.get("slot_times") or {}
                    print(
                        f"[알림] 예약창 열림 전환 (직전 {previous or '기록 없음'} → open) · "
                        f"빈자리 {len(available)}일: "
                        + ", ".join(
                            date_times_label(day, times_by_day.get(day)) for day in available
                        )
                    )
                    print(message)
                    notify(message)
                    save_watch_state({
                        "available_dates": available,
                        "window_start": start.isoformat(),
                        "window_end": end.isoformat(),
                        "page_status": STATUS_OPEN,
                        "updated_at": now_iso(),
                    })
                    return 0
                if info["status"] != STATUS_UNKNOWN:
                    # 확인 불가(차단·파싱 실패)는 직전 기록을 덮어쓰지 않는다.
                    # 닫힘→확인 불가→닫힘이 오가도 거짓 전환이 생기지 않게 한다.
                    state["page_status"] = info["status"]
                print(
                    f"[예약창] 빈자리 {len(available)}일 유지 · 전환 없음 "
                    f"(기록 {state.get('page_status') or '기록 없음'})"
                )

            print(
                f"[비교] 새로 열린 날짜 없음 (현재 예약 가능 {len(available)}건 / "
                f"직전 {len(state.get('available_dates') or [])}건)"
            )

        # 모든 회차에서 새 날짜가 없었다 → 상태를 이번 결과로 갱신한다.
        return finish(state, available, "새로 열린 날짜 없음", test_notify, notify, parsed=parsed)
    finally:
        print_run_summary(calls, slot_offset, align)


def finish(state: dict, available, reason: str, test_notify: bool, notify, parsed) -> int:
    """판정 보류(available is None)면 상태를 그대로 두고, 아니면 저장한다."""
    if test_notify:
        print("[테스트] TEST_NOTIFY=true 실행이므로 상태 파일을 덮어쓰지 않습니다.")
        return 0

    if available is None:
        print(
            f"[차단/보류] 판정 보류({reason}): 이전 상태(예약 가능 "
            f"{len(state.get('available_dates') or [])}건)를 그대로 유지합니다. "
            "차단·구조 변경이면 잠시 뒤 자동으로 다시 확인합니다."
        )
        return 0

    page_status = state.get("page_status")
    if not available or page_status not in STATUS_LABELS:
        # 빈자리가 없으면 예약창 상태도 비운다(다음 빈자리에서 새로 판단).
        page_status = None

    save_watch_state({
        "available_dates": available,
        "window_start": parsed["window_start"].isoformat(),
        "window_end": parsed["window_end"].isoformat(),
        "page_status": page_status,
        "updated_at": now_iso(),
    })
    print(f"[상태] {reason}")
    return 0


def main(argv=None) -> int:
    test_notify = os.environ.get("TEST_NOTIFY", "").strip().lower() in ("true", "1", "yes")
    slot_offset, align = resolve_slot_offset(argv=sys.argv[1:] if argv is None else argv)
    state = load_watch_state()
    if state.get("updated_at"):
        print(f"[상태] 직전 판정 갱신 시각: {state['updated_at']}")
    return run_watch(state, test_notify, slot_offset=slot_offset, align=align)


if __name__ == "__main__":
    sys.exit(main())
