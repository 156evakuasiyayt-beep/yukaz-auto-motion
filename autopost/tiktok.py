"""Publish a video publicly with TikTok Content Posting API v2 and OAuth2 tokens.

Env:
  TIKTOK_ACCESS_TOKEN   OAuth2 user access token
  TIKTOK_CLIENT_KEY     TikTok App Client Key used to refresh the token
  TIKTOK_CLIENT_SECRET  TikTok App Client Secret
  TIKTOK_REFRESH_TOKEN  OAuth2 refresh token
  TIKTOK_MODE           "draft" = free mode: send to TikTok inbox drafts (Sandbox app OK)
  UPLOAD_POST_API_KEY   if set, posts through Upload-Post (audited TikTok partner) instead
  UPLOAD_POST_USER      Upload-Post profile name (default "yukaz")
  TIKTOK_PRIVACY        privacy level (default PUBLIC_TO_EVERYONE; must be in creator_info options)
  TIKTOK_BRAND_ORGANIC  "0" to turn off the "Promotional content" disclosure (default on)

The TikTok app must pass the Content Posting API audit before it can publish with
``PUBLIC_TO_EVERYONE``. This module never falls back to Inbox drafts or private posts.
"""
import logging
import os
import time
from pathlib import Path

import requests

log = logging.getLogger("autopost.tiktok")
TIKTOK_API = "https://open.tiktokapis.com/v2"


class TikTokError(RuntimeError):
    pass


def get_valid_access_token() -> str:
    client_key = os.environ.get("TIKTOK_CLIENT_KEY", "").strip()
    client_secret = os.environ.get("TIKTOK_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("TIKTOK_REFRESH_TOKEN", "").strip()

    if client_key and client_secret and refresh_token:
        response = requests.post(
            f"{TIKTOK_API}/oauth/token/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "client_key": client_key,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=30,
        )
        data = response.json() if response.content else {}
        if response.status_code == 200 and "access_token" in data:
            log.info("Refreshed TikTok access token successfully")
            if data.get("refresh_token") and data["refresh_token"] != refresh_token:
                log.warning(
                    "TikTok returned a new refresh token; update the TIKTOK_REFRESH_TOKEN secret "
                    "from the yuk.az/tiktok panel before the old one expires"
                )
            return data["access_token"]
        log.warning(
            "TikTok token refresh failed (%s: %s), trying TIKTOK_ACCESS_TOKEN",
            response.status_code,
            data,
        )

    token = os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip()
    if not token:
        raise TikTokError(
            "Neither a refresh-token configuration nor TIKTOK_ACCESS_TOKEN is configured"
        )
    return token


def _upload_chunks(upload_url: str, video: Path) -> None:
    size = video.stat().st_size
    with video.open("rb") as video_file:
        response = requests.put(
            upload_url,
            data=video_file,
            timeout=600,
            headers={
                "Content-Range": f"bytes 0-{size - 1}/{size}",
                "Content-Type": "video/mp4",
            },
        )
    if response.status_code not in (200, 201, 206):
        raise TikTokError(
            f"TikTok binary upload failed ({response.status_code}): {response.text[:500]}"
        )


def _creator_info(headers: dict) -> dict:
    """Query creator_info (required by TikTok before every Direct Post)."""
    response = requests.post(
        f"{TIKTOK_API}/post/publish/creator_info/query/",
        headers=headers,
        json={},
        timeout=30,
    )
    data = response.json() if response.content else {}
    error = data.get("error") or {}
    if response.status_code != 200 or error.get("code", "ok") != "ok":
        raise TikTokError(
            f"TikTok creator_info failed ({response.status_code}, {error.get('code')}): "
            f"{error.get('message') or data}"
        )
    return data.get("data") or {}


def _wait_for_publish(headers: dict, publish_id: str, timeout_s: int = 300) -> str:
    """Poll publish status until TikTok finishes processing the upload."""
    deadline = time.time() + timeout_s
    status = "UNKNOWN"
    while time.time() < deadline:
        response = requests.post(
            f"{TIKTOK_API}/post/publish/status/fetch/",
            headers=headers,
            json={"publish_id": publish_id},
            timeout=30,
        )
        data = response.json() if response.content else {}
        status = (data.get("data") or {}).get("status", "UNKNOWN")
        if status == "PUBLISH_COMPLETE":
            return status
        if status == "FAILED":
            reason = (data.get("data") or {}).get("fail_reason", "")
            raise TikTokError(f"TikTok publish failed: {reason or data}")
        time.sleep(5)
    log.warning("TikTok publish status still %s after %ss", status, timeout_s)
    return status


UPLOAD_POST_API = "https://api.upload-post.com/api"


def _upload_draft(video: Path) -> dict:
    """Free mode (TIKTOK_MODE=draft): send the video to the account's TikTok inbox.

    Works with an unaudited/Sandbox app. The creator opens the TikTok app notification
    and taps Post to publish it.
    """
    token = get_valid_access_token()
    size = video.stat().st_size
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=UTF-8",
    }
    response = requests.post(
        f"{TIKTOK_API}/post/publish/inbox/video/init/",
        headers=headers,
        json={"source_info": {
            "source": "FILE_UPLOAD",
            "video_size": size,
            "chunk_size": size,
            "total_chunk_count": 1,
        }},
        timeout=60,
    )
    data = response.json() if response.content else {}
    error = data.get("error") or {}
    if response.status_code != 200 or error.get("code", "ok") != "ok":
        raise TikTokError(
            f"TikTok draft upload init failed ({response.status_code}, {error.get('code')}): "
            f"{error.get('message') or data}"
        )
    _upload_chunks(data["data"]["upload_url"], video)
    return {
        "id": data["data"].get("publish_id"),
        "mode": "inbox_draft",
        "permalink": "https://www.tiktok.com/@yuk.az",
        "note": "TikTok tətbiqində bildirişi açıb Paylaş basın",
    }


def _publish_via_upload_post(video: Path, caption: str, cover_timestamp_ms: int) -> dict:
    """Publish through Upload-Post (an audited TikTok partner app).

    Env: UPLOAD_POST_API_KEY (required), UPLOAD_POST_USER (profile name, default "yukaz").
    """
    api_key = os.environ["UPLOAD_POST_API_KEY"].strip()
    user = os.environ.get("UPLOAD_POST_USER", "yukaz").strip() or "yukaz"
    privacy = os.environ.get("TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE").strip() or "PUBLIC_TO_EVERYONE"
    form = {
        "user": user,
        "platform[]": "tiktok",
        "tiktok_title": (caption or "")[:2200],
        "privacy_level": privacy,
        "brand_organic_toggle": "true" if os.environ.get("TIKTOK_BRAND_ORGANIC", "1") != "0" else "false",
        "cover_timestamp": str(cover_timestamp_ms),
        "post_mode": "DIRECT_POST",
    }
    with video.open("rb") as video_file:
        response = requests.post(
            f"{UPLOAD_POST_API}/upload",
            headers={"Authorization": f"Apikey {api_key}"},
            data=form,
            files={"video": (video.name, video_file, "video/mp4")},
            timeout=900,
        )
    data = response.json() if response.content else {}
    tiktok_result = (data.get("results") or {}).get("tiktok") or {}
    if response.status_code != 200 or not data.get("success") or tiktok_result.get("success") is False:
        raise TikTokError(
            f"Upload-Post TikTok publish failed ({response.status_code}): "
            f"{tiktok_result.get('error') or data.get('message') or data.get('error') or data}"
        )
    url = tiktok_result.get("url") or "https://www.tiktok.com/@yuk.az"
    return {
        "id": tiktok_result.get("publish_id") or tiktok_result.get("id") or data.get("request_id") or url,
        "mode": f"upload_post_direct_post ({privacy})",
        "permalink": url,
    }


def publish_tiktok(
    video: Path,
    caption: str,
    cover: Path | None = None,
    cover_timestamp_ms: int = 1000,
) -> dict:
    del cover  # TikTok API uses a video-frame timestamp for the cover.

    if os.environ.get("UPLOAD_POST_API_KEY", "").strip():
        return _publish_via_upload_post(video, caption, cover_timestamp_ms)

    if os.environ.get("TIKTOK_MODE", "").strip().lower() == "draft":
        return _upload_draft(video)

    token = get_valid_access_token()
    size = video.stat().st_size
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=UTF-8",
    }

    creator = _creator_info(headers)
    privacy = os.environ.get("TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE").strip() or "PUBLIC_TO_EVERYONE"
    options = creator.get("privacy_level_options") or []
    if options and privacy not in options:
        raise TikTokError(
            f"TikTok privacy level {privacy} is not allowed for this account (allowed: {options})"
        )
    max_duration = creator.get("max_video_post_duration_sec")
    log.info(
        "TikTok creator: @%s, privacy=%s, max duration=%ss",
        creator.get("creator_username"),
        privacy,
        max_duration,
    )

    payload = {
        "post_info": {
            "title": (caption or "")[:2200],
            "privacy_level": privacy,
            "disable_duet": bool(creator.get("duet_disabled")),
            "disable_comment": bool(creator.get("comment_disabled")),
            "disable_stitch": bool(creator.get("stitch_disabled")),
            # Yük.az videos promote our own business -> "Promotional content" label.
            "brand_organic_toggle": os.environ.get("TIKTOK_BRAND_ORGANIC", "1") != "0",
            "brand_content_toggle": False,
            "video_cover_timestamp_ms": cover_timestamp_ms,
        },
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": size,
            "chunk_size": size,
            "total_chunk_count": 1,
        },
    }

    response = requests.post(
        f"{TIKTOK_API}/post/publish/video/init/",
        headers=headers,
        json=payload,
        timeout=60,
    )
    data = response.json() if response.content else {}
    error = data.get("error") or {}
    error_code = error.get("code", "ok")

    if response.status_code != 200 or error_code != "ok":
        audit_hint = ""
        if error_code == "unaudited_client_can_only_post_to_private_accounts":
            audit_hint = (
                " TikTok app must pass the Content Posting API audit before public posting is allowed."
            )
        raise TikTokError(
            f"TikTok public direct post init failed ({response.status_code}, {error_code}): "
            f"{error.get('message') or data}.{audit_hint}"
        )

    upload_url = data["data"]["upload_url"]
    publish_id = data["data"].get("publish_id")
    _upload_chunks(upload_url, video)
    status = _wait_for_publish(headers, publish_id) if publish_id else "UNKNOWN"
    return {
        "id": publish_id,
        "status": status,
        "mode": f"direct_post ({privacy})",
        "permalink": "https://www.tiktok.com/@yuk.az",
    }
