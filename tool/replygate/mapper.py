"""`replygate map`: list every server in a trace and what it waits on while a client is
blocked on it, then (optionally) write a starter contract that freezes today's behaviour.

    replygate map system.kev                     # table on stdout
    replygate map system.kev --toml starter.toml # allowlist rules: future traces FAIL on any new wait

A "wait inside the reply" is a synchronous MsgSend made by the server thread that holds a
client's request, before it replies (followed through chains). Pulses and queue time are not waits.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .analyze import Model


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(p / 100 * (len(v) - 1))))]


@dataclass
class ServerMap:
    name: str
    requests: int = 0
    incomplete: int = 0
    handoff: int = 0
    clients: Counter = field(default_factory=Counter)
    hold_us: list[float] = field(default_factory=list)
    waits: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))   # chain -> durations (us)
    waiting_requests: int = 0
    client_prios: Counter = field(default_factory=Counter)
    boosted: int = 0            # requests where the server ran above its usual priority (inheritance)


def build_map(model: Model) -> list[ServerMap]:
    servers: dict[str, ServerMap] = {}
    for r in model.requests:
        name = model.pname(r.server_pid)
        sm = servers.setdefault(name, ServerMap(name))
        if not r.complete:
            sm.incomplete += 1
            continue
        sm.requests += 1
        sm.clients[model.pname(r.client[0])] += 1
        sm.hold_us.append(model.trace.us(r.t_reply - r.t_recv))
        if r.handoff:
            sm.handoff += 1
        if r.priority is not None:
            sm.client_prios[r.priority] += 1
        w = r.waits()
        if w:
            sm.waiting_requests += 1
        for chain, n in w:
            label = " -> ".join(model.pname(p) for p in chain)
            if n.t_done is not None:
                sm.waits[label].append(model.trace.us(n.t_done - n.t_send))
            else:
                sm.waits[label].append(float("nan"))
    return sorted(servers.values(), key=lambda s: (-s.requests, s.name))


def cycles(maps: list[ServerMap]) -> list[list[str]]:
    """Servers that wait on each other inside replies (A waits on B and B waits on A, or longer
    loops). In QNX's send hierarchy this is the shape of a potential deadlock."""
    graph = {m.name: {k.split(" -> ")[0] for k in m.waits} for m in maps}
    found: list[list[str]] = []
    seen: set[frozenset] = set()

    def walk(start: str, node: str, path: list[str]):
        for nxt in sorted(graph.get(node, ())):
            if nxt == start and len(path) > 1:
                key = frozenset(path)
                if key not in seen:
                    seen.add(key)
                    found.append(path + [start])
            elif nxt not in path and len(path) < 6:
                walk(start, nxt, path + [nxt])

    for s in sorted(graph):
        walk(s, s, [s])
    return found


def render_table(maps: list[ServerMap], model: Model, min_requests: int = 1) -> str:
    tr = model.trace
    lines = [f"QNX {tr.header.get('TRACE_SYS_RELEASE', '?')} on {tr.header.get('TRACE_NODENAME', '?')}, "
             f"{tr.header.get('TRACE_CPU_NUM', '?')} CPU, {len(tr.events):,} kernel events, "
             f"{sum(m.requests for m in maps):,} complete requests to {len(maps)} servers",
             "",
             f"{'server':24s} {'requests':>8s} {'hold p50':>10s} {'hold p99':>10s}  waits inside the reply (count, p99)"]
    for m in maps:
        if m.requests < min_requests:
            continue
        waits = ", ".join(f"{k} ({len(v)}, {_pct([x for x in v if x == x], 99):.0f} us)"
                          for k, v in sorted(m.waits.items(), key=lambda kv: -len(kv[1]))) or "none"
        extra = []
        if m.handoff:
            extra.append(f"{m.handoff} hand-off")
        if m.incomplete:
            extra.append(f"{m.incomplete} cut off")
        lines.append(f"{m.name[:24]:24s} {m.requests:8d} {_pct(m.hold_us, 50):8.1f}us {_pct(m.hold_us, 99):8.1f}us  "
                     f"{waits}{'  [' + ', '.join(extra) + ']' if extra else ''}")
    cyc = cycles(maps)
    if cyc:
        lines += ["", "Two-way waits between processes (each waits on the other inside some replies; check that separate threads or",
                  "priorities keep them apart, as QNX's own managers do; in your own services this is a send-hierarchy smell):"]
        lines += ["  " + " -> ".join(c) for c in cyc]
    return "\n".join(lines)


def starter_toml(maps: list[ServerMap], source: str, min_requests: int = 5) -> str:
    out = ["# Starter reply-path contract written by `replygate map` from " + source,
           "# Each rule freezes what the server waited on, while holding a client, in that capture.",
           "# A future trace that shows any NEW wait inside these servers' replies will FAIL.",
           "# Delete rules you do not care about; move waits you want gone into must_not_wait_on.", ""]
    for m in maps:
        if m.requests < min_requests:
            continue
        targets = sorted({p for k in m.waits for p in k.split(" -> ")})
        top = ", ".join(f"{c} x{n}" for c, n in m.clients.most_common(3))
        seen = f"# seen: {m.requests} requests from {top}; hold p99 {_pct(m.hold_us, 99):.1f} us"
        out += ["[[rule]]",
                f'id = "{m.name}-reply-path"',
                f'server = "{m.name}"',
                "may_wait_on = [" + ", ".join(f'"{t}"' for t in targets) + "]",
                f"min_requests = {max(1, min(m.requests // 2, 20))}"]
        if m.handoff:
            out.append(f"allow_handoff = true   # {m.handoff} replies came from another thread of this server")
        out += [seen, ""]
    return "\n".join(out)
