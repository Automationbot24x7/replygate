"""Self-contained HTML report (one file, no network): verdict, one request from the baseline and the
candidate drawn on a shared time axis aligned on the reply, every request as a latency strip, and
the raw kernel events behind every line."""
from __future__ import annotations

import html
import json
import os

from . import __version__, analyze, contract, kev


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(p / 100 * (len(v) - 1))))]


def _following_call(model: analyze.Model, req: analyze.Request, names: set[str]) -> analyze.Request | None:
    """For a clean request: the server thread's first call to one of `names` after it replied."""
    best = None
    for r in model.requests:
        if r.client == req.server_thread and r.t_send >= (req.t_reply or 0) and model.pname(r.server_pid) in names:
            if best is None or r.t_send < best.t_send:
                best = r
            if r.t_send > (req.t_reply or 0) + model.trace.cycles_per_sec // 50:
                break
    return best


def _lane_label(model: analyze.Model, th, ran_at: int | None) -> str:
    proc, thread = model.pname(th[0]), model.thread_names.get(th)
    name = f"{proc} · {thread}" if thread and thread != proc else proc
    base = model.prio_min.get(th)
    if ran_at is not None and base is not None and ran_at > base:
        return f"{name} · prio {ran_at} (own {base})"
    if ran_at is not None:
        return f"{name} · prio {ran_at}"
    return name


def _lanes_and_marks(model: analyze.Model, req: analyze.Request, after: analyze.Request | None) -> dict:
    us = lambda t: round(model.trace.us(t - req.t_reply), 2) if t is not None else None
    keys = [req.client, req.server_thread]
    labels = [_lane_label(model, req.client, req.priority), _lane_label(model, req.server_thread, req.server_prio)]
    marks = []

    def lane(th, ran_at):
        if th not in keys:
            keys.append(th)
            labels.append(_lane_label(model, th, ran_at))
        return keys.index(th)

    marks.append({"kind": "send", "from": 0, "to": 1, "t0": us(req.t_send), "t1": us(req.t_recv),
                  "label": "request", "events": [req.ev_send, req.ev_recv]})

    def add_nested(holder: int, n: analyze.Nested, on_path: bool):
        target = model.pname(n.target_pid)
        r2 = n.request
        th = r2.server_thread if r2 and r2.server_thread else (n.target_pid, 0)
        li = lane(th, r2.server_prio if r2 else None)
        t_recv = r2.t_recv if r2 and r2.t_recv else n.t_send
        t_rep = r2.t_reply if r2 and r2.t_reply else n.t_done
        verb = "MsgSend" if on_path else "MsgSend after the reply"
        marks.append({"kind": "call", "from": holder, "to": li, "t0": us(n.t_send), "t1": us(t_recv),
                      "on_path": on_path, "label": f"{verb} to {target}", "events": [n.ev_send, r2.ev_recv if r2 else -1]})
        marks.append({"kind": "wait", "lane": holder, "t0": us(n.t_send), "t1": us(n.t_done or t_rep), "on_path": on_path,
                      "label": f"blocked on {target}" if on_path else f"call to {target} after the reply (allowed)"})
        if r2 and r2.t_recv is not None and r2.t_reply is not None:
            marks.append({"kind": "serve", "lane": li, "t0": us(r2.t_recv), "t1": us(r2.t_reply), "label": f"{target} working"})
            for n2 in r2.nested:
                add_nested(li, n2, on_path)
        if t_rep is not None:
            marks.append({"kind": "back", "from": li, "to": holder, "t0": us(t_rep), "t1": us(n.t_done or t_rep),
                          "on_path": on_path, "label": f"{target} replies", "events": [r2.ev_reply if r2 else -1, n.ev_done]})

    for n in req.nested:
        add_nested(1, n, True)
    marks.append({"kind": "reply", "from": 1, "to": 0, "t0": 0.0, "t1": 0.0, "label": "reply", "events": [req.ev_reply]})
    if after is not None:
        n = analyze.Nested(after.server_pid, after.t_send, after.t_reply, after.ev_send, after.ev_reply, after)
        add_nested(1, n, False)
    if req.t_recv - req.t_send > 0:
        marks.append({"kind": "queue", "lane": 0, "t0": us(req.t_send), "t1": us(req.t_recv), "label": "queued"})
    return {"lanes": labels, "marks": marks,
            "latency_us": round(model.trace.us(req.t_reply - req.t_send), 1),
            "hold_us": round(model.trace.us(req.t_reply - req.t_recv), 1)}


def _raw_events(model: analyze.Model, req: analyze.Request, after: analyze.Request | None) -> list[dict]:
    # select by TIME, not file position: tracelogger writes each CPU's events in separate buffers
    lo = req.t_send
    hi = max([req.t_reply] + ([after.t_reply] if after and after.t_reply is not None else []))
    pids = {req.client[0], req.server_pid} | {n.target_pid for _, n in req.waits()}
    if after:
        pids.add(after.server_pid)
    pids.discard(1)   # procnto: the process manager's own traffic is noise unless it is a role
    out = []
    current: dict[int, tuple[int, int]] = {}
    for e in model.trace.events:
        if e.ts > hi:
            break
        if e.cls == kev.C_PR_TH and e.code == 1 and len(e.words) >= 2:
            current[e.cpu] = (e.words[0], e.words[1])
        if e.ts < lo:
            continue
        me = current.get(e.cpu)
        if e.cls == kev.C_COMM and len(e.words) >= 2:
            if e.code in (10, 11):
                dst = (e.words[1], e.words[0])
                if not ({dst[0], me[0] if me else -1} & pids):
                    continue
                who, data = f"{model.tname(me)} → {model.tname(dst)}", f"reply to tid {e.words[0]} pid {e.words[1]}"
            else:
                if 1 in (e.words[1], me[0] if me else -1) or not ({e.words[1], me[0] if me else -1} & pids):
                    continue
                if e.code in (0, 1):
                    who = f"{model.tname(me)} → {model.pname(e.words[1])}"
                else:
                    who = f"{model.tname(me)} takes it"
                data = f"rcvid {e.words[0]:#x} pid {e.words[1]}"
        elif e.cls == kev.C_PR_TH and e.code in (1, 4, 5, 6) and e.words and e.words[0] in pids:
            th = (e.words[0], e.words[1]) if len(e.words) > 1 else (e.words[0], 0)
            who = model.tname(th)
            data = f"pid {e.words[0]} tid {th[1]}" + (f" prio {e.words[2]}" if len(e.words) > 2 else "")
        else:
            continue
        out.append({"i": e.index, "t": round(model.trace.us(e.ts - req.t_reply), 2), "cpu": e.cpu, "name": e.name,
                    "who": who, "words": data})
    return out


def _strip(model: analyze.Model, res: contract.RuleResult) -> list[dict]:
    reqs = sorted(res.violations + res.clean, key=lambda r: r.t_send)
    bad = set(id(r) for r in res.violations)
    out = []
    for r in reqs:
        blocked = sum(model.trace.us(n.t_done - n.t_send) for n in r.nested if n.t_done) if id(r) in bad else 0.0
        out.append({"q": round(model.trace.us(r.t_recv - r.t_send), 1),
                    "s": round(max(0.0, model.trace.us(r.t_reply - r.t_recv) - blocked), 1),
                    "b": round(blocked, 1), "bad": id(r) in bad})
    return out


def _side(model: analyze.Model, res: contract.RuleResult, path: str) -> dict:
    watch = set(res.rule.must_not_wait_on) | set(res.rule.may_wait_on or [])
    reqs = res.violations + res.clean
    lat = [model.trace.us(r.t_reply - r.t_send) for r in reqs]
    hold = [model.trace.us(r.t_reply - r.t_recv) for r in reqs]
    forb = set(res.rule.must_not_wait_on)
    seen_bad = sorted({model.pname(p) for r in res.violations for c, _ in r.waits() for p in c
                       if model.pname(p) in forb or (res.rule.may_wait_on is not None and model.pname(p) not in res.rule.may_wait_on)})
    data = {"trace": os.path.basename(path), "verdict": res.verdict, "reason": res.reason, "observed": seen_bad,
            "checked": res.checked, "violations": len(res.violations), "incomplete": res.incomplete,
            "lat": {"p50": round(_pct(lat, 50), 1), "p99": round(_pct(lat, 99), 1), "max": round(max(lat), 1) if lat else 0},
            "hold": {"p50": round(_pct(hold, 50), 1), "p99": round(_pct(hold, 99), 1)},
            "strip": _strip(model, res), "node": model.trace.header.get("TRACE_NODENAME", ""),
            "release": model.trace.header.get("TRACE_SYS_RELEASE", ""),
            "cpus": model.trace.header.get("TRACE_CPU_NUM", ""), "events": len(model.trace.events)}
    if res.violations:
        # the longest time blocked inside the reply tells the story (not the longest hold, which
        # can be plain scheduling noise after the wait)
        def blocked(r):
            return sum((n.t_done or n.t_send) - n.t_send for n in r.nested)
        feat = max(res.violations, key=lambda r: (blocked(r), -(r.t_reply - r.t_recv - blocked(r))))
    else:
        pool = sorted(res.clean, key=lambda r: r.t_recv - r.t_send)[:20]
        feat = next((r for r in pool if _following_call(model, r, watch)), pool[0] if pool else None)
    if feat is not None:
        after = None if res.violations else _following_call(model, feat, watch)
        data["featured"] = _lanes_and_marks(model, feat, after)
        data["featured"]["chains"] = [" → ".join(model.pname(p) for p in c) for c, _ in feat.waits()]
        data["raw"] = _raw_events(model, feat, after)
        first = feat.nested[0] if feat.nested else None
        data["first_step"] = (f"{model.tname(feat.server_thread)} sends to {model.pname(first.target_pid)} "
                              f"{model.trace.us(first.t_send - feat.t_recv):.1f} µs after taking the request"
                              if first else f"{model.tname(feat.server_thread)} replies "
                              f"{model.trace.us(feat.t_reply - feat.t_recv):.1f} µs after taking the request")
    return data


def render(rules: list[contract.Rule], cand: tuple, base: tuple | None, out_path: str, command: str | None = None) -> None:
    payload = {"version": __version__, "rules": [], "command": command}
    for i, rule in enumerate(rules):
        entry = {"id": rule.id, "server": rule.server, "clients": rule.clients,
                 "forbidden": rule.must_not_wait_on, "allowed": rule.may_wait_on, "budget_us": rule.budget_us,
                 "candidate": _side(cand[0], cand[1][i], cand[2])}
        if base:
            entry["baseline"] = _side(base[0], base[1][i], base[2])
        payload["rules"].append(entry)
    tpl = open(os.path.join(os.path.dirname(__file__), "report_template.html"), encoding="utf-8").read()
    data = json.dumps(payload).replace("</", "<\\/")
    title = html.escape(f"{rules[0].server}: {payload['rules'][0]['candidate']['verdict']}")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(tpl.replace("/*__DATA__*/null", data).replace("__TITLE__", title))
