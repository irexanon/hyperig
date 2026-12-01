"""JSON-to-model extractors for Instagram Android REST v1 & Iris payloads (spec/70 & spec/80)."""
from datetime import datetime, timezone
from typing import Any, Optional

from .crypto import media_pk_to_code
from .models import (
    DirectLink,
    DirectMedia,
    DirectMessage,
    DirectThread,
    Highlight,
    Media,
    Resource,
    Story,
    Track,
    User,
    UserShort,
)


def _best_photo_url(data: dict[str, Any]) -> Optional[str]:
    """Select maximum width*height candidate from image_versions2.candidates (spec/80-media.md Sec 1.1)."""
    iv2 = data.get("image_versions2")
    if isinstance(iv2, dict):
        cands = iv2.get("candidates")
        if isinstance(cands, list) and cands:
            best = max(
                (c for c in cands if isinstance(c, dict) and c.get("url")),
                key=lambda c: int(c.get("width") or 0) * int(c.get("height") or 0),
                default=None,
            )
            if best:
                return str(best["url"])
    for key in ("thumbnail_url", "display_url"):
        if data.get(key):
            return str(data[key])
    return None


def _best_video_url(data: dict[str, Any]) -> Optional[str]:
    """Select type==101 or largest width*height video from video_versions (spec/80-media.md Sec 1.2)."""
    versions = data.get("video_versions")
    if isinstance(versions, list) and versions:
        valid = [v for v in versions if isinstance(v, dict) and v.get("url")]
        if valid:
            # Prefer progressive high-res type 101, else largest area
            t101 = [v for v in valid if int(v.get("type") or 0) == 101]
            pool = t101 or valid
            best = max(pool, key=lambda v: int(v.get("width") or 0) * int(v.get("height") or 0))
            return str(best["url"])
    if data.get("video_url"):
        return str(data["video_url"])
    return None


def _ts_to_utc(val: Any) -> datetime:
    """Parse Unix seconds or microseconds into timezone-aware UTC datetime."""
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    try:
        n = float(val)
        if n > 1e14:  # microseconds (Direct v2)
            n = n / 1_000_000.0
        elif n > 1e11:  # milliseconds
            n = n / 1_000.0
        return datetime.fromtimestamp(n, tz=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def extract_user_short(data: dict[str, Any]) -> UserShort:
    if not isinstance(data, dict):
        return UserShort(pk="")
    pk = str(data.get("pk") or data.get("pk_id") or data.get("id") or "")
    return UserShort(
        pk=pk,
        username=str(data.get("username") or ""),
        full_name=str(data.get("full_name") or ""),
        is_private=bool(data.get("is_private", False)),
        is_verified=bool(data.get("is_verified", False)),
        profile_pic_url=data.get("profile_pic_url"),
        raw=data,
    )


def extract_user(data: dict[str, Any]) -> User:
    if not isinstance(data, dict):
        return User(pk="")
    pk = str(data.get("pk") or data.get("pk_id") or data.get("id") or "")
    hd = None
    hd_info = data.get("hd_profile_pic_url_info")
    if isinstance(hd_info, dict) and hd_info.get("url"):
        hd = str(hd_info["url"])
    elif isinstance(data.get("hd_profile_pic_versions"), list) and data["hd_profile_pic_versions"]:
        best = max(
            (v for v in data["hd_profile_pic_versions"] if isinstance(v, dict) and v.get("url")),
            key=lambda v: int(v.get("width") or 0) * int(v.get("height") or 0),
            default=None,
        )
        if best:
            hd = str(best["url"])
    if not hd:
        hd = data.get("profile_pic_url_hd") or data.get("profile_pic_url")

    ext_url = data.get("external_url")
    if not ext_url and isinstance(data.get("bio_links"), list) and data["bio_links"]:
        first_link = data["bio_links"][0]
        if isinstance(first_link, dict):
            ext_url = first_link.get("url") or first_link.get("lynx_url")

    return User(
        pk=pk,
        username=str(data.get("username") or ""),
        full_name=str(data.get("full_name") or ""),
        biography=str(data.get("biography") or ""),
        external_url=str(ext_url) if ext_url else None,
        is_private=bool(data.get("is_private", False)),
        is_verified=bool(data.get("is_verified", False)),
        is_business=bool(data.get("is_business", False) or int(data.get("account_type") or 1) in (2, 3)),
        category=data.get("category"),
        category_name=data.get("category_name") or data.get("category"),
        media_count=int(data.get("media_count") or 0),
        follower_count=int(data.get("follower_count") or 0),
        following_count=int(data.get("following_count") or 0),
        profile_pic_url=data.get("profile_pic_url"),
        profile_pic_url_hd=str(hd) if hd else None,
        raw=data,
    )


def extract_resource(data: dict[str, Any]) -> Resource:
    pk = str(data.get("pk") or data.get("id") or "").split("_")[0]
    return Resource(
        pk=pk,
        media_type=int(data.get("media_type") or 1),
        thumbnail_url=_best_photo_url(data),
        video_url=_best_video_url(data),
        raw=data,
    )


def extract_media(data: dict[str, Any]) -> Media:
    if not isinstance(data, dict):
        return Media(pk="", id="")
    if "media" in data and isinstance(data["media"], dict) and not data.get("pk"):
        data = data["media"]
    raw_id = str(data.get("id") or data.get("pk") or "")
    pk = str(data.get("pk") or raw_id.split("_")[0])
    code = str(data.get("code") or "")
    if not code and pk.isdigit():
        try:
            code = media_pk_to_code(pk)
        except Exception:
            code = ""
    caption_obj = data.get("caption")
    caption_text = str(caption_obj.get("text") or "") if isinstance(caption_obj, dict) else str(data.get("caption_text") or "")
    carousel = data.get("carousel_media") or []
    resources = [extract_resource(r) for r in carousel if isinstance(r, dict)]
    user_data = data.get("user")
    user = extract_user_short(user_data) if isinstance(user_data, dict) else None
    thumb = _best_photo_url(data) or (resources[0].thumbnail_url if resources else None)
    vid = _best_video_url(data)

    return Media(
        pk=pk,
        id=raw_id or pk,
        code=code,
        taken_at=_ts_to_utc(data.get("taken_at") or 0),
        media_type=int(data.get("media_type") or 1),
        product_type=str(data.get("product_type") or ""),
        caption_text=caption_text,
        like_count=int(data.get("like_count") or 0),
        comment_count=int(data.get("comment_count") or 0),
        view_count=int(data.get("view_count") or 0),
        play_count=int(data.get("play_count") or data.get("ig_play_count") or 0),
        thumbnail_url=thumb,
        video_url=vid,
        resources=resources,
        clips_metadata=data.get("clips_metadata") if isinstance(data.get("clips_metadata"), dict) else {},
        user=user,
        raw=data,
    )


def extract_story(data: dict[str, Any]) -> Story:
    if not isinstance(data, dict):
        return Story(pk="", id="")
    raw_id = str(data.get("id") or data.get("pk") or "")
    pk = str(data.get("pk") or raw_id.split("_")[0])
    code = str(data.get("code") or "")
    user_data = data.get("user")
    return Story(
        pk=pk,
        id=raw_id or pk,
        code=code,
        taken_at=_ts_to_utc(data.get("taken_at") or 0),
        media_type=int(data.get("media_type") or 1),
        product_type=str(data.get("product_type") or "story"),
        thumbnail_url=_best_photo_url(data),
        video_url=_best_video_url(data),
        user=extract_user_short(user_data) if isinstance(user_data, dict) else None,
        raw=data,
    )


def extract_highlight(data: dict[str, Any]) -> Highlight:
    if not isinstance(data, dict):
        return Highlight(pk="", id="")
    raw_id = str(data.get("id") or data.get("pk") or "")
    pk = raw_id.split(":")[-1] if ":" in raw_id else raw_id
    items_raw = data.get("items") or []
    items = [extract_story(i) for i in items_raw if isinstance(i, dict)]
    user_data = data.get("user")
    return Highlight(
        pk=pk,
        id=raw_id or f"highlight:{pk}",
        title=str(data.get("title") or ""),
        media_count=int(data.get("media_count") or len(items)),
        cover_media=data.get("cover_media") if isinstance(data.get("cover_media"), dict) else {},
        items=items,
        user=extract_user_short(user_data) if isinstance(user_data, dict) else None,
        raw=data,
    )


def extract_track(data: dict[str, Any]) -> Track:
    if not isinstance(data, dict):
        return Track(id="")
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else data
    orig = meta.get("original_sound_info") if isinstance(meta.get("original_sound_info"), dict) else {}
    music = meta.get("music_info") if isinstance(meta.get("music_info"), dict) else {}
    asset = music.get("music_asset_info") if isinstance(music.get("music_asset_info"), dict) else {}
    src = orig or asset or meta
    return Track(
        id=str(src.get("audio_asset_id") or src.get("id") or data.get("id") or ""),
        title=str(src.get("original_audio_title") or src.get("title") or ""),
        subtitle=str(src.get("subtitle") or ""),
        display_artist=str(src.get("display_artist") or (src.get("ig_artist") or {}).get("username") or ""),
        progressive_download_url=src.get("progressive_download_url") or meta.get("progressive_download_url"),
        fast_start_progressive_download_url=src.get("fast_start_progressive_download_url") or meta.get("fast_start_progressive_download_url"),
        reactive_audio_download_url=src.get("reactive_audio_download_url") or meta.get("reactive_audio_download_url"),
        raw=data,
    )


def _extract_direct_media(data: dict[str, Any]) -> DirectMedia:
    audio_url = None
    audio = data.get("audio")
    if isinstance(audio, dict):
        audio_url = audio.get("audio_src") or audio.get("url")
    if not audio_url:
        audio_url = data.get("audio_url") or data.get("audio_src")
    return DirectMedia(
        id=str(data.get("id") or data.get("pk") or ""),
        media_type=int(data.get("media_type") or 1),
        thumbnail_url=_best_photo_url(data),
        video_url=_best_video_url(data),
        audio_url=str(audio_url) if audio_url else None,
        image_versions2=data.get("image_versions2") if isinstance(data.get("image_versions2"), dict) else {},
        video_versions=data.get("video_versions") if isinstance(data.get("video_versions"), list) else [],
        raw=data,
    )


def extract_direct_message(data: dict[str, Any], thread_id: Optional[str] = None) -> DirectMessage:
    if not isinstance(data, dict):
        return DirectMessage(id="")
    item_id = str(data.get("item_id") or data.get("id") or "")
    item_type = str(data.get("item_type") or "")
    user_id = str(data.get("user_id")) if data.get("user_id") is not None else None
    ts = _ts_to_utc(data.get("timestamp") or 0)

    link_obj = None
    if isinstance(data.get("link"), dict):
        lk = data["link"]
        link_obj = DirectLink(
            text=str(lk.get("text") or ""),
            link_context=lk.get("link_context") if isinstance(lk.get("link_context"), dict) else {},
            raw=lk,
        )

    media_obj = None
    if isinstance(data.get("voice_media"), dict):
        vm = data["voice_media"]
        inner = vm.get("media") if isinstance(vm.get("media"), dict) else vm
        media_obj = _extract_direct_media(inner)
    elif isinstance(data.get("media"), dict):
        media_obj = _extract_direct_media(data["media"])
    elif isinstance(data.get("raven_media"), dict):
        media_obj = _extract_direct_media(data["raven_media"])

    visual_media = data.get("visual_media") if isinstance(data.get("visual_media"), dict) else None
    if visual_media and isinstance(visual_media.get("media"), dict):
        # Enrich visual_media["media"] with resolved thumbnail_url/video_url for formatting.render()
        vm_inner = dict(visual_media["media"])
        vm_inner.setdefault("thumbnail_url", _best_photo_url(vm_inner))
        vm_inner.setdefault("video_url", _best_video_url(vm_inner))
        visual_media = dict(visual_media, media=vm_inner)

    clip_obj = None
    if isinstance(data.get("clip"), dict):
        clip_raw = data["clip"].get("clip") if isinstance(data["clip"].get("clip"), dict) else data["clip"]
        clip_obj = extract_media(clip_raw)

    media_share_obj = None
    if isinstance(data.get("media_share"), dict):
        media_share_obj = extract_media(data["media_share"])

    xma_share = None
    if isinstance(data.get("xma_media_share"), list) and data["xma_media_share"]:
        xma_share = data["xma_media_share"][0]
    elif isinstance(data.get("xma_share"), dict):
        xma_share = data["xma_share"]
    elif isinstance(data.get("xma_link"), list) and data["xma_link"]:
        xma_share = data["xma_link"][0]
    if isinstance(xma_share, dict):
        xma_share = dict(xma_share)
        if not xma_share.get("title"):
            xma_share["title"] = xma_share.get("header_title_text") or xma_share.get("title_text") or ""
        if not xma_share.get("video_url"):
            xma_share["video_url"] = xma_share.get("target_url") or xma_share.get("playable_url") or ""

    return DirectMessage(
        id=item_id,
        user_id=user_id,
        thread_id=str(thread_id or data.get("thread_id") or "") or None,
        timestamp=ts,
        item_type=item_type,
        is_sent_by_viewer=bool(data.get("is_sent_by_viewer", False)),
        text=data.get("text"),
        link=link_obj,
        media=media_obj,
        visual_media=visual_media,
        clip=clip_obj,
        media_share=media_share_obj,
        xma_share=xma_share,
        reel_share=data.get("reel_share") if isinstance(data.get("reel_share"), dict) else None,
        story_share=data.get("story_share") if isinstance(data.get("story_share"), dict) else None,
        animated_media=data.get("animated_media") if isinstance(data.get("animated_media"), dict) else None,
        placeholder=data.get("placeholder") if isinstance(data.get("placeholder"), dict) else None,
        client_context=str(data.get("client_context") or "") or None,
        raw=data,
    )


def extract_direct_thread(data: dict[str, Any]) -> DirectThread:
    if not isinstance(data, dict):
        return DirectThread(id="", pk="", thread_id="")
    tid = str(data.get("thread_id") or data.get("id") or "")
    tv2 = str(data.get("thread_v2_id") or tid)
    users = [extract_user_short(u) for u in (data.get("users") or []) if isinstance(u, dict)]
    items = [extract_direct_message(it, thread_id=tid) for it in (data.get("items") or []) if isinstance(it, dict)]
    return DirectThread(
        id=tid,
        pk=tv2,
        thread_id=tid,
        thread_v2_id=tv2,
        thread_title=str(data.get("thread_title") or ""),
        is_group=bool(data.get("is_group", False)),
        users=users,
        messages=items,
        last_seen_at=data.get("last_seen_at") if isinstance(data.get("last_seen_at"), dict) else {},
        oldest_cursor=data.get("oldest_cursor"),
        has_older=bool(data.get("has_older", False)),
        muted=bool(data.get("muted", False)),
        raw=data,
    )
