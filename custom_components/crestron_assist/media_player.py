"""Media player for the panel: the page on the panel plays and reports its state.

The panel registers over the dashboard's websocket, so no extra login or port is needed.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import secrets
from typing import Any

from aiohttp import ClientError, ClientTimeout, web
import voluptuous as vol
import yarl

from homeassistant.components import media_source, websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.media_player import (
    ATTR_MEDIA_ANNOUNCE,
    ATTR_MEDIA_EXTRA,
    BrowseMedia,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import is_hass_url
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)
DATA_PLAYER = "crestron_assist_player"
STREAM_URL = "/api/crestron_assist/stream/{token}"
MAX_STREAMS = 10
CAMERA_PREFIX = "media-source://camera/"
VIDEO_TYPES = ("video", "movie", "tvshow", "episode", "channel", "camera")
MEDIA_TYPES = {"audio": MediaType.MUSIC, "video": MediaType.VIDEO, "image": MediaType.IMAGE}
STATES = {
    "idle": MediaPlayerState.IDLE,
    "playing": MediaPlayerState.PLAYING,
    "paused": MediaPlayerState.PAUSED,
    "buffering": MediaPlayerState.BUFFERING,
}


async def async_setup_platform(hass: HomeAssistant, config, async_add_entities, discovery_info=None) -> None:
    """Create the media player."""
    if discovery_info is None:
        return
    player = PanelPlayer(discovery_info["name"], discovery_info["host"])
    hass.data[DATA_PLAYER] = player
    hass.http.register_view(StreamView(player.streams))
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_state)
    async_add_entities([player])


class PanelPlayer(MediaPlayerEntity):
    """The speaker and screen of the panel."""

    _attr_should_poll = False
    _attr_device_class = MediaPlayerDeviceClass.TV
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
        | MediaPlayerEntityFeature.BROWSE_MEDIA
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.SEEK
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.VOLUME_MUTE
    )

    def __init__(self, name: str, host: str) -> None:
        self._attr_name = name
        self._attr_unique_id = f"{host}_player"
        self._attr_available = False
        self._attr_state = MediaPlayerState.IDLE
        self._send: Callable[[dict], None] | None = None
        self.owner: object | None = None
        self.streams: dict[str, str] = {}

    # ---- Connection with the panel ----
    @callback
    def attach(self, owner: object, send: Callable[[dict], None]) -> Callable[[], None]:
        """Attach the panel; the latest registration counts."""
        self._send, self.owner = send, owner
        self._attr_available = True
        self.async_write_ha_state()

        @callback
        def detach() -> None:
            if self._send is not send:
                return
            self._send = self.owner = None
            self._attr_available = False
            self._attr_state = MediaPlayerState.IDLE
            self.async_write_ha_state()

        return detach

    @callback
    def update_from_panel(self, msg: dict) -> None:
        """Process the state the panel reports."""
        if error := msg.get("error"):
            _LOGGER.warning("The panel cannot play this: %s", error)
        state = STATES[msg["state"]]
        if state == MediaPlayerState.IDLE:
            self._clear_media()
        # An announcement without music also counts as playing, so automations can wait for it.
        self._attr_state = MediaPlayerState.PLAYING if msg["announcing"] else state
        self._attr_volume_level = msg["volume"]
        self._attr_is_volume_muted = msg["muted"]
        position = None if state == MediaPlayerState.IDLE else msg.get("position")
        self._attr_media_position = position
        self._attr_media_position_updated_at = None if position is None else dt_util.utcnow()
        self._attr_media_duration = msg.get("duration")
        self.async_write_ha_state()

    @callback
    def _command(self, cmd: str, **data: Any) -> None:
        if self._send is None:
            raise HomeAssistantError("The panel is not connected")
        self._send({"cmd": cmd, **data})

    def _clear_media(self) -> None:
        self._attr_media_content_id = None
        self._attr_media_content_type = None
        self._attr_media_title = None
        self._attr_media_artist = None
        self._attr_media_image_url = None

    # ---- Playback ----
    async def _resolve(self, media_type: str, media_id: str) -> dict[str, Any]:
        """Find the address and decide whether it has a picture."""
        mime, fallback = str(media_type).lower(), None
        if media_source.is_media_source_id(media_id):
            camera = media_id.removeprefix(CAMERA_PREFIX)
            if camera != media_id and (state := self.hass.states.get(camera)):
                # Fallback if the panel cannot play the normal stream.
                fallback = state.attributes.get("entity_picture", "").replace(
                    "/api/camera_proxy/", "/api/camera_proxy_stream/"
                ) or None
            try:
                item = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            except media_source.Unresolvable:
                if not fallback:
                    raise
                return {"url": fallback, "kind": "image", "fallback": None}
            media_id, mime = item.url, item.mime_type
        if mime.startswith(("image", "multipart")):
            kind = "image"
        elif fallback or mime.startswith(VIDEO_TYPES):
            kind = "video"
        else:
            kind = "audio"
        return {"url": await self._panel_url(media_id), "kind": kind, "fallback": fallback}

    async def _panel_url(self, media_id: str) -> str:
        """Turn a media address into one the panel can open."""
        url = async_process_play_media_url(self.hass, media_id, allow_relative_url=True)
        parsed = yarl.URL(url)
        if not parsed.is_absolute():
            return url
        if parsed.scheme not in ("http", "https"):
            raise HomeAssistantError(f"Unknown kind of address: {parsed.scheme}")
        if is_hass_url(self.hass, url):
            # Same server as the dashboard, but possibly under another name.
            return str(parsed.relative())
        if parsed.path.lower().endswith((".m3u", ".pls")):
            url = await self._first_stream(url)
        if url.startswith("https:"):
            return url
        # An https page may not load http audio, so that goes through Home Assistant.
        token = secrets.token_urlsafe(32)
        self.streams[token] = url
        while len(self.streams) > MAX_STREAMS:
            del self.streams[next(iter(self.streams))]
        return STREAM_URL.format(token=token)

    async def _first_stream(self, url: str) -> str:
        """Get the first address from a radio station's playlist."""
        try:
            async with async_get_clientsession(self.hass).get(url, timeout=ClientTimeout(total=10)) as resp:
                resp.raise_for_status()
                text = (await resp.content.read(65536)).decode(errors="replace")
        except (ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Playlist not reachable: {err}") from err
        for line in text.splitlines():
            line = line.strip()
            if line.lower().startswith("file") and "=" in line:
                line = line.split("=", 1)[1].strip()
            if line.startswith(("http://", "https://")):
                return line
        raise HomeAssistantError("No station found in the playlist")

    async def async_play_media(self, media_type: MediaType | str, media_id: str, **kwargs: Any) -> None:
        """Play media, or an announcement over the music."""
        extra = kwargs.get(ATTR_MEDIA_EXTRA) or {}
        media = await self._resolve(media_type, media_id)
        if kwargs.get(ATTR_MEDIA_ANNOUNCE):
            volume = extra.get("volume")
            self._command("announce", url=media["url"], volume=None if volume is None else float(volume))
            return
        self._command("play", **media)
        meta = extra.get("metadata") or extra
        images = meta.get("images") or [{}]
        self._attr_media_content_id = media_id
        self._attr_media_content_type = MEDIA_TYPES[media["kind"]]
        self._attr_media_title = meta.get("title")
        self._attr_media_artist = meta.get("artist")
        self._attr_media_image_url = meta.get("thumbnail") or meta.get("thumb") or images[0].get("url")
        self._attr_state = MediaPlayerState.BUFFERING
        self.async_write_ha_state()

    async def async_browse_media(
        self, media_content_type: MediaType | str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        """Show the media sources of Home Assistant."""
        return await media_source.async_browse_media(self.hass, media_content_id)

    async def async_media_play(self) -> None:
        self._command("resume")

    async def async_media_pause(self) -> None:
        self._command("pause")

    async def async_media_stop(self) -> None:
        self._command("stop")

    async def async_media_seek(self, position: float) -> None:
        self._command("seek", position=position)

    async def async_set_volume_level(self, volume: float) -> None:
        self._command("volume", volume=volume)

    async def async_mute_volume(self, mute: bool) -> None:
        self._command("mute", muted=mute)


@websocket_api.websocket_command({vol.Required("type"): "crestron_assist/player/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """The panel registers and receives commands from now on."""

    @callback
    def send(data: dict) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], data))

    connection.subscriptions[msg["id"]] = hass.data[DATA_PLAYER].attach(connection, send)
    connection.send_result(msg["id"])
    send({"cmd": "hello"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "crestron_assist/player/state",
        vol.Required("state"): vol.In(STATES),
        vol.Required("announcing"): bool,
        vol.Required("volume"): vol.All(vol.Coerce(float), vol.Range(min=0, max=1)),
        vol.Required("muted"): bool,
        vol.Optional("position"): vol.Any(None, vol.Coerce(float)),
        vol.Optional("duration"): vol.Any(None, vol.Coerce(float)),
        vol.Optional("error"): vol.Any(None, str),
    }
)
@callback
def ws_state(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """The panel reports its state."""
    player = hass.data[DATA_PLAYER]
    if player.owner is not connection:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Not registered")
        return
    player.update_from_panel(msg)
    connection.send_result(msg["id"])


class StreamView(HomeAssistantView):
    """Passes http audio on over the secure connection.

    An audio element cannot send a login. So the address itself is secret, and it only exists for media that
    someone started in Home Assistant.
    """

    url = STREAM_URL
    name = "api:crestron_assist:stream"
    requires_auth = False

    def __init__(self, streams: dict[str, str]) -> None:
        self._streams = streams

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        if (source := self._streams.get(token)) is None:
            return web.Response(status=404)
        headers = {"Range": request.headers["Range"]} if "Range" in request.headers else {}
        session = async_get_clientsession(request.app["hass"])
        timeout = ClientTimeout(total=None, sock_connect=10, sock_read=30)
        try:
            upstream = await session.get(source, headers=headers, timeout=timeout)
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning("Audio source not reachable: %s", err)
            return web.Response(status=502)
        try:
            keep = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
            if "Content-Encoding" in upstream.headers:
                keep = ("Content-Type",)
            response = web.StreamResponse(
                status=upstream.status, headers={k: upstream.headers[k] for k in keep if k in upstream.headers}
            )
            response.headers["Cache-Control"] = "no-store"
            await response.prepare(request)
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
            return response
        finally:
            upstream.close()
