"""Minimal client for the web API of a TP-Link Archer (2024+ firmware, Vue web UI). Used by
ap_collect.py; tested against an Archer AX53 v1.0 in access point mode, firmware 1.7.1.

Written from the router's own web app (webpages/js, the Encryptor class and the login
page), not from a third-party library. On a unit whose device_config reports the EU CE RED
and SG CLS L1 STAGE2 certifications every hardening flag is on:

  login hash   SHA-256("admin" + password)                     (2_login_SHA256)
  password     RSA PKCS#1 v1.5 with the /login?form=keys key, hex
  login sign   "k=<aes key>&i=<aes iv>&h=<hash>&s=<seq+len(data)>" in 53-char chunks,
               each RSA-OAEP (SHA-1) with the /login?form=auth key, hex   (13_rsa_pad_with_pkcs1_oaep)
  later sign   "h=<sha256(data)>&s=<seq+len(data)>" in 53-char chunks,
               each HMAC-SHA256 keyed with "k=<key>&i=<iv>", hex          (5_gdpr, 12_replace_hash)
  payload      AES-128-CBC, PKCS#7, key and iv = 16 random digits used as ASCII, base64

The login is ALWAYS sent with confirm=false, so it never throws another admin session out:
the router answers "user conflict" instead. There is deliberately no way to force it -- a
forced login kicks the person on the web page out mid-edit.

Needs the `cryptography` package (Debian/Raspberry Pi OS: python3-cryptography) for RSA and AES;
everything else is stdlib.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import padding as sympad
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SIGN_CHUNK = 53  # SIGNATURE_OFFSET in the web app

# errorcode strings the login page switches on
USER_CONFLICT = "user conflict"
LOGIN_FAILED = "login failed"
MAX_ATTEMPTS = "exceeded max attempts"
MULTIPLE_LOGIN = "multiple login"


class ArcherError(Exception):
    def __init__(self, code, data=None):
        super().__init__(code)
        self.code = code
        self.data = data or {}


def _pubkey(nn, ee):
    return rsa.RSAPublicNumbers(int(ee, 16), int(nn, 16)).public_key()


def _digits(n):
    return "".join(secrets.choice("0123456789") for _ in range(n))


class Archer:
    def __init__(self, host, password, timeout=8):
        self.base = "http://" + host
        self.password = password
        self.timeout = timeout
        self.stok = ""
        self.sysauth = ""
        self.key = self.iv = ""
        self.seq = 0
        self.sign_key = None

    # ---- transport -------------------------------------------------------------------
    def _post(self, path, fields):
        url = f"{self.base}/cgi-bin/luci/;stok={self.stok}/{path}"
        req = urllib.request.Request(
            url, data=urllib.parse.urlencode(fields).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                     "Referer": self.base + "/webpages/index.html", "Origin": self.base})
        if self.sysauth:
            req.add_header("Cookie", "sysauth=" + self.sysauth)
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            for c in r.headers.get_all("Set-Cookie") or []:
                m = re.search(r"sysauth=([^;]+)", c)
                if m:
                    self.sysauth = m.group(1)
            return json.loads(r.read().decode("utf-8", "replace"))

    def _aes(self):
        return Cipher(algorithms.AES(self.key.encode()), modes.CBC(self.iv.encode()))

    def _encrypt(self, text):
        p = sympad.PKCS7(128).padder()
        raw = p.update(text.encode()) + p.finalize()
        e = self._aes().encryptor()
        return base64.b64encode(e.update(raw) + e.finalize()).decode()

    def _decrypt(self, b64):
        d = self._aes().decryptor()
        raw = d.update(base64.b64decode(b64)) + d.finalize()
        u = sympad.PKCS7(128).unpadder()
        return (u.update(raw) + u.finalize()).decode("utf-8", "replace")

    def _unwrap(self, j):
        if isinstance(j.get("data"), str) and set(j) <= {"data"}:
            j = json.loads(self._decrypt(j["data"]))
        return j

    def _sign(self, text, login):
        out = []
        for i in range(0, len(text), SIGN_CHUNK):
            chunk = text[i:i + SIGN_CHUNK].encode()
            if login:
                ct = self.sign_key.encrypt(chunk, padding.OAEP(
                    mgf=padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA1(), label=None))
                out.append(ct.hex())
            else:
                out.append(hmac.new(f"k={self.key}&i={self.iv}".encode(), chunk,
                                    hashlib.sha256).hexdigest())
        return "".join(out)

    # ---- API ---------------------------------------------------------------------------
    def login(self):
        self.stok = self.sysauth = ""
        pk = self._post("login?form=keys", {"operation": "read"})["data"]["password"]
        auth = self._post("login?form=auth", {"operation": "read"})["data"]
        self.seq = int(auth["seq"])
        self.sign_key = _pubkey(*auth["key"])
        self.key, self.iv = _digits(16), _digits(16)
        pwd = _pubkey(*pk).encrypt(self.password.encode(), padding.PKCS1v15()).hex()
        plain = urllib.parse.urlencode(
            {"password": pwd, "operation": "login", "confirm": "false"})
        data = self._encrypt(plain)
        h = hashlib.sha256(("admin" + self.password).encode()).hexdigest()
        sign = self._sign(f"k={self.key}&i={self.iv}&h={h}&s={self.seq + len(data)}", True)
        j = self._unwrap(self._post("login?form=login", {"sign": sign, "data": data}))
        if not j.get("success"):
            d = j.get("data") if isinstance(j.get("data"), dict) else {}
            raise ArcherError(j.get("errorcode") or d.get("errorcode") or "unknown", d)
        self.stok = j["data"]["stok"]
        return j

    def call(self, path, operation="read", **params):
        plain = urllib.parse.urlencode({"operation": operation, **params})
        data = self._encrypt(plain)
        h = hashlib.sha256(data.encode()).hexdigest()
        sign = self._sign(f"h={h}&s={self.seq + len(data)}", False)
        j = self._unwrap(self._post(path, {"sign": sign, "data": data}))
        if not j.get("success"):
            raise ArcherError(j.get("errorcode") or "unknown", j)
        return j.get("data")

    def logout(self):
        if self.stok:
            try:
                self.call("admin/system?form=logout", "write")
            finally:
                self.stok = self.sysauth = ""
