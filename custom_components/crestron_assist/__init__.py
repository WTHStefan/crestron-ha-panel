"""Talk to Assist through the microphone and speaker of a Crestron panel.

A press on the trigger button makes Home Assistant call the panel (SIP). The panel answers by itself,
but only shortly after that press. Then the normal Assist pipeline runs and the call is ended.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import struct
import wave

from homeassistant.components import stt, tts
from homeassistant.components.assist_pipeline import (
    AudioSettings,
    PipelineEvent,
    PipelineEventType,
    async_pipeline_from_audio_stream,
)
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.helpers.discovery import async_load_platform
from homeassistant.helpers.event import async_track_state_change_event

from .sip import G722, RATE, CallFailed, SipCall

_LOGGER = logging.getLogger(__name__)
DOMAIN = "crestron_assist"
MAX_TURNS = 5
TURN_TIMEOUT = 60


def _tone(*parts: tuple[int, float]) -> bytes:
    """Make short tones: (frequency in Hz, duration in seconds); 0 Hz is silence."""
    out: list[int] = []
    for hz, seconds in parts:
        n = int(RATE * seconds)
        for i in range(n):
            fade = min(1.0, i / 160, (n - i) / 160)
            out.append(int(7000 * fade * math.sin(2 * math.pi * hz * i / RATE)))
    return struct.pack(f"<{len(out)}h", *out)


LISTENING = _tone((0, 0.2), (660, 0.09), (880, 0.12))
ERROR = _tone((440, 0.15), (0, 0.06), (330, 0.2), (0, 0.1))


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Read the configuration and listen for the trigger button."""
    conf = config.get(DOMAIN) or {}
    if not conf.get("host") or not conf.get("trigger"):
        _LOGGER.error("Set 'host' and 'trigger' under %s", DOMAIN)
        return False
    try:
        await hass.async_add_executor_job(G722)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("G.722 is not available in this Home Assistant")
        return False

    busy = asyncio.Lock()

    async def run() -> None:
        if busy.locked():
            return
        async with busy:
            try:
                await _conversation(hass, conf)
            except CallFailed as err:
                _LOGGER.warning("Call to the panel failed: %s", err)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Assist conversation with the panel failed")

    @callback
    def pressed(event: Event) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        # Recovering after a restart or 'unavailable' is not a press.
        if old is None or new is None or "unavailable" in (old.state, new.state):
            return
        if new.state == "unknown" or new.state == old.state:
            return
        hass.async_create_background_task(run(), DOMAIN)

    async_track_state_change_event(hass, conf["trigger"], pressed)
    # 'player' sets the name; 'player: false' leaves the media player out.
    name = conf.get("player", "Crestron speaker")
    if name:
        hass.async_create_task(
            async_load_platform(hass, "media_player", DOMAIN, {"name": str(name), "host": conf["host"]}, config)
        )
    return True


async def _conversation(hass: HomeAssistant, conf: dict) -> None:
    call = SipCall(conf["host"], int(conf.get("port", 5060)))
    conversation_id: str | None = None
    try:
        await call.connect()
        for _ in range(MAX_TURNS):
            await call.play(LISTENING)
            if call.ended.is_set():
                return
            async with asyncio.timeout(TURN_TIMEOUT):
                conversation_id, again = await _turn(hass, conf, call, conversation_id)
            if not again or call.ended.is_set():
                return
    finally:
        await call.close()


async def _turn(
    hass: HomeAssistant, conf: dict, call: SipCall, conversation_id: str | None
) -> tuple[str | None, bool]:
    """One question and answer. Returns whether Assist asks for a follow-up."""
    result: dict = {"id": conversation_id, "again": False, "error": None, "token": None}

    @callback
    def on_event(event: PipelineEvent) -> None:
        data = event.data or {}
        if event.type == PipelineEventType.STT_END:
            call.stop_listening()
        elif event.type == PipelineEventType.INTENT_END:
            output = data.get("intent_output") or {}
            result["id"] = output.get("conversation_id") or result["id"]
            result["again"] = bool(output.get("continue_conversation"))
        elif event.type == PipelineEventType.TTS_END:
            result["token"] = (data.get("tts_output") or {}).get("token")
        elif event.type == PipelineEventType.ERROR:
            result["error"] = f"{data.get('code')}: {data.get('message')}"

    async def microphone():
        while (chunk := await call.audio.get()) is not None:
            yield chunk

    call.start_listening()
    pipeline = hass.async_create_task(
        async_pipeline_from_audio_stream(
            hass,
            context=Context(),
            event_callback=on_event,
            stt_metadata=stt.SpeechMetadata(
                language="",  # the pipeline fills in the language
                format=stt.AudioFormats.WAV,
                codec=stt.AudioCodecs.PCM,
                bit_rate=stt.AudioBitRates.BITRATE_16,
                sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
                channel=stt.AudioChannels.CHANNEL_MONO,
            ),
            stt_stream=microphone(),
            pipeline_id=conf.get("pipeline"),
            conversation_id=conversation_id,
            device_id=conf.get("device_id"),
            tts_audio_output={
                tts.ATTR_PREFERRED_FORMAT: "wav",
                tts.ATTR_PREFERRED_SAMPLE_RATE: RATE,
                tts.ATTR_PREFERRED_SAMPLE_CHANNELS: 1,
                tts.ATTR_PREFERRED_SAMPLE_BYTES: 2,
            },
            # The panel delivers quiet audio.
            audio_settings=AudioSettings(
                noise_suppression_level=int(conf.get("noise_suppression", 2)),
                auto_gain_dbfs=int(conf.get("auto_gain", 15)),
                volume_multiplier=float(conf.get("volume", 2.0)),
            ),
        )
    )
    hung_up = hass.async_create_task(call.ended.wait())
    try:
        # Hanging up aborts, so half a sentence is not executed after all.
        await asyncio.wait({pipeline, hung_up}, return_when=asyncio.FIRST_COMPLETED)
        if pipeline.done():
            pipeline.result()
    finally:
        call.stop_listening()
        for task in (pipeline, hung_up):
            task.cancel()
        await asyncio.gather(pipeline, hung_up, return_exceptions=True)

    if call.ended.is_set():
        return result["id"], False
    if result["error"]:
        _LOGGER.warning("Assist returned an error: %s", result["error"])
        await call.play(ERROR)
        return result["id"], False
    if result["token"] and (stream := tts.async_get_stream(hass, result["token"])):
        data = b"".join([chunk async for chunk in stream.async_stream_result()])
        with wave.open(io.BytesIO(data), "rb") as wav:
            if (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) != (RATE, 2, 1):
                raise ValueError("Unexpected audio format from speech synthesis")
            pcm = wav.readframes(wav.getnframes())
        # Short silence, so the last word is not cut off when hanging up.
        await call.play(pcm + bytes(RATE * 2 * 3 // 10))
    return result["id"], result["again"]
