# New Device Adapter Template

1. Copy this directory to `devices/<board>/` and rename `config.example.yaml` to `config.yaml`.
2. Fill in `device_id`, `serial`, `vidpid`, and physical `usb_ports` (find them via `ls /sys/bus/usb/devices` on Linux or `ioreg` on macOS).
3. Keep `watchdog.bark_s: 30` and `watchdog.bite_s: 45` and never remove the `forbidden` rules.
4. Implement an adapter subclassing `core.adapter.DeviceAdapter` (see `devices/qvanise/adapter.py` as reference) and add offline mock unit tests.
