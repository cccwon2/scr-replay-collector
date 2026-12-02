import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from scr_collector import replay  # noqa: E402

HEADER_SIZE = 633


def _section(chunks):
    out = struct.pack("<II", 0, len(chunks))
    for chunk in chunks:
        out += struct.pack("<I", len(chunk)) + chunk
    return out


def make_rep(frames: int, magic: bytes = b"seRS", compress: bool = True) -> bytes:
    """Build a synthetic modern .rep container with the given header frame count."""
    header = bytearray(HEADER_SIZE)
    struct.pack_into("<I", header, 1, frames)
    pack = zlib.compress if compress else (lambda data: data)
    data = _section([pack(magic)])
    if magic == b"seRS":
        data += struct.pack("<I", 0)
    data += _section([pack(bytes(header))])
    return data + _section([zlib.compress(b"\x00" * 64)])


class ReadReplayDurationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def write(self, data: bytes, name="x.rep") -> Path:
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def test_remastered_sers(self):
        self.assertEqual(replay.read_replay_duration(self.write(make_rep(2000))), 84.0)
        self.assertEqual(replay.read_replay_duration(self.write(make_rep(5000))), 210.0)

    def test_legacy_zlib_rers(self):
        self.assertEqual(replay.read_replay_duration(self.write(make_rep(2000, b"reRS"))), 84.0)
        self.assertEqual(replay.read_replay_duration(self.write(make_rep(5000, b"reRS"))), 210.0)

    def test_accepts_str_path(self):
        self.assertEqual(replay.read_replay_duration(str(self.write(make_rep(2000)))), 84.0)

    def test_raw_uncompressed_chunks(self):
        self.assertEqual(
            replay.read_replay_duration(self.write(make_rep(2000, compress=False))), 84.0
        )

    def test_zero_frames(self):
        self.assertEqual(replay.read_replay_duration(self.write(make_rep(0))), 0.0)

    def test_not_a_zlib_rep_returns_none(self):
        for name, data in {
            "empty": b"",
            "text": b"replay-bytes-A" * 100,
            "pkware_like": bytes(range(256)) * 8,
            "wrong_magic": make_rep(2000, b"XXXX"),
        }.items():
            with self.subTest(name=name):
                self.assertIsNone(replay.read_replay_duration(self.write(data, name)))

    def test_truncated_returns_none(self):
        full = make_rep(2000)
        header_end = len(full) - len(_section([zlib.compress(b"\x00" * 64)]))
        for cut in (1, 7, 8, 11, 20, 30, header_end - 1):
            with self.subTest(cut=cut):
                self.assertIsNone(replay.read_replay_duration(self.write(full[:cut])))

    def test_corrupt_zlib_returns_none(self):
        data = bytearray(make_rep(2000))
        data[14:18] = b"\x78\xff\xff\xff"
        self.assertIsNone(replay.read_replay_duration(self.write(bytes(data))))

    def test_short_header_returns_none(self):
        data = _section([zlib.compress(b"seRS")]) + struct.pack("<I", 0)
        data += _section([zlib.compress(b"\x00\x01")])
        self.assertIsNone(replay.read_replay_duration(self.write(data)))

    def test_oversized_chunk_returns_none(self):
        data = _section([zlib.compress(b"seRS")]) + struct.pack("<I", 0)
        data += _section([zlib.compress(b"\x00" * (4 << 20))])
        self.assertIsNone(replay.read_replay_duration(self.write(data)))

    def test_missing_file_returns_none(self):
        self.assertIsNone(replay.read_replay_duration(self.tmp / "missing.rep"))


if __name__ == "__main__":
    unittest.main()
