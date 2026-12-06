"""Transfer bench inputs and evidence over the operator's existing SSH connection."""
import os
import re
import shlex
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


class RemoteFiles:
    def __init__(self, base, tag):
        host = urlsplit(base).hostname or ""
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
            raise ValueError("invalid SSH host in PLUGBENCH_URL")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", tag):
            raise ValueError("invalid remote artifact tag")
        self.host = host
        self.root = (os.environ.get("VELOBENCH_REMOTE_ROOT") or os.environ.get("PLUGBENCH_REMOTE_ROOT", "/opt/velobench"))
        if not re.fullmatch(r"/[a-zA-Z0-9_./-]+", self.root):
            raise ValueError("invalid PLUGBENCH_REMOTE_ROOT")
        self.tag = tag
        self.uploaded = None

    def stage(self, image):
        if not Path(image).is_file():
            raise FileNotFoundError(image)
        manifest = Path(image).parent / "guard-manifest.json"
        if not manifest.is_file():
            raise FileNotFoundError(manifest)
        parent = self.root + "/runtime/uploads"
        cmd = "mkdir -p " + shlex.quote(parent) + " && mktemp -d " + shlex.quote(parent + "/job.XXXXXXXX")
        directory = subprocess.check_output(["ssh", "-oBatchMode=yes", self.host, cmd], text=True).strip()
        if not re.fullmatch(re.escape(parent) + r"/job\.[A-Za-z0-9]+", directory):
            raise RuntimeError("unexpected upload directory")
        path = directory + "/boot.img"
        subprocess.run(["rsync", "-a", "--", str(Path(image).resolve()), self.host + ":" + path], check=True)
        subprocess.run(["rsync", "-a", "--", str(manifest.resolve()), self.host + ":" + directory + "/"], check=True)
        self.uploaded = path
        return path

    def release(self):
        if self.uploaded:
            subprocess.run(["ssh", "-oBatchMode=yes", self.host,
                            "rm -f " + shlex.quote(self.uploaded) + " " +
                            shlex.quote(str(Path(self.uploaded).with_name("guard-manifest.json"))) + " && rmdir " +
                            shlex.quote(str(Path(self.uploaded).parent))], check=True)

    def collect(self, root):
        target = Path(root) / "artifacts" / "qvanise" / self.tag
        target.mkdir(parents=True, exist_ok=True)
        subprocess.run(["rsync", "-a", "--", self.host + ":" + self.root + "/artifacts/qvanise/" +
                        self.tag + "/", str(target) + "/"], check=True)
