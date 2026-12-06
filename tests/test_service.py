#!/usr/bin/env python3
import hashlib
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
            parsed = json.loads(body)
        except ValueError:
            parsed = {"error": body}
        return exc.code, parsed


def call_raw(base, path):
    req = urllib.request.Request(base + path)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type", "")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wrapped = self.root / "evidence" / "wrapped"
        wrapped.mkdir(parents=True)
        self.image = wrapped / "wrapped.img"
        self.image.write_bytes(b"image")
        (wrapped / "guard-manifest.json").write_text(json.dumps(
            dict(constants=dict(WDT_BARK_MS=30000, WDT_BITE_MS=45000))))
        self.a = MockAdapter("mockA", "SERIAL-A", "1:1")
        self.b = MockAdapter("mockB", "SERIAL-B", "1:2")
        self.service = Service(self.root, {"mockA": self.a, "mockB": self.b})
        for dev in ("mockA", "mockB"):
            self.service.state_store(dev).write("fastboot", event="test-setup")
        self.server = serve(self.service, "127.0.0.1", 0)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_devices_and_isolation(self):
        status, body = call(self.base, "/api/devices")
        self.assertEqual(status, 200)
        self.assertEqual({d["device_id"] for d in body}, {"mockA", "mockB"})
        status, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe01"))
        self.assertEqual(status, 200, body)
        job_id = body["job"]["id"]
        _, qa = call(self.base, "/api/devices/mockA/queue")
        _, qb = call(self.base, "/api/devices/mockB/queue")
        self.assertEqual(len(qa["jobs"]), 1)
        self.assertEqual(qb["jobs"], [])
        status, _ = call(self.base, "/api/devices/mockB/queue/%s" % job_id)
        self.assertEqual(status, 404)

    def test_dashboard_summaries_keep_full_detail_and_accept_string_events(self):
        job = self.service.enqueue("mockA", dict(image=str(self.image), run_tag="0xdeadbe09",
                                                expected={"markers": ["boot"]}))
        self.assertEqual(call(self.base, "/api/devices?view=list")[0], 200)
        _, view = call(self.base, "/api/devices/mockA?view=list")
        row, = view["queue"]["jobs"]
        self.assertEqual((row["id"], row["marker_count"]), (job["id"], 1))
        self.assertNotIn("image", row)
        _, detail = call(self.base, "/api/devices/mockA/queue/" + job["id"])
        self.assertEqual(detail["job"]["image"], str(self.image))
        self.assertEqual(detail["job"]["expected"]["markers"], ["boot"])

    def test_low_battery_rejects_new_jobs_until_next_valid_sample(self):
        path = self.root / "runtime/telemetry/mockA.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(line="B", agent="t", image=str(self.image), run_tag="0xdeadbe05")
        path.write_text('{"battery":{"level":4},"at":10}\n{"battery":{},"at":11}\n')
        url = "/api/devices/mockA/queue/enqueue"
        status, body = call(self.base, url, "POST", payload)
        self.assertEqual(status, 409)
        self.assertEqual(body["detail"]["battery"]["at"], 10)
        self.assertEqual(self.service.queue("mockA").list()["jobs"], [])
        self.assertEqual(call(self.base, url.replace("mockA", "mockB"), "POST", payload)[0], 200)
        with path.open("a") as stream:
            stream.write('{"battery":{"level":5},"at":12}\n')
        self.assertEqual(call(self.base, url, "POST", payload)[0], 200)

    def test_low_battery_holds_pending_and_allows_running_heartbeat(self):
        def enqueue(tag):
            _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST",
                           dict(line="B", agent="t", image=str(self.image), run_tag=tag))
            return "/api/devices/mockA/queue/" + body["job"]["id"]

        running = enqueue("0xdeadbe06")
        pending = enqueue("0xdeadbe07")
        owner = dict(owner="worker")
        self.assertEqual(call(self.base, running + "/claim", "POST", owner)[0], 200)
        hist = self.root / "runtime/telemetry/mockA.jsonl"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text('{"battery":{"level":4}}\n')
        self.assertEqual(call(self.base, running + "/heartbeat", "POST", owner)[0], 200)
        for action in ("/claim", "/run"):
            status, body = call(self.base, pending + action, "POST", owner)
            self.assertEqual(status, 409)
            self.assertEqual(body["detail"]["reason"], "low_battery")
        self.assertEqual(call(self.base, running + "/result", "POST",
                              dict(**owner, status="done", result={}))[0], 200)
        self.assertEqual(call(self.base, pending + "/claim", "POST", owner)[0], 409)
        self.assertEqual(self.service.queue("mockA").get(pending.split("/")[-1])["status"], "pending")
        with hist.open("a") as stream:
            stream.write('{"battery":{"level":5}}\n')
        self.assertEqual(call(self.base, pending + "/claim", "POST", owner)[0], 200)

    def test_identity_mismatch_409(self):
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe02"))
        job_id = body["job"]["id"]
        self.a.serial = "SERIAL-CHANGED"
        status, body = call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id,
                            "POST", dict(owner="w"))
        self.assertEqual(status, 409, body)
        self.assertIn("identity_mismatch", body["error"])

    def test_dynamic_adapter_discovery(self):
        from core.service import load_adapters
        devices = self.root / "devices" / "mockZ"
        devices.mkdir(parents=True)
        (devices / "adapter.py").write_text(
            "from tests.mock_adapter import MockAdapter\n"
            "class ZAdapter(MockAdapter):\n"
            "    def __init__(self, workdir=None):\n"
            "        super().__init__('mockZ', 'SERIAL-Z', '9:9')\n")
        adapters = load_adapters(self.root)
        self.assertIn("mockZ", adapters)
        self.assertEqual(adapters["mockZ"].identify()["serial"], "SERIAL-Z")

    def test_round_with_mock_adapter(self):
        parser = self.root / "parser.py"
        parser.write_text("# parser stub")
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe03",
            parser=str(parser), expected=dict(markers=["N01BOOT6.id5", "thread_continue"])))
        job_id = body["job"]["id"]
        status, body = call(self.base, "/api/devices/mockA/queue/%s/run" % job_id,
                            "POST", dict(owner="runner"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["verdict"], "PASS")
        self.assertEqual(body["job"]["status"], "done")
        self.assertIsNone(self.service.queue("mockA").lock_info())

    def test_state_event_api(self):
        status, body = call(self.base, "/api/devices/mockA/state", "PUT", dict(
            state="fastboot", event="usb_attached", action="auto_reset_fastboot",
            vidpid="18d1:d00d", serial="SERIAL-A", at="2026-11-30T09:00:00+0800",
            source="worker"))
        self.assertEqual(status, 200, body)
        state = body["state"]
        self.assertEqual(state["state"], "fastboot")
        self.assertEqual(state["vidpid"], "18d1:d00d")
        self.assertEqual(state["last_action"], "auto_reset_fastboot")
        status, body = call(self.base, "/api/devices/mockA/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"]["state"], "fastboot")
        self.assertTrue(any(e["event"] == "usb_attached" for e in body["state"]["events"]))
        status, body = call(self.base, "/api/devices/mockA/state", "PUT",
                            dict(state="bogus"))
        self.assertEqual(status, 409, body)

    def test_claim_identity_only_state_ignored(self):
        # thin service: device state events do not gate claim, only identity does
        self.service.state_store("mockA").write("edl", event="reported")
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe04"))
        job_id = body["job"]["id"]
        status, body = call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id,
                            "POST", dict(owner="w"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["status"], "running")

    def test_needs_physical_ui_alert(self):
        self.service.state_store("mockA").write("needs_physical", event="manual needed")
        # HTML routes serve the SPA shell; the alert itself is rendered from the API.
        status, html = call(self.base, "/devices/mockA")
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)
        self.assertIn("/static/assets/", html)
        status, snapshot = call(self.base, "/api/devices/mockA")
        self.assertEqual(status, 200, snapshot)
        self.assertEqual(snapshot["state_snapshot"]["state"], "needs_physical")
        self.assertTrue(snapshot["state_snapshot"]["needs_physical"])

    def test_orphan_dump_field(self):
        parser = self.root / "parser.py"
        parser.write_text("# parser stub")
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe08",
            parser=str(parser)))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id, "POST", dict(owner="w"))
        _, body = call(self.base, "/api/devices/mockA/queue/%s/result" % job_id, "POST", dict(
            owner="w", status="done", result=dict(
                post_state="fastboot", edl_delay_s=12,
                dump=dict(ok=True, size=2 * 1024 * 1024, sha256="abc"),
                parser_ok=True,
                evidence=dict(markers={"N01BOOT6.id5": True, "thread_continue": True},
                              boot6_id5=1, thread_continue=True, panic=False),
                orphan_dump=dict(path="runtime/devices/mockA/jobs/x/RAMCON.BIN",
                                 sha256="def", reason="stale EDL dump"))))
        self.assertEqual(body["job"]["orphan_dump"]["sha256"], "def")
        _, detail = call(self.base, "/api/devices/mockA/queue/%s" % job_id)
        self.assertEqual(detail["job"]["orphan_dump"]["reason"], "stale EDL dump")

    def _result_with_artifact(self, tag, run_tag_in_result=None):
        parser = self.root / "parser.py"
        parser.write_text("# parser stub")
        raw = self.root / "runtime" / "raw.bin"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(b"z" * 64)
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag=tag,
            parser=str(parser), expected=dict(markers=["N01BOOT6.id5", "thread_continue"])))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id, "POST", dict(owner="w"))
        result = dict(post_state="fastboot", edl_delay_s=10,
                      dump=dict(ok=True, size=2 * 1024 * 1024, sha256="abc"),
                      parser_ok=True,
                      evidence=dict(markers={"N01BOOT6.id5": True, "thread_continue": True},
                                    boot6_id5=1, thread_continue=True, panic=False),
                      artifacts=[str(raw.relative_to(self.root))])
        if run_tag_in_result:
            result["run_tag"] = run_tag_in_result
        status, body = call(self.base, "/api/devices/mockA/queue/%s/result" % job_id,
                            "POST", dict(owner="w", status="done", result=result))
        return job_id, status, body

    def test_job_phase_detail_roundtrip(self):
        """Executor phase detail must survive the service API and reach the SPA."""
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe30"))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id, "POST", dict(owner="w"))
        phases = [
            dict(phase="state", at="2026-11-30T13:00:00+0800", state="fastboot",
                 vidpid="1:1", serial="SERIAL-A"),
            dict(phase="claimed", owner="w", attempt=1),
            dict(phase="trigger", at="2026-11-30T13:00:59+0800", state="edl",
                 waited_s=59),
        ]
        status, body = call(self.base, "/api/devices/mockA/queue/%s/state" % job_id,
                            "POST", dict(owner="w", phases=phases))
        self.assertEqual(status, 200, body)
        status, detail = call(self.base, "/api/devices/mockA/queue/%s" % job_id)
        self.assertEqual(status, 200, detail)
        stored = detail["job"]["phases"]
        state = [p for p in stored if p["phase"] == "state"]
        self.assertTrue(any(p.get("state") == "fastboot" and p.get("vidpid") == "1:1"
                            and p.get("serial") == "SERIAL-A" for p in state), stored)
        claimed = [p for p in stored if p["phase"] == "claimed"]
        self.assertTrue(any(p.get("owner") == "w" and p.get("attempt") == 1
                            for p in claimed), stored)
        trigger = [p for p in stored if p["phase"] == "trigger"]
        self.assertTrue(any(p.get("state") == "edl" and p.get("waited_s") == 59
                            for p in trigger), stored)
        # the SPA renders this JSON; the HTML route only has to serve the shell
        status, html = call(self.base, "/devices/mockA")
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)
        self.assertIn("/static/assets/", html)

    def test_camera_frames_and_images(self):
        """Camera archive API: sorted frame list + image/jpeg serving + path safety."""
        tag = "0xdeadbe40"
        camera = self.root / "artifacts" / "mockA" / tag / "camera"
        camera.mkdir(parents=True)
        jpg_a = b"\xff\xd8\xff\xe0" + b"frame-a" + b"\xff\xd9"
        jpg_b = b"\xff\xd8\xff\xe0" + b"frame-b" + b"\xff\xd9"
        (camera / "frame-2000.jpg").write_bytes(jpg_b)
        (camera / "frame-1000.jpg").write_bytes(jpg_a)
        (camera / "not-a-frame.txt").write_text("ignore me")
        (camera / "index.json").write_text(json.dumps([
            dict(at=2000, file="frame-2000.jpg", bytes=len(jpg_b)),
            dict(at=1000, file="frame-1000.jpg", bytes=len(jpg_a)),
            dict(at=1500, file="missing.jpg", bytes=1),
        ]))

        status, body = call(self.base, "/api/devices/mockA/runs/%s/camera" % tag)
        self.assertEqual(status, 200, body)
        self.assertEqual([frame["file"] for frame in body["frames"]],
                         ["frame-1000.jpg", "frame-2000.jpg"])
        self.assertEqual([frame["at"] for frame in body["frames"]], [1000, 2000])
        for frame in body["frames"]:
            self.assertEqual(frame["url"], "/camera/mockA/%s/%s" % (tag, frame["file"]))
            raw_status, data, kind = call_raw(self.base, frame["url"])
            self.assertEqual(raw_status, 200)
            self.assertEqual(kind, "image/jpeg")
            self.assertEqual(data, (camera / frame["file"]).read_bytes())

        # no index.json -> empty list (UI renders the compact empty state)
        status, body = call(self.base, "/api/devices/mockA/runs/0xdeadbe41/camera")
        self.assertEqual(status, 200)
        self.assertEqual(body["frames"], [])
        self.assertEqual(body["count"], 0)

        # path traversal / non-image / unknown device are rejected
        for path in ("/camera/mockA/%s/..%%2Fsecret.jpg" % tag,
                     "/camera/mockA/%s/not-a-frame.txt" % tag,
                     "/camera/nope/%s/frame-1000.jpg" % tag,
                     "/api/devices/nope/runs/%s/camera" % tag,
                     "/api/devices/mockA/runs/..%%2Fx/camera"):
            status, _ = call(self.base, path)
            self.assertEqual(status, 404, path)

    def test_in_progress_run_fallback(self):
        """A running job's run_tag is reachable before its tag is archived."""
        tag = "0xdeadbe50"
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag=tag))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id,
             "POST", dict(owner="w"))

        status, entry = call(self.base, "/api/devices/mockA/runs/%s" % tag)
        self.assertEqual(status, 200, entry)
        self.assertTrue(entry["in_progress"])
        self.assertIsNone(entry["verdict"])
        self.assertEqual(entry["device_id"], "mockA")
        self.assertEqual(entry["job_id"], job_id)
        self.assertEqual(entry["artifacts"], [])
        self.assertIn("phases", entry)

        status, body = call(self.base, "/api/runs?tag=%s" % tag)
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["runs"]), 1)
        self.assertTrue(body["runs"][0]["in_progress"])

        # HTML route always returns the SPA shell, even for a not-yet-archived tag
        status, html = call(self.base, "/runs/%s" % tag)
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)
        self.assertIn("/static/assets/", html)
        status, html = call(self.base, "/runs/0xdoesnotexist")
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)

        # an unknown tag still 404s on the device-scoped JSON API
        status, _ = call(self.base, "/api/devices/mockA/runs/0xdoesnotexist")
        self.assertEqual(status, 404)

    def test_finished_job_clears_step(self):
        """Finished jobs must never expose step/step_label (stale 'dump 中' bug)."""
        tag = "0xdeadbe60"
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag=tag))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id,
             "POST", dict(owner="w"))

        _, queue = call(self.base, "/api/devices/mockA/queue")
        running = [job for job in queue["jobs"] if job["id"] == job_id][0]
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["step"], "pushing_image")

        # simulate a stale persisted step from an older build
        job = self.service.queue("mockA").get(job_id)
        job["step"] = "dumping"
        job["step_label"] = "dump 中"
        self.service.queue("mockA")._save()

        call(self.base, "/api/devices/mockA/queue/%s/result" % job_id, "POST", dict(
            owner="w", status="done", result=dict(
                post_state="fastboot", edl_delay_s=12,
                dump=dict(ok=True, size=2 * 1024 * 1024, sha256="c" * 64),
                evidence=dict(markers={"N01BOOT6.id5": True, "thread_continue": True},
                              boot6_id5=1, thread_continue=True, panic=False))))

        stored = self.service.queue("mockA").get(job_id)
        self.assertNotEqual(stored["status"], "running")
        self.assertNotIn("step", stored)
        self.assertNotIn("step_label", stored)

        _, queue = call(self.base, "/api/devices/mockA/queue")
        finished = [job for job in queue["jobs"] if job["id"] == job_id][0]
        self.assertNotIn("step", finished)
        self.assertNotIn("step_label", finished)
        _, detail = call(self.base, "/api/devices/mockA/queue/%s" % job_id)
        self.assertNotIn("step", detail["job"])
        self.assertNotIn("step_label", detail["job"])

    def test_active_query(self):
        status, body = call(self.base, "/api/devices/mockA/active")
        self.assertEqual(status, 200)
        self.assertIsNone(body["job_id"])
        self.assertFalse(body["waiting_for_dump"])
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe12"))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id, "POST", dict(owner="w"))
        _, active = call(self.base, "/api/devices/mockA/active")
        self.assertEqual(active["job_id"], job_id)
        self.assertEqual(active["lock_owner"], "w")
        self.assertTrue(active["fresh"])
        self.assertEqual(active["step"], "pushing_image")
        self.assertEqual(active["step_label"], "推镜像")
        # waiting_for_dump is only true while the device is actually in an EDL state
        self.assertFalse(active["waiting_for_dump"])
        call(self.base, "/api/devices/mockA/state", "PUT", dict(state="edl", event="edl", job_id=job_id))
        _, active = call(self.base, "/api/devices/mockA/active")
        self.assertTrue(active["waiting_for_dump"])
        self.assertEqual(active["step"], "dumping")
        self.assertEqual(active["step_label"], "dump 中")
        self.assertEqual(active["run_tag"], "0xdeadbe12")
        # SPA shell only; active round content comes from /api/devices/<id>/active above.
        status, html = call(self.base, "/devices/mockA")
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)

    def test_active_step_derivation(self):
        """Active step follows phases + adapter state vocabulary (no hard-coded names)."""
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe31"))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id,
             "POST", dict(owner="w"))

        _, active = call(self.base, "/api/devices/mockA/active")
        self.assertEqual((active["step"], active["step_label"]),
                         ("pushing_image", "推镜像"))

        call(self.base, "/api/devices/mockA/queue/%s/state" % job_id, "POST", dict(
            owner="w", phases=[dict(phase="boot", ok=True, duration_s=1.2)]))
        _, active = call(self.base, "/api/devices/mockA/active")
        self.assertEqual(active["step"], "waiting_edl")
        self.assertEqual(active["step_label"], "等 EDL")
        self.assertFalse(active["waiting_for_dump"])

        call(self.base, "/api/devices/mockA/state", "PUT",
             dict(state="edl", event="edl", job_id=job_id))
        _, active = call(self.base, "/api/devices/mockA/active")
        self.assertEqual(active["step"], "dumping")
        self.assertTrue(active["waiting_for_dump"])

        call(self.base, "/api/devices/mockA/queue/%s/state" % job_id, "POST", dict(
            owner="w", phases=[dict(phase="edl_dump", sha256="a" * 64,
                                    size=2 * 1024 * 1024, duration_s=2.0)]))
        call(self.base, "/api/devices/mockA/state", "PUT",
             dict(state="fastboot", event="usb_attached", job_id=job_id))
        _, active = call(self.base, "/api/devices/mockA/active")
        self.assertEqual(active["step"], "resetting_android")
        self.assertEqual(active["step_label"], "复位回 Android")
        self.assertFalse(active["waiting_for_dump"])

        # job rows carry the same derived step for the task list UI
        _, queue = call(self.base, "/api/devices/mockA/queue")
        row = [job for job in queue["jobs"] if job["id"] == job_id][0]
        self.assertEqual(row["step"], "resetting_android")
        self.assertEqual(row["step_label"], "复位回 Android")

    def test_edl_worker_events_and_fields(self):
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe20"))
        job_id = body["job"]["id"]
        call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id, "POST", dict(owner="w"))
        status, body = call(self.base, "/api/devices/mockA/state", "PUT", dict(
            state="edl", event="dump_done", action="edl_dump", job_id=job_id,
            detail=dict(size=2 * 1024 * 1024, sha256="d" * 64, duration_s=3.5)))
        self.assertEqual(status, 200, body)
        status, body = call(self.base, "/api/devices/mockA/state", "PUT", dict(
            state="android", event="reset_done", action="reset_android", job_id=job_id,
            detail=dict(result="ok", duration_s=1.2)))
        self.assertEqual(status, 200, body)
        _, detail = call(self.base, "/api/devices/mockA/queue/%s" % job_id)
        job = detail["job"]
        self.assertEqual(job["dump_attempts"], 1)
        self.assertEqual(job["reset_attempts"], 1)
        self.assertEqual(job["reset_target"], "android")
        self.assertEqual(job["last_dump"]["sha256"], "d" * 64)
        self.assertIn("edl_dump", [p["phase"] for p in job["phases"]])
        self.assertIn("reset_android", [p["phase"] for p in job["phases"]])
        status, html = call(self.base, "/devices/mockA")
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)
        self.assertIn("/static/assets/", html)
        # EDL detail is surfaced through the job/detail API consumed by the SPA.
        self.assertEqual(detail["job"]["last_dump"]["sha256"], "d" * 64)

    def test_needs_physical_blocks_claim(self):
        self.service.state_store("mockA").write("needs_physical", event="manual")
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe21"))
        job_id = body["job"]["id"]
        status, body = call(self.base, "/api/devices/mockA/queue/%s/claim" % job_id,
                            "POST", dict(owner="w"))
        self.assertEqual(status, 409, body)
        self.assertIn("needs_physical", body["error"])
        self.assertTrue(self.service.queue("mockA").list()["paused"])

    def test_tag_index_and_query(self):
        tag = "0xdeadbe10"
        job_id, status, body = self._result_with_artifact(tag)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["verdict"], "PASS")
        status, entry = call(self.base, "/api/devices/mockA/runs/%s" % tag)
        self.assertEqual(status, 200, entry)
        names = {a["name"] for a in entry["artifacts"]}
        self.assertIn("dump.bin", names)
        self.assertIn("evidence.json", names)
        self.assertIn("phase.log", names)
        status, runs = call(self.base, "/api/runs?tag=%s" % tag)
        self.assertEqual(status, 200)
        self.assertEqual(len(runs["runs"]), 1)
        status, html = call(self.base, "/runs/%s" % tag)
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)
        self.assertIn("/static/assets/", html)
        # verdict/reason are served by the run API consumed by the SPA
        self.assertEqual(entry["verdict"], "PASS")
        self.assertTrue(entry["job_id"])

    def test_tag_mismatch_inconclusive(self):
        job_id, status, body = self._result_with_artifact("0xdeadbe11",
                                                          run_tag_in_result="0xdeadbeff")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["verdict"], "INCONCLUSIVE")
        self.assertTrue(body["job"]["tag_mismatch"])
        self.assertIn("T1", body["job"]["reason"])
        status, html = call(self.base, "/runs/0xdeadbeff")
        self.assertEqual(status, 200)
        self.assertIn('id="root"', html)
        status, entry = call(self.base, "/api/devices/mockA/runs/0xdeadbeff")
        self.assertEqual(status, 200, entry)
        self.assertTrue(entry["tag_mismatch"])
        self.assertEqual(entry["verdict"], "INCONCLUSIVE")

    def test_window_missed_retry_then_fail(self):
        self.a.wait_trigger = lambda deadline: dict(ok=False, state="absent")
        parser = self.root / "parser.py"
        parser.write_text("# parser stub")
        _, body = call(self.base, "/api/devices/mockA/queue/enqueue", "POST", dict(
            line="B", agent="t", image=str(self.image), run_tag="0xdeadbe07",
            parser=str(parser), expected=dict(markers=["N01BOOT6.id5", "thread_continue"])))
        job_id = body["job"]["id"]
        status, body = call(self.base, "/api/devices/mockA/queue/%s/run" % job_id,
                            "POST", dict(owner="runner"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["verdict"], "INCONCLUSIVE")
        self.assertEqual(body["job"]["status"], "pending")
        self.assertEqual(body["job"]["attempts"], 1)
        status, body = call(self.base, "/api/devices/mockA/queue/%s/run" % job_id,
                            "POST", dict(owner="runner"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job"]["verdict"], "INCONCLUSIVE")
        self.assertEqual(body["job"]["status"], "failed")
        self.assertEqual(body["job"]["attempts"], 2)

    def test_ui_renders(self):
        status, body = call(self.base, "/")
        self.assertEqual(status, 200)
        self.assertIn("plugbench", body)
        self.assertIn('id="root"', body)
        self.assertIn("/static/assets/", body)
        status, body = call(self.base, "/devices/mockA")
        self.assertEqual(status, 200)
        self.assertIn('id="root"', body)
        # the data itself is served by the JSON API
        status, devices = call(self.base, "/api/devices")
        self.assertEqual(status, 200)
        self.assertEqual({d["device_id"] for d in devices}, {"mockA", "mockB"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
