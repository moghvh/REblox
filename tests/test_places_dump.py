import json

from reblox.cli import main
from reblox.places import stamp as S
from reblox.proc import source as P
from reblox.proc.source import BytesSource, DumpFile, MemorySource

from test_places_log import J1, J2, LEAVE, join, line, report

BLOCKS = {0x10000: b"A" * 0x4000, 0x20000: b"B" * 0x4000}


class Dying(BytesSource):
    """Reads fail for good after `good` successful ones."""

    def __init__(self, good):
        super().__init__(BLOCKS)
        self.good = good

    def read(self, addr, n):
        if self.good <= 0:
            return None
        self.good -= 1
        return super().read(addr, n)


def write(tmp_path, src, **kw):
    cov = {}
    path = str(tmp_path / "d.readump")
    n = DumpFile.write(path, src, chunk=0x1000, coverage=cov, **kw)
    d = DumpFile(path)
    regions = d.regions()
    data = d.read(0x10000, 0x1000)
    d.close()
    assert len(regions) == n
    return cov, regions, data


def test_whole_dump(tmp_path):
    cov, regions, _ = write(tmp_path, BytesSource(BLOCKS))
    assert cov == {"bytes_wanted": 0x8000, "bytes_read": 0x8000, "stopped_early": False,
                   "ordinary_wanted": 0x8000, "ordinary_read": 0x8000}
    assert [r[1] for r in regions] == [0x4000, 0x4000]


class Graphics(BytesSource):
    """The first region is write-combined."""

    def regions(self):
        return [(b, s, 0x404 if b == 0x10000 else p, t) for b, s, p, t in super().regions()]


def test_graphics_buffers_are_read_last(tmp_path):
    order = []
    src = Graphics(BLOCKS)
    read = src.read
    src.read = lambda a, n: order.append(a) or read(a, n)
    cov, regions, data = write(tmp_path, src)
    assert order[:4] == [0x20000, 0x21000, 0x22000, 0x23000] and len(order) == 8
    assert cov["bytes_read"] == 0x8000 and cov["ordinary_read"] == cov["ordinary_wanted"] == 0x4000
    assert [r[0] for r in regions] == [0x10000, 0x20000] and data == b"A" * 0x1000


def test_leaving_during_the_graphics_buffers_keeps_the_rest_whole(tmp_path):
    src, left = Graphics(BLOCKS), [5]

    def alive():
        left[0] -= 1
        return left[0] > 0
    cov, _r, _d = write(tmp_path, src, alive=alive)
    assert cov["stopped_early"] and cov["ordinary_read"] == cov["ordinary_wanted"] == 0x4000


def test_graphics_buffers_can_be_left_out(tmp_path):
    cov, regions, _d = write(tmp_path, Graphics(BLOCKS), write_combined=False)
    assert [r[0] for r in regions] == [0x20000] and cov["bytes_wanted"] == 0x4000


def test_death_without_callback_is_not_whole(tmp_path):
    cov, _r, _d = write(tmp_path, Dying(3))
    assert cov["bytes_read"] == 0x3000 and cov["bytes_wanted"] == 0x8000
    assert S.from_events([], coverage=cov)["complete"] is False


def test_stops_when_not_alive(tmp_path):
    src = Dying(3)
    cov, regions, data = write(tmp_path, src, alive=lambda: src.good > 0)
    assert cov["stopped_early"] is True and cov["bytes_read"] == 0x2000
    assert regions == [(0x10000, 0x2000, 4, P.MEM_PRIVATE)] and data == b"A" * 0x1000


def test_nothing_read_still_loads(tmp_path):
    cov, regions, data = write(tmp_path, BytesSource(BLOCKS), alive=lambda: False)
    assert cov["stopped_early"] and cov["bytes_read"] == 0 and regions == [] and data is None


class Live(BytesSource):
    def __init__(self, after=()):
        super().__init__(BLOCKS)
        self.after, self.log = after, None

    def started(self):
        return 0.0

    def alive(self):
        return True

    def regions(self):
        if self.after:                      # the log grows while the capture runs
            with open(self.log, "a") as f:
                f.write("".join(x + "\n" for x in self.after))
            self.after = ()
        return super().regions()


def snapshot(tmp_path, monkeypatch, src, extra=()):
    log = tmp_path / "p.log"
    log.write_text(join(1, J1, 99) + "\n" + report(3, 99, 555) + "\n")
    src.log = str(log)
    monkeypatch.setattr(P, "open_source", lambda *a, **k: src)
    out = str(tmp_path / "s.readump")
    assert main(["snapshot", "--out", out, "--log", str(log), *extra]) == 0
    return out


def test_live_snapshot_writes_sidecar(tmp_path, monkeypatch, capsys):
    out = snapshot(tmp_path, monkeypatch, Live())
    s = S.read_beside(out)
    assert s["place_id"]["value"] == 99 and s["universe_id"]["value"] == 555
    assert s["complete"] is True and s["mixed"] is False
    everything = json.dumps(s) + capsys.readouterr().out
    assert "10.20.30.40" not in everything and "987654321" not in everything


def test_live_snapshot_world_change_is_mixed(tmp_path, monkeypatch):
    for after in ([join(9, J2, 100)], [line(9, LEAVE)]):
        out = snapshot(tmp_path, monkeypatch, Live(after))
        s = S.read_beside(out)
        assert s["mixed"] is True and s["job_id"]["value"] == J1


def test_dump_source_gets_no_sidecar_and_drops_a_stale_one(tmp_path):
    a, b = str(tmp_path / "a.readump"), str(tmp_path / "b.readump")
    DumpFile.write(a, BytesSource(BLOCKS))
    S.write(S.beside(b), S.from_events([]))
    assert main(["snapshot", "--source", a, "--out", b]) == 0
    assert S.read_beside(b) is None


def test_held_memory_writes_the_same_file_as_a_direct_dump(tmp_path):
    from reblox.proc.source import BytesSource, DumpFile, HeldMemory
    src = BytesSource({0x10000: bytes(range(256)) * 100, 0x90000: b"z" * 5000})
    a, b = tmp_path / "a", tmp_path / "b"
    direct, seen = {}, []
    DumpFile.write(str(a), src, chunk=4096, coverage=direct)
    held = HeldMemory(src, chunk=4096)
    DumpFile.write(str(b), held)
    assert a.read_bytes() == b.read_bytes() and held.coverage == direct
    part = HeldMemory(src, chunk=4096, alive=lambda: seen.append(1) or len(seen) < 3)
    assert part.coverage["stopped_early"] and part.regions() == [(0x10000, 8192, 4, 0x20000)]


def test_module_data_pages_and_range_are_kept(tmp_path):
    """Class descriptors hang off the client's own module; its code pages are not needed."""
    lo, hi = 0x7000_0000, 0x7000_4000
    regs = [(0x10000, 0x1000, 4, 0x20000), (lo, 0x1000, 0x20, 0x40000),
            (lo + 0x1000, 0x1000, 2, 0x40000), (lo + 0x2000, 0x1000, 8, 0x40000),
            (0x9000_0000, 0x1000, 2, 0x40000)]

    class Src(MemorySource):
        def regions(self):
            return regs

        def read(self, addr, n):
            return b"\x07" * n

        def main_module(self):
            return lo, hi, "client.exe"

    path = str(tmp_path / "m")
    DumpFile.write(path, Src(), [0x20000])
    d = DumpFile(path)
    assert [r[0] for r in d.regions()] == [0x10000, lo + 0x1000, lo + 0x2000]
    assert d.main_module()[:2] == (lo, hi)
    d.close()
    left = iter([True, True, False])        # stops during the last region
    DumpFile.write(path, Src(), [0x20000], alive=lambda: next(left, False))
    d = DumpFile(path)
    assert [r[0] for r in d.regions()] == [lo + 0x1000, lo + 0x2000] and d.main_module()[:2] == (lo, hi)
    d.close()


def test_held_copy_keeps_the_main_modules_data_pages(tmp_path):
    from reblox.proc.source import BytesSource, DumpFile, HeldMemory

    class Src(BytesSource):
        def regions(self):
            return [(0x10000, 4096, 4, 0x20000), (0x20000, 4096, 4, 0x1000000), (0x21000, 4096, 0x20, 0x1000000)]

        def main_module(self):
            return (0x20000, 0x22000, "x.exe")

    src = Src({0x10000: b"h" * 4096, 0x20000: b"m" * 4096, 0x21000: b"c" * 4096})
    path = str(tmp_path / "d")
    DumpFile.write(path, HeldMemory(src, [0x20000]))
    d = DumpFile(path)
    assert [r[0] for r in d.regions()] == [0x10000, 0x20000] and d.main_module()[:2] == (0x20000, 0x22000)
    assert d.read(0x20000, 4096) == b"m" * 4096
    d.close()
    left = iter([True, False])
    part = HeldMemory(src, [0x20000], alive=lambda: next(left, False))       # the module is read first
    assert [r[0] for r in part.regions()] == [0x20000]
