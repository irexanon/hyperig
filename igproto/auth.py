"""Authentication, CAA Bloks login, Two-Step Verification, Cookie auth, and Challenge resolution (spec/40)."""
import base64
import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any, Optional
from urllib.parse import unquote

from .constants import HOST_BOOTSTRAP
from .crypto import compute_jazoest, encrypt_password, totp_generate_code
from .exceptions import (
    BadCredentials,
    BadPassword,
    ChallengeChoice,
    ChallengeRequired,
    ChallengeSelfieCaptcha,
    ChallengeUnknownStep,
    ClientError,
    ClientLoginRequired,
    LoginRequired,
    RecaptchaChallengeForm,
    SelectContactPointRecoveryForm,
    TwoFactorRequired,
    json_value,
)
from .extractors import extract_user
from .models import User

log = logging.getLogger("igproto.auth")


class AuthMixin:
    """Pure Android v457.0.0.55.73 authentication flows (CAA Bloks, 2FA, Legacy, SessionID, Challenge)."""

    @staticmethod
    def totp_generate_code(secret: str) -> str:
        return totp_generate_code(secret)

    # ------------------------------------------------------------------ pre-login bootstrap
    def pre_login_bootstrap(self) -> dict[str, Any]:
        """POST /api/v1/launcher/mobileconfig/ on b.i.instagram.com to fetch RSA encryption key & X-MID."""
        mc_payload = {
            "id": self.uuid,
            "api_version": "9",
            "unit_type": "1",
            "query_hash": hashlib.sha256(b"ig4a_mobileconfig").hexdigest(),
        }
        body = self.private_request(
            "launcher/mobileconfig/",
            data=mc_payload,
            host=HOST_BOOTSTRAP,
            with_signature=True,
            login=True,
        )
        return {
            "x_mid": self.mid,
            "pub_key_id": self.pub_key_id,
            "has_pub_key_pem": bool(self.pub_key_pem),
            "rur": self.ig_u_rur,
            "body": body,
        }

    def bloks_action(self, app_id: str, params_dict: dict[str, Any], login: bool = True) -> dict[str, Any]:
        """POST /api/v1/bloks/apps/{app_id}/ with X-IG-BLOKS-SERIALIZE-PAYLOAD: true."""
        params_json = json.dumps(params_dict, separators=(",", ":"), ensure_ascii=False)
        return self.private_request(
            f"bloks/apps/{app_id}/",
            data={"params": params_json},
            with_signature=False,
            extra_headers={"X-IG-BLOKS-SERIALIZE-PAYLOAD": "true"},
            login=login,
        )

    # ------------------------------------------------------------------ Bloks introspection helpers
    @staticmethod
    def _extract_bloks_context(raw_str: str, after_substring: Optional[str] = None) -> Optional[str]:
        haystack = raw_str
        if after_substring:
            idx = raw_str.find(after_substring)
            if idx >= 0:
                haystack = raw_str[idx:]
        m = re.search(r"([A-Za-z0-9_\-]{40,}\|aplc)", haystack)
        if m:
            return m.group(1)
        m2 = re.search(r'\\"context_data\\"[^()]*\)\s*\(dkc\s+\\"([A-Za-z0-9_\-|]{40,})\\"', haystack)
        if m2:
            return m2.group(1)
        return None

    @staticmethod
    def _caa_result_action_markers(outcome: Any) -> list[str]:
        raw = json.dumps(outcome, default=str) if not isinstance(outcome, str) else outcome
        unescaped = raw.replace('\\"', '"').replace("\\/", "/")
        return sorted(set(re.findall(r"com\.bloks\.www\.[a-zA-Z0-9_.\-]+", unescaped)))

    @staticmethod
    def _caa_extract_rejection_message(result: Any) -> str:
        if result is None:
            return ""
        if isinstance(result, dict) and result.get("message"):
            return str(result["message"])
        raw = json.dumps(result, default=str) if not isinstance(result, str) else result
        unescaped = raw.replace('\\"', '"').replace("\\/", "/")
        dialogs = re.findall(r'fom\s+13799\s+40\s+"([^"]+)"\s+35\s+"([^"]+)"', unescaped)
        if dialogs:
            title, body = dialogs[0]
            return f"{title}: {body}"
        if "bad_password" in unescaped or "incorrect_password" in unescaped:
            return "The password you entered is incorrect."
        skip_prefixes = ("com.bloks.", "Optimistic ", "CAA_", "TWO_STEP_", "INTERNAL_", "http://", "https://")
        for text in re.findall(r'"([A-Za-z0-9 ,.\'\-?!•+*@:()]{10,180})"', unescaped):
            if " " not in text or any(text.startswith(p) for p in skip_prefixes):
                continue
            if any(ch in text for ch in ("{", "}", "\\", "_")):
                continue
            return text
        return ""

    def _extract_two_step_verification_context(self, outcome: Any) -> Optional[str]:
        raw = json.dumps(outcome, default=str) if not isinstance(outcome, str) else outcome
        if "two_step_verification" not in raw:
            return None
        for marker in (
            "com.bloks.www.ap.two_step_verification.code_entry_async",
            "com.bloks.www.ap.two_step_verification.code_entry",
            "com.bloks.www.ap.two_step_verification.entrypoint_async",
            "com.bloks.www.ap.two_step_verification.approve_from_another_device",
        ):
            if marker in raw:
                ctx = self._extract_bloks_context(raw, marker)
                if ctx:
                    return ctx
        return self._extract_bloks_context(raw)

    def _exception_context(self, outcome: Any) -> dict[str, Any]:
        res = outcome.get("result") if isinstance(outcome, dict) else outcome
        return {
            "two_factor_info": res if isinstance(res, dict) else {},
            "bloks_markers": self._caa_result_action_markers(outcome),
        }

    # ------------------------------------------------------------------ CAA Bloks Login
    def bloks_caa_login(self, verification_code: str = "") -> dict[str, Any]:
        """Primary Instagram Android 457.0.0.55.73 CAA Bloks login flow."""
        if not self.username or not self.password:
            raise BadCredentials("Both username and password must be provided.")
        if not self.pub_key_pem:
            try:
                self.pre_login_bootstrap()
            except Exception:
                log.debug("pre_login_bootstrap failed before CAA login, using fallback RSA key", exc_info=True)

        enc_password = encrypt_password(
            self.password,
            key_id=self.pub_key_id,
            pub_key_pem=self.pub_key_pem,
        )
        server_params = {
            "credential_type": "password",
            "password": enc_password,
            "contact_point": self.username,
            "try_num": 1,
            "device_id": self.android_device_id,
            "family_device_id": self.phone_id,
            "waterfall_id": str(uuid.uuid4()),
            "machine_id": self.mid,
            "server_login_source": "login",
            "event_flow": "login_manual",
            "event_step": "home_page",
            "from_native_screen": True,
            "is_from_logged_in_switcher": False,
        }
        result = self.bloks_action(
            "com.bloks.www.bloks.caa.login.async.send_login_request",
            {"server_params": server_params},
            login=True,
        )
        if self.authorization:
            return {"logged_in": True, "result": result}

        raw_str = json.dumps(result, default=str)
        if "bad_password" in raw_str or "incorrect_password" in raw_str:
            raise BadPassword(self._caa_extract_rejection_message(result) or "Incorrect password", response=self.last_response)

        # Follow entrypoint_async automatically if returned so two-step context is ready
        if "com.bloks.www.ap.two_step_verification.entrypoint_async" in raw_str:
            ctx1 = self._extract_bloks_context(raw_str, "com.bloks.www.ap.two_step_verification.entrypoint_async")
            if ctx1:
                step2 = self.bloks_action(
                    "com.bloks.www.ap.two_step_verification.entrypoint_async",
                    {
                        "server_params": {
                            "INTERNAL__latency_qpl_marker_id": 36707139,
                            "INTERNAL__latency_qpl_instance_id": 88510646300001,
                            "context_data": ctx1,
                            "device_id": self.uuid,
                            "use_open_instead_of_push": False,
                            "use_close_instead_of_back": False,
                        },
                        "client_input_params": {
                            "has_whatsapp_installed": False,
                            "machine_id": self.mid,
                            "family_device_id": self.phone_id,
                            "auth_secure_device_id": "",
                            "accounts_list": [],
                        },
                    },
                    login=True,
                )
                if self.authorization:
                    return {"logged_in": True, "result": step2}
                outcome = {"logged_in": False, "result": step2, "reason": "two_step_verification"}
                if verification_code and verification_code.strip():
                    if self._login_with_bloks_two_factor(verification_code.strip(), outcome, None):
                        return {"logged_in": True, "result": self.last_json}
                return outcome

        return {"logged_in": bool(self.authorization), "result": result, "reason": self._caa_extract_rejection_message(result)}

    def _login_with_bloks_two_factor(self, verification_code: str, outcome: dict[str, Any], exc: Optional[Exception]) -> bool:
        """Advance Bloks Two-Step Verification screens and submit the verification code."""
        code = "".join((verification_code or "").split())
        if not code:
            if exc:
                raise exc
            return False

        cur_data = outcome.get("result") if isinstance(outcome, dict) else outcome
        s = json.dumps(cur_data, default=str)

        # If on approve_from_another_device, pivot via "Try another way" -> challenge_picker -> code_entry
        if "com.bloks.www.ap.two_step_verification.approve_from_another_device" in s and "code_entry" not in s:
            ctx2 = self._extract_bloks_context(s, "com.bloks.www.ap.two_step_verification.approve_from_another_device")
            if ctx2:
                cur_data = self.bloks_action(
                    "com.bloks.www.ap.two_step_verification.approve_from_another_device",
                    {
                        "server_params": {
                            "context_data": ctx2,
                            "show_close_button": False,
                            "is_dismissable": True,
                            "device_id": self.uuid,
                            "INTERNAL_INFRA_screen_id": "approve_from_another_device",
                        },
                        "client_input_params": {"aac": ""},
                    },
                    login=True,
                )
                if self.authorization:
                    return True
                s = json.dumps(cur_data, default=str)

            ctx3 = self._extract_bloks_context(s, "com.bloks.www.ap.two_step_verification.approve_from_another_device_async")
            if ctx3:
                cur_data = self.bloks_action(
                    "com.bloks.www.ap.two_step_verification.approve_from_another_device_async",
                    {
                        "server_params": {
                            "INTERNAL__latency_qpl_marker_id": 36707139,
                            "INTERNAL__latency_qpl_instance_id": 64401329700000,
                            "context_data": ctx3,
                            "is_try_another_way": True,
                            "device_id": self.uuid,
                        },
                        "client_input_params": {"aac": ""},
                    },
                    login=True,
                )
                s = json.dumps(cur_data, default=str)
                ctx4 = self._extract_bloks_context(s, "com.bloks.www.ap.two_step_verification.challenge_picker")
                if ctx4:
                    cur_data = self.bloks_action(
                        "com.bloks.www.ap.two_step_verification.challenge_picker",
                        {
                            "server_params": {
                                "context_data": ctx4,
                                "show_close_button": False,
                                "is_dismissable": True,
                                "device_id": self.uuid,
                                "INTERNAL_INFRA_screen_id": "method_picker",
                            },
                            "client_input_params": {"aac": ""},
                        },
                        login=True,
                    )
                    s = json.dumps(cur_data, default=str)
                    methods = [m for m in re.findall(r'dqa\s+\\"[a-z0-9]+\\"\s+\\"([A-Z_]+)\\"', s) if m != "AFAD"]
                    preferred = "TOTP" if "TOTP" in methods else ("SMS" if "SMS" in methods else (methods[0] if methods else "TOTP"))
                    m_act = re.search(r"(com\.bloks\.www\.(?:bloks\.)?ap\.two_step_verification\.challenge_picker\.async)", s)
                    picker_action = m_act.group(1) if m_act else "com.bloks.www.bloks.ap.two_step_verification.challenge_picker.async"
                    ctx5 = self._extract_bloks_context(s, picker_action)
                    if ctx5:
                        cur_data = self.bloks_action(
                            picker_action,
                            {
                                "server_params": {
                                    "INTERNAL__latency_qpl_marker_id": 36707139,
                                    "INTERNAL__latency_qpl_instance_id": 82660104100212,
                                    "context_data": ctx5,
                                    "device_id": self.uuid,
                                },
                                "client_input_params": {"selected_challenge": preferred, "aac": ""},
                            },
                            login=True,
                        )
                        s = json.dumps(cur_data, default=str)

        # Open code_entry screen if we haven't reached code_entry_async yet
        if "com.bloks.www.ap.two_step_verification.code_entry_async" not in s:
            ctx_ce = self._extract_bloks_context(s, "com.bloks.www.ap.two_step_verification.code_entry")
            if ctx_ce:
                cur_data = self.bloks_action(
                    "com.bloks.www.ap.two_step_verification.code_entry",
                    {
                        "server_params": {
                            "context_data": ctx_ce,
                            "show_close_button": False,
                            "is_dismissable": True,
                            "device_id": self.uuid,
                            "INTERNAL_INFRA_screen_id": "generic_code_entry",
                        },
                        "client_input_params": {"aac": ""},
                    },
                    login=True,
                )
                s = json.dumps(cur_data, default=str)

        ctx_submit = self._extract_bloks_context(s, "com.bloks.www.ap.two_step_verification.code_entry_async")
        if not ctx_submit:
            if exc:
                raise exc
            return False

        self.bloks_action(
            "com.bloks.www.ap.two_step_verification.code_entry_async",
            {
                "server_params": {
                    "INTERNAL__latency_qpl_marker_id": 36707139,
                    "INTERNAL__latency_qpl_instance_id": 84259678600219,
                    "context_data": ctx_submit,
                    "device_id": self.uuid,
                },
                "client_input_params": {
                    "code": code,
                    "machine_id": self.mid,
                    "device_id": self.android_device_id,
                    "family_device_id": self.phone_id,
                    "auth_secure_device_id": "",
                    "aac": "",
                },
            },
            login=True,
        )
        return bool(self.authorization)

    # ------------------------------------------------------------------ Legacy REST Login
    def login_legacy(
        self,
        username: str,
        password: str,
        relogin: bool = False,
        verification_code: str = "",
    ) -> bool:
        """Classic POST /api/v1/accounts/login/ + /api/v1/accounts/two_factor_login/."""
        self.username = (username or "").strip()
        self.password = password
        if not self.username or not self.password:
            raise BadCredentials("Both username and password must be provided.")
        if relogin:
            self._clear_session_state(
                clear_authorization_data=True,
                clear_authorization_header=True,
                clear_private_cookies=True,
                clear_public_cookies=True,
            )
            self.relogin_attempt += 1
        if self.user_id and not relogin:
            try:
                self.account_info()
                return True
            except LoginRequired:
                return self.login_legacy(username, password, relogin=True, verification_code=verification_code)

        if not self.pub_key_pem:
            try:
                self.pre_login_bootstrap()
            except Exception:
                pass

        enc_password = encrypt_password(self.password, key_id=self.pub_key_id, pub_key_pem=self.pub_key_pem)
        payload = {
            "username": self.username,
            "enc_password": enc_password,
            "device_id": self.android_device_id,
            "guid": self.uuid,
            "adid": self.advertising_id,
            "phone_id": self.phone_id,
            "jazoest": compute_jazoest(self.phone_id),
            "login_attempt_count": str(self.relogin_attempt),
            "google_tokens": "[]",
            "waterfall_id": str(uuid.uuid4()),
        }
        try:
            data = self.private_request("accounts/login/", data=payload, with_signature=True, login=True)
        except TwoFactorRequired as e:
            tfi = e.two_factor_info or (self.last_json or {}).get("two_factor_info") or {}
            identifier = str(tfi.get("two_factor_identifier") or "")
            if not verification_code or not identifier:
                raise
            method = "3" if tfi.get("totp_two_factor_on") else ("1" if tfi.get("sms_two_factor_on") else "2")
            tf_payload = {
                "username": self.username,
                "verification_method": method,
                "two_factor_identifier": identifier,
                "device_id": self.android_device_id,
                "phone_id": self.phone_id,
                "guid": self.uuid,
                "verification_code": verification_code.strip(),
                "trust_this_device": "1",
                "waterfall_id": str(uuid.uuid4()),
            }
            data = self.private_request("accounts/two_factor_login/", data=tf_payload, with_signature=True, login=True)

        user = data.get("logged_in_user") if isinstance(data, dict) else None
        if isinstance(user, dict) and user.get("pk"):
            self.user_id = str(user["pk"])
            if user.get("username"):
                self.username = str(user["username"])
        self.login_flow()
        self.last_login = time.time()
        self.relogin_attempt = 0
        return True

    # ------------------------------------------------------------------ Cookie / SessionID Login
    def login_by_sessionid(self, sessionid: str) -> bool:
        """Authenticate using an Instagram sessionid cookie by constructing Bearer IGT:2:<b64>."""
        raw_sid = (sessionid or "").strip()
        decoded = unquote(raw_sid)
        parts = decoded.split(":")
        if len(parts) < 2 or not parts[0].isdigit():
            raise BadCredentials("Invalid sessionid format")
        uid = parts[0]

        auth_dict = {"ds_user_id": uid, "sessionid": raw_sid, "should_use_header_over_cookies": True}
        b64 = base64.b64encode(json.dumps(auth_dict, separators=(",", ":")).encode("utf-8")).decode("ascii")
        self.authorization = f"Bearer IGT:2:{b64}"
        self.authorization_data = {"ds_user_id": uid, "sessionid": raw_sid}
        self.user_id = uid
        self.cookies["sessionid"] = raw_sid
        self.cookies["ds_user_id"] = uid
        self._sync_cookies_to_session()

        user = self.account_info()
        if user.username:
            self.username = user.username
        if user.pk:
            self.user_id = str(user.pk)
        self.last_login = time.time()
        self.relogin_attempt = 0
        return True

    # ------------------------------------------------------------------ Post-Login & Account Info
    def login_flow(self) -> bool:
        """Best-effort lightweight post-login warm-up matching Android cold start."""
        try:
            self.account_info()
        except Exception:
            pass
        return True

    def account_info(self) -> User:
        """GET /api/v1/accounts/current_user/?edit=true — validates active session & populates user_id/username."""
        data = self.private_request("accounts/current_user/", params={"edit": "true"})
        user_dict = data.get("user") if isinstance(data, dict) else None
        if not isinstance(user_dict, dict):
            raise LoginRequired("Unable to retrieve current_user profile", response=self.last_response)
        user = extract_user(user_dict)
        if user.pk:
            self.user_id = str(user.pk)
        if user.username:
            self.username = user.username
        return user

    def logout(self) -> bool:
        """POST /api/v1/accounts/logout/ and clear local credentials."""
        try:
            self.private_request(
                "accounts/logout/",
                data={
                    "phone_id": self.phone_id,
                    "_uid": str(self.user_id or ""),
                    "guid": self.uuid,
                    "device_id": self.android_device_id,
                    "_uuid": self.uuid,
                    "one_tap_app_login": "0",
                },
                with_signature=False,
                login=True,
            )
        finally:
            self._clear_session_state(
                clear_authorization_data=True,
                clear_authorization_header=True,
                clear_private_cookies=True,
                clear_public_cookies=True,
            )
        return True

    # ------------------------------------------------------------------ Challenge Resolver
    def challenge_resolve(self, last_json: dict[str, Any]) -> bool:
        """Resolve standard Instagram REST challenge checkpoints via challenge_code_handler."""
        api_path = json_value(last_json, "challenge", "api_path") or ""
        if not api_path or api_path == "/challenge/":
            raise ChallengeUnknownStep("Generic challenge requires manual verification in the Instagram app")

        rel_path = api_path.lstrip("/")
        if rel_path.startswith("api/v1/"):
            rel_path = rel_path[len("api/v1/") :]

        info = self.private_request(
            rel_path,
            params={"guid": self.uuid, "device_id": self.android_device_id},
            login=True,
        )
        step_name = str(info.get("step_name") or "")
        step_data = info.get("step_data") or {}

        if step_name in ("selfie_captcha", "delta_login_review"):
            if step_name == "selfie_captcha":
                raise ChallengeSelfieCaptcha("Instagram requires selfie/captcha verification")
            # Attempt "It was me" confirmation for delta_login_review
            res = self.private_request(
                rel_path,
                data={"choice": "0", "_uuid": self.uuid, "guid": self.uuid, "device_id": self.android_device_id},
                with_signature=False,
                login=True,
            )
            return bool(res.get("logged_in_user") or res.get("status") == "ok")

        if step_name == "recaptcha":
            raise RecaptchaChallengeForm("Instagram requires interactive reCAPTCHA")
        if step_name == "select_contact_point_recovery":
            raise SelectContactPointRecoveryForm("Instagram requires contact point recovery")
        if step_name == "change_password":
            if self.change_password_handler:
                self.change_password_handler(self.username)
            raise ChallengeRequired("Instagram requires a password change")

        if step_name in ("select_verify_method", "verify_email", "verify_code"):
            choice = ChallengeChoice.EMAIL if step_data.get("email") else ChallengeChoice.SMS
            if step_name == "select_verify_method":
                self.private_request(
                    rel_path,
                    data={
                        "choice": str(int(choice)),
                        "_uuid": self.uuid,
                        "guid": self.uuid,
                        "device_id": self.android_device_id,
                    },
                    with_signature=False,
                    login=True,
                )
            if not self.challenge_code_handler:
                raise ChallengeRequired("No challenge_code_handler configured")
            code = self.challenge_code_handler(self.username, choice)
            if not code:
                raise ChallengeRequired("No verification code entered")
            res = self.private_request(
                rel_path,
                data={
                    "security_code": str(code).strip(),
                    "_uuid": self.uuid,
                    "guid": self.uuid,
                    "device_id": self.android_device_id,
                },
                with_signature=False,
                login=True,
            )
            if res.get("logged_in_user") or res.get("status") == "ok" or self.authorization:
                return True
            raise ChallengeRequired(str(res.get("message") or "Challenge verification rejected"))

        raise ChallengeUnknownStep(f"Unsupported challenge step: {step_name or 'unknown'}")
