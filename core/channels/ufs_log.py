#!/usr/bin/env python3
from .base import Channel

class UfsLogChannel(Channel):
    name = "ufs_log"
    kind = "log"

    def collect(self, adapter, job):
        raise NotImplementedError("ufs_log channel is a placeholder (Phase 2)")
