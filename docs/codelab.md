# Find a synchronous call hiding on a QNX 8.0 reply path

**A hands-on codelab: QNX 8.0, QEMU, kernel event traces.** About 15 minutes once your QNX target is running (allow 30 more minutes the first time you set up QEMU).

## What you will learn

- Why the time between `MsgReceive` and `MsgReply` in a QNX server belongs to the client, and how one moved line can make a high-priority client wait on a low-priority service.
- How to record a kernel trace with `tracelogger` and read a single request in it with `traceprinter`: send, receive, the nested send, the reply.
- How to see priority inheritance in the trace.
- How to turn the check into a rule that fails a build, with Replygate.

You will work with a small brake-by-wire program: `brake_pedal` (priority 50) asks `brake_ctl` (priority 40) for a brake pressure every millisecond, and `brake_ctl` records each decision to `edr_log`, an event data recorder (priority 10).

## What you need

- QNX SDP 8.0 (the free non-commercial licence from QNX Everywhere), installed on an x86_64 Linux host. Ubuntu 22.04 or 24.04 works, as does Ubuntu 24.04 under WSL2 on Windows 11.
- QEMU with KVM: `sudo apt install qemu-system-x86 qemu-utils bridge-utils net-tools dnsmasq-base`
- Python 3.11 or newer, and this repository: `git clone https://github.com/Automationbot24x7/replygate && cd replygate`

---

## Step 1: Boot a QNX 8.0 target in QEMU

```sh
source ~/qnx800/qnxsdp-env.sh
ssh-keygen -t ed25519 -N "" -f ~/.ssh/qnx_ed25519        # once
sudo bash capture/qemu-net-up.sh                          # bridge br0 + DHCP; needed again after a reboot
mkdir -p ~/qnx-vm && cd ~/qnx-vm
mkqnximage --type=qemu --ssh-ident=$HOME/.ssh/qnx_ed25519.pub --cpu=2 --ram=1G --hostname=qnxlab
mkqnximage --run=-h
mkqnximage --getip                                        # prints the target IP, e.g. 172.31.1.121
export QNX_IP=172.31.1.121                                # use the IP you got
ssh -i ~/.ssh/qnx_ed25519 root@$QNX_IP uname -a
```

**You should see** `QNX qnxlab 8.0.0 ... x86pc x86_64`.

> On WSL2: run `capture/qemu-net-up.sh` instead of QNX's own `net.sh`. It starts dnsmasq for DHCP only, because WSL already uses port 53. See `docs/wsl-qemu.md`.

## Step 2: Build the brake demo

```sh
cd ~/replygate
qcc -Vgcc_ntox86_64 -O2 -o brakefix fixture/brakefix.c
scp -i ~/.ssh/qnx_ed25519 brakefix root@$QNX_IP:/tmp/
ssh -i ~/.ssh/qnx_ed25519 root@$QNX_IP 'cd /tmp && for r in edr_log diag_svc brake_ctl brake_pedal; do ln -sf brakefix $r; done'
```

One binary plays four roles, chosen by the name it is started with. Open `fixture/brakefix.c` and find `ctl_thread()`. The good build (`pulse` mode) answers the pedal first and then tells the recorder with a pulse, which never blocks:

```c
MsgReply(rcvid, EOK, &rep, sizeof rep);
MsgSendPulse(rec_coid, -1, PULSE_RECORD, (int)m.req.seq);
```

## Step 3: Record the good build

```sh
alias tgt='ssh -i ~/.ssh/qnx_ed25519 root@$QNX_IP'
tgt 'cd /tmp; nohup ./edr_log 30 0 >/dev/null 2>&1 & sleep 0.2; nohup ./brake_ctl pulse >/dev/null 2>&1 & sleep 0.3;
     tracelogger -w -s 2 -f /tmp/good.kev >/dev/null 2>&1 & TL=$!; sleep 0.3; ./brake_pedal 200 1000; wait $TL; slay -f edr_log brake_ctl; true' </dev/null
scp -i ~/.ssh/qnx_ed25519 root@$QNX_IP:/tmp/good.kev .
```

`tracelogger -w` records wide events (with their arguments) for 2 seconds while the pedal sends 200 requests. QNX 8.0 ships only the instrumented kernel, so no special build is needed.

**You should see** a line like `requests=200 p50_us=25 p99_us=59` (numbers vary from run to run under QEMU) and a `good.kev` of about 700 KB.

## Step 4: Read one request with traceprinter

```sh
traceprinter -f good.kev | grep -E "SND_MESSAGE|REC_MESSAGE|REPLY_MESSAGE|THREPLY|THRECEIVE" | less
```

Look for this pattern (PIDs and times will differ):

```
COMM   :SND_MESSAGE    rcvid:0x00000001 pid:<brake_ctl>      the pedal sends; the message is for brake_ctl
THREAD :THREPLY        pid:<brake_pedal> tid:1 priority:50   the pedal is now REPLY-blocked: it waits for brake_ctl
COMM   :REC_MESSAGE    rcvid:0x00000001 pid:<brake_ctl>      brake_ctl's thread takes the request
COMM   :REPLY_MESSAGE  tid:1 pid:<brake_pedal>               brake_ctl replies; the pedal can run again
```

Everything `brake_ctl` does between `REC_MESSAGE` and `REPLY_MESSAGE` is the pedal's latency. In the good build there is nothing in between except computing the pressure. The pulse to `edr_log` comes after the reply.

## Step 5: Make the "reliable logging" change

Someone decides the recorder must never miss a record, so they replace the pulse with a synchronous `MsgSend` and, to be safe, do it before answering. That is the `before` mode:

```c
MsgSend(rec_coid, &rec, sizeof rec, &ack, sizeof ack);   /* "make the record reliable" */
MsgReply(rcvid, EOK, &rep, sizeof rep);
```

Record it exactly as in step 3, with `./brake_ctl before` and `/tmp/bad.kev`.

**You should see** something like `p50_us=147 p99_us=311`. Slower on average, but still far inside a 1 ms budget, so a budget test would pass this build, and a regression test would only say "slower". Timing under QEMU is also noisy: in one of our runs the good build's p99 (409 us) was higher than the bad build's (288 us). Timing tells you something changed, not why. The order of kernel events shows exactly what changed.

## Step 6: Find the hidden wait by hand

```sh
traceprinter -f bad.kev | grep -E "SND_MESSAGE|REC_MESSAGE|REPLY_MESSAGE|THREPLY" | less
```

Now one request looks like this (taken from a real capture; rcvids are per server, so both can be 0x1):

```
COMM   :SND_MESSAGE    rcvid:0x1 pid:<brake_ctl>      the pedal sends
THREAD :THREPLY        pid:<brake_pedal> priority:50  the pedal waits
COMM   :REC_MESSAGE    rcvid:0x1 pid:<brake_ctl>      brake_ctl takes it
COMM   :SND_MESSAGE    rcvid:0x1 pid:<edr_log>        brake_ctl sends to the recorder, still holding the pedal
THREAD :THREPLY        pid:<brake_ctl> priority:50    brake_ctl now waits too
THREAD :THRUNNING      pid:<edr_log> priority:50      the recorder runs at priority 50, not its own 10
COMM   :REC_MESSAGE    rcvid:0x1 pid:<edr_log>
COMM   :REPLY_MESSAGE  tid:1 pid:<brake_ctl>          the recorder answers brake_ctl
COMM   :REPLY_MESSAGE  tid:1 pid:<brake_pedal>        only now does the pedal get its answer
```

Two things to notice:

1. A second send happens between `brake_ctl` taking the request and replying to it. The pedal now waits for the recorder, on every request, even when the recorder is fast.
2. **Priority inheritance:** `brake_ctl` runs at 50, the pedal's priority, and so does `edr_log`. The low-priority recorder's work, and any stall in its storage, now runs at the brake's priority.

If the recorder's storage stalls for 20 ms once in a while, the pedal waits 20 ms. In the repository's stall-injection capture (`examples/traces/field-bad.kev`, every 50th record stalls 20 ms) the pedal's p99 is 22 ms. The good build's is 53 µs.

## Step 7: Turn it into a rule

Reading traces by hand does not scale. Write the rule down once (`examples/brake.toml`):

```toml
[[rule]]
id = "brake-reply-never-waits-on-recorder"
server = "brake_ctl"
clients = ["brake_pedal"]
must_not_wait_on = ["edr_log", "diag_svc"]
min_requests = 50
budget_us = 1000
```

and check both traces:

```sh
cd tool
python -m replygate check --contract ../examples/brake.toml ../good.kev                  # PASS, exit 0
python -m replygate check --contract ../examples/brake.toml ../bad.kev --baseline ../good.kev --html report.html   # FAIL, exit 1
```

**You should see** `FAIL ... 200/200 requests to brake_ctl waited on edr_log before the reply (baseline 0/200)`. Open `report.html`: the drawing lines up one request from each build on the moment `brake_ctl` replies, the red band is the wait inside the reply, and the lanes show `brake_ctl · ctl-0 prio 50 (own 40)` and `edr_log · edr_writer prio 50 (own 10)`. Click any line to see the kernel events you just read by hand.

## Step 8: Fix it yourself

Pick one of the two safe shapes and record again:

- reply first, then record with a pulse: `./brake_ctl pulse` (the original code), or
- reply first, then send: `./brake_ctl after`.

Both PASS. The report for `after` shows something worth knowing: the pedal no longer waits inside the reply, but a later request can wait in `brake_ctl`'s queue while it talks to the recorder (amber "queued" time). Replygate reports that separately; whether it matters is a design choice for your system. The pulse is the clean fix.

## Step 9: Map a real system

```sh
python -m replygate capture --target root@$QNX_IP --identity ~/.ssh/qnx_ed25519 --seconds 4 \
    --run "find /usr/lib -name '*.so*' >/dev/null; ls -lR /usr/bin >/dev/null; pidin >/dev/null" -o system.kev
python -m replygate map system.kev --toml starter.toml
```

`map` lists every server, how long it holds requests, and what it waits on inside its replies, including chains and two-way waits. On a stock QNX 8.0 image you will typically see `procnto` waiting on the disk driver while it loads programs, and the disk driver waiting on `procnto`. `starter.toml` freezes today's behaviour as allowlists (`may_wait_on`), so any new wait inside a reply fails your next build. Put the check in CI: it is plain Python and needs no QNX licence there (see `.github/workflows/replygate.yml`).

## Recap

- In QNX, a client blocked in `MsgSend` pays for everything the server does before `MsgReply`, at the client's priority.
- `tracelogger -w` plus `traceprinter` show it directly: look for a send between `REC_MESSAGE` and the `REPLY_MESSAGE` to the client.
- Timing tests can pass a build that has the dependency; the event order proves it on every request.
- A rule file plus `replygate check` makes it a merge gate; `replygate map` finds the waits you did not know about.

## Further reading

- QNX 8.0 `tracelogger` and `traceprinter` (Utilities Reference) and the System Analysis Toolkit User's Guide.
- QNX 8.0 Programmer's Guide: message passing (`MsgSend`, `MsgReceive`, `MsgReply`, `MsgSendPulse`) and priority inheritance.
- `mkqnximage` (Utilities Reference) for building QEMU images.
