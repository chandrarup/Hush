"""Store Hush desktop sessions in the macOS login Keychain."""

import ctypes as c


class KeychainError(RuntimeError):
    pass


class Keychain:
    def __init__(self, account: str):
        self._service = b"Hush desktop account session"
        self._account = account.encode()
        self._security = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
        self._core = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        key = [c.c_void_p, c.c_uint32, c.c_char_p, c.c_uint32, c.c_char_p]
        item = c.POINTER(c.c_void_p)
        count = c.POINTER(c.c_uint32)
        calls = {
            "SecKeychainFindGenericPassword": key + [count, item, item],
            "SecKeychainAddGenericPassword": key + [c.c_uint32, c.c_char_p, item],
            "SecKeychainItemModifyAttributesAndData": [c.c_void_p, c.c_void_p, c.c_uint32, c.c_char_p],
            "SecKeychainItemFreeContent": [c.c_void_p, c.c_void_p],
            "SecKeychainItemDelete": [c.c_void_p],
        }
        for name, types in calls.items():
            function = getattr(self._security, name)
            function.argtypes = types
            function.restype = c.c_int32
        self._core.CFRelease.argtypes = [c.c_void_p]
        self._core.CFRelease.restype = None

    @property
    def _key(self):
        return (None, len(self._service), self._service, len(self._account), self._account)

    @staticmethod
    def _check(status):
        if status:
            raise KeychainError("Hush could not access the macOS Keychain.")

    def read(self) -> str:
        size, data = c.c_uint32(), c.c_void_p()
        result = self._security.SecKeychainFindGenericPassword(*self._key, c.byref(size), c.byref(data), None)
        if result == -25300:
            return ""
        self._check(result)
        try:
            return c.string_at(data, size.value).decode()
        finally:
            self._security.SecKeychainItemFreeContent(None, data)

    def write(self, value: str) -> None:
        data = value.encode()
        item = c.c_void_p()
        result = self._security.SecKeychainFindGenericPassword(*self._key, None, None, c.byref(item))
        if result == -25300:
            self._check(self._security.SecKeychainAddGenericPassword(*self._key, len(data), data, None))
            return
        self._check(result)
        try:
            self._check(self._security.SecKeychainItemModifyAttributesAndData(item, None, len(data), data))
        finally:
            self._core.CFRelease(item)

    def clear(self) -> None:
        item = c.c_void_p()
        result = self._security.SecKeychainFindGenericPassword(*self._key, None, None, c.byref(item))
        if result == -25300:
            return
        self._check(result)
        try:
            self._check(self._security.SecKeychainItemDelete(item))
        finally:
            self._core.CFRelease(item)
