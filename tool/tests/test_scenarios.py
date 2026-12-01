"""Tests on real QNX 8.0 traces captured on QEMU (examples/traces): the brake-by-wire fixture
at SCHED_FIFO priorities (pedal 50, brake_ctl 40, edr_log 10) and 4 s of stock QNX activity."""
import os
import tempfile
import unittest

from replygate import analyze, cli, contract, kev, mapper

HERE = os.path.dirname(__file__)
TRACES = os.path.join(HERE, "..", "..", "examples", "traces")
BRAKE = os.path.join(HERE, "..", "..", "examples", "brake.toml")


def t(name):
    return os.path.join(TRACES, name + ".kev")


def verdict(name, contract_path=BRAKE):
    _, res = cli.run_check(contract.load(contract_path), name if os.path.isfile(name) else t(name))
    return res[0]


class ReaderTests(unittest.TestCase):
    def test_header_and_names(self):
        tr = kev.read(t("brake-good"))
        self.assertEqual(tr.header["TRACE_SYS_RELEASE"], "8.0.0")
        self.assertGreater(tr.cycles_per_sec, 0)
        names = set(analyze.build(tr).proc_names.values())
        self.assertTrue({"brake_pedal", "brake_ctl", "edr_log"} <= names)

    def test_rejects_non_trace(self):
        with tempfile.NamedTemporaryFile("wb", suffix=".kev", delete=False) as f:
            f.write(b"not a trace")
        with self.assertRaises(ValueError):
            kev.read(f.name)
        os.unlink(f.name)


class VerdictTests(unittest.TestCase):
    def test_lab_and_field(self):
        for name, want in [("brake-good", "PASS"), ("brake-bad", "FAIL"), ("brake-after", "PASS"),
                           ("brake-chain", "FAIL"), ("brake-good-3t", "PASS"), ("brake-bad-3t", "FAIL"),
                           ("field-good", "PASS"), ("field-bad", "FAIL")]:
            self.assertEqual(verdict(name).verdict, want, name)

    def test_bad_build_fails_every_request_even_in_the_lab(self):
        r = verdict("brake-bad")
        self.assertEqual(len(r.violations), r.checked)
        self.assertGreaterEqual(r.checked, 190)

    def test_two_hop_chain_is_followed(self):
        m = analyze.build(kev.read(t("brake-chain")))
        r = contract.check(m, contract.load(BRAKE)[0])
        chains = [[m.pname(p) for p in c] for c, _ in r.violations[0].waits()]
        self.assertIn(["diag_svc", "edr_log"], chains)

    def test_pulse_is_not_a_wait(self):
        self.assertEqual(len(verdict("brake-good").violations), 0)

    def test_call_after_reply_is_queueing_not_a_violation(self):
        m = analyze.build(kev.read(t("brake-after")))
        r = contract.check(m, contract.load(BRAKE)[0])
        self.assertEqual(r.verdict, "PASS")
        self.assertTrue(any(m.trace.us(q.t_recv - q.t_send) > 20 for q in r.clean))

    def test_priority_inheritance_is_visible(self):
        m = analyze.build(kev.read(t("brake-bad")))
        r = contract.check(m, contract.load(BRAKE)[0]).violations[0]
        self.assertEqual(r.priority, 50)                       # pedal
        self.assertEqual(r.server_prio, 50)                    # brake_ctl inherited 50 (own 40)
        rec = r.nested[0].request
        self.assertEqual(rec.server_prio, 50)                  # edr_log inherited 50 (own 10)
        self.assertEqual(m.prio_min.get(rec.server_thread), 10)


class InconclusiveTests(unittest.TestCase):
    def test_truncated_capture(self):
        raw = open(t("brake-bad"), "rb").read()
        tr = kev.read(t("brake-bad"))
        start = raw.index(b"TRACE_HEADER_END::") + 18 + int(tr.header["TRACE_SYSPAGE_LEN"])
        with tempfile.NamedTemporaryFile("wb", suffix=".kev", delete=False) as f:
            f.write(raw[: start + 16 * 300])
        r = verdict(f.name)
        os.unlink(f.name)
        self.assertEqual(r.verdict, "INCONCLUSIVE")

    def test_server_not_in_capture(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('[[rule]]\nid="x"\nserver="no_such_server"\nmust_not_wait_on=["edr_log"]\n')
        r = verdict("brake-good", f.name)
        os.unlink(f.name)
        self.assertEqual(r.verdict, "INCONCLUSIVE")
        self.assertIn("no_such_server", r.reason)


class MapTests(unittest.TestCase):
    def test_map_finds_the_hidden_chain(self):
        maps = {m.name: m for m in mapper.build_map(analyze.build(kev.read(t("brake-chain"))))}
        self.assertIn("diag_svc -> edr_log", maps["brake_ctl"].waits)

    def test_starter_contract_catches_a_new_wait(self):
        maps = mapper.build_map(analyze.build(kev.read(t("brake-good"))))
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write(mapper.starter_toml(maps, "brake-good.kev"))
        rules = [r for r in contract.load(f.name) if r.server == "brake_ctl"]
        os.unlink(f.name)
        self.assertEqual(rules[0].may_wait_on, [])
        self.assertEqual(cli.run_check(rules, t("brake-bad"))[1][0].verdict, "FAIL")
        self.assertEqual(cli.run_check(rules, t("brake-good"))[1][0].verdict, "PASS")

    def test_stock_qnx_two_way_wait(self):
        maps = mapper.build_map(analyze.build(kev.read(t("system-workload"))))
        self.assertIn({"procnto-smp-instr", "devb-eide"}, [set(c) for c in mapper.cycles(maps)])


class CliTests(unittest.TestCase):
    def test_exit_codes(self):
        self.assertEqual(cli.main(["check", "--contract", BRAKE, t("brake-good")]), 0)
        self.assertEqual(cli.main(["check", "--contract", BRAKE, t("brake-bad"), "--baseline", t("brake-good")]), 1)
        self.assertEqual(cli.main(["check", "--contract", "missing.toml", t("brake-good")]), 3)


if __name__ == "__main__":
    unittest.main()
