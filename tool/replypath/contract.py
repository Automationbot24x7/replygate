"""Reply-path contracts and their verdicts.

A contract file (TOML) lists rules such as:

    [[rule]]
    id = "control-reply-never-waits-on-audit"
    server = "lh_control"             # process name (basename) of the server
    clients = ["lh_client"]           # optional: only requests from these processes
    must_not_wait_on = ["lh_audit"]   # processes the server must not call synchronously before replying
    min_requests = 10                 # optional: fewer matching requests = inconclusive (default 1)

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
    must_not_wait_on: list[str]
    clients: list[str] = field(default_factory=list)
    min_requests: int = 1


@dataclass
class RuleResult:
    rule: Rule
    verdict: str
    checked: int = 0                       # complete matching requests
    violations: list[Request] = field(default_factory=list)
    clean: list[Request] = field(default_factory=list)
    incomplete: int = 0                    # matching requests cut off by the capture window
    reason: str = ""


def load(path: str) -> list[Rule]:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    rules = []
    for i, r in enumerate(data.get("rule", [])):
        try:
            rules.append(Rule(id=r.get("id", f"rule{i+1}"), server=r["server"],
                              must_not_wait_on=list(r["must_not_wait_on"]),
                              clients=list(r.get("clients", [])), min_requests=int(r.get("min_requests", 1))))
        except KeyError as k:
            raise ValueError(f"{path}: rule {i+1} is missing {k}") from None
    if not rules:
        raise ValueError(f"{path}: no [[rule]] entries")
    return rules


def check(model: Model, rule: Rule) -> RuleResult:
    res = RuleResult(rule, INCONCLUSIVE)
    forbidden = set(rule.must_not_wait_on)
    for r in model.requests:
        if model.pname(r.server_pid) != rule.server:
            continue
        if rule.clients and model.pname(r.client[0]) not in rule.clients:
            continue
        if not r.complete:
            res.incomplete += 1
            continue
        res.checked += 1
        if any(model.pname(chain[-1]) in forbidden for chain, _ in r.waits()):
            res.violations.append(r)
        else:
            res.clean.append(r)
    if model.trace.dropped:
        res.verdict, res.reason = INCONCLUSIVE, f"capture dropped {model.trace.dropped} buffer(s) of events"
    elif res.violations:
        res.verdict = FAIL
    elif res.checked < max(1, rule.min_requests):
        known = {model.pname(p) for p in model.proc_names}
        missing = [n for n in [rule.server, *rule.clients] if n not in known]
        res.reason = (f"process not seen in capture: {', '.join(missing)}" if missing
                      else f"only {res.checked} complete request(s), need {rule.min_requests}")
    else:
        res.verdict = PASS
    return res
