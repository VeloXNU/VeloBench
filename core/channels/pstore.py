#!/usr/bin/env python3
from .base import Channel

class PstoreChannel(Channel):
    name = "pstore"
    kind = "log"

    def collect(self, adapter, job):
        raise NotImplementedError("pstore channel is a placeholder (Phase 2)")
