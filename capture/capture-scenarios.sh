#!/bin/bash
# Build the fixture, run each scenario on the QNX 8.0 QEMU target under tracelogger,
# and pull the .kev traces into app/examples/traces/.
# Needs: QNX SDP 8.0 env, the target up (tools/qnx-up.sh), tools/tgt.sh.
set -e
source /root/qnx/qnx800/qnxsdp-env.sh >/dev/null
APP=/mnt/c/Hackathon/qnx/app
T=/root/qnxlab/tgt.sh
OUT=$APP/examples/traces; mkdir -p $OUT
W=/root/work/fixture; mkdir -p $W
qcc -Vgcc_ntox86_64 -Wall -O2 -o $W/lhfix $APP/fixture/lhfix.c -lc
$T wait
$T put $W/lhfix /tmp/lhfix
$T run 'cd /tmp && for r in lh_audit lh_policy lh_control lh_client; do ln -sf lhfix $r; done'

# name  control-mode  threads  audit_us  requests
scenario() {
  local name=$1 mode=$2 threads=$3 audit=$4 n=$5
  $T run "slay -f lh_audit lh_policy lh_control >/dev/null 2>&1; cd /tmp;
          ./lh_audit $audit & sleep 0.2; ./lh_policy & sleep 0.2; ./lh_control $mode $threads & sleep 0.3;
          tracelogger -w -s 2 -f /tmp/$name.kev >/dev/null 2>&1 & sleep 0.3;
          ./lh_client $n; sleep 2; slay -f lh_audit lh_policy lh_control >/dev/null 2>&1; true"
  $T get /tmp/$name.kev $OUT/$name.kev
  echo "captured $name"
}
scenario baseline        after  1 2000 100
scenario regression      before 1 2000 100
scenario pulse-allowed   pulse  1 2000 100
scenario chain-hidden    chain  1 2000 100
scenario threads-after   after  3 2000 100
scenario threads-before  before 3 2000 100
ls -l $OUT
