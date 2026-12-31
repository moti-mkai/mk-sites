"""What the app and the session say to each other lies on branches of the repository, and in a public repository everybody can read
branches. So everything is closed with the session's own random key, which only the app and one secret of the repository hold.

Only the standard library is on the machine for sure, so: HMAC-SHA512 in counter mode for the words, HMAC-SHA256 over the result
(checked before anything is opened). `name` is where the thing lies: a sealed thing cannot be moved to another place.
Layout: "MK1" + nonce (16) + words + mark (32). The app's side is cloud/CloudBox.kt; both are checked against the same example.
"""
import hashlib
import hmac
import json
import os
import zlib

HEAD = b"MK1"


class Broken(ValueError):
    """Not closed with this key, or changed on the way."""


class Box:
    def __init__(self, key):
        key = bytes.fromhex(key) if isinstance(key, str) else key
        if len(key) != 32:
            raise ValueError("the key of the session is 32 bytes")
        self._words = hmac.digest(key, b"words", hashlib.sha256)
        self._mark = hmac.digest(key, b"mark", hashlib.sha256)

    def _stream(self, nonce, data):
        size = len(data)
        if not size:
            return b""
        key, digest = self._words, hmac.digest
        stream = b"".join(digest(key, nonce + n.to_bytes(8, "big"), "sha512") for n in range((size + 63) // 64))[:size]
        return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(size, "big")

    def close(self, name, data, nonce=None):
        nonce = nonce or os.urandom(16)
        body = HEAD + nonce + self._stream(nonce, data)
        return body + hmac.digest(self._mark, name.encode() + b"\0" + body, "sha256")

    def open(self, name, body):
        if len(body) < 51 or body[:3] != HEAD or not hmac.compare_digest(hmac.digest(self._mark, name.encode() + b"\0" + body[:-32], "sha256"), body[-32:]):
            raise Broken(name)
        return self._stream(body[3:19], body[19:-32])

    def pack(self, name, thing):
        return self.close(name, zlib.compress(json.dumps(thing, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace"), 6))

    def unpack(self, name, body):
        try:
            return json.loads(zlib.decompress(self.open(name, body)))
        except zlib.error:
            raise Broken(name)
