# 대추밭백한의원 네이버 예약 취소표 감시

경주 대추밭백한의원 네이버 예약 달력(이번 달·다음 달)의 **날짜별 예약 가능 여부**를 비로그인으로 조회해서, 새로 예약 가능해진 날짜가 생기면 텔레그램으로 알립니다.

## 어떻게 판정하나

- `m.booking.naver.com/graphql?opName=hourlySchedule` (네이버 예약 달력 GraphQL)을 **로그인 쿠키 없이** 호출해 이번 달 1일 ~ 다음 달 말일의 슬롯을 받습니다.
- 슬롯의 `isBusinessDay`·`isSaleDay`·`isUnitBusinessDay`·`isUnitSaleDay`가 모두 참이고 남은 자리가 최소 예약 수량 이상이면 그 날짜를 '예약 가능'으로 봅니다. (지난 날짜, 오늘 이미 지난 시간대 슬롯은 제외)
- 직전 실행이 `.watch_state/state.json`에 저장한 '예약 가능 날짜 집합'과 비교해 **새로 열린 날짜(`current - previous`)가 있을 때만** 텔레그램 알림을 1회 보냅니다.
- 알림에는 새로 열린 날짜 목록과 가장 빠른 날짜의 직행 링크(`?startDate=YYYY-MM-DD`), 모바일 홈 링크가 들어갑니다.

## 안전장치

- HTTP 401/403/429, HTML 차단 페이지, GraphQL `errors`(예: `BookingAPITooManyRequests`), 필수 필드 누락, 응답이 지나치게 빈약한 경우 → **판정 보류**: 이전 상태를 덮어쓰지 않고 로그만 남깁니다.
- 달이 바뀌어 감시 범위가 넓어지며 새로 보인 날짜는 '새로 열린 날짜'로 보지 않습니다(월말 오탐 방지).
- `TEST_NOTIFY=true` 실행은 테스트 메시지만 보내고 상태 파일을 건드리지 않습니다.

## 실행

GitHub Actions(`.github/workflows/watch.yml`)가 `python check.py`를 실행합니다. 한 번의 실행 안에서 20초 간격으로 최대 3회 조회하고, 새 날짜를 찾으면 그 자리에서 알리고 남은 대기는 건너뜁니다.

## 테스트

```
python -m unittest discover -s tests -v
```
