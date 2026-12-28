"""High-level API for communicating with the POD Go.

Encapsulates transport + session + preset operations into a simple
interface for the UI and scripts. Designed to grow toward full preset
content reading and writing (Phases 3-4).
"""

from __future__ import annotations

import logging
import time

from . import l6helix
from . import packets
from . import preset
from .preset import PresetEntry
from .session import EventSession, Session, WriteSession
from .usb_transport import DeviceInfo, UsbTransport

log = logging.getLogger(__name__)

#: Events (body key 105) that end a background operation.
EVENT_PRESET_LOADED = 8
EVENT_FINISHED = 20
EVENT_CHAIN = 21
#: What the pedal echoes while it applies a chain dump: chain changed and
#: footswitch/controller assignment changed.
CHAIN_ECHOES = frozenset({EVENT_FINISHED, EVENT_CHAIN, 31, 34})

_tx_counter = 1000


def _write_tx_id() -> int:
    global _tx_counter
    _tx_counter += 1
    return _tx_counter


def _write_ok(resp: bytes) -> bool:
    body = packets.decode_open_body(resp)
    if isinstance(body, dict):
        return body.get(103) == 0
    return False


def _chain_write_ok(resp: bytes) -> bool:
    """Status of the ops the pedal applies in the background (20 and 21).

    Unlike set_param/save (echo ``103: 0``), the chain dump the pedal
    applies responds ``{102: tx, 103: 1, 104: None}`` (validated against
    change-pedal-order-from-app.pcapng and live: the reorder applies and
    the echo carries ``103: 1``). We accept 0 or 1 as applied; anything
    else is a failure.
    """
    body = packets.decode_open_body(resp)
    if isinstance(body, dict):
        return body.get(103) in (0, 1)
    return False


class PodGo:
    """Connected POD Go device with application session open."""

    def __init__(self) -> None:
        self._transport = UsbTransport()
        self._session: Session | None = None
        self._write_session: WriteSession | None = None
        self._event_session: EventSession | None = None
        self._info: DeviceInfo | None = None
        self._read_since_write = False
        #: Events read while waiting for a write; `poll_event` delivers them.
        self._held_events: list[bytes] = []

    @property
    def info(self) -> DeviceInfo | None:
        return self._info

    @property
    def connected(self) -> bool:
        return self._session is not None and self._session.is_open

    def connect(self) -> DeviceInfo:
        """Open USB and execute the handshake. Returns the pedal identity."""
        self._info = self._transport.open()
        self._session = Session(self._transport)
        self._session.handshake()
        log.info("Connected to %s", self._info)
        return self._info

    def _exclusive(self, fn):
        """Run a whole USB operation inside the transport lock.

        A read is SEVERAL requests (handshake + OPEN_PRESETS + stream chunks),
        not one: without the lock around the whole sequence, a write issued from
        the UI slips in between two chunks — in the middle of the pedal's
        stream — and is refused (e.g. "the pedal did not select block N" errors).
        The lock is reentrant, so the nested `request()`/`handshake()` calls
        inside take it again on the same thread.

        The pedal drops the other channels after ~4 s without hearing from
        them, so a series of reads (a setlist export) feeds them in between.
        """
        with self._transport.lock:
            result = fn()
            if self._event_session is not None:
                self._held_events += self._poll_channels()
            return result

    def list_setlists(self) -> list[str]:
        """Names of the pedal setlists (e.g. ["Factory", "User"]).

        Reads do not invalidate the write channel: the write cursor lives in
        its own stream, and a write right after a read (or after a preset
        change) applies correctly without a new handshake — verified live,
        ~20 ms instead of ~1 s of handshake per write. `_read_since_write` is
        now only a RECOVERY flag, set when a write fails (see `set_param`).
        """
        self._require_session()
        return self._exclusive(lambda: preset.read_setlists(self._session))

    def list_presets(self, setlist: int = 0) -> list[PresetEntry]:
        """Read and return the 128 presets of the given setlist (0=Factory, 1=User)."""
        self._require_session()
        stream = self._exclusive(
            lambda: preset.stream_presets(self._session, setlist=setlist)
        )
        return preset.parse_preset_list(stream.raw)

    def list_presets_and_setlists(
        self, setlist: int = 0
    ) -> tuple[list[str], list[PresetEntry]]:
        """Setlist names AND the presets of `setlist` for ONE handshake.

        Each USB operation pays a full handshake (~600 ms, see spec 13), and the
        OPEN_PRESETS response that opens the preset stream already carries the
        setlist table: reading both together saves one operation on connect.
        """
        self._require_session()
        stream = self._exclusive(
            lambda: preset.stream_presets(self._session, setlist=setlist)
        )
        return stream.setlists, preset.parse_preset_list(stream.raw)

    def active_state(self) -> preset.ActiveState:
        """Setlist/slot/name of the active preset (object 23)."""
        self._require_session()
        return self._exclusive(lambda: preset.read_active_state(self._session))

    def active_preset(self) -> l6helix.Preset:
        """Full content of the active preset (object 22, l6-helix)."""
        self._require_session()
        return self._exclusive(lambda: preset.read_active_preset(self._session))

    def read_preset(self, setlist: int, slot: int) -> l6helix.Preset | None:
        """Content of a stored preset, without loading it (None if empty)."""
        self._require_session()
        return self._exclusive(
            lambda: preset.read_stored_preset(self._session, setlist, slot)
        )

    def disconnect(self) -> None:
        self._write_session = None
        self._event_session = None
        self._transport.close()
        self._session = None

    def open_event_channel(self) -> None:
        """Open the pedal event channel (Spec 04 live sync).

        After this, `poll_event()` receives notifications the pedal emits
        when the user touches it. Best-effort: if it fails, live sync is
        disabled but the rest of the app keeps working.
        """
        self._require_session()
        session = EventSession(self._transport)
        session.handshake()
        self._held_events.clear()  # from an earlier connection
        self._event_session = session

    def poll_event(self) -> list[bytes]:
        """Poll the event channel once (used by NotificationReader).

        Acquires the transport lock non-blocking to avoid stepping on a
        Worker in progress; returns the raw frames of pending events
        (empty list if none, lock busy, or channel closed).
        """
        session = self._event_session
        if session is None:
            return []
        lock = self._transport.lock
        if not lock.acquire(blocking=False):
            return []
        try:
            held, self._held_events = self._held_events, []
            return held + self._poll_channels()
        finally:
            lock.release()

    def _poll_channels(self) -> list[bytes]:
        """Keep the write and event channels alive; the events received."""
        if self._write_session is not None:
            self._write_session.keepalive()
        return self._event_session.poll()

    def _require_session(self) -> Session:
        if not self.connected:
            raise RuntimeError("Not connected; call connect() first")
        return self._session  # type: ignore[return-value]

    def write_connect(self) -> None:
        """Open the write channel (src=0x1080, dst=0x03ED) with its handshake."""
        self._require_session()
        self._write_session = WriteSession(self._transport)
        self._write_session.handshake()
        self._read_since_write = False
        log.info("Write channel opened (src=0x1080, dst=0x03ED)")

    def change_preset(self, setlist: int, slot: int) -> bool:
        """Switch to another preset (op 20) and wait until it is loaded.

        The pedal answers ``103: 1`` (accepted, in progress) and reports the
        loaded preset with an event ~15 ms later. RE from POD Go Edit 2.50.
        """
        if not self._write_command(
            lambda: {102: _write_tx_id(), 100: 20,
                     101: {107: setlist, 108: slot}},
            f"change_preset({setlist}, {slot})",
            _chain_write_ok,
        ):
            return False
        if self._event_session is not None:
            self._wait_event(
                lambda body: 0 if body.get(105) == EVENT_PRESET_LOADED
                and ((body.get(106) or {}).get(106) or {}).get(108) == slot
                else None
            )
        return True

    def set_snapshot(self, idx: int) -> bool:
        """Switch to snapshot idx (0-3)."""
        return self._write_command(
            lambda: {102: _write_tx_id(), 100: 88, 101: {92: idx}},
            f"set_snapshot({idx})",
        )

    def set_bypass(self, block_index: int, enabled: bool) -> bool:
        """Turn a block on/off (op 41). The pedal also records it in the
        current snapshot and in the block's footswitch."""
        return self._write_command(
            lambda: {102: _write_tx_id(), 100: 41,
                     101: {98: block_index, 59: bool(enabled)}},
            f"set_bypass({block_index}, {enabled})",
        )

    def _write_command(self, build, label: str, accepted=_write_ok) -> bool:
        """Send one write command, retrying it once if the pedal refuses it.

        A refused command is resent once on a fresh write channel: that
        recovers a stream the pedal considers out of position, and a command it
        rejects for its content is simply rejected again.

        `build()` returns the payload (a fresh tx id each call).
        """
        for attempt in range(2):
            ws = self._require_write_session()
            resp = ws.send_write(build())
            if accepted(resp):
                if attempt:
                    log.info("%s → True (attempt %d)", label, attempt + 1)
                return True
            detail = ""
            body = packets.decode_open_body(resp) if resp else None
            if isinstance(body, dict):
                detail = f" (103={body.get(103)}, 104={body.get(104)})"
            log.warning("%s → refused by the pedal%s (attempt %d)",
                        label, detail, attempt + 1)
            self._read_since_write = True  # force a fresh write handshake
        return False

    def set_param(
        self, block_index: int, param_idx: int, value, extra: bool = False
    ) -> bool:
        """Set a parameter of the active preset's edit buffer.

        block_index is the on-wire index (k101.98) = RAW index in DSP_CHAIN
        (input=0); see editor.block_index. param_idx travels in key 28 (key 26
        is constant 0): verified against the pedal — putting param_idx in key 26
        makes the device ACK with status 255 and NOT apply anything except
        param 0 (where both keys are 0 and the error goes unnoticed).

        `value` must keep the parameter's ON-WIRE type (the one the preset
        decodes to): the pedal rejects a type mismatch with ``103: 255,
        104: {111: -3}`` and does not apply anything. Verified live: an int
        parameter (cab ``Mic``) only accepts ints (`8` applies, `8.0` is
        rejected) and a float one (``Distance``) only accepts floats. Bools
        travel as bools. The non-snapshottable parameters (``@trails``) are a
        second group, numbered from 0 again and selected by `extra` (key 29 =
        False): see `editor.PresetEditor.param_ref`. See `editor.PresetEditor.set_param`, which preserves
        the type in memory, so its value can be passed straight through.

        A refusal is retried once (see `_write_command`).
        """
        ok = self._write_command(
            lambda: {102: _write_tx_id(), 100: 30,
                     101: {98: block_index, 29: not extra, 26: 0, 28: param_idx,
                           119: value}},
            f"set_param(blk={block_index}, idx={param_idx}, val={value!r})",
        )
        log.info("set_param(blk=%d, idx=%d, val=%r) → %s",
                 block_index, param_idx, value, ok)
        return ok

    def set_model(
        self, block_index: int, wire_id: int, no_snapshot_bypass: bool = False
    ) -> bool:
        """Change the model of the block at `block_index` to `wire_id` (#3).

        Vendor packet (op 40), RE from change-pedal-from-app.pcapng:
        ``{100: 40, 101: {98: block_index, 100: {23: no_snapshot_bypass,
        25: wire_id, 26: -1}}}``. The pedal loads the model with its defaults
        and notifies the change (op 49/31 with 79=True) via the event channel.

        The pedal drops the parameter assignments of the block. A refusal is
        retried once (see `_write_command`).
        """
        return self._write_command(
            lambda: {102: _write_tx_id(), 100: 40,
                     101: {98: block_index,
                           100: {23: no_snapshot_bypass, 25: wire_id, 26: -1}}},
            f"set_model(blk={block_index}, wire_id={wire_id})",
        )

    def write_chain_blob(self, blob: bytes) -> bool:
        """Dump the full chain to the pedal (op 21) — structural editing.

        Used when moving/adding/removing blocks: re-serializes the entire
        preset (``editor.to_blob()``) and pushes it fragmented via the write
        channel, ``{102: tx, 100: 21, 101: {110: blob}}``. RE from
        change-pedal-order-from-app.pcapng. The pedal applies the blob and
        notifies the new state via the event channel.

        The pedal only accepts the blob at first (``103: 1``) and applies it in
        the background, so this waits until it says it has finished: sending
        more commands before that is not something POD Go Edit ever does.

        Retries once with forced reconnect if the ACK fails.
        """
        for attempt in range(2):
            ws = self._require_write_session()
            tx_id = _write_tx_id()
            resp = ws.send_write_chunked(
                {102: tx_id, 100: 21, 101: {110: blob}}
            )
            if _chain_write_ok(resp) and self._wait_applied(tx_id):
                log.info("write_chain_blob(%d B) → True", len(blob))
                return True
            log.warning("write_chain_blob(%d B) → attempt %d failed", len(blob), attempt + 1)
            self._read_since_write = True  # force reconnect on retry
        log.warning("write_chain_blob(%d B) → False (after retry)", len(blob))
        return False

    #: How long to wait for the pedal to finish a background operation. It
    #: takes ~0.5 s for a chain dump.
    APPLY_TIMEOUT_S = 2.0
    #: And then for the end of its echoes, which do not always come.
    ECHO_TIMEOUT_S = 0.5

    def _wait_applied(self, tx_id: int) -> bool:
        """Wait until the pedal has applied the chain dump `tx_id`.

        It reports the end with ``{105: 20, 106: {102: tx_id, 103: status}}``
        and echoes the dump as a burst of assignment events closed by a chain
        event, before the report, ~0.2 s after it or never. They are dropped:
        the caller already has that state. Without the event channel (or a
        report) it waits the whole timeout and gives the operation as done: the
        pedal had accepted it.
        """
        if self._event_session is None:
            time.sleep(self.APPLY_TIMEOUT_S)
            return True
        status = None
        echoed = False

        def left(body: dict) -> float | None:
            nonlocal status, echoed
            data = body.get(106)
            if body.get(105) == EVENT_CHAIN:
                echoed = True
            elif (body.get(105) == EVENT_FINISHED and isinstance(data, dict)
                    and data.get(102) == tx_id):
                status = data.get(103)
                return 0 if echoed or status else self.ECHO_TIMEOUT_S
            return 0 if echoed and status is not None else None

        self._wait_event(left, CHAIN_ECHOES)
        return not status

    def _wait_event(self, left, echoes=frozenset()) -> None:
        """Read events until `left(body)` says so, or the timeout.

        `left` returns the seconds still to wait after that event (0: done), or
        None if it changes nothing. The other events are kept for `poll_event`,
        except the `echoes` opcodes.
        """
        deadline = time.monotonic() + self.APPLY_TIMEOUT_S
        seconds = None
        while seconds != 0 and time.monotonic() < deadline:
            with self._transport.lock:
                frames = self._event_session.poll()
            for frame in frames:
                body = packets.decode_event_body(frame)
                more = left(body) if seconds != 0 else None
                if more is not None:
                    seconds = more
                    deadline = time.monotonic() + seconds
                elif seconds == 0 or body.get(105) not in echoes:
                    self._held_events.append(frame)
        if seconds is None:
            log.warning("the pedal did not report the end of the operation")

    def save_preset(self, setlist: int, slot: int, name: str) -> bool:
        """Save the edit buffer to the indicated slot.

        A refusal is retried once (see `_write_command`).
        """
        ok = self._write_command(
            lambda: {102: _write_tx_id(), 100: 71,
                     101: {107: setlist, 108: slot, 109: name + "\x00"}},
            f"save_preset(setlist={setlist}, slot={slot}, name={name!r})",
        )
        log.info("save_preset(setlist=%d, slot=%d, name=%r) → %s",
                 setlist, slot, name, ok)
        return ok

    def select_block(self, block_index: int) -> bool:
        """Select a block in the pedal's own edit view (op 78).

        RE from a USBPcap capture of POD Go Edit (spec 12): clicking a block in
        its chain sends ``{102: tx_id, 100: 78, 101: {98: block}}`` on the write
        channel — the same raw block index `set_param` uses (input = 0) — and
        the pedal answers ``{103: 0, 104: nil}``, then emits an op 39 event
        ``{98: block}``. The pedal's screen and physical knobs follow it, so
        without this the UI can show block B while a knob still turns block A.
        """
        return self._write_command(
            lambda: {102: _write_tx_id(), 100: 78, 101: {98: block_index}},
            f"select_block({block_index})",
        )

    def _require_write_session(self) -> WriteSession:
        if self._write_session is None or self._read_since_write:
            self.write_connect()
        return self._write_session  # type: ignore[return-value]

    def __enter__(self) -> "PodGo":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.disconnect()
