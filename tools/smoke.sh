#!/usr/bin/env bash
# curl だけで主なパスを 1 回ずつ呼び、応答コードを確かめる。期待と違うものがあれば 1 で終わる。
#
#   tools/smoke.sh                         # http://localhost:8080
#   tools/smoke.sh http://poc-mock-vm:8080
#
# 注意: /admin/reset で run を切り替え（runId は smoke-<日時>）、設定と障害を既定に戻す。試験の最中には使わない。
set -uo pipefail

BASE=${1:-${BASE_URL:-http://localhost:8080}}
BASE=${BASE%/}
RUN_ID="smoke-$(date +%Y%m%d-%H%M%S)"
out=$(mktemp)
trap 'rm -f "$out"' EXIT
failed=0

call() {
  local expect=$1 method=$2 path=$3 body=${4:-}
  local args=(-s -o "$out" -w '%{http_code}' -X "$method" --max-time 10)
  [[ -n $body ]] && args+=(-H 'Content-Type: application/json' --data-binary "$body")
  local code
  code=$(curl "${args[@]}" "$BASE$path") || code="---"
  local mark="ok"
  if [[ $code != "$expect" ]]; then
    mark="NG（期待 $expect）"
    failed=1
  fi
  printf '%-4s %-6s %-48s %s  %s\n' "$code" "$method" "$path" "$mark" "$(head -c 100 "$out" | tr '\n' ' ')"
}

echo "== $BASE（runId $RUN_ID）"
call 200 GET    /health
call 200 POST   /admin/reset "{\"runId\":\"$RUN_ID\",\"keepFaults\":false}"
call 200 POST   /admin/config '{"slowDelayMs":200,"bulkDelayMs":50,"acceptPoison":false}'

call 200 GET    '/orders/v1/orders?limit=2&siteCode=JP-TKY'
call 400 GET    '/orders/v1/orders?limit=0'
call 200 GET    /orders/v1/orders/SO-2026-000001
call 200 GET    /orders/v1/orders/SO-2026-000001/lines
call 404 GET    /orders/v1/orders/SO-2026-999999
call 201 POST   /orders/v1/orders '{"orderNo":"SO-2026-900001","customer":{"code":"C-10001"},"lines":[{"qty":2}]}'

call 200 POST   /slow/orders "{\"runId\":\"$RUN_ID\",\"seq\":1,\"receiptId\":\"smoke-1\",\"orderNo\":\"SO-2026-900001\",\"amount\":12000,\"poison\":false}"
call 400 POST   /slow/orders "{\"runId\":\"$RUN_ID\",\"seq\":2,\"receiptId\":\"smoke-2\",\"poison\":true}"

call 200 POST   /bulk/registrations '{"importId":"smoke-import","rows":[{"regKey":"R-SMK-000001","itemCode":"PRD-10021","siteCode":"JP-TKY","qty":3,"unitPrice":48000},{"regKey":"R-SMK-000002","itemCode":"X-UNKNOWN-0007","siteCode":"JP-NGY","qty":1,"unitPrice":1200}]}'
call 201 POST   /bulk/import-reports '{"importId":"smoke-import","totalRecords":2,"successfulRecords":1,"failedRecords":1}'

call 200 POST   /admin/fault '{"target":"/slow/orders","mode":"error","status":503,"durationSec":30}'
call 200 GET    /admin/fault
call 503 POST   /slow/orders "{\"runId\":\"$RUN_ID\",\"seq\":3,\"receiptId\":\"smoke-3\"}"
call 200 DELETE /admin/fault

call 200 GET    /admin/stats
call 200 GET    '/admin/timeline?bucketSec=60'
call 200 GET    '/admin/events?format=csv'
call 200 GET    /admin/import-reports

if [[ $failed -ne 0 ]]; then
  echo "== 期待と違う応答がありました"
  exit 1
fi
echo "== すべて期待どおり"
