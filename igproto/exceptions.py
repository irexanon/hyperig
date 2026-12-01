"""Typed exception hierarchy and helper utilities for igproto."""
from enum import IntEnum
from typing import Any


class ChallengeChoice(IntEnum):
    SMS = 0
    EMAIL = 1


class ClientError(Exception):
    """Base error raised by igproto API operations."""

    def __init__(self, message: str = "", response: Any = None, **kwargs: Any):
        self.message = str(message or "")
        self.response = response
        self.code = kwargs.get("code")
        self.error_type = kwargs.get("error_type")
        self.challenge = kwargs.get("challenge")
        self.two_factor_info = kwargs.get("two_factor_info")
        self.payload = kwargs
        super().__init__(self.message)


class ClientConnectionError(ClientError):
    """Transport/network failure communicating with Instagram."""


class ClientRequestTimeout(ClientConnectionError):
    """Request timed out."""


class ClientThrottledError(ClientError):
    """HTTP 429 Too Many Requests."""


class PleaseWaitFewMinutes(ClientThrottledError):
    """Instagram requested a cooldown before retrying."""


class FeedbackRequired(ClientError):
    """Action temporarily restricted (feedback_required)."""


class ClientLoginRequired(ClientError):
    """HTTP 403 login_required or expired session."""


class LoginRequired(ClientLoginRequired):
    """Session is expired or unauthenticated."""


class BadCredentials(LoginRequired):
    """Missing or invalid username/password."""


class BadPassword(BadCredentials):
    """Instagram rejected the password or flagged the login attempt."""


class ReloginAttemptExceeded(LoginRequired):
    """Exceeded maximum automatic re-login attempts."""


class ClientNeedsUpgradeError(ClientError):
    """Instagram returned needs_upgrade or rejected the client app profile."""


class TwoFactorRequired(LoginRequired):
    """Two-factor authentication code is required."""


class ChallengeRequired(ClientError):
    """Instagram requires a security challenge / checkpoint."""


class ChallengeSelfieCaptcha(ChallengeRequired):
    """Instagram requested a selfie video or interactive captcha."""


class RecaptchaChallengeForm(ChallengeRequired):
    """Instagram requested an interactive reCAPTCHA."""


class SelectContactPointRecoveryForm(ChallengeRequired):
    """Instagram requires account recovery via contact point selection."""


class ChallengeUnknownStep(ChallengeRequired):
    """Unrecognized challenge step that must be resolved in the official app."""


class ClientNotFoundError(ClientError):
    """HTTP 404 resource not found."""


class UserNotFound(ClientNotFoundError):
    """Target Instagram user was not found."""


class MediaNotFound(ClientNotFoundError):
    """Target Instagram media item was not found."""


class PrivateAccount(ClientError):
    """Target account or media is private and inaccessible."""


def json_value(data: Any, *path: Any, default: Any = None) -> Any:
    """Safely traverse nested dicts/lists by keys or indices."""
    cur = data
    for key in path:
        if cur is None:
            return default
        if isinstance(key, int):
            if isinstance(cur, (list, tuple)) and -len(cur) <= key < len(cur):
                cur = cur[key]
            else:
                return default
        elif isinstance(cur, dict):
            cur = cur.get(key)
        else:
            cur = getattr(cur, str(key), None)
    return default if cur is None else cur
