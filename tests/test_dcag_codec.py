"""Only synthetic protocol examples and in-memory quote frames."""
import io
import json
import struct
import unittest
import zlib
from dataclasses import asdict
from unittest.mock import patch

from stocktopic.providers import dcag_codec as codec
from stocktopic.providers.ccw import CCWError


def descriptor():
    specs = tuple((i, key, "i", 1, "", "") for i, key in codec.COLUMNS)
    source = f"""
raise SystemExit("This must never run")
SPECS = {specs!r}
class Reader:
    def text(self):
        size = self.number('B')
def parse_payload(payload, market, page_size, offset):
    metadata = reader.number('H'), reader.number('H'), reader.number('B'), reader.number('B')
    fields = [reader.number('H') for _ in range(reader.number('B'))]
    total, count = reader.number('I'), reader.number('H')
    decimals = reader.number('B')
    value = reader.number(fmt)
    value &= 2147483647
class DcagClient:
    def __init__(self, info):
        if info.get('method') != 'dcag' or info.get('schema_version') != 1:
            raise ValueError()
        self.page_interval = float(info['rate_limit']['page_interval'])
    def fetch_page(self):
        command, market = self.protocol['command'], self.protocol['market']
"""
    return {"schema_version": 1, "method": "dcag",
            "connection": {"host": "quotes.invalid", "port": 1234, "timeout": 7},
            "rate_limit": {"page_interval": 0.3}, "protocol": {"command": 42, "market": 1},
            "python_example": source, "key": "not-stored"}


def sample():
    values = [1230, 1107, -1000, -123, -400, 120, 900, -2147483647, 9999, 200, -50]
    values += [0] * 14
    return (struct.pack("<HHBBB27HIHB", 1, 1, 1, 1, 27, *codec.IDS, 1, 1, 2)
            + b"\x03" + "股".encode() + b"\x08SH600001" + struct.pack("<25i", *values))


def packet(payload, flags=128):
    return b"{" + struct.pack("<HHH", 42, flags, len(payload)) + payload + b"}"


class CodecTests(unittest.TestCase):
    def setUp(self):
        self.plan = codec.extract(descriptor())

    def test_local_only_extraction(self):
        self.assertEqual(self.plan.layout, "HHBBHBIHBB")
        self.assertEqual(self.plan.interval, 0.3)
        self.assertNotIn("not-stored", str(self.plan))
        with self.assertRaises(CCWError):
            codec.extract(dict(descriptor(), schema_version=2))
        for old, new in [("previous_close", "open"), ("'i'", "get_type()"),
                         ("'i'", "'x'"), ("2147483647", "mask()")]:
            info = descriptor()
            info["python_example"] = info["python_example"].replace(old, new)
            with self.assertRaises(CCWError):
                codec.extract(info)

    def test_frame_and_scan(self):
        raw = sample()
        zipped = zlib.compress(raw)
        compressed = struct.pack("<HH", len(raw), len(zipped)) + zipped
        for data in [packet(raw), packet(compressed, 130)]:
            with patch.object(codec, "connect") as connect:
                stream = connect.return_value.__enter__.return_value
                stream.read.side_effect = io.BytesIO(data).read
                progress = {}
                pages = list(codec.tcp_pages(json.dumps(asdict(self.plan)), progress=progress))
                sent = stream.send.call_args.args[0]
                self.assertEqual(sent, packet(struct.pack("<HHBHBHHBB27H", 1, 1, 1, 1, 1,
                                                         0, 100, 1, 27, *codec.IDS), 130))
                self.assertEqual(progress["source_total"], 1)
                row = pages[0][0]
                self.assertEqual((row["f12"], row["f14"], row["f124"]), ("600001", "股", None))
                self.assertEqual((row["f2"], row["f3"], row["f62"]), (11.07, -10, -500000))
        self.assertEqual(codec.decode(raw, self.plan, 0, 100).rows[0]["current_hands"], 1)

    def test_reject_bad_frames_and_trailing_bytes(self):
        raw = sample()
        zipped = zlib.compress(raw)
        for data in [packet(raw, 129), packet(raw)[:-1]+b"x", packet(b"abc", 130),
                     packet(struct.pack("<HH", 3, len(zipped)) + zipped, 130),
                     packet(struct.pack("<HH", len(raw), len(zipped)+1) + zipped + b"x", 130)]:
            with self.assertRaises(CCWError):
                codec.frame(io.BytesIO(data), self.plan)
        for data in [raw[:7] + b"x" + raw[8:], raw[:-1], raw+b"x", raw[:10]]:
            with self.assertRaises(CCWError):
                codec.decode(data, self.plan, 0, 100)
