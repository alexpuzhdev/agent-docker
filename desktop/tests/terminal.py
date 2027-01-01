"""Review the staged draft through the actual Atrice entry point in a fake project."""

import fcntl
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import sys
import termios
import time


def exercise(binary, root, expected):
    # Only the stand's sentinel scripts can run. No real docker in PATH.
    fake = root / "tools"
    fake.mkdir()
    (fake / "docker").write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$HOME/calls"\n')
    (fake / "docker").chmod(0o700)
    (fake / "stty").symlink_to("/usr/bin/stty")
    (fake / "bash").symlink_to("/bin/bash")
    (root / "v2").mkdir()
    (root / "v2/manage.sh").write_text('printf "unexpected\\n" >> "$HOME/calls"\nexit 1\n')
    env = {"HOME": str(root), "PATH": str(fake), "TERM": "xterm-256color", "NO_COLOR": "1",
           "V2_PROJECT_PREFIX": "desktop-fixture", "LANG": "C.UTF-8",
           "DOCKER_HOST": "unix:///nonexistent/desktop-test.sock"}
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
    proc = subprocess.Popen([binary, "--root", str(root)], cwd=root, env=env,
                            stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    try:
        screen = bytearray()
        end = time.monotonic() + 12
        while time.monotonic() < end and expected not in screen:
            if select.select([master], [], [], 0.2)[0]:
                screen.extend(os.read(master, 65536))
        assert expected in screen and b"vm-01" in screen, "Draft missing from the CLI"
        assert b"/team" in screen, "Missing terminal shortcuts"
        os.write(master, b"\x04")
        assert proc.wait(6) == 0
        assert set((root / "calls").read_text().splitlines()) <= {"ps"}, "Unexpected operation"
        print("Verified CLI draft in PTY. Only simulated status reads.")
    finally:
        os.close(master)
        if proc.poll() is None:
            proc.terminate()
            proc.wait(3)


if __name__ == "__main__":
    exercise(sys.argv[1], Path(sys.argv[2]), b"Pending local draft")
