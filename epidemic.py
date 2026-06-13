"""
Epidemic Sound audio source.

This module isolates *where the audio comes from* behind a small interface
(`AudioSource`) so the rest of the bot never cares whether a track came from
the official Epidemic Sound Partner API or a local fallback.

Two implementations are provided:

  * EpidemicClient   - the real, documented Partner API. Requires an API key
                       that Epidemic issues to partners. Endpoints used:
                         POST /v0/uploads/images               -> imageId
                         GET  /v0/tracks/matching-image/{id}   -> Soundmatch tracks
                         GET  /v0/sound-effects/search         -> SFX
                         GET  /v0/tracks/{id}/download          -> CDN url
                         GET  /v0/sound-effects/{id}/download   -> CDN url
                       Docs: https://developers.epidemicsound.com/docs/search-by-video/

  * StubAudioSource  - no credentials needed. Synthesizes a short royalty-free
                       audio bed with ffmpeg so you can run and test the whole
                       bot + ffmpeg pipeline end-to-end before you have API
                       access. Obviously NOT for production / publishing.

`get_audio_source()` picks the real client if EPIDEMIC_API_KEY is set,
otherwise the stub.
"""

from __future__ import annotations

import abc
import dataclasses
import os
import subprocess
import tempfile
from typing import List, Optional

import requests


API_BASE = "https://partner-content-api.epidemicsound.com"


@dataclasses.dataclass
class Track:
    """A single music track or sound effect suggestion."""
    id: str
    title: str
    artists: List[str]
    bpm: Optional[int] = None
    length: Optional[int] = None      # seconds
    kind: str = "music"               # "music" | "sfx"

    @property
    def label(self) -> str:
        who = ", ".join(self.artists) if self.artists else ""
        extra = []
        if self.bpm:
            extra.append(f"{self.bpm} BPM")
        if self.length:
            extra.append(f"{self.length}s")
        suffix = f" ({' · '.join(extra)})" if extra else ""
        return f"{self.title}{' – ' + who if who else ''}{suffix}"


class AudioSourceError(RuntimeError):
    pass


class AudioSource(abc.ABC):
    """Anything that can turn a video frame into track suggestions + audio files."""

    requires_credentials: bool = False

    @abc.abstractmethod
    def match_by_frame(self, frame_jpeg_path: str, user_id: str, limit: int = 5) -> List[Track]:
        """Given a JPEG frame, return suggested music tracks (Soundmatch)."""

    @abc.abstractmethod
    def search_sfx(self, query: str, user_id: str, limit: int = 5) -> List[Track]:
        """Return sound-effect suggestions matching a text query."""

    @abc.abstractmethod
    def download(self, track: Track, dest_path: str, user_id: str) -> str:
        """Download the audio for a track to dest_path. Returns dest_path."""

    # Optional: privacy cleanup. Partner API requires you let users delete frames.
    def delete_user_frames(self, user_id: str) -> None:  # pragma: no cover - optional
        pass


# --------------------------------------------------------------------------- #
# Real Partner API client
# --------------------------------------------------------------------------- #
class EpidemicClient(AudioSource):
    requires_credentials = True

    def __init__(self, api_key: str, base_url: str = API_BASE, timeout: int = 30):
        if not api_key:
            raise AudioSourceError("EPIDEMIC_API_KEY is required for EpidemicClient")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _headers(self, user_id: str) -> dict:
        # Use a stable, anonymised id per Epidemic's GDPR note - never a name/email.
        return {
            "Authorization": f"Bearer {self.api_key}",
            "x-partner-user-id": user_id,
            "Accept": "application/json",
        }

    # ---- Search by video (Soundmatch) ------------------------------------- #
    def _upload_image(self, frame_jpeg_path: str, user_id: str) -> str:
        url = f"{self.base_url}/v0/uploads/images"
        with open(frame_jpeg_path, "rb") as fh:
            files = {"file": (os.path.basename(frame_jpeg_path), fh, "image/jpeg")}
            resp = requests.post(url, headers=self._headers(user_id), files=files,
                                 timeout=self.timeout)
        _raise_for_status(resp, "upload image")
        data = resp.json()
        image_id = data.get("imageId") or data.get("id") or (data.get("image") or {}).get("id")
        if not image_id:
            raise AudioSourceError(f"No imageId in upload response: {data}")
        return image_id

    def match_by_frame(self, frame_jpeg_path: str, user_id: str, limit: int = 5) -> List[Track]:
        image_id = self._upload_image(frame_jpeg_path, user_id)
        url = f"{self.base_url}/v0/tracks/matching-image/{image_id}"
        resp = requests.get(url, headers=self._headers(user_id),
                            params={"limit": limit}, timeout=self.timeout)
        _raise_for_status(resp, "matching-image")
        return _parse_tracks(resp.json(), kind="music")[:limit]

    # ---- Sound effects ---------------------------------------------------- #
    def search_sfx(self, query: str, user_id: str, limit: int = 5) -> List[Track]:
        url = f"{self.base_url}/v0/sound-effects/search"
        resp = requests.get(url, headers=self._headers(user_id),
                            params={"term": query, "limit": limit}, timeout=self.timeout)
        _raise_for_status(resp, "sfx search")
        return _parse_tracks(resp.json(), kind="sfx")[:limit]

    # ---- Download --------------------------------------------------------- #
    def download(self, track: Track, dest_path: str, user_id: str) -> str:
        if track.kind == "sfx":
            url = f"{self.base_url}/v0/sound-effects/{track.id}/download"
        else:
            url = f"{self.base_url}/v0/tracks/{track.id}/download"
        resp = requests.get(url, headers=self._headers(user_id),
                            params={"format": "mp3", "quality": "normal"},
                            timeout=self.timeout)
        _raise_for_status(resp, "download")
        cdn_url = resp.json().get("url")
        if not cdn_url:
            raise AudioSourceError(f"No download url in response: {resp.text[:200]}")
        media = requests.get(cdn_url, timeout=120)
        media.raise_for_status()
        with open(dest_path, "wb") as fh:
            fh.write(media.content)
        return dest_path

    def delete_user_frames(self, user_id: str) -> None:
        # DELETE /v0/uploads/images deletes all images for the given x-partner-user-id.
        url = f"{self.base_url}/v0/uploads/images"
        requests.delete(url, headers=self._headers(user_id), timeout=self.timeout)


# --------------------------------------------------------------------------- #
# Stub source - lets you run the whole pipeline with no credentials
# --------------------------------------------------------------------------- #
class StubAudioSource(AudioSource):
    """Synthesizes audio locally with ffmpeg. For development/testing only."""

    _PRESETS = {
        "stub-calm":   "sine=frequency=220:sample_rate=44100",
        "stub-bright": "sine=frequency=330:sample_rate=44100",
        "stub-tense":  "sine=frequency=110:sample_rate=44100",
    }

    def match_by_frame(self, frame_jpeg_path: str, user_id: str, limit: int = 5) -> List[Track]:
        names = [("stub-calm", "Calm Bed (stub)"),
                 ("stub-bright", "Bright Pop (stub)"),
                 ("stub-tense", "Tense Cinematic (stub)")]
        return [Track(id=i, title=t, artists=["Local Synth"], bpm=120, length=30,
                      kind="music") for i, t in names][:limit]

    def search_sfx(self, query: str, user_id: str, limit: int = 5) -> List[Track]:
        return [Track(id="stub-calm", title=f"Whoosh ({query}) (stub)",
                      artists=["Local Synth"], length=2, kind="sfx")]

    def download(self, track: Track, dest_path: str, user_id: str) -> str:
        spec = self._PRESETS.get(track.id, self._PRESETS["stub-calm"])
        dur = 3 if track.kind == "sfx" else 30
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", f"{spec}:duration={dur}",
             "-af", "afade=t=in:st=0:d=1,afade=t=out:st=%d:d=1" % max(dur - 1, 0),
             "-c:a", "libmp3lame", "-q:a", "5", dest_path],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return dest_path


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _raise_for_status(resp: "requests.Response", what: str) -> None:
    if resp.status_code >= 400:
        raise AudioSourceError(f"Epidemic API {what} failed "
                               f"[{resp.status_code}]: {resp.text[:300]}")


def _parse_tracks(payload: dict, kind: str) -> List[Track]:
    items = (payload.get("tracks") or payload.get("soundEffects")
             or payload.get("items") or payload.get("results") or [])
    out: List[Track] = []
    for it in items:
        artists = it.get("mainArtists") or it.get("artists") or []
        if artists and isinstance(artists[0], dict):
            artists = [a.get("name", "") for a in artists]
        out.append(Track(
            id=str(it.get("id")),
            title=it.get("title") or it.get("name") or "Untitled",
            artists=artists,
            bpm=it.get("bpm"),
            length=it.get("length"),
            kind=kind,
        ))
    return out


def get_audio_source() -> AudioSource:
    key = os.environ.get("EPIDEMIC_API_KEY", "").strip()
    if key:
        return EpidemicClient(key)
    return StubAudioSource()
