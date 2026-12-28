"""Offline integration tests: verifies the complete write pipeline.

Uses real fixtures, simulates the transport layer with a mock, and verifies
that all pieces (packets → session → device → editor) fit together.
"""

from __future__ import annotations

import threading
from pathlib import Path

import msgpack
import pytest

from openpodgo import l6helix, packets
from openpodgo.device import PodGo
from openpodgo.editor import PresetEditor
from openpodgo.session import Session, WriteSession
from openpodgo.usb_transport import TransportError

CAPS = Path(__file__).parent / "fixtures"

#: Stands in for UsbTransport's reentrant lock in the mocks below.
_FAKE_LOCK = threading.RLock()


class MockTransport:
    """Mock transport that captures requests and returns pre-set responses."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.responses: list[bytes] = []
        self._ri = 0
        # send_write drains until timeout; in mock we count reads per
        # send_write and stop after 3 (ack+echo+ack).
        self._reads_this_call = 0

    def request(self, pkt: bytes, timeout_ms: int = 2000) -> bytes:
        self.sent.append(pkt)
        self._reads_this_call = 0
        return self.read(timeout_ms)

    def write(self, pkt: bytes, timeout_ms: int = 2000) -> int:
        self.sent.append(pkt)
        self._reads_this_call = 0
        return len(pkt)

    def read(self, timeout_ms: int = 2000) -> bytes:
        self._reads_this_call += 1
        if self._reads_this_call > 3:
            raise TransportError("drained (mock)")
        if self._ri >= len(self.responses):
            raise TransportError("no more mock responses")
        resp = self.responses[self._ri]
        self._ri += 1
        return resp

    #: Same reentrant lock contract as UsbTransport (see WriteSession).
    @property
    def lock(self):
        return _FAKE_LOCK

    def open(self):
        return None

    def drain(self) -> None:
        pass

    def close(self) -> None:
        pass


def _write_resp_from(payload: dict, seq: int = 0x06) -> bytes:
    """Creates a successful mock response for a write packet.

    build_vendor_write uses fixed src/dst (WRITE_SRC, WRITE_DST); the
    mock response uses src=0x03ED and dst=0x1080 (inverted).

    NOTE: we can't pass custom src/dst to build_vendor_write
    because it has fixed src/dst. This function produces a generic
    packet that decode_open_body can read; the address is ignored in
    decoding.
    """
    return packets.build_vendor_write(
        payload, seq=seq, cmd=0x04,
    )


def _ok_resp(seq: int = 0x06) -> bytes:
    return _write_resp_from({102: 1001, 103: 0}, seq=seq)


def _make_pod_with_mock() -> tuple[PodGo, MockTransport]:
    """PodGo with mock transport (no real USB), open session and write session."""
    t = MockTransport()
    pod = PodGo()
    pod._transport = t
    pod._session = Session(t)
    pod._session._open = True
    ws = WriteSession(t)
    ws._open = True
    ws._seq = 0x06
    pod._write_session = ws
    return pod, t


# --- packet → session pipeline ---


def test_ok_resp_validation():
    """_ok_resp must have 103=0 (success)."""
    resp = _ok_resp()
    body = packets.decode_open_body(resp)
    assert body[103] == 0


# --- editor → blob pipeline ---


def test_editor_modify_and_to_blob():
    """Edits a parameter, serializes to blob, and verifies the change
    survives the round-trip."""
    cap = CAPS / "spec02_knob.bin"
    preset = l6helix.parse_blob(l6helix.extract_blob(cap.read_bytes()))
    ed = PresetEditor(preset)

    # Tube Drive (slot 2), Drive (param idx 0) a 50%
    ed.set_param(2, 0, 0.5)
    blob = ed.to_blob()
    back = l6helix.parse_blob(blob)
    assert back.chain[2].params[0] == pytest.approx(0.5)


def test_block_index_from_editor():
    """Controls block_index() from editor."""
    cap = CAPS / "spec02_knob.bin"
    blob = l6helix.extract_blob(cap.read_bytes())
    ed = PresetEditor(l6helix.parse_blob(blob))
    # Raw index in DSP_CHAIN (INPUT at raw 0): block_index(slot) = slot + 1.
    assert ed.block_index(0) == 1
    assert ed.block_index(2) == 3
    with pytest.raises(ValueError, match="empty"):
        ed.block_index(9)


# --- write session ---


def test_write_handshake_sends_four_packets():
    """WriteSession.handshake() sends exactly 4 packets in order."""
    t = MockTransport()
    t.responses = [b"ok"] * 4
    ws = WriteSession(t)
    ws.handshake()
    assert len(t.sent) == 4
    assert t.sent[0] == WriteSession.WRITE_HANDSHAKE
    assert t.sent[1] == WriteSession.WRITE_OPEN_1
    assert t.sent[2] == WriteSession.WRITE_CHUNK_1
    assert t.sent[3] == WriteSession.WRITE_OPEN_2


def test_write_session_seq_avanza():
    t = MockTransport()
    ws = WriteSession(t)
    assert ws.seq == 0x00
    ws.advance_seq()
    assert ws.seq == 0x01
    assert ws.advance_seq() == 0x01


def _framed_resp(body_len: int) -> bytes:
    r = bytearray(16 + 8 + body_len)
    r[16:20] = bytes((0x00, 0x00, 0x06, 0x00))
    r[20:22] = body_len.to_bytes(2, "little")
    return bytes(r)


def test_write_session_handshake_initializes_cursor():
    """After handshake, cursor = cursor of WRITE_OPEN_2 + advance of its
    response (the device already sent object 76)."""
    t = MockTransport()
    t.responses = [b"ok", b"ok", b"ok", _framed_resp(74)]
    ws = WriteSession(t)
    ws.handshake()
    # WRITE_OPEN_2 carries cursor 0x1009; framed response body_len=74 → +82.
    assert ws.cursor == 0x1009 + 8 + 74


def test_write_session_send_write_drains_and_returns_echo():
    """send_write sends ONE command at the current cursor, advances the cursor by the
    size of the reply, and drains all responses returning the framed echo
    (the one carrying the status)."""
    t = MockTransport()
    ack = b"\x00" * 16
    echo = _ok_resp()  # framed (subheader 01 00 06 00) with status
    t.responses = [ack, echo, ack]  # after these, MockTransport.read raises TransportError
    ws = WriteSession(t)
    ws._open = True
    ws._cursor = 0x105B
    ws._seq = 0x06
    resp = ws.send_write({102: 1, 100: 30, 101: {98: 3, 29: True, 26: 0, 28: 0, 119: 1.0}})
    assert len(t.sent) == 1            # un solo comando enviado
    assert t.sent[0][11] == 0x04       # cmd set_param
    assert t.sent[0][12:16] == (0x105B).to_bytes(4, "little")  # al cursor actual
    assert resp == echo                # returns the framed echo, not the acks
    body_len = int.from_bytes(echo[20:22], "little")
    assert ws.cursor == 0x105B + 8 + body_len   # cursor advanced by the reply


# --- write packet construction ---


def test_decode_open_body_accepts_write_response_subheader():
    """decode_open_body must accept subheader 00 00 06 00 (real device response).

    Write channel responses use 00 00 (not 01 00) in bytes 16-17.
    Without this fix, _write_ok always returns False against the real pedal.
    """
    body = msgpack.packb({102: 1001, 103: 0}, use_single_float=True)
    # Build a packet with RESPONSE subheader (00 00 06 00)
    pkt = bytearray(24 + len(body))
    pkt[0] = 16 + len(body)
    pkt[3] = 0x18
    pkt[4] = 0xED; pkt[5] = 0x03   # src = 0x03ED (write channel device→host)
    pkt[6] = 0x80; pkt[7] = 0x10   # dst = 0x1080
    pkt[16:20] = bytes([0x00, 0x00, 0x06, 0x00])    # subheader de respuesta
    pkt[20:22] = len(body).to_bytes(2, "little")
    pkt[24:24 + len(body)] = body

    result = packets.decode_open_body(bytes(pkt))
    assert result is not None, "decode_open_body rejects subheader 00 00 (write response)"
    assert result[103] == 0


def test_write_handshake_calls_drain_before_sending():
    """WriteSession.handshake() must call drain() to flush residual keepalives."""
    class TrackingTransport(MockTransport):
        def __init__(self):
            super().__init__()
            self.drain_calls = 0
        def drain(self, timeout_ms: int = 50) -> int:
            self.drain_calls += 1
            return 0

    t = TrackingTransport()
    t.responses = [b"ok"] * 4
    ws = WriteSession(t)
    ws.handshake()
    assert t.drain_calls >= 1, "WriteSession.handshake() did not call transport.drain()"


def test_session_handshake_resends_packets_when_session_open():
    """handshake() always sends the 5 packets — the device requires them
    before each operation, even if the session was already open.

    After the first handshake of a connection the magic is also PRIMED (spec 13):
    the pedal drops the next magic, so it is sent once more, unanswered, before
    the real sequence.
    """
    t = MockTransport()
    t.responses = [b"ok"] * 20
    s = Session(t)
    s.handshake()
    n = len(t.sent)                       # 5 packets: a fresh session is answered at once
    assert s._handshaken

    s.handshake()
    assert len(t.sent) == n + 6           # 5 + the priming magic
    assert t.sent[n] == packets.HANDSHAKE_SEQUENCE[0]   # the prime comes first
    assert t.sent[n + 1] == packets.HANDSHAKE_SEQUENCE[0]  # then the real sequence
    assert s.is_open


def test_pod_write_connect_opens_write_channel():
    """write_connect() must leave _write_session open."""
    t2 = MockTransport()
    pod2 = PodGo()
    pod2._transport = t2
    pod2._session = Session(t2)
    pod2._session._open = True
    t2.responses = [b"ok"] * 4   # 4 packets of the WriteSession handshake
    pod2.write_connect()
    assert pod2._write_session is not None
    assert pod2._write_session.is_open


def test_set_param_opens_write_session_automatically():
    """set_param lazily opens write_connect if the write session isn't open."""
    t = MockTransport()
    pod = PodGo()
    pod._transport = t
    pod._session = Session(t)
    pod._session._open = True
    # No write_session — must open on its own at the first set_param.
    # 4 handshake + (ack + echo + ack) that send_write drains.
    t.responses = [b"ok"] * 4 + [b"\x00" * 16, _ok_resp(), b"\x00" * 16]

    assert pod.set_param(block_index=0, param_idx=0, value=0.5) is True

    assert pod._write_session is not None
    assert pod._write_session.is_open


def test_set_param_encodes_param_idx():
    """device.set_param must send param_idx (26) on the wire, not hardcode 0."""
    pod, t = _make_pod_with_mock()
    # send_write drains: ack + echo (with status) + ack.
    t.responses = [b"\x00" * 16, _ok_resp(), b"\x00" * 16]

    assert pod.set_param(block_index=3, param_idx=2, value=0.7) is True

    # The set_param command is the first (and only) packet sent by send_write.
    body = packets.decode_open_body(t.sent[0])
    assert body[101][28] == 2   # param_idx goes in key 28 (NOT 26)
    assert body[101][26] == 0   # key 26 constant 0 (verified against pedal)
    assert body[101][98] == 3   # correct block_index
    assert body[101][119] == pytest.approx(0.7, abs=1e-4)


def test_set_param_preserves_the_wire_type():
    """k119 keeps the parameter's MessagePack type.

    Verified live: the pedal ACKs with `103: 255` and applies nothing when the
    type does not match (int parameter written as `8.0`, float parameter
    written as `1`), so the value must travel typed instead of float()-ed.
    """
    pod, t = _make_pod_with_mock()
    t.responses = [b"\x00" * 16, _ok_resp(), b"\x00" * 16]
    assert pod.set_param(block_index=7, param_idx=0, value=8) is True
    sent = packets.decode_open_body(t.sent[0])[101][119]
    assert isinstance(sent, int) and not isinstance(sent, bool) and sent == 8

    pod, t = _make_pod_with_mock()
    t.responses = [b"\x00" * 16, _ok_resp(), b"\x00" * 16]
    assert pod.set_param(block_index=7, param_idx=2, value=1.5) is True
    sent = packets.decode_open_body(t.sent[0])[101][119]
    assert isinstance(sent, float) and sent == pytest.approx(1.5)


def test_select_block_sends_op78_with_the_block_index():
    """Spec 12: POD Go Edit selects a block with op 78, {101: {98: block}}."""
    pod, t = _make_pod_with_mock()
    t.responses = [b"\x00" * 16, _ok_resp(), b"\x00" * 16]

    assert pod.select_block(7) is True

    body = packets.decode_open_body(t.sent[0])
    assert body[100] == 78
    assert body[101] == {98: 7}


def test_device_change_preset():
    """Op 20 on the write channel; ``103: 1`` means accepted, in progress."""
    pod, t = _make_pod_with_mock()
    echo = msgpack.packb({102: 1006, 103: 1, 104: None})
    t.responses = [
        b"\x00" * 16 + b"\x00\x00\x06\x00" + len(echo).to_bytes(4, "little") + echo
    ]

    assert pod.change_preset(setlist=1, slot=7) is True

    sent = t.sent[0]
    assert sent[4:8].hex() == "8010ed03"
    body = packets.decode_open_body(sent)
    assert body[100] == 20 and body[101] == {107: 1, 108: 7}


# --- write drain: stop at our own echo (per-write cost) ---


class ScriptedTransport:
    """Transport that returns scripted IN frames and counts reads."""

    def __init__(self, frames: list[bytes]) -> None:
        self.frames = list(frames)
        self.reads = 0
        self.written: list[bytes] = []

    @property
    def lock(self):
        return _FAKE_LOCK

    def write(self, pkt: bytes, timeout_ms: int = 2000) -> int:
        self.written.append(pkt)
        return len(pkt)

    def read(self, timeout_ms: int = 2000) -> bytes:
        self.reads += 1
        if not self.frames:
            raise TransportError("Operation timed out")
        return self.frames.pop(0)


def _echo(tx_id: int, status: int = 0) -> bytes:
    """Framed write response (the frame that carries the status)."""
    return packets.build_vendor_write(
        {102: tx_id, 103: status, 104: {}}, seq=0x06
    )


def _ack() -> bytes:
    """16 B ack: no status, no tx id (what the pedal sends ~100-250 ms later)."""
    return b"\x00" * 16


def test_send_write_returns_at_its_own_echo_without_waiting_for_acks():
    """The trailing acks cost one 250 ms timeout each: stop at OUR echo.

    Measured live: the echo arrives in ~2 ms and the acks 100-250 ms later, so
    draining them made every parameter write take ~420 ms.
    """
    t = ScriptedTransport([_ack(), _echo(4242), _ack()])
    ws = WriteSession(t)
    ws._seq = 0x06

    resp = ws.send_write({102: 4242, 100: 30, 101: {28: 0, 119: 0.5}})

    assert packets.decode_open_body(resp)[102] == 4242
    assert t.reads == 2  # stale ack + our echo; the trailing ack is not awaited


def test_send_write_skips_a_stale_echo_from_a_previous_command():
    """A leftover framed echo of another command must not be taken as status."""
    t = ScriptedTransport([_echo(1111, status=255), _echo(4242, status=0)])
    ws = WriteSession(t)
    ws._seq = 0x06

    resp = ws.send_write({102: 4242, 100: 30, 101: {28: 0, 119: 0.5}})

    body = packets.decode_open_body(resp)
    assert body[102] == 4242 and body[103] == 0
    assert t.reads == 2


def test_send_write_without_echo_drains_until_the_timeout():
    """No echo (op that does not answer with one): fall back to a full drain."""
    t = ScriptedTransport([_ack(), _ack()])
    ws = WriteSession(t)
    ws._seq = 0x06

    assert ws.send_write({100: 30, 101: {}}) == b""
    assert t.reads == 3  # the two acks + the read that times out


# --- the write channel cursor counts what the pedal sends (spec 14) ---


def _refused_resp() -> bytes:
    return _write_resp_from({102: 1001, 103: 255, 104: {111: -3}})


def test_cursor_advances_by_the_reply_not_by_the_request():
    """Captured live: `select_block` sends 19 bytes and gets 17. Counting the
    request made the pedal refuse the command after every selection."""
    t = ScriptedTransport([_echo(4242)])
    ws = WriteSession(t)
    ws._cursor = 0x105B

    echo = ws.send_write({102: 4242, 100: 78, 101: {98: 6, 1: "longer request"}})

    assert ws.cursor == 0x105B + 8 + int.from_bytes(echo[20:22], "little")


def test_refused_write_is_retried_once_on_a_fresh_channel():
    pod, t = _make_pod_with_mock()
    connects = []

    def reconnect():
        connects.append(1)
        pod._read_since_write = False

    pod.write_connect = reconnect
    ack = b"\x00" * 16
    refused = [ack, _refused_resp(), ack]
    t.responses = refused + [ack, _ok_resp(), ack]
    assert pod.select_block(6) is True
    assert len(t.sent) == 2 and connects == [1]

    t.responses += refused * 2
    assert pod.select_block(6) is False
    assert len(t.sent) == 4


def test_handshake_recovers_when_the_pedal_answers_the_priming_magic(monkeypatch):
    """After a write with the event channel open the pedal answers the priming
    magic and drops the real one: priming on every retry never recovered."""
    from openpodgo import session as session_mod
    from openpodgo.usb_transport import TransportError

    monkeypatch.setattr(session_mod.time, "sleep", lambda _s: None)

    class Pedal(MockTransport):
        magics = 0

        def write(self, *_args, **_kwargs):
            self.magics += 1  # answered: the next magic is dropped

        def request(self, pkt, *args, **kwargs):
            if pkt == packets.HANDSHAKE_SEQUENCE[0]:
                if self.magics:
                    self.magics = 0
                    raise TransportError("timeout")
            return b"\x00" * 16

    s = session_mod.Session(Pedal())
    s._handshaken = True
    s.handshake()
    assert s.is_open


class _Events:
    """Event session whose polls return scripted (opcode, data) batches."""

    def __init__(self, *batches):
        self.batches = list(batches)

    def poll(self):
        batch = self.batches.pop(0) if self.batches else []
        return [
            b"\x00" * 24 + msgpack.packb({105: op, 106: data}) for op, data in batch
        ]


def _held(pod):
    return [packets.decode_event_body(f)[105] for f in pod._held_events]


def test_chain_dump_drops_its_own_echoes_and_keeps_the_rest():
    pod, _t = _make_pod_with_mock()
    pod._event_session = _Events(
        [(34, {}), (30, {})], [(31, {}), (21, None), (20, {102: 7, 103: 0}), (21, None)]
    )
    assert pod._wait_applied(7) is True
    # 30: a knob turned meanwhile; the last 21 came after our dump had finished
    assert _held(pod) == [30, 21]


def test_chain_dump_echo_can_come_after_the_report():
    pod, _t = _make_pod_with_mock()
    pod._event_session = _Events([(20, {102: 7, 103: 0})], [(31, {})], [(21, None)])
    assert pod._wait_applied(7) is True
    assert _held(pod) == [] and not pod._event_session.batches


def test_chain_dump_without_echo_does_not_wait_the_whole_timeout():
    import time

    pod, _t = _make_pod_with_mock()
    pod.ECHO_TIMEOUT_S = 0.01
    pod._event_session = _Events([(20, {102: 7, 103: 0})])
    start = time.monotonic()
    assert pod._wait_applied(7) is True
    assert time.monotonic() - start < 1


def test_reads_keep_the_other_channels_alive():
    from types import SimpleNamespace

    pod, _t = _make_pod_with_mock()
    alive = []
    pod._write_session = SimpleNamespace(keepalive=lambda: alive.append(1))
    pod._event_session = _Events([(30, {})])
    assert pod._exclusive(lambda: "data") == "data"
    assert alive and _held(pod) == [30]


def test_change_preset_waits_until_it_is_loaded(monkeypatch):
    pod, t = _make_pod_with_mock()
    t.responses = [_write_resp_from({102: 1, 103: 1, 104: None})]
    pod._event_session = _Events(
        [], [(20, {102: 1, 103: 0}), (8, {106: {107: 1, 108: 7}})], [(30, {})]
    )
    assert pod.change_preset(1, 7) is True
    assert _held(pod) == [20]  # the "loaded" event is ours: nobody re-reads for it


def test_set_bypass_sends_op41():
    pod, t = _make_pod_with_mock()
    t.responses = [b"\x00" * 16, _ok_resp(), b"\x00" * 16]
    assert pod.set_bypass(3, True) is True
    body = packets.decode_open_body(t.sent[0])
    assert body[100] == 41 and body[101] == {98: 3, 59: True}
