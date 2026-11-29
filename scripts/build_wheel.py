#!/usr/bin/env python3
"""Cross-compile and strictly validate `cp313-cp313-linux_wasm64` wheels from `wheels.toml`."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import toml_loader as tomllib  # noqa: E402

TRIPLE = "wasm64-submilli-linux-musl"
ABI_MAJOR = 1
PY_VERSION = "3.13"
PY_NODOT = "313"
EXT_SUFFIX = ".cpython-313-wasm64-linux-musl.so"
WHEEL_TAG = "cp313-cp313-linux_wasm64"


def configure_python_version(py_ver: str, abi_major: int = 1) -> None:
    global ABI_MAJOR, PY_VERSION, PY_NODOT, EXT_SUFFIX, WHEEL_TAG
    ABI_MAJOR = abi_major
    PY_VERSION = py_ver.strip()
    PY_NODOT = PY_VERSION.replace(".", "")
    EXT_SUFFIX = f".cpython-{PY_NODOT}-wasm64-linux-musl.so"
    WHEEL_TAG = f"cp{PY_NODOT}-cp{PY_NODOT}-linux_wasm64"


WASMOS_EVP_C = r"""#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <openssl/evp.h>
#include <stdlib.h>
#include <string.h>

static const EVP_CIPHER *select_aes_gcm(Py_ssize_t key_len) {
    switch (key_len) {
        case 16: return EVP_aes_128_gcm();
        case 24: return EVP_aes_192_gcm();
        case 32: return EVP_aes_256_gcm();
        default: return NULL;
    }
}

static const EVP_CIPHER *select_aes_cbc(Py_ssize_t key_len) {
    switch (key_len) {
        case 16: return EVP_aes_128_cbc();
        case 24: return EVP_aes_192_cbc();
        case 32: return EVP_aes_256_cbc();
        default: return NULL;
    }
}

static PyObject *py_aes_gcm_encrypt(PyObject *self, PyObject *args) {
    Py_buffer key, nonce, data, aad;
    if (!PyArg_ParseTuple(args, "y*y*y*y*", &key, &nonce, &data, &aad)) return NULL;
    const EVP_CIPHER *cipher = select_aes_gcm(key.len);
    if (!cipher || nonce.len < 8 || nonce.len > 128) {
        PyBuffer_Release(&key); PyBuffer_Release(&nonce); PyBuffer_Release(&data); PyBuffer_Release(&aad);
        PyErr_SetString(PyExc_ValueError, "Invalid AESGCM key or nonce length");
        return NULL;
    }
    PyObject *result = NULL;
    unsigned char *out = (unsigned char *)malloc((size_t)data.len + 32);
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    int outl = 0, finl = 0, tmp = 0;
    if (!out || !ctx) { PyErr_NoMemory(); goto cleanup; }
    if (EVP_EncryptInit_ex(ctx, cipher, NULL, NULL, NULL) != 1 ||
        EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, (int)nonce.len, NULL) != 1 ||
        EVP_EncryptInit_ex(ctx, NULL, NULL, (const unsigned char *)key.buf, (const unsigned char *)nonce.buf) != 1) {
        PyErr_SetString(PyExc_RuntimeError, "EVP_EncryptInit_ex failed"); goto cleanup;
    }
    if (aad.len > 0 && EVP_EncryptUpdate(ctx, NULL, &tmp, (const unsigned char *)aad.buf, (int)aad.len) != 1) {
        PyErr_SetString(PyExc_RuntimeError, "EVP_EncryptUpdate AAD failed"); goto cleanup;
    }
    if (data.len > 0 && EVP_EncryptUpdate(ctx, out, &outl, (const unsigned char *)data.buf, (int)data.len) != 1) {
        PyErr_SetString(PyExc_RuntimeError, "EVP_EncryptUpdate data failed"); goto cleanup;
    }
    if (EVP_EncryptFinal_ex(ctx, out + outl, &finl) != 1 ||
        EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, 16, out + outl + finl) != 1) {
        PyErr_SetString(PyExc_RuntimeError, "EVP_EncryptFinal_ex failed"); goto cleanup;
    }
    result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)(outl + finl + 16));
cleanup:
    if (ctx) EVP_CIPHER_CTX_free(ctx);
    if (out) free(out);
    PyBuffer_Release(&key); PyBuffer_Release(&nonce); PyBuffer_Release(&data); PyBuffer_Release(&aad);
    return result;
}

static PyObject *py_aes_gcm_decrypt(PyObject *self, PyObject *args) {
    Py_buffer key, nonce, data, aad;
    if (!PyArg_ParseTuple(args, "y*y*y*y*", &key, &nonce, &data, &aad)) return NULL;
    const EVP_CIPHER *cipher = select_aes_gcm(key.len);
    if (!cipher || nonce.len < 8 || nonce.len > 128) {
        PyBuffer_Release(&key); PyBuffer_Release(&nonce); PyBuffer_Release(&data); PyBuffer_Release(&aad);
        PyErr_SetString(PyExc_ValueError, "Invalid AESGCM key or nonce length");
        return NULL;
    }
    if (data.len < 16) {
        PyBuffer_Release(&key); PyBuffer_Release(&nonce); PyBuffer_Release(&data); PyBuffer_Release(&aad);
        Py_RETURN_NONE;
    }
    Py_ssize_t ct_len = data.len - 16;
    const unsigned char *ct = (const unsigned char *)data.buf;
    const unsigned char *tag = ct + ct_len;
    unsigned char *out = (unsigned char *)malloc((size_t)ct_len + 16);
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    PyObject *result = NULL;
    int outl = 0, finl = 0, tmp = 0;
    if (!out || !ctx) { PyErr_NoMemory(); goto cleanup; }
    if (EVP_DecryptInit_ex(ctx, cipher, NULL, NULL, NULL) != 1 ||
        EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, (int)nonce.len, NULL) != 1 ||
        EVP_DecryptInit_ex(ctx, NULL, NULL, (const unsigned char *)key.buf, (const unsigned char *)nonce.buf) != 1) {
        PyErr_SetString(PyExc_RuntimeError, "EVP_DecryptInit_ex failed"); goto cleanup;
    }
    if (aad.len > 0 && EVP_DecryptUpdate(ctx, NULL, &tmp, (const unsigned char *)aad.buf, (int)aad.len) != 1) {
        Py_INCREF(Py_None); result = Py_None; goto cleanup;
    }
    if (ct_len > 0 && EVP_DecryptUpdate(ctx, out, &outl, ct, (int)ct_len) != 1) {
        Py_INCREF(Py_None); result = Py_None; goto cleanup;
    }
    if (EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, 16, (void *)tag) != 1 ||
        EVP_DecryptFinal_ex(ctx, out + outl, &finl) <= 0) {
        Py_INCREF(Py_None); result = Py_None; goto cleanup;
    }
    result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)(outl + finl));
cleanup:
    if (ctx) EVP_CIPHER_CTX_free(ctx);
    if (out) free(out);
    PyBuffer_Release(&key); PyBuffer_Release(&nonce); PyBuffer_Release(&data); PyBuffer_Release(&aad);
    return result;
}

static PyObject *py_aes_cbc_crypt(PyObject *self, PyObject *args) {
    Py_buffer key, iv, data;
    int encrypt = 1, pad = 1;
    if (!PyArg_ParseTuple(args, "y*y*y*ii", &key, &iv, &data, &encrypt, &pad)) return NULL;
    const EVP_CIPHER *cipher = select_aes_cbc(key.len);
    if (!cipher || iv.len != 16) {
        PyBuffer_Release(&key); PyBuffer_Release(&iv); PyBuffer_Release(&data);
        PyErr_SetString(PyExc_ValueError, "Invalid AES-CBC key or IV length");
        return NULL;
    }
    unsigned char *out = (unsigned char *)malloc((size_t)data.len + 32);
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    PyObject *result = NULL;
    int outl = 0, finl = 0;
    if (!out || !ctx) { PyErr_NoMemory(); goto cleanup; }
    if (EVP_CipherInit_ex(ctx, cipher, NULL, (const unsigned char *)key.buf, (const unsigned char *)iv.buf, encrypt ? 1 : 0) != 1) {
        PyErr_SetString(PyExc_RuntimeError, "EVP_CipherInit_ex failed"); goto cleanup;
    }
    EVP_CIPHER_CTX_set_padding(ctx, pad ? 1 : 0);
    if (data.len > 0 && EVP_CipherUpdate(ctx, out, &outl, (const unsigned char *)data.buf, (int)data.len) != 1) {
        PyErr_SetString(PyExc_ValueError, "EVP_CipherUpdate failed"); goto cleanup;
    }
    if (EVP_CipherFinal_ex(ctx, out + outl, &finl) != 1) {
        PyErr_SetString(PyExc_ValueError, "AES-CBC final block or padding verification failed"); goto cleanup;
    }
    result = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)(outl + finl));
cleanup:
    if (ctx) EVP_CIPHER_CTX_free(ctx);
    if (out) free(out);
    PyBuffer_Release(&key); PyBuffer_Release(&iv); PyBuffer_Release(&data);
    return result;
}

static PyMethodDef WasmosEvpMethods[] = {
    {"aes_gcm_encrypt", py_aes_gcm_encrypt, METH_VARARGS, "OpenSSL EVP AES-GCM encrypt"},
    {"aes_gcm_decrypt", py_aes_gcm_decrypt, METH_VARARGS, "OpenSSL EVP AES-GCM decrypt"},
    {"aes_cbc_crypt", py_aes_cbc_crypt, METH_VARARGS, "OpenSSL EVP AES-CBC encrypt/decrypt"},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef wasmos_evp_module = {
    PyModuleDef_HEAD_INIT, "_wasmos_evp", "OpenSSL 3.4 EVP bindings for WasmOS Python cryptography", -1, WasmosEvpMethods
};

PyMODINIT_FUNC PyInit__wasmos_evp(void) {
    return PyModule_Create(&wasmos_evp_module);
}
"""

CRYPTOGRAPHY_FILES: dict[str, str] = {
    "__init__.py": '"""OpenSSL 3.4 (`libcrypto.so.3`)-backed `cryptography` package for WasmOS."""\n__version__ = "{version}"\n',
    "exceptions.py": (
        "class UnsupportedAlgorithm(Exception):\n"
        "    def __init__(self, message: str = '', reason=None):\n"
        "        super().__init__(message)\n"
        "        self._reason = reason\n\n"
        "class AlreadyFinalized(Exception): pass\n"
        "class InvalidSignature(Exception): pass\n"
        "class InvalidTag(Exception): pass\n"
        "class InvalidKey(Exception): pass\n"
    ),
    "hazmat/__init__.py": "",
    "hazmat/backends/__init__.py": "def default_backend():\n    return None\n",
    "hazmat/primitives/__init__.py": "",
    "hazmat/primitives/hashes.py": (
        "import hashlib as _hashlib\n"
        "class HashAlgorithm:\n    name = ''\n    digest_size = 0\n    block_size = 64\n"
        "class SHA256(HashAlgorithm):\n    name = 'sha256'\n    digest_size = 32\n    block_size = 64\n"
        "class SHA384(HashAlgorithm):\n    name = 'sha384'\n    digest_size = 48\n    block_size = 128\n"
        "class SHA512(HashAlgorithm):\n    name = 'sha512'\n    digest_size = 64\n    block_size = 128\n"
        "class SHA1(HashAlgorithm):\n    name = 'sha1'\n    digest_size = 20\n    block_size = 64\n"
        "class MD5(HashAlgorithm):\n    name = 'md5'\n    digest_size = 16\n    block_size = 64\n"
        "class Hash:\n"
        "    def __init__(self, algorithm: HashAlgorithm, backend=None):\n"
        "        self._algorithm = algorithm\n        self._h = _hashlib.new(algorithm.name)\n"
        "    def update(self, data: bytes) -> None: self._h.update(data)\n"
        "    def finalize(self) -> bytes: return self._h.digest()\n"
    ),
    "hazmat/primitives/kdf/__init__.py": "",
    "hazmat/primitives/kdf/hkdf.py": (
        "from __future__ import annotations\nimport hashlib, hmac\n"
        "from cryptography.exceptions import AlreadyFinalized, InvalidKey\n"
        "from cryptography.hazmat.primitives.hashes import HashAlgorithm\n"
        "class HKDFExpand:\n"
        "    def __init__(self, algorithm: HashAlgorithm, length: int, info: bytes | None, backend=None):\n"
        "        self._algorithm = algorithm; self._length = length; self._info = b'' if info is None else bytes(info); self._used = False\n"
        "    def derive(self, key_material: bytes) -> bytes:\n"
        "        if self._used: raise AlreadyFinalized('HKDF already used')\n"
        "        self._used = True; hash_fn = getattr(hashlib, self._algorithm.name); okm = bytearray(); t = b''; c = 1\n"
        "        while len(okm) < self._length:\n"
        "            t = hmac.new(bytes(key_material), t + self._info + bytes([c]), hash_fn).digest(); okm.extend(t); c += 1\n"
        "        return bytes(okm[:self._length])\n"
        "    def verify(self, key_material: bytes, expected_key: bytes) -> None:\n"
        "        if not hmac.compare_digest(self.derive(key_material), expected_key): raise InvalidKey('Keys do not match')\n"
        "class HKDF:\n"
        "    def __init__(self, algorithm: HashAlgorithm, length: int, salt: bytes | None, info: bytes | None, backend=None):\n"
        "        self._algorithm = algorithm; self._salt = (b'\\x00' * algorithm.digest_size) if salt is None else bytes(salt)\n"
        "        self._hkdf_expand = HKDFExpand(algorithm, length, info)\n"
        "    def derive(self, key_material: bytes) -> bytes:\n"
        "        prk = hmac.new(self._salt, bytes(key_material), getattr(hashlib, self._algorithm.name)).digest()\n"
        "        return self._hkdf_expand.derive(prk)\n"
        "    def verify(self, key_material: bytes, expected_key: bytes) -> None:\n"
        "        if not hmac.compare_digest(self.derive(key_material), expected_key): raise InvalidKey('Keys do not match')\n"
    ),
    "hazmat/primitives/ciphers/__init__.py": (
        "from cryptography import _wasmos_evp\nfrom . import algorithms, modes\n"
        "class _CBCContext:\n"
        "    def __init__(self, k, iv, enc): self._k = k; self._iv = iv; self._enc = enc; self._b = bytearray()\n"
        "    def update(self, d: bytes) -> bytes: self._b.extend(d); return b''\n"
        "    def finalize(self) -> bytes: return _wasmos_evp.aes_cbc_crypt(self._k, self._iv, bytes(self._b), 1 if self._enc else 0, 0)\n"
        "class Cipher:\n"
        "    def __init__(self, algorithm, mode, backend=None): self.algorithm = algorithm; self.mode = mode\n"
        "    def encryptor(self): return _CBCContext(self.algorithm.key, self.mode.initialization_vector, True)\n"
        "    def decryptor(self): return _CBCContext(self.algorithm.key, self.mode.initialization_vector, False)\n"
    ),
    "hazmat/primitives/ciphers/algorithms.py": (
        "class AES:\n    name = 'AES'\n    block_size = 128\n"
        "    def __init__(self, key: bytes):\n"
        "        b = bytes(key)\n"
        "        if len(b) not in (16, 24, 32): raise ValueError('Invalid AES key size')\n"
        "        self.key = b\n"
    ),
    "hazmat/primitives/ciphers/modes.py": (
        "class CBC:\n    name = 'CBC'\n"
        "    def __init__(self, initialization_vector: bytes):\n"
        "        iv = bytes(initialization_vector)\n"
        "        if len(iv) != 16: raise ValueError('Invalid CBC IV')\n"
        "        self.initialization_vector = iv\n"
    ),
    "hazmat/primitives/ciphers/aead.py": (
        "from __future__ import annotations\nimport os\n"
        "from cryptography import _wasmos_evp\nfrom cryptography.exceptions import InvalidTag\n"
        "class AESGCM:\n"
        "    def __init__(self, key: bytes):\n"
        "        b = bytes(key)\n"
        "        if len(b) not in (16, 24, 32): raise ValueError('AESGCM key must be 128, 192, or 256 bits')\n"
        "        self._key = b\n"
        "    @classmethod\n"
        "    def generate_key(cls, bit_length: int) -> bytes:\n"
        "        if bit_length not in (128, 192, 256): raise ValueError('Invalid bit_length')\n"
        "        return os.urandom(bit_length // 8)\n"
        "    def encrypt(self, nonce: bytes, data: bytes, associated_data: bytes | None) -> bytes:\n"
        "        return _wasmos_evp.aes_gcm_encrypt(self._key, bytes(nonce), bytes(data), b'' if associated_data is None else bytes(associated_data))\n"
        "    def decrypt(self, nonce: bytes, data: bytes, associated_data: bytes | None) -> bytes:\n"
        "        pt = _wasmos_evp.aes_gcm_decrypt(self._key, bytes(nonce), bytes(data), b'' if associated_data is None else bytes(associated_data))\n"
        "        if pt is None: raise InvalidTag('AESGCM tag verification failed')\n"
        "        return pt\n"
    ),
    "fernet.py": (
        "from __future__ import annotations\nimport base64, binascii, hashlib, hmac, os, struct, time\n"
        "from cryptography import _wasmos_evp\n"
        "class InvalidToken(Exception): pass\n"
        "class Fernet:\n"
        "    def __init__(self, key: bytes | str, backend=None):\n"
        "        raw = base64.urlsafe_b64decode(key)\n"
        "        if len(raw) != 32: raise ValueError('Fernet key must be 32 url-safe base64-encoded bytes.')\n"
        "        self._signing_key = raw[:16]; self._encryption_key = raw[16:]\n"
        "    @classmethod\n    def generate_key(cls) -> bytes: return base64.urlsafe_b64encode(os.urandom(32))\n"
        "    def encrypt(self, data: bytes) -> bytes: return self.encrypt_at_time(data, int(time.time()))\n"
        "    def encrypt_at_time(self, data: bytes, current_time: int) -> bytes:\n"
        "        iv = os.urandom(16); ct = _wasmos_evp.aes_cbc_crypt(self._encryption_key, iv, data, 1, 1)\n"
        "        body = b'\\x80' + struct.pack('>Q', current_time) + iv + ct\n"
        "        return base64.urlsafe_b64encode(body + hmac.new(self._signing_key, body, hashlib.sha256).digest())\n"
        "    def decrypt(self, token: bytes | str, ttl: int | None = None) -> bytes:\n"
        "        try: raw = base64.urlsafe_b64decode(token)\n        except Exception as e: raise InvalidToken from e\n"
        "        if not raw or raw[0] != 0x80 or len(raw) < 57: raise InvalidToken\n"
        "        if ttl is not None:\n"
        "            ts = struct.unpack('>Q', raw[1:9])[0]; now = int(time.time())\n"
        "            if ts + ttl < now or now + 60 < ts: raise InvalidToken\n"
        "        if not hmac.compare_digest(raw[-32:], hmac.new(self._signing_key, raw[:-32], hashlib.sha256).digest()): raise InvalidToken\n"
        "        try: return _wasmos_evp.aes_cbc_crypt(self._encryption_key, raw[9:25], raw[25:-32], 0, 1)\n"
        "        except ValueError as e: raise InvalidToken from e\n"
    ),
}


def norm_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name)


def record_hash(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def resolve_pypi_sdist(pypi_name: str, version: str) -> tuple[str, str, dict]:
    url = (
        f"https://pypi.org/pypi/{pypi_name}/json"
        if version == "latest"
        else f"https://pypi.org/pypi/{pypi_name}/{version}/json"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "wasmos-wheels/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    resolved_ver = data["info"]["version"]
    urls = data.get("urls", [])
    sdists = [u for u in urls if u.get("packagetype") == "sdist"]
    if not sdists and version == "latest":
        releases = data.get("releases", {})
        for cand_ver in reversed(list(releases.keys())):
            if any(ch in cand_ver for ch in ("a", "b", "rc", "dev")):
                continue
            cand_sdists = [u for u in releases[cand_ver] if u.get("packagetype") == "sdist"]
            if cand_sdists:
                resolved_ver = cand_ver
                sdists = cand_sdists
                break
    if not sdists:
        raise RuntimeError(f"No sdist found on PyPI for {pypi_name} ({version})")
    return resolved_ver, sdists[0]["url"], data["info"]


def _read_uleb128(buf: bytes, idx: int) -> tuple[int, int]:
    res, shift = 0, 0
    while True:
        b = buf[idx]
        idx += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, idx
        shift += 7


def _read_wasm_str(buf: bytes, idx: int) -> tuple[str, int]:
    length, idx = _read_uleb128(buf, idx)
    return buf[idx : idx + length].decode("utf-8", "replace"), idx + length


def validate_no_unresolved_unwind_imports(raw: bytes, so_name: str) -> None:
    idx = 8
    bad_imports: list[str] = []
    while idx < len(raw):
        sec_id = raw[idx]
        idx += 1
        sec_len, idx = _read_uleb128(raw, idx)
        sec_end = idx + sec_len
        if sec_id == 2:
            count, p = _read_uleb128(raw, idx)
            for _ in range(count):
                mod, p = _read_wasm_str(raw, p)
                field, p = _read_wasm_str(raw, p)
                kind = raw[p]
                p += 1
                if kind == 0:
                    _, p = _read_uleb128(raw, p)
                elif kind == 1:
                    p += 1
                    flags, p = _read_uleb128(raw, p)
                    _, p = _read_uleb128(raw, p)
                    if flags & 1:
                        _, p = _read_uleb128(raw, p)
                elif kind == 2:
                    flags, p = _read_uleb128(raw, p)
                    _, p = _read_uleb128(raw, p)
                    if flags & 1:
                        _, p = _read_uleb128(raw, p)
                elif kind == 3:
                    p += 2
                elif kind == 4:
                    p += 1
                    _, p = _read_uleb128(raw, p)
                if field.startswith("_Unwind_") or field in ("logAPIs", "logUnwinding", "logDWARF"):
                    bad_imports.append(f"{mod}.{field}")
        idx = sec_end
    if bad_imports:
        raise RuntimeError(f"{so_name} contains unresolved unwind imports: {bad_imports}")


def parse_submilli_target_abi_major(raw: bytes) -> int | None:
    if len(raw) < 8 or not raw.startswith(b"\0asm\x01\0\0\0"):
        return None
    idx = 8
    while idx < len(raw):
        sec_id = raw[idx]
        idx += 1
        sec_len, idx = _read_uleb128(raw, idx)
        sec_end = idx + sec_len
        if sec_id == 0:
            name, p = _read_wasm_str(raw, idx)
            if name == "submilli.target":
                payload = raw[p:sec_end]
                if len(payload) >= 6 and payload[:4] == b"smli":
                    return int.from_bytes(payload[4:6], "little")
        idx = sec_end
    return None


def strip_and_validate_wasm_so(
    so_path: pathlib.Path,
    strip_bin: pathlib.Path,
    expected_abi: int | None = None,
) -> None:
    subprocess.run(
        [
            str(strip_bin),
            "--strip-debug",
            "--keep-section=dylink.0",
            "--keep-section=submilli.target",
            "--keep-section=submilli.fork_exports",
            "--keep-section=name",
            str(so_path),
        ],
        check=True,
    )
    raw = so_path.read_bytes()
    if not raw.startswith(b"\0asm\x01\0\0\0"):
        raise RuntimeError(f"{so_path.name} is NOT a WebAssembly binary (magic={raw[:4]!r})")
    if b"dylink.0" not in raw or b"submilli.target" not in raw:
        raise RuntimeError(f"{so_path.name} is missing required dylink.0 or submilli.target section")
    want_abi = ABI_MAJOR if expected_abi is None else expected_abi
    got_abi = parse_submilli_target_abi_major(raw)
    if got_abi != want_abi:
        raise RuntimeError(
            f"{so_path.name} submilli.target ABI major mismatch: expected v{want_abi}, got {got_abi!r}"
        )
    validate_no_unresolved_unwind_imports(raw, so_path.name)


def repack_and_validate_wheel(
    raw_whl: pathlib.Path,
    dist_dir: pathlib.Path,
    strip_bin: pathlib.Path,
) -> pathlib.Path:
    with tempfile.TemporaryDirectory(prefix="repack-whl-") as td:
        tdir = pathlib.Path(td)
        with zipfile.ZipFile(raw_whl, "r") as zf:
            zf.extractall(tdir)

        so_files = sorted(tdir.rglob("*.so"))
        if not so_files:
            raise RuntimeError(
                f"Wheel {raw_whl.name} contains ZERO .so shared objects (C/Rust extension build was skipped!)"
            )
        has_abi3 = any(p.name.endswith(".abi3.so") for p in so_files)
        for so in so_files:
            strip_and_validate_wasm_so(so, strip_bin)

        dist_infos = sorted(tdir.glob("*.dist-info"))
        if len(dist_infos) != 1:
            raise RuntimeError(f"Expected 1 .dist-info in {raw_whl.name}, found {dist_infos}")
        di = dist_infos[0]
        dist_ver = di.name[: -len(".dist-info")]

        tag = "cp38-abi3-linux_wasm64" if has_abi3 and not any(EXT_SUFFIX in p.name for p in so_files) else WHEEL_TAG
        (di / "WHEEL").write_text(
            f"Wheel-Version: 1.0\nGenerator: wasmos-wheels\nRoot-Is-Purelib: false\nTag: {tag}\n",
            encoding="utf-8",
        )

        rec_path = di / "RECORD"
        if rec_path.exists():
            rec_path.unlink()

        rows: list[tuple[str, str, str]] = []
        all_files = sorted(p for p in tdir.rglob("*") if p.is_file())
        for f in all_files:
            rel = f.relative_to(tdir).as_posix()
            b = f.read_bytes()
            rows.append((rel, record_hash(b), str(len(b))))
        rows.append((f"{di.name}/RECORD", "", ""))

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerows(rows)
        rec_path.write_text(buf.getvalue(), encoding="utf-8")

        out_whl = dist_dir / f"{dist_ver}-{tag}.whl"
        if out_whl.exists():
            out_whl.unlink()
        with zipfile.ZipFile(out_whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(p for p in tdir.rglob("*") if p.is_file()):
                zf.write(f, f.relative_to(tdir).as_posix())
        return out_whl


def pack_wheel_from_stage(
    stage: pathlib.Path,
    dist_name: str,
    version: str,
    pypi_info: dict,
    dist_dir: pathlib.Path,
    strip_bin: pathlib.Path,
) -> pathlib.Path:
    norm = norm_dist_name(dist_name)
    di = stage / f"{norm}-{version}.dist-info"
    di.mkdir(parents=True, exist_ok=True)

    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name}",
        f"Version: {version}",
    ]
    summary = (pypi_info.get("summary") or "").strip().splitlines()
    if summary:
        meta_lines.append(f"Summary: {summary[0]}")
    req_py = pypi_info.get("requires_python")
    if req_py:
        meta_lines.append(f"Requires-Python: {req_py}")
    for req_dist in pypi_info.get("requires_dist") or []:
        meta_lines.append(f"Requires-Dist: {req_dist}")
    (di / "METADATA").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
    (di / "WHEEL").write_text(
        f"Wheel-Version: 1.0\nGenerator: wasmos-wheels\nRoot-Is-Purelib: false\nTag: {WHEEL_TAG}\n",
        encoding="utf-8",
    )

    tmp_whl = dist_dir / f".raw-{norm}-{version}.whl"
    with zipfile.ZipFile(tmp_whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(p for p in stage.rglob("*") if p.is_file()):
            zf.write(f, f.relative_to(stage).as_posix())
    try:
        return repack_and_validate_wheel(tmp_whl, dist_dir, strip_bin)
    finally:
        if tmp_whl.exists():
            tmp_whl.unlink()


def extract_sdist(sdist_url: str, dest: pathlib.Path) -> pathlib.Path:
    fname = sdist_url.rsplit("/", 1)[-1]
    archive = dest / fname
    req = urllib.request.Request(sdist_url, headers={"User-Agent": "wasmos-wheels/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        archive.write_bytes(resp.read())
    ext = dest / "extracted"
    ext.mkdir(parents=True, exist_ok=True)
    if fname.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(ext)
    else:
        with tarfile.open(archive, "r:*") as tf:
            tf.extractall(ext)
    subdirs = [d for d in ext.iterdir() if d.is_dir()]
    return subdirs[0] if len(subdirs) == 1 else ext


def apply_wasm64_c_signature_fixes(src_dir: pathlib.Path, entry: dict) -> None:
    """Fix legacy 1-arg `METH_NOARGS` C function definitions so WebAssembly `call_indirect`
    signatures match CPython's 2-argument `PyCFunction(PyObject *, PyObject *)` typedef.
    """
    name = entry["name"]
    if name == "xxhash":
        c_file = src_dir / "src/_xxhash.c"
        if c_file.is_file():
            txt = c_file.read_text(encoding="utf-8")
            patched, n = re.subn(
                r"(static\s+PyObject\s*\*\s*PYXXH(?:32|64|3_64|3_128)_(?:digest|hexdigest|intdigest|copy|reset)\s*\(\s*PYXXH\w+Object\s*\*\s*self)\s*\)",
                r"\1, PyObject *_wasm_unused)",
                txt,
            )
            if n:
                c_file.write_text(patched, encoding="utf-8")
                print(f"[wasm64-fix] Patched {n} METH_NOARGS signatures in {c_file.name}", flush=True)
    elif name == "brotli":
        c_file = src_dir / "python/_brotli.c"
        if c_file.is_file():
            txt = c_file.read_text(encoding="utf-8")
            patched, n = re.subn(
                r"(brotli_(?:Compressor_(?:flush|finish)|Decompressor_(?:is_finished|can_accept_more_data))\s*\(\s*PyBrotli_(?:Compressor|Decompressor)\s*\*\s*self)\s*\)",
                r"\1, PyObject *_wasm_unused)",
                txt,
            )
            if n:
                c_file.write_text(patched, encoding="utf-8")
                print(f"[wasm64-fix] Patched {n} METH_NOARGS signatures in {c_file.name}", flush=True)
    elif name == "ujson":
        utils_h = src_dir / "src/ujson/deps/double-conversion/double-conversion/utils.h"
        if utils_h.is_file():
            txt = utils_h.read_text(encoding="utf-8")
            if "defined(__wasm32__)" in txt and "defined(__wasm64__)" not in txt:
                utils_h.write_text(
                    txt.replace("defined(__wasm32__)", "defined(__wasm32__) || defined(__wasm64__)"),
                    encoding="utf-8",
                )
                print("[wasm64-fix] Added __wasm64__ to double-conversion/utils.h", flush=True)


def build_setuptools_wheel(
    entry: dict,
    sdk_dir: pathlib.Path,
    dist_dir: pathlib.Path,
) -> pathlib.Path:
    tc_dir = sdk_dir / "toolchain"
    sysroot = sdk_dir / "sysroot"
    strip_bin = tc_dir / f"bin/{TRIPLE}-strip"

    ver, sdist_url, _info = resolve_pypi_sdist(entry["pypi"], entry.get("version", "latest"))
    print(f"Building [setuptools] {entry['pypi']}=={ver} from {sdist_url}", flush=True)

    with tempfile.TemporaryDirectory(prefix=f"whl-{entry['name']}-") as td:
        tdir = pathlib.Path(td)
        src_dir = extract_sdist(sdist_url, tdir)
        apply_wasm64_c_signature_fixes(src_dir, entry)
        raw_out = tdir / "raw-out"
        raw_out.mkdir()

        extra_cflags = entry.get("cflags", "")
        extra_ldflags = entry.get("ldflags", "")
        cc = str(tc_dir / f"bin/{TRIPLE}-clang")
        cxx = str(tc_dir / f"bin/{TRIPLE}-clang++")
        cflags = f"-O2 -fPIC -I{sysroot / f'include/python{PY_VERSION}'} -I{sysroot / 'include'} {extra_cflags}".strip()
        ldflags = f"-L{sysroot / 'lib'} {extra_ldflags}".strip()

        env = os.environ.copy()
        env["WASMOS_CROSS_WHEEL"] = "1"
        env["WASMOS_SDK_DIR"] = str(sdk_dir)
        env["WASMOS_EXTRA_CFLAGS"] = extra_cflags
        env["WASMOS_EXTRA_LDFLAGS"] = extra_ldflags
        env["_PYTHON_HOST_PLATFORM"] = "linux-wasm64"
        env["_PYTHON_SYSCONFIGDATA_NAME"] = "_wasmos_sysconfigdata"
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{sdk_dir / 'cross-python'}:{existing_pp}" if existing_pp else str(sdk_dir / "cross-python")
        env["PATH"] = f"{sysroot / 'bin'}:{tc_dir / 'bin'}:{env.get('PATH', '')}"
        env["CC"] = cc
        env["CXX"] = cxx
        env["AR"] = str(tc_dir / f"bin/{TRIPLE}-ar")
        env["RANLIB"] = str(tc_dir / f"bin/{TRIPLE}-ranlib")
        env["CFLAGS"] = cflags
        env["CXXFLAGS"] = cflags
        env["CPPFLAGS"] = f"-I{sysroot / f'include/python{PY_VERSION}'} -I{sysroot / 'include'} {extra_cflags}".strip()
        env["LDFLAGS"] = ldflags
        env["LDSHARED"] = f"{cc} -shared {ldflags}".strip()
        env["PKG_CONFIG_PATH"] = str(sysroot / "lib/pkgconfig")
        env["PKG_CONFIG_LIBDIR"] = str(sysroot / "lib/pkgconfig")
        for k, v in (entry.get("setup_env") or {}).items():
            env[str(k)] = str(v)

        if entry.get("setup_cfg"):
            scfg = src_dir / "setup.cfg"
            prev_cfg = scfg.read_text(encoding="utf-8") + "\n\n" if scfg.is_file() else ""
            scfg.write_text(prev_cfg + str(entry["setup_cfg"]) + "\n", encoding="utf-8")

        pip_cmd = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            str(raw_out),
        ]
        for cs in entry.get("config_settings") or []:
            pip_cmd.append(f"--config-settings={cs}")
        pip_cmd.append(str(src_dir))

        subprocess.run(pip_cmd, env=env, check=True)
        whls = list(raw_out.glob("*.whl"))
        if len(whls) != 1:
            raise RuntimeError(f"Expected 1 built wheel in {raw_out}, found {whls}")
        return repack_and_validate_wheel(whls[0], dist_dir, strip_bin)


def find_workspace_cargo_lock(manifest_path: pathlib.Path, root_stop: pathlib.Path) -> pathlib.Path | None:
    cur = manifest_path.parent
    while True:
        cand = cur / "Cargo.lock"
        if cand.is_file():
            return cand
        if cur == root_stop or cur.parent == cur:
            return None
        cur = cur.parent


def cargo_uses_pyo3_crate(manifest_path: pathlib.Path, src_root: pathlib.Path) -> bool:
    for p in {manifest_path, src_root / "Cargo.toml"}:
        if p.is_file():
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if re.search(r'(?m)^\s*pyo3\s*=', txt):
                return True
    return False


def cargo_has_extension_module_feature(manifest_path: pathlib.Path) -> bool:
    doc = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    return "extension-module" in (doc.get("features") or {})


def prepare_libc_override(base_libc: pathlib.Path, lock_file: pathlib.Path | None) -> pathlib.Path:
    if lock_file is None or not lock_file.is_file():
        return base_libc
    text = lock_file.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r'\[\[package\]\]\s*\nname\s*=\s*"libc"\s*\nversion\s*=\s*"(0\.2\.\d+)"', text)
    if not m:
        return base_libc
    locked_ver = m.group(1)
    toml_path = base_libc / "Cargo.toml"
    base_m = re.search(r'^version\s*=\s*"([^"]+)"', toml_path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    if base_m:
        base_tuple = tuple(int(x) for x in base_m.group(1).split("."))
        locked_tuple = tuple(int(x) for x in locked_ver.split("."))
        # Never downgrade patched libc below the toolchain's bundled version (`-Z build-std`
        # requires at least that version, e.g. 0.2.178 for rustc 1.94.1). Only bump upward
        # when Cargo.lock pins a newer 0.2.x release.
        if locked_tuple <= base_tuple:
            return base_libc
    override_dir = base_libc.parent / "libc-overrides" / f"libc-{locked_ver}"
    if override_dir.is_dir():
        return override_dir
    override_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = override_dir.with_name(f".libc-{locked_ver}.tmp")
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    shutil.copytree(base_libc, tmp_dir)
    t_toml = tmp_dir / "Cargo.toml"
    t_toml.write_text(
        re.sub(r'^version\s*=\s*"[^"]+"', f'version = "{locked_ver}"', t_toml.read_text(encoding="utf-8"), count=1, flags=re.MULTILINE),
        encoding="utf-8",
    )
    tmp_dir.replace(override_dir)
    return override_dir


def build_pyo3_wheel(
    entry: dict,
    sdk_dir: pathlib.Path,
    dist_dir: pathlib.Path,
) -> pathlib.Path:
    tc_dir = sdk_dir / "toolchain"
    sysroot = sdk_dir / "sysroot"
    strip_bin = tc_dir / f"bin/{TRIPLE}-strip"
    rustc_prefix = tc_dir / "rustc"
    rustc_bin = rustc_prefix / "bin/rustc"
    cargo_bin = rustc_prefix / "bin/cargo"
    base_libc = rustc_prefix / "share/wasmos/libc"
    rust_src_lib = rustc_prefix / "lib/rustlib/src/rust/library"
    for req in (rustc_bin, cargo_bin, base_libc / "Cargo.toml", rust_src_lib / "Cargo.toml"):
        if not req.is_file():
            raise RuntimeError(f"Incomplete toolchain rustc at {rustc_prefix} (missing {req})")
    pic_target_json = sdk_dir / f"pic-target/{TRIPLE}.json"
    linker_sh = sdk_dir / "wasm64-rust-pic-linker.sh"
    pyo3_cfg = sdk_dir / f"pyo3-wasm64-cp{PY_NODOT}.txt"

    ver, sdist_url, pypi_info = resolve_pypi_sdist(entry["pypi"], entry.get("version", "latest"))
    print(f"Building [pyo3] {entry['pypi']}=={ver} from {sdist_url}", flush=True)

    with tempfile.TemporaryDirectory(prefix=f"pyo3-{entry['name']}-") as td:
        tdir = pathlib.Path(td)
        src_dir = extract_sdist(sdist_url, tdir)

        pyproj_path = src_dir / "pyproject.toml"
        pyproj = tomllib.loads(pyproj_path.read_text(encoding="utf-8")) if pyproj_path.is_file() else {}
        tool_tbl = pyproj.get("tool") or {}
        maturin = tool_tbl.get("maturin") or {}
        sr_exts = (tool_tbl.get("setuptools-rust") or {}).get("ext-modules") or []
        sr_ext = sr_exts[0] if sr_exts else {}
        project = pyproj.get("project") or {}

        manifest_rel = (
            entry.get("cargo_manifest")
            or maturin.get("manifest-path")
            or sr_ext.get("path")
            or "Cargo.toml"
        )
        manifest_path = (src_dir / manifest_rel).resolve()
        cargo_doc = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        lib_section = cargo_doc.get("lib") or {}
        crate_lib_name = (lib_section.get("name") or cargo_doc["package"]["name"]).replace("-", "_")

        module_name = (
            entry.get("pyo3_module")
            or maturin.get("module-name")
            or sr_ext.get("target")
            or crate_lib_name
        )
        py_src_rel = entry.get("python_source") or maturin.get("python-source")
        if not py_src_rel:
            top_cand = module_name.split(".")[0]
            if (src_dir / "python" / top_cand / "__init__.py").is_file():
                py_src_rel = "python"
            else:
                py_src_rel = "."
        py_src_dir = (src_dir / py_src_rel).resolve()

        # Guard against crates (e.g. `orjson`) whose `build.rs` checks host `#[cfg(target_arch = "x86_64")]`
        # instead of `CARGO_CFG_TARGET_ARCH` and emits `cargo:rustc-cfg=feature="avx512"` on x86_64 runners.
        build_rs = manifest_path.parent / "build.rs"
        if build_rs.is_file():
            br_txt = build_rs.read_text(encoding="utf-8", errors="ignore")
            if "avx512" in br_txt:
                br_txt = re.sub(r'(?m)^\s*println!\([^\n]*avx512[^\n]*\);\s*$', "", br_txt)
                build_rs.write_text(br_txt, encoding="utf-8")

        cargo_features_tbl = cargo_doc.get("features") or {}
        default_feats = list(cargo_features_tbl.get("default") or [])
        no_default = bool(entry.get("no_default_features", False))
        features: list[str] = list(entry.get("cargo_features") or maturin.get("features") or [])
        if any(f in ("avx512", "intrinsics") for f in default_feats):
            no_default = True
            for df in default_feats:
                if df not in ("avx512", "intrinsics") and df not in features:
                    features.append(df)
        if not features:
            if cargo_has_extension_module_feature(manifest_path):
                features.append("extension-module")
            elif cargo_uses_pyo3_crate(manifest_path, src_dir):
                features.append("pyo3/extension-module")

        env = os.environ.copy()
        env["PATH"] = f"{tc_dir / 'bin'}:{rustc_prefix / 'bin'}:{env.get('PATH', '')}"
        env["RUSTC"] = str(rustc_bin)
        env["RUSTC_BOOTSTRAP"] = "1"
        env["__CARGO_TESTS_ONLY_SRC_ROOT"] = str(rust_src_lib)
        env["PYO3_CONFIG_FILE"] = str(pyo3_cfg)
        env.pop("PYO3_NO_PYTHON", None)
        # Only set PYO3_USE_ABI3_FORWARD_COMPATIBILITY when the crate actually uses `abi3`:
        # in pyo3-build-config 0.28+, setting it unconditionally forces `Py_LIMITED_API`,
        # hiding CPython internals needed by `pyo3-ffi`-only crates like `orjson`.
        if "abi3" in manifest_path.read_text(encoding="utf-8", errors="ignore"):
            env["PYO3_USE_ABI3_FORWARD_COMPATIBILITY"] = "1"
        else:
            env.pop("PYO3_USE_ABI3_FORWARD_COMPATIBILITY", None)
        env["PYTHON_SYS_EXECUTABLE"] = sys.executable
        env["CC_wasm64_submilli_linux_musl"] = str(tc_dir / f"bin/{TRIPLE}-clang")
        env["CXX_wasm64_submilli_linux_musl"] = str(tc_dir / f"bin/{TRIPLE}-clang++")
        env["AR_wasm64_submilli_linux_musl"] = str(tc_dir / f"bin/{TRIPLE}-ar")
        env["CFLAGS_wasm64_submilli_linux_musl"] = (
            f"-O2 -fPIC -I{sysroot / f'include/python{PY_VERSION}'} -I{sysroot / 'include'}"
        )
        env["CARGO_PROFILE_RELEASE_STRIP"] = "none"
        env["CARGO_PROFILE_RELEASE_LTO"] = "thin"
        env["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"] = "8"
        env["CARGO_TARGET_WASM64_SUBMILLI_LINUX_MUSL_LINKER"] = str(linker_sh)
        env["CARGO_TARGET_WASM64_SUBMILLI_LINUX_MUSL_RUSTFLAGS"] = (
            f"--sysroot={rustc_prefix} -C relocation-model=pic --cfg rustix_use_libc"
        )

        lock_file = find_workspace_cargo_lock(manifest_path, src_dir)
        libc_dir = prepare_libc_override(base_libc, lock_file)
        patch_args = ["--config", f'patch.crates-io.libc.path="{libc_dir}"']
        if lock_file is None or 'name = "libc"' in lock_file.read_text(encoding="utf-8", errors="ignore"):
            subprocess.run(
                [str(cargo_bin), "update", "-p", "libc", "--manifest-path", str(manifest_path), *patch_args],
                env=env,
                check=False,
            )

        target_dir = sdk_dir / "rust-target-cache"
        cmd = [
            str(cargo_bin),
            "build",
            "--release",
            "--manifest-path",
            str(manifest_path),
            "--target-dir",
            str(target_dir),
            "--target",
            str(pic_target_json),
            *patch_args,
            "-Z",
            "build-std=core,alloc,std,panic_abort",
        ]
        z_help = subprocess.run(
            [str(cargo_bin), "-Z", "help"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if "json-target-spec" in (z_help.stdout or "") + (z_help.stderr or ""):
            cmd.extend(["-Z", "json-target-spec"])
        if no_default:
            cmd.append("--no-default-features")
        if features:
            cmd.extend(["--features", ",".join(features)])
        subprocess.run(cmd, env=env, check=True)

        rel_dir = target_dir / f"{TRIPLE}/release"
        candidates = [
            rel_dir / f"lib{crate_lib_name}.so",
            rel_dir / f"{crate_lib_name}.wasm",
            rel_dir / f"lib{crate_lib_name}.wasm",
            rel_dir / f"{crate_lib_name}.so",
        ]
        built_so = next((c for c in candidates if c.is_file()), None)
        if built_so is None:
            found = [p.name for p in rel_dir.glob("*") if p.is_file() and p.suffix in (".so", ".wasm")]
            raise RuntimeError(f"Expected cdylib for {crate_lib_name} not found in {rel_dir} (found={found})")

        stage = tdir / "wheel-stage"
        stage.mkdir(parents=True, exist_ok=True)
        top_pkg = module_name.split(".")[0]
        cand_pkg = py_src_dir / top_pkg
        if cand_pkg.is_dir() and (cand_pkg / "__init__.py").is_file():
            shutil.copytree(
                cand_pkg,
                stage / top_pkg,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.c", "*.rs"),
            )
        elif py_src_rel != "." and py_src_dir.is_dir():
            for child in py_src_dir.iterdir():
                if child.is_dir() and (child / "__init__.py").is_file():
                    shutil.copytree(child, stage / child.name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                elif child.suffix in (".py", ".pyi"):
                    shutil.copy2(child, stage / child.name)
        for extra_pkg in entry.get("extra_packages") or []:
            ep_src = py_src_dir / extra_pkg
            if ep_src.is_dir() and not (stage / extra_pkg).exists():
                shutil.copytree(ep_src, stage / extra_pkg, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

        # Maturin mixed Rust/Python layout: when `<pkg>/__init__.py` exists and `module-name`
        # has no dot, place the native extension at `<pkg>/<pkg>.cpython-313-...so` so `<pkg>/__init__.py`
        # does not shadow a top-level `<pkg>.so` and `from .<pkg> import *` succeeds!
        if "." not in module_name and (stage / module_name / "__init__.py").is_file():
            so_rel = pathlib.Path(module_name, module_name)
        else:
            so_rel = pathlib.Path(*module_name.split("."))
        so_dst = stage / f"{so_rel.as_posix()}{EXT_SUFFIX}"
        so_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built_so, so_dst)

        dist_name = project.get("name") or entry["pypi"]
        return pack_wheel_from_stage(stage, dist_name, ver, pypi_info, dist_dir, strip_bin)


def build_openssl_cryptography_wheel(
    entry: dict,
    sdk_dir: pathlib.Path,
    dist_dir: pathlib.Path,
) -> pathlib.Path:
    tc_dir = sdk_dir / "toolchain"
    sysroot = sdk_dir / "sysroot"
    strip_bin = tc_dir / f"bin/{TRIPLE}-strip"
    cc = tc_dir / f"bin/{TRIPLE}-clang"

    ver, _url, pypi_info = resolve_pypi_sdist("cryptography", entry.get("version", "latest"))
    # Strip `cffi` requirement since `_wasmos_evp` links directly to `libcrypto.so.3` without `libffi`!
    filtered_info = dict(pypi_info)
    filtered_info["requires_dist"] = [
        r for r in (pypi_info.get("requires_dist") or []) if not r.lstrip().startswith("cffi")
    ]

    with tempfile.TemporaryDirectory(prefix="whl-cryptography-") as td:
        tdir = pathlib.Path(td)
        c_src = tdir / "_wasmos_evp.c"
        c_src.write_text(WASMOS_EVP_C, encoding="utf-8")

        stage = tdir / "stage"
        pkg = stage / "cryptography"
        pkg.mkdir(parents=True, exist_ok=True)
        for rel, content in CRYPTOGRAPHY_FILES.items():
            dst = pkg / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content.replace("{version}", ver), encoding="utf-8")

        so_out = pkg / f"_wasmos_evp{EXT_SUFFIX}"
        subprocess.run(
            [
                str(cc),
                "-O2",
                "-fPIC",
                "-shared",
                f"-I{sysroot / f'include/python{PY_VERSION}'}",
                f"-I{sysroot / 'include'}",
                f"-L{sysroot / 'lib'}",
                str(c_src),
                "-lcrypto",
                "-o",
                str(so_out),
            ],
            check=True,
        )
        return pack_wheel_from_stage(stage, "cryptography", ver, filtered_info, dist_dir, strip_bin)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("packages", help="Comma-separated wheel names from wheels.toml or 'all'")
    parser.add_argument("--manifest", type=pathlib.Path, default=pathlib.Path("wheels.toml"))
    parser.add_argument("--sdk-dir", type=pathlib.Path, default=pathlib.Path("/tmp/wasmos-sdk"))
    parser.add_argument("--dist-dir", type=pathlib.Path, default=pathlib.Path("dist"))
    parser.add_argument("--python-version", default="", help="Target Python minor version (e.g. 3.12, 3.13, 3.14)")
    parser.add_argument("--abi", type=int, default=None, help="Expected WasmOS ABI major version")
    parser.add_argument("--continue-on-error", action="store_true")
    args = parser.parse_args()

    sdk_resolved = args.sdk_dir.resolve()
    py_ver = args.python_version.strip()
    if not py_ver:
        ver_file = sdk_resolved / "sdk-python-version.txt"
        py_ver = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else "3.13"
    abi_major = args.abi
    if abi_major is None:
        abi_file = sdk_resolved / "sdk-abi-major.txt"
        abi_major = int(abi_file.read_text(encoding="utf-8").strip()) if abi_file.is_file() else 1
    configure_python_version(py_ver, abi_major)
    print(f"Target Python: {PY_VERSION} (ABI v{ABI_MAJOR}, wheel tag={WHEEL_TAG}, ext_suffix={EXT_SUFFIX})", flush=True)

    doc = tomllib.loads(args.manifest.read_text(encoding="utf-8"))
    by_name = {w["name"]: w for w in doc.get("wheel", [])}
    wanted = list(by_name.keys()) if args.packages.strip() == "all" else [x.strip() for x in args.packages.split(",") if x.strip()]

    args.dist_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, str]] = []
    failures: list[str] = []

    for name in wanted:
        if name not in by_name:
            raise SystemExit(f"Unknown package {name!r} in wheels.toml")
        entry = by_name[name]
        driver = entry["driver"]
        print(f"\n==================== {name} ({driver}) ====================", flush=True)
        try:
            if driver == "setuptools":
                whl = build_setuptools_wheel(entry, args.sdk_dir.resolve(), args.dist_dir.resolve())
            elif driver == "pyo3":
                whl = build_pyo3_wheel(entry, args.sdk_dir.resolve(), args.dist_dir.resolve())
            elif driver == "openssl-cryptography":
                whl = build_openssl_cryptography_wheel(entry, args.sdk_dir.resolve(), args.dist_dir.resolve())
            else:
                raise RuntimeError(f"Unknown driver {driver!r}")
            print(f"[OK] {name} -> {whl.name} ({whl.stat().st_size:,} bytes)", flush=True)
            results.append({"name": name, "status": "ok", "wheel": whl.name})
        except Exception as exc:
            print(f"[FAIL] {name}: {exc}", flush=True)
            results.append({"name": name, "status": "failed", "error": str(exc)})
            failures.append(name)
            if not args.continue_on_error:
                raise

    report = args.dist_dir / f"report-{os.getpid()}.json"
    report.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    if failures:
        raise SystemExit(f"Failed wheels ({len(failures)}/{len(wanted)}): {', '.join(failures)}")


if __name__ == "__main__":
    main()
