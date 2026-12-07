"""监听 QQ 数据库目录变化，用文件通知触发增量采集。"""

import ctypes
import os
import struct
import threading
from ctypes import wintypes


FILE_LIST_DIRECTORY = 0x0001
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
FILE_NOTIFY_CHANGE_SIZE = 0x00000008
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010
THREAD_TERMINATE = 0x0001
ERROR_OPERATION_ABORTED = 995


def _signature(path):
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _notify_names(data):
    pos = 0
    while pos + 12 <= len(data):
        next_offset, _action, name_len = struct.unpack_from("<III", data, pos)
        end = pos + 12 + name_len
        if end > len(data):
            break
        yield data[pos + 12:end].decode("utf-16-le", "replace").rstrip("\0")
        if not next_offset or next_offset < 12:
            break
        pos += next_offset


class SignatureTracker:
    def __init__(self, paths):
        self.paths = tuple(paths)
        self.previous = {path: _signature(path) for path in self.paths}

    def changed(self):
        current = {path: _signature(path) for path in self.paths}
        changed = current != self.previous
        self.previous = current
        return changed


class DbChangeWatcher:
    def __init__(self, root, names, fallback_seconds=1.0):
        self.root = root
        self.names = {name.lower() for name in names}
        self.fallback_seconds = fallback_seconds
        self.paths = [os.path.join(root, name) for name in names]
        self._changed = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._thread_native_id = None
        self.mode = "idle"
        self.events = 0
        self.error = ""
        self.ready = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return self
        self._changed.clear()
        self._stop.clear()
        self.ready = False
        self._thread = threading.Thread(target=self._run, name="qq-db-watch", daemon=True)
        self._thread.start()
        return self

    def _mark_if_relevant(self, data):
        for name in _notify_names(data):
            base = os.path.basename(name.replace("\\", "/")).lower()
            if base in self.names:
                self.events += 1
                self._changed.set()
                return

    def _mark_changed(self):
        self.events += 1
        self._changed.set()

    def _run(self):
        tracker = SignatureTracker(self.paths)
        if os.name != "nt":
            self.mode = "fallback"
            self.ready = True
            self._fallback_loop(tracker)
            return
        try:
            self._native_loop(tracker)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.mode = "fallback"
            self.ready = True
            self._fallback_loop(tracker)

    def _native_loop(self, tracker):
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.HANDLE]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.ReadDirectoryChangesW.argtypes = [wintypes.HANDLE, wintypes.LPVOID,
                                                   wintypes.DWORD, wintypes.BOOL,
                                                   wintypes.DWORD, wintypes.LPDWORD,
                                                   wintypes.LPVOID]
        kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
        kernel32.CancelSynchronousIo.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        share = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        handle = kernel32.CreateFileW(self.root, FILE_LIST_DIRECTORY, share, None,
                                      OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None)
        if handle == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error(), "CreateFileW")
        thread_handle = kernel32.OpenThread(THREAD_TERMINATE, False, threading.get_native_id())
        if not thread_handle:
            kernel32.CloseHandle(handle)
            raise OSError(ctypes.get_last_error(), "OpenThread")
        self._thread_native_id = threading.get_native_id()
        buffer = ctypes.create_string_buffer(64 * 1024)
        self.mode = "native"
        self.ready = True
        try:
            while not self._stop.is_set():
                returned = wintypes.DWORD(0)
                ok = kernel32.ReadDirectoryChangesW(
                    handle, buffer, len(buffer), False,
                    FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_SIZE |
                    FILE_NOTIFY_CHANGE_LAST_WRITE, ctypes.byref(returned), None,
                )
                if not ok:
                    error = ctypes.get_last_error()
                    if self._stop.is_set() or error == ERROR_OPERATION_ABORTED:
                        break
                    raise OSError(error, "ReadDirectoryChangesW")
                self._mark_if_relevant(buffer.raw[:returned.value])
                if tracker.changed() and not self._changed.is_set():
                    self._mark_changed()
        finally:
            self._thread_native_id = None
            kernel32.CloseHandle(thread_handle)
            kernel32.CloseHandle(handle)

    def _fallback_loop(self, tracker):
        while not self._stop.wait(self.fallback_seconds):
            if tracker.changed():
                self._mark_changed()

    def wait(self, timeout):
        return self._changed.wait(timeout)

    def consume(self):
        if not self._changed.is_set():
            return False
        self._changed.clear()
        return True

    def close(self):
        self._stop.set()
        if self._thread_native_id:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenThread.restype = wintypes.HANDLE
            kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
            kernel32.CancelSynchronousIo.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            thread_handle = kernel32.OpenThread(THREAD_TERMINATE, False, self._thread_native_id)
            if thread_handle:
                for _ in range(60):
                    kernel32.CancelSynchronousIo(thread_handle)
                    if self._thread and not self._thread.is_alive():
                        break
                    self._thread.join(timeout=0.05)
                kernel32.CloseHandle(thread_handle)
        if self._thread:
            self._thread.join(timeout=3)

    def stats(self):
        return {"mode": self.mode, "events": self.events, "error": self.error, "ready": self.ready}
