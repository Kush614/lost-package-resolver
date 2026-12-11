#!/usr/bin/env bash
# The demo, as curl commands. Terminal A runs the worker: scripts/worker.sh
# Terminal B runs this script step by step:  scripts/demo.sh <step>
set -euo pipefail
API=${API:-http://localhost:8001}
CASE=${CASE:-case-1042}
ORDER=${ORDER:-order-77}
j() { python3 -m json.tool; }

case "${1:-help}" in
  start)   # Customer says order 77 never arrived. Both kills armed.
    curl -s -X POST "$API/cases/run" -H 'content-type: application/json' \
      -d "{\"id\":\"$CASE\",\"order_id\":\"$ORDER\",\"scan_wait_seconds\":${SCAN_WAIT:-45},\"kill_after_seconds\":${KILL1:-8},\"kill_during_refund_seconds\":${KILL2:-3}}" | j ;;
  start-nokill)
    curl -s -X POST "$API/cases/run" -H 'content-type: application/json' \
      -d "{\"id\":\"$CASE\",\"order_id\":\"$ORDER\",\"scan_wait_seconds\":${SCAN_WAIT:-45}}" | j ;;
  attach)  # Re-send the same ID: attaches, never starts a second run
    curl -s -X POST "$API/cases/run" -H 'content-type: application/json' \
      -d "{\"id\":\"$CASE\",\"order_id\":\"$ORDER\"}" | j ;;
  scan)    # Carrier finds the package (external event)
    curl -s -X POST "$API/cases/$CASE/scan" -H 'content-type: application/json' \
      -d '{"status":"delivered","location":"front porch"}' | j ;;
  status)  curl -s "$API/cases/$CASE" | j ;;
  proof)   # Exactly-once evidence: refund nodes, provider refunds, notifications, step attempts
    curl -s "$API/cases/$CASE/proof" | j ;;
  kill)    curl -s -X POST "$API/crash/kill" || true ;;
  *) echo "usage: scripts/demo.sh start|start-nokill|attach|scan|status|proof|kill  (env: CASE ORDER SCAN_WAIT KILL1 KILL2)" ;;
esac
