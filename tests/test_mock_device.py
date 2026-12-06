#!/usr/bin/env python3
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_adapter():
    path = ROOT / "devices" / "mock" / "adapter.py"
    spec = importlib.util.spec_from_file_location("plugbench_mock_adapter_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def call(base, path, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as response:
        body = response.read().decode()
        return response.status, (json.loads(body) if body.startswith(("{", "[")) else body)


class MockDeviceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.module = load_adapter()
        self.adapter = self.module.MockAdapter(
            workdir=self.root / "runtime" / "devices" / "mock")
        from core.service import Service, serve
        self.service = Service(self.root, {"mock": self.adapter})
        self.server = serve(self.service, "127.0.0.1", 0)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        wrapped = self.root / "wrapped"
        wrapped.mkdir(parents=True)
        self.image = wrapped / "wrapped.img"
        self.image.write_bytes(b"mock")
        (wrapped / "guard-manifest.json").write_text(json.dumps(
            dict(constants=dict(WDT_BARK_MS=30000, WDT_BITE_MS=45000))))
        self.parser = self.root / "parser.py"
        self.parser.write_text("# mock parser")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_discovered_by_loader(self):
        from core.service import load_adapters
        adapters = load_adapters(ROOT)
        self.assertIn("mock", adapters)
        ident = adapters["mock"].identify()
        self.assertEqual(ident["serial"], "MOCK-0001")
        self.assertEqual(ident["vidpid"], "1d6b:0001")

    def test_mock_round_pass_and_tag_landing(self):
        tag = "0xdeadb00c"
        status, body = call(self.base, "/api/devices/mock/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag=tag,
            parser=str(self.parser), expected=dict(markers=["N01BOOT6.id5",
                                                            "thread_continue"]),
            edl_wait_s=30))
        self.assertEqual(status, 200, body)
        job_id = body["job"]["id"]
        status, body = call(self.base, "/api/devices/mock/queue/%s/run" % job_id, "POST",
                            dict(owner="mock-runner"))
        self.assertEqual(status, 200, body)
        job = body["job"]
        self.assertEqual(job["verdict"], "PASS", job)
        self.assertEqual(job["status"], "done")
        tag_dir = self.root / "artifacts" / "mock" / tag
        self.assertTrue((tag_dir / "dump.bin").is_file())
        self.assertTrue((tag_dir / "evidence.json").is_file())
        self.assertTrue((tag_dir / "phase.log").is_file())
        status, entry = call(self.base, "/api/devices/mock/runs/%s" % tag)
        self.assertEqual(status, 200, entry)
        self.assertEqual(entry["verdict"], "PASS")
        status, html = call(self.base, "/runs/%s" % tag)
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)
        self.assertIn("/static/assets/", html)
        # run content is served by the JSON API consumed by the SPA
        self.assertEqual(entry["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main(verbosity=2)
