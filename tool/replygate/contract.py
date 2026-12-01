"""Reply-path contracts and their verdicts.

A contract file (TOML) lists rules such as:

    [[rule]]
    id = "brake-reply-never-waits-on-recorder"
    server = "brake_ctl"              # process name (basename) of the server
    clients = ["brake_pedal"]        # optional: only requests from these processes
    must_not_wait_on = ["edr_log"]    # processes the server must not call synchronously before replying
    may_wait_on = ["procnto"]         # optional allowlist: ANY other process on the reply path is a violation
    min_requests = 10                 # optional: fewer matching requests = inconclusive (default 1)
    allow_handoff = false             # optional: accept replies sent by a different server thread

`replygate map trace.kev --toml starter.toml` writes allowlist rules from what a trace shows.

Verdicts: PASS (all matching requests clean), FAIL (at least one violation),
INCONCLUSIVE (no or too few complete matching requests, or the capture dropped events).
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field

from .analyze import Model, Request

PASS, FAIL, INCONCLUSIVE = "PASS", "FAIL", "INCONCLUSIVE"


@dataclass
class Rule:
    id: str
    server: str
    must_not_wait_on: list[str] = field(default_factory=list)
    clients: list[str] = field(default_factory=list)
    min_requests: int = 1
    may_wait_on: list[str] | None = None      # allowlist; None = no allowlist
    allow_handoff: bool = False
    budget_us: float | None = None             # optional client latency budget, shown for context only

    def forbidden_in(self, names: list[str]) -> list[str]:
        """Process names on a wait chain that break this rule."""
        bad = [n for n in names if n in self.must_not_wait_on]
        if self.may_wait_on is not None:
            bad += [n for n in names if n not in self.may_wait_on and n not in bad]
        return bad


@dataclass
class RuleResult:
    rule: Rule
    verdict: str
    checked: int = 0                       # complete matching requests
    violations: list[Request] = field(default_factory=list)
    clean: list[Request] = field(default_factory=list)
    incomplete: int = 0                    # matching requests cut off by the capture window
    handoff: int = 0                       # replied by a different server thread
    reason: str = ""


def load(path: str) -> list[Rule]:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    rules = []
    for i, r in enumerate(data.get("rule", [])):
        try:
            if "must_not_wait_on" not in r and "may_wait_on" not in r:
                raise KeyError("must_not_wait_on or may_wait_on")
            rules.append(Rule(id=r.get("id", f"rule{i+1}"), server=r["server"],
                              must_not_wait_on=list(r.get("must_not_wait_on", [])),
                              may_wait_on=list(r["may_wait_on"]) if "may_wait_on" in r else None,
                              clients=list(r.get("clients", [])), min_requests=int(r.get("min_requests", 1)),
                              allow_handoff=bool(r.get("allow_handoff", False)),
                              budget_us=float(r["budget_us"]) if "budget_us" in r else None))
        except KeyError as k:
            raise ValueError(f"{path}: rule {i+1} is missing {k}") from None
    if not rules:
        raise ValueError(f"{path}: no [[rule]] entries")
    return rules


def check(model: Model, rule: Rule) -> RuleResult:
    res = RuleResult(rule, INCONCLUSIVE)
    for r in model.requests:
        if model.pname(r.server_pid) != rule.server:
            continue
        if rule.clients and model.pname(r.client[0]) not in rule.clients:
            continue
        if not r.complete:
            res.incomplete += 1
            continue
        res.checked += 1
        if r.handoff:
            res.handoff += 1
        names = [model.pname(p) for chain, _ in r.waits() for p in chain]
        if rule.forbidden_in(names):
            res.violations.append(r)
        else:
            res.clean.append(r)
    if model.trace.dropped:
        res.verdict, res.reason = INCONCLUSIVE, f"capture dropped {model.trace.dropped} buffer(s) of events"
    elif res.violations:
        res.verdict = FAIL
    elif res.handoff and not rule.allow_handoff:
        res.reason = (f"{res.handoff} request(s) were answered by a different thread of {rule.server} "
                      "(hand-off); waits after the hand-off are not attributed, so a PASS would not be proven")
    elif res.checked < max(1, rule.min_requests):
        known = {model.pname(p) for p in model.proc_names}
        missing = [n for n in [rule.server, *rule.clients] if n not in known]
        res.reason = (f"process not seen in capture: {', '.join(missing)}" if missing
                      else f"only {res.checked} complete request(s), need {rule.min_requests}")
    else:
        res.verdict = PASS
    return res
