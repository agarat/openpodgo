"""What the window sends to the pedal, and what it does when the pedal says no."""

import copy
import json
import os
import time
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from openpodgo import editor, l6helix  # noqa: E402
from openpodgo.ui.main_window import MainWindow  # noqa: E402
from openpodgo.usb_transport import TransportError  # noqa: E402

CAPS = Path(__file__).parent / "fixtures"


class Pedal:
    connected = True

    def __init__(self):
        self.calls = []
        self.refuse = set()
        self.fail = set()
        self.loaded = (1, 20)
        self.pre = l6helix.parse_blob(
            l6helix.extract_blob((CAPS / "spec02_knob.bin").read_bytes())
        )

    def __getattr__(self, name):
        def call(*args, **_kwargs):
            self.calls.append((name, *args))
            if name in self.fail:
                raise TransportError("no answer")
            return name not in self.refuse
        return call

    def names(self):
        return [c[0] for c in self.calls]

    def change_preset(self, setlist, slot):
        self.calls.append(("change_preset", setlist, slot))
        self.loaded = (setlist, slot)
        return True

    def active_state(self):
        setlist, slot = self.loaded
        return types.SimpleNamespace(setlist=setlist, slot=slot, name=f"p{slot}")

    def active_preset(self):
        return copy.deepcopy(self.pre)

    def list_presets(self, _setlist):
        return _rows()

    def read_preset(self, _setlist, slot):
        if slot == 1:
            raise TransportError("no answer")
        return None if slot == 2 else self.active_preset()


def _rows():
    return [types.SimpleNamespace(slot=i, name=f"p{i}") for i in range(4)]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def boxes(monkeypatch):
    shown = []
    for kind in ("information", "warning", "question"):
        monkeypatch.setattr(
            QMessageBox, kind,
            lambda *a, _k=kind: shown.append((_k, a[2])) or QMessageBox.Yes,
        )
    return shown


def _settle(app, win):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        app.processEvents()
        if not win._workers and not win._chain_reread_timer.isActive():
            return
        time.sleep(0.002)
    raise AssertionError("the window is still busy")


@pytest.fixture
def win(app, boxes):
    win = MainWindow(autoconnect=False)
    win.device = Pedal()
    win._notification_reader = types.SimpleNamespace(
        pause=lambda: None, resume=lambda: None, stop=lambda: None,
        wait=lambda _ms: None,
    )
    win._on_connected(
        ("", ["Factory", "User"], 1, _rows(), win.device.active_state(),
         win.device.active_preset())
    )
    win.device.calls.clear()
    yield win
    _settle(app, win)


def _slot(win, model_id):
    chain = win.editor_view.editor.preset.chain
    return next(i for i, b in enumerate(chain) if b and b.model_id == model_id)


def _saves(win):
    return [c[1:3] for c in win.device.calls if c[0] == "save_preset"]


def test_save_goes_where_the_loaded_preset_came_from(app, win):
    win.device.loaded = (0, 3)  # changed on the pedal, the list stays on User
    win._on_device_event({"type": "preset_loaded", "data": {}})
    _settle(app, win)
    assert win.librarian.loaded is None  # row 3 of User is another preset
    win._save_to_pedal()
    _settle(app, win)
    assert _saves(win) == [(0, 3)]
    assert "write_chain_blob" not in win.device.names()  # in sync: nothing to resend


def test_folder_click_while_busy_does_not_change_the_target(app, win):
    win._workers.add(busy := object())
    win.librarian._folder_clicked(0)
    win._workers.discard(busy)
    assert [b.isChecked() for b in win.librarian.folder_buttons] == [False, True]
    win._activate_preset(2)
    _settle(app, win)
    assert ("change_preset", 1, 2) in win.device.calls


def test_browsing_another_folder_keeps_the_save_target(app, win):
    win.librarian._folder_clicked(0)
    _settle(app, win)
    assert win._setlist == 0 and win.librarian.loaded is None
    win._save_to_pedal()
    _settle(app, win)
    assert _saves(win) == [(1, 20)]


@pytest.mark.parametrize("refused", [False, True])
def test_after_a_refused_value_save_resends_everything_or_does_not_save(
    app, win, refused
):
    view = win.editor_view
    view.select_slot(_slot(win, 366))
    win.device.refuse = {"set_param"} | ({"write_chain_blob"} if refused else set())
    view.inspector.rows[0].set_value(0.37)
    win._save_to_pedal()  # the value is still queued: it goes first
    _settle(app, win)
    names = win.device.names()
    assert names.index("set_param") < names.index("write_chain_blob")
    assert _saves(win) == ([] if refused else [(1, 20)])
    assert view.modified is refused
    assert ("NOT saved" in win.statusBar().currentMessage()) is refused


def test_undo_reaches_the_pedal(app, win):
    before = win.editor_view.editor.to_blob()
    win.editor_view.move_block(0, 1)
    _settle(app, win)
    win.editor_view.undo()
    _settle(app, win)
    dumps = [c[1] for c in win.device.calls if c[0] == "write_chain_blob"]
    assert len(dumps) == 2 and dumps[1] == before != dumps[0]


def test_bypass_uses_its_own_command(app, win):
    ed = win.editor_view.editor
    slot = _slot(win, 366)
    new = not ed.preset.chain[slot].enabled
    win.editor_view.toggle_bypass(slot)
    assert win.device.calls == [("set_bypass", ed.block_index(slot), new)]


def test_snapshot_change_keeps_the_unsaved_mark(app, win):
    view = win.editor_view
    view.toggle_bypass(_slot(win, 366))
    view._snapshot_clicked(1)
    assert ("set_snapshot", 1) in win.device.calls
    old = view.editor
    for _ in range(2):  # the pedal sends two events
        win._on_device_event({"type": "snapshot", "data": {"snapshot": 1}})
    _settle(app, win)
    assert view.editor is not old and view.modified


def test_refused_model_is_reported_and_the_real_block_comes_back(app, win, boxes):
    slot = _slot(win, 366)
    win.device.refuse = {"set_model"}
    win.editor_view.apply_model(slot, "HD2_DistTriangleFuzzMono")
    assert boxes == [("warning", "The pedal did not accept the model.")]
    _settle(app, win)
    assert win.editor_view.editor.preset.chain[slot].model_id == 366


def test_one_failed_operation_is_not_a_disconnection(app, win):
    win.device.fail = {"write_chain_blob"}
    win.editor_view.move_block(0, 1)
    _settle(app, win)
    assert win.librarian.list.count() == 4
    assert "no answer" in win.statusBar().currentMessage()
    win._on_pedal_lost()
    assert win.librarian.list.count() == 0


def test_input_changes_made_on_the_pedal_are_kept(app, win):
    ed = win.editor_view.editor
    win._on_param_from_device(ed.io_block_index("input"), 1, -40.0)
    assert ed.io_values("input")[1] == -40.0 and win.editor_view.modified


def test_a_preset_the_pedal_did_not_load_is_asked_for_again(app, win):
    real, asked = win.device.change_preset, []

    def flaky(setlist, slot):
        asked.append(slot)
        return True if len(asked) == 1 else real(setlist, slot)

    win.device.change_preset = flaky
    win._activate_preset(2)
    _settle(app, win)
    assert asked == [2, 2] and win._loaded == (1, 2)


def test_failed_load_does_not_leave_save_on_the_old_slot(app, win):
    def changes_then_fails(setlist, slot):
        win.device.loaded = (setlist, slot)
        raise TransportError("no answer")

    win.device.change_preset = changes_then_fails
    win._activate_preset(2)
    while win._loaded == (1, 20):
        app.processEvents()
    win._save_to_pedal()  # before the pedal is read again
    assert not _saves(win)
    _settle(app, win)
    assert win._loaded == (1, 2)  # what the pedal really has
    win._save_to_pedal()
    _settle(app, win)
    assert _saves(win) == [(1, 2)]


# --- import / export ---


def _choose(monkeypatch, path):
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(path), ""))


def test_import_writes_saves_and_loads(app, win, boxes, monkeypatch, preset_a):
    _choose(monkeypatch, preset_a)
    win._import_preset_to(3)
    _settle(app, win)
    want = editor.PresetEditor.from_pgp(json.loads(preset_a.read_text()))
    sent = next(c[1] for c in win.device.calls if c[0] == "write_chain_blob")
    assert sent == want.to_blob()
    assert win.device.names()[:3] == ["write_chain_blob", "save_preset", "change_preset"]
    assert _saves(win) == [(1, 3)] and win._loaded == (1, 3)
    assert boxes[0][0] == "question" and "User 01D" in boxes[0][1]


@pytest.mark.parametrize("text", [
    "[1]", "{", '{"hello": 1}', '{"data": {"device": 2162692}}',
    '{"data": {"device": 2162695, "tone": {"dsp0": {"input": {}, "output": {},'
    ' "block0": {"@model": "HD2_Nope"}}}}}',
])
def test_import_of_a_bad_file_touches_nothing(
    app, win, boxes, monkeypatch, tmp_path, text
):
    path = tmp_path / "x.pgp"
    path.write_text(text)
    _choose(monkeypatch, path)
    shown = win.editor_view.editor
    win._import_preset_to(3)
    assert [b[0] for b in boxes] == ["warning"]
    assert not win.device.calls and win.editor_view.editor is shown


def test_import_can_be_declined(app, win, monkeypatch, preset_a):
    _choose(monkeypatch, preset_a)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.No)
    win._import_preset_to(3)
    assert not win.device.calls


def test_import_not_accepted_is_not_saved(app, win, boxes, monkeypatch, preset_a):
    _choose(monkeypatch, preset_a)
    win.device.refuse = {"write_chain_blob"}
    win._import_preset_to(3)
    _settle(app, win)
    assert not _saves(win) and boxes[-1][0] == "warning"


def test_export_reads_without_loading(app, win):
    presets, skipped = win._read_setlist(1, win.librarian.names(), lambda: False)
    assert [(text, name) for text, name, _pgp in presets] == [("01A", "p0"), ("01D", "p3")]
    assert len(skipped) == 1 and skipped[0].startswith("01B p1")  # 01C is empty
    assert "change_preset" not in win.device.names()


def test_export_zip_write_error_is_shown(app, win, boxes, monkeypatch):
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *a: ("/nonexistent/x.zip", "")
    )
    win._export_setlist_zip()
    _settle(app, win)
    assert boxes[-1][0] == "warning" and "Could not write the file" in boxes[-1][1]
    assert win.librarian.list.count() == 4
