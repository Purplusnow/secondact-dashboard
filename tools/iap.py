#!/usr/bin/env python3
"""인앱매출 자동 수집 — BigQuery(GA4 purchase 이벤트) → docs/data/daily.json 의 iap.

지금까지 인앱매출만 손으로 넣고 있었다. Play Console 이 주문 목록 API 를 안 주기 때문인데,
게임이 결제 완료 때 GA4 표준 purchase 이벤트(value · currency)를 쏘고 있어서 그쪽으로 받는다.

★ 금액은 **GA4 가 맞다.** Play Console 주문 목록의 '합계'는 유저가 실제로 낸 돈이라,
Play 포인트로 깎거나 전액 결제하면 그만큼(심지어 0 원으로) 적게 보인다. 할인은 구글이
부담하고 **개발자 정산은 정가 기준**이므로, 우리가 받는 돈은 GA4 가 싣는 ProductDetails
정가 쪽이다(2026-10-22 형 확인). 실측된 모양:
  · 2026-10-20  Play $0.00 ×4  ↔  GA4 $8.81   — 포인트 전액결제. GA4 가 맞다.
  · 2026-10-06  Play VND 12,833 ↔  GA4 21,000  — 포인트 일부결제. GA4 가 맞다.
  · 2026-10-19  Play VND 23,333 ↔  GA4 21,000  — 이건 반대 방향(부가세 포함/제외 차이).
**스크린샷은 금액 정정용이 아니라 '빠진 건이 있나' 확인용으로 쓴다.**

⚠ 그래도 구조적으로 못 맞추는 게 남아 있다:
  · 환불·취소가 반영되지 않는다 — GA4 는 결제 시점만 찍는다. 즉 이 값은 항상 '총액'이다.
  · 라이선스 테스터의 테스트 결제도 섞인다 — 게임이 테스트 결제를 구분해 주지 않는다.
    (0 원 결제가 보인다고 바로 테스터로 단정하지 말 것 — 포인트 전액결제가 더 흔하다.)
손으로 넣은 날은 덮어쓰지 않는다(iap_src=="manual") — 환불처럼 GA4 가 영영 모르는 걸
반영할 때만 쓴다.

value 는 Play 표시가(부가세 포함)라 수동 입력과 같은 모양이다 — app.js 의 세율·수수료
계산이 그대로 적용된다.

인증: 환경변수 GOOGLE_APPLICATION_CREDENTIALS. 데이터셋 위치=asia-northeast3.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

from google.cloud import bigquery

KST = timezone(timedelta(hours=9))
PROJECT = os.environ.get("BQ_PROJECT", "second-act-life")
DATASET = os.environ.get("BQ_DATASET", "analytics_544010325")
LOCATION = os.environ.get("BQ_LOCATION", "asia-northeast3")
TABLE = f"`{PROJECT}.{DATASET}.events_*`"
# 형의 테스트 폰(갤럭시 S21) 결제는 매출에서 뺀다 — iap_apps.py·gamestats.py TEST_MODELS 와 같은 값.
# 2026-12-12 결제 수정 v982 를 이 폰으로 확인한 ₩3,300 이 인생 2막 매출로 잡혀서 넣음.
TEST_MODELS = ("SM-G991N",)
OUT = os.path.join(os.path.dirname(__file__), "..", "docs", "data", "daily.json")
MIN_DAYS = 3    # 늦게 확정되는 날을 다시 훑는 최소 창
MAX_DAYS = 60   # 자동 창의 상한 — 이보다 길게 비었으면 IAP_DAYS 로 직접 지정한다

client = bigquery.Client(project=PROJECT, location=LOCATION)


def pick_suffixes(days: int) -> list[str]:
    """최근 N일에 대해 쓸 테이블 접미사를 고른다.

    같은 날짜가 일별(events_YYYYMMDD)과 스트리밍(events_intraday_YYYYMMDD)에 동시에
    존재할 수 있다 — GA4 는 일별이 확정된 뒤에야 intraday 를 지운다. 둘 다 읽으면
    그날 매출이 두 배가 된다. 날짜마다 하나만 고른다(확정본 우선).
    """
    rows = client.query(f"""
      SELECT DISTINCT _TABLE_SUFFIX AS s FROM {TABLE}
      WHERE _TABLE_SUFFIX >= '{(datetime.now(KST) - timedelta(days=days)).strftime('%Y%m%d')}'
         OR _TABLE_SUFFIX LIKE 'intraday%'
    """).result()
    have = {r["s"] for r in rows}
    want, today = [], datetime.now(KST).date()
    for i in range(days + 1):
        d = (today - timedelta(days=i)).strftime("%Y%m%d")
        if d in have:                       # 확정본이 있으면 그걸 쓴다
            want.append(d)
        elif f"intraday_{d}" in have:       # 없으면 스트리밍본으로 때운다
            want.append(f"intraday_{d}")
    return want


def fetch(suffixes: list[str]) -> dict[str, dict[str, float]]:
    if not suffixes:
        return {}
    lst = ", ".join(f"'{s}'" for s in suffixes)
    # value 가 double/int/float 중 어디에 담겨 올지 SDK·버전에 따라 갈려서 셋 다 본다.
    val = ("COALESCE((SELECT value.double_value FROM UNNEST(event_params) WHERE key='value'),"
           "(SELECT value.float_value FROM UNNEST(event_params) WHERE key='value'),"
           "CAST((SELECT value.int_value FROM UNNEST(event_params) WHERE key='value') AS FLOAT64))")
    # 게임의 `purchase` 가 빠진 결제는 Firebase 자동 `in_app_purchase`(value = micros)로 채운다.
    # 게임은 가격 정보(ProductDetails)가 없으면 `purchase` 대신 purchase_anomaly(no_price)만 남긴다 —
    # 결제 중 앱이 재시작돼 '중단된 결제 복구'로 지급될 때 생긴다(2026-12-02 베트남 starter_leap
    # VND 103,000, 주문 GPA.3375-1534-6268-55560 으로 확인). 같은 날·유저·상품의 `purchase` 가
    # 있으면 자동 이벤트는 버린다(평소엔 둘 다 찍히므로 이중 집계 방지).
    pid = "(SELECT value.string_value FROM UNNEST(event_params) WHERE key='product_id')"
    day = "FORMAT_TIMESTAMP('%Y-%m-%d', TIMESTAMP_MICROS(event_timestamp), 'Asia/Seoul')"
    rows = client.query(f"""
      WITH ev AS (
        SELECT {day} AS d, user_pseudo_id AS u, {pid} AS pid, event_name AS e,
               UPPER((SELECT value.string_value FROM UNNEST(event_params) WHERE key='currency')) AS cur,
               {val} AS v
        FROM {TABLE}
        WHERE _TABLE_SUFFIX IN ({lst}) AND event_name IN ('purchase', 'in_app_purchase')
          AND IFNULL(geo.country, '') != ''
          AND IFNULL(device.mobile_model_name, '') NOT IN ({", ".join(repr(m) for m in TEST_MODELS)})
      ),
      game AS (SELECT DISTINCT d, u, pid FROM ev WHERE e = 'purchase')
      SELECT d, cur, SUM(amt) AS amt, COUNTIF(src = 'auto') AS auto_n
      FROM (
        SELECT d, cur, v AS amt, 'game' AS src FROM ev WHERE e = 'purchase'
        UNION ALL
        SELECT a.d, a.cur, a.v / 1e6, 'auto' FROM ev a
        LEFT JOIN game g ON g.d = a.d AND g.u = a.u AND IFNULL(g.pid, '') = IFNULL(a.pid, '')
        WHERE a.e = 'in_app_purchase' AND g.u IS NULL
      )
      GROUP BY d, cur
      HAVING amt > 0
      ORDER BY d
    """).result()
    out: dict[str, dict[str, float]] = {}
    for r in rows:
        cur = (r["cur"] or "").upper()
        if not cur:
            continue
        amt = float(r["amt"] or 0.0)
        if r["auto_n"]:
            print(f"  {r['d']} {cur}: 게임 purchase 누락분 {r['auto_n']}건을 in_app_purchase 로 채움")
        # 소수 없는 통화(원·엔·동 등)는 정수로 떨어뜨려 수동 입력과 모양을 맞춘다.
        out.setdefault(r["d"], {})[cur] = round(amt, 2) if amt % 1 else int(amt)
    return out


def scan_days(doc: dict) -> int:
    """이번에 훑을 일수.

    ⚠ 예전엔 고정 3일이었다. realtime 이 매시간 돌 땐 그걸로 충분했지만, 수동 전용이 된
    뒤(2026-10-27)로는 실행 간격이 3일을 넘으면 그 사이 매출이 **조용히 영구 누락**됐다
    (10/28~11/04 가 통째로 빠진 걸 11/08 에 발견). 그래서 **마지막으로 훑은 날 이후 전부**를
    본다. IAP_DAYS 를 주면 그 값이 이긴다(백필용).
    """
    env = os.environ.get("IAP_DAYS", "").strip()
    if env:
        return int(env)
    synced = doc.get("synced", {})
    last = synced.get("iap_scanned") or (synced.get("iap") or "")[:10]
    try:
        gap = (datetime.now(KST).date() - datetime.fromisoformat(last).date()).days
    except ValueError:
        print("::warning::마지막 수집일을 못 읽었습니다 — 상한까지 훑습니다")
        return MAX_DAYS
    if gap + 1 > MAX_DAYS:
        print(f"::warning::{gap}일 비었습니다 — {MAX_DAYS}일까지만 훑습니다. 나머지는 IAP_DAYS 로 백필하세요")
    return min(max(gap + 1, MIN_DAYS), MAX_DAYS)


def main() -> None:
    with open(OUT, encoding="utf-8") as f:
        doc = json.load(f)
    by_date = {row["date"]: row for row in doc["daily"]}

    days = scan_days(doc)
    print(f"수집 창: 최근 {days}일")
    sfx = pick_suffixes(days)
    got = fetch(sfx)
    today = datetime.now(KST).date().isoformat()

    changed = []
    # 훑은 날인데 결과가 없으면(테스트 결제를 빼서 0 이 된 날 등) 예전 GA4 값을 지운다.
    # 안 지우면 그 날의 옛 값이 영영 남는다(2026-12-12 테스트 폰 ₩3,300). KST 날짜가 GA4
    # 테이블 날짜와 하루 어긋날 수 있어, 그 날과 전날 테이블을 둘 다 읽은 날만 지운다.
    seen = {s.removeprefix("intraday_") for s in sfx}
    for date, row in by_date.items():
        d = datetime.fromisoformat(date).date()
        full = d.strftime("%Y%m%d") in seen and (d - timedelta(days=1)).strftime("%Y%m%d") in seen
        if full and date not in got and row.get("iap_src") == "ga4" and row.get("iap"):
            row.pop("iap", None)
            row.pop("iap_src", None)
            changed.append(f"{date} 비움")
    for date, iap in sorted(got.items()):
        row = by_date.get(date)
        if row is None:
            row = {"date": date}
            doc["daily"].append(row)
            by_date[date] = row
        if row.get("iap_src") == "manual":
            print(f"  {date} 건너뜀 — 손으로 넣은 날(Play Console 기준이 이긴다)")
            continue
        if row.get("iap") == iap:
            continue
        row["iap"] = iap
        row["iap_src"] = "ga4"
        changed.append(f"{date} {iap}")

    synced = doc.setdefault("synced", {})
    if not changed and synced.get("iap_scanned") == today:
        print("바뀐 날이 없습니다.")
        return

    # 결제가 없어 바뀐 게 없어도 '어디까지 훑었나'는 남긴다 — 다음 실행의 창이 여기서 시작한다.
    synced["iap_scanned"] = today
    if changed:
        doc["daily"].sort(key=lambda r: r["date"])
        doc["updated"] = datetime.now(KST).isoformat(timespec="seconds")
        synced["iap"] = doc["updated"]
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    for c in changed:
        print("  갱신:", c)


if __name__ == "__main__":
    sys.exit(main())
