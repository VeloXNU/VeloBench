#!/bin/sh
set -eu
cd "$(dirname "$0")"
app="/Volumes/data/plugbench/Plugbench Camera.app"
mkdir -p "$app/Contents/MacOS"
cp Info.plist "$app/Contents/"
swiftc -O main.swift -o "$app/Contents/MacOS/PlugbenchCamera"
codesign -s - --force "$app"
