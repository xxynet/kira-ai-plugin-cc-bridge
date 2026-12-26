"""CLI process tree watchdog for an abruptly stopped KiraAI parent."""

import os
import signal
import subprocess
import sys
import threading


def _windows_guard(owner):
    import ctypes as c
    from ctypes import wintypes as w

    class Limits(c.Structure):
        _fields_ = [
            ("times", c.c_int64 * 2),
            ("flags", w.DWORD),
            ("working_set", c.c_size_t * 2),
            ("active", w.DWORD),
            ("affinity", c.c_size_t),
            ("priority", w.DWORD),
            ("scheduling", w.DWORD),
        ]

    class ExtendedLimits(c.Structure):
        _fields_ = [
            ("basic", Limits),
            ("io", c.c_uint64 * 6),
            ("memory", c.c_size_t * 4),
        ]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = kernel.OpenProcess.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    parent = kernel.OpenProcess(0x00100000, False, owner)  # SYNCHRONIZE
    if not parent:
        raise c.WinError(c.get_last_error())
    # The guard alone owns the handle. Its exit kills all inherited job members.
    job = kernel.CreateJobObjectW(None, None)
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not job or not kernel.SetInformationJobObject(
        job, 9, c.byref(limits), c.sizeof(limits)
    ):
        raise c.WinError(c.get_last_error())
    if not kernel.AssignProcessToJobObject(job, -1):
        raise c.WinError(c.get_last_error())

    def watch_parent():
        kernel.WaitForSingleObject(parent, 0xFFFFFFFF)
        os._exit(1)

    threading.Thread(target=watch_parent, daemon=True).start()


def main():
    owner = int(sys.argv[1])
    if os.name == "nt":
        _windows_guard(owner)
        return subprocess.call(sys.argv[2:])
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
