#!/bin/bash
# End-to-end demo of `replypath capture`: start the servers on the target (detached),
# record a trace while the client runs, stop the servers, then check the trace.
# Usage: demo-capture.sh <after|before|pulse|chain> <out.kev>
set -e
MODE=${1:-before}; OUT=${2:-/tmp/capture.kev}
TGT=${QNX_TARGET:-root@172.31.1.121}; KEY=${QNX_KEY:-/root/.ssh/qnx_ed25519}
SSH="ssh -i $KEY -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR"
APP=${APP:-$(cd "$(dirname "$0")/.." && pwd)}
$SSH $TGT "slay -f lh_audit lh_policy lh_control >/dev/null 2>&1; cd /tmp;
  nohup ./lh_audit 2000 >/dev/null 2>&1 & nohup ./lh_policy >/dev/null 2>&1 &
  sleep 0.2; nohup ./lh_control $MODE >/dev/null 2>&1 & sleep 0.3; true" </dev/null
cd "$APP/tool"
python3 -m replypath capture --target $TGT --identity $KEY --run "/tmp/lh_client 50" -o "$OUT"
$SSH $TGT "slay -f lh_audit lh_policy lh_control >/dev/null 2>&1; true" </dev/null
python3 -m replypath check --contract ../examples/probe.toml "$OUT" || true
