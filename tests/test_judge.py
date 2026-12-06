#!/usr/bin/env python3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core import judge


def job(line="B", parser="parser.py", markers=("N01BOOT6.id5", "thread_continue"),
        **kw):
    data = dict(line=line, parser=parser, expected=dict(markers=list(markers)))
    data.update(kw)
    return data


def ev(**kw):
    base = dict(markers={"N01BOOT6.id5": True, "thread_continue": True},
                boot6_id5=1, thread_continue=True, panic=False,
                dump=dict(ok=True, size=2 * 1024 * 1024, sha256="x"))
    base.update(kw)
    return base


class JudgeTests(unittest.TestCase):
    def check(self, verdict, rule, job_kw=None, evidence=None, **kw):
        result = judge.judge(job(**(job_kw or {})), ev() if evidence is None else evidence, **kw)
        self.assertEqual(result["verdict"], verdict, result)
        self.assertEqual(result["rule"], rule, result)
        self.assertTrue(result["reason"])
        return result

    def test_j1_dump_failed(self):
        self.check("ERROR", "J1", evidence=ev(dump=dict(ok=False, size=0)))

    def test_j1_wrong_size(self):
        self.check("ERROR", "J1", evidence=ev(dump=dict(ok=True, size=1024)))

    def test_j1_post_state(self):
        self.check("ERROR", "J1", evidence=ev(), post_state="edl")

    def test_j2_no_parser(self):
        self.check("INCONCLUSIVE", "J2", job_kw=dict(parser=None))

    def test_j2_parser_failed(self):
        self.check("INCONCLUSIVE", "J2", evidence=ev(parser_ok=False))

    def test_j2_no_evidence(self):
        self.check("INCONCLUSIVE", "J2", evidence={})

    def test_j3_pass(self):
        self.check("PASS", "J3")

    def test_j4_none(self):
        self.check("FAIL", "J4", evidence=ev(markers={"N01BOOT6.id5": False,
                                                      "thread_continue": False}))

    def test_j5_partial(self):
        self.check("INCONCLUSIVE", "J5", evidence=ev(markers={"N01BOOT6.id5": True,
                                                              "thread_continue": False}))

    def test_j6_boot6_id5(self):
        self.check("FAIL", "J6", evidence=ev(boot6_id5=0))

    def test_j7_a_line(self):
        self.check("FAIL", "J7", job_kw=dict(line="A", markers=["A3KB"]),
                   evidence=ev(markers={"A3KB": True}, a3={"A3KB": False, "A3BS": False}))

    def test_j8_panic(self):
        self.check("FAIL", "J8", evidence=ev(panic=True))

    def test_log_globs(self):
        pattern = "log:*ready id=?"
        task = job(markers=("thread_continue", pattern))
        task["expected"]["must_absent"] = ["log:*panic*"]
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "usb-kernel.log"

            def check(text, verdict):
                if text is not None:
                    log.write_text(text)
                hits = judge.log_checks(task["expected"], log)
                self.assertEqual(judge.judge(task, ev(), log_hits=hits)["verdict"], verdict)
                return hits

            check(None, "INCONCLUSIVE")
            check("", "INCONCLUSIVE")
            check("ready id=12", "INCONCLUSIVE")
            self.assertEqual(check("first\n[usb] ready id=2", "PASS")[pattern], 2)
            check("ready id=1\npanic!", "FAIL")

    def test_summary(self):
        data = judge.summary(job(), ev(panic=False), dict(post_state="fastboot", edl_delay_s=12))
        self.assertEqual(data["post_state"], "fastboot")
        self.assertEqual(data["edl_delay_s"], 12)
        self.assertEqual(data["dump"]["size"], 2 * 1024 * 1024)
        self.assertFalse(data["panic"])
        self.assertIn("N01BOOT6.id5", data["markers_found"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
