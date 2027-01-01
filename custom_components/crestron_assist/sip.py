"""One SIP call to a Crestron panel, with G.722 audio (16 kHz mono, 16 bit)."""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import re
import socket
import struct
import uuid

import av

_LOGGER = logging.getLogger(__name__)

RATE = 16000
FRAME_SAMPLES = 320  # 20 ms
FRAME_BYTES = FRAME_SAMPLES * 2
PAYLOAD_TYPE = 9  # G722


class CallFailed(Exception):
    """The call was not established."""


class G722:
    """Codec with its own state per direction."""

    def __init__(self) -> None:
        self._enc = av.CodecContext.create("g722", "w")
        self._enc.format = "s16"
        self._dec = av.CodecContext.create("g722", "r")
        for ctx in (self._enc, self._dec):
            ctx.sample_rate = RATE
            ctx.layout = "mono"

    def encode(self, pcm: bytes) -> bytes:
        frame = av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
        frame.sample_rate = RATE
        frame.planes[0].update(pcm)
        return b"".join(bytes(p) for p in self._enc.encode(frame))

    def decode(self, data: bytes) -> bytes:
        return b"".join(
            bytes(f.planes[0])[: f.samples * 2] for f in self._dec.decode(av.Packet(data))
        )


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, handler) -> None:
        self._handler = handler

    def datagram_received(self, data: bytes, addr) -> None:
        self._handler(data)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("UDP error: %s", exc)


def _branch() -> str:
    return "z9hG4bK" + uuid.uuid4().hex[:12]


class SipCall:
    """Calls the panel, receives microphone audio and plays audio."""

    def __init__(self, host: str, port: int = 5060) -> None:
        self._host, self._port = host, port
        self._id, self._tag, self._to_tag = uuid.uuid4().hex, uuid.uuid4().hex[:8], ""
        self._invite_branch = _branch()
        self._responses: asyncio.Queue[tuple[int, str]] = asyncio.Queue()
        self._sip = self._rtp = self._pump = None
        self._play: deque[bytes] = deque()
        self._played = asyncio.Event()
        self._played.set()
        self._codec = G722()
        self._connected = False
        self.ended = asyncio.Event()
        self.audio: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.listening = False

    # ---- SIP ----
    def _message(self, method: str, seq: int, branch: str, body: str = "") -> bytes:
        ip, port = self._local
        head = [
            f"{method} sip:{self._host} SIP/2.0",
            f"Via: SIP/2.0/UDP {ip}:{port};branch={branch};rport",
            "Max-Forwards: 10",
            f'From: "Assist" <sip:assist@{ip}>;tag={self._tag}',
            f"To: <sip:{self._host}>{self._to_tag}",
            f"Call-ID: {self._id}",
            f"CSeq: {seq} {method}",
            f"Contact: <sip:assist@{ip}:{port}>",
        ]
        if body:
            head.append("Content-Type: application/sdp")
        head.append(f"Content-Length: {len(body)}")
        return ("\r\n".join(head) + "\r\n\r\n" + body).encode()

    def _on_sip(self, data: bytes) -> None:
        text = data.decode(errors="replace")
        if f"{self._id}" not in text:
            return
        first = text.split("\r\n", 1)[0]
        if first.startswith("SIP/2.0 "):
            if not re.search(r"(?im)^CSeq:\s*1 INVITE", text):
                return
            if self._connected:
                # Repeated 200 OK: our ACK did not arrive.
                self._sip.sendto(self._message("ACK", 1, _branch()))
                return
            self._responses.put_nowait((int(first.split()[1]), text))
            return
        # Request from the panel: confirm it, and end the call on BYE.
        method = first.split(" ", 1)[0]
        if method == "ACK":
            return
        keep = [l for l in text.split("\r\n") if re.match(r"(?i)(via|from|to|call-id|cseq):", l)]
        self._sip.sendto(
            ("SIP/2.0 200 OK\r\n" + "\r\n".join(keep) + "\r\nContent-Length: 0\r\n\r\n").encode()
        )
        if method == "BYE":
            self._finish()

    async def connect(self, timeout: float = 10) -> None:
        """Call the panel and wait until it answers."""
        loop = asyncio.get_running_loop()
        self._sip, _ = await loop.create_datagram_endpoint(
            lambda: _Udp(self._on_sip), remote_addr=(self._host, self._port), family=socket.AF_INET
        )
        self._local = self._sip.get_extra_info("sockname")
        ip = self._local[0]
        self._rtp, _ = await loop.create_datagram_endpoint(
            lambda: _Udp(self._on_rtp), local_addr=(ip, 0)
        )
        rtp_port = self._rtp.get_extra_info("sockname")[1]
        sdp = (
            f"v=0\r\no=- 1 1 IN IP4 {ip}\r\ns=assist\r\nc=IN IP4 {ip}\r\nt=0 0\r\n"
            f"m=audio {rtp_port} RTP/AVP {PAYLOAD_TYPE}\r\na=rtpmap:{PAYLOAD_TYPE} G722/8000\r\n"
            "a=ptime:20\r\na=sendrecv\r\n"
        )
        invite = self._message("INVITE", 1, self._invite_branch, sdp)
        self._sip.sendto(invite)
        deadline, answered = loop.time() + timeout, False
        while True:
            left = deadline - loop.time()
            if left <= 0:
                if answered:
                    self._sip.sendto(self._message("CANCEL", 1, self._invite_branch))
                raise CallFailed("not answered" if answered else "panel does not respond")
            try:
                code, text = await asyncio.wait_for(
                    self._responses.get(), left if answered else min(left, 0.5)
                )
            except TimeoutError:
                if not answered:
                    self._sip.sendto(invite)
                continue
            answered = True
            if code < 200:
                continue
            if tag := re.search(r"(?im)^To:.*?;tag=([^\s;]+)", text):
                self._to_tag = f";tag={tag[1]}"
            if code >= 300:
                self._sip.sendto(self._message("ACK", 1, self._invite_branch))
                raise CallFailed(f"rejected with code {code}")
            self._connected = True
            self._sip.sendto(self._message("ACK", 1, _branch()))
            media = re.search(r"(?m)^m=audio (\d+) \S+ ([\d ]+)", text)
            address = re.search(r"(?m)^c=IN IP4 (\S+)", text)
            if not media or not address or str(PAYLOAD_TYPE) not in media[2].split():
                raise CallFailed("panel does not accept G.722")
            self._remote = (address[1], int(media[1]))
            self._pump = loop.create_task(self._send_audio())
            return

    # ---- Audio ----
    def _on_rtp(self, data: bytes) -> None:
        if len(data) <= 12 or data[1] & 0x7F != PAYLOAD_TYPE:
            return
        start = 12 + 4 * (data[0] & 0x0F)
        pcm = self._codec.decode(data[start:])
        if self.listening:
            self.audio.put_nowait(pcm)

    async def _send_audio(self) -> None:
        """Send a packet every 20 ms; silence when there is nothing to play."""
        loop = asyncio.get_running_loop()
        seq = stamp = 0
        ssrc = uuid.uuid4().int & 0xFFFFFFFF
        due, silence = loop.time(), bytes(FRAME_BYTES)
        while True:
            pcm = self._play.popleft() if self._play else silence
            if not self._play:
                self._played.set()
            header = struct.pack("!BBHII", 0x80, PAYLOAD_TYPE, seq & 0xFFFF, stamp & 0xFFFFFFFF, ssrc)
            self._rtp.sendto(header + self._codec.encode(pcm), self._remote)
            seq += 1
            stamp += 160  # G.722 uses an 8 kHz RTP clock
            due += 0.02
            await asyncio.sleep(max(0, due - loop.time()))

    async def play(self, pcm: bytes) -> None:
        """Play 16 kHz mono and wait until it is done or the call ends."""
        if self.ended.is_set() or not pcm:
            return
        self._played.clear()
        for i in range(0, len(pcm), FRAME_BYTES):
            self._play.append(pcm[i : i + FRAME_BYTES].ljust(FRAME_BYTES, b"\0"))
        await self._played.wait()

    def start_listening(self) -> None:
        while not self.audio.empty():
            self.audio.get_nowait()
        self.listening = True

    def stop_listening(self) -> None:
        self.listening = False

    # ---- End ----
    def _finish(self) -> None:
        self.ended.set()
        self.listening = False
        self._play.clear()
        self._played.set()
        self.audio.put_nowait(None)

    async def close(self) -> None:
        """Hang up and clean up; always safe to call."""
        if self._connected and not self.ended.is_set():
            bye = self._message("BYE", 2, _branch())
            for _ in range(2):
                self._sip.sendto(bye)
                await asyncio.sleep(0.1)
        self._finish()
        if self._pump:
            self._pump.cancel()
        for transport in (self._sip, self._rtp):
            if transport:
                transport.close()
