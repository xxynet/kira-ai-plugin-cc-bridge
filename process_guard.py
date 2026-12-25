"""POSIX process-group watchdog for an abruptly stopped KiraAI parent."""

import os
import signal
import subprocess
import sys
import threading


def main():
    owner = int(sys.argv[1])
    stopped = threading.Event()

    def watch():
        while not stopped.wait(0.25):
            if os.getppid() != owner:
                os.killpg(os.getpgrp(), signal.SIGKILL)

    threading.Thread(target=watch, daemon=True).start()
    try:
        process = subprocess.Popen(sys.argv[2:])
        return process.wait()
    finally:
        stopped.set()


if __name__ == "__main__":
    sys.exit(main())
