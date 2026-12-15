"""check.py 단위 테스트.

실행: python -m unittest discover -s tests -v
외부 네트워크는 쓰지 않는다(달력 API 응답은 테스트에서 만든 JSON으로 대체).
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta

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


# ---------------------------------------------------------------------------
# 감시 동작
# ---------------------------------------------------------------------------
class WatchTests(StateDirMixin, unittest.TestCase):
    TODAY = date(2026, 12, 15)
    NOW = datetime(2026, 12, 15, 8, 0, 0)  # 오늘 실제 테스트 시각과 무관하게 고정

    def run_watch(self, body, state, test_notify=False):
        sent = []
        code = check.run_watch(
            state,
            test_notify,
            fetch=lambda start, end: body,
            notify=sent.append,
            today=self.TODAY,
            now=self.NOW,
            sleep=lambda seconds: None,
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
                               sleep=lambda s: None)
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertEqual(len(calls), check.HTTP_ROUNDS)
        self.assertEqual(self.read_state()["available_dates"], [])


if __name__ == "__main__":
    unittest.main()
