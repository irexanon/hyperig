"""Cryptographic primitives for Instagram Android v457.0.0.55.73 (spec/30-crypto.md & spec/98-vectors/)."""
import base64
import ctypes
import ctypes.util
import hashlib
import hmac
import json
import secrets
import struct
import time
from typing import Any, Optional

from .constants import FALLBACK_RSA_KEY_ID, FALLBACK_RSA_PUB_KEY_PEM, SHORTCODE_ALPHABET

try:
    from cryptography.hazmat.primitives import serialization as _crypto_ser
    from cryptography.hazmat.primitives.asymmetric import padding as _crypto_pad
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _CryptoAESGCM
    _HAS_CRYPTOGRAPHY = True
except Exception:
    _HAS_CRYPTOGRAPHY = False

_LIBCRYPTO: Optional[ctypes.CDLL] = None


def _load_libcrypto() -> ctypes.CDLL:
    global _LIBCRYPTO
    if _LIBCRYPTO is not None:
        return _LIBCRYPTO
    lib_name = ctypes.util.find_library("crypto") or "libcrypto.so.3"
    lib = ctypes.CDLL(lib_name)
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_aes_256_gcm.restype = ctypes.c_void_p
    lib.EVP_EncryptInit_ex.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p
    ]
    lib.EVP_EncryptInit_ex.restype = ctypes.c_int
    lib.EVP_EncryptUpdate.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int
    ]
    lib.EVP_EncryptUpdate.restype = ctypes.c_int
    lib.EVP_EncryptFinal_ex.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)
    ]
    lib.EVP_EncryptFinal_ex.restype = ctypes.c_int
    lib.EVP_CIPHER_CTX_ctrl.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p
    ]
    lib.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
    _LIBCRYPTO = lib
    return lib


def _aes256_gcm_encrypt(key: bytes, iv: bytes, plaintext: bytes, aad: bytes) -> tuple[bytes, bytes]:
    """AES-256-GCM returning (ciphertext, tag_16b) via cryptography or system OpenSSL libcrypto."""
    if _HAS_CRYPTOGRAPHY:
        ct_and_tag = _CryptoAESGCM(key).encrypt(iv, plaintext, aad)
        return ct_and_tag[:-16], ct_and_tag[-16:]

    lib = _load_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise RuntimeError("EVP_CIPHER_CTX_new failed")
    try:
        if lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_256_gcm(), None, key, iv) != 1:
            raise RuntimeError("EVP_EncryptInit_ex failed")
        outl = ctypes.c_int(0)
        if aad and lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(outl), aad, len(aad)) != 1:
            raise RuntimeError("EVP_EncryptUpdate(AAD) failed")
        ct_buf = ctypes.create_string_buffer(len(plaintext) + 16)
        if lib.EVP_EncryptUpdate(ctx, ct_buf, ctypes.byref(outl), plaintext, len(plaintext)) != 1:
            raise RuntimeError("EVP_EncryptUpdate(PT) failed")
        total_len = outl.value
        final_buf = ctypes.create_string_buffer(16)
        tmpl = ctypes.c_int(0)
        if lib.EVP_EncryptFinal_ex(ctx, final_buf, ctypes.byref(tmpl)) != 1:
            raise RuntimeError("EVP_EncryptFinal_ex failed")
        tag_buf = ctypes.create_string_buffer(16)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, 0x10, 16, tag_buf) != 1:  # EVP_CTRL_GCM_GET_TAG = 0x10
            raise RuntimeError("EVP_CIPHER_CTX_ctrl(GET_TAG) failed")
        return ct_buf.raw[:total_len] + final_buf.raw[: tmpl.value], tag_buf.raw
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _read_der_tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    tag = data[pos]
    pos += 1
    length = data[pos]
    pos += 1
    if length & 0x80:
        nbytes = length & 0x7F
        length = int.from_bytes(data[pos : pos + nbytes], "big")
        pos += nbytes
    return tag, data[pos : pos + length], pos + length


def _rsa_pkcs1v15_encrypt(pem_str: str, plaintext: bytes) -> bytes:
    """RSAES-PKCS1-v1_5 encryption via cryptography or pure-Python ASN.1 DER fallback."""
    pem = normalize_pem_public_key(pem_str)
    if _HAS_CRYPTOGRAPHY:
        pub = _crypto_ser.load_pem_public_key(pem.encode("utf-8"))
        return pub.encrypt(plaintext, _crypto_pad.PKCS1v15())

    lines = [ln.strip() for ln in pem.splitlines() if ln.strip() and not ln.strip().startswith("-----")]
    der = base64.b64decode("".join(lines))
    tag, spki, _ = _read_der_tlv(der, 0)
    if tag != 0x30:
        raise ValueError("Invalid SPKI DER")
    _, _, pos = _read_der_tlv(spki, 0)
    tag, bit_str, _ = _read_der_tlv(spki, pos)
    if tag != 0x03 or bit_str[0] != 0x00:
        raise ValueError("Invalid SPKI BIT STRING")
    tag, rsa_seq, _ = _read_der_tlv(bit_str[1:], 0)
    if tag != 0x30:
        raise ValueError("Invalid RSAPublicKey DER")
    _, n_bytes, pos = _read_der_tlv(rsa_seq, 0)
    _, e_bytes, _ = _read_der_tlv(rsa_seq, pos)
    n = int.from_bytes(n_bytes, "big")
    e = int.from_bytes(e_bytes, "big")
    k = (n.bit_length() + 7) // 8
    ps_len = k - len(plaintext) - 3
    if ps_len < 8:
        raise ValueError("Plaintext too long for RSA key")
    ps = bytes(secrets.randbelow(255) + 1 for _ in range(ps_len))
    em = b"\x00\x02" + ps + b"\x00" + plaintext
    return pow(int.from_bytes(em, "big"), e, n).to_bytes(k, "big")


def compute_jazoest(phone_id: str) -> str:
    """Exact jazoest checksum: '2' + str(sum(UTF-16/ASCII code units)) (spec/40-auth.md & spec/98-vectors/jazoest.json)."""
    if not phone_id:
        return ""
    return "2" + str(sum(ord(ch) for ch in str(phone_id)))


def format_signed_body(payload: dict[str, Any]) -> str:
    """Format unsigned-prefix Android signed_body=SIGNATURE.<compact_json> (spec/30-crypto.md Section 1)."""
    return "SIGNATURE." + json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def normalize_pem_public_key(raw: str) -> str:
    """Decode Base64-wrapped PEM returned by ig-set-password-encryption-pub-key header."""
    s = (raw or "").strip()
    if not s:
        return ""
    if "\\n" in s and "\n" not in s:
        s = s.replace("\\n", "\n")
    if "BEGIN PUBLIC KEY" in s:
        return s
    try:
        decoded = base64.b64decode(s).decode("utf-8", errors="strict")
        if "BEGIN PUBLIC KEY" in decoded:
            return decoded.strip()
    except Exception:
        pass
    return s


def encrypt_password(
    password: str,
    key_id: Optional[int] = None,
    pub_key_pem: Optional[str] = None,
    timestamp: Optional[int] = None,
    *,
    outer_version: Optional[int] = None,
    aes_key: Optional[bytes] = None,
    iv: Optional[bytes] = None,
    rsa_encrypted_key: Optional[bytes] = None,
) -> str:
    """
    Exact native CryptoPubNative.encryptNative (libcoremerged.so 0x5bfc0, spec/30-crypto.md & spec/98-vectors/crypto.json):
      #PWD_INSTAGRAM:<outer_version>:<ts>:<base64(envelope)>
    Envelope layout (288 + N bytes):
      [0]        envelope_version = 1
      [1]        key_id & 0xFF
      [2..13]    iv (12 random bytes)
      [14..15]   len(rsa_ct) = 256 (little-endian uint16)
      [16..271]  RSA-2048-PKCS#1v1.5(aes_256_key) (256 bytes)
      [272..287] AES-256-GCM 16-byte authentication tag
      [288..]    AES-256-GCM ciphertext (AAD = UTF8(ts))
    """
    use_dynamic = bool(key_id is not None and pub_key_pem)
    eff_key_id = int(key_id) if use_dynamic else FALLBACK_RSA_KEY_ID
    eff_pem = str(pub_key_pem) if use_dynamic else FALLBACK_RSA_PUB_KEY_PEM
    eff_outer = int(outer_version) if outer_version is not None else (4 if use_dynamic else 1)

    ts = int(timestamp if timestamp is not None else time.time())
    ts_str = str(ts)

    eff_aes_key = aes_key if aes_key is not None else secrets.token_bytes(32)
    eff_iv = iv if iv is not None else secrets.token_bytes(12)
    aad = ts_str.encode("ascii")

    eff_rsa_ct = rsa_encrypted_key if rsa_encrypted_key is not None else _rsa_pkcs1v15_encrypt(eff_pem, eff_aes_key)
    ciphertext, tag = _aes256_gcm_encrypt(eff_aes_key, eff_iv, password.encode("utf-8"), aad)

    envelope = (
        bytes([1, eff_key_id & 0xFF])
        + eff_iv
        + struct.pack("<H", len(eff_rsa_ct))
        + eff_rsa_ct
        + tag
        + ciphertext
    )
    b64_env = base64.b64encode(envelope).decode("ascii")
    return f"#PWD_INSTAGRAM:{eff_outer}:{ts_str}:{b64_env}"


def totp_generate_code(secret: str, for_time: Optional[int] = None, digits: int = 6, interval: int = 30) -> str:
    """RFC 6238 TOTP (SHA-1) code generator (verified against spec/98-vectors/crypto.json)."""
    cleaned = "".join((secret or "").strip().upper().split())
    if not cleaned:
        return ""
    pad_len = (-len(cleaned)) % 8
    key = base64.b32decode(cleaned + ("=" * pad_len), casefold=True)
    counter = int((for_time if for_time is not None else time.time()) // interval)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code_int).zfill(digits)


def media_pk_to_code(pk: int | str) -> str:
    """Convert numeric media pk to Instagram Base-64 URL shortcode (spec/70-models.md & spec/98-vectors/shortcode.json)."""
    n = int(str(pk).split("_")[0])
    if n == 0:
        return SHORTCODE_ALPHABET[0]
    chars = []
    while n > 0:
        n, rem = divmod(n, 64)
        chars.append(SHORTCODE_ALPHABET[rem])
    return "".join(reversed(chars))


def media_code_to_pk(code: str) -> int:
    """Convert Instagram Base-64 URL shortcode to numeric media pk (spec/70-models.md & spec/98-vectors/shortcode.json)."""
    c = (code or "").strip()
    if len(c) > 28:
        c = c[:-28]
    pk = 0
    for ch in c:
        idx = SHORTCODE_ALPHABET.find(ch)
        if idx < 0:
            raise ValueError(f"Invalid Instagram shortcode character: {ch!r}")
        pk = pk * 64 + idx
    return pk


def new_client_context() -> str:
    """Generate a unique 64-bit numeric client_context / mutation_token (spec/52-rest-direct-v2.md)."""
    ts_ms = int(time.time() * 1000)
    rand_22 = secrets.randbits(22)
    return str((ts_ms << 22) | rand_22)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
