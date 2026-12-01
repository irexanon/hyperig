"""Core pure-Android Instagram v457.0.0.55.73 HTTP & session client (spec/10, 20, 30, 40, 90)."""
import base64
import json
import logging
import random
import re
import secrets
import time
import uuid
from typing import Any, Callable, Optional

import requests

from .auth import AuthMixin
from .constants import (
    APP_ID,
    APP_PROFILES,
    APP_VERSION_CODE,
    APP_VERSION_NAME,
    BLOKS_VERSIONING_ID,
    DEFAULT_APP_VERSION,
    DEFAULT_DEVICE,
    FALLBACK_RSA_KEY_ID,
    FALLBACK_RSA_PUB_KEY_PEM,
    HOST_API,
    IG_CAPABILITIES,
)
from .crypto import format_signed_body, normalize_pem_public_key
from .direct import DirectMixin
from .exceptions import (
    BadPassword,
    ChallengeRequired,
    ClientConnectionError,
    ClientError,
    ClientLoginRequired,
    ClientNeedsUpgradeError,
    ClientNotFoundError,
    ClientRequestTimeout,
    ClientThrottledError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    PrivateAccount,
    TwoFactorRequired,
)
from .media import MediaMixin
from .realtime import FbnsClient, RealtimeClient

log = logging.getLogger("igproto.client")


def _gen_android_device_id() -> str:
    return "android-" + secrets.token_hex(8)


def _decode_bearer_igt2(auth_header: str) -> dict[str, Any]:
    if not auth_header or "IGT:2:" not in auth_header:
        return {}
    b64_part = auth_header.split("IGT:2:", 1)[1].strip()
    pad = (4 - (len(b64_part) % 4)) % 4
    try:
        obj = json.loads(base64.b64decode(b64_part + ("=" * pad)).decode("utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _encode_bearer_igt2(auth_data: dict[str, Any]) -> str:
    if not auth_data or not auth_data.get("sessionid"):
        return ""
    payload = {
        "ds_user_id": str(auth_data.get("ds_user_id") or ""),
        "sessionid": str(auth_data.get("sessionid") or ""),
        "should_use_header_over_cookies": True,
    }
    b64 = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    return f"Bearer IGT:2:{b64}"


class Client(AuthMixin, DirectMixin, MediaMixin):
    """Pure Instagram Android 457.0.0.55.73 protocol client."""

    def __init__(
        self,
        settings: Optional[dict[str, Any]] = None,
        proxy: Optional[str] = None,
        delay_range: Optional[list[int] | tuple[int, int]] = None,
        override_app_version: bool = False,
        tls_verify: bool | str = True,
        **kwargs: Any,
    ) -> None:
        self.session = requests.Session()
        self.proxy: Optional[str] = None
        self.delay_range = list(delay_range) if delay_range else None
        self.override_app_version = bool(override_app_version)
        self.tls_verify: bool | str = tls_verify

        # Identity & device state
        self.phone_id: str = str(uuid.uuid4())
        self.uuid: str = str(uuid.uuid4())
        self.client_session_id: str = str(uuid.uuid4())
        self.advertising_id: str = str(uuid.uuid4())
        self.android_device_id: str = _gen_android_device_id()
        self.request_id: str = str(uuid.uuid4())
        self.tray_session_id: str = str(uuid.uuid4())

        self.device_settings: dict[str, Any] = dict(DEFAULT_DEVICE)
        self.bloks_versioning_id: str = BLOKS_VERSIONING_ID
        self.locale: str = "en_US"
        self.country: str = "US"
        self.country_code: int = 1
        self.timezone_offset: int = -14400
        self.user_agent: str = ""

        # Session & auth state
        self.username: str = ""
        self.password: str = ""
        self.phone_number: str = ""
        self.user_id: Optional[str] = None
        self.authorization: str = ""
        self.authorization_data: dict[str, Any] = {}
        self.cookies: dict[str, str] = {}
        self.mid: str = ""
        self.ig_u_rur: str = ""
        self.ig_www_claim: str = "0"
        self.direct_region_hint: str = ""
        self.shbid: str = ""
        self.shbts: str = ""
        self.pub_key_id: int = FALLBACK_RSA_KEY_ID
        self.pub_key_pem: str = FALLBACK_RSA_PUB_KEY_PEM
        self.fbns_auth: dict[str, Any] = {}
        self.last_login: Optional[float] = None

        # Runtime & hooks
        self.last_json: dict[str, Any] = {}
        self.last_response: Optional[requests.Response] = None
        self.relogin_attempt: int = 0
        self.private_requests_count: int = 0
        self.challenge_code_handler: Optional[Callable[[str, Any], str]] = None
        self.change_password_handler: Optional[Callable[[str], Any]] = None
        self.handle_exception: Optional[Callable[["Client", Exception], Any]] = None
        self._user_cache: dict[str, Any] = {}

        # Realtime & FBNS clients and listeners
        self._realtime: Optional[RealtimeClient] = None
        self._fbns: Optional[FbnsClient] = None
        self._realtime_handlers: dict[str, list[Callable[[Any], None]]] = {}
        self._fbns_handlers: dict[str, list[Callable[[Any], None]]] = {}

        self.set_user_agent()
        if settings:
            self.set_settings(settings)
        if proxy:
            self.set_proxy(proxy)

    @property
    def app_version(self) -> str:
        return str(self.device_settings.get("app_version") or APP_VERSION_NAME)

    # ------------------------------------------------------------------ configuration setters
    def set_proxy(self, dsn: Optional[str]) -> None:
        self.proxy = (dsn or "").strip() or None
        if self.proxy:
            self.session.proxies = {"http": self.proxy, "https": self.proxy}
        else:
            self.session.proxies = {}

    def set_locale(self, locale: str) -> None:
        self.locale = str(locale or "en_US")
        self.set_user_agent()

    def set_country(self, country: str) -> None:
        self.country = str(country or "US").upper()

    def set_country_code(self, country_code: int) -> None:
        self.country_code = int(country_code)

    def set_timezone_offset(self, seconds: int) -> None:
        self.timezone_offset = int(seconds)

    def set_app(self, app_version_or_profile: str | dict[str, Any]) -> None:
        if isinstance(app_version_or_profile, str):
            ver = app_version_or_profile.strip()
            if ver not in APP_PROFILES:
                raise ValueError(f"Unknown built-in app profile: {ver}")
            prof = APP_PROFILES[ver]
            self.device_settings["app_version"] = prof["app_version"]
            self.device_settings["version_code"] = prof["version_code"]
            self.bloks_versioning_id = prof["bloks_versioning_id"]
        elif isinstance(app_version_or_profile, dict):
            if app_version_or_profile.get("app_version"):
                self.device_settings["app_version"] = str(app_version_or_profile["app_version"])
            if app_version_or_profile.get("version_code"):
                self.device_settings["version_code"] = str(app_version_or_profile["version_code"])
            if "bloks_versioning_id" in app_version_or_profile:
                self.bloks_versioning_id = str(app_version_or_profile["bloks_versioning_id"] or "")
        else:
            raise ValueError("set_app expects an app version string or profile dict")
        self.set_user_agent()

    def set_user_agent(self, user_agent: Optional[str] = None) -> str:
        """Build canonical 9-slot Android User-Agent (spec/20-device.md)."""
        if user_agent:
            self.user_agent = str(user_agent)
            return self.user_agent
        d = self.device_settings
        app_v = d.get("app_version") or APP_VERSION_NAME
        ver_c = d.get("version_code") or APP_VERSION_CODE
        and_v = d.get("android_version", 35)
        and_r = d.get("android_release", "15")
        dpi = d.get("dpi", "480dpi")
        res = d.get("resolution", "1080x2400")
        manuf = d.get("manufacturer", "Google")
        brand = d.get("brand", "")
        vendor = f"{manuf}/{brand}" if brand and "/" not in str(manuf) else str(manuf)
        model = d.get("model", "Pixel 8")
        dev = d.get("device", "shiba")
        cpu = d.get("cpu", "shiba")
        self.user_agent = (
            f"Instagram {app_v} Android "
            f"({and_v}/{and_r}; {dpi}; {res}; {vendor}; {model}; {dev}; {cpu}; {self.locale}; {ver_c})"
        )
        return self.user_agent

    # ------------------------------------------------------------------ session persistence (compatible with saved hyperig JSON)
    def get_settings(self) -> dict[str, Any]:
        return {
            "uuids": {
                "phone_id": self.phone_id,
                "uuid": self.uuid,
                "client_session_id": self.client_session_id,
                "advertising_id": self.advertising_id,
                "android_device_id": self.android_device_id,
                "request_id": self.request_id,
                "tray_session_id": self.tray_session_id,
            },
            "mid": self.mid,
            "ig_u_rur": self.ig_u_rur or None,
            "ig_www_claim": self.ig_www_claim,
            "direct_region_hint": self.direct_region_hint or None,
            "shbid": self.shbid or None,
            "shbts": self.shbts or None,
            "authorization_data": dict(self.authorization_data),
            "authorization": self.authorization,
            "cookies": dict(self.cookies),
            "last_login": self.last_login,
            "device_settings": dict(self.device_settings),
            "user_agent": self.user_agent,
            "country": self.country,
            "country_code": self.country_code,
            "locale": self.locale,
            "timezone_offset": self.timezone_offset,
            "bloks_versioning_id": self.bloks_versioning_id,
            "fbns_auth": dict(self.fbns_auth),
            "pub_key_id": self.pub_key_id,
            "pub_key_pem": self.pub_key_pem,
        }

    def set_settings(self, settings: dict[str, Any]) -> bool:
        if not isinstance(settings, dict):
            return False
        uuids = settings.get("uuids") or {}
        if isinstance(uuids, dict):
            self.phone_id = str(uuids.get("phone_id") or self.phone_id)
            self.uuid = str(uuids.get("uuid") or self.uuid)
            self.client_session_id = str(uuids.get("client_session_id") or self.client_session_id)
            self.advertising_id = str(uuids.get("advertising_id") or self.advertising_id)
            self.android_device_id = str(uuids.get("android_device_id") or self.android_device_id)
            self.request_id = str(uuids.get("request_id") or self.request_id)
            self.tray_session_id = str(uuids.get("tray_session_id") or self.tray_session_id)

        if settings.get("mid"):
            self.mid = str(settings["mid"])
        if settings.get("ig_u_rur"):
            self.ig_u_rur = str(settings["ig_u_rur"])
        if settings.get("ig_www_claim"):
            self.ig_www_claim = str(settings["ig_www_claim"])
        if settings.get("direct_region_hint"):
            self.direct_region_hint = str(settings["direct_region_hint"])
        if settings.get("shbid"):
            self.shbid = str(settings["shbid"])
        if settings.get("shbts"):
            self.shbts = str(settings["shbts"])

        if settings.get("country"):
            self.country = str(settings["country"])
        if settings.get("country_code") is not None:
            self.country_code = int(settings["country_code"])
        if settings.get("locale"):
            self.locale = str(settings["locale"])
        if settings.get("timezone_offset") is not None:
            self.timezone_offset = int(settings["timezone_offset"])
        if settings.get("last_login") is not None:
            self.last_login = settings["last_login"]

        if isinstance(settings.get("device_settings"), dict):
            merged = dict(DEFAULT_DEVICE)
            merged.update(settings["device_settings"])
            self.device_settings = merged

        saved_bloks = settings.get("bloks_versioning_id")
        if self.override_app_version:
            self.device_settings["app_version"] = APP_VERSION_NAME
            self.device_settings["version_code"] = APP_VERSION_CODE
            self.bloks_versioning_id = BLOKS_VERSIONING_ID
            self.set_user_agent()
        else:
            if saved_bloks:
                self.bloks_versioning_id = str(saved_bloks)
            elif self.device_settings.get("app_version") in APP_PROFILES:
                self.bloks_versioning_id = APP_PROFILES[self.device_settings["app_version"]]["bloks_versioning_id"]
            else:
                self.bloks_versioning_id = BLOKS_VERSIONING_ID
            if settings.get("user_agent"):
                self.user_agent = str(settings["user_agent"])
            else:
                self.set_user_agent()

        if isinstance(settings.get("fbns_auth"), dict):
            self.fbns_auth = dict(settings["fbns_auth"])
        if settings.get("pub_key_id") is not None:
            try:
                self.pub_key_id = int(settings["pub_key_id"])
            except Exception:
                pass
        if settings.get("pub_key_pem"):
            self.pub_key_pem = normalize_pem_public_key(str(settings["pub_key_pem"]))

        # Restore cookies & authorization_data seamlessly (including legacy saved session JSON exports)
        if isinstance(settings.get("cookies"), dict):
            self.cookies = {str(k): str(v) for k, v in settings["cookies"].items() if v is not None}

        auth_data = settings.get("authorization_data")
        if isinstance(auth_data, dict):
            self.authorization_data = dict(auth_data)
        raw_auth = str(settings.get("authorization") or "").strip()
        if raw_auth:
            self.authorization = raw_auth
            decoded = _decode_bearer_igt2(raw_auth)
            if decoded:
                self.authorization_data.update(decoded)
        elif self.authorization_data:
            self.authorization = _encode_bearer_igt2(self.authorization_data)
        elif self.cookies.get("sessionid"):
            sid = self.cookies["sessionid"]
            uid = self.cookies.get("ds_user_id") or sid.split(":", 1)[0]
            self.authorization_data = {"ds_user_id": str(uid), "sessionid": sid}
            self.authorization = _encode_bearer_igt2(self.authorization_data)

        uid = self.authorization_data.get("ds_user_id") or self.cookies.get("ds_user_id")
        if uid:
            self.user_id = str(uid)
        if self.authorization_data.get("sessionid"):
            self.cookies.setdefault("sessionid", str(self.authorization_data["sessionid"]))
        if self.user_id:
            self.cookies.setdefault("ds_user_id", str(self.user_id))
        self._sync_cookies_to_session()
        return True

    def _clear_session_state(
        self,
        *,
        clear_authorization_data: bool = True,
        clear_authorization_header: bool = True,
        clear_private_cookies: bool = True,
        clear_public_cookies: bool = True,
    ) -> None:
        if clear_authorization_data:
            self.authorization_data = {}
            self.user_id = None
        if clear_authorization_header:
            self.authorization = ""
        if clear_private_cookies or clear_public_cookies:
            self.cookies = {}
            self.session.cookies.clear()
        self.ig_www_claim = "0"

    def _sync_cookies_to_session(self) -> None:
        self.session.cookies.clear()
        for k, v in self.cookies.items():
            if v:
                self.session.cookies.set(k, v, domain=".instagram.com")

    def get_sessionid(self) -> str:
        sid = self.authorization_data.get("sessionid") or self.cookies.get("sessionid") or ""
        if not sid and self.authorization:
            sid = str(_decode_bearer_igt2(self.authorization).get("sessionid") or "")
        return str(sid)

    # ------------------------------------------------------------------ Headers & Response Capture (spec/10)
    def _build_headers(self, path: str, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        now = time.time()
        is_logged_in = bool(self.authorization and self.user_id)
        headers: dict[str, str] = {
            "X-IG-App-Locale": self.locale,
            "X-IG-Device-Locale": self.locale,
            "X-IG-Mapped-Locale": self.locale,
            "X-Pigeon-Session-Id": f"UFS-{self.client_session_id}-0",
            "X-Pigeon-Rawclienttime": f"{now:.3f}",
            "X-IG-Bandwidth-Speed-KBPS": f"{random.uniform(1200.0, 3800.0):.3f}",
            "X-IG-Bandwidth-TotalBytes-B": str(random.randint(120000, 950000)),
            "X-IG-Bandwidth-TotalTime-MS": str(random.randint(150, 850)),
            "X-IG-App-Startup-Country": self.country,
            "X-Bloks-Version-Id": self.bloks_versioning_id or BLOKS_VERSIONING_ID,
            "X-IG-WWW-Claim": self.ig_www_claim or "0",
            "X-Bloks-Is-Layout-RTL": "false",
            "X-IG-Device-ID": self.uuid,
            "X-IG-Family-Device-ID": self.phone_id,
            "X-IG-Android-ID": self.android_device_id,
            "X-IG-Timezone-Offset": str(self.timezone_offset),
            "X-FB-Connection-Type": "WIFI",
            "X-IG-Connection-Type": "WIFI",
            "X-IG-Capabilities": IG_CAPABILITIES,
            "X-IG-App-ID": APP_ID,
            "User-Agent": self.user_agent,
            "Accept-Language": self.locale.replace("_", "-"),
            "IG-INTENDED-USER-ID": str(self.user_id) if is_logged_in else "0",
        }
        if is_logged_in:
            headers["Authorization"] = self.authorization
            headers["IG-U-DS-USER-ID"] = str(self.user_id)
        if self.mid:
            headers["X-MID"] = self.mid
        if self.direct_region_hint:
            headers["IG-U-IG-DIRECT-REGION-HINT"] = self.direct_region_hint
            if "/direct_v2" in path:
                headers["X-MSGR-Region"] = self.direct_region_hint
        if self.shbid:
            headers["IG-U-SHBID"] = self.shbid
        if self.shbts:
            headers["IG-U-SHBTS"] = self.shbts
        if self.ig_u_rur:
            headers["IG-U-RUR"] = self.ig_u_rur
        if extra:
            headers.update(extra)
        return headers

    def _capture_response_headers(self, resp: requests.Response) -> None:
        lower = {k.lower(): v for k, v in resp.headers.items()}
        if lower.get("ig-set-authorization"):
            val = lower["ig-set-authorization"].strip()
            if val:
                self._apply_authorization_token(val)
        if lower.get("ig-set-x-mid"):
            self.mid = lower["ig-set-x-mid"].strip()
        if lower.get("x-ig-set-www-claim"):
            self.ig_www_claim = lower["x-ig-set-www-claim"].strip()
        if lower.get("ig-set-ig-u-ig-direct-region-hint"):
            self.direct_region_hint = lower["ig-set-ig-u-ig-direct-region-hint"].strip()
        if lower.get("ig-set-ig-u-shbid"):
            self.shbid = lower["ig-set-ig-u-shbid"].strip()
        if lower.get("ig-set-ig-u-shbts"):
            self.shbts = lower["ig-set-ig-u-shbts"].strip()
        if lower.get("ig-set-ig-u-ds-user-id"):
            self.user_id = lower["ig-set-ig-u-ds-user-id"].strip()
        if lower.get("ig-set-ig-u-rur"):
            self.ig_u_rur = lower["ig-set-ig-u-rur"].strip()
        if lower.get("ig-set-password-encryption-key-id"):
            try:
                self.pub_key_id = int(lower["ig-set-password-encryption-key-id"].strip())
            except ValueError:
                pass
        if lower.get("ig-set-password-encryption-pub-key"):
            self.pub_key_pem = normalize_pem_public_key(lower["ig-set-password-encryption-pub-key"].strip())

        for cookie in resp.cookies:
            if cookie.value:
                self.cookies[cookie.name] = cookie.value
                if cookie.name == "ds_user_id":
                    self.user_id = cookie.value
                elif cookie.name == "sessionid":
                    self.authorization_data["sessionid"] = cookie.value
                    if self.user_id:
                        self.authorization_data["ds_user_id"] = str(self.user_id)

    def _apply_authorization_token(self, token: str) -> None:
        self.authorization = token
        decoded = _decode_bearer_igt2(token)
        if decoded:
            self.authorization_data.update(decoded)
            if decoded.get("ds_user_id"):
                self.user_id = str(decoded["ds_user_id"])
                self.cookies["ds_user_id"] = str(decoded["ds_user_id"])
            if decoded.get("sessionid"):
                self.cookies["sessionid"] = str(decoded["sessionid"])
            self._sync_cookies_to_session()

    def _inspect_bloks_payload_for_session(self, data: Any) -> None:
        raw_str = json.dumps(data, default=str) if not isinstance(data, str) else data
        unescaped = raw_str.replace("\\\\/", "/").replace("\\/", "/").replace('\\"', '"')
        m_bearer = re.search(r"(Bearer IGT:2:[A-Za-z0-9+/=_.\-]+)", unescaped)
        if m_bearer:
            self._apply_authorization_token(m_bearer.group(1))
        m_claim = re.search(r"(hmac\.[A-Za-z0-9_\-]{20,})", unescaped)
        if m_claim and (not self.ig_www_claim or self.ig_www_claim == "0"):
            self.ig_www_claim = m_claim.group(1)

    # ------------------------------------------------------------------ HTTP Request Dispatcher
    @staticmethod
    def _parse_json_or_ndjson(raw_text: str) -> dict[str, Any]:
        if not raw_text.strip():
            return {}
        try:
            obj = json.loads(raw_text)
            return obj if isinstance(obj, dict) else {"_json": obj}
        except Exception:
            chunks: list[dict[str, Any]] = []
            dec = json.JSONDecoder()
            pos = 0
            n = len(raw_text)
            while pos < n:
                while pos < n and raw_text[pos] in " \t\r\n":
                    pos += 1
                if pos >= n:
                    break
                try:
                    chunk_obj, end_pos = dec.raw_decode(raw_text, pos)
                    if isinstance(chunk_obj, dict):
                        chunks.append(chunk_obj)
                    pos = end_pos
                except Exception:
                    break
            if chunks:
                primary = next((c for c in chunks if "data" in c), chunks[0])
                parsed = dict(primary)
                if len(chunks) > 1:
                    parsed["_chunks"] = chunks
                return parsed
            return {"_raw_text": raw_text}

    def _raise_for_api_error(self, resp: requests.Response, data: dict[str, Any]) -> None:
        status = resp.status_code
        msg = str(data.get("message") or data.get("feedback_message") or "")
        msg_low = msg.lower()
        err_type = str(data.get("error_type") or "").lower()
        kwargs = {
            "response": resp,
            "code": status,
            "error_type": err_type,
            "challenge": data.get("challenge"),
            "two_factor_info": data.get("two_factor_info"),
        }

        if data.get("two_factor_required") or err_type == "two_factor_required":
            raise TwoFactorRequired(msg or "Two-factor authentication required", **kwargs)
        if err_type == "needs_upgrade" or "out of date" in msg_low:
            raise ClientNeedsUpgradeError(msg or "needs_upgrade", **kwargs)
        if err_type in ("bad_password", "invalid_user", "incorrect_password") or "password you entered is incorrect" in msg_low:
            raise BadPassword(msg or "Bad password", **kwargs)
        if "challenge_required" in msg_low or "checkpoint_required" in msg_low or data.get("challenge"):
            raise ChallengeRequired(msg or "challenge_required", **kwargs)
        if "feedback_required" in msg_low or data.get("feedback_title") or data.get("spam"):
            raise FeedbackRequired(msg or "feedback_required", **kwargs)
        if status == 429 or "please wait a few minutes" in msg_low or "rate limit" in msg_low:
            if "please wait" in msg_low:
                raise PleaseWaitFewMinutes(msg or "Please wait a few minutes", **kwargs)
            raise ClientThrottledError(msg or f"HTTP {status} Throttled", **kwargs)
        if "login_required" in msg_low or err_type == "login_required":
            raise LoginRequired(msg or "login_required", **kwargs)
        if "not authorized to view user" in msg_low or "user is private" in msg_low:
            raise PrivateAccount(msg or "Private account", **kwargs)
        if status == 404:
            raise ClientNotFoundError(msg or f"HTTP 404 Not Found ({resp.url})", **kwargs)
        if status == 403:
            raise ClientLoginRequired(msg or "HTTP 403 Forbidden", **kwargs)
        if status >= 400 or data.get("status") == "fail":
            raise ClientError(msg or f"HTTP {status} API error", **kwargs)

    def _private_request_once(
        self,
        endpoint: str,
        *,
        data: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        raw_bytes: Optional[bytes] = None,
        host: str = HOST_API,
        with_signature: bool = True,
        extra_headers: Optional[dict[str, str]] = None,
        api_prefix: str = "/api/v1/",
        timeout: int = 30,
    ) -> dict[str, Any]:
        if self.delay_range and len(self.delay_range) >= 2:
            lo, hi = float(self.delay_range[0]), float(self.delay_range[1])
            if hi > 0:
                time.sleep(random.uniform(max(0.0, lo), max(lo, hi)))

        clean_ep = endpoint.lstrip("/") if api_prefix else endpoint
        path = f"{api_prefix}{clean_ep}" if api_prefix else clean_ep
        if not path.startswith("/"):
            path = "/" + path
        url = f"https://{host}{path}"

        headers = self._build_headers(path, extra=extra_headers)
        method = "POST" if (data is not None or raw_bytes is not None) else "GET"

        req_kwargs: dict[str, Any] = {
            "headers": headers,
            "params": params,
            "timeout": timeout,
            "verify": self.tls_verify,
        }
        if raw_bytes is not None:
            req_kwargs["data"] = raw_bytes
        elif data is not None:
            if with_signature:
                req_kwargs["data"] = {"signed_body": format_signed_body(data)}
            else:
                req_kwargs["data"] = {k: str(v) for k, v in data.items() if v is not None}

        try:
            resp = self.session.request(method, url, **req_kwargs)
        except requests.Timeout as e:
            raise ClientRequestTimeout(str(e)) from None
        except requests.RequestException as e:
            raise ClientConnectionError(str(e)) from None

        self.private_requests_count += 1
        self.last_response = resp
        self._capture_response_headers(resp)

        parsed = self._parse_json_or_ndjson(resp.text or "")
        self.last_json = parsed

        if "/bloks/" in path:
            self._inspect_bloks_payload_for_session(parsed)

        if resp.status_code >= 400 or parsed.get("status") == "fail" or parsed.get("two_factor_required"):
            self._raise_for_api_error(resp, parsed)
        return parsed

    def private_request(
        self,
        endpoint: str,
        *,
        data: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        raw_bytes: Optional[bytes] = None,
        host: str = HOST_API,
        with_signature: bool = True,
        extra_headers: Optional[dict[str, str]] = None,
        api_prefix: str = "/api/v1/",
        login: bool = False,
        timeout: int = 30,
    ) -> dict[str, Any]:
        try:
            return self._private_request_once(
                endpoint,
                data=data,
                params=params,
                raw_bytes=raw_bytes,
                host=host,
                with_signature=with_signature,
                extra_headers=extra_headers,
                api_prefix=api_prefix,
                timeout=timeout,
            )
        except ClientError as exc:
            if not login and self.handle_exception is not None:
                self.handle_exception(self, exc)
                # Returning normally from handle_exception means retry once
                return self._private_request_once(
                    endpoint,
                    data=data,
                    params=params,
                    raw_bytes=raw_bytes,
                    host=host,
                    with_signature=with_signature,
                    extra_headers=extra_headers,
                    api_prefix=api_prefix,
                    timeout=timeout,
                )
            raise

    # ------------------------------------------------------------------ Realtime & FBNS Wiring
    @property
    def realtime(self) -> Optional[RealtimeClient]:
        return self._realtime

    @realtime.setter
    def realtime(self, value: Optional[RealtimeClient]) -> None:
        self._realtime = value
        if value is None:
            self._realtime_handlers.clear()

    @property
    def fbns(self) -> Optional[FbnsClient]:
        return self._fbns

    @fbns.setter
    def fbns(self, value: Optional[FbnsClient]) -> None:
        self._fbns = value
        if value is None:
            self._fbns_handlers.clear()

    def realtime_on(self, event: str, callback: Callable[[Any], None]) -> None:
        self._realtime_handlers.setdefault(event, []).append(callback)
        if self._realtime is not None:
            self._realtime.on(event, callback)

    def realtime_connect(self) -> RealtimeClient:
        rt = RealtimeClient(self, handlers=self._realtime_handlers)
        rt.connect()
        self._realtime = rt
        return rt

    def realtime_disconnect(self) -> None:
        rt = self._realtime
        self._realtime = None
        if rt is not None:
            rt.disconnect()

    def fbns_on(self, event: str, callback: Callable[[Any], None]) -> None:
        self._fbns_handlers.setdefault(event, []).append(callback)
        if self._fbns is not None:
            self._fbns.on(event, callback)

    def fbns_connect(self) -> FbnsClient:
        fb = FbnsClient(self, handlers=self._fbns_handlers)
        fb.connect()
        self._fbns = fb
        return fb

    def fbns_disconnect(self) -> None:
        fb = self._fbns
        self._fbns = None
        if fb is not None:
            fb.disconnect()
