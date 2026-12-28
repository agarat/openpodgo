# openpodgo

**An open-source editor for the [Line 6 POD Go](https://line6.com/podgo/) on Linux and macOS** — a community clone of *POD Go Edit*.

openpodgo talks to the pedal over the Helix/HX family's USB **vendor protocol**
(bulk transfers + presets in MessagePack), reverse-engineered by the community
and adapted to the POD Go (`0e41:4247`). It runs on Linux and macOS.

## Screenshots

With the neutral icons it ships with (see [Icons & artwork](#icons--artwork)).

**Editing a block**
![Main window: preset list, signal chain and the parameters of a block](/docs/img/main-window.png)

**Choosing a model**
![Model selection: categories and models for the block](/docs/img/model-selection.png)

**Footswitch and pedal assignments**
![Bypass / Control panel: the block is assigned to FS4](/docs/img/footswitch-assign.png)

> ⚠️ **Unofficial.** This project is not affiliated with, endorsed by, or
> supported by Yamaha Guitar Group / Line 6. Use at your own risk. See
> [Disclaimer](#disclaimer).

---

## What it does

- **USB protocol layer**, validated against a real POD Go (`0e41:4247`):
  device open, session handshake, streaming and parsing of all 128 presets
  (MessagePack), reading the active preset, and writing parameters / block
  reordering back to the pedal via the vendor protocol.
- **Preset librarian** — browse the Factory and User setlists; recall a preset
  with a click.
- **Visual chain editor** (PySide6, dark theme) — signal-flow view, block
  inspector, model swapping, parameter editing, bypass/controller assignment,
  snapshots, and bidirectional live-sync (changes on the pedal update the UI).
- **`.pgp` import/export** compatible with the POD Go Edit / CustomTone format,
  and export of a whole setlist to a `.zip` of `.pgp` files.
- **MIDI** helpers for scripts (the app itself only uses USB): program change,
  setlist select, snapshots, footswitches, tap — over ALSA (`amidi`) on Linux and
  over CoreMIDI on macOS.

## What it does **not** do (yet) / limits

- **It is unofficial and reverse-engineered.** A firmware update can change the
  protocol and break things. Developed on POD Go firmware v2.00 to v2.01 and
  checked on **v2.50**; other versions are untested.
- **No proprietary assets are bundled.** Out of the box the UI uses neutral
  placeholder icons. To get the real artwork you copy it in yourself — see
  [Icons & artwork](#icons--artwork).
- **Linux and macOS only.** Windows is untested.
- Some features are work-in-progress; see [`docs/specs/00-roadmap.md`](docs/specs/00-roadmap.md).
- **Back up your presets.** Writing to hardware always carries risk.

## Requirements

- Linux **or** macOS, Python **3.10+**
- A POD Go connected over USB
- **libusb-1.0** (Linux: `libusb-1.0-0`; macOS: `brew install libusb`)
- For the UI: a Qt-capable desktop (PySide6 is installed via the `ui` extra)

## Download

Prebuilt tarballs are attached to each GitHub Release:

- **Latest (nightly build of the trunk):** the rolling `latest` pre-release always
  tracks the freshest commit on `main`.
- **Stable:** numbered releases (`X.Y.Z`) cut from the trunk.

Grab `openpodgo-<ver>.tar.gz` from
[Releases](https://github.com/agarat/openpodgo/releases) and install it:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install "openpodgo-<ver>.tar.gz[ui]"     # includes the UI
```

For USB access without sudo on Linux, see "Platform setup" below (macOS needs
no extra step beyond libusb).

## Install

```bash
git clone https://github.com/agarat/openpodgo.git
cd openpodgo
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev,ui]'     # library + tests + UI
```

### Platform setup

openpodgo picks the right components for the OS it runs on
(`src/openpodgo/platform_support.py`); only the USB/MIDI plumbing differs.

**Linux** — allow USB access without sudo:

```bash
sudo cp 99-podgo.rules /etc/udev/rules.d/99-podgo.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
# then reconnect the POD Go
```

The app does not need MIDI. Only the MIDI helpers (`openpodgo.midi`) use `amidi`
(`sudo apt install alsa-utils`).

**macOS** — install libusb if it is not already available: 

```bash
brew install libusb
```

No udev rules or MIDI setup. macOS grants a USB device to a
single process, so close POD Go Edit (or any DAW using the pedal) before
connecting. If you have an Apple Silicon Mac, an old Homebrew path is handled
automatically — openpodgo picks the libusb build that actually loads.

## Run

```bash
python -m openpodgo.app        # or: openpodgo   (launches the UI)
```

- **Click a preset** to load it on the pedal.
- **Click a block** to edit it, **double-click** it to turn it on or off, and
  **drag** it to move it. *Models* changes the model; *FS* (or `Ctrl+B`) opens the
  footswitch and pedal assignments.
- You hear every change right away, but it is only kept when you **save** (disk
  icon). Save writes to the slot the loaded preset came from.
- **Importing** a `.pgp` replaces the preset stored in the slot, after asking you.
- The looper block cannot be imported or exported yet.

## Icons & artwork

openpodgo ships **no** Line 6 / POD Go Edit artwork. Without it, the UI falls
back to neutral placeholder icons (fully usable). To get the real model
thumbnails, category icons and logos, copy the `res/` folder from an existing
**POD Go Edit** installation into the repository root:

| OS        | POD Go Edit resources folder |
|-----------|------------------------------|
| Windows   | `C:\Program Files (x86)\Line6\POD Go Edit\res` |
| macOS     | inside the `POD Go Edit.app` bundle (`.../Contents/.../res`) |

```bash
# from the repo root, with <SRC> = the res folder above
cp -r "<SRC>" ./res
```

The app picks it up automatically on the next launch — real icons replace the
placeholders. `res/` is git-ignored and is **never** redistributed by this
project; it stays on your machine.

## A note on the model catalog

The app ships `src/openpodgo/data/{models,controls,icon_map}.json`: factual
id → name → parameter-range mappings needed to interpret presets. These are
*derived* from the official POD Go Edit resources (they are data, not artwork or
code). They let openpodgo work out of the box; `tools/build_catalog.py` can
regenerate them from your own POD Go Edit installation.

## Development

```bash
python -m pytest                       # offline test suite (no pedal needed)
```

The suite runs entirely offline against small, sanitized fixtures under
`tests/fixtures/`. In a fresh clone (no proprietary resources present) it runs
more than 400 tests; a few are skipped because they need the official POD Go
Edit resources or your own USB captures locally.

RE / hardware tools live in `tools/` (they talk to a real pedal — close the app
first, since only one process can claim the vendor interface):

```bash
python tools/probe.py                  # open, handshake, list presets
python tools/capture.py --label "..."  # labeled capture for RE
```

## Project structure

- `src/openpodgo/` — the library: `usb_transport`, `session`, `packets`,
  `preset`, `l6helix`, `catalog`, `device`, `editor`, `midi` (with the
  per-OS backends `midi_alsa` / `midi_coremidi` behind `platform_support`),
  and `ui/`.
- `tools/` — reverse-engineering / validation scripts (run against a real pedal).
- `docs/` — `protocol.md` and the numbered RE `specs/`.
- `tests/` — offline test suite and sanitized fixtures.

## Contributing

Issues and pull requests are welcome. The project is documented **in English**;
the reverse-engineering knowledge lives in `docs/`. If you own a POD Go, the
most valuable contributions are captures/validation against firmware versions
other than v2.50. Please don't commit proprietary Line 6 assets or personal
device backups.

## Acknowledgements

Built on the community's reverse-engineering of the Helix/HX USB protocol:

- [**openhx**](https://github.com/allansomensi/openhx) (MIT) — the protocol
  templates were ported from its HX Stomp XL documentation and adapted to POD Go.
- [**helix_usb**](https://github.com/kempline/helix_usb) (MIT) — early Helix/HX
  USB reverse-engineering.

See [`NOTICE`](NOTICE) for details. No code or docs from those projects are
redistributed here.

## Disclaimer

This is an independent, unofficial project. It is not affiliated with, endorsed
by, or supported by Yamaha Guitar Group / Line 6. "Line 6", "POD Go", "POD Go
Edit" and "Helix" are trademarks of their respective owners, used here only to
describe interoperability. No official assets, manuals, or fonts are
distributed. Interacting with your hardware is at your own risk.

## License

OpenPODGo is released under the MIT License.
