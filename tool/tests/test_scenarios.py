"""Regression tests on real QNX 8.0 traces captured from the fixture on QEMU (examples/traces)."""
import os
import tempfile
import unittest

from replypath import analyze, cli, contract, kev

HERE = os.path.dirname(__file__)
TRACES = os.path.join(HERE, "..", "..", "examples", "traces")
CONTRACT = os.path.join(HERE, "..", "..", "examples", "probe.toml")


def verdict(trace_path, contract_path=CONTRACT):
    rules = contract.load(contract_path)
    model, results = cli.run_check(rules, trace_path)
    return results[0]


def t(name):
    return os.path.join(TRACES, name + ".kev")


class ReaderTests(unittest.TestCase):
    def test_header_and_names(self):
        tr = kev.read(t("baseline"))
        self.assertEqual(tr.header["TRACE_SYS_RELEASE"], "8.0.0")
        self.assertGreater(tr.cycles_per_sec, 0)
        model = analyze.build(tr)
        names = set(model.proc_names.values())
        self.assertTrue({"lh_client", "lh_control", "lh_audit"} <= names)

    def test_rejects_non_trace(self):
        with tempfile.NamedTemporaryFile("wb", suffix=".kev", delete=False) as f:
            f.write(b"not a trace")
        with self.assertRaises(ValueError):
            kev.read(f.name)
        os.unlink(f.name)


class VerdictTests(unittest.TestCase):
    def test_baseline_passes(self):
        r = verdict(t("baseline"))
        self.assertEqual((r.verdict, len(r.violations), r.checked), ("PASS", 0, 100))

    def test_regression_fails_every_request(self):
        r = verdict(t("regression"))
        self.assertEqual((r.verdict, len(r.violations), r.checked), ("FAIL", 100, 100))

    def test_pulse_is_not_a_wait(self):
        self.assertEqual(verdict(t("pulse-allowed")).verdict, "PASS")

    def test_two_hop_chain_is_caught(self):
        r = verdict(t("chain-hidden"))
        self.assertEqual(r.verdict, "FAIL")
        model = analyze.build(kev.read(t("chain-hidden")))
        chains = [[model.pname(p) for p in c] for c, _ in r.violations[0].waits()]
        self.assertIn(["lh_policy", "lh_audit"], chains)

    def test_multithreaded_server(self):
        self.assertEqual(verdict(t("threads-after")).verdict, "PASS")
        r = verdict(t("threads-before"))
        self.assertEqual((r.verdict, len(r.violations)), ("FAIL", 100))

    def test_slow_audit_after_reply_is_queueing_not_a_violation(self):
        # In the baseline the client often waits in control's queue while control talks to audit.
        # That is reported as queue time, never as a reply-path wait.
        model = analyze.build(kev.read(t("baseline")))
        r = contract.check(model, contract.load(CONTRACT)[0])
        queued = [q for q in r.clean if model.trace.us(q.t_recv - q.t_send) > 500]
        self.assertGreater(len(queued), 0)
        self.assertEqual(r.verdict, "PASS")


class InconclusiveTests(unittest.TestCase):
    def test_truncated_capture(self):
        raw = open(t("regression"), "rb").read()
        tr = kev.read(t("regression"))
        start = raw.index(b"TRACE_HEADER_END::") + 18 + int(tr.header["TRACE_SYSPAGE_LEN"])
        with tempfile.NamedTemporaryFile("wb", suffix=".kev", delete=False) as f:
            f.write(raw[: start + 16 * 300])        # header + only the first 300 events
        r = verdict(f.name)
        os.unlink(f.name)
        self.assertEqual(r.verdict, "INCONCLUSIVE")

    def test_server_not_in_capture(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('[[rule]]\nid="x"\nserver="no_such_server"\nmust_not_wait_on=["lh_audit"]\n')
        r = verdict(t("baseline"), f.name)
        os.unlink(f.name)
        self.assertEqual(r.verdict, "INCONCLUSIVE")
        self.assertIn("no_such_server", r.reason)


class CliTests(unittest.TestCase):
    def test_exit_codes(self):
        self.assertEqual(cli.main(["check", "--contract", CONTRACT, t("baseline")]), 0)
        self.assertEqual(cli.main(["check", "--contract", CONTRACT, t("regression"), "--baseline", t("baseline")]), 1)
        self.assertEqual(cli.main(["check", "--contract", "missing.toml", t("baseline")]), 3)


if __name__ == "__main__":
    unittest.main()


class MapTests(unittest.TestCase):
    def test_map_finds_the_hidden_chain(self):
        from replypath import mapper
        maps = {m.name: m for m in mapper.build_map(analyze.build(kev.read(t("chain-hidden"))))}
        self.assertIn("lh_policy -> lh_audit", maps["lh_control"].waits)

    def test_starter_contract_catches_a_new_wait(self):
        # Freeze the pulse build (control waits on nothing), then the regression must FAIL.
        from replypath import mapper
        maps = mapper.build_map(analyze.build(kev.read(t("pulse-allowed"))))
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write(mapper.starter_toml(maps, "pulse-allowed.kev"))
        rules = [r for r in contract.load(f.name) if r.server == "lh_control"]
        os.unlink(f.name)
        self.assertEqual(rules[0].may_wait_on, [])
        _, res = cli.run_check(rules, t("regression"))
        self.assertEqual(res[0].verdict, "FAIL")
        _, res = cli.run_check(rules, t("pulse-allowed"))
        self.assertEqual(res[0].verdict, "PASS")

    def test_real_system_two_way_wait(self):
        from replypath import mapper
        maps = mapper.build_map(analyze.build(kev.read(t("system-workload"))))
        cyc = [set(c) for c in mapper.cycles(maps)]
        self.assertIn({"procnto-smp-instr", "devb-eide"}, cyc)


class BrakeTests(unittest.TestCase):
    """Brake-by-wire fixture at real-time priorities (pedal 50, ctl 40, recorder 10)."""
    C = os.path.join(HERE, "..", "..", "examples", "brake.toml")

    def v(self, name):
        _, res = cli.run_check(contract.load(self.C), t(name))
        return res[0]

    def test_lab_and_field(self):
        for name, want in [("brake-good", "PASS"), ("brake-bad", "FAIL"), ("brake-after", "PASS"),
                           ("brake-chain", "FAIL"), ("brake-good-3t", "PASS"), ("brake-bad-3t", "FAIL"),
                           ("field-good", "PASS"), ("field-bad", "FAIL")]:
            self.assertEqual(self.v(name).verdict, want, name)

    def test_bad_build_fails_every_request_even_in_the_lab(self):
        r = self.v("brake-bad")
        self.assertEqual(len(r.violations), r.checked)
        self.assertGreaterEqual(r.checked, 190)

    def test_priority_inheritance_is_visible(self):
        m = analyze.build(kev.read(t("brake-bad")))
        r = contract.check(m, contract.load(self.C)[0]).violations[0]
        self.assertEqual(r.priority, 50)                       # pedal
        self.assertEqual(r.server_prio, 50)                    # brake_ctl inherited 50 (own 40)
        rec = r.nested[0].request
        self.assertEqual(rec.server_prio, 50)                  # edr_log inherited 50 (own 10)
        self.assertEqual(m.prio_min.get(rec.server_thread), 10)
