#!/usr/bin/env python3
"""One-command mock-device E2E demo (no hardware, safe alongside qvanise).

Runs enqueue -> mock round (boot/EDL/synthetic 2MiB RAMCON/judge) -> tag index, and prints
the verdict, summary, artifacts and unified run_tag directory.

    python3 tools/mock_demo.py
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
RUN_TAG = "0x6d6f636b"


def load_mock():
    path = ROOT / "devices" / "mock" / "adapter.py"
    spec = importlib.util.spec_from_file_location("plugbench_mock_adapter", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.make_adapter(path.parent)


def call(base: str, path: str, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as response:
        body = response.read().decode()
        return response.status, (json.loads(body) if body.startswith(("{", "[")) else body)


def main() -> int:
    from core.service import Service, serve

    demo = ROOT / "runtime" / "mock-demo"
    wrapped = demo / "wrapped"
    wrapped.mkdir(parents=True, exist_ok=True)
    image = wrapped / "wrapped.img"
    image.write_bytes(b"mock wrapped image")
    (wrapped / "guard-manifest.json").write_text(json.dumps(
        dict(constants=dict(WDT_BARK_MS=30000, WDT_BITE_MS=45000))))
    parser = demo / "parser.py"
    parser.write_text("# mock parser marker\n")

    adapter = load_mock()
    service = Service(ROOT, {"mock": adapter})
    server = serve(service, "127.0.0.1", 0)
    port = server.server_address[1]
    base = "http://127.0.0.1:%d" % port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, body = call(base, "/api/devices/mock/queue/enqueue", "POST", dict(
            line="B", agent="mock-demo", source="tools/mock_demo.py",
            question="does the mock round pass?", goal="mock E2E",
            image=str(image), run_tag=RUN_TAG, parser=str(parser),
            expected=dict(markers=["N01BOOT6.id5", "thread_continue"]),
            edl_wait_s=30, priority=20))
        if status != 200:
            print("enqueue failed:", body)
            return 1
        job_id = body["job"]["id"]
        status, body = call(base, "/api/devices/mock/queue/%s/run" % job_id, "POST",
                            dict(owner="mock-runner"))
        if status != 200:
            print("run failed:", body)
            return 1
        job = body["job"]
        status, entry = call(base, "/api/devices/mock/runs/%s" % RUN_TAG)
        print("job_id    :", job_id)
        print("run_tag   :", RUN_TAG)
        print("status    :", job.get("status"))
        print("verdict   :", job.get("verdict"))
        print("reason    :", job.get("reason"))
        print("summary   :", json.dumps(job.get("summary"), ensure_ascii=False))
        print("artifacts :")
        for art in job.get("artifacts") or []:
            print("  -", art.get("name"), art.get("kind"), art.get("size"), art.get("path"))
        print("tag index :", "OK" if status == 200 else "MISSING")
        print("tag dir   :", str(ROOT / "artifacts" / "mock" / RUN_TAG))
        print("run page  : %s/runs/%s" % (base, RUN_TAG))
        return 0 if job.get("verdict") == "PASS" else 1
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
