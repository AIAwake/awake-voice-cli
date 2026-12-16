"""Native Windows pseudoconsole for one current-user child process."""
import ctypes as ct
from ctypes import wintypes as wt
import subprocess
from threading import Event, Lock, Thread

_HANDLE = wt.HANDLE
_PDWORD = ct.POINTER(wt.DWORD)
_VOID = ct.c_void_p
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESTDHANDLES = 0x00000100
_PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_INFINITE = 0xFFFFFFFF
_BROKEN_PIPE = 109
_NO_DATA = 232


class _Coord(ct.Structure):
    _fields_ = [("x", ct.c_short), ("y", ct.c_short)]


class _StartupInfo(ct.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("reserved", wt.LPWSTR), ("desktop", wt.LPWSTR),
        ("title", wt.LPWSTR), ("x", wt.DWORD), ("y", wt.DWORD),
        ("x_size", wt.DWORD), ("y_size", wt.DWORD), ("cols", wt.DWORD), ("rows", wt.DWORD),
        ("fill_attribute", wt.DWORD), ("flags", wt.DWORD), ("show_window", wt.WORD),
        ("reserved_size", wt.WORD), ("reserved_data", _VOID),
        ("stdin", _HANDLE), ("stdout", _HANDLE), ("stderr", _HANDLE),
    ]


class _StartupInfoEx(ct.Structure):
    _fields_ = [("startup", _StartupInfo), ("attributes", _VOID)]


class _ProcessInfo(ct.Structure):
    _fields_ = [
        ("process", _HANDLE), ("thread", _HANDLE),
        ("process_id", wt.DWORD), ("thread_id", wt.DWORD),
    ]


def _kernel32():
    api = ct.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreatePipe": (wt.BOOL, [ct.POINTER(_HANDLE), ct.POINTER(_HANDLE), _VOID, wt.DWORD]),
        "CreatePseudoConsole": (ct.c_long, [_Coord, _HANDLE, _HANDLE, wt.DWORD, ct.POINTER(_HANDLE)]),
        "ClosePseudoConsole": (None, [_HANDLE]),
        "InitializeProcThreadAttributeList": (
            wt.BOOL, [_VOID, wt.DWORD, wt.DWORD, ct.POINTER(ct.c_size_t)],
        ),
        "UpdateProcThreadAttribute": (
            wt.BOOL, [_VOID, wt.DWORD, ct.c_size_t, _VOID, ct.c_size_t, _VOID, _VOID],
        ),
        "DeleteProcThreadAttributeList": (None, [_VOID]),
        "CreateProcessW": (
            wt.BOOL, [wt.LPCWSTR, wt.LPWSTR, _VOID, _VOID, wt.BOOL, wt.DWORD,
                      _VOID, wt.LPCWSTR, ct.POINTER(_StartupInfoEx), ct.POINTER(_ProcessInfo)],
        ),
        "PeekNamedPipe": (wt.BOOL, [_HANDLE, _VOID, wt.DWORD, _PDWORD, _PDWORD, _PDWORD]),
        "ReadFile": (wt.BOOL, [_HANDLE, _VOID, wt.DWORD, _PDWORD, _VOID]),
        "WriteFile": (wt.BOOL, [_HANDLE, _VOID, wt.DWORD, _PDWORD, _VOID]),
        "WaitForSingleObject": (wt.DWORD, [_HANDLE, wt.DWORD]),
        "GetExitCodeProcess": (wt.BOOL, [_HANDLE, _PDWORD]),
        "TerminateProcess": (wt.BOOL, [_HANDLE, wt.UINT]),
        "CloseHandle": (wt.BOOL, [_HANDLE]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(api, name)
        function.restype = result
        function.argtypes = arguments
    return api


def _create_pipe(api):
    read_end, write_end = _HANDLE(), _HANDLE()
    if not api.CreatePipe(ct.byref(read_end), ct.byref(write_end), None, 0):
        raise ct.WinError(ct.get_last_error())
    return read_end, write_end


def _create_process(api, console, argv, cwd, env):
    size = ct.c_size_t()
    api.InitializeProcThreadAttributeList(None, 1, 0, ct.byref(size))
    attrs = ct.create_string_buffer(size.value)
    if not api.InitializeProcThreadAttributeList(attrs, 1, 0, ct.byref(size)):
        raise ct.WinError(ct.get_last_error())
    try:
        if not api.UpdateProcThreadAttribute(
            attrs, 0, _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
            console, ct.sizeof(_HANDLE), None, None,
        ):
            raise ct.WinError(ct.get_last_error())
        startup = _StartupInfoEx()
        startup.startup.cb = ct.sizeof(startup)
        # Leave the standard handles null so the pseudoconsole supplies them.
        startup.startup.flags = _STARTF_USESTDHANDLES
        startup.attributes = ct.cast(attrs, _VOID)
        process = _ProcessInfo()
        block = "\0".join(f"{key}={env[key]}" for key in sorted(env, key=str.upper)) + "\0\0"
        env_buffer = ct.create_unicode_buffer(block)
        command = ct.create_unicode_buffer(subprocess.list2cmdline(argv))
        if not api.CreateProcessW(
            argv[0], command, None, None, False,
            _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT,
            env_buffer, cwd, ct.byref(startup), ct.byref(process),
        ):
            raise ct.WinError(ct.get_last_error())
        api.CloseHandle(process.thread)
        return process.process, process.process_id
    finally:
        api.DeleteProcThreadAttributeList(attrs)


class ConPty:
    def __init__(self, argv, *, cwd, env, cols, rows):
        self._api = api = _kernel32()
        self._state_lock = Lock()
        self._write_lock = Lock()
        self._close_lock = Lock()
        self._closed = Event()
        self._exit_code = None
        self._console_closer = None
        console = _HANDLE()
        in_read, in_write = _create_pipe(api)
        out_read = out_write = None
        try:
            out_read, out_write = _create_pipe(api)
            result = api.CreatePseudoConsole(_Coord(cols, rows), in_read, out_write, 0, ct.byref(console))
            if result < 0:
                raise OSError(result, "Could not create the pseudoconsole")
            process, self.pid = _create_process(api, console, argv, cwd, env)
        except BaseException:
            if out_read:
                api.CloseHandle(out_read)
            api.CloseHandle(in_write)
            if console:
                api.ClosePseudoConsole(console)
            raise
        finally:
            api.CloseHandle(in_read)
            if out_write:
                api.CloseHandle(out_write)
        self._console, self._process = console, process
        self._input, self._output = in_write, out_read

    def _available(self):
        available = wt.DWORD()
        if not self._api.PeekNamedPipe(self._output, None, 0, None, ct.byref(available), None):
            error = ct.get_last_error()
            if error == _BROKEN_PIPE:
                return None
            raise ct.WinError(error)
        return available.value

    def read_chunk(self) -> bytes:
        while not self._closed.is_set():
            with self._state_lock:
                if self._closed.is_set():
                    return b""
                available = self._available()
                if available is None:
                    return b""
                if available:
                    count = min(available, 8192)
                    buffer = ct.create_string_buffer(count)
                    received = wt.DWORD()
                    if not self._api.ReadFile(self._output, buffer, count, ct.byref(received), None):
                        error = ct.get_last_error()
                        if error == _BROKEN_PIPE:
                            return b""
                        raise ct.WinError(error)
                    return buffer.raw[:received.value]
                if self._console_closer is None and self._poll_locked() is not None:
                    # Closing can block until the host has flushed its output.
                    # Keep reading here until the console closes its pipe.
                    self._console_closer = Thread(
                        target=self._api.ClosePseudoConsole, args=(self._console,), daemon=True,
                    )
                    self._console_closer.start()
            self._closed.wait(0.01)
        return b""

    def write(self, data: bytes) -> None:
        with self._write_lock:
            while data:
                if self._closed.is_set():
                    raise BrokenPipeError("PTY has closed")
                written = wt.DWORD()
                if not self._api.WriteFile(self._input, data, len(data), ct.byref(written), None):
                    error = ct.get_last_error()
                    if error in (_BROKEN_PIPE, _NO_DATA):
                        raise BrokenPipeError("PTY has closed")
                    raise ct.WinError(error)
                if not written.value:
                    raise BrokenPipeError("PTY accepted no input")
                data = data[written.value:]

    def _poll_locked(self):
        if self._process is None:
            return self._exit_code
        result = self._api.WaitForSingleObject(self._process, 0)
        if result == _WAIT_TIMEOUT:
            return None
        if result != _WAIT_OBJECT_0:
            raise ct.WinError(ct.get_last_error())
        code = wt.DWORD()
        if not self._api.GetExitCodeProcess(self._process, ct.byref(code)):
            raise ct.WinError(ct.get_last_error())
        return code.value

    def poll(self) -> int | None:
        with self._state_lock:
            return self._poll_locked()

    def close(self) -> None:
        with self._close_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            api = self._api
            try:
                with self._state_lock:
                    if self._poll_locked() is None:
                        if not api.TerminateProcess(self._process, 1):
                            error = ct.get_last_error()
                            if self._poll_locked() is None:
                                raise ct.WinError(error)
                        if api.WaitForSingleObject(self._process, _INFINITE) != _WAIT_OBJECT_0:
                            raise ct.WinError(ct.get_last_error())
                    self._exit_code = self._poll_locked()
            finally:
                with self._state_lock:
                    # Older Windows can wait for output to drain during ClosePseudoConsole.
                    api.CloseHandle(self._output)
                    api.CloseHandle(self._process)
                    self._process = None
                if self._console_closer is None:
                    api.ClosePseudoConsole(self._console)
                else:
                    self._console_closer.join()
                with self._write_lock:
                    api.CloseHandle(self._input)
