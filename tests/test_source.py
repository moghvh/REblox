import struct

import pytest

from reblox.cli import main
from reblox.proc import probe
from reblox.proc.mem import carve_bytes, scan_qwords
from reblox.proc.source import BytesSource, DumpFile, capture


def make():
    return BytesSource({0x1000: b"hello world, hello", 0x2000: b"abc", 0x2003: b"def" + b"\0" * 5 + struct.pack("<Q", 0xDEADBEEF)})


def test_read_span_and_gaps():
    s = make()
    assert s.read(0x1000, 5) == b"hello"
    assert s.read(0x2001, 4) == b"bcde"  # spans adjacent regions
    assert s.read(0x1FFF, 2) is None
    assert s.read(0x3000, 1) is None


def test_scan():
    s = make()
    assert list(s.scan(b"hello")) == [0x1000, 0x1000 + 13]
    assert list(s.scan(b"zzz")) == []


def test_scan_chunk_boundary():
    s = BytesSource({0x1000: b"x" * 10 + b"NEEDLE" + b"y" * 10})
    assert list(s.scan(b"NEEDLE", chunk=13)) == [0x100A]


def test_dump_roundtrip(tmp_path):
    s = make()
    p = tmp_path / "d.bin"
    assert DumpFile.write(str(p), s) == 3
    d = DumpFile(str(p))
    assert d.regions() == s.regions()
    assert d.read(0x1000, 18) == s.read(0x1000, 18)
    assert d.read(0x2001, 4) == b"bcde"
    assert list(d.scan(b"hello")) == [0x1000, 0x100D]
    assert d.read(0x5000, 1) is None


def test_bad_magic(tmp_path):
    p = tmp_path / "x"
    p.write_bytes(b"nope" * 8)
    try:
        DumpFile(str(p))
    except ValueError:
        return
    raise AssertionError


def test_qwords_and_carve():
    s = make()
    r = scan_qwords(s, [0xDEADBEEF, 5])
    assert r[0xDEADBEEF] == [0x2000 + 3 + 8]
    assert r[5] == []
    assert carve_bytes(s, 0x1000, 20, chunk=8, granule=1) == b"hello world, hello" + b"\0\0"


def test_dump_zero_fills_only_unreadable_pages(tmp_path):
    from reblox.proc.source import BytesSource, DumpFile

    class Holey(BytesSource):
        def read(self, addr, n):
            if addr < 0x12000 and addr + n > 0x11000:
                return None
            return super().read(addr, n)

    path = str(tmp_path / "d.readump")
    DumpFile.write(path, Holey({0x10000: b"A" * 0x4000}))
    d = DumpFile(path)
    assert d.read(0x10000, 0x4000) == b"A" * 0x1000 + b"\0" * 0x1000 + b"A" * 0x2000
    d.close()


def test_snapshot_command_round_trips(tmp_path):
    from reblox.cli import main
    from reblox.proc.source import BytesSource, DumpFile
    a, b = str(tmp_path / "a.readump"), str(tmp_path / "b.readump")
    DumpFile.write(a, BytesSource({0x10000: bytes(range(256)) * 16}))
    assert main(["snapshot", "--source", a, "--out", b]) == 0
    with open(a, "rb") as fa, open(b, "rb") as fb:
        assert fa.read() == fb.read()


@pytest.mark.parametrize("keep", [10, 30, 4000, -4096, -10])
def test_truncated_dump_is_refused_not_read_forever(tmp_path, keep):
    class Src(BytesSource):
        def main_module(self):
            return (0x10000, 0x11000, "x")

    p = tmp_path / "d"
    DumpFile.write(str(p), Src({0x10000: b"A" * 4096, 0x20000: b"B" * 4096}))
    p.write_bytes(p.read_bytes()[:keep])
    with pytest.raises(ValueError, match="truncated dump"):
        DumpFile(str(p))


def test_failed_snapshot_keeps_the_old_file_and_its_stamp(tmp_path):
    class Boom(BytesSource):
        def read(self, addr, n):
            raise OSError("disk full")

    out = tmp_path / "s.readump"
    DumpFile.write(str(out), BytesSource({0x10000: b"G" * 4096}))
    (tmp_path / "s.readump.world.json").write_text("{}")
    old = out.read_bytes()
    with pytest.raises(OSError):
        capture(Boom({0x10000: b"n" * 4096}), str(out), None)
    assert out.read_bytes() == old
    assert sorted(x.name for x in tmp_path.iterdir()) == ["s.readump", "s.readump.world.json"]


def test_snapshot_refuses_its_source_under_another_spelling(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    DumpFile.write("s", BytesSource({0x10000: b"G" * 4096}))
    (tmp_path / "s.world.json").write_text("{}")
    assert main(["snapshot", "--source", str(tmp_path / "s"), "--out", "s"]) == 2
    assert (tmp_path / "s.world.json").exists()


def test_probe_reports_a_missing_pid_and_an_unknown_peer(monkeypatch):
    monkeypatch.setattr(probe, "driver_info", lambda: None)
    monkeypatch.setattr(probe, "pid_exists", lambda pid: False)
    r = probe.probe(pid=4)
    assert not r["found"] and "No process found" in probe.format_report(r)
    monkeypatch.setattr(probe, "pid_exists", lambda pid: True)
    monkeypatch.setattr(probe, "udp_sockets", lambda pid: (2, None))
    monkeypatch.setattr(probe, "access_report", lambda pid: {})
    monkeypatch.setattr(probe, "working_set_mb", lambda pid: 1.0)
    r = probe.probe(pid=4)
    assert r["processes"][0]["in_game_hint"] is None and "in-game hint: unknown" in probe.format_report(r)
