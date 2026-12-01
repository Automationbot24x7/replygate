"""Self-contained HTML report (one file, no network): verdict, the featured request from the
baseline and the candidate drawn as a timetable aligned on the reply, every request as a strip,
and the raw kernel events behind every line."""
from __future__ import annotations

import html
import json
import os

from . import __version__, analyze, contract, kev

INVOLVED = (kev.C_COMM,)


def _following_call(model: analyze.Model, req: analyze.Request, forbidden: set[str]) -> analyze.Request | None:
    """For a clean request: the server thread's first call to a forbidden process after it replied."""
    best = None
    for r in model.requests:
        if r.client == req.server_thread and r.t_send >= (req.t_reply or 0) and model.pname(r.server_pid) in forbidden:
            if best is None or r.t_send < best.t_send:
                best = r
            if r.t_send > (req.t_reply or 0) + model.trace.cycles_per_sec // 50:   # stop looking after 20 ms
                break
    return best


def _lanes_and_marks(model: analyze.Model, req: analyze.Request, after: analyze.Request | None) -> dict:
    us = lambda t: round(model.trace.us(t - req.t_reply), 2) if t is not None else None
    lanes = [model.tname(req.client), model.tname(req.server_thread)]
    marks = []

    def lane(name):
        if name not in lanes:
            lanes.append(name)
        return lanes.index(name)

    marks.append({"kind": "send", "from": 0, "to": 1, "t0": us(req.t_send), "t1": us(req.t_recv),
                  "label": "request", "events": [req.ev_send, req.ev_recv]})

    def add_nested(holder_lane: int, n: analyze.Nested, depth: int, on_path: bool):
        target = model.pname(n.target_pid)
        r2 = n.request
        tgt_name = model.tname(r2.server_thread) if r2 and r2.server_thread else target
        li = lane(tgt_name)
        t_recv = r2.t_recv if r2 and r2.t_recv else n.t_send
        t_rep = (r2.t_reply if r2 and r2.t_reply else n.t_done)
        marks.append({"kind": "call", "from": holder_lane, "to": li, "t0": us(n.t_send), "t1": us(t_recv),
                      "on_path": on_path, "label": f"MsgSend to {target}", "events": [n.ev_send, r2.ev_recv if r2 else -1]})
        marks.append({"kind": "wait", "lane": holder_lane, "t0": us(n.t_send), "t1": us(n.t_done or t_rep),
                      "on_path": on_path, "label": f"REPLY-blocked on {target}"})
        if r2 and r2.t_recv is not None and r2.t_reply is not None:
            marks.append({"kind": "serve", "lane": li, "t0": us(r2.t_recv), "t1": us(r2.t_reply),
                          "label": f"{target} working on it"})
        if r2:
            for n2 in r2.nested:
                add_nested(li, n2, depth + 1, on_path)
        if t_rep is not None:
            marks.append({"kind": "back", "from": li, "to": holder_lane, "t0": us(t_rep), "t1": us(n.t_done or t_rep),
                          "on_path": on_path, "label": f"{target} replies", "events": [r2.ev_reply if r2 else -1, n.ev_done]})

    for n in req.nested:
        add_nested(1, n, 1, True)
    marks.append({"kind": "reply", "from": 1, "to": 0, "t0": 0.0, "t1": 0.0, "label": "reply", "events": [req.ev_reply]})
    if after is not None:
        n = analyze.Nested(after.server_pid, after.t_send, after.t_reply, after.ev_send, after.ev_reply, after)
        add_nested(1, n, 1, False)
    if req.t_recv is not None and req.t_send is not None and req.t_recv - req.t_send > 0:
        marks.append({"kind": "queue", "lane": 0, "t0": us(req.t_send), "t1": us(req.t_recv), "label": "waiting in control's queue (SEND-blocked)"})
    return {"lanes": lanes, "marks": marks,
            "queue_us": round(model.trace.us(req.t_recv - req.t_send), 1),
            "service_us": round(model.trace.us(req.t_reply - req.t_recv), 1)}


def _raw_events(model: analyze.Model, req: analyze.Request, after: analyze.Request | None) -> list[dict]:
    # select by TIME, not file position: tracelogger writes each CPU's events in separate buffers
    lo = req.t_send
    hi = max([req.t_reply] + ([after.t_reply] if after and after.t_reply is not None else []))
    pids = {req.client[0], req.server_pid} | {n.target_pid for _, n in req.waits()}
    if after:
        pids.add(after.server_pid)
    pids.discard(1)   # procnto: the process manager's own traffic is noise unless it is a role
    out = []
    t0 = req.t_reply
    current: dict[int, tuple[int, int]] = {}
    for e in model.trace.events:
        if e.ts > hi:
            break
        if e.cls == kev.C_PR_TH and e.code == 1 and len(e.words) >= 2:
            current[e.cpu] = (e.words[0], e.words[1])
        if e.ts < lo:
            continue
        me = current.get(e.cpu)
        if e.cls == kev.C_COMM and len(e.words) >= 2 and 1 in (e.words[1], me[0] if me else -1) and e.code != 10:
            continue
        if e.cls == kev.C_COMM and len(e.words) >= 2:
            if e.code in (10, 11):
                dst = (e.words[1], e.words[0])
                if not ({dst[0], me[0] if me else -1} & pids):
                    continue
                who, data = f"{model.tname(me)} → {model.tname(dst)}", f"to tid {e.words[0]} pid {e.words[1]}"
            else:
                if not ({e.words[1], me[0] if me else -1} & pids):
                    continue
                verb = "→" if e.code in (0, 1) else "takes from queue"
                who = f"{model.tname(me)} {verb} {model.pname(e.words[1])}" if e.code in (0, 1) else f"{model.tname(me)} {verb}"
                data = f"rcvid {e.words[0]:#x} pid {e.words[1]}"
        elif e.cls == kev.C_PR_TH and e.code in (1, 4, 5, 6) and e.words and e.words[0] in pids:
            th = (e.words[0], e.words[1]) if len(e.words) > 1 else (e.words[0], 0)
            who = model.tname(th)
            data = f"pid {e.words[0]} tid {e.words[1] if len(e.words) > 1 else '?'}" + (f" prio {e.words[2]}" if len(e.words) > 2 else "")
        else:
            continue
        out.append({"i": e.index, "t": round(model.trace.us(e.ts - t0), 2), "cpu": e.cpu, "name": e.name,
                    "who": who, "words": data})
    return out


def _strip(model: analyze.Model, res: contract.RuleResult) -> list[dict]:
    reqs = sorted(res.violations + res.clean, key=lambda r: r.t_send)
    return [{"q": round(model.trace.us(r.t_recv - r.t_send), 1), "s": round(model.trace.us(r.t_reply - r.t_recv), 1),
             "bad": r in res.violations} for r in reqs]


def _side(model: analyze.Model, res: contract.RuleResult, path: str) -> dict:
    forbidden = set(res.rule.must_not_wait_on)
    if res.violations:
        feat = res.violations[0]
    else:
        # show the cleanest example: least queueing, and followed by the call it is allowed to make later
        pool = sorted(res.clean, key=lambda r: r.t_recv - r.t_send)[:20]
        feat = next((r for r in pool if _following_call(model, r, forbidden)), pool[0] if pool else None)
    data = {"trace": os.path.basename(path), "verdict": res.verdict, "reason": res.reason,
            "checked": res.checked, "violations": len(res.violations), "incomplete": res.incomplete,
            "strip": _strip(model, res), "node": model.trace.header.get("TRACE_NODENAME", ""),
            "release": model.trace.header.get("TRACE_SYS_RELEASE", ""),
            "cpus": model.trace.header.get("TRACE_CPU_NUM", ""), "events": len(model.trace.events)}
    if feat is not None:
        after = None if res.violations else _following_call(model, feat, forbidden)
        data["featured"] = _lanes_and_marks(model, feat, after)
        data["featured"]["chains"] = [" → ".join(model.pname(p) for p in c) for c, _ in feat.waits()]
        data["raw"] = _raw_events(model, feat, after)
    return data


def render(rules: list[contract.Rule], cand: tuple, base: tuple | None, out_path: str) -> None:
    payload = {"version": __version__, "rules": []}
    for i, rule in enumerate(rules):
        entry = {"id": rule.id, "server": rule.server, "clients": rule.clients,
                 "forbidden": rule.must_not_wait_on,
                 "candidate": _side(cand[0], cand[1][i], cand[2])}
        if base:
            entry["baseline"] = _side(base[0], base[1][i], base[2])
        payload["rules"].append(entry)
    tpl = open(os.path.join(os.path.dirname(__file__), "report_template.html"), encoding="utf-8").read()
    data = json.dumps(payload).replace("</", "<\\/")
    title = html.escape(f"{rules[0].id}: {payload['rules'][0]['candidate']['verdict']}")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(tpl.replace("/*__DATA__*/null", data).replace("__TITLE__", title))
