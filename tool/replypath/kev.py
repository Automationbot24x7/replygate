"""Reader for QNX 8.0 kernel event trace files (.kev), as written by tracelogger.

File layout (little endian, "16 byte events"):
  text header  TRACE_HEADER_BEGIN:: ... TRACE_<KEY>::<value> ... TRACE_HEADER_END::
  syspage      TRACE_SYSPAGE_LEN bytes
  events       16-byte records: header word + 3 data words (see <sys/trace.h>)

Header word: bits 31-30 struct (simple / combined begin / continue / end),
             bits 29-24 CPU, bits 14-10 internal class, bits 9-0 event code.
data[0] is the low 32 bits of the CPU cycle counter; CONTROL/TIME events carry
the high 32 bits. A combined event's payload is the d1,d2 pairs of all its parts.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

# internal classes (<sys/trace.h> _TRACE_*_C >> 10)
C_CONTROL, C_KERCALL, C_INT, C_PR_TH, C_SYSTEM, C_USER, C_COMM = 1, 2, 3, 4, 5, 6, 7
CLASS_NAMES = {0: "EMPTY", 1: "CONTROL", 2: "KER_CALL", 3: "INTERRUPT", 4: "PR_TH", 5: "SYSTEM",
               6: "USER", 7: "COMM", 8: "QUIP", 9: "SEC", 10: "QVM", 11: "PMU"}

S_SIMPLE, S_BEGIN, S_CONT, S_END = 0, 1, 2, 3

# thread states (<sys/states.h>)
THREAD_STATES = {0: "DEAD", 1: "RUNNING", 2: "READY", 3: "STOPPED", 4: "SEND", 5: "RECEIVE",
                 6: "REPLY", 7: "MQ_SEND", 8: "MQ_RECEIVE", 9: "WAITPAGE", 10: "SIGSUSPEND",
                 11: "SIGWAITINFO", 12: "NANOSLEEP", 13: "MUTEX", 14: "CONDVAR", 15: "JOIN",
                 16: "INTR", 17: "SEM", 18: "WAITCTX", 19: "RWLOCK_READ", 20: "RWLOCK_WRITE",
                 21: "BARRIER", 22: "PIPE", 24: "CREATE", 25: "DESTROY", 26: "MUON_MUTEX",
                 27: "TRACEBUFFER", 28: "INTR_ATTACH_EV", 29: "TIMER_DELEGATE", 30: "SEND_NOTIFY"}
PR_PROCCREATE_NAME = 3 << 6
PR_PROCDESTROY_NAME = 4 << 6
PR_THREAD_NAME = 5 << 6

# COMM events
COMM_NAMES = {0: "SND_MESSAGE", 1: "SND_PULSE", 2: "REC_MESSAGE", 3: "REC_PULSE", 4: "SND_PULSE_EXE",
              5: "SND_PULSE_DIS", 6: "SND_PULSE_DEA", 7: "SND_PULSE_UN", 8: "SND_PULSE_QUN",
              9: "SIGNAL", 10: "REPLY_MESSAGE", 11: "ERROR"}

CONTROL_TIME, CONTROL_BUFFER, CONTROL_BUFFER_END, CONTROL_DROPPED = 1, 2, 4, 8


@dataclass
class Event:
    ts: int                 # 64-bit cycle count
    cpu: int
    cls: int                # internal class
    code: int               # event code
    words: list[int]        # payload words (d1,d2 of each part)
    index: int              # position in the file (for linking report items back to raw events)

    @property
    def name(self) -> str:
        if self.cls == C_PR_TH:
            if self.code in THREAD_STATES:
                return "TH" + THREAD_STATES[self.code]
            return {PR_PROCCREATE_NAME: "PROCCREATE_NAME", PR_PROCDESTROY_NAME: "PROCDESTROY_NAME",
                    PR_THREAD_NAME: "PROCTHREAD_NAME"}.get(self.code, f"PR_TH_{self.code:#x}")
        if self.cls == C_COMM:
            return COMM_NAMES.get(self.code, f"COMM_{self.code:#x}")
        return f"{CLASS_NAMES.get(self.cls, self.cls)}_{self.code:#x}"

    def text(self, start: int = 0) -> str:
        """Bytes of the payload from word `start` on, as a NUL-terminated string."""
        raw = b"".join(struct.pack("<I", w) for w in self.words[start:])
        return raw.split(b"\0", 1)[0].decode("utf-8", "replace")


@dataclass
class Trace:
    header: dict[str, str]
    events: list[Event] = field(default_factory=list)
    dropped: int = 0        # CONTROL/DROPPED events seen (buffer overruns)

    @property
    def cycles_per_sec(self) -> int:
        return int(self.header.get("TRACE_CYCLES_PER_SEC", "0") or 0)

    def us(self, cycles: int) -> float:
        return cycles * 1e6 / self.cycles_per_sec if self.cycles_per_sec else float("nan")


def _parse_header(raw: bytes) -> tuple[dict[str, str], int]:
    end_tag = b"TRACE_HEADER_END::"
    end = raw.find(end_tag)
    if not raw.startswith(b"TRACE_HEADER_BEGIN::") or end < 0:
        raise ValueError("not a QNX .kev trace (missing TRACE_HEADER_BEGIN/END)")
    end += len(end_tag)
    text = raw[:end].decode("latin-1")
    header: dict[str, str] = {}
    for chunk in text.split("TRACE_")[1:]:
        if "::" in chunk:
            k, v = chunk.split("::", 1)
            header["TRACE_" + k] = v
    return header, end


def read(path: str) -> Trace:
    raw = open(path, "rb").read()
    header, off = _parse_header(raw)
    if header.get("TRACE_LITTLE_ENDIAN") != "TRUE":
        raise ValueError("only little-endian traces are supported")
    if "16 byte" not in header.get("TRACE_ENCODING", ""):
        raise ValueError(f"unsupported encoding: {header.get('TRACE_ENCODING')}")
    off += int(header.get("TRACE_SYSPAGE_LEN", "0"))
    trace = Trace(header)

    msb = 0
    last_lsb = None
    pending: dict[tuple[int, int, int], Event] = {}   # combined events being assembled, per (cpu, class, code)
    n = (len(raw) - off) // 16
    for i in range(n):
        h, d0, d1, d2 = struct.unpack_from("<4I", raw, off + 16 * i)
        st, cpu, cls, code = h >> 30, (h >> 24) & 0x3F, (h >> 10) & 0x1F, h & 0x3FF
        if cls == C_CONTROL and code == CONTROL_TIME:
            msb, last_lsb = d1, d0
            continue
        if last_lsb is not None and d0 < last_lsb and last_lsb - d0 > 0x80000000:
            msb += 1                         # low word wrapped without a TIME event
        last_lsb = d0
        ts = (msb << 32) | d0
        if cls == C_CONTROL:
            if code == CONTROL_DROPPED:
                trace.dropped += 1
            continue
        if st == S_SIMPLE:
            trace.events.append(Event(ts, cpu, cls, code, [d1, d2], i))
        elif st == S_BEGIN:
            pending[(cpu, cls, code)] = Event(ts, cpu, cls, code, [d1, d2], i)
        else:
            ev = pending.get((cpu, cls, code))
            if ev is None:
                continue                     # continuation without its start (capture began mid-event)
            ev.words += [d1, d2]
            if st == S_END:
                trace.events.append(pending.pop((cpu, cls, code)))
    trace.events.sort(key=lambda e: (e.ts, e.index))
    return trace


if __name__ == "__main__":
    import collections, sys
    t = read(sys.argv[1])
    print({k: v for k, v in t.header.items() if k in ("TRACE_SYS_RELEASE", "TRACE_CPU_NUM", "TRACE_CYCLES_PER_SEC")})
    print("events:", len(t.events), "dropped:", t.dropped)
    for name, c in collections.Counter(e.name for e in t.events).most_common(25):
        print(f"{c:7d} {name}")
