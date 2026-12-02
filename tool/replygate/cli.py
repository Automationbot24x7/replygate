"""Command line: replygate check --contract rules.toml candidate.kev [--baseline base.kev] [--json out.json]

Exit codes: 0 every rule passes, 1 a rule fails, 2 a rule is inconclusive (and none fails),
3 usage or input error.
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys

from . import __version__, analyze, contract, kev


def _summarise(model: analyze.Model, res: contract.RuleResult) -> dict:
    tr = model.trace

    def us(a, b):
        return round(tr.us(b - a), 1) if a is not None and b is not None else None

    def who(th) -> str:          # "brake_ctl (ctl-0)": process first, thread name when it has one
        if th is None:
            return "?"
        p, t = model.pname(th[0]), model.thread_names.get(th)
        return f"{p} ({t})" if t else p

    def req(r: analyze.Request) -> dict:
        return {
            "client": who(r.client), "server_thread": who(r.server_thread),
            "queue_us": us(r.t_send, r.t_recv), "service_us": us(r.t_recv, r.t_reply),
            "nested": [{"to": " -> ".join(model.pname(p) for p in chain), "us": us(n.t_send, n.t_done),
                        "event": n.ev_send} for chain, n in r.waits()],
            "events": {"send": r.ev_send, "receive": r.ev_recv, "reply": r.ev_reply},
        }

    return {
        "rule": res.rule.id, "verdict": res.verdict, "reason": res.reason,
        "server": res.rule.server, "must_not_wait_on": res.rule.must_not_wait_on,
        "checked": res.checked, "violations": len(res.violations), "incomplete": res.incomplete,
        "first_violation": req(res.violations[0]) if res.violations else None,
        "example_clean": req(res.clean[0]) if res.clean else None,
    }


def run_check(rules: list[contract.Rule], path: str) -> tuple[analyze.Model, list[contract.RuleResult]]:
    model = analyze.build(kev.read(path))
    return model, [contract.check(model, r) for r in rules]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="replygate", description="Check reply-path contracts on QNX 8.0 kernel traces (.kev).")
    ap.add_argument("--version", action="version", version=f"replygate {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check a candidate trace against a contract")
    c.add_argument("trace", help="candidate .kev trace")
    c.add_argument("--contract", required=True, help="contract .toml")
    c.add_argument("--baseline", help="baseline .kev trace to compare against")
    c.add_argument("--json", help="write the result as JSON to this file")
    c.add_argument("--html", help="write a self-contained HTML report to this file")
    m = sub.add_parser("map", help="list what every server waits on inside its replies; write a starter contract")
    m.add_argument("trace", help=".kev trace of the system doing real work")
    m.add_argument("--toml", help="write a starter contract (allowlist rules) to this file")
    m.add_argument("--min-requests", type=int, default=5, help="ignore servers with fewer complete requests (default 5)")
    p = sub.add_parser("capture", help="record a kernel trace on a QNX target over ssh")
    p.add_argument("--target", required=True, help="user@host of the QNX target")
    p.add_argument("--run", help="command to run on the target while tracing (the scenario)")
    p.add_argument("--seconds", type=int, default=2, help="how long tracelogger records (default 2)")
    p.add_argument("--identity", help="ssh private key file")
    p.add_argument("-o", "--out", required=True, help="local .kev file to write")
    a = ap.parse_args(argv)

    if a.cmd == "capture":
        from .capture import capture
        return capture(a.target, a.out, a.run, a.seconds, a.identity)
    if a.cmd == "map":
        from . import mapper
        try:
            model = analyze.build(kev.read(a.trace))
        except (OSError, ValueError) as err:
            print(f"replygate: {err}", file=sys.stderr)
            return 3
        maps = mapper.build_map(model)
        print(mapper.render_table(maps, model, a.min_requests))
        if a.toml:
            with open(a.toml, "w", encoding="utf-8") as f:
                f.write(mapper.starter_toml(maps, a.trace, a.min_requests))
            print(f"\nstarter contract: {a.toml}")
        return 0

    try:
        rules = contract.load(a.contract)
        model, results = run_check(rules, a.trace)
        base = run_check(rules, a.baseline) if a.baseline else None
    except (OSError, ValueError) as err:
        print(f"replygate: {err}", file=sys.stderr)
        return 3

    out = {"trace": a.trace, "qnx": model.trace.header.get("TRACE_SYS_RELEASE"),
           "rules": [_summarise(model, r) for r in results]}
    if base:
        out["baseline"] = {"trace": a.baseline, "rules": [_summarise(base[0], r) for r in base[1]]}
    for i, r in enumerate(results):
        what = " or ".join(r.rule.must_not_wait_on)
        if r.rule.may_wait_on is not None:
            allowed = ", ".join(r.rule.may_wait_on) or "nothing"
            what = (what + " or " if what else "") + f"anything outside [{allowed}]"
        seen = sorted({model.pname(p) for v in r.violations for c, _ in v.waits() for p in c if r.rule.forbidden_in([model.pname(p)])})
        if seen:
            what = ", ".join(seen)
        line = f"{r.verdict:12s} {r.rule.id}: {len(r.violations)}/{r.checked} requests to {r.rule.server} waited on {what} before the reply"
        if base:
            b = base[1][i]
            line += f"  (baseline {len(b.violations)}/{b.checked})"
        if r.reason:
            line += f"  [{r.reason}]"
        print(line)
        if r.violations:
            v = out["rules"][i]["first_violation"]
            hops = ", ".join(f"{n['to']} {n['us']} us" for n in v["nested"])
            print(f"             first: {v['client']} -> {v['server_thread']}: service {v['service_us']} us, waited on: {hops}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
    if a.html:
        from . import report
        cmd = "replygate " + " ".join(shlex.quote(x) for x in (argv if argv is not None else sys.argv[1:]))
        report.render(rules, (model, results, a.trace), (base[0], base[1], a.baseline) if base else None, a.html, cmd)
        print(f"report: {a.html}")
    verdicts = {r.verdict for r in results}
    return 1 if contract.FAIL in verdicts else 2 if contract.INCONCLUSIVE in verdicts else 0


if __name__ == "__main__":
    sys.exit(main())
