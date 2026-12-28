"""Application-level session: 5-packet handshake and recovery.

Follows https://github.com/allansomensi/openhx and error-recovery.md.
"""

from __future__ import annotations

import logging
import time

from . import packets
from .usb_transport import DeviceGoneError, TransportError, UsbTransport

log = logging.getLogger(__name__)

MAX_INIT_ATTEMPTS = 5
BACKOFF_BASE_MS = 300


class SessionError(Exception):
    """Could not establish application session with the device."""


class Session:
    """Manages session state on an already-opened UsbTransport."""

    def __init__(self, transport: UsbTransport) -> None:
        self.transport = transport
        self._seq = packets.FIRST_APP_SEQ
        self._open = False
        #: Has a handshake already run on this connection? Only the FIRST one on
        #: a fresh connection is answered at once; every later one needs the
        #: priming magic (see `_prime`).
        self._handshaken = False

    @property
    def seq(self) -> int:
        return self._seq

    def advance_seq(self) -> int:
        """Return the current seq and advance the counter (wraps 0xFF->0x00)."""
        current = self._seq
        self._seq = packets.next_seq(self._seq)
        return current

    #: Short timeout for handshake packets: the device ignores the first
    #: post-connection attempt (~50 ms to be ready), so we fail fast and
    #: retry instead of waiting 2 s per packet.
    HANDSHAKE_TIMEOUT_MS = 300

    #: How long to wait for the answer to the priming magic. The pedal does not
    #: answer it (it is a reset), so this only bounds the call.
    PRIME_READ_MS = 20

    def _prime(self) -> None:
        """Send the reset magic that the pedal ignores.

        Measured live (fw 2.01): on a FRESH connection the device answers the
        handshake magic immediately, but after any completed handshake it
        silently drops the next magic — the retry (300 ms later) is answered in
        1 ms. That cost one failed attempt plus the exponential backoff on
        EVERY operation: ~660 ms of dead time per read (a preset load does
        several), and it showed up as "the app syncs slowly".

        Sending the magic once more, without waiting for it, gets the device
        back to the state where the real sequence is answered: handshake ~400 ms
        instead of ~1000 ms. Caller holds the transport lock.
        """
        self.transport.write(packets.HANDSHAKE_SEQUENCE[0])
        time.sleep(0.01)
        try:
            self.transport.read(self.PRIME_READ_MS)  # swallow a stray answer
        except TransportError:
            pass

    def handshake(self) -> None:
        """Execute the 5-packet init with drain + exponential backoff.

        The device requires this handshake before each major operation
        (list_setlists, stream_presets, read_object); the session cannot be
        reused for a second read. After the first handshake of a connection the
        magic is primed (`_prime`) so the sequence is answered on the first
        attempt instead of after a 300 ms backoff.
        """
        last_exc: Exception | None = None
        for attempt in range(MAX_INIT_ATTEMPTS):
            try:
                # Locked: the drain clears the whole IN endpoint, and another
                # channel's response arriving meanwhile must not be consumed.
                with self.transport.lock:
                    self.transport.drain()
                    # Every other attempt: if the pedal DID answer the priming
                    # magic (it does after a write with the event channel open),
                    # it drops the real one, and priming again would repeat that.
                    if self._handshaken and attempt % 2 == 0:
                        self._prime()
                    for pkt in packets.HANDSHAKE_SEQUENCE:
                        self.transport.request(
                            pkt, timeout_ms=self.HANDSHAKE_TIMEOUT_MS
                        )
                self._seq = packets.FIRST_APP_SEQ
                self._open = True
                self._handshaken = True
                log.info("Handshake completed (attempt %d)", attempt + 1)
                return
            except DeviceGoneError:
                raise
            except TransportError as exc:
                last_exc = exc
                wait = BACKOFF_BASE_MS * (2 ** attempt)
                log.warning(
                    "Handshake attempt %d failed (%s); retrying in %d ms",
                    attempt + 1, exc, wait,
                )
                time.sleep(wait / 1000.0)
        raise SessionError(
            f"Handshake failed after {MAX_INIT_ATTEMPTS} attempts: {last_exc}"
        ) from last_exc

    @property
    def is_open(self) -> bool:
        return self._open


class WriteSession:
    """Write session on the same UsbTransport.

    POD Go Edit opens a separate channel (src=0x1080, dst=0x03ED) for
    writing, with its own handshake and seq. Shares the USB transport
    with the read session.
    """

    WRITE_HANDSHAKE = bytes.fromhex(
        "0c 00 00 28 80 10 ed 03 00 00 00 02 00 01 00 21 00 10 00 00"
    )
    # byte[18]=0x06 (not 0x05): POD Go session type; byte[24]=0x06: msgpack body
    WRITE_OPEN_1 = bytes.fromhex(
        "11 00 00 18 80 10 ed 03 00 02 00 04 00 10 00 00 "
        "01 00 06 00 01 00 00 00 06 00 00 00"
    )
    # byte[11]=0x08 (not 0x02): cmd; bytes[12-13]=09 10 (not 34 10): cursor
    WRITE_CHUNK_1 = bytes.fromhex(
        "08 00 00 18 80 10 ed 03 00 03 00 08 09 10 00 00"
    )
    # byte[0]=0x19, bytes[12-13]=09 10, byte[20]=0x09 (body_len=9, pad=3)
    WRITE_OPEN_2 = bytes.fromhex(
        "19 00 00 18 80 10 ed 03 00 04 00 04 09 10 00 00 "
        "01 00 06 00 09 00 00 00 83 66 cd 03 e8 64 4c 65 80 00 00 00"
    )

    def __init__(self, transport: UsbTransport) -> None:
        self.transport = transport
        self._seq = 0x00
        self._open = False
        #: Bytes RECEIVED from the pedal on this channel (not sent: verified
        #: against POD Go Edit captures). The pedal checks it and refuses
        #: mispositioned commands.
        self._cursor = 0x00
        #: Bytes sent so far as the pedal counts them (cursor of its acks).
        self._sent = 0x00
        self._next_keepalive = 0.0

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def cursor(self) -> int:
        return self._cursor

    def advance_seq(self) -> int:
        current = self._seq
        self._seq = (self._seq + 1) & 0xFF
        return current

    def handshake(self) -> None:
        """4-packet handshake for the write channel.

        The stream cursor settles at the post-handshake rest position: the
        WRITE_OPEN_2 cursor plus its response advance (the device responds
        with object 76). After that set_param works without having to dump
        the full preset via the write channel.

        Holds the transport lock for the whole sequence: the IN endpoint is
        shared with the read and event channels, so a concurrent event poll
        between two handshake packets would steal a response.
        """
        open2_cursor = int.from_bytes(self.WRITE_OPEN_2[12:16], "little")
        last_exc: Exception | None = None
        for attempt in range(MAX_INIT_ATTEMPTS):
            try:
                with self.transport.lock:
                    self.transport.drain()  # clear residual keepalives
                    resp = b""
                    for pkt in (self.WRITE_HANDSHAKE, self.WRITE_OPEN_1,
                                self.WRITE_CHUNK_1, self.WRITE_OPEN_2):
                        resp = self.transport.request(pkt)
                self._seq = 0x05
                self._cursor = open2_cursor + packets.write_cursor_advance(resp)
                self._sent = int.from_bytes(resp[12:16], "little")
                self._open = True
                log.info(
                    "Write handshake completed (attempt %d); cursor=%#06x",
                    attempt + 1, self._cursor,
                )
                return
            except DeviceGoneError:
                raise
            except TransportError as exc:
                last_exc = exc
                wait = BACKOFF_BASE_MS * (2 ** attempt)
                log.warning(
                    "Write handshake attempt %d failed (%s); retrying in %d ms",
                    attempt + 1, exc, wait,
                )
                time.sleep(wait / 1000.0)
        raise SessionError(
            f"Write handshake failed after {MAX_INIT_ATTEMPTS} attempts: {last_exc}"
        ) from last_exc

    #: Per-read timeout when draining write command responses.
    WRITE_DRAIN_MS = 250

    #: How long the pedal may take to confirm one fragment of a large write.
    #: It usually takes ~2 ms, or up to ~200 ms when it is busy.
    WRITE_CHUNK_ACK_MS = 1000

    def _read_write_frame(self, timeout_ms: int) -> tuple[bytes, bool]:
        """Read one packet; returns it and whether it is a framed reply.

        Every framed reply moves the cursor, including one that belongs to an
        earlier command.
        """
        resp = self.transport.read(timeout_ms)
        framed = len(resp) > 24 and resp[16:20] in packets.WRITE_FRAMED_SUBHEADERS
        if framed:
            self._cursor += packets.write_cursor_advance(resp)
        return resp, framed

    #: Time between keepalives, the same as POD Go Edit.
    KEEPALIVE_S = 1.0

    def keepalive(self) -> None:
        """Tell the pedal the channel is in use, if it is time to.

        Without it the pedal drops the channel in less than 4 s: the next
        command goes unanswered and needs a new handshake.
        """
        now = time.monotonic()
        if self._open and now >= self._next_keepalive:
            self._next_keepalive = now + self.KEEPALIVE_S
            self.transport.write(
                packets.build_write_keepalive(self.advance_seq(), self._cursor)
            )

    def send_write(self, payload: dict, cmd: int = 0x04) -> bytes:
        """Send a write command at the current cursor and return its echoed status.

        The device responds with several frames: a framed echo of ~48 B with
        `{102, 103, 104}` that carries the status, and 16 B acks
        (cmd=0x10/0x08) without one. Measured on the pedal: the echo arrives in
        ~2 ms and the acks ~100-250 ms later, so waiting for the acks costs
        ~250 ms (one timeout) PER WRITE — a 50-parameter save took ~23 s.

        The echo repeats the command's tx id (k102), so the drain stops at OUR
        echo and does not wait for the acks: they hold no status, the next
        drain consumes them, and anything left over on the IN endpoint is
        discarded by the channel filter of the read path. The cursor advances by
        the size of each REPLY: counting the request instead only worked for
        commands whose reply has the same size (`set_param`), and made the pedal
        refuse whatever followed the others (`select_block`: 19 vs 17 bytes).
        """
        tx_id = payload.get(102)
        echo = b""
        # The lock spans write + drain: an event poll running in between would
        # read (and steal) this command's echo, making the write fail. The
        # packet is built inside too: a keepalive also takes a `seq`.
        with self.transport.lock:
            pkt = packets.build_vendor_write(
                payload, seq=self.advance_seq(), cmd=cmd, cursor=self._cursor
            )
            self._sent += 8 + int.from_bytes(pkt[20:22], "little")
            self.transport.write(pkt)
            while True:
                try:
                    resp, framed = self._read_write_frame(self.WRITE_DRAIN_MS)
                except TransportError:
                    break
                if framed:
                    echo = resp  # the framed frame carries the status
                    body = packets.decode_open_body(resp)
                    if tx_id is None or (
                        isinstance(body, dict) and body.get(102) == tx_id
                    ):
                        break
        return echo

    def send_write_chunked(self, payload: dict, cmd: int = 0x04) -> bytes:
        """Send a large fragmented payload (op 21, dump the chain).

        Each fragment waits until the pedal confirms every byte sent so far (the
        cursor of its cmd=0x08 acks), as POD Go Edit does. The status echo
        arrives midway; the change is applied later (see
        `PodGo._wait_applied`). Returns b"" if the pedal stops confirming.
        """
        import msgpack

        body = msgpack.packb(payload, use_single_float=True, use_bin_type=False)
        echo = b""
        # One lock for the whole dump: the frames belong to one message and a
        # concurrent event poll could read them as its own responses.
        with self.transport.lock:
            frames = packets.build_vendor_write_chunked(
                payload, seq=self._seq, cursor=self._cursor, cmd=cmd
            )
            self._seq = (self._seq + len(frames)) & 0xFF
            target = self._sent
            self._sent += 8 + len(body)
            for frame in frames:
                self.transport.write(frame)
                # The last frame is padded; the pedal does not count the padding.
                target = min(target + len(frame) - 16, self._sent)
                deadline = time.monotonic() + self.WRITE_CHUNK_ACK_MS / 1000
                acked = False
                while not acked:
                    left = int((deadline - time.monotonic()) * 1000)
                    try:
                        if left <= 0:
                            raise TransportError("timeout")
                        resp, framed = self._read_write_frame(left)
                    except TransportError:
                        log.warning("large write: fragment not confirmed")
                        return b""
                    if framed:
                        reply = packets.decode_open_body(resp)
                        if isinstance(reply, dict) and reply.get(102) == payload[102]:
                            echo = resp
                    acked = (
                        resp[4:8] == packets.WRITE_REPLY_CHANNEL
                        and resp[11] == 0x08
                        and int.from_bytes(resp[12:16], "little") >= target
                    )
        return echo

    def request(self, pkt: bytes) -> bytes:
        return self.transport.request(pkt)

    @property
    def is_open(self) -> bool:
        return self._open


class EventSession:
    """Pedal event channel (src=0x1002, dst=0x03F0) — Spec 04 live sync.

    POD Go Edit opens this third channel to receive notifications when the
    user touches the pedal. The protocol is polled: `poll()` sends a cmd=0x10
    keepalive and reads the response; if the device has an event it responds
    with a cmd=0x04 data frame (returned raw for parsing) and is then
    ACKed with cmd=0x08 to advance the cursor. Without this polling the
    device pushes nothing to the IN endpoint (a bare read times out).
    """

    #: Read timeout of one poll. Short because the poll holds the transport
    #: lock: the pedal can take 200 ms to answer, and a write (from the UI
    #: thread) had to wait for it. A late answer is read by a later poll.
    POLL_TIMEOUT_MS = 10

    #: Minimum time between keepalives.
    KEEPALIVE_S = 0.2

    def __init__(self, transport: UsbTransport) -> None:
        self.transport = transport
        self._seq = 0x00
        self._cursor = packets.EVENT_REST_CURSOR
        self._open = False
        self._next_keepalive = 0.0

    @property
    def cursor(self) -> int:
        return self._cursor

    @property
    def is_open(self) -> bool:
        return self._open

    def _advance_seq(self) -> int:
        current = self._seq
        self._seq = (self._seq + 1) & 0xFF
        return current

    def handshake(self) -> None:
        """Open the event channel (3 packets) and leave the cursor at rest."""
        last_exc: Exception | None = None
        for attempt in range(MAX_INIT_ATTEMPTS):
            try:
                with self.transport.lock:
                    self.transport.drain()
                    self.transport.events.clear()  # from an earlier session
                    for pkt in (packets.EVENT_HANDSHAKE, packets.EVENT_OPEN,
                                packets.EVENT_CHUNK):
                        self.transport.request(pkt)
                self._seq = 0x04
                self._cursor = packets.EVENT_REST_CURSOR
                self._open = True
                log.info(
                    "Event channel opened (src=0x1002, dst=0x03F0); "
                    "cursor=%#06x", self._cursor,
                )
                return
            except DeviceGoneError:
                raise
            except TransportError as exc:
                last_exc = exc
                wait = BACKOFF_BASE_MS * (2 ** attempt)
                log.warning(
                    "Event channel open attempt %d failed (%s); retrying in %d ms",
                    attempt + 1, exc, wait,
                )
                time.sleep(wait / 1000.0)
        raise SessionError(
            f"Could not open event channel after {MAX_INIT_ATTEMPTS} "
            f"attempts: {last_exc}"
        ) from last_exc

    def poll(self) -> list[bytes]:
        """Poll the event channel and drain the burst of pending events.

        Sends a cmd=0x10 keepalive when one is due and reads for a moment;
        while data frames arrive (cmd=0x04 from channel 0x03F0) it accumulates
        them, advances the cursor, and ACKs (cmd=0x08), reading the next one —
        so a knob turn that queues multiple events is fully drained without
        loss. Includes the events that other operations read meanwhile.
        Returns the list of raw frames (empty if only a keepalive was
        received). The caller coordinates exclusive access to the endpoint
        (transport lock).
        """
        if not self._open:
            return []
        now = time.monotonic()
        if now >= self._next_keepalive:
            self._next_keepalive = now + self.KEEPALIVE_S
            self.transport.write(
                packets.build_event_poll(self._advance_seq(), self._cursor)
            )
        frames: list[bytes] = []
        events = self.transport.events
        while True:
            while events:
                frame = events.popleft()
                frames.append(frame)
                self._cursor += packets.event_cursor_advance(frame)
                self.transport.write(
                    packets.build_event_ack(self._advance_seq(), self._cursor)
                )
            try:
                self.transport.read(self.POLL_TIMEOUT_MS)  # events go to `events`
            except DeviceGoneError:
                raise
            except TransportError:
                break  # nothing (more) for now
            if not events:
                break  # keepalive or another channel
        return frames
