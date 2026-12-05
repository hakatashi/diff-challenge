#!/bin/sh

# Usage: script <code file> < testcase input
# The code file has two lines: the base64-encoded simulator (provided by the organizer)
# and the base64-encoded submitted Python program.
exec python3 -I /opt/judge/judge.py "$1"
