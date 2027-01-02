"""Only the four synthetic PTYs. There is deliberately no command interpreter."""

import os
import signal
import sys
import termios
import tty

SESSIONS = {"demo-mayak-invoice", "demo-mayak-tax", "demo-orbita-spaces", "demo-orbita-sort"}


def valid(session_id, generation):
    return session_id in SESSIONS and type(generation) is int and generation == 1


def main(args):
    if (len(args) != 2 or not valid(args[0], 1) or args[1] != "1"
            or not os.isatty(0) or not os.isatty(1)):
        return 2
    # Avoid the kernel echoing pasted control characters into VTE. Only printable
    # input goes back out. The color codes below are fixed application literals.
    tty.setcbreak(0, termios.TCSANOW)

    def resized(*_):
        cols, rows = os.get_terminal_size(0)
        os.write(1, f"\x1b[38;5;147mPTY   {cols} × {rows}\x1b[0m\n".encode())

    signal.signal(signal.SIGWINCH, resized)
    print("\x1b[1;36mAtrice  /  Учебный терминал\x1b[0m")
    print(f"{args[0]}  ·  поколение {args[1]}")
    print("Ввод не исполняется. Ctrl+D для выхода.\n", flush=True)
    resized()
    prompt = "\x1b[1;32m› \x1b[0m"
    line = ""
    try:
        print(prompt, end="", flush=True)
        while True:
            char = sys.stdin.read(1)
            if char in ("", "\x04"):
                return 0
            if char in ("\r", "\n"):
                print(f"\n\x1b[36mЭхо\x1b[0m  {line}\n{prompt}", end="", flush=True)
                line = ""
            elif char in ("\x7f", "\b") and line:
                line = line[:-1]
                print("\b \b", end="", flush=True)
            elif char.isprintable() and len(line) < 4096:
                line += char
                print(char, end="", flush=True)
    except (KeyboardInterrupt, OSError):
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
