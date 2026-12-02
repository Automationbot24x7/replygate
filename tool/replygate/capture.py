"""Record a kernel trace on a QNX 8.0 target over ssh and copy it back.

    replygate capture --target root@172.31.1.121 --run "/tmp/brake_pedal 200" -o candidate.kev

On the target this runs:  tracelogger -w -s SECONDS -f REMOTE &   (wide mode: event arguments)
then the --run command (the scenario to observe), waits for tracelogger to finish, and
copies the .kev file back with scp. Needs only ssh/scp on the host and tracelogger on the
target (part of every QNX 8.0 image; QNX 8.0 ships only the instrumented kernel).
"""
from __future__ import annotations

import shlex
import subprocess
import sys


def capture(target: str, out: str, run: str | None, seconds: int = 2, identity: str | None = None,
            remote: str = "/tmp/replygate.kev", settle: float = 0.3) -> int:
    opts = ["-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5"]
    if identity:
        opts += ["-i", identity]
    script = f"rm -f {shlex.quote(remote)}; tracelogger -w -s {int(seconds)} -f {shlex.quote(remote)} >/dev/null 2>&1 & TL=$!; sleep {settle}; "
    if run:
        script += f"{run}; "
    script += "wait $TL; ls -l " + shlex.quote(remote)
    print(f"on {target}: tracelogger -w -s {int(seconds)} -f {remote}" + (f", then {run}" if run else ""), file=sys.stderr)
    r = subprocess.run(["ssh", *opts, target, script], text=True)
    if r.returncode != 0:
        print("replygate: capture on the target failed", file=sys.stderr)
        return 3
    r = subprocess.run(["scp", *opts, f"{target}:{remote}", out])
    if r.returncode != 0:
        print("replygate: could not copy the trace back", file=sys.stderr)
        return 3
    print(f"trace: {out}", file=sys.stderr)
    return 0
