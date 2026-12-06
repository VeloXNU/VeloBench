#!/usr/bin/env python3
"""Result channels: the core selects a channel by name, the adapter performs I/O."""
from .edl_ramcon import EdlRamconChannel
from .fastboot_vars import FastbootVarsChannel
from .usb_live import UsbLiveChannel
from .ufs_log import UfsLogChannel
from .pstore import PstoreChannel
from .net import NetChannel

CHANNELS = {cls.name: cls() for cls in (EdlRamconChannel, FastbootVarsChannel,
                                        UsbLiveChannel, UfsLogChannel,
                                        PstoreChannel, NetChannel)}


def collect(adapter, channels, job):
    artifacts = []
    for name in channels or ["edl_ramcon"]:
        channel = CHANNELS.get(name)
        if channel is None:
            raise KeyError("unknown channel: %s" % name)
        artifacts.extend(channel.collect(adapter, job))
    return artifacts
