#!/usr/bin/env python3
from .base import Channel

class NetChannel(Channel):
    name = "net"
    kind = "dump"

    def collect(self, adapter, job):
        raise NotImplementedError("net channel is a placeholder (Phase 2)")
