"""The finale under the install report: .brl animations (BRL2, BRL3 sizes), the blinking text, the key."""

from __future__ import annotations

import io
import json
import lzma
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ml_setup import brl, finale  # noqa: E402
from ml_setup.layers import Layer, LayerError, LayerStack  # noqa: E402


def brl2(width: int, height: int, frames: int, color_cells: int = 0) -> bytes:
    """A BRL2 stream of `frames` frames whose cells all hold the frame number, in one block."""
    grid = (-(-width // color_cells), -(-height // color_cells)) if color_cells else (0, 0)
    dots = b"".join(bytes([index + 1]) * (width * height) for index in range(frames))
    colors = bytes([15, 0, 0]) * (grid[0] * grid[1] * frames) if color_cells else b""
    packed_dots = lzma.compress(dots, format=lzma.FORMAT_XZ)
    packed_colors = lzma.compress(colors, format=lzma.FORMAT_XZ) if colors else b""
    header = struct.pack("<4sHHIIBBB", b"BRL2", width, height, 30, 1, 0, color_cells, 4 if color_cells else 0)
    return header + struct.pack("<IIH", len(packed_dots), len(packed_colors), frames) + packed_dots + packed_colors


def brl3(*streams: bytes) -> bytes:
    offset, table = 5 + 16 * len(streams), b""
    for stream in streams:
        table += struct.pack("<QQ", offset, len(stream))
        offset += len(stream)
    return b"BRL3" + bytes([len(streams)]) + table + b"".join(streams)


class FakeKeys:
    """No key for `after` reads, then `key`; a clock that the reads move forward."""

    def __init__(self, after: int, key: str = "x"):
        self.after, self.key, self.reads, self.now = after, key, 0, 0.0

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def read(self, timeout: float):
        self.reads += 1
        self.now += max(timeout, 0.2)
        return self.key if self.reads > self.after else None


class BrlBase(HermeticTest):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def write(self, name: str, data: bytes) -> Path:
        path = self.folder / name
        path.write_bytes(data)
        return path


class BrlTest(BrlBase):
    def test_the_largest_size_that_fits_is_taken(self):
        path = self.write("a.brl", brl3(brl2(10, 3, 2), brl2(20, 6, 2), brl2(40, 12, 2)))
        self.assertEqual([(v.width, v.height) for v in brl.variants(path)], [(10, 3), (20, 6), (40, 12)])
        self.assertEqual((brl.fitting(path, 39, 50).width, brl.fitting(path, 100, 6).width), (20, 20))
        self.assertIsNone(brl.fitting(path, 9, 50))
        variant = brl.fitting(path, 25, 10)
        self.assertEqual([cells[:1] for cells, _ in brl.frames(path, variant)], [b"\x01", b"\x02"])

    def test_a_brl2_file_is_one_size_and_carries_its_colors(self):
        path = self.write("b.brl", brl2(8, 4, 1, color_cells=2))
        (variant,) = brl.variants(path)
        self.assertEqual((variant.width, variant.height, variant.grid), (8, 4, (4, 2)))
        ((cells, colors),) = list(brl.frames(path, variant))
        self.assertEqual((len(cells), len(colors)), (32, 24))

    def test_other_files_are_refused(self):
        for data in (b"", b"BRL1xxxx", b"BRL3\x01" + struct.pack("<QQ", 99, 99)):
            with self.subTest(data=data), self.assertRaises(brl.BrlError):
                brl.variants(self.write("c.brl", data))


class FinaleTest(BrlBase):
    def play(self, animation: Path | None, keys: FakeKeys, columns: int = 80, rows: int = 40) -> tuple[bool, str]:
        out = io.StringIO()
        with mock.patch.object(finale.shutil, "get_terminal_size", return_value=(columns, rows)):
            pressed = finale.Finale(animation, out, keys, clock=lambda: keys.now, vt=True).run()
        return pressed, out.getvalue()

    def test_the_animation_plays_under_the_report_until_a_key(self):
        path = self.write("a.brl", brl3(brl2(10, 3, 2), brl2(40, 12, 2, color_cells=2)))
        pressed, text = self.play(path, FakeKeys(after=5))
        self.assertTrue(pressed)
        self.assertIn(chr(0x2801) * 1, text)
        self.assertIn(chr(0x2802), text, "the frames go on")
        self.assertIn("\x1b[38;2;255;0;0m", text, "the frame keeps its colors")
        self.assertIn("\x1b[1;97mpress any key\x1b[0m", text)
        self.assertTrue(text.endswith("\x1b[?25h"), "the cursor comes back")
        self.assertNotIn("\x1b[2J", text, "the report above stays")

    def test_the_frame_takes_at_most_part_of_the_window(self):
        path = self.write("a.brl", brl3(brl2(10, 3, 1), brl2(40, 12, 1)))
        _pressed, text = self.play(path, FakeKeys(after=0), rows=20)  # 20 * 0.6 - 2 = 10 rows: the 3-row frame
        self.assertIn(chr(0x2801) * 10, text)
        self.assertNotIn(chr(0x2801) * 11, text)

    def test_a_window_that_changes_its_size_stops_the_animation_and_clears_the_area(self):
        path = self.write("a.brl", brl3(brl2(16, 2, 2), brl2(40, 4, 2)))
        keys = FakeKeys(after=6)
        sizes = iter([(80, 30), (80, 30), (80, 30)])
        with mock.patch.object(finale.shutil, "get_terminal_size", side_effect=lambda *args: next(sizes, (60, 30))):
            out = io.StringIO()
            self.assertTrue(finale.Finale(path, out, keys, clock=lambda: keys.now, vt=True).run())
        draws = [part.split("\r\n") for part in out.getvalue().split("\x1b8")[1:-2]]
        self.assertIn(chr(0x2801) * 40, draws[0][0])
        for draw in draws[1:]:
            self.assertEqual(len(draw), 6, "every line of the area is drawn over")
            self.assertFalse([line for line in draw if any("\u2800" <= char <= "\u28ff" for char in line)], draw)

    def test_the_text_keeps_to_the_window_as_it_is_now(self):
        keys = FakeKeys(after=5)
        with mock.patch.object(finale.shutil, "get_terminal_size", side_effect=lambda *args: (40 if keys.reads else 80, 30)):
            out = io.StringIO()
            finale.Finale(None, out, keys, clock=lambda: keys.now, vt=True).run()
        for draw in out.getvalue().split("\x1b8")[2:-2]:
            plain = draw.replace("\x1b[1;97m", "").replace("\x1b[0m", "").replace("\x1b[K", "")
            self.assertLessEqual(len(plain), 40, plain)

    def test_the_text_blinks_slowly(self):
        pressed, text = self.play(None, FakeKeys(after=12))
        self.assertTrue(pressed)
        frames = text.split("\x1b8")[1:-1]
        shown = [("press any key" in frame) for frame in frames]
        self.assertIn(True, shown)
        self.assertIn(False, shown)

    def test_ctrl_c_is_no_key(self):
        self.assertFalse(self.play(None, FakeKeys(after=1, key=finale.CTRL_C))[0])
        keys = FakeKeys(after=0)
        keys.read = mock.Mock(side_effect=KeyboardInterrupt)
        self.assertFalse(self.play(None, keys)[0])

    def test_an_animation_that_cannot_be_read_leaves_the_text(self):
        pressed, text = self.play(self.write("bad.brl", b"BRL9"), FakeKeys(after=1))
        self.assertTrue(pressed)
        self.assertIn("press any key", text)
        self.assertNotIn(chr(0x2801), text)

    def test_frames_that_cannot_be_read_leave_the_text(self):
        whole = brl2(10, 3, 2)
        second = brl2(10, 3, 1)[brl.HEADER.size:]  # a block of its own, without the header
        for name, data in (("cut", whole[:-9]), ("damaged", whole[:40] + b"\0" * 9 + whole[49:]),
                           ("cut after a good block", whole + second[:-9])):
            with self.subTest(name):
                pressed, text = self.play(self.write("bad.brl", data), FakeKeys(after=6))
                self.assertTrue(pressed)
                self.assertIn("press any key", text)
                self.assertTrue(text.endswith("\x1b[?25h"), "the cursor comes back")
        with self.subTest("the file is gone after its header was read"):
            path, real = self.write("gone.brl", whole), finale.fitting

            def fitting(*arguments):
                found = real(*arguments)
                path.unlink()
                return found

            with mock.patch.object(finale, "fitting", fitting):
                pressed, text = self.play(path, FakeKeys(after=6))
            self.assertTrue(pressed)
            self.assertNotIn(chr(0x2801), text)

    def test_without_escape_sequences_the_text_waits_for_a_key(self):
        out = io.StringIO()
        with mock.patch.object(finale.shutil, "get_terminal_size", return_value=(40, 20)):
            self.assertTrue(finale.Finale(None, out, FakeKeys(after=2), vt=False).run())
        self.assertEqual(out.getvalue(), "press any key".center(40).rstrip() + "\n")


class LayerFinaleTest(BrlBase):
    def layer(self, name: str, finale_path: str | None) -> Path:
        root = self.folder / name
        (root / "media").mkdir(parents=True)
        (root / "media" / "logo.brl").write_bytes(brl2(4, 2, 1))
        data = {"name": name, **({"finale": finale_path} if finale_path is not None else {})}
        (root / "layer.json").write_text(json.dumps(data), encoding="utf-8")
        return root

    def test_the_last_layer_with_an_animation_gives_it(self):
        first, plain = Layer.load(self.layer("one", "media/logo.brl")), Layer.load(self.layer("two", None))
        self.assertEqual(LayerStack([first, plain]).finale(), first.root / "media" / "logo.brl")
        self.assertIsNone(LayerStack([plain]).finale())

    def test_an_animation_outside_the_layer_or_missing_is_refused(self):
        for index, path in enumerate(("../outside.brl", "media/none.brl")):
            with self.subTest(path=path), self.assertRaises(LayerError):
                Layer.load(self.layer(f"bad{index}", path))


if __name__ == "__main__":
    unittest.main()
