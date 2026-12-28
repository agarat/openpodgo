"""openpodgo main window, modeled on POD Go Edit: a single window with the
Librarian (setlists + presets) on the left and the active-preset editor
(Signal Flow + Inspector) on the right.

Every USB operation runs in a Worker (one job at a time, by design of the
vendor protocol). The single writes that take a few ms (a parameter, a bypass, a
model, the block focus) are sent directly.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QSplitter,
    QStatusBar,
)

from .. import l6helix, platform_support
from ..device import PodGo
from ..editor import PresetEditor, UnknownModelError
from ..notifications import NotificationReader
from ..preset import save_presets_zip
from ..session import SessionError
from ..usb_transport import DeviceGoneError, TransportError
from .editor import EditorView
from .librarian import LibrarianPanel
from .theme import apply_dark_theme

log = logging.getLogger(__name__)

class Worker(QThread):
    """Runs a function (that touches USB) off the UI thread."""

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn) -> None:
        super().__init__()
        self._fn = fn

    def run(self) -> None:
        try:
            self.done.emit(self._fn())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class MainWindow(QMainWindow):
    _export_progress = Signal(int, str)  # presets done, current slot

    def __init__(self, autoconnect: bool = True) -> None:
        super().__init__()
        self.setWindowTitle("openpodgo")
        self.resize(1280, 720)

        self.device = PodGo()
        #: (setlist, slot) of the preset loaded on the pedal: where Save writes.
        self._loaded: tuple[int, int] | None = None
        #: Setlist shown in the Librarian; may not be that of the loaded preset.
        self._setlist = 0
        #: A write was refused or lost, so the pedal does not hold what the
        #: editor shows: Save has to send the whole preset first.
        self._out_of_sync = False
        self.setlists: list[str] = []
        self._info = ""
        self._workers: set[Worker] = set()  # live refs until finished
        self._notification_reader: NotificationReader | None = None
        #: The next re-read is of the SAME preset (reorder, assignment or
        #: snapshot change): it must preserve selection + ● (#2/#4).
        self._chain_reread_pending = False
        #: Target slot of the reorder (key 76 of the notification), to select
        #: the moved block after the re-read. None if unknown.
        self._chain_reread_to_slot: int | None = None
        #: A reorder done ON the pedal arrives as a burst of ~8 notifications
        #: (op 49 {75,76}); this timer coalesces the burst into ONE re-read
        #: ~500 ms after the last event.
        self._chain_reread_timer = QTimer(self)
        self._chain_reread_timer.setSingleShot(True)
        self._chain_reread_timer.timeout.connect(self._open_editor)
        #: A chain write (op 21) requested while a worker was in flight: it is
        #: flushed when the worker finishes instead of being dropped (issue #2,
        #: e.g. two quick bypass toggles).
        self._chain_write_pending = False
        #: Block the user selected while a USB read was in flight: the pedal is
        #: told when that read finishes (a write during a stream is refused).
        self._pending_block_select: int | None = None

        self._build_ui()
        self._build_menu()
        if autoconnect:
            self._start_connect()
        else:
            self.librarian.set_offline(True)

    # --- construction ---

    def _build_ui(self) -> None:
        self.librarian = LibrarianPanel()
        self.librarian.setlist_changed.connect(self._on_setlist_changed)
        self.librarian.preset_activated.connect(self._activate_preset)
        self.librarian.refresh_requested.connect(self._reload_presets)
        self.librarian.reconnect_requested.connect(lambda: self._start_connect())
        self.librarian.import_requested.connect(self._import_preset_to)

        self.editor_view = EditorView()
        self.editor_view.setEnabled(False)  # until a preset is loaded
        self.editor_view.reread_requested.connect(self._reread)
        self.editor_view.save_requested.connect(self._save_to_pedal)
        self.editor_view.bypass_changed.connect(self._write_bypass)
        self.editor_view.model_changed.connect(self._write_model)
        self.editor_view.snapshot_selected.connect(self._on_snapshot)
        self.editor_view.chain_write_requested.connect(self._write_chain_to_pedal)
        self.editor_view.write_failed.connect(self._on_write_failed)
        self.editor_view.block_selected.connect(self._on_block_selected)
        self.editor_view.prev_requested.connect(lambda: self._step_preset(-1))
        self.editor_view.next_requested.connect(lambda: self._step_preset(+1))

        splitter = QSplitter()
        splitter.addWidget(self.librarian)
        splitter.addWidget(self.editor_view)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([240, 1040])
        self.setCentralWidget(splitter)
        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("Not connected")

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        act_import = QAction("&Import preset…", self)
        act_import.triggered.connect(self._import_preset)
        file_menu.addAction(act_import)
        act_export = QAction("&Export preset…", self)
        act_export.triggered.connect(self._export_preset)
        file_menu.addAction(act_export)
        act_export_zip = QAction("Export setlist as .&zip…", self)
        act_export_zip.triggered.connect(self._export_setlist_zip)
        file_menu.addAction(act_export_zip)
        file_menu.addSeparator()
        act_quit = QAction("&Quit", self)
        # QuitRole moves this item into the application menu on macOS.
        act_quit.setMenuRole(QAction.QuitRole)
        act_quit.setShortcut(QKeySequence("Ctrl+Q"))
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        m = self.menuBar().addMenu("&Device")
        act_reload = QAction("&Refresh presets", self)
        act_reload.triggered.connect(self._reload_presets)
        m.addAction(act_reload)

    # --- connection ---

    def _start_connect(self) -> None:
        if self._workers:
            return
        self.statusBar().showMessage("Connecting to the POD Go and reading presets…")
        self._stop_notification_reader()

        # Connection + setlists + presets + active preset in ONE job, to avoid
        # overlapping two threads on the same USB device.
        def job():
            self.device.disconnect()  # a previous connection, if any
            info = self.device.connect()
            self.device.write_connect()
            # Setlists + presets of the current setlist in ONE handshake (each
            # operation costs a full session, see spec 13).
            state = self.device.active_state()
            setlists, presets = self.device.list_presets_and_setlists(state.setlist)
            setlists = setlists or ["Factory", "User"]
            current = (
                state.setlist
                if state.setlist < len(setlists)
                else next(
                    (i for i, n in enumerate(setlists) if n.lower() == "user"),
                    0,
                )
            )
            pre = self.device.active_preset()
            # The event channel is opened last, right before starting the
            # reader, to minimize the un-polled window (best-effort).
            try:
                self.device.open_event_channel()
            except Exception as exc:  # noqa: BLE001 — live sync is best-effort
                log.warning("Could not open the event channel (live sync off): %s", exc)
            return info, setlists, current, presets, state, pre

        self._run(job, self._on_connected, self._on_failed)

    def _on_connected(self, result) -> None:
        info, setlists, current, presets, state, pre = result
        self._info = info
        self.setlists = setlists
        self._setlist = current
        self.librarian.set_offline(False)
        self.librarian.set_setlists(setlists, current)
        self.librarian.set_presets(presets)
        self._show_preset(state, pre)
        self._status(f"{len(presets)} presets")
        self._start_notification_reader()

    def _start_notification_reader(self) -> None:
        """Start the pedal's notification reader (live sync)."""
        if self._notification_reader is not None:
            return
        if self.device._event_session is None:
            log.info("Event channel not available: live sync disabled")
            return
        reader = NotificationReader(self.device.poll_event)
        reader.event.connect(self._on_device_event)
        reader.lost.connect(self._on_pedal_lost)
        self._notification_reader = reader
        reader.resume()
        reader.start()
        log.info("NotificationReader started (live sync active)")

    def _stop_notification_reader(self) -> None:
        if self._notification_reader is not None:
            self._notification_reader.stop()
            self._notification_reader.wait(1000)
            self._notification_reader = None

    def _on_pedal_lost(self) -> None:
        self._stop_notification_reader()
        self._on_failed("the pedal was disconnected")

    def _on_operation_failed(self, msg: str) -> None:
        """One operation failed; the pedal is still there as far as we know
        (the notification reader reports it when it is not)."""
        log.warning("Pedal operation failed: %s", msg)
        self.librarian.check_folder(self._setlist)
        if self._notification_reader is None:
            self._on_failed(msg)
        else:
            self.statusBar().showMessage(f"Could not complete it — {msg}. Try again.")

    def _on_failed(self, msg: str) -> None:
        # No modal (the app must be usable without a pedal): offline state in the
        # Librarian + detail in the status bar. The advice under it is the
        # platform's (udev on Linux, libusb/exclusive access on macOS).
        self.librarian.set_offline(True)
        self.statusBar().showMessage(
            f"Not connected — {msg} · Is the pedal on? {platform_support.usb_hint()}."
        )

    def _on_write_failed(self, msg: str) -> None:
        """A parameter written from the editor was not accepted by the pedal."""
        log.warning("Write to the pedal failed: %s", msg)
        self._out_of_sync = True
        self.statusBar().showMessage(f"Not written to the pedal — {msg}")

    def _on_block_selected(self, selection) -> None:
        """Tell the pedal which block the user is editing (op 78).

        The pedal has its own edit focus: its screen and physical knobs act on
        the block it has selected. `device.select_block` sends the same packet
        POD Go Edit sends when a block is clicked in its chain (RE from a USBPcap
        capture, see `docs/specs/12-block-focus.md`), so a knob turn follows the
        app instead of staying on the previous block.
        """
        ed = self.editor_view.editor
        if ed is None or self.device is None or not self.device.connected:
            return
        try:
            block_index = (
                ed.io_block_index(selection)
                if isinstance(selection, str)
                else ed.block_index(selection)
            )
        except (ValueError, IndexError) as exc:
            log.debug("cannot select %r on the pedal: %s", selection, exc)
            return
        if self._workers:
            # A read operation holds the USB endpoint for its whole stream (it
            # is one critical section, spec 14): sending the selection now would
            # block the UI thread for up to a second, so it waits for the worker.
            self._pending_block_select = block_index
            return
        self._select_block_on_pedal(block_index)

    def _select_block_on_pedal(self, block_index: int) -> None:
        try:
            if not self.device.select_block(block_index):
                log.warning("the pedal did not select block %d", block_index)
            else:
                log.debug("pedal selected block %d", block_index)
        except Exception as exc:  # noqa: BLE001 — focus sync is best effort
            log.warning("select_block(%d) failed: %s", block_index, exc)

    def _flush_pending_block_select(self) -> None:
        """Send a selection that was postponed by an in-flight read (newest wins)."""
        block_index, self._pending_block_select = self._pending_block_select, None
        if block_index is not None and self.device is not None and self.device.connected:
            self._select_block_on_pedal(block_index)

    # --- setlists/presets ---

    def _on_setlist_changed(self, setlist: int) -> None:
        if self._workers:  # the list on screen is still the previous one
            self.librarian.check_folder(self._setlist)
            self.statusBar().showMessage("Busy with the pedal: try again")
            return
        self._load_presets(setlist)

    def _reload_presets(self) -> None:
        self._load_presets(self._setlist)

    def _load_presets(self, setlist: int) -> None:
        if self._workers:
            return  # a USB operation is already in progress
        name = (
            self.setlists[setlist]
            if setlist < len(self.setlists)
            else str(setlist)
        )
        self.statusBar().showMessage(f"Reading presets from “{name}”…")
        self._run(
            lambda: self.device.list_presets(setlist),
            lambda presets: self._on_presets(setlist, presets),
        )

    def _on_presets(self, setlist: int, presets) -> None:
        self._setlist = setlist
        self.librarian.check_folder(setlist)
        self.librarian.set_presets(presets)
        self._mark_loaded()
        self._status(f"{len(presets)} presets")

    def _mark_loaded(self) -> None:
        """Mark the loaded preset in the list, if the list is of its setlist."""
        setlist, slot = self._loaded or (None, None)
        self.librarian.set_loaded(slot if setlist == self._setlist else None)

    # --- loading a preset (click / ▴▾) ---

    def _activate_preset(self, position: int, setlist: int | None = None) -> None:
        if self._workers:
            return
        if self.editor_view.modified and not self._confirm_discard():
            return
        # A deliberate preset change is NOT a re-read of the same preset: a
        # pending one must not make this load inherit its state (#2/#4).
        self._cancel_reread()
        setlist = self._setlist if setlist is None else setlist
        self.statusBar().showMessage("Loading preset on the pedal…")
        self._run(lambda: self._load_slot(setlist, position),
                  self._on_preset_loaded, self._on_load_failed)

    def _load_slot(self, setlist: int, slot: int):
        """Load a preset on the pedal and read it: (state, preset). Worker thread."""
        for _ in range(2):
            if not self.device.change_preset(setlist, slot):
                raise RuntimeError("the pedal refused the preset change")
            state = self.device.active_state()
            if (state.setlist, state.slot) == (setlist, slot):
                return state, self.device.active_preset()
            # Seen live, rarely: reported as loaded, but still on the old one.
            log.warning("the pedal is on %s, not on %s",
                        (state.setlist, state.slot), (setlist, slot))
        raise RuntimeError("the pedal did not load the preset")

    def _on_load_failed(self, msg: str) -> None:
        """The pedal may hold any preset now: no Save until it is read again."""
        self._on_operation_failed(msg)
        self._loaded = None
        self._mark_loaded()
        self._open_editor()

    def _on_preset_loaded(self, result) -> None:
        self._show_preset(*result)

    def _step_preset(self, delta: int) -> None:
        if self._loaded is None:
            return
        setlist, slot = self._loaded
        if 0 <= slot + delta <= 127:
            self._activate_preset(slot + delta, setlist)

    def _confirm_discard(self) -> bool:
        answer = QMessageBox.question(
            self,
            "Unsaved changes",
            "The current preset has unsaved changes that will be lost when "
            "loading another preset. Continue?",
        )
        return answer == QMessageBox.Yes

    # --- active-preset editor ---

    def _reread(self) -> None:
        """Re-read the SAME preset: its unsaved edits are still on the pedal."""
        self._chain_reread_pending = True
        self._open_editor()

    def _cancel_reread(self) -> None:
        self._chain_reread_timer.stop()
        self._chain_reread_pending = False
        self._chain_reread_to_slot = None

    def _open_editor(self) -> None:
        """Re-read the active preset from the pedal (objects 23 + 22)."""
        if self._workers:
            # Not lost: retried when the in-flight worker is released.
            self._chain_reread_timer.start(500)
            return
        self.statusBar().showMessage("Reading the active preset…")
        self._run(
            lambda: (self.device.active_state(), self.device.active_preset()),
            self._on_preset_loaded,
        )

    def _show_preset(self, state, pre) -> None:
        self.editor_view.setEnabled(True)
        self.editor_view.device = self.device
        loaded = (state.setlist, state.slot)
        keep = self._chain_reread_pending and self._loaded in (None, loaded)
        self._loaded = loaded
        self._mark_loaded()
        self._out_of_sync = False
        self.editor_view.set_preset(
            PresetEditor(pre),
            state.name,
            self._slot_text(state.slot),
            keep_state=keep,
        )
        if keep and self._chain_reread_to_slot is not None:
            # select exactly the moved block (#4), not just preserve.
            self.editor_view.select_slot(self._chain_reread_to_slot)
        self._cancel_reread()
        # A chain write queued against the previous editor must not dump the
        # freshly loaded preset (nobody edited it).
        self._chain_write_pending = False
        self._status(f"“{state.name}” ({self._slot_text(state.slot)})")

    @staticmethod
    def _slot_text(position: int) -> str:
        return f"{position // 4 + 1:02d}{'ABCD'[position % 4]}"

    def _on_snapshot(self, n: int) -> None:
        """Change the snapshot; the pedal's event then triggers the re-read."""
        ed = self.editor_view.editor
        if self._workers:
            self.editor_view.show_snapshot(ed.preset.current_snapshot)
            self.statusBar().showMessage("Busy with the pedal: try again")
            return
        self.editor_view.inspector.edit.flush_writes()
        try:
            ok = self.device.set_snapshot(n)
        except (TransportError, SessionError, RuntimeError) as exc:
            log.warning("set_snapshot(%d) failed: %s", n, exc)
            ok = False
        if not ok:
            self.editor_view.show_snapshot(ed.preset.current_snapshot)
            self.statusBar().showMessage("The pedal did not change the snapshot")
        elif self._notification_reader is None:
            self._reread()

    # --- import/export ---

    def _import_preset_to(self, slot: int, setlist: int | None = None) -> None:
        """Import a .pgp over the target slot: write it to the pedal, save, load."""
        if self._workers:
            return
        if self.editor_view.modified and not self._confirm_discard():
            return
        imported = self.editor_view._import_dialog()
        if imported is None:
            return
        ed, name = imported
        setlist = self._setlist if setlist is None else setlist
        where = self._slot_text(slot)
        if setlist < len(self.setlists):
            where = f"{self.setlists[setlist]} {where}"
        answer = QMessageBox.question(
            self, "Import preset",
            f"“{name}” will replace the preset stored in {where}. Continue?",
        )
        if answer != QMessageBox.Yes:
            return
        self._cancel_reread()
        blob = ed.to_blob()
        self.statusBar().showMessage(f"Importing preset to {where}…")

        def job():
            # save_preset stores the pedal's edit buffer: load the preset there first.
            if not self.device.write_chain_blob(blob):
                raise RuntimeError("the pedal did not accept it; nothing was saved")
            if not self.device.save_preset(setlist, slot, name):
                raise RuntimeError("the pedal did not save it")
            return self._load_slot(setlist, slot)

        def on_done(result):
            if setlist == self._setlist:
                self.librarian.rename(slot, name)
            self._show_preset(*result)
            self._status(f"Imported to {where} ✓")

        def on_failed(msg: str) -> None:
            QMessageBox.warning(
                self, "Import preset", f"Could not import the preset:\n{msg}"
            )
            self._on_load_failed(msg)

        self._run(job, on_done, on_failed)

    def _import_preset(self) -> None:
        """Import .pgp from the File menu into the currently loaded slot."""
        if self._loaded is None:
            self.statusBar().showMessage(
                "No preset loaded: select a slot first"
            )
            return
        setlist, slot = self._loaded
        self._import_preset_to(slot, setlist)

    def _export_preset(self) -> None:
        """Export .pgp from the File menu."""
        self.editor_view._export_dialog()

    def _read_setlist(self, setlist: int, names, cancelled) -> tuple[list, list]:
        """Read the stored presets as .pgp: ([(slot text, name, pgp)], [skipped]).

        They are read without loading them on the pedal. Empty slots are left
        out; one that cannot be read is reported.
        """
        presets, skipped = [], []
        for slot, name in enumerate(names):
            if cancelled():
                break
            text = self._slot_text(slot)
            self._export_progress.emit(slot, text)
            try:
                pre = self.device.read_preset(setlist, slot)
                if pre is not None:
                    presets.append((text, name, PresetEditor(pre).to_pgp(name)))
            except DeviceGoneError:
                raise
            except (UnknownModelError, TransportError, SessionError, ValueError) as exc:
                skipped.append(f"{text} {name}: {exc}")
        return presets, skipped

    def _export_setlist_zip(self) -> None:
        """Export every preset of the current setlist to a .zip of .pgp files."""
        if self._workers:
            return
        names = self.librarian.names()
        if not names:
            self.statusBar().showMessage("Exporting a setlist needs the pedal")
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export setlist", f"{self.setlists[self._setlist]}.zip",
            "Zip archive (*.zip)",
        )
        if not path:
            return
        setlist = self._setlist
        cancel = threading.Event()
        progress = QProgressDialog("Reading presets…", "Cancel", 0, len(names), self)
        progress.setWindowTitle("Export setlist")
        progress.setWindowModality(Qt.WindowModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.canceled.connect(cancel.set)

        def on_progress(done: int, text: str) -> None:
            progress.setValue(done)
            progress.setLabelText(f"Reading {text}…")

        def job():
            presets, skipped = self._read_setlist(setlist, names, cancel.is_set)
            error = None
            if not cancel.is_set():
                try:
                    save_presets_zip(presets, path)
                except OSError as exc:  # disk problem, not a lost pedal
                    error = exc
            return presets, skipped, error

        def on_done(result) -> None:
            presets, skipped, error = result
            if cancel.is_set():
                self._status("Export cancelled")
                return
            if error is not None:
                QMessageBox.warning(
                    self, "Export setlist", f"Could not write the file:\n{error}"
                )
                return
            text = f"{len(presets)} presets exported to {Path(path).name}."
            if skipped:
                text += f"\n\n{len(skipped)} NOT exported:\n" + "\n".join(skipped)
            show = QMessageBox.warning if skipped else QMessageBox.information
            show(self, "Export setlist", text)

        def on_finished() -> None:
            self._export_progress.disconnect(on_progress)
            progress.canceled.disconnect(cancel.set)
            progress.close()
            progress.deleteLater()

        self._export_progress.connect(on_progress)
        progress.show()
        self._run(job, on_done).finished.connect(on_finished)

    # --- writing to the pedal ---

    def _save_to_pedal(self) -> None:
        if self._workers:
            self.statusBar().showMessage("Busy with the pedal: NOT saved, try again")
            return
        ed = self.editor_view.editor
        if self._loaded is None or ed is None:
            self.statusBar().showMessage("No preset loaded to save")
            return
        setlist, slot = self._loaded
        name = self.editor_view.preset_name
        self.statusBar().showMessage("Saving preset on the pedal…")
        # Save stores the PEDAL's edit buffer, not ours: send what is still
        # queued and, if some write failed, the whole preset.
        self.editor_view.inspector.edit.flush_writes()
        blob = ed.to_blob() if self._out_of_sync else None

        def job():
            log.info("Saving preset “%s” to setlist=%d slot=%d…", name, setlist, slot)
            if blob is not None and not self.device.write_chain_blob(blob):
                return False
            return self.device.save_preset(setlist, slot, name)

        def on_done(ok: bool) -> None:
            if ok:
                # Saved OK: clears the unsaved-changes indicator (●), so the
                # discard dialog does not pop up when switching presets.
                self._out_of_sync = False
                self.editor_view.mark_saved()
                self._status(
                    f"“{name}” saved to slot {self._slot_text(slot)} ✓"
                )
            else:
                self.statusBar().showMessage("The pedal refused the changes: NOT saved")

        self._run(job, on_done)

    def _write_bypass(self, slot: int, enabled: bool) -> None:
        ed = self.editor_view.editor
        self._write_block(
            lambda: self.device.set_bypass(ed.block_index(slot), enabled),
            "the bypass",
        )

    def _write_model(self, slot: int) -> None:
        ed = self.editor_view.editor
        if not self._write_block(
            lambda: self.device.set_model(
                ed.block_index(slot), ed.preset.chain[slot].model_id
            ),
            "the model",
        ):
            self._reread()  # show the block the pedal really has
            QMessageBox.warning(
                self, "Change model", "The pedal did not accept the model."
            )

    def _write_block(self, write, what: str) -> bool:
        """Send a one-block edit; False if the pedal did not take it."""
        if self._workers:
            self._chain_write_pending = True  # goes with the whole preset
            return True
        try:
            ok = write()
        except (TransportError, SessionError, RuntimeError) as exc:
            log.warning("writing %s failed: %s", what, exc)
            ok = False
        if not ok:
            self._on_write_failed(f"the pedal refused {what}")
        return ok

    def _write_chain_to_pedal(self) -> None:
        """Dump the whole preset to the pedal (op 21): moving or clearing a
        block, assignments, undo. It takes ~0.5 s, so it runs in a Worker."""
        if self._workers:
            self._chain_write_pending = True
            return
        ed = self.editor_view.editor
        if ed is None or self.device is None:
            return
        blob = ed.to_blob()
        self.statusBar().showMessage("Applying change on the pedal…")
        self._out_of_sync = True  # until the pedal confirms

        def on_done(ok: bool) -> None:
            if ok:
                self._out_of_sync = False
                self._status("Change applied on the pedal ✓")
            else:
                self.statusBar().showMessage("Error applying the change on the pedal")

        self._run(lambda: self.device.write_chain_blob(blob), on_done)

    def _flush_pending_chain_write(self) -> None:
        """Run the chain write queued while a worker was busy, if any.

        The blob is taken at run time, so it carries the latest editor state.
        """
        if self._chain_write_pending and not self._workers:
            self._chain_write_pending = False
            self._write_chain_to_pedal()

    # --- live sync: changes coming from the pedal ---

    def _on_device_event(self, ev: dict) -> None:
        """Dispatch a pedal notification to the matching handler."""
        kind = ev.get("type")
        data = ev.get("data", {})
        log.info("Pedal event: %s %s", kind, data)
        if kind == "set_param":
            self._on_param_from_device(
                data.get("block"), data.get("param"), data.get("value"),
                data.get("extra", False),
            )
        elif kind == "bypass_state":
            self._on_bypass_state_from_device(
                data.get("block"), data.get("enabled")
            )
        elif kind == "snapshot":
            # A snapshot change rewrites many params: we re-read the preset.
            # It comes as two events: the timer makes them one re-read.
            self._chain_reread_pending = True
            self._chain_reread_timer.start(50)
        elif kind in ("chain_changed", "assignment_changed"):
            # Done ON the pedal (the device layer drops the echoes of our own
            # dumps), or the pedal's answer to a model change: it does not carry
            # the new state and arrives as a burst, so the timer turns it into a
            # single re-read, which preserves selection + ● (#2/#4).
            self._chain_reread_pending = True
            to_slot = data.get("to_slot")
            if to_slot is not None:
                # last swap of the burst = final target of the moved block.
                self._chain_reread_to_slot = to_slot
            self._chain_reread_timer.start(500)
        elif kind == "preset_loaded":
            self._cancel_reread()
            self._open_editor()
        elif kind == "tempo":
            self.editor_view.toolbar.set_tempo(data.get("value"))

    def _on_param_from_device(self, raw_block, param, value, extra=False) -> None:
        ed = self.editor_view.editor
        if ed is None or raw_block is None or param is None or value is None:
            return
        if self.editor_view.inspector.edit.is_own_echo(raw_block, param, extra, value):
            return  # may be older than what the slider shows now
        slot = ed.slot_from_block_index(raw_block)
        if slot is None:
            for io in ("input", "output"):
                if (raw_block == ed.io_block_index(io)
                        and 0 <= param < len(ed.io_values(io))
                        and ed.io_values(io)[param] != value):
                    ed.set_io_param(io, param, value)
                    self.editor_view.modified = True
                    self.editor_view.refresh()
            return
        chain = ed.preset.chain
        block = chain[slot] if slot < len(chain) else None
        if block is None:
            return
        if extra:
            param += ed.params_node(slot)[l6helix.PARAMS_SNAPSHOTTABLE]
        if not 0 <= param < len(block.params):
            return
        # The echo of our OWN write arrives here too: the value is already what
        # the editor shows, and applying it would open an undo step with no
        # change (the gesture was closed on release).
        if abs(float(block.params[param]) - float(value)) <= 1e-7:
            return
        # No end_gesture: a knob sweep from the pedal (same slot+idx) coalesces
        # into a single undo step, like dragging a slider.
        ed.set_param(slot, param, value)
        self.editor_view.modified = True
        self.editor_view.refresh()

    def _on_bypass_state_from_device(self, raw_block, enabled) -> None:
        """Apply the ABSOLUTE bypass state the pedal reports (op 49).

        Unlike the old toggle (op 39), it carries the explicit `enabled`, so:
        (a) the wah is reflected even if it does not send OP_BYPASS (#6), and
        (b) when the change originated in the app, the pedal echo carries the
        SAME state and the `block.enabled == enabled` guard makes it a no-op (no
        flicker, no undo noise).
        """
        ed = self.editor_view.editor
        if ed is None or raw_block is None or enabled is None:
            return
        slot = ed.slot_from_block_index(raw_block)
        if slot is None:
            return
        chain = ed.preset.chain
        block = chain[slot] if slot < len(chain) else None
        if block is None or block.enabled == enabled:
            return
        ed.set_bypass(slot, enabled)
        self.editor_view.modified = True
        self.editor_view.refresh()

    # --- helpers ---

    def _status(self, tail: str) -> None:
        self.statusBar().showMessage(f"{self._info}  ·  {tail}")

    def _run(self, fn, on_done, on_failed=None) -> Worker:
        # The reader shares the USB: it is paused while a Worker runs and
        # resumed when it finishes (finished fires on success and on failure).
        if self._notification_reader is not None:
            self._notification_reader.pause()
        worker = Worker(fn)
        worker.setParent(self)
        worker.done.connect(on_done)
        worker.failed.connect(on_failed or self._on_operation_failed)

        def _cleanup(w=worker):
            self._workers.discard(w)
            w.deleteLater()
            if self._notification_reader is not None:
                self._notification_reader.resume()
            self._flush_pending_chain_write()
            self._flush_pending_block_select()

        worker.finished.connect(_cleanup)
        self._workers.add(worker)
        worker.start()
        return worker

    def closeEvent(self, event) -> None:
        # Do not let a worker's cleanup flush a queued write during teardown.
        self._chain_write_pending = False
        self._stop_notification_reader()
        for w in list(self._workers):
            if w.isRunning():
                w.wait(3000)
        self.device.disconnect()
        super().closeEvent(event)


def run() -> int:
    import os
    import signal
    level = os.environ.get("PODGO_LOGLEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(relativeCreated)7.0fms %(levelname)s %(name)s: %(message)s",
    )
    # Set before the QApplication exists so the OS uses it (window titles, the
    # macOS menu bar, QMessageBox parents).
    QApplication.setApplicationName("openpodgo")
    QApplication.setApplicationDisplayName("openpodgo")
    # Enable terminal Ctrl+C (SIGINT) to terminate process immediately
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    app = QApplication.instance() or QApplication([])

    apply_dark_theme(app)
    win = MainWindow()
    win.show()
    win.raise_()
    win.activateWindow()
    return app.exec()
