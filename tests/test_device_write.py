"""Offline write API tests: verifies packet construction
without needing a pedal."""

import threading

import pytest

from openpodgo import packets


def test_set_snapshot_builds_correct_packet():
    pkt = packets.build_vendor_write(
        {102: 1018, 100: 88, 101: {92: 2}},
        seq=0xe6, cmd=0x04,
    )
    body = packets.decode_open_body(pkt)
    assert body is not None
    assert body[100] == 88
    assert body[101][92] == 2


def test_set_param_builds_correct_packet():
    # param_idx travels in key 28 (verified against pedal); key 26
    # is constant 0. The capture only showed param 0 (both at 0), ambiguous.
    pkt = packets.build_vendor_write(
        {102: 1010, 100: 30, 101: {98: 3, 29: True, 26: 0, 28: 2, 119: 0.47}},
        seq=0x64, cmd=0x04,
    )
    body = packets.decode_open_body(pkt)
    assert body is not None
    assert body[100] == 30
    assert body[101][28] == 2
    assert body[101][119] == pytest.approx(0.47, abs=1e-6)


def test_save_preset_builds_correct_packet():
    pkt = packets.build_vendor_write(
        {102: 1013, 100: 71, 101: {107: 1, 108: 9, 109: "BassPreset\x00"}},
        seq=0x88, cmd=0x04,
    )
    body = packets.decode_open_body(pkt)
    assert body is not None
    assert body[100] == 71
    assert body[101][109] == "BassPreset\x00"


def test_set_model_builds_correct_packet():
    # RE of change-pedal-from-app.pcapng: op 40, payload {98: block_index,
    # 100: model node {23: no_snapshot_bypass, 25: wire_id, 26: -1}}.
    pkt = packets.build_vendor_write(
        {102: 1013, 100: 40, 101: {98: 5, 100: {23: False, 25: 433, 26: -1}}},
        seq=0x70, cmd=0x04,
    )
    body = packets.decode_open_body(pkt)
    assert body is not None
    assert body[100] == 40
    assert body[101][98] == 5
    assert body[101][100] == {23: False, 25: 433, 26: -1}


def test_write_tx_id_increments():
    from openpodgo.device import _write_tx_id
    a = _write_tx_id()
    b = _write_tx_id()
    assert b == a + 1


class PedalTransport:
    """Pedal side of a large write, as captured live: it confirms the bytes
    DECLARED by each frame and answers the command midway."""

    def __init__(self, base=0x21A, silent_after=None):
        self.lock = threading.RLock()
        self.sent, self.queue = [], []
        self.count, self.silent_after = base, silent_after

    def write(self, pkt):
        self.sent.append(pkt)
        if self.silent_after is not None and len(self.sent) > self.silent_after:
            return
        self.count += int.from_bytes(pkt[0:2], "little") - 8
        if len(self.sent) == 2:
            self.queue.append(_framed_echo({102: 1, 103: 1, 104: None}))
            self.queue.append(self._ack(self.count - 100))  # stale: not enough
        self.queue.append(self._ack(self.count))

    @staticmethod
    def _ack(cursor):
        return bytes.fromhex("08000018ed0380100000") + b"\0\x08" + cursor.to_bytes(4, "little")

    def read(self, timeout_ms=None):
        from openpodgo.usb_transport import TransportError

        if not self.queue:
            raise TransportError("timeout")
        return self.queue.pop(0)


def _large_write(transport, size):
    from openpodgo.session import WriteSession

    ws = WriteSession(transport)
    ws._seq, ws._cursor, ws._sent, ws._open = 0x06, 0x105B, 0x21A, True
    return ws, ws.send_write_chunked({102: 1, 100: 21, 101: {110: b"x" * size}})


@pytest.mark.parametrize("size", [3000, 3001, 3002, 3003])
def test_large_write_leaves_the_channel_in_position(size):
    """The padding of the last fragment is not declared: the pedal counted it
    and ignored every command after a chain write."""
    import msgpack

    t = PedalTransport()
    ws, echo = _large_write(t, size)

    assert packets.decode_open_body(echo)[103] == 1
    assert len(t.sent) > 1 and all(len(f) % 4 == 0 for f in t.sent)
    total = int.from_bytes(t.sent[0][20:24], "little")
    assert t.count == ws._sent == 0x21A + 8 + total
    assert ws.cursor == 0x105B + 8 + int.from_bytes(echo[20:22], "little")
    body = b"".join(f[24:] if i == 0 else f[16:] for i, f in enumerate(t.sent))
    obj = msgpack.unpackb(body[:total], raw=True, strict_map_key=False)
    assert obj[100] == 21 and obj[101][110] == b"x" * size


def test_write_keepalive_keeps_its_rhythm_and_the_sequence(monkeypatch):
    """Captured live: without a keepalive the pedal drops the channel in < 4 s."""
    from openpodgo import session

    now = [100.0]
    monkeypatch.setattr(session.time, "monotonic", lambda: now[0])
    t = PedalTransport()
    ws = session.WriteSession(t)
    ws.keepalive()
    assert t.sent == []  # channel not open yet
    ws._open, ws._seq, ws._cursor = True, 0x06, 0x105B
    for now[0] in (100.0, 100.5, 101.0):
        ws.keepalive()
    assert [(f[9], f[11]) for f in t.sent] == [(6, 0x10), (7, 0x10)]
    assert t.sent[0][4:8] == bytes((0x80, 0x10, 0xED, 0x03))
    assert t.sent[0][12:16] == (0x105B).to_bytes(4, "little")
    assert ws.seq == 0x08


def test_poll_event_sends_the_write_keepalive():
    from types import SimpleNamespace

    from openpodgo.device import PodGo

    pod, beats = PodGo(), []
    pod._event_session = SimpleNamespace(poll=lambda: [])
    pod._write_session = SimpleNamespace(keepalive=lambda: beats.append(1))
    assert pod.poll_event() == [] and beats == [1]


def test_large_write_stops_when_the_pedal_stops_confirming():
    t = PedalTransport(silent_after=2)
    _, echo = _large_write(t, 3000)
    assert echo == b"" and len(t.sent) == 3


def _framed_echo(body_dict: dict) -> bytes:
    """Framed response from the write channel with the given body."""
    import msgpack

    body = msgpack.packb(body_dict)
    pkt = bytearray(24)
    pkt[16:20] = bytes((0x00, 0x00, 0x06, 0x00))
    pkt[20:22] = len(body).to_bytes(2, "little")
    return bytes(pkt) + body


def _event(body: dict) -> bytes:
    import msgpack

    raw = msgpack.packb(body)
    return b"\0" * 20 + len(raw).to_bytes(4, "little") + raw + b"\0\0"


@pytest.mark.parametrize("status, expected", [(0, True), (255, False)])
def test_chain_write_waits_for_the_pedal_and_keeps_the_events(status, expected):
    """The pedal applies the blob in the background and reports the end as an
    event; the rest of the burst still has to reach the UI."""
    from types import SimpleNamespace

    from openpodgo import device

    pod = device.PodGo()
    sent = []
    changed = _event({105: 30, 106: {98: 1, 28: 0, 119: 0.5}})  # a knob
    pending = []

    def chunked(payload):
        sent.append(payload[102])
        pending[:] = [[], [changed], [
            _event({105: 20, 106: {102: payload[102] - 1, 103: 0}}),  # another
            _event({105: 20, 106: {102: payload[102], 103: status}}),
            *([_event({105: 21, 106: None})] if status == 0 else []),
        ]]
        return _framed_echo({102: payload[102], 103: 1, 104: None})

    pod._write_session = SimpleNamespace(
        send_write_chunked=chunked, keepalive=lambda: None
    )
    pod.write_connect = lambda: setattr(pod, "_read_since_write", False)
    pod._event_session = SimpleNamespace(poll=lambda: pending.pop(0) if pending else [])

    assert pod.write_chain_blob(b"l6-helix\0") is expected
    assert len(sent) == (1 if expected else 2)
    assert not pending
    assert pod.poll_event()[0] == changed
    assert pod.poll_event() == []


def test_chain_write_ok_accepts_103_one():
    """op 21 applied responds {103: 1} (≠ set_param, which is 103: 0).

    Validated against change-pedal-order-from-app.pcapng ({102:1017,103:1,104:None})
    and live: the reorder applies and the echo carries 103:1. Before, _write_ok
    required 103==0 → false failure → retry → double application (slowness).
    """
    from openpodgo.device import _chain_write_ok, _write_ok

    applied = _framed_echo({102: 1017, 103: 1, 104: None})
    assert _chain_write_ok(applied) is True       # op 21: 103:1 = applied
    assert _write_ok(applied) is False            # old check rejected it
    assert _chain_write_ok(_framed_echo({103: 0})) is True
    assert _chain_write_ok(_framed_echo({103: 7})) is False  # other value = failure
    assert _chain_write_ok(b"\x00" * 16) is False            # raw ack, no status
