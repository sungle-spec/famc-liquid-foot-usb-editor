"""Device workers must retain their document and exact outgoing payloads."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox


@pytest.fixture
def win(monkeypatch, tmp_path):
    import lfeditor.ui.app as module
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(module, "QSettings", lambda *a: QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat))
    window = module.MainWindow()
    window.load_factory("Factory_Defaults12.syx", "12")
    window._test_app = app
    return window


def test_busy_document_rejects_replacement_and_edits(win, monkeypatch):
    original = win.dump
    baseline = dict(win._baseline)
    before = win.dump.to_bytes() if hasattr(win.dump, "to_bytes") else [f.to_bytes() for f in win.dump.frames]
    win._set_busy(True, "working")
    try:
        assert not win.tabs.isEnabled()
        assert not win.qlist.isEnabled()
        assert not win.act_clear.isEnabled()
        assert all(not a.isEnabled() for a in win.menuBar().actions())
        # A nonexistent filename also verifies the guard precedes parsing/dialogs.
        win.load("/does/not/exist.syx")
        win.load_factory("Factory_DefaultsPro.syx", "Pro")
        win.paste_record()
        win.clear_record()
        win.clear_labels(9, "labels")
        win.import_records("presets", "Presets")
        win.open_quick_prog()
        win.open_reorder()
        assert win.dump is original
        assert win._baseline == baseline
        after = win.dump.to_bytes() if hasattr(win.dump, "to_bytes") else [f.to_bytes() for f in win.dump.frames]
        assert after == before
    finally:
        win._set_busy(False)
    assert win.tabs.isEnabled()
    assert win.qlist.isEnabled()
    assert win.act_clear.isEnabled()
    assert not win.act_paste.isEnabled()  # retain pre-existing disabled state


@pytest.mark.parametrize("path", ["edits", "all", "record"])
def test_write_dispatch_snapshots_frames_and_baselines_exact_payload(win, monkeypatch, path):
    win.transport = object()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    frame = next(f for f in win.dump.frames if f.type == 1)
    frame.values[0] ^= 1
    expected = frame.to_bytes()
    queued = []
    monkeypatch.setattr(win, "_run_device", lambda fn, ok, *a, **k: queued.append((fn, ok)))
    monkeypatch.setattr(win, "_send_all", lambda frames, emit: (frames, []))
    try:
        if path == "edits":
            win.push_to_device()
        elif path == "all":
            win.push_all_to_device()
        else:
            win.transfer("to", 1, 0)
        assert len(queued) == 1
        # Simulate a mutation after dispatch, before the worker serializes frames.
        frame.values[0] ^= 2
        fn, ok = queued[0]
        result = fn(None)
        sent = next(f for f in result[0] if f.type == 1 and f.rec_num == frame.rec_num)
        assert sent is not frame
        assert sent.to_bytes() == expected
        ok(result)
        assert win._baseline[(frame.type, frame.rec_num)] == expected
        assert frame in win._changed_writable()
    finally:
        win.transport = None


@pytest.mark.parametrize("worker_fails", [False, True])
def test_worker_callback_failure_restores_controls_and_reports_error(win, monkeypatch, worker_fails):
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _w, title, message: errors.append((title, message)))
    def work():
        if worker_fails:
            raise ValueError("worker failed")
        return 1
    def on_ok(_result):
        assert win._device_busy
        assert not win.tabs.isEnabled()
        raise ValueError("callback failed")
    win._run_device(work, on_ok, "working", "Transfer failed")
    assert win._task.wait(3000)
    win._test_app.processEvents()
    assert errors == [("Transfer failed", "worker failed" if worker_fails else "callback failed")]
    assert not win._device_busy
    assert win.tabs.isEnabled()
    assert win.progress_bar.isHidden()
    assert win.act_connect.isEnabled()


@pytest.mark.parametrize("path", ["full", "type", "record"])
def test_device_read_keeps_bytes_between_frames(win, monkeypatch, path):
    """From LF+ swaps frame objects; bytes preserved from the opened file must survive it."""
    from lfeditor.codec import Dump
    raw = win.dump.to_bytes()
    split = raw.index(0xF7) + 1
    data = raw[:split] + b"\x01\x02" + raw[split:]
    win.dump = Dump.from_bytes(data)
    win._rebind_tabs()
    win.transport = object()
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    queued = []
    monkeypatch.setattr(win, "_run_device", lambda fn, ok, *a, **k: queued.append(ok))
    first = win.dump.frames[0]
    try:
        if path == "full":
            win.pull_from_device()
        else:
            win.transfer("from" if path == "record" else "all_from", first.type, 0)
        queued[0](Dump.from_bytes(raw))
        assert win.dump.frames[0] is not first
        assert win.dump.to_bytes() == data
    finally:
        win.transport = None


@pytest.mark.parametrize("path", ["full", "type", "record"])
@pytest.mark.parametrize("edited, device_differs, expected", [
    (False, False, False), (False, True, True), (True, False, True), (True, True, True)])
def test_device_read_never_hides_unsaved_changes(win, monkeypatch, path, edited, device_differs, expected):
    """From LF+ must not mark edits as saved, nor drop edits to unread records from To LF+."""
    from lfeditor.codec import Dump
    win._dirty = False
    win._update_title()
    win.transport = object()
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    queued = []
    monkeypatch.setattr(win, "_run_device", lambda fn, ok, *a, **k: queued.append(ok))
    song = win.dump.records(2)[0]
    device = Dump.from_bytes(song.frame.to_bytes())
    if device_differs:
        device.frames[0].values[0] ^= 1
    preset = win.dump.records(1)[5].frame
    if edited:
        preset.values[0] ^= 1
        win.mark_dirty()
    try:
        if path == "full":
            win.pull_from_device()
        else:
            win.transfer("from" if path == "record" else "all_from", 2, 0)
        queued[0](device)
        assert win.dump.records(2)[0].frame.to_bytes() == device.frames[0].to_bytes()
        assert win._dirty is expected
        assert ("•" in win.windowTitle()) is expected
        assert win._changed_writable() == ([preset] if edited else [])
    finally:
        win.transport = None


@pytest.mark.parametrize("handshake_raises", [False, True])
def test_failed_connection_closes_candidate_transport(win, monkeypatch, handshake_raises):
    from lfeditor import comms

    closed = []
    port = SimpleNamespace(close=lambda: closed.append(True))
    messages = []
    monkeypatch.setattr(comms, "find_serial_ports", lambda: [SimpleNamespace(name="fake")])
    monkeypatch.setattr(comms, "SerialTransport", lambda _name: port)
    monkeypatch.setattr(QMessageBox, "critical", lambda _w, title, _msg: messages.append(title))
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, title, _msg: messages.append(title))

    def handshake(transport, _model):
        assert transport is port
        if handshake_raises:
            raise OSError("port disappeared")
        return b""

    monkeypatch.setattr(comms, "connect", handshake)
    win.connect_device()
    assert win._task.wait(3000)
    win._test_app.processEvents()
    assert closed == [True]
    assert messages == ["Connect failed" if handshake_raises else "Connect"]
    assert win.transport is None
    assert win.act_connect.isEnabled()


def test_disconnect_failure_releases_session_and_allows_close(win, monkeypatch):
    from PySide6.QtGui import QCloseEvent

    closed = []
    errors = []

    def send(_data):
        raise OSError("port disappeared")

    win.transport = SimpleNamespace(send=send, close=lambda: closed.append(True))
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _title, msg: errors.append(msg))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    event = QCloseEvent()
    win.closeEvent(event)
    assert event.isAccepted()
    assert closed == [True]
    assert errors == ["port disappeared"]
    assert win.transport is None
    assert win.act_connect.text() == "Connect"


@pytest.mark.parametrize("scoped", [False, True])
def test_device_read_marks_file_dirty_and_preserves_unread_edits(win, monkeypatch, tmp_path, scoped):
    from lfeditor import comms
    from lfeditor.codec import Dump

    target, edited = [f for f in win.dump.frames if f.type == 1][:2]
    data = target.to_bytes() + b"\x01\x02" + edited.to_bytes()
    win.dump = Dump.from_bytes(data)
    target, edited = win.dump.frames
    win._snapshot_baseline()
    edited.values[0] ^= 1
    # The file can be up to date while the device still has a pending edit.
    win.path = str(tmp_path / "backup.syx")
    win.save_file()
    assert not win._dirty
    received = deepcopy(target)
    received.values[0] ^= 1
    win.transport = object()
    monkeypatch.setattr(comms, "pull_dump", lambda *_a, **_k: Dump(frames=[received]))
    monkeypatch.setattr(QMessageBox, "information", lambda *_: None)
    try:
        if scoped:
            win.transfer("from", 1, 0)
        else:
            win.pull_from_device()
        assert win._task.wait(3000)
        win._test_app.processEvents()
    finally:
        win.transport = None
    assert win._dirty
    assert win._changed_writable() == [edited]
    assert win.dump.to_bytes() == received.to_bytes() + b"\x01\x02" + edited.to_bytes()
