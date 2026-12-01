"""TCompactProtocol Thrift codec, MQTToT framing, and TLS+Proxy socket transport (spec/90 & spec/91)."""
import base64
import socket
import ssl
import struct
import threading
import time
import zlib
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

from .constants import APP_ID, TOPIC_ID_TO_NAME, TOPIC_NAME_TO_ID

DEFAULT_MQTT_TOPICS = [
    146,  # /ig_message_sync
    149,  # /ig_realtime_sub
    133,  # /ig_send_message_response
    135,  # /ig_sub_iris_response
    150,  # /t_region_hint
    152,  # /iris_server_reset
    88,   # /pubsub
]

FBNS_MQTT_TOPICS = [
    76,   # /fbns_msg
    80,   # /fbns_reg_resp
    118,  # /fbns_msg_hp
]


class ThriftCompactWriter:
    """Minimal TCompactProtocol Thrift writer matching spec/90-realtime.md & spec/98-vectors/thrift.json."""

    CT_STOP = 0x00
    CT_BOOLEAN_TRUE = 0x01
    CT_BOOLEAN_FALSE = 0x02
    CT_BYTE = 0x03
    CT_I32 = 0x05
    CT_I64 = 0x06
    CT_BINARY = 0x08
    CT_LIST = 0x09
    CT_MAP = 0x0B
    CT_STRUCT = 0x0C

    def __init__(self) -> None:
        self.buf = bytearray()
        self._field_stack: list[int] = []
        self._last_field_id = 0

    def to_bytes(self) -> bytes:
        return bytes(self.buf)

    def write_varint(self, n: int) -> None:
        n &= 0xFFFFFFFFFFFFFFFF
        while True:
            if (n & ~0x7F) == 0:
                self.buf.append(n)
                return
            self.buf.append((n & 0x7F) | 0x80)
            n >>= 7

    @staticmethod
    def zigzag32(n: int) -> int:
        return ((n << 1) ^ (n >> 31)) & 0xFFFFFFFF

    @staticmethod
    def zigzag64(n: int) -> int:
        return ((n << 1) ^ (n >> 63)) & 0xFFFFFFFFFFFFFFFF

    def write_struct_begin(self) -> None:
        self._field_stack.append(self._last_field_id)
        self._last_field_id = 0

    def write_struct_end(self) -> None:
        self.buf.append(self.CT_STOP)
        self._last_field_id = self._field_stack.pop()

    def write_field_begin(self, field_id: int, compact_type: int) -> None:
        delta = field_id - self._last_field_id
        if 0 < delta <= 15:
            self.buf.append((delta << 4) | compact_type)
        else:
            self.buf.append(compact_type)
            self.write_varint(self.zigzag32(field_id))
        self._last_field_id = field_id

    def write_bool_field(self, field_id: int, val: bool) -> None:
        self.write_field_begin(field_id, self.CT_BOOLEAN_TRUE if val else self.CT_BOOLEAN_FALSE)

    def write_byte_field(self, field_id: int, val: int) -> None:
        self.write_field_begin(field_id, self.CT_BYTE)
        self.buf.append(val & 0xFF)

    def write_i32_field(self, field_id: int, val: int) -> None:
        self.write_field_begin(field_id, self.CT_I32)
        self.write_varint(self.zigzag32(val))

    def write_i64_field(self, field_id: int, val: int) -> None:
        self.write_field_begin(field_id, self.CT_I64)
        self.write_varint(self.zigzag64(val))

    def write_string_field(self, field_id: int, val: str) -> None:
        self.write_field_begin(field_id, self.CT_BINARY)
        raw = val.encode("utf-8")
        self.write_varint(len(raw))
        self.buf.extend(raw)

    def write_i32_list_field(self, field_id: int, items: list[int]) -> None:
        self.write_field_begin(field_id, self.CT_LIST)
        count = len(items)
        if count <= 14:
            self.buf.append((count << 4) | self.CT_I32)
        else:
            self.buf.append(0xF0 | self.CT_I32)
            self.write_varint(count)
        for item in items:
            self.write_varint(self.zigzag32(item))

    def write_string_map_field(self, field_id: int, mapping: dict[str, str]) -> None:
        self.write_field_begin(field_id, self.CT_MAP)
        if not mapping:
            self.buf.append(0)
            return
        self.write_varint(len(mapping))
        self.buf.append((self.CT_BINARY << 4) | self.CT_BINARY)
        for k, v in mapping.items():
            kb = str(k).encode("utf-8")
            vb = str(v).encode("utf-8")
            self.write_varint(len(kb))
            self.buf.extend(kb)
            self.write_varint(len(vb))
            self.buf.extend(vb)


def encode_mqtt_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value % 128
        value //= 128
        if value > 0:
            byte |= 0x80
        out.append(byte)
        if value == 0:
            break
    return bytes(out)


def build_mqttot_connect_packet(
    *,
    device_id_uuid: str,
    user_id: int,
    user_agent: str,
    auth_token: str = "",
    region_hint: str = "",
    session_id_ms: Optional[int] = None,
    subscribe_topics: Optional[list[int]] = None,
    keepalive_sec: int = 60,
    connect_flags: int = 0xC2,
    client_type: str = "cookie_auth",
    app_specific_info: Optional[dict[str, str]] = None,
    client_identifier: Optional[str] = None,
    device_secret: str = "",
    client_stack: int = 4,
    luid: Optional[int] = None,
) -> tuple[bytes, bytes, bytes]:
    """Build exact MQTToT CONNECT packet (spec/90-realtime.md & spec/91-fbns-and-attestation.md)."""
    sess_ms = int(time.time() * 1000) if session_id_ms is None else int(session_id_ms)
    topics = DEFAULT_MQTT_TOPICS if subscribe_topics is None else subscribe_topics
    client_id_val = device_id_uuid[:20] if client_identifier is None else client_identifier
    app_info = {"app_id": APP_ID} if app_specific_info is None else app_specific_info

    w = ThriftCompactWriter()
    w.write_struct_begin()
    w.write_string_field(1, client_id_val)

    # Field 4: ClientInfo struct
    w.write_field_begin(4, ThriftCompactWriter.CT_STRUCT)
    w.write_struct_begin()
    w.write_i64_field(1, int(user_id))
    w.write_string_field(2, user_agent)
    w.write_i64_field(3, 183)
    w.write_i64_field(4, 0)
    w.write_i32_field(5, 1)
    w.write_bool_field(6, True)
    w.write_bool_field(7, True)
    w.write_string_field(8, device_id_uuid)
    w.write_bool_field(9, True)
    w.write_i32_field(10, 1)
    w.write_i32_field(11, 0)
    w.write_i64_field(12, sess_ms)
    w.write_i32_list_field(14, topics)
    w.write_string_field(15, client_type)
    w.write_i64_field(16, int(APP_ID))
    if region_hint:
        w.write_string_field(19, region_hint)
    w.write_string_field(20, device_secret)
    w.write_byte_field(21, client_stack)
    if luid is not None:
        w.write_i64_field(26, int(luid))
    w.write_struct_end()

    if auth_token:
        w.write_string_field(5, auth_token)
    if app_info:
        w.write_string_map_field(10, app_info)
    w.write_struct_end()

    raw_thrift = w.to_bytes()
    compressed = zlib.compress(raw_thrift, level=9)
    var_hdr = b"\x00\x06MQTToT\x03" + bytes([connect_flags & 0xFF]) + struct.pack(">H", keepalive_sec)
    body = var_hdr + compressed
    packet = bytes([0x10]) + encode_mqtt_varint(len(body)) + body
    return packet, compressed, raw_thrift


def build_mqtt_publish_qos1(topic: str, packet_id: int, payload_bytes: bytes, compress: bool = True) -> bytes:
    """Build QoS 1 MQTT PUBLISH packet with zlib-compressed payload and numeric topic ID if mapped."""
    wire_topic = str(TOPIC_NAME_TO_ID.get(topic, topic)).encode("utf-8")
    wire_payload = zlib.compress(payload_bytes, level=9) if compress else payload_bytes
    body = struct.pack(">H", len(wire_topic)) + wire_topic + struct.pack(">H", packet_id & 0xFFFF) + wire_payload
    return bytes([0x32]) + encode_mqtt_varint(len(body)) + body


def build_mqtt_puback(packet_id: int) -> bytes:
    return b"\x40\x02" + struct.pack(">H", packet_id & 0xFFFF)


def build_mqtt_pingreq() -> bytes:
    return b"\xC0\x00"


def build_mqtt_disconnect() -> bytes:
    return b"\xE0\x00"


def resolve_topic_name(raw_topic: str) -> str:
    if raw_topic.isdigit():
        return TOPIC_ID_TO_NAME.get(int(raw_topic), raw_topic)
    return raw_topic


def maybe_decompress(data: bytes) -> bytes:
    if not data:
        return b""
    if len(data) >= 2 and data[0] == 0x78 and data[1] in (0x01, 0x5E, 0x9C, 0xDA):
        try:
            return zlib.decompress(data)
        except Exception:
            pass
    try:
        return zlib.decompress(data)
    except Exception:
        return data


class SocketMQTToTTransport:
    """Thread-safe TLS socket transport for MQTToT & FBNS with RFC 7231 HTTP CONNECT and SOCKS5 remote-DNS support."""

    def __init__(
        self,
        host: str,
        port: int = 443,
        proxy: Optional[str] = None,
        timeout: float = 20.0,
        tls_verify: bool | str = True,
    ) -> None:
        self.host = host
        self.port = port
        self.proxy = proxy
        self.timeout = timeout
        self.tls_verify = tls_verify
        self.sock: Optional[ssl.SSLSocket] = None
        self._send_lock = threading.Lock()

    def _create_proxy_connection(self) -> socket.socket:
        proxy = (self.proxy or "").strip()
        if "://" not in proxy:
            proxy = f"http://{proxy}"
        parsed = urlsplit(proxy)
        scheme = (parsed.scheme or "http").lower()
        if not parsed.hostname or parsed.port is None:
            raise ValueError(f"Unsupported realtime proxy URL: {self.proxy}")

        if scheme in ("http", "https"):
            raw = socket.create_connection((parsed.hostname, parsed.port), timeout=self.timeout)
            lines = [
                f"CONNECT {self.host}:{self.port} HTTP/1.1",
                f"Host: {self.host}:{self.port}",
                "Proxy-Connection: Keep-Alive",
            ]
            if parsed.username is not None or parsed.password is not None:
                user = unquote(parsed.username or "")
                pw = unquote(parsed.password or "")
                token = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
                lines.append(f"Proxy-Authorization: Basic {token}")
            raw.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
            resp = bytearray()
            while b"\r\n\r\n" not in resp:
                ch = raw.recv(1)
                if not ch:
                    raw.close()
                    raise ConnectionError("HTTP proxy closed connection during CONNECT")
                resp.extend(ch)
                if len(resp) > 16384:
                    raw.close()
                    raise ConnectionError("HTTP proxy response header too large")
            status_line = resp.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or not parts[0].startswith("HTTP/") or int(parts[1]) != 200:
                raw.close()
                raise ConnectionError(f"HTTP proxy CONNECT failed: {status_line}")
            return raw

        if scheme in ("socks5", "socks5h", "socks4", "socks4a"):
            import socks  # PySocks

            stype = socks.SOCKS5 if "5" in scheme else socks.SOCKS4
            s = socks.socksocket()
            s.settimeout(self.timeout)
            s.set_proxy(
                stype,
                parsed.hostname,
                parsed.port,
                rdns=True,  # Always remote DNS (ATYP=0x03) — spec/91 Sec 1.2
                username=unquote(parsed.username) if parsed.username is not None else None,
                password=unquote(parsed.password) if parsed.password is not None else None,
            )
            s.connect((self.host, self.port))
            return s

        raise ValueError(f"Unsupported proxy scheme for MQTToT: {scheme}")

    def connect(self) -> ssl.SSLSocket:
        raw = self._create_proxy_connection() if self.proxy else socket.create_connection((self.host, self.port), timeout=self.timeout)
        if isinstance(self.tls_verify, str):
            ctx = ssl.create_default_context(cafile=self.tls_verify)
        elif self.tls_verify is False:
            ctx = ssl._create_unverified_context()
        else:
            ctx = ssl.create_default_context()
        tls_sock = ctx.wrap_socket(raw, server_hostname=self.host)
        tls_sock.settimeout(self.timeout)
        self.sock = tls_sock
        return tls_sock

    def send(self, packet: bytes) -> None:
        with self._send_lock:
            sock = self.sock
            if sock is None:
                raise ConnectionError("MQTToT socket is not connected")
            sock.sendall(packet)

    def recv_exact(self, n: int) -> bytes:
        sock = self.sock
        if sock is None:
            raise ConnectionError("MQTToT socket is not connected")
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("MQTToT socket closed by peer")
            buf.extend(chunk)
        return bytes(buf)

    def read_packet(self) -> tuple[int, int, bytes]:
        first = self.recv_exact(1)[0]
        ptype = (first >> 4) & 0x0F
        pflags = first & 0x0F
        mult = 1
        rem_len = 0
        while True:
            b = self.recv_exact(1)[0]
            rem_len += (b & 0x7F) * mult
            if (b & 0x80) == 0:
                break
            mult *= 128
            if mult > 128**4:
                raise ConnectionError("Malformed MQTT remaining length")
        body = self.recv_exact(rem_len) if rem_len > 0 else b""
        return ptype, pflags, body

    def close(self) -> None:
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
