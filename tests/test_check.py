"""check.py 단위 테스트.

실행: python -m unittest discover -s tests -v
외부 네트워크는 쓰지 않는다(달력 API 응답은 테스트에서 만든 JSON으로 대체).
"""

import contextlib
import io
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


if __name__ == "__main__":
    unittest.main()
