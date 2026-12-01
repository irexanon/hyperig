"""Canonical Instagram Android 457.0.0.55.73 protocol constants (spec/10, 20, 30, 90)."""

# Canonical Android APK profile (457.0.0.55.73 / versionCode 386314346)
APP_VERSION_NAME = "457.0.0.55.73"
APP_VERSION_CODE = "386314346"
DEFAULT_APP_VERSION = APP_VERSION_NAME
APP_ID = "567067343352427"
BLOKS_VERSIONING_ID = "f8cb2ae957bee82ca8d52c11548137f51f9c09b0e20952e9e4186afe971e1389"
IG_CAPABILITIES = "3brTv10C"
GRAPH_APP_KEY = "3brTv10C"
IG_PACKAGE_NAME = "com.instagram.android"

# Supported built-in Android profiles
APP_PROFILES = {
    APP_VERSION_NAME: {
        "app_version": APP_VERSION_NAME,
        "version_code": APP_VERSION_CODE,
        "bloks_versioning_id": BLOKS_VERSIONING_ID,
    },
    "458.0.0.0.64": {
        "app_version": "458.0.0.0.64",
        "version_code": "386405457",
        "bloks_versioning_id": BLOKS_VERSIONING_ID,
    },
}

# Hosts (spec/10-transport.md & spec/90-realtime.md & spec/91-fbns-and-attestation.md)
HOST_API = "i.instagram.com"
HOST_BOOTSTRAP = "b.i.instagram.com"
HOST_GRAPH = "graph.instagram.com"
HOST_MQTT = "edge-mqtt.facebook.com"
HOST_MQTT_PORT = 443
HOST_FBNS = "mqtt-mini.facebook.com"
HOST_FBNS_PORT = 443

# Default Android device profile (spec/20-device.md)
DEFAULT_DEVICE = {
    "app_version": APP_VERSION_NAME,
    "android_version": 35,
    "android_release": "15",
    "dpi": "480dpi",
    "resolution": "1080x2400",
    "manufacturer": "Google",
    "brand": "google",
    "device": "shiba",
    "model": "Pixel 8",
    "cpu": "shiba",
    "version_code": APP_VERSION_CODE,
}

# Fallback RSA-2048 public key from APK assets (spec/30-crypto.md Section 3)
FALLBACK_RSA_KEY_ID = 41
FALLBACK_RSA_PUB_KEY_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAvcu1KMDR1vzuBr9iYKW8\n"
    "KWmhT8CVUBRkchiO8861H7zIOYRwkQrkeHA+0mkBo3Ly1PiLXDkbKQZyeqZbspke\n"
    "4e7WgFNwT23jHfRMV/cNPxjPEy4kxNEbzLET6GlWepGdXFhzHfnS1PinGQzj0ZOU\n"
    "ZM3pQjgGRL9fAf8brt1ewhQ5XtpvKFdPyQq5BkeFEDKoInDsC/yKDWRAx2twgPFr\n"
    "CYUzAB8/yXuL30ErTHT79bt3yTnv1fRtE19tROIlBuqruwSBk9gGq/LuvSECgsl5\n"
    "z4VcpHXhgZt6MhrAj6y9vAAxO2RVrt0Mq4OY4HgyYz9Wlr1vAxXXGAAYIvrhAYLP\n"
    "7QIDAQAB\n"
    "-----END PUBLIC KEY-----\n"
)

# Shortcode Base-64 alphabet (spec/70-models.md Section 4)
SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

# MQTToT & FBNS topic ID <-> name mapping (spec/90-realtime.md & spec/91-fbns-and-attestation.md)
TOPIC_NAME_TO_ID = {
    "/t_p": 8,
    "/t_sm": 9,
    "/t_sm_b": 10,
    "/t_sm_rp": 11,
    "/t_ms": 12,
    "/t_mt": 13,
    "/t_tn": 14,
    "/t_rtc": 15,
    "/t_push": 16,
    "/fbns_msg": 76,
    "/fbns_reg_req": 79,
    "/fbns_reg_resp": 80,
    "/fbns_msg_hp": 118,
    "/ig_send_message": 132,
    "/ig_send_message_response": 133,
    "/ig_sub_iris": 134,
    "/ig_sub_iris_response": 135,
    "/ig_message_sync": 146,
    "/ig_realtime_sub": 149,
    "/t_region_hint": 150,
    "/iris_server_reset": 152,
    "/pubsub": 88,
    "/foreground_state": 59,
    "/keepalive_state": 60,
}
TOPIC_ID_TO_NAME = {v: k for k, v in TOPIC_NAME_TO_ID.items()}
