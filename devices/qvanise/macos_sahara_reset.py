"""Use the bench's port-aware macOS enumeration in the stock Sahara reset helper."""
import importlib.util
import sys
from pathlib import Path

from devices.qvanise.adapter import QvaniseAdapter


def main():
    adapter = QvaniseAdapter()
    path = Path(adapter.cfg["tools"]["edl_dir"]) / "sahara_reset.py"
    spec = importlib.util.spec_from_file_location("sahara_reset", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    helper.usb_state = lambda: adapter.identify()["state"]
    return helper.main()


if __name__ == "__main__":
    sys.exit(main())
