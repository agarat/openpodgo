# Spec 16 — Audit fixes

Status: ✅ resolved (checked on a POD Go, firmware 2.50, on Linux).

The app now follows one rule: **what is on screen, what is in the pedal's edit
buffer and what Save stores are the same thing**, and the user is told when the
pedal refuses something.

## Protocol facts learned

| Op / event | Meaning |
|---|---|
| op 4 `{107: setlist, 108: slot, 101: 2}` (read channel) | Reads a **stored** preset without loading it, ~0.6 s. An empty slot answers with no result. |
| op 20 `{107: setlist, 108: slot}` | Loads a preset. Answers `103: 1`; event `105: 8` `{106: {107, 108}}` follows in ~15 ms. |
| op 41 `{98: block, 59: bool}` | Bypass. The pedal also updates the block's footswitch entry (state and auto LED color) and the current snapshot. |
| op 40 (model) | The pedal drops every **parameter** controller of the block and keeps its bypass footswitch. |
| op 88 `{92: index}` | Snapshot. Events 42 and 46 follow. |
| op 21 (chain dump) | Echoed as events 34/31 closed by a 21, before the end report (`105: 20`), ~0.2 s after it, or not at all. |
| event `105: 22` `{118: id, 119: value}` | Any global setting. Id 16 is the tempo, id 28 the active slot. |
| body key 12 | 128 MD5 strings, one per IR slot: `irUuidTable` in a `.pgp` (keys `"000"`..`"127"`). |

- The pedal drops the write and event channels after ~4 s without hearing from
  them, so `PodGo._exclusive` feeds them after each read.
- The pedal does not work out the auto LED color from a chain dump: the dump has
  to carry it (`editor.AUTO_LED_COLORS`; no exception in 256 presets).
- Rarely (3 times in about 25 loads) the pedal reports a preset as loaded and then still
  answers with the previous one. The cause is not known. `MainWindow._load_slot`
  checks the active slot and asks again; if the load fails, Save stays blocked
  until the pedal has been read.
- A `.pgp` has no order for the entries of a switch or the list of controllers, so
  an imported preset can differ from the original in those internal numbers only.

## Behaviour

- Save goes to the slot the loaded preset came from, whatever folder the list
  shows. After a refused write it sends the whole preset first, and does not save
  if that is refused too.
- Undo and redo are sent to the pedal.
- Preset, snapshot and bypass changes go over USB; the app no longer uses MIDI
  (`midi.py` stays for `tools/` and scripts).
- Import checks the file (POD Go preset, known models) and asks before replacing a
  stored preset. The looper cannot be imported or exported.
- Exporting a setlist does not change the loaded preset.
- Unplugging the pedal stops the reader; any other error is reported without
  leaving the "connected" state.

## Removed

The dormant "edited preset" detection of spec 06 (object 14 checksums). If it is
wanted again, compare op 4 with object 22 instead.
