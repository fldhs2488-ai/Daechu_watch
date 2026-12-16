"""check.py 단위 테스트.

실행: python -m unittest discover -s tests -v
외부 네트워크는 쓰지 않는다(달력 API 응답은 테스트에서 만든 JSON으로 대체).
"""

import contextlib
import gzip
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import check  # noqa: E402


# ---------------------------------------------------------------------------
# 테스트용 달력 API 응답 만들기
# ---------------------------------------------------------------------------
def slot(day: str, bookable: bool, holiday: bool = False, stock: int = 1,
         booked: int = 0, hour: int = 10) -> dict:
    return {
        "unitStartDateTime": f"{day}T{hour:02d}:00:00",
        "isBusinessDay": True,
        "isSaleDay": True,
        "isUnitBusinessDay": True,
        "isUnitSaleDay": True,
        "isHoliday": holiday,
        "stock": stock,
        "unitStock": stock,
        "bookingCount": booked,
        "occupiedBookingCount": 0,
        "unitBookingCount": booked,
        "minBookingCount": 1,
    }


def body_for(start: date, end: date, bookable_days=(), closed_holidays=()) -> str:
    """범위의 모든 날짜에 대해 슬롯을 만들고, bookable_days만 예약 가능으로 표시한다."""
    bookable = set(bookable_days)
    holidays = set(closed_holidays)
    entries = []
    day = start
    while day <= end:
        key = day.isoformat()
        if key in bookable:
            entries.append(slot(key, True))
            entries.append(slot(key, False, booked=1, hour=14))
        elif key in holidays:
            entries.append(slot(key, False, holiday=True, booked=5))
        else:
            entries.append(slot(key, False, booked=1))
        day += timedelta(days=1)
    return json.dumps({"data": {"schedule": {"bizItemSchedule": {"hourly": entries}}}})


DEC = date(2026, 12, 1)
DEC_END = date(2026, 12, 31)
JAN = date(2027, 1, 1)
JAN_END = date(2027, 1, 31)


def utc_slot(stamp: str, bookable: bool, holiday: bool = False, stock: int = 1,
             booked: int = 0) -> dict:
    """실제 API처럼 UTC 문자열(`2026-12-17T06:00:00Z`)을 그대로 쓰는 슬롯 대역."""
    entry = slot(stamp[:10], bookable, holiday=holiday, stock=stock, booked=booked)
    entry["unitStartDateTime"] = stamp
    return entry


def body_of(entries) -> str:
    return json.dumps({"data": {"schedule": {"bizItemSchedule": {"hourly": entries}}}})


def closed_days(start: date, end: date, skip=()) -> list:
    """범위의 날짜를 모두 마감으로 채운다(시간대 테스트에서 그 날짜만 따로 채우고 싶을 때)."""
    skip = set(skip)
    entries = []
    day = start
    while day <= end:
        if day.isoformat() not in skip:
            entries.append(slot(day.isoformat(), False, booked=1))
        day += timedelta(days=1)
    return entries


# ---------------------------------------------------------------------------
# 예약창(플레이스 홈) 판별 테스트용 대역
# ---------------------------------------------------------------------------
def place_html(booking_id="1359557", booking_url="auto", extra=None, escape=True,
               include_booking=True, raw=None):
    """플레이스 홈 응답 대역을 만든다.

    실제 응답(2026-12-15 23:25 확인)은 서버 데이터가 `\"naverBooking\":{...}`처럼
    이스케이프된 채 script에 들어 있다. escape=True가 그 모양이다.
    """
    if raw is not None:
        return raw
    data = {
        "__typename": "PlaceDetailNaverBooking",
        "bookingBusinessId": booking_id,
        "businessTypeId": "13",
        "naverBookingUrl": None,
        "bookingDisplayName": "방문",
        "bookingButtonName": "예약",
        "bookingHubButtonName": None,
    }
    if booking_url == "auto":
        if booking_id is not None:
            data["naverBookingUrl"] = (
                f"https://m.booking.naver.com/booking/13/bizes/{booking_id}/items/6566444"
            )
    else:
        data["naverBookingUrl"] = booking_url
    if extra:
        data.update(extra)
    place = {"placeDetail": {"naverBooking": data} if include_booking else {"name": "대추밭백한의원"}}
    payload = json.dumps(place, ensure_ascii=False)
    if escape:
        payload = payload.replace('"', '\\"')
    return f'<script>window.__PRELOADED_STATE__ = "{payload}";</script>'


def escaped_html(payload: dict) -> str:
    """dict를 실제 플레이스 홈처럼 이스케이프된 script 문자열로 감싼다."""
    body = json.dumps(payload, ensure_ascii=False).replace('"', '\\"')
    return f'<script>window.__PRELOADED_STATE__ = "{body}";</script>'


OPEN_HTML = place_html("1359557")
OPEN_HTML_PLAIN = place_html("1359557", escape=False)
CLOSED_HTML = place_html(None)
BLOCK_HTML = "<!doctype html><html><body>잠시 후 다시 이용해 주세요</body></html>"


class FakeHeaders:
    def __init__(self, charset=None, content_encoding=None):
        self._charset = charset
        self._encoding = content_encoding

    def get_content_charset(self):
        return self._charset

    def get(self, name, default=None):
        if str(name).lower() == "content-encoding":
            return self._encoding
        return default


class FakeResponse:
    """urlopen이 돌려주는 응답 대역(컨텍스트 매니저).

    gzipped=True면 실제 서버처럼 gzip으로 압축된 본문을 돌려주고 헤더에
    `Content-Encoding: gzip`을 싣는다(2026-12-16 실측: 플레이스 홈은 gzip을 지원한다).
    """

    def __init__(self, body, status=200, url=None, gzipped=False):
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        if gzipped:
            raw = gzip.compress(raw)
        self._body = raw
        self.status = status
        self._url = url or check.BOOKING_STATUS_URL
        self.headers = FakeHeaders(content_encoding="gzip" if gzipped else None)

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def status_opener(body, status=200, url=None, calls=None, gzipped=False):
    """미리 정한 HTML을 돌려주는 opener. calls를 주면 호출 인자를 기록한다."""

    def opener(request, timeout=None):
        if calls is not None:
            calls.append({"url": request.full_url, "timeout": timeout,
                          "method": request.get_method(),
                          "headers": dict(request.header_items())})
        return FakeResponse(body, status=status, url=url, gzipped=gzipped)

    return opener


class StateDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_dir = check.STATE_DIR
        self._old_path = check.STATE_PATH
        check.STATE_DIR = self._tmp.name
        check.STATE_PATH = os.path.join(self._tmp.name, "state.json")

    def tearDown(self):
        check.STATE_DIR = self._old_dir
        check.STATE_PATH = self._old_path
        self._tmp.cleanup()

    def read_state(self):
        with open(check.STATE_PATH, encoding="utf-8") as fp:
            return json.load(fp)

    def write_state(self, payload):
        with open(check.STATE_PATH, "w", encoding="utf-8") as fp:
            json.dump(payload, fp)


# ---------------------------------------------------------------------------
# 파싱
# ---------------------------------------------------------------------------
class ParseTests(unittest.TestCase):
    def test_past_dates_are_excluded_from_available(self):
        # 네이버는 이미 지난 날짜의 잔여 슬롯도 함께 내려준다. 오늘 이전 날짜는 제외해야 한다.
        body = body_for(DEC, JAN_END, bookable_days=["2026-12-05", "2026-12-13", "2027-01-14"])
        parsed = check.parse_schedule(body, DEC, JAN_END, min_day=date(2026, 12, 15))
        self.assertEqual(parsed["available"], ["2027-01-14"])
        self.assertEqual(parsed["past_bookable"], ["2026-12-05", "2026-12-13"])

    def test_parse_finds_bookable_dates(self):
        body = body_for(DEC, JAN_END, bookable_days=["2026-12-20", "2027-01-14"])
        parsed = check.parse_schedule(body, DEC, JAN_END)
        self.assertEqual(parsed["available"], ["2026-12-20", "2027-01-14"])
        self.assertEqual(parsed["dates_with_data"], 62)
        self.assertEqual(parsed["per_month"]["2026-12"], 31)
        self.assertEqual(parsed["per_month"]["2027-01"], 31)

    def test_parse_all_closed_returns_empty(self):
        body = body_for(DEC, JAN_END, closed_holidays=["2026-12-25"])
        parsed = check.parse_schedule(body, DEC, JAN_END)
        self.assertEqual(parsed["available"], [])
        self.assertEqual(parsed["dates_with_data"], 62)
        check.validate_parse(parsed, DEC, JAN_END)  # 예외 없이 통과해야 한다

    def test_today_slots_already_passed_are_ignored(self):
        # 오늘 슬롯은 시작 시각이 지났으면(임박 포함) 예약 대상에서 뺀다.
        entries = [slot("2026-12-15", True, hour=10)]
        for offset in range(0, 31):
            day = (DEC + timedelta(days=offset)).isoformat()
            if day != "2026-12-15":
                entries.append(slot(day, False, booked=1))
        for offset in range(1, 31):
            entries.append(slot((JAN + timedelta(days=offset - 1)).isoformat(), False, booked=1))
        body = json.dumps({"data": {"schedule": {"bizItemSchedule": {"hourly": entries}}}})
        now = datetime(2026, 12, 15, 14, 0, 0)
        parsed = check.parse_schedule(body, DEC, JAN_END, min_day=date(2026, 12, 15), now=now)
        self.assertEqual(parsed["available"], [])

        # 같은 날 나중 시간대 슬롯이면 예약 가능으로 남는다.
        entries[0] = slot("2026-12-15", True, hour=17)
        body = json.dumps({"data": {"schedule": {"bizItemSchedule": {"hourly": entries}}}})
        parsed = check.parse_schedule(body, DEC, JAN_END, min_day=date(2026, 12, 15), now=now)
        self.assertEqual(parsed["available"], ["2026-12-15"])

    def test_slot_bookable_rules(self):
        self.assertTrue(check.slot_bookable(slot("2026-12-20", True)))
        # 남은 자리 0
        self.assertFalse(check.slot_bookable(slot("2026-12-20", True, stock=1, booked=1)))
        # 판매 중지
        entry = slot("2026-12-20", True)
        entry["isSaleDay"] = False
        self.assertFalse(check.slot_bookable(entry))
        # 단위 판매 중지
        entry = slot("2026-12-20", True)
        entry["isUnitSaleDay"] = False
        self.assertFalse(check.slot_bookable(entry))
        # 최소 예약 수량보다 적음
        entry = slot("2026-12-20", True, stock=1)
        entry["minBookingCount"] = 2
        self.assertFalse(check.slot_bookable(entry))

    def test_holiday_flag_is_reported_but_not_dropped(self):
        entries = [slot("2026-12-25", True, holiday=True)]
        for offset in range(1, 29):
            entries.append(slot((DEC + timedelta(days=offset)).isoformat(), False, booked=1))
        entries.append(slot("2027-01-05", False, booked=1))
        body = json.dumps({"data": {"schedule": {"bizItemSchedule": {"hourly": entries}}}})
        parsed = check.parse_schedule(body, DEC, JAN_END)
        self.assertEqual(parsed["available"], ["2026-12-25"])
        self.assertEqual(parsed["holiday_bookable"], ["2026-12-25"])

    def test_throttle_error_raises(self):
        body = json.dumps({
            "errors": [{
                "message": "BookingAPITooManyRequests",
                "extensions": {"code": "BookingAPITooManyRequests"},
            }],
            "data": {"schedule": {"bizItemSchedule": {"hourly": None}}},
        })
        with self.assertRaises(check.CalendarParseError) as ctx:
            check.parse_schedule(body, DEC, JAN_END)
        self.assertIn("요청 제한", ctx.exception.reason)

    def test_generic_graphql_error_raises(self):
        body = json.dumps({"errors": [{"message": "Invalid request",
                                       "extensions": {"code": "BAD_USER_INPUT"}}]})
        with self.assertRaises(check.CalendarParseError):
            check.parse_schedule(body, DEC, JAN_END)

    def test_missing_fields_raise(self):
        self.assertRaises(check.CalendarParseError,
                          check.parse_schedule, json.dumps({"data": {}}), DEC, JAN_END)
        self.assertRaises(check.CalendarParseError,
                          check.parse_schedule,
                          json.dumps({"data": {"schedule": {"bizItemSchedule": {"hourly": None}}}}),
                          DEC, JAN_END)
        self.assertRaises(check.CalendarParseError, check.parse_schedule, "<html>blocked</html>",
                          DEC, JAN_END)

    def test_thin_response_is_treated_as_abnormal(self):
        body = body_for(DEC, DEC_END)  # 다음 달 정보가 아예 없음
        parsed = check.parse_schedule(body, DEC, JAN_END)
        with self.assertRaises(check.CalendarParseError):
            check.validate_parse(parsed, DEC, JAN_END)


# ---------------------------------------------------------------------------
# 빈 시간대(KST HH:MM) 표시
# ---------------------------------------------------------------------------
class SlotTimeTests(unittest.TestCase):
    def test_utc_stamp_is_converted_to_kst(self):
        # 실제 응답(2026-12-15)의 2026-12-17 오후 3시 슬롯: unitStartDateTime은 UTC 06:00Z.
        when = check.slot_datetime("2026-12-17T06:00:00Z")
        self.assertEqual(when.strftime("%Y-%m-%d %H:%M"), "2026-12-17 15:00")
        self.assertEqual(when.utcoffset(), timedelta(hours=9))

    def test_midnight_utc_belongs_to_next_kst_date(self):
        # 2026-12-16T15:00:00Z = 2026-12-17 00:00 KST.
        when = check.slot_datetime("2026-12-16T15:00:00Z")
        self.assertEqual(when.strftime("%Y-%m-%d %H:%M"), "2026-12-17 00:00")

    def test_offset_and_naive_stamps(self):
        self.assertEqual(check.slot_datetime("2026-12-17T06:00:00+00:00").strftime("%H:%M"),
                         "15:00")
        self.assertEqual(check.slot_datetime("2026-12-17T15:00:00+09:00").strftime("%H:%M"),
                         "15:00")
        # 시간대 표기가 없는 값은 이미 한국시간으로 찍힌 응답으로 본다.
        self.assertEqual(check.slot_datetime("2026-12-17T15:00:00").strftime("%H:%M"), "15:00")

    def test_unreadable_stamp_is_skipped(self):
        for bad in (None, 123, "", "   ", "언젠가", "2026-13-01T00:00:00Z"):
            self.assertIsNone(check.slot_datetime(bad))
        entries = closed_days(DEC, JAN_END, skip=("2026-12-17",))
        entries.append({"unitStartDateTime": "언젠가", "unitStock": 1})
        parsed = check.parse_schedule(body_of(entries), DEC, JAN_END)
        self.assertEqual(parsed["available"], [])

    def test_parse_collects_sorted_kst_slot_times(self):
        entries = closed_days(DEC, JAN_END, skip=("2026-12-17",))
        entries.append(utc_slot("2026-12-17T06:00:00Z", True))            # 15:00
        entries.append(utc_slot("2026-12-17T01:30:00Z", True))            # 10:30
        entries.append(utc_slot("2026-12-17T02:00:00Z", False, booked=4))  # 11:00 마감
        parsed = check.parse_schedule(body_of(entries), DEC, JAN_END)
        self.assertEqual(parsed["available"], ["2026-12-17"])
        # 정렬되고, 마감된 시간대는 빠진다.
        self.assertEqual(parsed["slot_times"]["2026-12-17"], ["10:30", "15:00"])

    def test_duplicate_slot_times_are_merged(self):
        entries = closed_days(DEC, JAN_END, skip=("2026-12-17",))
        entries.append(utc_slot("2026-12-17T06:00:00Z", True))
        entries.append(utc_slot("2026-12-17T06:00:00Z", True))
        parsed = check.parse_schedule(body_of(entries), DEC, JAN_END)
        self.assertEqual(parsed["slot_times"]["2026-12-17"], ["15:00"])

    def test_slot_times_follow_kst_date(self):
        entries = closed_days(DEC, JAN_END, skip=("2026-12-17",))
        entries.append(utc_slot("2026-12-16T15:00:00Z", True))  # 12-17 00:00 KST
        parsed = check.parse_schedule(body_of(entries), DEC, JAN_END)
        self.assertEqual(parsed["available"], ["2026-12-17"])
        self.assertEqual(parsed["slot_times"]["2026-12-17"], ["00:00"])

    def test_today_cutoff_uses_kst(self):
        now = datetime(2026, 12, 15, 10, 0, 0)  # 오늘 10:00 KST
        entries = closed_days(DEC, JAN_END, skip=("2026-12-15",))
        entries.append(utc_slot("2026-12-15T06:00:00Z", True))  # 15:00 → 아직 남음
        parsed = check.parse_schedule(body_of(entries), DEC, JAN_END,
                                      min_day=date(2026, 12, 15), now=now)
        self.assertEqual(parsed["available"], ["2026-12-15"])
        self.assertEqual(parsed["slot_times"]["2026-12-15"], ["15:00"])

        entries = closed_days(DEC, JAN_END, skip=("2026-12-15",))
        entries.append(utc_slot("2026-12-15T00:00:00Z", True))  # 09:00 → 지난 시간
        parsed = check.parse_schedule(body_of(entries), DEC, JAN_END,
                                      min_day=date(2026, 12, 15), now=now)
        self.assertEqual(parsed["available"], [])
        self.assertEqual(parsed["slot_times"].get("2026-12-15"), None)

    def test_date_times_label_forms(self):
        self.assertEqual(check.date_times_label("2026-12-17", ["15:00"]),
                         "2026-12-17 (목) · 15:00")
        self.assertEqual(check.date_times_label("2026-12-17", ["10:30", "15:00"]),
                         "2026-12-17 (목) · 10:30, 15:00")
        self.assertEqual(check.date_times_label("2026-12-17"), "2026-12-17 (목)")
        self.assertEqual(check.date_times_label("2026-12-17", []), "2026-12-17 (목)")


# ---------------------------------------------------------------------------
# 예약창(플레이스 홈) 상태 판별
# ---------------------------------------------------------------------------
class PageStatusParseTests(unittest.TestCase):
    def test_booking_id_means_open(self):
        self.assertEqual(check.parse_page_status(OPEN_HTML), check.STATUS_OPEN)
        # 이스케이프되지 않은 응답도 같은 판정이어야 한다.
        self.assertEqual(check.parse_page_status(OPEN_HTML_PLAIN), check.STATUS_OPEN)
        self.assertEqual(check.parse_page_status(place_html(1359557)), check.STATUS_OPEN)

    def test_marker_reason_names_booking_id(self):
        _, reason = check.page_status_marker(OPEN_HTML)
        self.assertIn("bookingBusinessId=1359557", reason)

    def test_null_booking_id_means_closed(self):
        # 2026-12-15 23:25 실제 플레이스 홈 응답과 같은 모양(bookingBusinessId=null).
        self.assertEqual(check.parse_page_status(CLOSED_HTML), check.STATUS_CLOSED)
        _, reason = check.page_status_marker(CLOSED_HTML)
        self.assertIn("bookingBusinessId=null", reason)

    def test_missing_booking_field_inside_object_means_closed(self):
        body = place_html("1359557", booking_url=None, extra={"bookingBusinessId": None})
        self.assertEqual(check.parse_page_status(body), check.STATUS_CLOSED)
        no_key = escaped_html({"placeDetail": {"naverBooking": {"businessTypeId": "13"}}})
        self.assertEqual(check.parse_page_status(no_key), check.STATUS_CLOSED)

    def test_booking_url_only_means_open(self):
        body = place_html(None, booking_url="https://m.booking.naver.com/booking/13/bizes/1359557")
        self.assertEqual(check.parse_page_status(body), check.STATUS_OPEN)

    def test_missing_naver_booking_is_unknown(self):
        # 예약 데이터가 아예 없으면 구조 변경·차단일 수 있으므로 닫힘으로 단정하지 않는다.
        self.assertEqual(check.parse_page_status(place_html(include_booking=False)),
                         check.STATUS_UNKNOWN)
        self.assertEqual(check.parse_page_status(BLOCK_HTML), check.STATUS_UNKNOWN)
        self.assertEqual(check.parse_page_status(""), check.STATUS_UNKNOWN)
        self.assertEqual(check.parse_page_status(None), check.STATUS_UNKNOWN)

    def test_empty_booking_id_is_not_open(self):
        body = place_html("", booking_url=None)
        self.assertEqual(check.parse_page_status(body), check.STATUS_CLOSED)

    def test_broken_json_falls_back_to_field_regex(self):
        # 값에 잘못된 JSON이 섞여도 필드 단위로 건어내 판정한다.
        body = ('<script>window.__PRELOADED_STATE__="{\\"naverBooking\\":'
                '{\\"bookingBusinessId\\":\\"1359557\\",\\"broken\\":}}";</script>')
        self.assertEqual(check.parse_page_status(body), check.STATUS_OPEN)

    def test_booking_item_shell_is_not_read_as_open(self):
        # 2026-12-15 오탐 화면: 예약 상품 페이지는 닫혀 있어도 __APOLLO_STATE__를 실어 보낸다.
        # 그 껌데기를 플레이스 홈 판별에 넣으면 '열림'이 아니라 '확인 불가'여야 한다.
        shell = ('<script>window.__APOLLO_STATE__={"Business:1359557":{}}'
                 '<h3>날짜와 시간을 선택해 주세요</h3></script>')
        self.assertEqual(check.parse_page_status(shell), check.STATUS_UNKNOWN)

    def test_parse_naver_booking_reads_escaped_object(self):
        objects = check.parse_naver_booking(OPEN_HTML)
        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["bookingBusinessId"], "1359557")
        self.assertEqual(check.parse_naver_booking(""), [])


class BookingStatusFetchTests(unittest.TestCase):
    def test_place_home_is_read_with_one_short_get(self):
        calls = []
        result = check.fetch_booking_status(opener=status_opener(OPEN_HTML, calls=calls))
        self.assertEqual(result["status"], check.STATUS_OPEN)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(calls[0]["timeout"], check.BOOKING_STATUS_TIMEOUT_S)
        self.assertLessEqual(check.BOOKING_STATUS_TIMEOUT_S, 4.0)
        self.assertEqual(calls[0]["url"], check.PLACE_MOBILE_HOME_URL)
        self.assertEqual(calls[0]["url"], check.BOOKING_STATUS_URL)
        # 모바일 UA + gzip 응답 요청(플레이스 홈 408KB → 89KB, 2026-12-16 실측).
        headers = {key.lower(): value for key, value in calls[0]["headers"].items()}
        self.assertIn("iphone", headers["user-agent"].lower())
        self.assertEqual(headers["accept-encoding"], "gzip")
        self.assertIn("checked_at", result)

    def test_gzip_response_is_decoded(self):
        result = check.fetch_booking_status(opener=status_opener(OPEN_HTML, gzipped=True))
        self.assertEqual(result["status"], check.STATUS_OPEN)
        self.assertIn("bookingBusinessId=1359557", result["reason"])

    def test_closed_html_is_detected(self):
        result = check.fetch_booking_status(opener=status_opener(CLOSED_HTML))
        self.assertEqual(result["status"], check.STATUS_CLOSED)
        self.assertIn("bookingBusinessId=null", result["reason"])

    def test_timeout_is_unknown_and_does_not_raise(self):
        def opener(request, timeout=None):
            raise TimeoutError("timed out")

        result = check.fetch_booking_status(opener=opener)
        self.assertEqual(result["status"], check.STATUS_UNKNOWN)
        self.assertIn("요청 실패", result["reason"])

    def test_url_error_is_unknown(self):
        def opener(request, timeout=None):
            raise urllib.error.URLError("name resolution failed")

        self.assertEqual(check.fetch_booking_status(opener=opener)["status"],
                         check.STATUS_UNKNOWN)

    def test_http_429_is_unknown(self):
        def opener(request, timeout=None):
            raise urllib.error.HTTPError(check.BOOKING_STATUS_URL, 429,
                                         "Too Many Requests", None, None)

        result = check.fetch_booking_status(opener=opener)
        self.assertEqual(result["status"], check.STATUS_UNKNOWN)
        self.assertIn("429", result["reason"])

    def test_error_status_code_is_unknown(self):
        result = check.fetch_booking_status(opener=status_opener(OPEN_HTML, status=403))
        self.assertEqual(result["status"], check.STATUS_UNKNOWN)

    def test_login_redirect_is_unknown(self):
        result = check.fetch_booking_status(
            opener=status_opener(OPEN_HTML, url="https://nid.naver.com/nidlogin.login"))
        self.assertEqual(result["status"], check.STATUS_UNKNOWN)
        self.assertIn("로그인", result["reason"])

    def test_block_page_is_unknown(self):
        self.assertEqual(check.fetch_booking_status(opener=status_opener(BLOCK_HTML))["status"],
                         check.STATUS_UNKNOWN)

    def test_unexpected_error_is_swallowed(self):
        def opener(request, timeout=None):
            raise ValueError("boom")

        self.assertEqual(check.fetch_booking_status(opener=opener)["status"],
                         check.STATUS_UNKNOWN)


# ---------------------------------------------------------------------------
# 알림 문구
# ---------------------------------------------------------------------------
class OpenMessageTests(unittest.TestCase):
    AT = "2026-12-15T23:10:00+09:00"

    def test_links_and_status_for_open(self):
        text = check.build_open_message(["2027-01-14"], self.AT, check.STATUS_OPEN)
        self.assertIn(check.STATUS_LABELS[check.STATUS_OPEN], text)
        self.assertIn("예약창 열림", text)
        self.assertIn("2027-01-14 (목)", text)
        self.assertIn(f"바로 예약: {check.CALENDAR_URL}?startDate=2027-01-14", text)
        self.assertIn(f"기본 상품: {check.CALENDAR_URL}", text)
        self.assertIn(f"모바일 홈: {check.PLACE_MOBILE_HOME_URL}", text)
        self.assertIn(self.AT, text)
        # 상태는 제목 바로 밑줄에 온다(상단 표시).
        lines = text.splitlines()
        self.assertEqual(lines[0],
                         "🔔 대추밭백한의원 예약 가능 날짜가 새로 열렸습니다 (1건) · 2027-01-14 (목)")
        self.assertEqual(lines[1], f"바로 예약: {check.CALENDAR_URL}?startDate=2027-01-14")
        self.assertEqual(lines[2], check.STATUS_LABELS[check.STATUS_OPEN])

    def test_closed_status_wording(self):
        text = check.build_open_message(["2027-01-14"], self.AT, check.STATUS_CLOSED)
        self.assertIn(check.STATUS_LABELS[check.STATUS_CLOSED], text)
        self.assertIn("예약창 닫힘", text)
        self.assertIn("기본 상품", text)

    def test_unknown_status_wording_and_default(self):
        text = check.build_open_message(["2027-01-14"], self.AT, check.STATUS_UNKNOWN)
        self.assertIn("⚪ 예약창 상태 확인 불가", text)
        self.assertIn("⚪ 예약창 상태 확인 불가",
                      check.build_open_message(["2027-01-14"], self.AT))

    def test_most_dates_link_uses_earliest_date(self):
        text = check.build_open_message(["2027-02-03", "2026-12-30", "2027-01-14"], self.AT,
                                        check.STATUS_OPEN)
        self.assertIn("?startDate=2026-12-30", text)
        self.assertIn("(3건)", text)

    def test_more_than_ten_dates_are_summarized(self):
        days = [f"2027-01-{day:02d}" for day in range(1, 13)]
        text = check.build_open_message(days, self.AT, check.STATUS_OPEN)
        self.assertIn("외 2건", text)

    def test_date_line_carries_empty_time_slot(self):
        text = check.build_open_message(["2026-12-17"], self.AT, check.STATUS_OPEN,
                                        {"2026-12-17": ["15:00"]})
        self.assertIn("• 2026-12-17 (목) · 15:00", text)

    def test_multiple_slot_times_are_listed_in_order(self):
        text = check.build_open_message(["2026-12-17"], self.AT, check.STATUS_OPEN,
                                        {"2026-12-17": ["10:30", "15:00"]})
        self.assertIn("• 2026-12-17 (목) · 10:30, 15:00", text)

    def test_each_date_gets_its_own_slot_times(self):
        text = check.build_open_message(["2026-12-17", "2026-12-20"], self.AT,
                                        check.STATUS_OPEN,
                                        {"2026-12-17": ["15:00"],
                                         "2026-12-20": ["09:30", "10:00"]})
        self.assertIn("• 2026-12-17 (목) · 15:00", text)
        self.assertIn("• 2026-12-20 (일) · 09:30, 10:00", text)

    def test_date_line_without_times_stays_plain(self):
        text = check.build_open_message(["2026-12-17"], self.AT, check.STATUS_OPEN)
        date_lines = [line for line in text.splitlines() if line.startswith("• ")]
        self.assertEqual(date_lines, ["• 2026-12-17 (목)"])
        # 시간대 정보가 없는 날짜는 길이 차이로만 표현된다.
        text_none = check.build_open_message(["2026-12-17"], self.AT, check.STATUS_OPEN,
                                             {"2026-12-20": ["15:00"]})
        self.assertIn("• 2026-12-17 (목)\n", text_none)


# ---------------------------------------------------------------------------
# 상태 파일
# ---------------------------------------------------------------------------
class StateTests(StateDirMixin, unittest.TestCase):
    def test_missing_state_starts_empty(self):
        state = check.load_watch_state()
        self.assertEqual(state["available_dates"], [])

    def test_legacy_open_state_is_read_as_empty_dates(self):
        self.write_state({"open": True, "updated_at": "2026-12-14T10:00:00+09:00"})
        state = check.load_watch_state()
        self.assertEqual(state["available_dates"], [])

    def test_broken_state_is_ignored(self):
        with open(check.STATE_PATH, "w", encoding="utf-8") as fp:
            fp.write("{not json")
        self.assertEqual(check.load_watch_state()["available_dates"], [])

    def test_page_status_is_read_back(self):
        self.write_state({"available_dates": ["2026-12-19"], "page_status": "closed"})
        self.assertEqual(check.load_watch_state()["page_status"], check.STATUS_CLOSED)

    def test_legacy_state_has_no_page_status(self):
        self.write_state({"available_dates": ["2026-12-19"]})
        self.assertIsNone(check.load_watch_state()["page_status"])

    def test_unknown_page_status_value_is_dropped(self):
        self.write_state({"available_dates": [], "page_status": "weird"})
        self.assertIsNone(check.load_watch_state()["page_status"])


# ---------------------------------------------------------------------------
# 감시 동작
# ---------------------------------------------------------------------------
class WatchTests(StateDirMixin, unittest.TestCase):
    TODAY = date(2026, 12, 15)
    NOW = datetime(2026, 12, 15, 8, 0, 0)  # 오늘 실제 테스트 시각과 무관하게 고정

    def run_watch(self, body, state, test_notify=False, page_status=None,
                  page_status_result=None):
        sent = []
        self.probes = []
        self.edits = []

        def notify(text):
            sent.append(text)
            return len(sent)  # sendMessage result.message_id 역할

        def edit(message_id, text):
            self.edits.append((message_id, text))
            sent[message_id - 1] = text
            return True

        def probe():
            self.probes.append(1)
            if page_status_result == "raise":
                raise RuntimeError("상태 조회 실패")
            if page_status_result is not None:
                return page_status_result
            return {"status": page_status or check.STATUS_OPEN, "reason": "테스트"}

        code = check.run_watch(
            state,
            test_notify,
            fetch=lambda start, end: body,
            notify=notify,
            edit=edit,
            today=self.TODAY,
            now=self.NOW,
            sleep=lambda seconds: None,
            page_status=probe,
        )
        return code, sent

    def test_new_date_triggers_one_alert_and_saves_state(self):
        body = body_for(check.watch_window(self.TODAY)[0], check.watch_window(self.TODAY)[1],
                        bookable_days=["2027-01-14"])
        code, sent = self.run_watch(body, {"available_dates": []})
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("2027-01-14", sent[0])
        self.assertIn("?startDate=2027-01-14", sent[0])
        self.assertIn(check.PLACE_MOBILE_HOME_URL, sent[0])
        self.assertEqual(self.read_state()["available_dates"], ["2027-01-14"])

    def test_past_only_bookable_days_do_not_alert(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2026-12-05", "2026-12-06", "2026-12-07"])
        code, sent = self.run_watch(body, {"available_dates": []})
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(self.read_state()["available_dates"], [])

    def test_same_dates_do_not_alert_again(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2027-01-14"])
        self.write_state({
            "available_dates": ["2027-01-14"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "page_status": check.STATUS_OPEN,
        })
        code, sent = self.run_watch(body, check.load_watch_state())
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(self.read_state()["available_dates"], ["2027-01-14"])

    def test_closed_to_open_diff_is_detected(self):
        start, end = check.watch_window(self.TODAY)
        self.write_state({
            "available_dates": ["2026-12-20"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        })
        body = body_for(start, end, bookable_days=["2026-12-20", "2026-12-28"])
        code, sent = self.run_watch(body, check.load_watch_state())
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("2026-12-28", sent[0])
        self.assertNotIn("2026-12-20 (", sent[0])
        self.assertEqual(self.read_state()["available_dates"], ["2026-12-20", "2026-12-28"])

    def test_month_rollover_does_not_alert(self):
        # 지난 실행 감시 범위: 2026-12-01 ~ 2026-12-31, 상태는 2026-12-31 기준
        state = {
            "available_dates": [],
            "window_start": "2026-11-01",
            "window_end": "2026-12-31",
            # 빈자리가 없는 동안에는 page_status를 비우므로, 예약창이 계속 열려 있던 경우를 가정한다.
            "page_status": check.STATUS_OPEN,
        }
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2027-01-10"])
        code, sent = self.run_watch(body, state)
        self.assertEqual(sent, [])
        self.assertEqual(self.read_state()["available_dates"], ["2027-01-10"])

    def test_error_preserves_previous_state(self):
        start, end = check.watch_window(self.TODAY)
        self.write_state({
            "available_dates": ["2026-12-20"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        })
        before = self.read_state()

        def boom(start, end):
            raise check.CalendarFetchError("HTTP 429", status=429)

        sent = []
        code = check.run_watch(check.load_watch_state(), False, fetch=boom,
                               notify=sent.append, today=self.TODAY, now=self.NOW,
                               sleep=lambda s: None)
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(self.read_state(), before)

    def test_graphql_error_preserves_previous_state(self):
        start, end = check.watch_window(self.TODAY)
        self.write_state({
            "available_dates": ["2026-12-20"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        })
        before = self.read_state()

        def throttled(start, end):
            raise check.CalendarParseError("요청 제한(429 상당)", detail="BookingAPITooManyRequests")

        sent = []
        code = check.run_watch(check.load_watch_state(), False, fetch=throttled,
                               notify=sent.append, today=self.TODAY, now=self.NOW,
                               sleep=lambda s: None)
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(self.read_state(), before)

    def test_test_notify_sends_and_keeps_state(self):
        start, end = check.watch_window(self.TODAY)
        self.write_state({
            "available_dates": [],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        })
        before = self.read_state()
        body = body_for(start, end)
        code, sent = self.run_watch(body, check.load_watch_state(), test_notify=True)
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("테스트", sent[0])
        self.assertEqual(self.read_state(), before)

    def test_rounds_retry_then_settle_without_alert(self):
        start, end = check.watch_window(self.TODAY)
        calls = []

        def counting_fetch(s, e):
            calls.append(1)
            return body_for(s, e)

        sent = []
        code = check.run_watch({"available_dates": []}, False, fetch=counting_fetch,
                               notify=sent.append, today=self.TODAY, now=self.NOW,
                               sleep=lambda s: None,
                               page_status=lambda: {"status": check.STATUS_OPEN})
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(len(calls), check.HTTP_ROUNDS)
        self.assertEqual(self.read_state()["available_dates"], [])

    # --- 예약창 상태 병기 -------------------------------------------------
    def test_alert_carries_open_status_and_probes_exactly_once(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2027-01-14"])
        code, sent = self.run_watch(body, {"available_dates": []}, page_status=check.STATUS_OPEN)
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.probes), 1)  # 새 날짜 알림 1건당 1회만 조회
        self.assertIn(check.STATUS_LABELS[check.STATUS_OPEN], sent[0])

    def test_alert_carries_closed_status(self):
        # 직전 기록이 open(열림 유지 중)일 때의 선발송 메시지는 확인 결과가 closed면
        # editMessageText로 '🔴 예약창 닫힘'으로 갱신된다.
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2027-01-14"])
        state = {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}
        code, sent = self.run_watch(body, state, page_status=check.STATUS_CLOSED)
        self.assertEqual(code, 0)
        self.assertIn("🔴 예약창 닫힘", sent[0])
        self.assertIn("예약 버튼 없음", sent[0])

    def test_no_alert_means_no_page_probe(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end)  # 새로 열린 날짜 없음
        code, sent = self.run_watch(body, {"available_dates": []})
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(self.probes, [])  # 평소 감시에서는 추가 조회를 하지 않는다

    def test_open_kept_probe_failure_still_sends_alert_as_unknown(self):
        # 직전 기록이 open이면 선발송하고, 확인 실패 시 상태 줄을 '확인 불가'로 편집한다.
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2027-01-14"])
        state = {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}
        code, sent = self.run_watch(body, state, page_status_result="raise")
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("2027-01-14", sent[0])
        self.assertIn(check.STATUS_LABELS[check.STATUS_UNKNOWN], sent[0])
        self.assertEqual(self.read_state()["available_dates"], ["2027-01-14"])

    def test_unknown_probe_status_does_not_leak_into_label(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2027-01-14"])
        state = {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}
        code, sent = self.run_watch(body, state,
                                    page_status_result={"status": "weird"})
        self.assertEqual(len(sent), 1)
        self.assertIn(check.STATUS_LABELS[check.STATUS_UNKNOWN], sent[0])


class WatchSlotTimeTests(StateDirMixin, unittest.TestCase):
    """알림·로그에 빈 시간대가 같이 찍히는지(한 번의 조회로)."""
    TODAY = date(2026, 12, 15)
    NOW = datetime(2026, 12, 15, 8, 0, 0)

    def test_alert_and_logs_carry_slot_times_without_extra_requests(self):
        start, end = check.watch_window(self.TODAY)
        entries = closed_days(start, end, skip=("2027-01-14",))
        entries.append(utc_slot("2027-01-14T06:00:00Z", True))  # 15:00 KST
        fetches = []
        sent = []

        def notify(text):
            sent.append(text)
            return len(sent)

        def edit(message_id, text):
            sent[message_id - 1] = text
            return True

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            check.run_watch(
                {"available_dates": []}, False,
                fetch=lambda s, e: (fetches.append((s, e)), body_of(entries))[1],
                notify=notify, edit=edit, today=self.TODAY, now=self.NOW,
                sleep=lambda seconds: None,
                page_status=lambda: {"status": check.STATUS_OPEN, "reason": "테스트"},
            )
        self.assertEqual(len(fetches), 1)  # 추가 네트워크 요청 없음
        self.assertEqual(len(sent), 1)
        self.assertIn("• 2027-01-14 (목) · 15:00", sent[0])
        self.assertIn("?startDate=2027-01-14", sent[0])
        log = buf.getvalue()
        self.assertIn("[파싱] 예약 가능 날짜: 2027-01-14 (목) · 15:00", log)
        self.assertIn("[알림] 새로 열린 날짜 1건: 2027-01-14 (목) · 15:00", log)
        self.assertEqual(self.read_state()["available_dates"], ["2027-01-14"])


# ---------------------------------------------------------------------------
# API 빈자리 유지 중 '예약창 열림 전환' 알림
# ---------------------------------------------------------------------------
class WatchWindowOpenTests(StateDirMixin, unittest.TestCase):
    """달력 API에 빈자리가 있는 상태에서 바깥 예약창이 닫힘/미기록 → 열림으로 바뀔 때."""

    TODAY = date(2026, 12, 15)
    NOW = datetime(2026, 12, 15, 8, 0, 0)
    DAY = "2026-12-19"

    def body(self, bookable=(DAY,)):
        start, end = check.watch_window(self.TODAY)
        return body_for(start, end, bookable_days=list(bookable))

    def state_with(self, page_status, available=(DAY,)):
        start, end = check.watch_window(self.TODAY)
        payload = {
            "available_dates": list(available),
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        }
        if page_status is not None:
            payload["page_status"] = page_status
        return payload

    def run_watch(self, body, state, statuses, test_notify=False):
        """statuses: 회차별로 돌려줄 예약창 상태 목록(마지막 값은 계속 반복)."""
        sent = []
        probes = []
        self.edits = []
        seq = list(statuses)

        def notify(text):
            sent.append(text)
            return len(sent)

        def edit(message_id, text):
            self.edits.append((message_id, text))
            sent[message_id - 1] = text
            return True

        def probe():
            probes.append(1)
            status = seq.pop(0) if len(seq) > 1 else seq[0]
            return {"status": status, "reason": "테스트"}

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                state, test_notify,
                fetch=lambda s, e: body,
                notify=notify,
                edit=edit,
                today=self.TODAY,
                now=self.NOW,
                sleep=lambda seconds: None,
                page_status=probe,
            )
        return code, sent, probes, buf.getvalue()

    def test_closed_to_open_alerts_once_with_slot_and_link(self):
        code, sent, probes, log = self.run_watch(
            self.body(), self.state_with(check.STATUS_CLOSED), [check.STATUS_OPEN]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("🟢 예약창 열림 전환", sent[0])
        self.assertIn("닫힘 → 🟢 열림", sent[0])
        self.assertIn("• 2026-12-19 (토) · 10:00", sent[0])
        self.assertIn("?startDate=2026-12-19", sent[0])
        self.assertIn(check.PLACE_MOBILE_HOME_URL, sent[0])
        self.assertEqual(len(probes), 1)  # 전환 알림을 보낸 회차에서 끝낸다
        state = self.read_state()
        self.assertEqual(state["page_status"], check.STATUS_OPEN)
        self.assertEqual(state["available_dates"], [self.DAY])
        self.assertIn("[예약창] 상태 open (직전 closed", log)
        self.assertIn("[알림] 예약창 열림 전환 (직전 closed → open)", log)

    def test_missing_record_counts_as_transition(self):
        # 예전 상태 파일(전환 기능 이전)처럼 기록이 없으면, 열림을 보는 순간을 전환으로 본다.
        code, sent, probes, log = self.run_watch(
            self.body(), self.state_with(None), [check.STATUS_OPEN]
        )
        self.assertEqual(len(sent), 1)
        self.assertIn("기록 없음 → 🟢 열림", sent[0])
        self.assertEqual(len(probes), 1)

    def test_unknown_record_counts_as_transition(self):
        code, sent, probes, log = self.run_watch(
            self.body(), self.state_with(check.STATUS_UNKNOWN), [check.STATUS_OPEN]
        )
        self.assertEqual(len(sent), 1)
        self.assertIn("확인 불가 → 🟢 열림", sent[0])

    def test_already_open_does_not_alert_but_keeps_checking(self):
        code, sent, probes, log = self.run_watch(
            self.body(), self.state_with(check.STATUS_OPEN), [check.STATUS_OPEN]
        )
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(len(probes), check.HTTP_ROUNDS)  # 빈자리가 있는 회차마다 1회
        self.assertEqual(self.read_state()["page_status"], check.STATUS_OPEN)

    def test_closed_while_available_is_recorded_without_alert(self):
        code, sent, probes, log = self.run_watch(
            self.body(), self.state_with(None), [check.STATUS_CLOSED]
        )
        self.assertEqual(sent, [])
        self.assertEqual(len(probes), check.HTTP_ROUNDS)
        self.assertEqual(self.read_state()["page_status"], check.STATUS_CLOSED)
        self.assertIn("[예약창] 빈자리 1일 유지 · 전환 없음", log)

    def test_unknown_does_not_erase_closed_record(self):
        # 닫힘 → 확인 불가 → 닫힘: 거짓 전환이 생기지 않아야 한다.
        code, sent, probes, log = self.run_watch(
            self.body(), self.state_with(check.STATUS_CLOSED),
            [check.STATUS_CLOSED, check.STATUS_UNKNOWN, check.STATUS_CLOSED],
        )
        self.assertEqual(sent, [])
        self.assertEqual(len(probes), check.HTTP_ROUNDS)
        self.assertEqual(self.read_state()["page_status"], check.STATUS_CLOSED)

    def test_unknown_then_open_alerts_in_the_later_round(self):
        code, sent, probes, log = self.run_watch(
            self.body(), self.state_with(check.STATUS_CLOSED),
            [check.STATUS_UNKNOWN, check.STATUS_OPEN],
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(probes), 2)  # 1회차 unknown 뒤 2회차 open에서 알림
        self.assertEqual(self.read_state()["page_status"], check.STATUS_OPEN)

    def test_no_available_slot_clears_record_and_skips_probe(self):
        state = self.state_with(check.STATUS_OPEN)
        code, sent, probes, log = self.run_watch(self.body(bookable=()), state,
                                                [check.STATUS_OPEN])
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(probes, [])  # 평상시 회차는 추가 조회 0회
        saved = self.read_state()
        self.assertIsNone(saved["page_status"])
        self.assertEqual(saved["available_dates"], [])

    def test_fresh_alert_stores_status_so_transition_is_not_repeated(self):
        start, end = check.watch_window(self.TODAY)
        code, sent, probes, log = self.run_watch(self.body(), {"available_dates": []},
                                                [check.STATUS_OPEN])
        self.assertEqual(len(sent), 1)
        self.assertIn("새로 열렸습니다", sent[0])  # 첫 알림은 기존 '새 날짜' 알림
        self.assertEqual(self.read_state()["page_status"], check.STATUS_OPEN)

        # 같은 상태로 한 번 더: 새 날짜도 없고 예약창도 계속 열림 → 중복 알림 없음
        code, sent, probes, log = self.run_watch(self.body(), check.load_watch_state(),
                                                [check.STATUS_OPEN])
        self.assertEqual(sent, [])

    def test_test_notify_sends_only_test_message_without_probe(self):
        before = self.state_with(check.STATUS_CLOSED)
        self.write_state(before)
        code, sent, probes, log = self.run_watch(self.body(), check.load_watch_state(),
                                                [check.STATUS_OPEN], test_notify=True)
        self.assertEqual(len(sent), 1)
        self.assertIn("테스트", sent[0])
        self.assertEqual(probes, [])
        self.assertEqual(self.read_state(), before)


class WindowOpenMessageTests(unittest.TestCase):
    AT = "2026-12-16T08:23:00+09:00"

    def test_title_status_switch_slot_and_links(self):
        text = check.build_window_open_message(
            ["2026-12-19"], self.AT,
            {"2026-12-19": ["10:00"]}, check.STATUS_CLOSED,
        )
        self.assertIn("🟢 예약창 열림 전환", text)
        self.assertIn("닫힘 → 🟢 열림", text)
        self.assertIn("• 2026-12-19 (토) · 10:00", text)
        self.assertIn(f"바로 예약: {check.CALENDAR_URL}?startDate=2026-12-19", text)
        self.assertIn(f"기본 상품: {check.CALENDAR_URL}", text)
        self.assertIn(f"모바일 홈: {check.PLACE_MOBILE_HOME_URL}", text)
        self.assertIn("감지 시각: 2026-12-16T08:23:00+09:00", text)

    def test_missing_previous_status_says_no_record(self):
        text = check.build_window_open_message(["2026-12-19"], self.AT)
        self.assertIn("기록 없음 → 🟢 열림", text)
        self.assertIn("빈자리 1일", text)

    def test_more_than_ten_days_are_summarized(self):
        days = [f"2027-01-{day:02d}" for day in range(1, 13)]
        text = check.build_window_open_message(days, self.AT, None, check.STATUS_UNKNOWN)
        self.assertIn("빈자리 12일", text)
        self.assertIn("• 외 2건", text)
        self.assertIn("확인 불가 → 🟢 열림", text)


# ---------------------------------------------------------------------------
# 슬롯 정렬 (SLOT_OFFSET)
# ---------------------------------------------------------------------------
class FakeClock:
    """sleep을 부르면 그만큼 시간이 흐르는 가짜 벽시계."""

    def __init__(self, start: float):
        self.now = start
        self.sleeps = []

    def wall(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class SlotOffsetResolutionTests(unittest.TestCase):
    def test_unset_means_no_alignment(self):
        self.assertEqual(check.resolve_slot_offset(env_value=None, argv=[]), (0, False))
        self.assertEqual(check.resolve_slot_offset(env_value="", argv=[]), (0, False))
        self.assertEqual(check.resolve_slot_offset(env_value="  ", argv=[]), (0, False))

    def test_values_0_7_14_are_kept(self):
        for offset in (0, 7, 14):
            self.assertEqual(check.resolve_slot_offset(env_value=str(offset), argv=[]),
                             (offset, True))

    def test_value_is_normalized_to_cycle(self):
        self.assertEqual(check.resolve_slot_offset(env_value="27", argv=[]), (7, True))
        self.assertEqual(check.resolve_slot_offset(env_value="34", argv=[]), (14, True))

    def test_invalid_value_falls_back_to_zero_but_still_aligns(self):
        self.assertEqual(check.resolve_slot_offset(env_value="abc", argv=[]), (0, True))

    def test_cli_argument_wins_over_env(self):
        self.assertEqual(check.resolve_slot_offset(env_value="0", argv=["--slot-offset", "7"]),
                         (7, True))
        self.assertEqual(check.resolve_slot_offset(env_value="7", argv=["--slot-offset=14"]),
                         (14, True))

    def test_cli_argument_alone_enables_alignment(self):
        self.assertEqual(check.resolve_slot_offset(env_value=None, argv=["--slot-offset", "0"]),
                         (0, True))


class SlotAlignWaitTests(unittest.TestCase):
    def test_waits_until_slot_second(self):
        # 20으로 나눈 나머지가 3.4초일 때 7초 슬롯까지는 3.6초 기다린다.
        now = 1_700_000_000.0  # % 20 == 0
        self.assertAlmostEqual(check.slot_align_wait(now + 3.4, 7), 3.6, places=3)
        self.assertAlmostEqual(check.slot_align_wait(now + 0.0, 7), 7.0, places=3)
        self.assertAlmostEqual(check.slot_align_wait(now + 0.0, 14), 14.0, places=3)

    def test_already_aligned_needs_no_wait(self):
        now = 1_700_000_000.0
        self.assertEqual(check.slot_align_wait(now, 0), 0.0)
        self.assertEqual(check.slot_align_wait(now + 7.0, 7), 0.0)
        # 슬롯을 조금 지난 상태(0.05초)도 이미 정렬된 것으로 본다(20초를 헛되이 기다리지 않음).
        self.assertEqual(check.slot_align_wait(now + 7.05, 7), 0.0)

    def test_wait_never_exceeds_cycle(self):
        now = 1_700_000_000.0
        for step in range(0, 200):
            wait = check.slot_align_wait(now + step * 0.1, 14)
            self.assertGreaterEqual(wait, 0.0)
            self.assertLessEqual(wait, check.SLOT_CYCLE_S)

    def test_align_to_slot_sleeps_and_returns_anchor(self):
        clock = FakeClock(1_700_000_000.0 + 3.4)
        anchor = check.align_to_slot(7, sleep=clock.sleep, wall_clock=clock.wall)
        self.assertEqual(len(clock.sleeps), 1)
        self.assertAlmostEqual(clock.sleeps[0], 3.6, places=3)
        self.assertAlmostEqual(anchor % check.SLOT_CYCLE_S, 7.0, places=3)


class WatchSlotTests(StateDirMixin, unittest.TestCase):
    TODAY = date(2026, 12, 15)
    NOW = datetime(2026, 12, 15, 8, 0, 0)
    EPOCH = 1_700_000_040.0  # % 60 == 0, % 20 == 0 (분·주기 시작점)

    def run_watch(self, body, state, test_notify=False, offset=7, align=True, clock=None):
        clock = clock or FakeClock(self.EPOCH)
        sent = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = check.run_watch(
                state,
                test_notify,
                fetch=lambda start, end: body,
                notify=sent.append,
                today=self.TODAY,
                now=self.NOW,
                sleep=clock.sleep,
                slot_offset=offset,
                align=align,
                wall_clock=clock.wall,
            )
        return code, sent, clock, out.getvalue()

    def body(self, bookable_days=()):
        start, end = check.watch_window(self.TODAY)
        return body_for(start, end, bookable_days=bookable_days)

    def test_slot_runs_are_20_seconds_apart_from_the_aligned_second(self):
        body = self.body()
        code, sent, clock, out = self.run_watch(body, {"available_dates": []}, offset=7)
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        # 정렬 대기 7초 + 회차 간격 20초 × 2
        self.assertEqual(len(clock.sleeps), 3)
        self.assertAlmostEqual(clock.sleeps[0], 7.0, places=3)
        self.assertAlmostEqual(clock.sleeps[1], 20.0, places=3)
        self.assertAlmostEqual(clock.sleeps[2], 20.0, places=3)
        self.assertIn("호출 초 7.00, 27.00, 47.00초", out)

    def test_three_slots_are_interleaved_by_seven_seconds(self):
        body = self.body()
        seconds = {}
        for offset in (0, 7, 14):
            _, _, clock, out = self.run_watch(body, {"available_dates": []}, offset=offset)
            line = [ln for ln in out.splitlines()
                    if ln.startswith("[요약]") and "호출 초" in ln][0]
            seconds[offset] = [float(v) for v in
                               line.split("호출 초 ")[1].rstrip("초").split(", ")]
        self.assertEqual(seconds[0], [0.0, 20.0, 40.0])
        self.assertEqual(seconds[7], [7.0, 27.0, 47.0])
        self.assertEqual(seconds[14], [14.0, 34.0, 54.0])
        # 세 러너의 첫 호출은 0/7/14초, 마지막 호출은 40/47/54초 → 6.7초 간격으로 분산.
        first = sorted(v[0] for v in seconds.values())
        self.assertEqual(first, [0.0, 7.0, 14.0])

    def test_offset_zero_runs_are_still_aligned(self):
        body = self.body()
        clock = FakeClock(self.EPOCH + 3.4)
        _, _, clock, _ = self.run_watch(body, {"available_dates": []}, offset=0, clock=clock)
        self.assertEqual(len(clock.sleeps), 3)
        self.assertAlmostEqual(clock.sleeps[0], 16.6, places=3)  # 0초 슬롯까지 대기

    def test_no_alignment_keeps_plain_20_second_sleeps(self):
        body = self.body()
        code, sent, clock, out = self.run_watch(body, {"available_dates": []},
                                               align=False)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [check.HTTP_ROUND_INTERVAL_S] * 2)
        self.assertNotIn("[정렬]", out)

    def test_test_notify_skips_alignment_wait(self):
        body = self.body()
        code, sent, clock, out = self.run_watch(body, {"available_dates": []},
                                               test_notify=True, offset=14)
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(clock.sleeps, [])
        self.assertIn("슬롯 정렬 대기 없이", out)

    def test_throttle_stops_without_touching_state(self):
        start, end = check.watch_window(self.TODAY)
        self.write_state({
            "available_dates": ["2026-12-20"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        })
        before = self.read_state()
        calls = []

        def throttled(s, e):
            calls.append(1)
            raise check.CalendarParseError("요청 제한(429 상당)",
                                           detail="BookingAPITooManyRequests")

        clock = FakeClock(self.EPOCH)
        sent = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = check.run_watch(check.load_watch_state(), False, fetch=throttled,
                                   notify=sent.append, today=self.TODAY, now=self.NOW,
                                   sleep=clock.sleep, slot_offset=7, align=True,
                                   wall_clock=clock.wall)
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(len(calls), 1)  # 첫 회차에서 즉시 중단
        self.assertIn("[차단/보류]", text)
        self.assertIn("차단/오류 1회", text)
        self.assertEqual(self.read_state(), before)


# ---------------------------------------------------------------------------
# 선발송 → editMessageText 상태 갱신
# ---------------------------------------------------------------------------
class FakeUrlResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class TelegramApiTests(unittest.TestCase):
    ENV = {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "test-chat"}

    def test_extract_message_id_from_send_response(self):
        self.assertEqual(check._extract_message_id({"ok": True, "result": {"message_id": 42}}),
                         42)
        self.assertEqual(check._extract_message_id({"ok": True, "result": {}}), None)
        self.assertIsNone(check._extract_message_id(None))

    def test_send_telegram_returns_message_id(self):
        captured = []

        def fake_urlopen(req, timeout=None):
            captured.append(req)
            return FakeUrlResponse({"ok": True, "result": {"message_id": 777}})

        with mock.patch.dict(os.environ, self.ENV), \
                mock.patch.object(check.urllib.request, "urlopen", fake_urlopen):
            message_id = check.send_telegram("hello")
        self.assertEqual(message_id, 777)
        self.assertIn("/sendMessage", captured[0].full_url)

    def test_edit_telegram_posts_edit_message_text(self):
        captured = []

        def fake_urlopen(req, timeout=None):
            captured.append(req)
            return FakeUrlResponse({"ok": True, "result": {"message_id": 777}})

        with mock.patch.dict(os.environ, self.ENV), \
                mock.patch.object(check.urllib.request, "urlopen", fake_urlopen):
            ok = check.edit_telegram(777, "updated")
        self.assertTrue(ok)
        self.assertIn("/editMessageText", captured[0].full_url)
        body = captured[0].data.decode("utf-8")
        self.assertIn("message_id=777", body)
        self.assertIn("updated", body)

    def test_edit_telegram_http_error_returns_false_without_raising(self):
        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                         io.BytesIO(b'{"ok":false,"description":"bad"}'))

        with mock.patch.dict(os.environ, self.ENV), \
                mock.patch.object(check.urllib.request, "urlopen", fake_urlopen):
            self.assertFalse(check.edit_telegram(777, "updated"))

    def test_edit_telegram_timeout_returns_false_without_raising(self):
        def fake_urlopen(req, timeout=None):
            raise TimeoutError("timed out")

        with mock.patch.dict(os.environ, self.ENV), \
                mock.patch.object(check.urllib.request, "urlopen", fake_urlopen):
            self.assertFalse(check.edit_telegram(777, "updated"))


class PreSendEditTests(StateDirMixin, unittest.TestCase):
    TODAY = date(2026, 12, 15)
    NOW = datetime(2026, 12, 15, 8, 0, 0)

    def fresh_body(self):
        start, end = check.watch_window(self.TODAY)
        entries = closed_days(start, end, skip=("2027-01-14",))
        entries.append(utc_slot("2027-01-14T06:00:00Z", True))  # 15:00 KST
        return body_of(entries)

    def test_send_happens_before_probe_then_edit_replaces_status_line(self):
        events = []
        sent = []
        edits = []

        def notify(text):
            events.append("send")
            sent.append(text)
            return 123

        def probe():
            events.append("probe")
            # 상태 조회 시점에는 1차 메시지가 이미 나가 있고, 임시 표기가 보여야 한다.
            self.assertIn(check.PENDING_LABEL, sent[0])
            self.assertNotIn(check.STATUS_LABELS[check.STATUS_OPEN], sent[0])
            return {"status": check.STATUS_OPEN, "reason": "테스트"}

        def edit(message_id, text):
            events.append("edit")
            edits.append((message_id, text))
            sent[0] = text
            return True

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}, False,
                fetch=lambda s, e: self.fresh_body(), notify=notify, edit=edit,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=probe,
            )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["send", "probe", "edit"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(edits[0][0], 123)
        self.assertNotIn(check.PENDING_LABEL, sent[0])
        lines = sent[0].splitlines()
        self.assertIn("2027-01-14 (목) · 15:00", lines[0])
        self.assertEqual(lines[1], f"바로 예약: {check.CALENDAR_URL}?startDate=2027-01-14")
        self.assertEqual(lines[2], check.STATUS_LABELS[check.STATUS_OPEN])
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], ["2027-01-14"])
        self.assertEqual(saved["page_status"], check.STATUS_OPEN)
        self.assertEqual(saved["available_since"], "2026-12-15T08:00:00+09:00")
        log = buf.getvalue()
        self.assertIn("[알림] 새로 열린 날짜 1건: 2027-01-14 (목) · 15:00", log)

    def test_probe_timeout_edits_to_unknown_and_keeps_alert(self):
        sent = []
        edits = []

        def notify(text):
            sent.append(text)
            return 55

        def probe():
            raise TimeoutError("timed out")

        def edit(message_id, text):
            edits.append((message_id, text))
            sent[0] = text
            return True

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}, False,
                fetch=lambda s, e: self.fresh_body(), notify=notify, edit=edit,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=probe,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(edits), 1)
        self.assertIn(check.STATUS_LABELS[check.STATUS_UNKNOWN], sent[0])
        self.assertNotIn(check.PENDING_LABEL, sent[0])
        self.assertEqual(self.read_state()["page_status"], check.STATUS_UNKNOWN)
        self.assertIn("[예약창] 상태 unknown", buf.getvalue())

    def test_edit_exception_does_not_kill_watch(self):
        sent = []

        def notify(text):
            sent.append(text)
            return 77

        def edit(message_id, text):
            raise RuntimeError("edit failed")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}, False,
                fetch=lambda s, e: self.fresh_body(), notify=notify, edit=edit,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=lambda: {"status": check.STATUS_CLOSED, "reason": "테스트"},
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn(check.PENDING_LABEL, sent[0])  # 1차 메시지는 그대로 남는다
        self.assertIn("상태 줄 갱신 실패", buf.getvalue())
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], ["2027-01-14"])
        self.assertEqual(saved["page_status"], check.STATUS_CLOSED)

    def test_edit_returning_false_is_logged_and_does_not_kill_watch(self):
        sent = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}, False,
                fetch=lambda s, e: self.fresh_body(),
                notify=lambda text: (sent.append(text), 88)[1],
                edit=lambda message_id, text: False,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=lambda: {"status": check.STATUS_OPEN, "reason": "테스트"},
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("상태 줄 갱신 실패", buf.getvalue())
        self.assertEqual(self.read_state()["page_status"], check.STATUS_OPEN)

    def test_missing_message_id_skips_edit_but_still_probes_and_saves(self):
        sent = []
        probes = []
        edits = []

        def probe():
            probes.append(1)
            return {"status": check.STATUS_OPEN, "reason": "테스트"}

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                {"available_dates": ["2026-12-20"], "page_status": check.STATUS_OPEN}, False,
                fetch=lambda s, e: self.fresh_body(), notify=lambda text: (sent.append(text), None)[1],
                edit=lambda message_id, text: edits.append((message_id, text)) or True,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=probe,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(probes), 1)
        self.assertEqual(edits, [])
        self.assertIn("message_id", buf.getvalue())
        self.assertEqual(self.read_state()["page_status"], check.STATUS_OPEN)

    def test_window_open_transition_still_probes_before_sending_and_never_edits(self):
        start, end = check.watch_window(self.TODAY)
        day = "2026-12-19"
        body = body_for(start, end, bookable_days=[day])
        state = {
            "available_dates": [day],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "page_status": check.STATUS_CLOSED,
            "available_since": "2026-12-15T07:00:00+09:00",
        }
        events = []
        sent = []
        edits = []

        def notify(text):
            events.append("send")
            sent.append(text)
            return 200

        def edit(message_id, text):
            events.append("edit")
            edits.append((message_id, text))
            return True

        def probe():
            events.append("probe")
            return {"status": check.STATUS_OPEN, "reason": "테스트"}

        with contextlib.redirect_stdout(io.StringIO()):
            code = check.run_watch(
                state, False, fetch=lambda s, e: body, notify=notify, edit=edit,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=probe,
            )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["probe", "send"])
        self.assertEqual(len(sent), 1)
        self.assertIn("🟢 예약창 열림 전환", sent[0])
        self.assertNotIn(check.PENDING_LABEL, sent[0])
        self.assertEqual(edits, [])
        saved = self.read_state()
        self.assertEqual(saved["page_status"], check.STATUS_OPEN)
        self.assertEqual(saved["available_since"], "2026-12-15T07:00:00+09:00")

    def test_pending_message_layout_puts_core_info_in_top_two_lines(self):
        text = check.build_open_message(
            ["2027-01-14"], "2026-12-15T23:10:00+09:00", check.STATUS_PENDING,
            {"2027-01-14": ["15:00"]},
        )
        lines = text.splitlines()
        self.assertIn("2027-01-14 (목) · 15:00", lines[0])
        self.assertEqual(lines[1], f"바로 예약: {check.CALENDAR_URL}?startDate=2027-01-14")
        self.assertEqual(lines[2], check.PENDING_LABEL)


# ---------------------------------------------------------------------------
# 새 날짜(fresh_dates) 알림 규칙: 직전 page_status 기반
# ---------------------------------------------------------------------------
class FreshAlertStatusRuleTests(StateDirMixin, unittest.TestCase):
    """직전 `page_status`가 open이면 선발송→edit, 아니면 조회 후 open일 때만 발송."""

    TODAY = date(2026, 12, 15)
    NOW = datetime(2026, 12, 15, 8, 0, 0)
    FRESH = "2027-01-14"
    OLD = "2026-12-20"
    DAY = "2026-12-19"

    def body(self, bookable=(FRESH,)):
        start, end = check.watch_window(self.TODAY)
        return body_for(start, end, bookable_days=list(bookable))

    def state(self, page_status, available=()):
        start, end = check.watch_window(self.TODAY)
        payload = {
            "available_dates": list(available),
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
        }
        if page_status is not None:
            payload["page_status"] = page_status
        return payload

    def run_watch(self, body, state, probe_result):
        events = []
        sent = []
        edits = []
        probes = []
        fetches = []

        def notify(text):
            events.append("send")
            sent.append(text)
            return 321

        def probe():
            events.append("probe")
            probes.append(1)
            if probe_result == "raise":
                raise TimeoutError("timed out")
            return {"status": probe_result, "reason": "테스트"}

        def edit(message_id, text):
            events.append("edit")
            edits.append((message_id, text))
            sent[0] = text
            return True

        def fetch(s, e):
            fetches.append(1)
            return body

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                state, False, fetch=fetch, notify=notify, edit=edit,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=probe,
            )
        return code, events, sent, edits, probes, fetches, buf.getvalue()

    # ① 직전 open + 새 날짜 → 즉시 선발송 후 editMessageText
    def test_case1_previous_open_presends_then_edits_status_line(self):
        state = self.state(check.STATUS_OPEN, (self.OLD,))
        code, events, sent, edits, probes, fetches, log = self.run_watch(
            self.body((self.OLD, self.FRESH)), state, check.STATUS_OPEN
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["send", "probe", "edit"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0][0], 321)
        self.assertNotIn(check.PENDING_LABEL, sent[0])
        self.assertIn(check.STATUS_LABELS[check.STATUS_OPEN], sent[0])
        self.assertIn(self.FRESH, sent[0])
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], [self.OLD, self.FRESH])
        self.assertEqual(saved["page_status"], check.STATUS_OPEN)
        self.assertEqual(len(probes), 1)  # 새 날짜 건당 상태 조회 1회
        self.assertEqual(len(fetches), 1)  # 달력 API 1회(추가 요청 없음)

    # ② 직전 closed + 새 날짜 + 현재 closed → 알림 생략 & 상태 저장
    def test_case2_previous_closed_fresh_current_closed_skips_and_saves(self):
        state = self.state(check.STATUS_CLOSED, ())
        code, events, sent, edits, probes, fetches, log = self.run_watch(
            self.body((self.FRESH,)), state, check.STATUS_CLOSED
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["probe"])  # 발신 없음, 먼저 조회만
        self.assertEqual(sent, [])
        self.assertEqual(edits, [])
        self.assertEqual(len(probes), 1)
        self.assertEqual(len(fetches), 1)
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], [self.FRESH])
        self.assertEqual(saved["page_status"], check.STATUS_CLOSED)
        self.assertEqual(saved["available_since"], "2026-12-15T08:00:00+09:00")
        self.assertIn("[알림] 생략", log)
        self.assertIn("closed", log)

        # 저장된 상태로 다음 실행: 빈자리 유지 중 예약창이 open으로 바뀌면 전환 알림.
        code, events, sent, edits, probes, fetches, log = self.run_watch(
            self.body((self.FRESH,)), check.load_watch_state(), check.STATUS_OPEN
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["probe", "send"])
        self.assertEqual(len(sent), 1)
        self.assertIn("🟢 예약창 열림 전환", sent[0])
        self.assertEqual(edits, [])
        self.assertEqual(self.read_state()["page_status"], check.STATUS_OPEN)

    # ③ 직전 closed + 새 날짜 + 현재 unknown → 알림 생략 & 상태 저장
    def test_case3_previous_closed_fresh_current_unknown_skips_and_saves(self):
        state = self.state(check.STATUS_CLOSED, ())
        code, events, sent, edits, probes, fetches, log = self.run_watch(
            self.body((self.FRESH,)), state, check.STATUS_UNKNOWN
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["probe"])
        self.assertEqual(sent, [])
        self.assertEqual(edits, [])
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], [self.FRESH])
        self.assertEqual(saved["page_status"], check.STATUS_UNKNOWN)
        self.assertIn("[알림] 생략", log)
        self.assertIn("unknown", log)

        # 조회 예외도 unknown으로 흡수해 알림을 보내지 않고 상태를 저장한다.
        self.write_state(self.state(check.STATUS_CLOSED, ()))
        code, events, sent, edits, probes, fetches, log = self.run_watch(
            self.body((self.FRESH,)), self.state(check.STATUS_CLOSED, ()), "raise"
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["probe"])
        self.assertEqual(sent, [])
        self.assertEqual(self.read_state()["available_dates"], [self.FRESH])
        self.assertEqual(self.read_state()["page_status"], check.STATUS_UNKNOWN)

    # ④ 직전 closed + 새 날짜 + 현재 open → 조회 후 알림 발송
    def test_case4_previous_closed_fresh_current_open_probes_then_sends(self):
        state = self.state(check.STATUS_CLOSED, ())
        code, events, sent, edits, probes, fetches, log = self.run_watch(
            self.body((self.FRESH,)), state, check.STATUS_OPEN
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["probe", "send"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(edits, [])
        self.assertIn("새로 열렸습니다", sent[0])
        self.assertIn(check.STATUS_LABELS[check.STATUS_OPEN], sent[0])
        self.assertNotIn(check.PENDING_LABEL, sent[0])
        self.assertIn("• 2027-01-14 (목) · 10:00", sent[0])
        self.assertIn(f"?startDate={self.FRESH}", sent[0])
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], [self.FRESH])
        self.assertEqual(saved["page_status"], check.STATUS_OPEN)
        self.assertEqual(len(probes), 1)
        self.assertEqual(len(fetches), 1)

    # ⑤ 빈자리 유지 중 closed → open 전환 → 전환 알림 발송
    def test_case5_existing_slots_closed_to_open_still_alerts(self):
        state = self.state(check.STATUS_CLOSED, (self.DAY,))
        code, events, sent, edits, probes, fetches, log = self.run_watch(
            self.body((self.DAY,)), state, check.STATUS_OPEN
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["probe", "send"])
        self.assertEqual(len(sent), 1)
        self.assertIn("🟢 예약창 열림 전환", sent[0])
        self.assertIn("닫힘 → 🟢 열림", sent[0])
        self.assertIn(f"?startDate={self.DAY}", sent[0])
        self.assertNotIn(check.PENDING_LABEL, sent[0])
        self.assertEqual(edits, [])
        self.assertEqual(len(probes), 1)
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], [self.DAY])
        self.assertEqual(saved["page_status"], check.STATUS_OPEN)


# ---------------------------------------------------------------------------
# HTTP Keep-Alive 연결 재사용 · 끊김 재연결
# ---------------------------------------------------------------------------
class FakeHttpResponse:
    def __init__(self, status=200, body=b"{}", headers=None, will_close=False):
        self.status = status
        self._body = body
        self._headers = headers or [("Content-Type", "application/json; charset=utf-8")]
        self.will_close = will_close

    def getheaders(self):
        return list(self._headers)

    def read(self):
        return self._body


class RaiseOnRequest:
    def __init__(self, exc):
        self.exc = exc


class FakeHttpsConnection:
    def __init__(self, script, host, port, timeout):
        self.script = list(script)
        self.host = host
        self.port = port
        self.timeout = timeout
        self.requests = []
        self.close_calls = 0

    def request(self, method, path, body=None, headers=None):
        if self.script and isinstance(self.script[0], RaiseOnRequest):
            raise self.script.pop(0).exc
        self.requests.append({
            "method": method, "path": path, "body": body, "headers": dict(headers or {}),
        })

    def getresponse(self):
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict):
            return FakeHttpResponse(**item)
        return item

    def close(self):
        self.close_calls += 1


class ScriptedConnectionFactory:
    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.created = []

    def __call__(self, host, port, timeout=None):
        script = self.scripts.pop(0) if self.scripts else []
        conn = FakeHttpsConnection(script, host, port, timeout)
        self.created.append(conn)
        return conn


class KeepAliveSessionTests(unittest.TestCase):
    def make_session(self, factory):
        return check.CalendarHttpSession(
            "m.booking.naver.com", 443, "/graphql?opName=hourlySchedule",
            timeout=5, connection_factory=factory,
        )

    def test_three_requests_reuse_one_connection(self):
        factory = ScriptedConnectionFactory([[
            {"status": 200, "body": b"one"},
            {"status": 200, "body": b"two"},
            {"status": 200, "body": b"three"},
        ]])
        session = self.make_session(factory)
        bodies = [session.post(b"{}", {"Connection": "keep-alive"})[2]
                  for _ in range(3)]
        self.assertEqual(bodies, [b"one", b"two", b"three"])
        self.assertEqual(len(factory.created), 1)
        self.assertEqual(session.connections_created, 1)
        self.assertEqual(session.reuses, 2)
        self.assertEqual(session.requests_sent, 3)
        self.assertEqual(session.reconnects, 0)
        self.assertEqual(len(factory.created[0].requests), 3)
        self.assertIn("새 연결 1회", session.stats_line())
        self.assertIn("재사용 2회", session.stats_line())
        session.close()
        self.assertGreaterEqual(factory.created[0].close_calls, 1)

    def test_remote_disconnected_reconnects_and_retries_once(self):
        factory = ScriptedConnectionFactory([
            [{"status": 200, "body": b"first"},
             http.client.RemoteDisconnected("remote closed")],
            [{"status": 200, "body": b"second"}],
        ])
        session = self.make_session(factory)
        self.assertEqual(session.post(b"{}", {})[2], b"first")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            status, _, body = session.post(b"{}", {})
        self.assertEqual(status, 200)
        self.assertEqual(body, b"second")
        self.assertEqual(len(factory.created), 2)
        self.assertEqual(session.connections_created, 2)
        self.assertEqual(session.reconnects, 1)
        self.assertEqual(session.requests_sent, 2)
        self.assertIn("재시도", buf.getvalue())

    def test_broken_pipe_on_request_reconnects_and_retries(self):
        factory = ScriptedConnectionFactory([
            [{"status": 200, "body": b"first"},
             RaiseOnRequest(BrokenPipeError("broken pipe"))],
            [{"status": 200, "body": b"second"}],
        ])
        session = self.make_session(factory)
        self.assertEqual(session.post(b"{}", {})[2], b"first")
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(session.post(b"{}", {})[2], b"second")
        self.assertEqual(session.connections_created, 2)
        self.assertEqual(session.reconnects, 1)
        self.assertIn("재시도", buf.getvalue())

    def test_two_consecutive_failures_raise_last_error(self):
        factory = ScriptedConnectionFactory([
            [ConnectionResetError("reset")],
            [OSError("down")],
        ])
        session = self.make_session(factory)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                session.post(b"{}", {})
        self.assertEqual(session.connections_created, 2)
        self.assertEqual(session.reconnects, 1)

    def test_connection_close_response_is_dropped_for_next_request(self):
        factory = ScriptedConnectionFactory([
            [{"status": 200, "body": b"a", "will_close": True}],
            [{"status": 200, "body": b"b"}],
        ])
        session = self.make_session(factory)
        self.assertEqual(session.post(b"{}", {})[2], b"a")
        self.assertEqual(session.post(b"{}", {})[2], b"b")
        self.assertEqual(len(factory.created), 2)
        self.assertEqual(session.reuses, 0)

    def test_fetch_calendar_uses_session_and_keep_alive_header(self):
        factory = ScriptedConnectionFactory([[
            {"status": 200, "body": b'{"ok":true}',
             "headers": [("Content-Type", "application/json; charset=utf-8")]},
        ]])
        session = self.make_session(factory)
        result = check.fetch_calendar(DEC, JAN_END, session=session)
        self.assertEqual(result, '{"ok":true}')
        request = factory.created[0].requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/graphql?opName=hourlySchedule")
        self.assertEqual(request["headers"]["Connection"], "keep-alive")
        self.assertIn(b"scheduleParams", request["body"])

    def test_fetch_calendar_maps_http_error_and_network_error(self):
        factory = ScriptedConnectionFactory([[
            {"status": 429, "body": "too many".encode("utf-8"),
             "headers": [("Content-Type", "text/plain; charset=utf-8")]},
        ]])
        session = self.make_session(factory)
        with self.assertRaises(check.CalendarFetchError) as ctx:
            check.fetch_calendar(DEC, JAN_END, session=session)
        self.assertEqual(ctx.exception.status, 429)
        self.assertIn("too many", ctx.exception.detail)

        factory = ScriptedConnectionFactory([
            [ConnectionResetError("reset")], [OSError("down")],
        ])
        session = self.make_session(factory)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(check.CalendarFetchError) as ctx:
                check.fetch_calendar(DEC, JAN_END, session=session)
        self.assertIn("요청 실패", ctx.exception.reason)


# ---------------------------------------------------------------------------
# 취소표 수명(TTL) · 분석용 로그 계측
# ---------------------------------------------------------------------------
class InstrumentationTests(StateDirMixin, unittest.TestCase):
    TODAY = date(2026, 12, 15)  # 화요일
    NOW = datetime(2026, 12, 15, 8, 0, 0)
    EPOCH = 1_700_000_040.0  # % 20 == 0

    def test_ttl_is_logged_when_available_drops_to_zero(self):
        start, end = check.watch_window(self.TODAY)
        self.write_state({
            "available_dates": ["2026-12-19"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "page_status": check.STATUS_OPEN,
            "available_since": "2026-12-15T07:55:00+09:00",
        })
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                check.load_watch_state(), False,
                fetch=lambda s, e: body_for(s, e), notify=lambda text: 1,
                edit=lambda message_id, text: True,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=lambda: {"status": check.STATUS_UNKNOWN, "reason": "테스트"},
            )
        self.assertEqual(code, 0)
        log = buf.getvalue()
        self.assertIn("[수명] 취소표 유지 종료(0건): 5분 0초 (300초) 유지", log)
        self.assertIn("최초 감지 2026-12-15T07:55:00+09:00", log)
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], [])
        self.assertIsNone(saved["available_since"])
        self.assertIsNone(saved["page_status"])

    def test_available_since_is_preserved_while_slots_remain(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2026-12-17"])
        self.write_state({
            "available_dates": ["2026-12-17"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "page_status": check.STATUS_OPEN,
            "available_since": "2026-12-15T07:50:00+09:00",
        })
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            code = check.run_watch(
                check.load_watch_state(), False, fetch=lambda s, e: body,
                notify=lambda text: 1, edit=lambda message_id, text: True,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=lambda: {"status": check.STATUS_OPEN, "reason": "테스트"},
            )
        self.assertEqual(code, 0)
        saved = self.read_state()
        self.assertEqual(saved["available_dates"], ["2026-12-17"])
        self.assertEqual(saved["available_since"], "2026-12-15T07:50:00+09:00")
        self.assertIn("취소표 유지 시작 2026-12-15T07:50:00+09:00", buf.getvalue())

    def test_legacy_state_without_since_starts_record_on_available(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2026-12-17"])
        self.write_state({
            "available_dates": ["2026-12-17"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "page_status": check.STATUS_OPEN,
        })
        with contextlib.redirect_stdout(io.StringIO()):
            check.run_watch(
                check.load_watch_state(), False, fetch=lambda s, e: body,
                notify=lambda text: 1, edit=lambda message_id, text: True,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=lambda: {"status": check.STATUS_OPEN, "reason": "테스트"},
            )
        self.assertEqual(self.read_state()["available_since"],
                         "2026-12-15T08:00:00+09:00")

    def test_instrumentation_line_has_kst_band_dday_slot_offset_and_api_time(self):
        start, end = check.watch_window(self.TODAY)
        body = body_for(start, end, bookable_days=["2026-12-17"])
        self.write_state({
            "available_dates": ["2026-12-17"],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "page_status": check.STATUS_OPEN,
            "available_since": "2026-12-15T07:50:00+09:00",
        })
        clock = FakeClock(self.EPOCH)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                check.load_watch_state(), False, fetch=lambda s, e: body,
                notify=lambda text: 1, edit=lambda message_id, text: True,
                today=self.TODAY, now=self.NOW, sleep=clock.sleep,
                slot_offset=7, align=True, wall_clock=clock.wall,
                page_status=lambda: {"status": check.STATUS_OPEN, "reason": "테스트"},
            )
        self.assertEqual(code, 0)
        log = buf.getvalue()
        self.assertIn("[계측]", log)
        self.assertIn("2026-12-15 08:00:00 KST (화요일 08시대)", log)
        self.assertIn("SLOT_OFFSET=7초", log)
        self.assertIn("page_status=open", log)
        self.assertIn("대상 날짜 2026-12-17(D-2)", log)
        self.assertRegex(log, r"API 응답 \d+\.\d{2}초")
        self.assertIn("[요약] API 응답 시간:", log)

    def test_fresh_alert_records_available_since_and_metrics(self):
        start, end = check.watch_window(self.TODAY)
        entries = closed_days(start, end, skip=("2027-01-14",))
        entries.append(utc_slot("2027-01-14T06:00:00Z", True))
        sent = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = check.run_watch(
                {"available_dates": []}, False, fetch=lambda s, e: body_of(entries),
                notify=lambda text: (sent.append(text), 1)[1],
                edit=lambda message_id, text: sent.__setitem__(0, text) or True,
                today=self.TODAY, now=self.NOW, sleep=lambda seconds: None,
                page_status=lambda: {"status": check.STATUS_OPEN, "reason": "테스트"},
            )
        self.assertEqual(code, 0)
        saved = self.read_state()
        self.assertEqual(saved["available_since"], "2026-12-15T08:00:00+09:00")
        log = buf.getvalue()
        self.assertIn("page_status=open", log)
        self.assertIn("2027-01-14(D-30)", log)

    def test_d_day_and_duration_formatters(self):
        self.assertEqual(check.d_day_label("2026-12-15", self.TODAY), "2026-12-15(D-DAY)")
        self.assertEqual(check.d_day_label("2026-12-17", self.TODAY), "2026-12-17(D-2)")
        self.assertEqual(check.d_day_label("2026-12-14", self.TODAY), "2026-12-14(D+1)")
        self.assertEqual(check.format_duration(45), "45초")
        self.assertEqual(check.format_duration(300), "5분 0초 (300초)")
        self.assertEqual(check.format_duration(3725), "1시간 2분 5초 (3725초)")


if __name__ == "__main__":
    unittest.main()
