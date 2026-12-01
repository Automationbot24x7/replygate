"""Follow every synchronous request through a QNX kernel trace.

Model (all from kernel events, no application logging):
  client thread  --SND_MESSAGE(rcvid, server pid)-->  server            (request queued)
  server thread  --REC_MESSAGE(rcvid, server pid)                       (request taken)
  server thread  --SND_MESSAGE(..., other pid)--> ...  (nested call while holding the request)
  server thread  --REPLY_MESSAGE(client tid, client pid)                (reply delivered)

The thread an event belongs to is the thread running on that CPU (THRUNNING).
A nested call is "on the reply path" when the thread that took the request makes a
synchronous send before it replies to that request. Waiting in the server's queue
(SND -> REC) is reported separately: it is not a reply-path dependency.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from . import kev

Thread = tuple[int, int]   # (pid, tid)


@dataclass
class Nested:
    target_pid: int
    t_send: int
    t_done: int | None = None
    ev_send: int = -1          # raw event index (for linking a report arrow to its kernel event)
    ev_done: int = -1
    request: "Request | None" = None   # the nested request itself (its own nested calls make chains)


@dataclass
class Request:
    client: Thread
    server_pid: int
    rcvid: int
    t_send: int
    ev_send: int
    server_thread: Thread | None = None
    t_recv: int | None = None
    ev_recv: int = -1
    t_reply: int | None = None
    ev_reply: int = -1
    nested: list[Nested] = field(default_factory=list)
    replied_by: Thread | None = None   # set when a different thread of the server sent the reply (hand-off)
    priority: int | None = None        # client thread priority when it sent the request
    server_prio: int | None = None     # highest priority the server thread ran at while holding it (inheritance)

    @property
    def handoff(self) -> bool:
        return self.replied_by is not None and self.replied_by != self.server_thread

    @property
    def complete(self) -> bool:
        return self.t_recv is not None and self.t_reply is not None

    def waits(self, depth: int = 0) -> list[tuple[list[int], "Nested"]]:
        """Every synchronous call on this request's reply path, with the pid chain that led to it.
        A nested call's own nested calls count too (they happen before it can answer)."""
        out: list[tuple[list[int], Nested]] = []
        if depth > 16:
            return out
        for n in self.nested:
            out.append(([n.target_pid], n))
            if n.request is not None:
                for chain, m in n.request.waits(depth + 1):
                    out.append(([n.target_pid, *chain], m))
        return out


@dataclass
class Model:
    trace: kev.Trace
    proc_names: dict[int, str]
    thread_names: dict[Thread, str]
    requests: list[Request]
    open_at_end: int            # requests still in flight when the capture stopped
    unmatched_replies: int      # replies whose request started before the capture
    prio_min: dict = field(default_factory=dict)   # thread -> lowest priority seen (its own, un-inherited)

    def pname(self, pid: int) -> str:
        return self.proc_names.get(pid, f"pid{pid}")

    def tname(self, th: Thread | None) -> str:
        if th is None:
            return "?"
        return self.thread_names.get(th, f"{self.pname(th[0])}/{th[1]}")


def _base(name: str) -> str:
    return os.path.basename(name.strip()) or name


def build(trace: kev.Trace) -> Model:
    proc_names: dict[int, str] = {}
    thread_names: dict[Thread, str] = {}
    current: dict[int, Thread] = {}                 # cpu -> running thread
    queued: dict[tuple[int, int], Request] = {}     # (server pid, rcvid) -> request sent, not yet received
    held: dict[Thread, list[Request]] = {}          # server thread -> requests taken, not yet replied
    nested_open: dict[Thread, Nested] = {}          # server thread -> its outstanding nested send
    prio: dict[Thread, int] = {}                    # last seen priority per thread
    prio_min: dict[Thread, int] = {}
    requests: list[Request] = []
    unmatched = 0

    for e in trace.events:
        if e.cls == kev.C_PR_TH:
            if e.code == kev.PR_PROCCREATE_NAME and len(e.words) >= 2:
                proc_names[e.words[1]] = _base(e.text(2))
            elif e.code == kev.PR_THREAD_NAME and len(e.words) >= 2:
                thread_names[(e.words[0], e.words[1])] = e.text(2)
            elif e.code < 63 and len(e.words) >= 3:          # thread state change: pid, tid, priority, policy
                th = (e.words[0], e.words[1])
                prio[th] = e.words[2]
                if e.code == 5 and e.words[2] and (th not in prio_min or e.words[2] < prio_min[th]):
                    prio_min[th] = e.words[2]               # own priority: what it waits for work at (RECEIVE)
                for r in held.get(th, ()):                   # priority the server ran at while holding a request
                    if r.server_prio is None or e.words[2] > r.server_prio:
                        r.server_prio = e.words[2]
                if e.code == 1:                              # THRUNNING
                    current[e.cpu] = th
            elif e.code == 1 and len(e.words) >= 2:
                current[e.cpu] = (e.words[0], e.words[1])
            continue
        if e.cls != kev.C_COMM or len(e.words) < 2:
            continue
        me = current.get(e.cpu)
        if e.code == 0:                                      # SND_MESSAGE rcvid, receiver pid
            rcvid, dst = e.words[0], e.words[1]
            if me is None:
                continue
            r = Request(me, dst, rcvid, e.ts, e.index, priority=prio.get(me))
            queued[(dst, rcvid)] = r
            requests.append(r)
            if me in held and held[me]:                      # a server sending while holding requests
                n = Nested(dst, e.ts, ev_send=e.index, request=r)
                for h in held[me]:
                    h.nested.append(n)
                nested_open[me] = n
        elif e.code == 2:                                    # REC_MESSAGE rcvid, receiver pid
            r = queued.pop((e.words[1], e.words[0]), None)
            if r is None or me is None or me[0] != e.words[1]:
                continue
            r.server_thread, r.t_recv, r.ev_recv = me, e.ts, e.index
            r.server_prio = prio.get(me)                     # priority it runs at when it takes the request
            held.setdefault(me, []).append(r)
        elif e.code in (10, 11):                             # REPLY_MESSAGE / ERROR -> (tid, pid) of the waiting sender
            target: Thread = (e.words[1], e.words[0])
            if target in nested_open:                        # a nested call of a server thread completed
                n = nested_open.pop(target)
                n.t_done, n.ev_done = e.ts, e.index
            if me is None:
                continue
            # the reply normally comes from the thread that took the request; otherwise look for a
            # hand-off (another thread of the same server replies, e.g. a worker or delayed reply)
            found = False
            for th in [me] + [t for t in held if t[0] == me[0] and t != me]:
                lst = held.get(th, [])
                for i, r in enumerate(lst):
                    if r.client == target:
                        r.t_reply, r.ev_reply, r.replied_by = e.ts, e.index, me
                        lst.pop(i)
                        found = True
                        break
                if found:
                    break
            if not found:
                unmatched += 1
    open_at_end = sum(1 for r in requests if r.t_reply is None)
    return Model(trace, proc_names, thread_names, requests, open_at_end, unmatched, prio_min)
