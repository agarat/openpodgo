# Spec 15 — Write latency

Status: ✅ resolved (measured on a POD Go, firmware 2.50).

| Action | Before | After |
|---|---|---|
| Move or change a block (op 21) | 4.0–4.6 s | ~0.4 s |
| Parameter change while live sync runs | up to ~200 ms, freezing the window | ~3 ms (12 ms at most) |
| First change after a few seconds idle | ~0.4 s, or 1.6 s for a block | same as any other |
| First change after selecting a block | ~0.5 s (refused twice, reconnect) | ~3 ms |

## Causes

1. **The write cursor counted the wrong bytes.** The cursor in our frames is the
   number of bytes *received* from the pedal on that channel. We added the size
   of the request. For `set_param` both are 31 bytes, so it worked; for
   `select_block` they are 19 and 17, so the next command was refused.
2. **Padding was declared as content.** The last fragment of a chain dump is
   padded to 4 bytes. The pedal counts the length declared in the header, so
   after a dump with padding it ignored every command until a new handshake.
3. **Fixed waits in the chain dump**: 80 ms per fragment, a handshake whose first
   attempt timed out (2 s) and three follow-up commands without an answer.
4. **The event poll held the transport lock for up to 200 ms** waiting for a
   keepalive answer, and parameter writes run on the UI thread.
5. **No keepalive on the write channel.** The pedal drops it in less than 4 s of
   silence, so the first command after a pause needed a new handshake.

## Fix

- The cursor advances by the size of each framed reply; `rewind_to` is gone.
- Each fragment waits for the pedal to confirm the bytes sent so far (cursor of
  its `cmd=0x08` acks) instead of a fixed time.
- The pedal reports the end of a background operation as an event,
  `{105: 20, 106: {102: tx, 103: 0}}` (~0.4 s after an op 21).
  `write_chain_blob` waits for it. A test that sent commands right after a dump
  left the pedal unresponsive until it was power cycled; the exact trigger was
  not isolated.
- `poll_event` also sends the write channel's keepalive every second, like POD Go
  Edit.
- The poll reads for 10 ms and sends its keepalive every 200 ms. Events read by
  another operation are kept in `UsbTransport.events` instead of being lost.
