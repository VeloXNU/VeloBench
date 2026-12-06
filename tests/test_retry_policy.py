#!/usr/bin/env python3
"""Bounded EDL retry policy (server-side, API only; no HTML assertions).

worker contract: dump <=2 (session alive only), reset->android <=3 (3-5s apart),
wait autoreset <=180s, consecutive 2 rounds same-stage failure -> needs_physical/breaker.
"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from core.service import Service, serve
from tests.mock_adapter import MockAdapter


def call(base, path, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            body = response.read().decode()
            return response.status, (json.loads(body) if body.startswith(("{", "[")) else body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"error": body}


class RetryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wrapped = self.root / "wrapped"
        wrapped.mkdir(parents=True)
        self.image = wrapped / "wrapped.img"
        self.image.write_bytes(b"image")
        (wrapped / "guard-manifest.json").write_text(json.dumps(
            dict(constants=dict(WDT_BARK_MS=30000, WDT_BITE_MS=45000))))
        self.adapter = MockAdapter("mockA", "SERIAL-A", "1:1")
        self.service = Service(self.root, {"mockA": self.adapter})
        self.service.state_store("mockA").write("fastboot", event="setup")
        self.server = serve(self.service, "127.0.0.1", 0)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def make_job(self, tag):
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag=tag))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id, "POST",
             dict(owner="worker"))
        return job_id

    def state(self, payload):
        return call(self.base, "/api/devices/mockA/state", "PUT", payload)

    def job(self, job_id):
        _, detail = call(self.base, "/api/devices/mockA/queue/%s" % job_id)
        return detail["job"]

    def test_session_error_does_not_retry(self):
        job_id = self.make_job("0xdeadb101")
        status, body = self.state(dict(state="edl", action="edl_dump_error", job_id=job_id,
                                       detail=dict(session_alive=False,
                                                   error="Sahara error")))
        self.assertEqual(status, 200, body)
        job = self.job(job_id)
        self.assertEqual(job["dump_attempts"], 0)
        self.assertTrue(any(e.get("action") == "edl_dump_error"
                            for e in job["recovery_events"]))

    def test_second_dump_success(self):
        job_id = self.make_job("0xdeadb102")
        self.state(dict(state="edl", action="edl_dump", job_id=job_id,
                        detail=dict(attempt=1, error="timeout")))
        self.state(dict(state="edl", action="edl_dump", job_id=job_id,
                        detail=dict(attempt=2, size=2 * 1024 * 1024,
                                    sha256="d" * 64, duration_s=4.0)))
        job = self.job(job_id)
        self.assertEqual(job["dump_attempts"], 2)
        self.assertEqual(job["last_dump"]["sha256"], "d" * 64)

    def test_third_reset_success(self):
        job_id = self.make_job("0xdeadb103")
        for attempt in (1, 2):
            self.state(dict(state="edl", action="reset_android", job_id=job_id,
                            detail=dict(attempt=attempt, result="fail")))
        self.state(dict(state="android", action="reset_android", job_id=job_id,
                        detail=dict(attempt=3, result="ok", duration_s=4.2)))
        job = self.job(job_id)
        self.assertEqual(job["reset_attempts"], 3)
        self.assertEqual(job["last_reset"]["result"], "ok")

    def test_autoreset_recovery(self):
        job_id = self.make_job("0xdeadb104")
        self.state(dict(state="absent", action="autoreset_wait", job_id=job_id,
                        detail=dict(duration_s=180)))
        self.state(dict(state="fastboot", action="reset_android", job_id=job_id,
                        detail=dict(attempt=1, result="ok")))
        job = self.job(job_id)
        self.assertEqual(job["autoreset_wait_s"], 180)
        self.assertTrue(any(e.get("action") == "autoreset_wait"
                            for e in job["recovery_events"]))

    def test_breaker_trips_needs_physical_and_blocks_claim(self):
        first = self.make_job("0xdeadb105")
        status, body = self.state(dict(state="needs_physical", action="breaker_tripped",
                                       job_id=first, needs_physical=True,
                                       detail=dict(stage="edl_dump", rounds=2)))
        self.assertEqual(status, 200, body)
        job = self.job(first)
        self.assertTrue(job["breaker_tripped"])
        self.assertTrue(job["needs_physical"])
        self.assertTrue(self.service.queue("mockA").list()["paused"])
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadb106"))
        second = body["job"]["id"]
        status, body = call(self.base, "/api/devices/mockA/queue/%s/claim" % second,
                            "POST", dict(owner="worker"))
        self.assertEqual(status, 409, body)
        self.assertIn("needs_physical", body["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
