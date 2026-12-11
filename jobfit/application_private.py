"""Per-Windows-user encryption for private application records."""
import ctypes as c
from ctypes import wintypes as w
import os


class Blob(c.Structure):
    _fields_ = [("size", w.DWORD), ("data", c.POINTER(c.c_ubyte))]


def protect(value: bytes, *, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise ValueError("Private application storage requires Windows DPAPI")
    crypto = c.WinDLL("crypt32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    buffer = (c.c_ubyte * len(value)).from_buffer_copy(value)
    source = Blob(len(value), buffer)
    output = Blob()
    function = crypto.CryptUnprotectData if decrypt else crypto.CryptProtectData
    function.argtypes = [c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p,
                         c.c_void_p, w.DWORD, c.POINTER(Blob)]
    function.restype = w.BOOL
    if not function(c.byref(source), None, None, None, None, 1, c.byref(output)):
        raise c.WinError(c.get_last_error())
    try:
        return c.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(c.cast(output.data, c.c_void_p))
