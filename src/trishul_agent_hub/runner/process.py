"""Child process containment and restricted configuration files."""

import ctypes
import os
import subprocess
from pathlib import Path
from typing import Any, cast

import psutil  # type: ignore[import-untyped]

from trishul_agent_hub.platform import restrict_to_owner


def resume_windows(process: subprocess.Popen[Any]) -> None:
    """Resume a process created suspended after it has joined its job."""
    ntdll = cast(Any, ctypes).WinDLL("ntdll", use_last_error=True)
    ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
    ntdll.NtResumeProcess.restype = ctypes.c_long
    status = ntdll.NtResumeProcess(cast(Any, process)._handle)
    if status != 0:
        raise OSError(f"could not resume contained process (NTSTATUS {status:#x})")


def private_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        restrict_to_owner(path)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            stream.write(content)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        path.unlink(missing_ok=True)
        raise


def kill_tree(pid: int, created: float | None = None) -> None:
    try:
        parent = psutil.Process(pid)
        if created is not None and abs(parent.create_time() - created) > 0.01:
            return
        children = parent.children(recursive=True)
        for child in reversed(children):
            try:
                child.kill()
            except psutil.Error:
                continue
        parent.kill()
        psutil.wait_procs([parent, *children], timeout=5)
    except psutil.Error:
        return


class Job:
    """Windows job with kill-on-close; psutil handles other platforms and fallback."""

    def __init__(self, process: subprocess.Popen[Any]) -> None:
        self.process = process
        self.handle: int | None = None
        if os.name != "nt":
            return
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class Io(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_ulonglong)
                for name in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class Extended(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", Basic),
                ("IoInfo", Io),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.CreateJobObjectW(None, None)
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000
        if not handle or not kernel.SetInformationJobObject(
            handle, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            if handle:
                kernel.CloseHandle(handle)
            raise cast(Any, ctypes).WinError(cast(Any, ctypes).get_last_error())
        if not kernel.AssignProcessToJobObject(handle, wintypes.HANDLE(cast(Any, process)._handle)):
            kernel.CloseHandle(handle)
            raise cast(Any, ctypes).WinError(cast(Any, ctypes).get_last_error())
        self.handle = handle

    def close(self) -> None:
        if self.handle is not None:
            kernel = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel.CloseHandle(self.handle)
            self.handle = None
        kill_tree(self.process.pid)
