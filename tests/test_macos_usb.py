import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devices.qvanise.adapter import QvaniseAdapter


class MacUsbTest(unittest.TestCase):
    def test_device_port_is_reused_for_anonymous_modes(self):
        adapter = QvaniseAdapter()
        adapter.macos = True
        node = dict(idVendor=0x19d2, idProduct=0x1352, locationID=32)
        other = dict(idVendor=0x05c6, idProduct=0x9008, locationID=33)
        adapter._run = lambda *a, **k: (0, plistlib.dumps([other, node]).decode())
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, PLUGBENCH_MAC_USB_PORTS=""):
            adapter._mac_port_file = lambda: Path(tmp) / "port"
            self.assertEqual(adapter.identify()["state"], "absent")
            node["USB Serial Number"] = adapter.serial
            self.assertEqual(adapter.identify()["state"], "android")
            node.pop("USB Serial Number")
            node.update(idVendor=0x1209, idProduct=0x316d, IORegistryEntryChildren=[
                {"IORegistryEntryChildren": [{"IOCalloutDevice": "/dev/cu.usbmodem123"}]}])
            self.assertEqual(adapter.identify()["tty"], "/dev/cu.usbmodem123")
            node.update(idVendor=0x19d2, idProduct=0x0112)
            self.assertEqual(adapter.identify()["state"], "edl")
