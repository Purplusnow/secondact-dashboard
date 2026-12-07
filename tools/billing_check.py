"""결제창 수정(~/dev/결제수정.md) 배포 확인용 — 날짜별 결제 시도·no_details 실패·결제·크래시.
Monet 템플릿 게임(iap_start / iap_cancel reason / iap_purchase / billing_query_fail) 기준. 봇(국가 없음)·형 테스트폰(SM-G991N) 제외.
로컬 실행: python tools/billing_check.py <키 json> <dataset> <시작일 YYYY-MM-DD>   (BigQuery 수십 MB)
"""
import sys, warnings; warnings.filterwarnings("ignore")
from google.cloud import bigquery
from google.oauth2 import service_account
key, ds, start = sys.argv[1], sys.argv[2], sys.argv[3]
cr = service_account.Credentials.from_service_account_file(key)
bq = bigquery.Client(credentials=cr, project=cr.project_id, location="asia-northeast3")
sql = f"""
WITH e AS (
  SELECT FORMAT_TIMESTAMP('%Y-%m-%d', TIMESTAMP_MICROS(event_timestamp), 'Asia/Seoul') d, event_name n, user_pseudo_id u,
         (SELECT value.string_value FROM UNNEST(event_params) WHERE key='reason') r
  FROM `{ds}.events_*`
  WHERE IFNULL(geo.country,'') != '' AND IFNULL(device.mobile_model_name,'') != 'SM-G991N'
    AND (_TABLE_SUFFIX >= '{start.replace('-','')}' OR _TABLE_SUFFIX LIKE 'intraday_%')
)
SELECT d,
 COUNT(DISTINCT IF(n='iap_start',u,NULL)) try_u,
 COUNT(DISTINCT IF(n='iap_cancel' AND STARTS_WITH(IFNULL(r,''),'no_details'),u,NULL)) nodet_u,
 COUNTIF(n='iap_cancel' AND STARTS_WITH(IFNULL(r,''),'no_details')) nodet_n,
 COUNTIF(n='iap_cancel' AND STARTS_WITH(IFNULL(r,''),'not_connected')) notconn_n,
 COUNTIF(n='iap_cancel' AND (STARTS_WITH(IFNULL(r,''),'launch') OR r='no_activity')) launch_n,
 COUNT(DISTINCT IF(n='billing_query_fail',u,NULL)) bqf_u,
 COUNTIF(n='iap_purchase') buy_n, COUNT(DISTINCT IF(n='iap_purchase',u,NULL)) buy_u,
 COUNTIF(n='billing_query_fail') bqf_n,
 COUNTIF(n='app_exception') exc_n, COUNT(DISTINCT u) dau
FROM e WHERE d >= '{start}' GROUP BY d ORDER BY d
"""
dry = bq.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True))
print("scan MB", round(dry.total_bytes_processed/1e6,1))
if dry.total_bytes_processed > 2e9: sys.exit("too big")
for r in bq.query(sql).result(): print(dict(r))
