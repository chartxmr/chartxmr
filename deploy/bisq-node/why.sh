#!/bin/bash
# Why does the Bisq node keep restarting? Starts, errors and memory lines from the last 90 min.
journalctl -u bisq-statsnode --since "-90min" --no-pager | grep -iE "Started bisq|OutOfMemory|memory limit|shut ?down|Failed with|Main process exited|onDataReceived|P2P network|Hidden service published|bisq-watchdog" | cut -c8-16,60-190 | tail -14
journalctl --since "-90min" --no-pager | grep -i "bisq-watchdog\|oom-kill\|Killed process" | cut -c1-150 | tail -4
free -m | head -3
