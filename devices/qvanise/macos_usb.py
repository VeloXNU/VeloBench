"""Read macOS USB identities and their attached serial clients from IORegistry."""
import plistlib


def devices(xml):
    # ioreg emits no plist if there are no matching USB devices.
    roots = plistlib.loads(xml.encode()) if xml.strip() else []
    entries = {}

    def visit(node, device=None):
        if "bInterfaceNumber" not in node and all(key in node for key in ("idVendor", "idProduct", "locationID")):
            location = "0x%08x" % node["locationID"]
            device = entries.setdefault(location, dict(
                vidpid="%04x:%04x" % (node["idVendor"], node["idProduct"]),
                node=location, busnum=None, devnum=node.get("USB Address"),
                serial=node.get("USB Serial Number"), tty=None))
        tty = node.get("IOCalloutDevice")
        if device and isinstance(tty, str) and tty.startswith("/dev/cu.usbmodem"):
            device["tty"] = tty
        for child in node.get("IORegistryEntryChildren", []):
            visit(child, device)

    for root in roots:
        visit(root)
    return list(entries.values())
