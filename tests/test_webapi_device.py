"""The webapi WebSerial bridge (Session.dev_*), which web/serial.js drives from the browser.

The browser does the async navigator.serial I/O; every *byte* of the protocol comes from these
helpers. These tests pin the bridge to comms/protocol.py (the hardware-confirmed source of truth)
and simulate the device's read stream the same way serial.js slices it, so the only thing left to
verify on real hardware is the transport itself.
"""
import pathlib

import pytest

from conftest import requires_rjm

from lfeditor.codec import Dump
from lfeditor.codec.frame import TYPE_NAMES
from lfeditor.comms.protocol import (
    DEFAULT_MODEL,
    FOOT_PER_RECORD_CMDS,
    FOOT_READ_CMDS,
    exit_frame,
    handshake_frame,
    per_record_read_command,
    read_command,
    session_frame,
)
from lfeditor.webapi import Session

ROOT = pathlib.Path(__file__).resolve().parent.parent
FACTORY = ROOT / "lfeditor" / "resources" / "factory" / "Factory_Defaults12.syx"
# The real-hardware reference dump (read-only): unlike the factory files it contains every
# record type the device's read commands expose, including the ext records.
RJM = ROOT / "reference" / "sysex_dumps" / "RJM.syx"


def _loaded_session() -> Session:
    s = Session()
    s.load(FACTORY.read_bytes())
    return s


# ---- control / request frames: byte-parity with comms.protocol ----

def test_control_frames_match_protocol():
    s = Session()
    assert bytes(s.dev_handshake()) == handshake_frame()
    assert bytes(s.dev_session()) == session_frame()
    assert bytes(s.dev_exit()) == exit_frame()
    for x in FOOT_READ_CMDS:
        assert bytes(s.dev_read_command(x)) == read_command(x)


def test_frames_are_wellformed_sysex_for_the_foot():
    s = Session()
    for frame in (s.dev_handshake(), s.dev_session(), s.dev_exit(), s.dev_read_command(0x05)):
        b = bytes(frame)
        assert b[:4] == bytes([0xF0, 0x00, 0x00, DEFAULT_MODEL]) and b[-1] == 0xF7


def test_dev_read_cmds_matches_the_confirmed_command_table():
    got = {int(x): (int(rt), int(rl)) for x, rt, rl in Session().dev_read_cmds()}
    assert got == FOOT_READ_CMDS


@requires_rjm
def test_read_cmd_record_lengths_match_decoded_lengths():
    # serial.js slices the device stream into rlen-sized records; rlen must equal the codec's
    # decoded value-count for that record type or every slice would be misaligned.
    dump = Dump.from_file(str(RJM))
    by_type = {}
    for f in dump.frames:
        by_type.setdefault(f.type, len(f.values))
    for _cmd, (rtype, rlen) in FOOT_READ_CMDS.items():
        assert rtype in by_type, f"record type {rtype} missing from the RJM reference dump"
        assert by_type[rtype] == rlen, f"record type {rtype}: codec {by_type[rtype]} != table {rlen}"


# ---- the pull path: device replies -> a staged read -> the open document ----

def _device_read(session, bulk=None, records=()):
    """Feed replies through a staged read the way serial.js does, then apply it."""
    pull = session.dev_begin_pull()
    lengths = {rtype: rlen for rtype, rlen in FOOT_READ_CMDS.values()}
    for rtype, lists in (bulk or {}).items():
        stream = b"".join(bytes(values) for values in lists) + b"\x00"   # trailing status byte
        assert pull.ingest_bulk(rtype, lengths[rtype], stream)
    for frame in records:
        assert pull.ingest_record(frame.type, frame.rec_num, frame.to_bytes())
    return pull.finish()


@requires_rjm
def test_device_read_round_trips_a_simulated_device():
    src = Dump.from_file(str(RJM))
    records_by_type = {}
    for rtype, _rlen in FOOT_READ_CMDS.values():
        frames = [f for f in src.frames if f.type == rtype]
        if frames:
            records_by_type[rtype] = [list(f.values) for f in frames]

    s = Session()
    counts = _device_read(s, bulk=records_by_type)

    for rtype, lists in records_by_type.items():
        got = [list(f.values) for f in s.dump.frames if f.type == rtype]
        assert got == lists, f"record type {rtype} did not survive the read"
        assert counts.get(TYPE_NAMES[rtype]) == len(lists)

    # and the loaded document re-encodes: Save after a device pull must work
    assert s.save()[:1] == b"\xf0"


# ---- the write path: dev_write_frame is a valid frame that decodes back to the record ----

def test_dev_write_frame_decodes_back_to_the_same_record():
    s = _loaded_session()
    for rtype in (1, 4, 8):  # Preset, Config, IAMap — all in the device's exposed set
        idx = 0
        frame_bytes = bytes(s.dev_write_frame(rtype, idx))
        assert frame_bytes[:1] == b"\xf0" and frame_bytes[-1:] == b"\xf7"
        parsed = Dump.from_bytes(frame_bytes)
        assert len(parsed.frames) == 1
        f = parsed.frames[0]
        assert f.type == rtype
        assert list(f.values) == list(s._frames(rtype)[idx].values)


def test_dev_write_frame_out_of_range_is_empty():
    s = _loaded_session()
    assert bytes(s.dev_write_frame(1, 9999)) == b""
    assert bytes(s.dev_write_frame(1, -1)) == b""


# ---- live expression-pedal calibration ----

def test_dev_live_view_start_frame_matches_protocol():
    from lfeditor.comms.protocol import live_view_start_frame
    assert bytes(Session().dev_live_view_start_frame()) == live_view_start_frame()


def test_dev_set_calibration_writes_the_right_offsets():
    from lfeditor.model.expedal import CALIBRATION_MAX_OFF, CALIBRATION_MIN_OFF
    s = _loaded_session()
    s.dirty = False
    s.dev_set_calibration(2, lo=100, hi=900)
    v = s._frames(4)[0].values
    assert v[CALIBRATION_MAX_OFF + 4] == 900 & 0xFF
    assert v[CALIBRATION_MAX_OFF + 5] == (900 >> 8) & 0xFF
    assert v[CALIBRATION_MIN_OFF + 4] == 100 & 0xFF
    assert v[CALIBRATION_MIN_OFF + 5] == (100 >> 8) & 0xFF
    assert s.dirty


def test_dev_write_live_calibration_is_prelude_plus_both_config_frames():
    from lfeditor.comms.protocol import LIVE_WRITE_PRELUDE
    s = _loaded_session()
    s.dev_set_calibration(0, lo=50, hi=1000)
    got = bytes(s.dev_write_live_calibration())
    frames = s._frames(4)
    expected = LIVE_WRITE_PRELUDE + b"".join(bytes(f.to_bytes()) for f in frames)
    assert got == expected
    assert got[:1] == LIVE_WRITE_PRELUDE
    # each record frame inside is well-formed sysex
    body = got[1:]
    assert body.count(b"\xf7") == len(frames)


# ---- the per-record path: Song/Setlist/IASwitch, confirmed on hardware 2026-07-15 ----

def test_dev_per_record_cmds_matches_the_confirmed_command_table():
    got = {int(cmd): (int(rt), int(count)) for cmd, rt, count in Session().dev_per_record_cmds()}
    assert got == FOOT_PER_RECORD_CMDS


def test_dev_per_record_command_matches_protocol():
    s = Session()
    for cmd in FOOT_PER_RECORD_CMDS:
        for rec_num in (0, 1, 253):
            assert bytes(s.dev_per_record_command(cmd, rec_num)) == per_record_read_command(cmd, rec_num)


def _factory_song0():
    return next(f for f in Dump.from_file(str(FACTORY)).frames if f.type == 2 and f.rec_num == 0)


@pytest.mark.parametrize("path", ["bulk", "per_record"])
def test_first_device_read_becomes_an_unsaved_document(path):
    song0 = _factory_song0()
    s = Session()
    if path == "bulk":
        counts = _device_read(s, bulk={2: [song0.values]})
    else:
        counts = _device_read(s, records=[song0])
    assert counts == {"Song": 1}
    assert s._frames(2)[0].values == song0.values
    assert s.dirty is True   # nothing on disk holds this read yet


def test_per_record_read_replaces_by_key_and_appends_new_records():
    s = _loaded_session()
    song0 = _factory_song0()
    before = s.count(2)
    _device_read(s, records=[song0])
    assert s.count(2) == before   # the factory file already has this Song: replaced, not duplicated

    # Patch the on-wire rec_num nibbles (bytes 7-8 for Song, per TYPE_LAYOUT) to a slot the
    # factory file, which fills 0..253, does not have.
    raw = bytearray(song0.to_bytes())
    new_num = 254
    raw[7], raw[8] = (new_num >> 4) & 0xF, new_num & 0xF
    _device_read(s, records=Dump.from_bytes(bytes(raw)).frames)
    assert s.count(2) == before + 1
    assert any(f.rec_num == new_num for f in s._frames(2))


@pytest.mark.parametrize("path", ["bulk", "per_record"])
@pytest.mark.parametrize("edited, device_differs, expected", [
    (False, False, False), (False, True, True), (True, False, True), (True, True, True)])
def test_device_read_never_hides_unsaved_changes(path, edited, device_differs, expected):
    s = _loaded_session()
    song = s._frames(2)[0]
    values = list(song.values)
    if device_differs:
        values[0] ^= 1
    if edited:
        s.set(1, 5, 0, s.get(1, 5, 0) ^ 1)   # a record the read does not cover
    if path == "bulk":
        _device_read(s, bulk={2: [values]})
    else:
        reply = Dump.from_bytes(song.to_bytes()).frames[0]
        reply.values[:] = values
        _device_read(s, records=[reply])
    assert s.dirty is expected
    assert (s.save() != FACTORY.read_bytes()) is expected


@pytest.mark.parametrize("path", ["bulk", "per_record"])
def test_device_read_keeps_bytes_between_frames(path):
    """An overlay swaps frame objects; bytes preserved from the opened file must survive it."""
    raw = FACTORY.read_bytes()
    split = raw.index(0xF7) + 1
    data = raw[:split] + b"\x01\x02" + raw[split:]
    s = Session()
    s.load(data)
    first = s.dump.frames[0]
    if path == "bulk":
        assert (first.type, first.rec_num) == (1, 0)
        _device_read(s, bulk={1: [first.values]})
    else:
        _device_read(s, records=[first])
    assert s.dump.frames[0] is not first
    assert s.save() == data


def test_staged_read_validates_replies_then_overlays_only_what_was_read():
    s = _loaded_session()
    original, before = s.dump, s.save()
    counts = s.counts()
    song = _factory_song0()
    s.set(1, 5, 0, s.get(1, 5, 0) ^ 1)   # an unsaved edit to a record the device does not send
    edit = s.get(1, 5, 0)
    opened = s.save()
    pull = s.dev_begin_pull()
    preset = list(s._frames(1)[0].values)
    preset[0] ^= 1
    assert pull.ingest_bulk(1, len(preset), bytes(preset) + b"\x00")
    assert not pull.ingest_record(2, 1, song.to_bytes())   # answers a different request
    assert not pull.ingest_record(2, 0, b"\xf0\x09\xf7")   # stale ACK
    assert not pull.ingest_record(2, 0, b"\xf0\x00\xf7")   # not a record
    assert pull.ingest_record(2, 0, song.to_bytes())
    assert s.save() == opened            # nothing reaches the document before finish()

    assert pull.finish() == counts       # every record the device did not send is still there
    assert s.dump is original
    assert s.get(1, 0, 0) == preset[0]
    assert s.get(1, 5, 0) == edit
    assert s.dirty is True
    assert s.save() != before


def test_incomplete_or_interrupted_read_keeps_open_document():
    s = _loaded_session()
    original = s.dump
    pull = s.dev_begin_pull()
    _, length = next(pair for pair in FOOT_READ_CMDS.values() if pair[0] == 1)
    with pytest.raises(ValueError, match="Malformed bulk"):
        pull.ingest_bulk(1, length, bytes(length + 2))
    with pytest.raises(ValueError, match="No records"):
        pull.finish()
    assert s.dump is original

    assert pull.ingest_bulk(1, length, bytes(length))
    s.set(1, 0, 0, s.get(1, 0, 0) ^ 1)
    with pytest.raises(ValueError, match="document changed"):
        pull.finish()
    assert s.dump is original
    assert s.dirty


def test_web_handshake_and_calibration_guards():
    s = Session()
    assert not s.dev_valid_handshake(b"\xf0\x09\xf7")
    assert s.dev_valid_handshake(bytes([0xF0, 5, 0, DEFAULT_MODEL, 0, 0, 0xF7]))
    assert not s.dev_can_calibrate()
    with pytest.raises(ValueError, match="Config records"):
        s.dev_write_live_calibration()

    s = _loaded_session()
    original = s.dev_write_live_calibration()
    s.dump.frames.reverse()
    assert s.dev_can_calibrate()
    assert s.dev_write_live_calibration() == original


def test_string_and_extension_edits_stay_within_frame():
    s = _loaded_session()
    data = s.save()
    length = len(s._values(1, 0))
    s.set_str(1, 0, length - 1, 2, "ab")
    s.set_str(1, 0, -1, 2, "ab")
    assert not s.set_ext_label(1, 0, 9, 100, "abc")
    assert s.save() == data
    assert not s.dirty
