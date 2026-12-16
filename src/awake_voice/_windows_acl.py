"""Apply private Windows filesystem ACLs without invoking external tools."""

import msvcrt
import os

import ntsecuritycon as rights
import pywintypes
import win32api
import win32con
import win32file
import win32security as security


def _user_sid():
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()


def _attributes(inheritance=""):
    sid = security.ConvertSidToStringSid(_user_sid())
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{sid}D:P(A;{inheritance};FA;;;{sid})(A;{inheritance};FA;;;SY)", 1
    )
    return attributes


def make_private_directory(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        win32file.CreateDirectory(str(path), _attributes("OICI"))
    except pywintypes.error as exc:
        if exc.winerror != 183:  # ERROR_ALREADY_EXISTS
            raise OSError("Cannot create a private directory.") from exc


def open_new_private_file(path):
    try:
        handle = win32file.CreateFile(
            str(path), win32con.GENERIC_WRITE, 0, _attributes(),
            win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None,
        )
    except pywintypes.error as exc:
        raise OSError("Cannot create an ACL-protected token file.") from exc
    return msvcrt.open_osfhandle(handle.Detach(), os.O_WRONLY | os.O_BINARY)


def _verify(handle):
    descriptor = security.GetSecurityInfo(
        handle, security.SE_FILE_OBJECT,
        security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION,
    )
    user = _user_sid()
    system = security.CreateWellKnownSid(security.WinLocalSystemSid, None)
    acl = descriptor.GetSecurityDescriptorDacl()
    if descriptor.GetSecurityDescriptorOwner() != user or acl is None:
        raise PermissionError("Expected a user-owned object with an explicit DACL.")
    allowed = set()
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        if len(ace) != 3 or ace[0][0] != security.ACCESS_ALLOWED_ACE_TYPE or ace[2] not in (user, system):
            raise PermissionError("The DACL contains an unexpected ACE.")
        if not ace[0][1] & rights.INHERIT_ONLY_ACE:
            allowed.add(security.ConvertSidToStringSid(ace[2]))
    if security.ConvertSidToStringSid(user) not in allowed:
        raise PermissionError("The DACL must grant access to the user.")


def verify_directory(path):
    try:
        handle = win32file.CreateFile(
            str(path), rights.READ_CONTROL,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_BACKUP_SEMANTICS, None,
        )
        try:
            _verify(handle)
        finally:
            handle.Close()
    except pywintypes.error as exc:
        raise PermissionError("Cannot verify the directory ACL.") from exc


def verify_file(stream):
    try:
        _verify(msvcrt.get_osfhandle(stream.fileno()))
    except pywintypes.error as exc:
        raise PermissionError("Cannot verify the token ACL.") from exc
