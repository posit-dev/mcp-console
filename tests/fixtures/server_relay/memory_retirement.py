#!/usr/bin/env python3

import os
from pathlib import Path

from scripted_relay import ScriptedRelay

relay = ScriptedRelay()
try:
    relay.ready()
    command = relay.receive()
    if command["kind"] == "shutdown":
        relay.retire(command)
    else:
        assert command["kind"] == "evaluate"
        (Path(os.environ["TMPDIR"]) / "target").write_text(f"{os.getpid()} 950")
        relay.retire(before_close={"kind": "console_output", "data": "last output\n"})
finally:
    relay.close()
