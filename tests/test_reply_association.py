"""A stale or unrelated reply must not stand in for the requested record/session."""
from types import SimpleNamespace

from lfeditor.comms import protocol as p
import pytest


class Replies:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent = []

    def send(self, data):
        self.sent.append(data)

    def read_raw(self, **kwargs):
        return [self.replies.pop(0)] if self.replies else []


def test_handshake_rejects_ack_and_wrong_device(monkeypatch):
    monkeypatch.setattr('time.sleep', lambda _: None)
    for reply in (b'garbage', b'\xf0\x09\xf7', b'\xf0\x05\x00\x7a\x06\x20\xf7'):
        transport = Replies(reply)
        assert p.connect(transport, retries=1) == b''
        assert transport.sent == [p.handshake_frame()]


def test_bulk_pull_stops_after_failed_handshake(monkeypatch):
    monkeypatch.setattr('time.sleep', lambda _: None)
    transport = Replies()
    with pytest.raises(TimeoutError, match='handshake'):
        p.pull_dump(transport, cmds=[5])
    assert all(x == p.handshake_frame() for x in transport.sent)


@pytest.mark.parametrize('type_,num,device', [(3, 0, 0x7c), (2, 1, 0x7c), (2, 0, 0x7a)])
def test_single_record_rejects_wrong_identity(type_, num, device):
    raw = p._synth_frame(type_, num, [0] * 125, device).to_bytes()
    assert p.pull_one_record_per_record(Replies(raw), 2, 0) is None


def test_consecutive_unrelated_replies_hit_miss_limit():
    raw = p._synth_frame(2, 100, [0] * 125, 0x7c).to_bytes()
    transport = Replies(raw, raw, raw)
    assert p.pull_records_per_record(transport, cmds=[0x0b], max_consecutive_misses=2) == []
    assert len(transport.sent) == 2


class Device:
    """Queues each request's reply behind whatever is already waiting, like the serial link."""
    def __init__(self, *stale, drop=()):
        self.queue, self.sent, self.drop = list(stale), [], drop

    def send(self, data):
        num = len(self.sent)
        self.sent.append(data)
        if num not in self.drop:
            self.queue.append(song(num))

    def read_one_frame(self, overall_timeout=3.0):
        return self.queue.pop(0) if self.queue else b''


def song(num):
    return p._synth_frame(2, num, [num] * 125, 0x7c).to_bytes()


@pytest.mark.parametrize('stale', [b'\xf0\x09\xf7', song(200)], ids=['ack', 'other-record'])
def test_stray_reply_does_not_put_later_reads_out_of_step(stale):
    got = p.pull_records_per_record(Device(stale), cmds=[0x0b])
    assert [f.rec_num for f in got] == list(range(254))


def test_stray_reply_does_not_fail_a_single_record_read():
    got = p.pull_one_record_per_record(Device(b'\xf0\x09\xf7'), 2, 0)
    assert got is not None and got.to_bytes() == song(0)


def test_unanswered_record_is_skipped_without_losing_the_next():
    got = p.pull_records_per_record(Device(drop=(3,)), cmds=[0x0b])
    assert [f.rec_num for f in got] == [n for n in range(254) if n != 3]


def test_stream_of_unrelated_replies_cannot_outlast_the_timeout(monkeypatch):
    clock = iter(range(100))
    monkeypatch.setattr(p, 'time', SimpleNamespace(monotonic=lambda: next(clock)))

    class Chatter(Device):
        def read_one_frame(self, overall_timeout=3.0):
            assert 0 < overall_timeout <= 3.0
            return b'\xf0\x09\xf7'
    assert p.pull_one_record_per_record(Chatter(), 2, 0) is None
