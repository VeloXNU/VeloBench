# VeloBench

Hardware-in-the-Loop (HIL) testbench for automated, brick-safe mobile device testing (`fastboot boot`-only execution queue, USB port-topology isolation, 7-layer Sahara/EDL recovery, 2 MiB `RAMCON` + USB CDC-ACM log capture, and a React web dashboard).

## Key Features

- **Brick-Safe by Construction**: Strictly enforces `fastboot boot` (never `flash`, `erase`, or `set_active`) and prohibits Firehose (`05c6:9008`) loader uploads.
- **USB Topology Isolation**: Filters devices by physical USB port path (`usb_ports`) + serial so multiple Qualcomm/Android devices on one host never cross-talk.
- **7-Layer Recovery & Auto-Judgement**: Recovers stuck EDL states cleanly via Sahara reset / Guard Watchdog (`30s/45s`) and parses `RAMCON` + USB serial evidence automatically.
- **Environment Compatibility**: Supports `VELOBENCH_URL`, `VELOBENCH_API`, `VELOBENCH_HOST`, `VELOBENCH_EDL_DIR`, `VELOBENCH_HARNESS_DIR` (with backward-compatible fallback to `PLUGBENCH_*`).

## Quickstart

```sh
# 1. Configure your device adapter
cp devices/qvanise/config.example.yaml devices/qvanise/config.yaml
# Edit serial and usb_ports in devices/qvanise/config.yaml

# 2. Run the full offline test suite (no hardware required)
python3 -m unittest discover -s tests -v
python3 -m unittest devices.qvanise.tests -v

# 3. Start the web API + daemon locally
python3 tools/bench-daemon.py
```

## Adding a New Device

Copy `devices/_template/` to `devices/<your_board>/`, fill in your USB VID:PIDs, physical `usb_ports`, and `YOUR_DEVICE_SERIAL`, and keep the mandatory `30s/45s` Guard Watchdog policy intact.

## License

`BSD-2-Clause-Patent` — see [LICENSE](LICENSE).
