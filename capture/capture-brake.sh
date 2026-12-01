#!/bin/bash
# Build the brake-by-wire fixture, run each scenario on the QNX 8.0 target under tracelogger,
# and pull the traces into examples/traces/. Needs the QNX SDP env and the target up.
set -e
source /root/qnx/qnx800/qnxsdp-env.sh >/dev/null
APP=${APP:-/mnt/c/Hackathon/qnx/app}
TGT=${RP_TARGET:-root@172.31.1.121}; KEY=${RP_KEY:-/root/.ssh/qnx_ed25519}
SSH="ssh -i $KEY -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR"
SCP="scp -i $KEY -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR"
OUT=$APP/examples/traces; mkdir -p $OUT /root/work/brake
qcc -Vgcc_ntox86_64 -Wall -O2 -o /root/work/brake/brakefix $APP/fixture/brakefix.c
$SCP /root/work/brake/brakefix $TGT:/tmp/brakefix
$SSH $TGT 'cd /tmp && for r in edr_log diag_svc brake_ctl brake_pedal; do ln -sf brakefix $r; done' </dev/null

# name  ctl-mode  threads  edr-args  pedal-count  seconds
scenario() {
  local name=$1 mode=$2 threads=$3 edr=$4 n=$5 secs=$6
  $SSH $TGT "slay -f edr_log diag_svc brake_ctl >/dev/null 2>&1; cd /tmp;
     nohup ./edr_log $edr >/dev/null 2>&1 & nohup ./diag_svc >/dev/null 2>&1 & sleep 0.2;
     nohup ./brake_ctl $mode $threads >/dev/null 2>&1 & sleep 0.3;
     rm -f /tmp/$name.kev; tracelogger -w -s $secs -f /tmp/$name.kev >/dev/null 2>&1 & TL=\$!; sleep 0.3;
     ./brake_pedal $n 1000; wait \$TL; slay -f edr_log diag_svc brake_ctl >/dev/null 2>&1; true" </dev/null
  $SCP $TGT:/tmp/$name.kev $OUT/$name.kev
  echo "captured $name"
}
# Lab runs: the recorder is always fast (30 us per record), no storage stalls.
scenario brake-good        pulse  1 "30 0"        200 2
scenario brake-bad         before 1 "30 0"        200 2
scenario brake-after       after  1 "30 0"        200 2
scenario brake-chain       chain  1 "30 0"        200 2
scenario brake-good-3t     pulse  3 "30 0"        200 2
scenario brake-bad-3t      before 3 "30 0"        200 2
# Field runs: every 50th record the recorder's storage stalls for 20 ms.
scenario field-good        pulse  1 "30 50 20000" 200 3
scenario field-bad         before 1 "30 50 20000" 200 3
ls -l $OUT
