#!/usr/bin/env python3
from .base import Channel

class FastbootVarsChannel(Channel):
    name = "fastboot_vars"
    kind = "dump"
