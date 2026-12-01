"""Typed data models for Instagram Android v457.0.0.55.73 responses (spec/70-models.md)."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional


@dataclass
class UserShort:
    pk: str
    username: str = ""
    full_name: str = ""
    is_private: bool = False
    is_verified: bool = False
    profile_pic_url: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class User(UserShort):
    biography: str = ""
    external_url: Optional[str] = None
    is_business: bool = False
    category: Optional[str] = None
    category_name: Optional[str] = None
    media_count: int = 0
    follower_count: int = 0
    following_count: int = 0
    profile_pic_url_hd: Optional[str] = None


@dataclass
class Resource:
    pk: str
    media_type: int = 1
    thumbnail_url: Optional[str] = None
    video_url: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Media:
    pk: str
    id: str
    code: str = ""
    taken_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    media_type: int = 1
    product_type: str = ""
    caption_text: str = ""
    like_count: int = 0
    comment_count: int = 0
    view_count: int = 0
    play_count: int = 0
    thumbnail_url: Optional[str] = None
    video_url: Optional[str] = None
    resources: list[Resource] = field(default_factory=list)
    clips_metadata: dict[str, Any] = field(default_factory=dict)
    user: Optional[UserShort] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Story:
    pk: str
    id: str
    code: str = ""
    taken_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    media_type: int = 1
    product_type: str = "story"
    thumbnail_url: Optional[str] = None
    video_url: Optional[str] = None
    user: Optional[UserShort] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Highlight:
    pk: str
    id: str
    title: str = ""
    media_count: int = 0
    cover_media: dict[str, Any] = field(default_factory=dict)
    items: list[Story] = field(default_factory=list)
    user: Optional[UserShort] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Track:
    id: str
    title: str = ""
    subtitle: str = ""
    display_artist: str = ""
    progressive_download_url: Optional[str] = None
    fast_start_progressive_download_url: Optional[str] = None
    reactive_audio_download_url: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class DirectLink:
    text: str = ""
    link_context: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class DirectMedia:
    id: str = ""
    media_type: int = 1
    thumbnail_url: Optional[str] = None
    video_url: Optional[str] = None
    audio_url: Optional[str] = None
    image_versions2: dict[str, Any] = field(default_factory=dict)
    video_versions: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class DirectMessage:
    id: str
    user_id: Optional[str] = None
    thread_id: Optional[str] = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    item_type: str = ""
    is_sent_by_viewer: bool = False
    text: Optional[str] = None
    link: Optional[DirectLink] = None
    media: Optional[DirectMedia] = None
    visual_media: Optional[dict[str, Any]] = None
    clip: Optional[Media] = None
    media_share: Optional[Media] = None
    xma_share: Optional[dict[str, Any]] = None
    reel_share: Optional[dict[str, Any]] = None
    story_share: Optional[dict[str, Any]] = None
    animated_media: Optional[dict[str, Any]] = None
    placeholder: Optional[dict[str, Any]] = None
    client_context: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class DirectThread:
    id: str
    pk: str
    thread_id: str
    thread_v2_id: str = ""
    thread_title: str = ""
    is_group: bool = False
    users: list[UserShort] = field(default_factory=list)
    messages: list[DirectMessage] = field(default_factory=list)
    last_seen_at: dict[str, Any] = field(default_factory=dict)
    oldest_cursor: Optional[str] = None
    has_older: bool = False
    muted: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
