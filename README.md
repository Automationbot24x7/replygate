# Replygate

**Catch forbidden waits before MsgReply.**

On QNX, while a client is blocked in `MsgSend`, everything the server does before `MsgReply` is the client's latency. Move one synchronous `MsgSend` above the reply and nothing visible changes: same processes, same message counts, and lab timing tests usually still pass. The wait shows up in the field, when the service you now depend on stalls.

Replygate checks that from the kernel's own record. It reads QNX 8.0 kernel event traces (`.kev` files from `tracelogger`), follows every request from send to receive to reply, and fails the build when a server waits on something it must not wait on before replying.

![Replygate report: brake_ctl waits on edr_log inside every reply](docs/report.png)

**Demo video (2:43):** https://youtu.be/1KTzlmlnDCk, including a real screen recording of a live ssh session on a QNX 8.0 target.

**New to QNX tracing?** The [codelab](docs/codelab.md) walks you through it on a QEMU target: record a trace, find the hidden wait by hand with `traceprinter`, then turn it into a rule that fails a build.

## What it does

| Command | What you get |
|---|---|
| `replygate check --contract rules.toml candidate.kev [--baseline base.kev] [--html report.html] [--json out.json]` | PASS / FAIL / INCONCLUSIVE per rule, exit code 0 / 1 / 2 (3 = input error), an HTML report and JSON |
| `replygate map trace.kev [--toml starter.toml]` | For every server: requests, hold time, what it waits on inside its replies (followed through chains), two-way waits, and a starter rule file that freezes today's behaviour |
| `replygate capture --target root@host --run "<scenario>" -o x.kev` | Runs `tracelogger -w` on a QNX target over ssh around a scenario and copies the trace back |

A rule looks like this:

```toml
[[rule]]
id = "brake-reply-never-waits-on-recorder"
server = "brake_ctl"
clients = ["brake_pedal"]
must_not_wait_on = ["edr_log", "diag_svc"]   # or: may_wait_on = [...] as an allowlist
min_requests = 50
budget_us = 1000                             # optional, shown for context
```

## Try it in 30 seconds (no QNX needed)

Python 3.11 or newer, no other dependencies. The repository includes real QNX 8.0 traces.

```sh
cd tool
python -m replygate check --contract ../examples/brake.toml ../examples/traces/brake-bad.kev \
    --baseline ../examples/traces/brake-good.kev --html report.html
python -m replygate map ../examples/traces/system-workload.kev
python -m unittest discover -s tests -t .
```

Or install it: `pip install .` from the repository root gives you a `replygate` command.

## The demo: brake-by-wire at real-time priorities

`fixture/brakefix.c` is a small QNX program with four roles (chosen by `argv[0]`), all SCHED_FIFO: `brake_pedal` (priority 50) sends a request every millisecond to `brake_ctl` (40), which computes the brake pressure and records it to `edr_log`, an event data recorder (10). The good build notifies the recorder with a pulse after replying. The bad build sends the record synchronously before replying.

All numbers below come from captures on QNX 8.0 under QEMU (x86_64, 2 CPUs, KVM), 200 requests each. `brake_ctl` sits below its client's priority on purpose: a QNX server inherits the priority of the client it is serving, so it runs at 50 while it handles the pedal.

| Capture | Pedal latency p50 / p99 | Replygate |
|---|---|---|
| Lab, good (recorder always fast) | 25 us / 59 us | PASS, 0 of 200 waited on edr_log |
| Lab, bad | 147 us / 311 us | **FAIL, 200 of 200** |
| Stall injected, good (every 50th record stalls 20 ms) | 24 us / 53 us | PASS |
| Stall injected, bad | 129 us / **22.07 ms** | FAIL |

In the lab both builds stay inside a 1 ms budget, so a budget test passes both. A regression test would say the bad build is slower, but not why, and not that its worst case is now set by the recorder. The kernel event order shows the dependency, and its cause, on every request. ("Stall injected" is fault injection under QEMU, not road data.) The report also shows priority inheritance: inside the pedal's reply, `brake_ctl` ran at priority 50 (its own is 40) and `edr_log` ran at 50 (its own is 10).

Other captured cases: reply first then a synchronous call (PASS, shows as queueing), a two-hop chain `brake_ctl -> diag_svc -> edr_log` (FAIL, chain named), and three-thread servers (good PASS, bad FAIL).

## On stock QNX 8.0

`examples/traces/system-workload.kev` is 4 seconds of ordinary activity (find, ls, sort, ping, slog2info, pidin, dd): 80,855 kernel events, 3,273 complete requests, analysed in about half a second. `replygate map` shows, among others:

- `procnto` waits on `devb-eide` inside 36 of 2,641 replies (loading programs from disk), and `devb-eide` waits on `procnto` inside 51 of 331. That is a two-way wait between processes; QNX's own managers keep it safe with separate thread pools, and `map` flags the shape so you can check the same in your own services.
- `io-usb-otg` waits on `procnto` inside 40 of 76 replies it gives `io-sock`.

## How it works

- **Trace reader** (`tool/replygate/kev.py`): pure Python reader for the `.kev` format (text header, syspage, 16-byte events, combined events, per-CPU buffers). Cross-checked against QNX's `traceprinter`: identical counts for thread states, send, receive and reply events, and process and thread names. No QNX libraries are needed on the host, so CI runs without the SDP or a licence.
- **Request model** (`analyze.py`): a client's `SND_MESSAGE` (rcvid, server pid) is matched to the server thread's `REC_MESSAGE` and to the `REPLY_MESSAGE` back to the client thread; the running thread per CPU comes from thread-state events. Any synchronous send the receiving thread makes before replying is a wait inside the reply, and chains are followed. Time spent queued before the server takes the request is reported separately and is never a violation. Pulses never count as waits. Client priority, inherited server priority and each thread's own priority come from the same events.
- **With the IDE's System Profiler:** System Profiler is where you explore a trace. Replygate complements it with what a pipeline needs: a rule file, an exit code, a diff against a baseline, and a report as a CI artifact, reading the same `.kev` files.

## Build and run on QNX 8.0

- **QNX version:** QNX SDP 8.0 (patch set 8.0.6; the target reports release 8.0.0), free non-commercial licence via QNX Everywhere.
- **Target:** QEMU x86_64 image from `mkqnximage --type=qemu` on an Ubuntu 24.04 host (WSL2 works; see `docs/wsl-qemu.md`).
- **Toolchain:** `qcc -Vgcc_ntox86_64` (GCC 12.2) from the SDP.

```sh
source ~/qnx800/qnxsdp-env.sh
mkdir qemu && cd qemu && mkqnximage --type=qemu --ssh-ident=$HOME/.ssh/id_ed25519.pub --cpu=2 --ram=1G
mkqnximage --run=-h && mkqnximage --getip                 # note the IP
qcc -Vgcc_ntox86_64 -O2 -o brakefix ../fixture/brakefix.c
scp brakefix root@<ip>:/tmp/ && ssh root@<ip> 'cd /tmp && for r in edr_log diag_svc brake_ctl brake_pedal; do ln -sf brakefix $r; done'
ssh root@<ip> 'cd /tmp && (./edr_log 30 0 &) ; (./brake_ctl before &) ; sleep 0.3'
python -m replygate capture --target root@<ip> --run "/tmp/brake_pedal 200" -o bad.kev
python -m replygate check --contract examples/brake.toml bad.kev --html report.html
```

`capture/capture-brake.sh` runs all eight brake scenarios and refreshes `examples/traces/`.

## Limits

- Replies sent by a different thread of the server (hand-off, delayed reply) cannot be attributed safely; they make a rule INCONCLUSIVE unless the rule sets `allow_handoff = true`.
- Waits through a mutex or condition variable whose owner is itself blocked on another server are not followed yet.
- A capture that drops buffers, or misses the start or end of a request, is reported as INCONCLUSIVE or as cut off, never as a PASS.
- Tested with `tracelogger -w` (wide mode) on x86_64; fast mode and aarch64 captures are not yet verified.

## Repository layout

```
tool/replygate/   trace reader, request model, rules, map, capture, report
tool/tests/       tests on the real traces
fixture/          brakefix.c, the QNX demo program
capture/          scripts that build the fixture and record traces on the target
examples/         rule files and real QNX 8.0 traces (.kev)
.github/          CI: tests, baseline check, candidate gate, report artifact
```

## Licence

Apache-2.0. Built with AI coding assistance; every trace and number in this README comes from real QNX 8.0 captures.
