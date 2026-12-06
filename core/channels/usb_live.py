#!/usr/bin/env python3
from .base import Channel

class UsbLiveChannel(Channel):
    name = "usb_live"
    kind = "log"

    def collect(self, adapter, job):
        raise NotImplementedError("usb_live channel is a placeholder (Phase 2)")
