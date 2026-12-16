"""Descriptor-based macOS ACL checks and private creation."""

import ctypes as c
import errno
import os
from contextlib import contextmanager

_lib = c.CDLL(None, use_errno=True)


def _bind(name, result, *args):
    function = getattr(_lib, name)
    function.restype = result
    function.argtypes = args
    return function


_ptr, _int = c.c_void_p, c.c_int
_get_fd = _bind("acl_get_fd_np", _ptr, _int, _int)
_get_entry = _bind("acl_get_entry", _int, _ptr, _int, c.POINTER(_ptr))
_get_tag = _bind("acl_get_tag_type", _int, _ptr, c.POINTER(_int))
_get_qualifier = _bind("acl_get_qualifier", _ptr, _ptr)
_acl_free = _bind("acl_free", _int, _ptr)
_uid_to_uuid = _bind("mbr_uid_to_uuid", _int, c.c_uint32, _ptr)
_acl_init = _bind("acl_init", _ptr, _int)
_get_flags = _bind("acl_get_flagset_np", _int, _ptr, c.POINTER(_ptr))
_add_flag = _bind("acl_add_flag_np", _int, _ptr, _int)
_filesec_init = _bind("filesec_init", _ptr)
_filesec_free = _bind("filesec_free", None, _ptr)
_filesec_set = _bind("filesec_set_property", _int, _ptr, _int, _ptr)
_mkdir = _bind("mkdirx_np", _int, c.c_char_p, _ptr)
_open = _bind("openx_np", _int, c.c_char_p, _int, _ptr)

_ACL_TYPE_EXTENDED = 0x100
_FIRST_ENTRY, _NEXT_ENTRY = 0, -1
_ALLOW, _DENY = 1, 2
_NO_INHERIT = 1 << 17
_FILESEC_MODE, _FILESEC_ACL = 4, 5


def _error():
    code = c.get_errno()
    return OSError(code, os.strerror(code))


def verify(fd):
    acl = _get_fd(fd, _ACL_TYPE_EXTENDED)
    if not acl:
        if c.get_errno() == errno.ENOENT:
            return
        raise _error()
    try:
        entry, tag = _ptr(), _int()
        index = _FIRST_ENTRY
        owner = None
        while _get_entry(acl, index, c.byref(entry)) == 0:
            index = _NEXT_ENTRY
            if _get_tag(entry, c.byref(tag)) != 0 or tag.value not in (_ALLOW, _DENY):
                raise PermissionError("Could not verify the macOS ACL entry.")
            if tag.value == _DENY:
                continue
            if owner is None:
                owner = c.create_string_buffer(16)
                if _uid_to_uuid(os.geteuid(), owner) != 0:
                    raise PermissionError("Could not resolve the macOS owner's UUID.")
            principal = _get_qualifier(entry)
            if not principal:
                raise _error()
            try:
                if c.string_at(principal, 16) != owner.raw:
                    raise PermissionError("The macOS ACL grants access to another principal.")
            finally:
                _acl_free(principal)
        if c.get_errno() != errno.EINVAL:
            raise _error()
    finally:
        _acl_free(acl)


@contextmanager
def _private_security(mode):
    security = _filesec_init()
    if not security:
        raise _error()
    try:
        acl = _acl_init(0)
        if not acl:
            raise _error()
        try:
            flags = _ptr()
            if (_get_flags(acl, c.byref(flags)) != 0 or _add_flag(flags, _NO_INHERIT) != 0
                    or _filesec_set(security, _FILESEC_MODE, c.byref(c.c_uint16(mode))) != 0
                    or _filesec_set(security, _FILESEC_ACL, c.byref(_ptr(acl))) != 0):
                raise _error()
        finally:
            _acl_free(acl)
        yield security
    finally:
        _filesec_free(security)


def make_directory(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with _private_security(0o700) as security:
        if _mkdir(os.fsencode(path), security) != 0 and c.get_errno() != errno.EEXIST:
            raise _error()


def open_new_file(path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    with _private_security(0o600) as security:
        fd = _open(os.fsencode(path), flags, security)
        if fd < 0:
            raise _error()
    try:
        verify(fd)
    except OSError:
        os.close(fd)
        raise
    return fd
