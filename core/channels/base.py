#!/usr/bin/env python3
class Channel:
    name = "base"
    kind = "dump"

    def collect(self, adapter, job):
        if hasattr(adapter, "channel_collect"):
            return adapter.channel_collect(self.name, job)
        return adapter.collect([self.name])
