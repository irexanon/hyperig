"""MQTToT Realtime (edge-mqtt.facebook.com) and FBNS Push (mqtt-mini.facebook.com) clients (spec/90 & spec/91)."""
import json
import logging
import struct
import threading
import time
from typing import Any, Callable, Optional

from .constants import (
    APP_ID,
    HOST_FBNS,
    HOST_FBNS_PORT,
    HOST_MQTT,
    HOST_MQTT_PORT,
    IG_PACKAGE_NAME,
)
from .crypto import new_client_context
from .thrift_mqtt import (
    DEFAULT_MQTT_TOPICS,
    FBNS_MQTT_TOPICS,
    SocketMQTToTTransport,
    build_mqtt_disconnect,
    build_mqtt_pingreq,
    build_mqtt_puback,
    build_mqtt_publish_qos1,
    build_mqttot_connect_packet,
    maybe_decompress,
    resolve_topic_name,
)

log = logging.getLogger("igproto.realtime")


def _extract_json_payload(raw: bytes) -> Any:
    """Decode a decompressed MQTT/Iris/FBNS payload, skipping any binary envelope prefix before JSON."""
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    # Iris / RealtimeSub payloads sometimes prefix a small Thrift/binary header before the JSON payload
    for idx, ch in enumerate(text):
        if ch in "{[":
            try:
                return json.loads(text[idx:])
            except Exception:
                continue
    return None


class _BaseMqttClient:
    def __init__(self, client: Any, host: str, port: int = 443, keepalive: int = 20) -> None:
        self.client = client
        self.host = host
        self.port = port
        self.keepalive = keepalive
        self.transport = SocketMQTToTTransport(
            host=host,
            port=port,
            proxy=getattr(client, "proxy", None),
            timeout=20.0,
            tls_verify=getattr(client, "tls_verify", True),
        )
        self.connected = False
        self._packet_id = 1
        self._pid_lock = threading.Lock()
        self._handlers: dict[str, list[Callable[[Any], None]]] = {}
        self._last_pingresp = 0.0

    def on(self, event: str, callback: Callable[[Any], None]) -> None:
        self._handlers.setdefault(event, []).append(callback)

    def _emit(self, event: str, payload: Any) -> None:
        for cb in list(self._handlers.get(event, [])):
            try:
                cb(payload)
            except Exception:
                log.debug("Handler for event %r raised an error", event, exc_info=True)

    def _next_packet_id(self) -> int:
        with self._pid_lock:
            pid = self._packet_id
            self._packet_id = (self._packet_id % 65535) + 1
            return pid

    def publish_json(self, topic: str, payload: dict[str, Any], compress: bool = True) -> int:
        pid = self._next_packet_id()
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        pkt = build_mqtt_publish_qos1(topic, pid, raw, compress=compress)
        self.transport.send(pkt)
        return pid

    def ping(self) -> bool:
        try:
            self.transport.send(build_mqtt_pingreq())
            return True
        except Exception:
            return False

    def disconnect(self) -> None:
        self.connected = False
        try:
            if self.transport.sock is not None:
                self.transport.send(build_mqtt_disconnect())
        except Exception:
            pass
        self.transport.close()


class RealtimeClient(_BaseMqttClient):
    """Instagram Direct Realtime MQTToT + Iris client (edge-mqtt.facebook.com:443)."""

    def __init__(self, client: Any, handlers: Optional[dict[str, list[Callable[[Any], None]]]] = None) -> None:
        super().__init__(client, host=HOST_MQTT, port=HOST_MQTT_PORT, keepalive=20)
        if handlers:
            for ev, cbs in handlers.items():
                self._handlers[ev] = list(cbs)
        self.seq_id: int = 0
        self.snapshot_at_ms: int = 0

    def connect(self) -> "RealtimeClient":
        uid_str = str(getattr(self.client, "user_id", "") or "").strip()
        if not uid_str.isdigit():
            raise ConnectionError("Cannot connect Realtime MQTToT without numeric user_id")
        sessionid = self.client.get_sessionid()
        if not sessionid:
            raise ConnectionError("Cannot connect Realtime MQTToT without sessionid")

        cookie_auth = f"sessionid={sessionid}; ds_user_id={uid_str}"
        pkt, _, _ = build_mqttot_connect_packet(
            device_id_uuid=str(self.client.uuid),
            user_id=int(uid_str),
            user_agent=self.client.user_agent,
            auth_token=cookie_auth,
            region_hint=str(getattr(self.client, "direct_region_hint", "") or ""),
            subscribe_topics=DEFAULT_MQTT_TOPICS,
            keepalive_sec=self.keepalive,
            connect_flags=0xC2,
            client_type="cookie_auth",
            app_specific_info={"app_id": APP_ID},
            client_identifier=str(self.client.uuid)[:20],
        )

        self.transport.connect()
        self.transport.send(pkt)
        ptype, _, body = self.transport.read_packet()
        if ptype != 2:
            self.disconnect()
            raise ConnectionError(f"Expected MQTT CONNACK (2), got packet type {ptype}")
        ret_code = body[1] if len(body) >= 2 else -1
        if ret_code != 0:
            self.disconnect()
            raise ConnectionError(f"MQTToT CONNACK rejected with return code {ret_code}")

        self.connected = True
        return self

    def direct_subscribe(self, amount: int = 1) -> dict[str, Any]:
        """Fetch inbox cursor (seq_id / snapshot_at_ms) and subscribe to Iris + RealtimeSub."""
        inbox = self.client.private_request(
            "direct_v2/inbox/",
            params={
                "visual_message_return_type": "unseen",
                "thread_message_limit": str(max(1, int(amount))),
                "persistentBadging": "true",
                "limit": str(max(1, int(amount))),
            },
        )
        seq_id = int(inbox.get("seq_id") or 0)
        snapshot_at_ms = int(inbox.get("snapshot_at_ms") or int(time.time() * 1000))
        self.seq_id = seq_id
        self.snapshot_at_ms = snapshot_at_ms

        # Spec/90 live-verified: snapshot_app_version MUST be the exact APK version (e.g. "457.0.0.55.73")
        iris_payload = {
            "seq_id": seq_id,
            "snapshot_at_ms": snapshot_at_ms,
            "snapshot_app_version": self.client.app_version,
            "subscription_type": "message",
        }
        self.publish_json("/ig_sub_iris", iris_payload, compress=True)

        # Subscribe to direct typing indicators over /ig_realtime_sub
        uid = str(getattr(self.client, "user_id", "") or "")
        if uid:
            sub_payload = {
                "sub": [
                    f"1/graphqlsubscriptions/17867973967082385/{json.dumps({'input_data': {'user_id': uid}}, separators=(',', ':'))}"
                ]
            }
            try:
                self.publish_json("/ig_realtime_sub", sub_payload, compress=True)
            except Exception:
                log.debug("RealtimeSub typing subscription failed", exc_info=True)
        return iris_payload

    @staticmethod
    def new_client_context() -> str:
        return new_client_context()

    def direct_send_text(self, thread_id: str | int, text: str, client_context: Optional[str] = None) -> str:
        ctx = client_context or self.new_client_context()
        payload = {
            "action": "send_item",
            "item_type": "text",
            "thread_id": str(thread_id),
            "text": str(text),
            "client_context": ctx,
            "mutation_token": ctx,
            "offline_threading_id": ctx,
        }
        self.publish_json("/ig_send_message", payload, compress=True)
        return ctx

    def direct_mark_seen(self, thread_id: str | int, item_id: str | int) -> None:
        payload = {
            "action": "mark_seen",
            "thread_id": str(thread_id),
            "item_id": str(item_id),
        }
        self.publish_json("/ig_send_message", payload, compress=True)

    def read_once(self) -> Optional[dict[str, Any]]:
        ptype, pflags, body = self.transport.read_packet()
        if ptype == 13:  # PINGRESP
            self._last_pingresp = time.monotonic()
            return {"type": "pingresp"}
        if ptype == 4:  # PUBACK
            return {"type": "puback"}
        if ptype == 14:  # DISCONNECT
            raise ConnectionError("MQTT broker sent DISCONNECT")
        if ptype != 3:  # Not PUBLISH
            return {"type": ptype}

        qos = (pflags >> 1) & 0x03
        if len(body) < 2:
            return None
        tlen = struct.unpack(">H", body[:2])[0]
        pos = 2 + tlen
        if len(body) < pos:
            return None
        raw_topic = body[2:pos].decode("utf-8", errors="replace")
        if qos > 0:
            if len(body) < pos + 2:
                return None
            pid = struct.unpack(">H", body[pos : pos + 2])[0]
            pos += 2
            self.transport.send(build_mqtt_puback(pid))

        payload_bytes = maybe_decompress(body[pos:])
        topic = resolve_topic_name(raw_topic)
        self._dispatch_publish(topic, payload_bytes)
        return {"type": "publish", "topic": topic}

    def _dispatch_publish(self, topic: str, payload_bytes: bytes) -> None:
        if topic == "/t_region_hint":
            hint = payload_bytes.decode("utf-8", errors="ignore").strip("\x00 \r\n\t")
            if hint:
                self.client.direct_region_hint = hint
            return

        if topic == "/iris_server_reset":
            log.info("Received /iris_server_reset; resubscribing Iris")
            try:
                self.direct_subscribe(amount=1)
            except Exception:
                log.debug("Iris resubscribe failed after reset", exc_info=True)
            return

        data = _extract_json_payload(payload_bytes)
        if data is None:
            return

        if topic == "/ig_send_message_response":
            self._emit("send_response", data)
            return

        if topic == "/ig_message_sync":
            events = data if isinstance(data, list) else [data]
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                if ev.get("seq_id") is not None:
                    try:
                        self.seq_id = max(self.seq_id, int(ev["seq_id"]))
                    except Exception:
                        pass
                deltas = ev.get("data") or []
                if isinstance(deltas, dict):
                    deltas = [deltas]
                for delta in deltas:
                    if isinstance(delta, dict):
                        self._handle_iris_delta(delta)
            return

        if topic == "/ig_realtime_sub":
            self._handle_realtime_sub(data)
            return

    def _handle_iris_delta(self, delta: dict[str, Any]) -> None:
        op = str(delta.get("op") or "")
        path = str(delta.get("path") or "")
        raw_val = delta.get("value")
        val: Any = raw_val
        if isinstance(raw_val, str) and raw_val.strip()[:1] in "{[":
            try:
                val = json.loads(raw_val)
            except Exception:
                val = raw_val

        parts = path.split("/")
        # /direct_v2/threads/<tid>/activity_indicator_id/<uid>
        if len(parts) >= 5 and parts[1:3] == ["direct_v2", "threads"] and parts[4] == "activity_indicator_id":
            tid = parts[3]
            info = val if isinstance(val, dict) else {}
            if len(parts) >= 6 and "sender_id" not in info:
                info = dict(info, sender_id=parts[5])
            self._emit("typing", {"thread_id": tid, "value": info})
            return

        # /direct_v2/threads/<tid>/items/<item_id>
        if len(parts) == 6 and parts[1:3] == ["direct_v2", "threads"] and parts[4] == "items":
            msg = dict(val) if isinstance(val, dict) else {}
            msg["op"] = op
            msg["path"] = path
            msg["thread_id"] = parts[3]
            msg.setdefault("item_id", parts[5])
            self._emit("message", {"message": msg})
            return

    def _handle_realtime_sub(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        # Handle GraphQL direct typing payload shapes
        ev = data.get("event") if isinstance(data.get("event"), dict) else data
        tid = ev.get("thread_id") or data.get("thread_id")
        if tid and ("activity_status" in ev or "typing" in json.dumps(data, default=str).lower()):
            self._emit("typing", {"thread_id": str(tid), "value": ev})


class FbnsClient(_BaseMqttClient):
    """Instagram FBNS Push Notification client (mqtt-mini.facebook.com:443, spec/91-fbns-and-attestation.md)."""

    def __init__(self, client: Any, handlers: Optional[dict[str, list[Callable[[Any], None]]]] = None) -> None:
        super().__init__(client, host=HOST_FBNS, port=HOST_FBNS_PORT, keepalive=60)
        if handlers:
            for ev, cbs in handlers.items():
                self._handlers[ev] = list(cbs)
        self.push_token: str = ""

    def connect(self) -> "FbnsClient":
        auth = dict(getattr(self.client, "fbns_auth", None) or {})
        fbns_di = str(auth.get("di") or auth.get("device_id") or "")
        fbns_ds = str(auth.get("ds") or auth.get("device_secret") or "")
        fbns_ck = int(auth.get("ck") or 0)

        app_info = {
            "app_version": self.client.app_version,
            "package_name": IG_PACKAGE_NAME,
            "device_id": str(self.client.uuid),
        }
        pkt, _, _ = build_mqttot_connect_packet(
            device_id_uuid=fbns_di,
            user_id=fbns_ck,
            user_agent=self.client.user_agent,
            auth_token="",
            subscribe_topics=FBNS_MQTT_TOPICS,
            keepalive_sec=self.keepalive,
            connect_flags=0xC2,
            client_type="device_auth",
            app_specific_info=app_info,
            client_identifier="",
            device_secret=fbns_ds,
        )

        self.transport.connect()
        self.transport.send(pkt)
        ptype, _, body = self.transport.read_packet()
        if ptype != 2:
            self.disconnect()
            raise ConnectionError(f"Expected FBNS CONNACK (2), got packet type {ptype}")
        ret_code = body[1] if len(body) >= 2 else -1
        if ret_code != 0:
            self.disconnect()
            raise ConnectionError(f"FBNS CONNACK rejected with return code {ret_code}")

        # Parse CONNACK JSON payload carrying issued FBNS credentials (di/ds/ck/cp)
        if len(body) > 2:
            conn_info = _extract_json_payload(maybe_decompress(body[2:]))
            if isinstance(conn_info, dict) and (conn_info.get("di") or conn_info.get("ds")):
                updated = dict(auth)
                updated.update(conn_info)
                self.client.fbns_auth = updated

        self.connected = True
        # Request FBNS push registration token
        self.publish_json(
            "/fbns_reg_req",
            {"pkg_name": IG_PACKAGE_NAME, "appid": APP_ID},
            compress=True,
        )
        return self

    def _register_push_token(self, token: str) -> None:
        if not token or token == self.push_token:
            return
        self.push_token = token
        try:
            self.client.private_request(
                "push/register/",
                data={
                    "device_type": "android_mqtt",
                    "is_main_push_channel": "true",
                    "phone_id": str(self.client.phone_id),
                    "device_token": token,
                    "guid": str(self.client.uuid),
                    "family_device_id": str(self.client.phone_id),
                    "users": str(getattr(self.client, "user_id", "") or ""),
                },
                with_signature=False,
            )
        except Exception:
            log.debug("FBNS push/register/ failed", exc_info=True)

    def read_once(self) -> Optional[dict[str, Any]]:
        ptype, pflags, body = self.transport.read_packet()
        if ptype == 13:  # PINGRESP
            self._last_pingresp = time.monotonic()
            return {"type": "pingresp"}
        if ptype == 4:  # PUBACK
            return {"type": "puback"}
        if ptype == 14:  # DISCONNECT
            raise ConnectionError("FBNS broker sent DISCONNECT")
        if ptype != 3:
            return {"type": ptype}

        qos = (pflags >> 1) & 0x03
        if len(body) < 2:
            return None
        tlen = struct.unpack(">H", body[:2])[0]
        pos = 2 + tlen
        if len(body) < pos:
            return None
        raw_topic = body[2:pos].decode("utf-8", errors="replace")
        if qos > 0:
            if len(body) < pos + 2:
                return None
            pid = struct.unpack(">H", body[pos : pos + 2])[0]
            pos += 2
            self.transport.send(build_mqtt_puback(pid))

        payload_bytes = maybe_decompress(body[pos:])
        topic = resolve_topic_name(raw_topic)
        data = _extract_json_payload(payload_bytes)
        if topic == "/fbns_reg_resp" and isinstance(data, dict):
            tok = str(data.get("token") or "").strip()
            if tok:
                self._register_push_token(tok)
        elif topic in ("/fbns_msg", "/fbns_msg_hp"):
            self._emit("push", data if data is not None else payload_bytes.decode("utf-8", errors="replace"))
        return {"type": "publish", "topic": topic}
