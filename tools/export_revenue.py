#!/usr/bin/env python3
"""매출 원장 CSV 내보내기 — 구글애즈(마케팅) 세션용. 2026-12-21 만듦.

  # ① 인앱 주문(로컬 — Play 재무 버킷을 읽는 서비스계정 키가 필요)
  PLAY_SA_FILE=~/dev/keystore/crowncoin-bq.json python3 tools/export_revenue.py iap --out DIR
  # ② 광고 수익(AdMob — ADMOB_* 시크릿이 있는 Actions 에서: export-revenue.yml)
  python3 tools/export_revenue.py ads --out DIR
  # ③ 일별 요약(①②의 CSV 로 만든다)
  python3 tools/export_revenue.py summary --out DIR

기간: --start(기본 2026-10-01) ~ --end(기본 어제, KST).

인앱 금액의 출처(source 열):
  · earnings — Play 정산 리포트(earnings_YYYYMM). 마감된 달만 있다. 수수료·원천세·KRW 입금액이 **실제 값**.
  · sales_est — 판매 리포트(salesreport_YYYYMM)만 있는 달(이번 달). 수수료는 Item Price × 15%(실제 요율),
    KRW 는 ECB 환율(frankfurter, 주문일 또는 직전 영업일 — 대시보드와 같은 규칙)로 추정.
  gross = Charged Amount(소비자 결제액, 세금 포함) · tax = Taxes Collected(구글이 걷어 내는 부가세)
  net = Item Price(세전 정가) − 수수료 − 원천세. Play 포인트 할인은 구글 부담이라 net 은 정가 기준이다.
  환불·지불거절 주문은 status=환불, 금액은 원래 결제값 그대로 두고 refund_time 을 붙인다 → 합계 낼 때 빼야 한다
  (요약 파일은 이미 뺐다).
  판매 리포트에는 라이선스 테스터 결제·위조 결제가 없다(GA4 와 다른 점).

광고 수익: AdMob 네트워크 리포트(DATE × APP × COUNTRY × FORMAT), USD(AdMob 보고 통화).
  KRW 는 같은 ECB 환율. 미디에이션은 안 쓰므로 ad_network 는 전부 AdMob.

개인정보: 판매 리포트의 우편번호·도시·기기 모델은 내보내지 않는다.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import pathlib
import sys
import urllib.parse
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent.parent
KST = timezone(timedelta(hours=9))
BUCKET = os.environ.get("PLAY_BUCKET") or "pubsite_prod_rev_03108510458152707549"
FEE = 0.15
APPS = json.loads((ROOT / "docs/data/apps.json").read_text(encoding="utf-8"))["apps"]
CFG = json.loads((ROOT / "docs/data/config.json").read_text(encoding="utf-8"))
BY_PKG = {a["package"]: a for a in APPS}
FORMAT_KO = {"REWARDED": "보상형", "INTERSTITIAL": "전면", "BANNER": "배너", "APP_OPEN": "앱 오프닝",
             "REWARDED_INTERSTITIAL": "보상형 전면", "NATIVE": "네이티브"}


def num(s: str) -> float:
    return float((s or "0").replace(",", "")) if (s or "").strip() else 0.0


# ── 환율: frankfurter(ECB) KRW 기준, 그날 없으면 직전 영업일, 다루지 않는 통화는 config 고정환율 ──
class FX:
    def __init__(self, start: date, end: date, curs: set[str]):
        self.by: dict[str, dict[str, float]] = {}
        want = sorted(c for c in curs if c and c != "KRW")
        if want:
            u = (f"https://api.frankfurter.dev/v1/{(start - timedelta(days=7)).isoformat()}..{end.isoformat()}"
                 "?base=KRW")   # symbols 를 주면 ECB 가 안 다루는 통화 하나로 요청 전체가 실패한다
            try:
                with urllib.request.urlopen(u, timeout=30) as r:
                    rates = json.loads(r.read())["rates"]
                for d, row in rates.items():
                    self.by[d] = {c: 1 / v for c, v in row.items() if v and c in want}
            except Exception as e:  # API 가 죽으면 고정환율로
                print(f"환율 API 실패 — 고정환율 사용: {e}", file=sys.stderr)
        self.dates = sorted(self.by)

    def get(self, cur: str, d: str) -> tuple[float, str, str]:
        """(1단위 = N원, 기준일, 출처)"""
        if cur == "KRW":
            return 1.0, d, "KRW"
        ref = None
        for x in self.dates:
            if x > d:
                break
            ref = x
        if ref and cur in self.by[ref]:
            return self.by[ref][cur], ref, "ECB(frankfurter)"
        fb = CFG.get("fx_fallback", {}).get(cur)
        return (float(fb) if fb else 0.0), "", "고정환율(config.json)"


# ── 인앱 주문 ───────────────────────────────────────────
def gcs():
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    cred = service_account.Credentials.from_service_account_file(
        os.path.expanduser(os.environ["PLAY_SA_FILE"]),
        scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
    return AuthorizedSession(cred)


def list_objs(s, prefix: str) -> list[str]:
    r = s.get(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o", params={"prefix": prefix})
    r.raise_for_status()
    return [i["name"] for i in r.json().get("items", [])]


def read_zip(s, name: str) -> list[dict]:
    r = s.get(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/" + urllib.parse.quote(name, safe=""),
              params={"alt": "media"})
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    rows = []
    for f in z.namelist():
        rows += list(csv.DictReader(io.StringIO(z.read(f).decode("utf-8-sig"))))
    return rows


def months(start: date, end: date) -> list[str]:
    out, y, m = [], start.year, start.month
    s = start - timedelta(days=1)            # 9/30 PST 주문이 10/1 KST 가 된다
    y, m = s.year, s.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y}{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def export_iap(start: date, end: date, out: pathlib.Path) -> None:
    s = gcs()
    ms = months(start, end)
    sales: list[dict] = []
    for m in ms:
        if f"sales/salesreport_{m}.zip" in list_objs(s, f"sales/salesreport_{m}"):
            sales += read_zip(s, f"sales/salesreport_{m}.zip")
    earn: list[dict] = []
    for name in list_objs(s, "earnings/"):
        if any(f"earnings_{m}_" in name for m in ms):
            earn += read_zip(s, name)

    # 정산 리포트: 주문별로 합친다
    E: dict[str, dict] = {}
    for r in earn:
        o = r["Description"]
        e = E.setdefault(o, {"krw": 0.0, "fee_buyer": 0.0, "wht_buyer": 0.0, "rate": "", "refund_time": "",
                             "charge_krw": 0.0, "fee_krw": 0.0, "wht_krw": 0.0})
        t = r["Transaction Type"]
        amt_b, amt_k = num(r["Amount (Buyer Currency)"]), num(r["Amount (Merchant Currency)"])
        if t == "Charge":
            e["charge_krw"] += amt_k
            e["rate"] = r["Currency Conversion Rate"]
            e["date"] = r["Transaction Date"]
        elif t == "Google fee":
            e["fee_buyer"] += -amt_b
            e["fee_krw"] += -amt_k
        elif t == "Tax":
            e["wht_buyer"] += -amt_b
            e["wht_krw"] += -amt_k
        elif t == "Charge refund":
            pt = datetime.strptime(f"{r['Transaction Date']} {r['Transaction Time'].rsplit(' ', 1)[0]}",
                                   "%b %d, %Y %I:%M:%S %p").replace(tzinfo=ZoneInfo("America/Los_Angeles"))
            e["refund_time"] = pt.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")

    # 판매 리포트: 한 주문이 Charged 줄 + Refund 줄로 나온다
    orders: dict[str, dict] = {}
    for r in sales:
        o = r["Order Number"]
        ts = datetime.fromtimestamp(int(r["Order Charged Timestamp"]), KST)
        if r["Financial Status"].lower() in ("charged",):
            prev = orders.get(o, {})
            orders[o] = {"row": r, "ts": ts, "refund": prev.get("refund", ""), "refund_ts": prev.get("refund_ts")}
        else:  # Refund / Chargeback 류
            v = orders.setdefault(o, {"row": None, "ts": ts})
            v["refund"], v["refund_ts"] = r["Financial Status"], ts
    fx = FX(start, end, {v["row"]["Currency of Sale"] for v in orders.values() if v["row"]})

    cols = ["game", "game_name", "platform", "package", "order_id", "order_time", "country", "sku",
            "product_type", "currency", "gross_amount", "tax", "item_price", "store_fee", "withholding_tax",
            "net_amount", "fx_rate_krw", "fx_date", "fx_source", "net_amount_krw", "status", "refund_time",
            "source"]
    rows = []
    for o, v in orders.items():
        r = v["row"]
        if not r:
            continue
        d = v["ts"].date()
        if not (start <= d <= end):
            continue
        a = BY_PKG.get(r["Package ID"], {})
        cur = r["Currency of Sale"]
        price, tax, gross = num(r["Item Price"]), num(r["Taxes Collected"]), num(r["Charged Amount"])
        e = E.get(o)
        if e and e.get("charge_krw"):
            fee, wht = e["fee_buyer"], e["wht_buyer"]
            net_krw = e["charge_krw"] - e["fee_krw"] - e["wht_krw"]
            rate = float(e["rate"]) if e["rate"] else 1.0     # 정산 리포트 값이 이미 '1단위 = N원'
            fx_date = datetime.strptime(e["date"], "%b %d, %Y").date().isoformat() if e.get("date") else ""
            fx_src, src = "Play 정산(earnings) 실제 환율(거래일 미국 태평양시)", "earnings"
        else:
            fee, wht = round(price * FEE, 4), 0.0
            rate, fx_date, fx_src = fx.get(cur, d.isoformat())
            net_krw = (price - fee) * rate
            src = "sales_est"
        refunded = bool(v.get("refund")) or bool(e and e.get("refund_time"))
        rows.append({
            "game": a.get("key", r["Package ID"]), "game_name": a.get("name", r["Product Title"]),
            "platform": "AOS", "package": r["Package ID"], "order_id": o,
            "order_time": v["ts"].strftime("%Y-%m-%d %H:%M:%S"), "country": r["Country of Buyer"],
            "sku": r["SKU ID"], "product_type": r["Product Type"], "currency": cur,
            "gross_amount": round(gross, 2), "tax": round(tax, 2), "item_price": round(price, 2),
            "store_fee": round(fee, 2), "withholding_tax": round(wht, 2), "net_amount": round(price - fee - wht, 2),
            "fx_rate_krw": round(rate, 4), "fx_date": fx_date, "fx_source": fx_src, "net_amount_krw": round(net_krw),
            "status": "환불" if refunded else "정상",
            "refund_time": ((e or {}).get("refund_time") or (v["refund_ts"].strftime("%Y-%m-%d %H:%M:%S")
                                                              if v.get("refund_ts") else "")) if refunded else "",
            "source": src})
    rows.sort(key=lambda x: x["order_time"])
    write(out / "revenue_iap_orders.csv", cols, rows)


# ── 광고 수익 ───────────────────────────────────────────
def export_ads(start: date, end: date, out: pathlib.Path) -> None:
    sys.path.insert(0, str(ROOT / "tools"))
    from sync import ADMOB_API, admob_token, post
    pub = os.environ["ADMOB_PUBLISHER_ID"]
    spec = {"reportSpec": {
        "dateRange": {"startDate": {"year": start.year, "month": start.month, "day": start.day},
                      "endDate": {"year": end.year, "month": end.month, "day": end.day}},
        "dimensions": ["DATE", "APP", "COUNTRY", "FORMAT"],
        "metrics": ["ESTIMATED_EARNINGS", "IMPRESSIONS"],
        "localizationSettings": {"currencyCode": "USD"}}}   # 날짜는 계정 시간대(대시보드 daily.json 과 같은 기준)
    try:
        res = post(f"{ADMOB_API}/accounts/{pub}/networkReport:generate", json.dumps(spec).encode(),
                   {"Authorization": "Bearer " + admob_token(), "Content-Type": "application/json"})
    except urllib.error.HTTPError as e:
        print(e.read().decode()[:1000], file=sys.stderr)
        raise
    by_label = {lab: a for a in APPS for lab in (a.get("admob") or [])}
    fx = FX(start, end, {"USD"})
    cols = ["date", "game", "game_name", "admob_app", "platform", "country", "ad_network", "ad_format",
            "ad_format_ko", "impressions", "revenue", "currency", "fx_rate_krw", "fx_date", "fx_source",
            "revenue_krw"]
    rows = []
    for entry in res if isinstance(res, list) else [res]:
        r = entry.get("row")
        if not r:
            continue
        dv, mv = r["dimensionValues"], r["metricValues"]
        raw = dv["DATE"]["value"]
        d = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        app = dv.get("APP", {})
        lab = app.get("displayLabel") or app.get("value") or ""
        a = by_label.get(lab, {})
        usd = int(mv["ESTIMATED_EARNINGS"].get("microsValue", 0)) / 1e6
        imp = int(mv.get("IMPRESSIONS", {}).get("integerValue", 0))
        if not usd and not imp:
            continue
        rate, fx_date, fx_src = fx.get("USD", d)
        fmt = dv.get("FORMAT", {}).get("value", "")
        rows.append({"date": d, "game": a.get("key", ""), "game_name": a.get("name", lab), "admob_app": lab,
                     "platform": "AOS", "country": dv.get("COUNTRY", {}).get("value", ""),
                     "ad_network": "AdMob", "ad_format": fmt, "ad_format_ko": FORMAT_KO.get(fmt.upper(), fmt),
                     "impressions": imp, "revenue": round(usd, 6), "currency": "USD",
                     "fx_rate_krw": round(rate, 4), "fx_date": fx_date, "fx_source": fx_src,
                     "revenue_krw": round(usd * rate, 1)})
    rows.sort(key=lambda x: (x["date"], x["game"], x["country"], x["ad_format"]))
    write(out / "revenue_ads_daily.csv", cols, rows)


# ── 일별 요약 ───────────────────────────────────────────
def export_summary(out: pathlib.Path) -> None:
    agg: dict[tuple, dict] = {}
    name = {}
    for r in csv.DictReader(open(out / "revenue_iap_orders.csv", encoding="utf-8")):
        if r["status"] != "정상":
            continue
        k = (r["order_time"][:10], r["game"])
        name[r["game"]] = r["game_name"]
        agg.setdefault(k, {"iap": 0.0, "ads": 0.0})["iap"] += float(r["net_amount_krw"])
    for r in csv.DictReader(open(out / "revenue_ads_daily.csv", encoding="utf-8")):
        k = (r["date"], r["game"] or r["admob_app"])
        name.setdefault(k[1], r["game_name"])
        agg.setdefault(k, {"iap": 0.0, "ads": 0.0})["ads"] += float(r["revenue_krw"])
    cols = ["date", "game", "game_name", "iap_net_krw", "ads_krw", "total_net_krw"]
    rows = [{"date": d, "game": g, "game_name": name.get(g, g), "iap_net_krw": round(v["iap"]),
             "ads_krw": round(v["ads"]), "total_net_krw": round(v["iap"] + v["ads"])}
            for (d, g), v in sorted(agg.items())]
    write(out / "revenue_daily_summary.csv", cols, rows)


def write(path: pathlib.Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    print(f"{path.name}: {len(rows)}행")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("what", choices=["iap", "ads", "summary"])
    p.add_argument("--out", required=True)
    p.add_argument("--start", default="2026-10-01")
    p.add_argument("--end", default=(datetime.now(KST).date() - timedelta(days=1)).isoformat())
    a = p.parse_args()
    out = pathlib.Path(os.path.expanduser(a.out))
    start, end = date.fromisoformat(a.start), date.fromisoformat(a.end)
    {"iap": lambda: export_iap(start, end, out), "ads": lambda: export_ads(start, end, out),
     "summary": lambda: export_summary(out)}[a.what]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
