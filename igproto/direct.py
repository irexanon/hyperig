"""Direct v2 messaging and Rupload media uploads (spec/52-rest-direct-v2.md & spec/80-media.md)."""
import hashlib
import json
import logging
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from .crypto import new_client_context
from .exceptions import ClientError
from .extractors import extract_direct_message, extract_direct_thread
from .models import DirectMessage, DirectThread

log = logging.getLogger("igproto.direct")


def _probe_media_duration_ms(path: Path) -> int:
    """Measure audio/video duration in milliseconds using ffprobe if available, falling back to 1000ms."""
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        sec = float(out.decode("utf-8", errors="ignore").strip())
        if sec > 0:
            return max(500, int(sec * 1000))
    except Exception:
        pass
    return 1000


def _probe_image_dimensions(path: Path) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return 1080, 1080


def _compute_voice_waveform(path: Path, bins: int = 30) -> list[float]:
    """Compute normalized [0.05..1.0] amplitude waveform samples for Direct voice notes."""
    try:
        raw = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-ac",
                "1",
                "-ar",
                "8000",
                "-f",
                "s16le",
                "-",
            ],
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        if len(raw) >= 4:
            import struct

            samples = struct.unpack(f"<{len(raw) // 2}h", raw[: (len(raw) // 2) * 2])
            if samples:
                step = max(1, len(samples) // bins)
                peaks = []
                for i in range(0, len(samples), step):
                    chunk = samples[i : i + step]
                    if not chunk:
                        continue
                    peak = max(abs(s) for s in chunk) / 32768.0
                    peaks.append(round(max(0.05, min(1.0, peak)), 4))
                if peaks:
                    return peaks[:bins]
    except Exception:
        pass
    return [0.25] * 20


class DirectMixin:
    """Direct v2 inbox, threads, seen receipts, and text/photo/video/voice sending."""

    def direct_threads(self, amount: int = 20, thread_message_limit: int = 10) -> list[DirectThread]:
        """GET /api/v1/direct_v2/inbox/ with pagination up to `amount` threads."""
        threads: list[DirectThread] = []
        cursor: Optional[str] = None
        remaining = max(1, int(amount))

        while len(threads) < remaining:
            params: dict[str, Any] = {
                "visual_message_return_type": "unseen",
                "thread_message_limit": str(max(1, int(thread_message_limit))),
                "persistentBadging": "true",
                "limit": str(min(20, remaining - len(threads))),
                "is_prefetching": "false",
            }
            if cursor:
                params["cursor"] = cursor
                params["direction"] = "older"
            data = self.private_request("direct_v2/inbox/", params=params)
            inbox = data.get("inbox") if isinstance(data, dict) else None
            if not isinstance(inbox, dict):
                break
            batch = inbox.get("threads") or []
            if not batch:
                break
            for raw_thread in batch:
                threads.append(extract_direct_thread(raw_thread))
                if len(threads) >= remaining:
                    break
            if not inbox.get("has_older") or not inbox.get("oldest_cursor"):
                break
            cursor = str(inbox["oldest_cursor"])
        return threads

    def direct_requests(self, amount: int = 10) -> list[DirectThread]:
        """GET /api/v1/direct_v2/pending_inbox/."""
        params = {
            "visual_message_return_type": "unseen",
            "persistentBadging": "true",
            "limit": str(max(1, int(amount))),
        }
        data = self.private_request("direct_v2/pending_inbox/", params=params)
        inbox = data.get("inbox") if isinstance(data, dict) else {}
        return [extract_direct_thread(t) for t in (inbox.get("threads") or [])[:amount]]

    def direct_thread(self, thread_id: int | str, amount: int = 10) -> DirectThread:
        """GET /api/v1/direct_v2/threads/{thread_id}/."""
        params = {
            "visual_message_return_type": "unseen",
            "limit": str(max(1, int(amount))),
            "direction": "older",
        }
        data = self.private_request(f"direct_v2/threads/{thread_id}/", params=params)
        raw_thread = data.get("thread") if isinstance(data, dict) else None
        if not isinstance(raw_thread, dict):
            raise ClientError(f"Direct thread {thread_id} not returned", response=self.last_response)
        return extract_direct_thread(raw_thread)

    def direct_answer(self, thread_id: int | str, text: str) -> DirectMessage:
        """POST /api/v1/direct_v2/threads/broadcast/text/."""
        ctx = new_client_context()
        data = self.private_request(
            "direct_v2/threads/broadcast/text/",
            data={
                "thread_ids": f"[{thread_id}]",
                "action": "send_item",
                "text": str(text),
                "client_context": ctx,
                "mutation_token": ctx,
                "offline_threading_id": ctx,
                "device_id": self.android_device_id,
                "_uuid": self.uuid,
                "is_shh_mode": "0",
                "send_attribution": "direct_thread",
            },
            with_signature=False,
        )
        payload = data.get("payload") if isinstance(data, dict) else {}
        item_id = str((payload or {}).get("item_id") or ctx)
        return extract_direct_message(
            {
                "item_id": item_id,
                "user_id": self.user_id,
                "item_type": "text",
                "text": str(text),
                "is_sent_by_viewer": True,
                "timestamp": int(time.time() * 1_000_000),
                "client_context": ctx,
            },
            thread_id=str(thread_id),
        )

    def direct_message_seen(self, thread_id: int | str, item_id: int | str) -> dict[str, Any]:
        """POST /api/v1/direct_v2/threads/{thread_id}/items/{item_id}/seen/."""
        return self.private_request(
            f"direct_v2/threads/{thread_id}/items/{item_id}/seen/",
            data={
                "action": "mark_seen",
                "thread_id": str(thread_id),
                "item_id": str(item_id),
                "use_unified_inbox": "true",
                "_uuid": self.uuid,
            },
            with_signature=False,
        )

    # ------------------------------------------------------------------ Rupload media helpers (spec/80-media.md)
    def _rupload_photo(self, path: Path) -> str:
        raw = path.read_bytes()
        upload_id = str(int(time.time() * 1000))
        name = f"{upload_id}_0_{int(hashlib.md5(raw).hexdigest()[:8], 16)}"
        rupload_params = {
            "retry_context": json.dumps({"num_step_auto_retry": 0, "num_reupload": 0, "num_step_manual_retry": 0}),
            "media_type": "1",
            "xsharing_user_ids": "[]",
            "upload_id": upload_id,
            "image_compression": json.dumps({"lib_name": "moz", "lib_version": "3.1.m", "quality": "80"}),
        }
        headers = {
            "X-Instagram-Rupload-Params": json.dumps(rupload_params, separators=(",", ":")),
            "X-Entity-Type": "image/jpeg",
            "X-Entity-Name": name,
            "X-Entity-Length": str(len(raw)),
            "Offset": "0",
            "Content-Type": "application/octet-stream",
        }
        self.private_request(
            f"/rupload_igphoto/{name}",
            raw_bytes=raw,
            extra_headers=headers,
            with_signature=False,
            api_prefix="",
        )
        return upload_id

    def _rupload_video(
        self,
        path: Path,
        *,
        media_type: str = "2",
        is_direct_voice: bool = False,
        duration_ms: Optional[int] = None,
    ) -> tuple[str, int]:
        raw = path.read_bytes()
        upload_id = str(int(time.time() * 1000))
        dur = duration_ms if duration_ms is not None else _probe_media_duration_ms(path)
        name = f"{upload_id}_0_{int(hashlib.md5(raw).hexdigest()[:8], 16)}"
        rupload_params: dict[str, Any] = {
            "retry_context": json.dumps({"num_step_auto_retry": 0, "num_reupload": 0, "num_step_manual_retry": 0}),
            "media_type": media_type,
            "xsharing_user_ids": "[]",
            "upload_id": upload_id,
            "upload_media_duration_ms": str(dur),
        }
        if is_direct_voice:
            rupload_params["is_direct_voice"] = "1"
            entity_type = "audio/mp4"
        else:
            rupload_params["upload_media_width"] = "720"
            rupload_params["upload_media_height"] = "1280"
            entity_type = "video/mp4"

        headers = {
            "X-Instagram-Rupload-Params": json.dumps(rupload_params, separators=(",", ":")),
            "X-Entity-Type": entity_type,
            "X-Entity-Name": name,
            "X-Entity-Length": str(len(raw)),
            "Offset": "0",
            "Content-Type": "application/octet-stream",
        }
        # Probe offset (GET) then upload binary payload (POST) per spec/80-media.md
        try:
            self.private_request(
                f"/rupload_igvideo/{name}",
                extra_headers={"X-Instagram-Rupload-Params": headers["X-Instagram-Rupload-Params"]},
                api_prefix="",
            )
        except Exception:
            pass
        self.private_request(
            f"/rupload_igvideo/{name}",
            raw_bytes=raw,
            extra_headers=headers,
            with_signature=False,
            api_prefix="",
        )
        return upload_id, dur

    def direct_send_photo(
        self,
        path: str | Path,
        user_ids: Optional[list[int | str]] = None,
        thread_ids: Optional[list[int | str]] = None,
    ) -> dict[str, Any]:
        """Upload photo via rupload_igphoto and broadcast via direct_v2/threads/broadcast/configure_photo/."""
        p = Path(path)
        upload_id = self._rupload_photo(p)
        ctx = new_client_context()
        form: dict[str, Any] = {
            "action": "send_item",
            "allow_full_aspect_ratio": "1",
            "upload_id": upload_id,
            "client_context": ctx,
            "mutation_token": ctx,
            "offline_threading_id": ctx,
            "_uuid": self.uuid,
            "device_id": self.android_device_id,
        }
        if thread_ids:
            form["thread_ids"] = json.dumps([str(t) for t in thread_ids])
        elif user_ids:
            form["recipient_users"] = json.dumps([[int(u) for u in user_ids]])
        return self.private_request("direct_v2/threads/broadcast/configure_photo/", data=form, with_signature=False)

    def direct_send_video(
        self,
        path: str | Path,
        user_ids: Optional[list[int | str]] = None,
        thread_ids: Optional[list[int | str]] = None,
    ) -> dict[str, Any]:
        """Upload video via rupload_igvideo and broadcast via direct_v2/threads/broadcast/configure_video/."""
        p = Path(path)
        upload_id, _ = self._rupload_video(p, media_type="2", is_direct_voice=False)
        ctx = new_client_context()
        form: dict[str, Any] = {
            "action": "send_item",
            "video_result": "",
            "upload_id": upload_id,
            "sampled": "true",
            "client_context": ctx,
            "mutation_token": ctx,
            "offline_threading_id": ctx,
            "_uuid": self.uuid,
            "device_id": self.android_device_id,
        }
        if thread_ids:
            form["thread_ids"] = json.dumps([str(t) for t in thread_ids])
        elif user_ids:
            form["recipient_users"] = json.dumps([[int(u) for u in user_ids]])
        return self.private_request("direct_v2/threads/broadcast/configure_video/", data=form, with_signature=False)

    def direct_send_voice(
        self,
        path: str | Path,
        user_ids: Optional[list[int | str]] = None,
        thread_ids: Optional[list[int | str]] = None,
    ) -> dict[str, Any]:
        """Upload M4A voice note (media_type=11, is_direct_voice=1) and broadcast via share_voice/."""
        p = Path(path)
        upload_id, _ = self._rupload_video(p, media_type="11", is_direct_voice=True)
        waveform = _compute_voice_waveform(p)
        ctx = new_client_context()
        form: dict[str, Any] = {
            "action": "send_item",
            "upload_id": upload_id,
            "waveform": json.dumps(waveform, separators=(",", ":")),
            "waveform_sampling_frequency_hz": "10",
            "client_context": ctx,
            "mutation_token": ctx,
            "offline_threading_id": ctx,
            "_uuid": self.uuid,
            "device_id": self.android_device_id,
        }
        if thread_ids:
            form["thread_ids"] = json.dumps([str(t) for t in thread_ids])
        elif user_ids:
            form["recipient_users"] = json.dumps([[int(u) for u in user_ids]])
        return self.private_request("direct_v2/threads/broadcast/share_voice/", data=form, with_signature=False)
