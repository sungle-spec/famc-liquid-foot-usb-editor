"""Desktop open and save regressions using temporary backups."""
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from lfeditor.resources import factory_path
from lfeditor.ui import app as desktop


@pytest.fixture
def win(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    settings = str(tmp_path / "settings.ini")
    monkeypatch.setattr(desktop, "QSettings", lambda *_: QSettings(settings, QSettings.IniFormat))
    window = desktop.MainWindow()
    source = tmp_path / "open.syx"
    source.write_bytes(Path(factory_path("Factory_Defaults12.syx")).read_bytes())
    assert window.load(str(source))
    window._test_app = app
    backup = window._backup_before_overwrite
    monkeypatch.setattr(window, "_backup_before_overwrite",
                        lambda path: backup(path, str(tmp_path / "backups")))
    return window


@pytest.mark.parametrize("recent", [False, True])
def test_open_cancel_keeps_unsaved_document(win, monkeypatch, tmp_path, recent):
    original = win.dump
    original_path = win.path
    win.mark_dirty()
    target = tmp_path / "replacement.syx"
    target.write_bytes(original.to_bytes())
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Cancel)

    if recent:
        win._add_recent_file(str(target))
        win.recent_menu.actions()[0].trigger()
    else:
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(target), ""))
        win.open_file()
        assert not win._recent_files()

    assert win.dump is original and win.path == original_path
    assert win._dirty


def test_invalid_file_does_not_enter_recents_or_reset_factory_state(win, monkeypatch, tmp_path):
    invalid = tmp_path / "invalid.syx"
    invalid.write_bytes(b"unreadable as a backup")
    original = win.dump
    original_path = win.path
    errors = []
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(invalid), ""))
    monkeypatch.setattr(QMessageBox, "critical", lambda _w, title, _msg: errors.append(title))
    win.open_file()
    assert not win._recent_files()
    monkeypatch.setattr("lfeditor.resources.factory_path", lambda _: str(invalid))
    win.load_factory("invalid.syx", "Invalid")
    assert errors == ["Open failed", "Open failed"]
    assert win.dump is original and win.path == original_path
    assert not win._dirty


@pytest.mark.parametrize("save_as", [False, True])
def test_save_failure_keeps_target_and_document_state(win, monkeypatch, tmp_path, save_as):
    original_path = win.path
    target = tmp_path / "existing.syx" if save_as else Path(original_path)
    original = b"previous backup" if save_as else target.read_bytes()
    target.write_bytes(original)
    win.dump.frames[0].values[0] ^= 1
    win.mark_dirty()
    title = win.windowTitle()
    errors = []

    class FailingCommit(desktop.QSaveFile):
        def commit(self):
            self.cancelWriting()
            return super().commit()

    monkeypatch.setattr(desktop, "QSaveFile", FailingCommit)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    monkeypatch.setattr(QMessageBox, "critical", lambda _w, title, _msg: errors.append(title))
    (win.save_as if save_as else win.save_file)()
    assert errors == ["Save failed"]
    assert target.read_bytes() == original
    assert win.path == original_path and win._dirty and win.windowTitle() == title
    assert not win._recent_files()


def test_serialization_error_does_not_truncate_file(win, monkeypatch):
    target = Path(win.path)
    original = target.read_bytes()
    win.mark_dirty()
    errors = []

    def fail():
        raise ValueError("invalid record")

    monkeypatch.setattr(win.dump, "to_bytes", fail)
    monkeypatch.setattr(QMessageBox, "critical", lambda _w, _title, msg: errors.append(msg))
    win.save_file()
    assert errors == ["invalid record"]
    assert target.read_bytes() == original
    assert win._dirty


def test_save_as_and_rapid_overwrite_keep_each_previous_version(win, monkeypatch, tmp_path):
    from datetime import datetime

    target = tmp_path / "target.syx"
    original = b"previous backup"
    target.write_bytes(original)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    stamp = datetime(2026, 1, 1)
    monkeypatch.setattr(desktop, "datetime", type("FixedClock", (), {"now": staticmethod(lambda: stamp)}))
    win.mark_dirty()
    win.save_as()
    first_save = win.dump.to_bytes()
    assert target.read_bytes() == first_save
    assert win.path == str(target) and not win._dirty
    assert win._recent_files() == [str(target)]

    win.dump.frames[0].values[0] ^= 1
    win.mark_dirty()
    win.save_file()
    assert target.read_bytes() == win.dump.to_bytes()
    assert not win._dirty
    copies = list((tmp_path / "backups").glob("target.syx.*.bak"))
    assert len(copies) == 2
    assert {copy.read_bytes() for copy in copies} == {original, first_save}
