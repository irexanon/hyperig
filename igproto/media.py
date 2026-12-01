"""Profiles, feeds, clips, stories, highlights, friendships, GraphQL, URL parsers, and zero-leak CDN downloaders."""
import json
import logging
import mimetypes
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests

from .crypto import media_code_to_pk
from .exceptions import (
    ClientConnectionError,
    ClientError,
    ClientNotFoundError,
    MediaNotFound,
    UserNotFound,
)
from .extractors import (
    extract_highlight,
    extract_media,
    extract_story,
    extract_track,
    extract_user,
    extract_user_short,
)
from .models import Highlight, Media, Story, Track, User, UserShort

log = logging.getLogger("igproto.media")

_MEDIA_URL_RE = re.compile(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)/?", re.I)
_STORY_URL_RE = re.compile(r"/stories/[^/]+/(\d+)", re.I)
_HIGHLIGHT_URL_RE = re.compile(r"/stories/highlights/(\d+)", re.I)


def _guess_extension(url: str, content_type: str, default: str) -> str:
    path_ext = Path(urlparse(url).path).suffix.lower()
    if path_ext in (".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".m4a", ".mp3", ".aac"):
        return ".jpg" if path_ext == ".jpeg" else path_ext
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "video/mp4": ".mp4",
        "audio/mp4": ".m4a",
        "audio/mpeg": ".mp3",
        "audio/aac": ".aac",
    }
    if ct in mapping:
        return mapping[ct]
    guessed = mimetypes.guess_extension(ct) if ct else None
    return guessed or default


class MediaMixin:
    """Pure Android REST v1 & Pando GraphQL read methods + zero-leak CDN download helpers."""

    # ------------------------------------------------------------------ GraphQL (spec/60)
    def graphql_query(
        self,
        friendly_name: str,
        doc_id: str,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        """POST /api/v1/wwwgraphql/ig/query/ (live-verified Android v457/v458 Pando GraphQL)."""
        return self.private_request(
            "wwwgraphql/ig/query/",
            data={
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": friendly_name,
                "client_doc_id": str(doc_id),
                "variables": json.dumps(variables, separators=(",", ":")),
                "enable_canonical_naming": "true",
            },
            with_signature=False,
            extra_headers={
                "X-FB-Friendly-Name": friendly_name,
                "X-Client-Doc-Id": str(doc_id),
                "x-graphql-client-library": "pando",
            },
        )

    # ------------------------------------------------------------------ Users
    def user_info_by_username(self, username: str, use_cache: bool = True) -> User:
        """GET /api/v1/users/{username}/usernameinfo/."""
        key = (username or "").strip().lstrip("@").lower()
        if not key:
            raise UserNotFound("Empty username")
        if use_cache and key in self._user_cache:
            return self._user_cache[key]
        try:
            data = self.private_request(
                f"users/{key}/usernameinfo/",
                params={"entry_point": "profile", "from_module": "feed_timeline"},
            )
        except ClientNotFoundError as e:
            raise UserNotFound(str(e), response=e.response) from None
        raw_user = data.get("user") if isinstance(data, dict) else None
        if not isinstance(raw_user, dict):
            raise UserNotFound(f"User @{key} not found", response=self.last_response)
        user = extract_user(raw_user)
        self._user_cache[key] = user
        return user

    def user_info(self, user_id: str | int) -> User:
        """GET /api/v1/users/{user_id}/info/."""
        try:
            data = self.private_request(
                f"users/{user_id}/info/",
                params={"entry_point": "profile", "from_module": "feed_timeline"},
            )
        except ClientNotFoundError as e:
            raise UserNotFound(str(e), response=e.response) from None
        raw_user = data.get("user") if isinstance(data, dict) else None
        if not isinstance(raw_user, dict):
            raise UserNotFound(f"User {user_id} not found", response=self.last_response)
        return extract_user(raw_user)

    # ------------------------------------------------------------------ Feeds, Clips, Stories, Highlights
    def user_medias(self, user_id: str | int, amount: int = 12) -> list[Media]:
        """GET /api/v1/feed/user/{user_id}/ paginated up to `amount`."""
        out: list[Media] = []
        max_id: Optional[str] = None
        target = max(1, int(amount))
        while len(out) < target:
            params: dict[str, Any] = {
                "count": str(min(33, target - len(out))),
                "exclude_comment": "true",
                "only_fetch_first_carousel_media": "false",
            }
            if max_id:
                params["max_id"] = max_id
            data = self.private_request(f"feed/user/{user_id}/", params=params)
            items = data.get("items") or []
            if not items:
                break
            for item in items:
                out.append(extract_media(item))
                if len(out) >= target:
                    break
            if not data.get("more_available") or not data.get("next_max_id"):
                break
            max_id = str(data["next_max_id"])
        return out

    def user_clips(self, user_id: str | int, amount: int = 12) -> list[Media]:
        """POST /api/v1/clips/user/ paginated up to `amount`."""
        out: list[Media] = []
        max_id: Optional[str] = None
        target = max(1, int(amount))
        while len(out) < target:
            form: dict[str, Any] = {
                "target_user_id": str(user_id),
                "page_size": str(min(12, target - len(out))),
                "include_feed_video": "true",
            }
            if max_id:
                form["max_id"] = max_id
            data = self.private_request("clips/user/", data=form, with_signature=False)
            items = data.get("items") or []
            if not items:
                break
            for item in items:
                media_raw = item.get("media") if isinstance(item, dict) and isinstance(item.get("media"), dict) else item
                out.append(extract_media(media_raw))
                if len(out) >= target:
                    break
            paging = data.get("paging_info") if isinstance(data.get("paging_info"), dict) else {}
            if not paging.get("more_available") or not paging.get("max_id"):
                break
            max_id = str(paging["max_id"])
        return out

    def user_stories(self, user_id: str | int) -> list[Story]:
        """POST /api/v1/feed/reels_media/ for a single user's active story reel."""
        uid = str(user_id)
        data = self.private_request(
            "feed/reels_media/",
            data={
                "user_ids": json.dumps([uid], separators=(",", ":")),
                "supported_capabilities_new": json.dumps(
                    [{"name": "SUPPORTED_SDK_VERSIONS", "value": "186.0,187.0"}]
                ),
                "source": "profile",
            },
            with_signature=False,
        )
        reels = data.get("reels") if isinstance(data, dict) else {}
        reel = reels.get(uid) if isinstance(reels, dict) else None
        if reel is None and isinstance(data.get("reels_media"), list) and data["reels_media"]:
            reel = data["reels_media"][0]
        items = (reel or {}).get("items") or []
        return [extract_story(it) for it in items if isinstance(it, dict)]

    def user_highlights(self, user_id: str | int) -> list[Highlight]:
        """GET /api/v1/highlights/{user_id}/highlights_tray/."""
        data = self.private_request(
            f"highlights/{user_id}/highlights_tray/",
            params={
                "supported_capabilities_new": "[]",
                "phone_id": self.phone_id,
                "battery_level": "85",
                "is_charging": "0",
                "will_sound_on": "0",
            },
        )
        tray = data.get("tray") or []
        return [extract_highlight(h) for h in tray if isinstance(h, dict)]

    def highlight_info(self, highlight_pk: str | int) -> Highlight:
        """POST /api/v1/feed/reels_media/ for highlight:{pk}."""
        pk_clean = str(highlight_pk).split(":")[-1]
        reel_id = f"highlight:{pk_clean}"
        data = self.private_request(
            "feed/reels_media/",
            data={
                "reel_ids": json.dumps([reel_id], separators=(",", ":")),
                "user_ids": json.dumps([reel_id], separators=(",", ":")),
                "supported_capabilities_new": json.dumps(
                    [{"name": "SUPPORTED_SDK_VERSIONS", "value": "186.0,187.0"}]
                ),
                "source": "profile",
            },
            with_signature=False,
        )
        reels = data.get("reels") if isinstance(data, dict) else {}
        raw = reels.get(reel_id) if isinstance(reels, dict) else None
        if raw is None and isinstance(data.get("reels_media"), list) and data["reels_media"]:
            raw = data["reels_media"][0]
        if not isinstance(raw, dict):
            raise MediaNotFound(f"Highlight {pk_clean} not found", response=self.last_response)
        return extract_highlight(raw)

    # ------------------------------------------------------------------ Friendships
    def _friendship_list(self, user_id: str | int, kind: str, amount: int = 0) -> dict[str, UserShort]:
        users: dict[str, UserShort] = {}
        max_id: Optional[str] = None
        limit = int(amount) if amount and int(amount) > 0 else 0
        while True:
            params: dict[str, Any] = {
                "count": "200",
                "search_surface": "follow_list_page",
            }
            if max_id:
                params["max_id"] = max_id
            data = self.private_request(f"friendships/{user_id}/{kind}/", params=params)
            batch = data.get("users") or []
            if not batch:
                break
            for raw_u in batch:
                u = extract_user_short(raw_u)
                if u.pk:
                    users[u.pk] = u
                if limit and len(users) >= limit:
                    return users
            next_max = data.get("next_max_id")
            if not next_max:
                break
            max_id = str(next_max)
        return users

    def user_followers(self, user_id: str | int, amount: int = 0) -> dict[str, UserShort]:
        """GET /api/v1/friendships/{user_id}/followers/ -> dict[pk, UserShort]."""
        return self._friendship_list(user_id, "followers", amount=amount)

    def user_following(self, user_id: str | int, amount: int = 0) -> dict[str, UserShort]:
        """GET /api/v1/friendships/{user_id}/following/ -> dict[pk, UserShort]."""
        return self._friendship_list(user_id, "following", amount=amount)

    # ------------------------------------------------------------------ Single Media & Audio Track
    def media_info(self, media_pk: str | int) -> Media:
        """GET /api/v1/media/{media_pk}/info/."""
        pk = str(media_pk).split("_")[0]
        try:
            data = self.private_request(f"media/{pk}/info/")
        except ClientNotFoundError as e:
            raise MediaNotFound(str(e), response=e.response) from None
        items = data.get("items") or []
        if not items or not isinstance(items[0], dict):
            raise MediaNotFound(f"Media {pk} not found", response=self.last_response)
        return extract_media(items[0])

    def track_info_by_canonical_id(self, canonical_id: str) -> Track:
        """POST /api/v1/clips/music/ to resolve audio track progressive download URL."""
        data = self.private_request(
            "clips/music/",
            data={
                "audio_cluster_id": str(canonical_id),
                "music_canonical_id": str(canonical_id),
                "original_sound_audio_asset_id": str(canonical_id),
                "tab_type": "clips",
            },
            with_signature=False,
        )
        return extract_track(data if isinstance(data, dict) else {})

    # ------------------------------------------------------------------ URL Parsers
    @staticmethod
    def media_pk_from_url(url: str) -> str:
        parsed = urlparse((url or "").strip())
        m = _MEDIA_URL_RE.search(parsed.path)
        if not m:
            raise ValueError(f"Could not extract Instagram media shortcode from URL: {url}")
        return str(media_code_to_pk(m.group(1)))

    @staticmethod
    def story_pk_from_url(url: str) -> str:
        parsed = urlparse((url or "").strip())
        m = _STORY_URL_RE.search(parsed.path)
        if not m:
            raise ValueError(f"Could not extract Instagram story pk from URL: {url}")
        return m.group(1)

    @staticmethod
    def highlight_pk_from_url(url: str) -> str:
        parsed = urlparse((url or "").strip())
        m = _HIGHLIGHT_URL_RE.search(parsed.path)
        if not m:
            raise ValueError(f"Could not extract Instagram highlight pk from URL: {url}")
        return m.group(1)

    # ------------------------------------------------------------------ Zero-Leak CDN Downloads (spec/80 Sec 3)
    def _download_cdn_url(self, url: str, filename: str, folder: str | Path, default_ext: str) -> Path:
        """Download from *.cdninstagram.com / *.fbcdn.net with ZERO Authorization/cookie leakage."""
        target_dir = Path(folder)
        target_dir.mkdir(parents=True, exist_ok=True)
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        try:
            resp = requests.get(
                str(url),
                headers=headers,
                proxies=proxies,
                verify=self.tls_verify,
                timeout=60,
                stream=True,
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            raise ClientConnectionError(f"CDN download failed: {e}") from None

        ext = _guess_extension(str(url), resp.headers.get("Content-Type", ""), default_ext)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(filename or "media")).strip("._") or "media"
        out_path = target_dir / (safe_name if safe_name.lower().endswith(ext) else f"{safe_name}{ext}")
        with out_path.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    fh.write(chunk)
        return out_path

    def photo_download(self, media_pk: str | int, folder: str | Path = ".") -> Path:
        media = self.media_info(media_pk)
        if not media.thumbnail_url:
            raise ClientError(f"No photo URL found for media {media_pk}")
        return self._download_cdn_url(media.thumbnail_url, f"photo_{media.pk}", folder, ".jpg")

    def video_download(self, media_pk: str | int, folder: str | Path = ".") -> Path:
        media = self.media_info(media_pk)
        url = media.video_url or media.thumbnail_url
        if not url:
            raise ClientError(f"No video URL found for media {media_pk}")
        return self._download_cdn_url(url, f"video_{media.pk}", folder, ".mp4" if media.video_url else ".jpg")

    def clip_download(self, media_pk: str | int, folder: str | Path = ".") -> Path:
        return self.video_download(media_pk, folder=folder)

    def igtv_download(self, media_pk: str | int, folder: str | Path = ".") -> Path:
        return self.video_download(media_pk, folder=folder)

    def album_download(self, media_pk: str | int, folder: str | Path = ".") -> list[Path]:
        media = self.media_info(media_pk)
        paths: list[Path] = []
        if not media.resources:
            if media.video_url:
                return [self._download_cdn_url(media.video_url, f"album_{media.pk}_1", folder, ".mp4")]
            if media.thumbnail_url:
                return [self._download_cdn_url(media.thumbnail_url, f"album_{media.pk}_1", folder, ".jpg")]
            raise ClientError(f"Album {media_pk} has no downloadable resources")
        for idx, res in enumerate(media.resources, start=1):
            is_vid = res.media_type == 2 and bool(res.video_url)
            url = res.video_url if is_vid else (res.thumbnail_url or res.video_url)
            if not url:
                continue
            paths.append(
                self._download_cdn_url(url, f"album_{media.pk}_{idx:02d}", folder, ".mp4" if is_vid else ".jpg")
            )
        return paths

    def story_download(self, story_pk: str | int, folder: str | Path = ".") -> Path:
        media = self.media_info(story_pk)
        is_vid = media.media_type == 2 and bool(media.video_url)
        url = media.video_url if is_vid else (media.thumbnail_url or media.video_url)
        if not url:
            raise ClientError(f"No media URL found for story {story_pk}")
        return self._download_cdn_url(url, f"story_{media.pk}", folder, ".mp4" if is_vid else ".jpg")

    def story_download_by_url(self, url: str, filename: str = "story", folder: str | Path = ".") -> Path:
        default_ext = ".mp4" if ".mp4" in urlparse(str(url)).path.lower() else ".jpg"
        return self._download_cdn_url(str(url), filename, folder, default_ext)

    def track_download_by_url(self, url: str, filename: str = "audio", folder: str | Path = ".") -> Path:
        return self._download_cdn_url(str(url), filename, folder, ".m4a")
