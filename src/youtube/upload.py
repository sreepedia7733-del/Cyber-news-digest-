"""YouTube Data API v3: private upload + scheduled publishAt, thumbnail and captions."""
from datetime import datetime, timedelta, timezone

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from ..utils import IST, env, log

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.force-ssl"]


def _service():
    creds = Credentials(None, refresh_token=env("YT_REFRESH_TOKEN"), token_uri="https://oauth2.googleapis.com/token",
                        client_id=env("YT_CLIENT_ID"), client_secret=env("YT_CLIENT_SECRET"), scopes=SCOPES)
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def verify_credentials() -> None:
    """Fail fast, before any gathering/LLM/render work, if the YouTube refresh token no longer works."""
    from google.auth.exceptions import RefreshError
    try:
        _service()
    except RefreshError as ex:
        raise RuntimeError(
            "YouTube authorisation failed (%s). The refresh token was rejected: set the Google Cloud OAuth consent "
            "screen to 'In production' (in 'Testing' tokens expire after 7 days), run src/youtube/auth_local.py again "
            "and update the YT_REFRESH_TOKEN secret." % str(ex)[:150]) from ex


def next_publish_time(hhmm: str, min_lead_minutes: int = 20) -> datetime:
    """Next occurrence of HH:MM IST that is at least `min_lead_minutes` in the future (returned in UTC)."""
    h, m = map(int, hhmm.split(":"))
    now = datetime.now(IST)
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if t < now + timedelta(minutes=min_lead_minutes):
        t += timedelta(days=1)
    return t.astimezone(timezone.utc)


def _clean(s: str) -> str:
    return s.replace("<", "").replace(">", "")


def upload(mp4: str, thumb: str, srt: str, title: str, description: str, tags: list[str], lang: str,
           category_id: str, publish_at: datetime | None) -> str:
    yt = _service()
    status = {"privacyStatus": "private", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}
    if publish_at:
        status["publishAt"] = publish_at.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    # YouTube limits: title 100 chars, tags ~500 chars total, description 5000 bytes
    tags_out, used = [], 0
    for t in tags:
        if used + len(t) + 1 > 480:
            break
        tags_out.append(_clean(t))
        used += len(t) + 1
    body = {"snippet": {"title": _clean(title)[:100], "description": _clean(description)[:4900], "tags": tags_out,
                        "categoryId": category_id, "defaultLanguage": lang, "defaultAudioLanguage": lang},
            "status": status}
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(mp4, chunksize=8 * 1024 * 1024, resumable=True))
    resp = None
    while resp is None:
        prog, resp = req.next_chunk()
        if prog:
            log.info("upload %d%%", int(prog.progress() * 100))
    vid = resp["id"]
    log.info("Uploaded video id=%s (publishAt=%s)", vid, status.get("publishAt", "none - stays private"))
    try:
        yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(thumb)).execute()
    except Exception as ex:
        log.warning("Thumbnail failed (channel may need phone verification): %s", ex)
    try:
        yt.captions().insert(part="snippet", body={"snippet": {"videoId": vid, "language": lang,
                                                              "name": "English" if lang == "en" else "தமிழ்",
                                                              "isDraft": False}},
                             media_body=MediaFileUpload(srt, mimetype="application/octet-stream")).execute()
    except Exception as ex:
        log.warning("Caption upload failed: %s", ex)
    return vid
