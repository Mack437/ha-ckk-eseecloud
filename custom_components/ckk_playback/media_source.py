"""Media browser: CKK Recordings -> Camera N -> date -> segment -> MP4.

Identifiers:
  ""                          root (channels)
  "ch/<n>"                    dates, today back DAYS_BACK
  "ch/<n>/<YYYY-MM-DD>"       segments from the add-on playback API
  "play/<n>/<begin>/<end>"    playable clip
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import DOMAIN

DAYS_BACK = 90


async def async_get_media_source(hass: HomeAssistant) -> MediaSource:
    return CkkMediaSource(hass)


class CkkMediaSource(MediaSource):
    name = "CKK Recordings"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    def _base(self) -> str:
        entries = self.hass.data.get(DOMAIN, {})
        if not entries:
            raise Unresolvable("CKK Playback integration is not set up")
        cfg = next(iter(entries.values()))
        return f"http://{cfg['host']}:{cfg['port']}"

    async def _get_json(self, path: str):
        session = async_get_clientsession(self.hass)
        async with session.get(self._base() + path, timeout=15) as resp:
            if resp.status != 200:
                raise BrowseError(f"Playback API {path} -> {resp.status}")
            return await resp.json()

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        parts = item.identifier.split("/")
        if len(parts) != 4 or parts[0] != "play":
            raise Unresolvable(f"Unknown identifier: {item.identifier}")
        _, ch, begin, end = parts
        url = f"{self._base()}/api/play.mp4?ch={ch}&begin={begin}&end={end}"
        return PlayMedia(url, "video/mp4")

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        ident = item.identifier or ""
        parts = [p for p in ident.split("/") if p]
        if not parts:
            channels = await self._get_json("/api/channels")
            return self._dir(ident, "CKK Recordings", [
                self._dir(f"ch/{c['channel']}", c["name"], None)
                for c in channels])
        if len(parts) == 2 and parts[0] == "ch":
            today = date.today()
            children = []
            for i in range(DAYS_BACK + 1):
                day = today - timedelta(days=i)
                label = day.strftime("%a %Y-%m-%d")
                if i == 0:
                    label += " (today)"
                children.append(self._dir(f"ch/{parts[1]}/{day}", label, None))
            return self._dir(ident, f"Camera {parts[1]}", children)
        if len(parts) == 3 and parts[0] == "ch":
            ch, day = parts[1], parts[2]
            data = await self._get_json(
                f"/api/recordings?ch={ch}&date={day}")
            children = []
            for seg in data.get("segments", []):
                begin = datetime.fromtimestamp(seg["begin"])
                end = datetime.fromtimestamp(seg["end"])
                title = (f"{begin:%H:%M:%S}–{end:%H:%M:%S} "
                         f"({seg.get('type', 'record')})")
                children.append(BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"play/{ch}/{seg['begin']}/{seg['end']}",
                    media_class=MediaClass.VIDEO,
                    media_content_type="video/mp4",
                    title=title,
                    can_play=True,
                    can_expand=False,
                ))
            if not children:
                raise BrowseError("No recordings returned for that day")
            return self._dir(ident, f"Camera {ch} · {day}", children)
        raise BrowseError(f"Unknown identifier: {ident}")

    def _dir(self, identifier, title, children):
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=identifier,
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=title,
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.DIRECTORY,
        )
