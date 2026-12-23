"""Local fixtures only, without live vendor calls."""
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from stocktopic.providers import dcag_tcp as tcp
from stocktopic.providers.ccw import CCWError


class TransportTests(unittest.TestCase):
    def test_exact_reads_and_cut_off_frame(self):
        sock = Mock()
        sock.recv.side_effect = [b"ab", b"c", b"d", b""]
        stream = tcp.Stream(sock, time.monotonic() + 30)
        self.assertEqual(stream.read(4), b"abcd")
        with self.assertRaisesRegex(CCWError, "tcp_short_frame"):
            stream.read(2)
        with self.assertRaisesRegex(CCWError, "tcp_frame_size"):
            stream.read(tcp.MAX_FRAME + 1)
        self.assertEqual(sock.recv.call_count, 4)

    def test_no_connection_to_unapproved_destinations(self):
        remote = tcp.Peer("feed.invalid", 10001)
        with (patch.object(tcp.socket, "getaddrinfo") as resolve,
              patch.object(tcp.socket, "socket") as create):
            with (self.assertRaisesRegex(CCWError, "tcp_peer_mismatch"),
                  tcp.connect(tcp.Peer("other.invalid", 10001), pinned=remote, deadline=0)):
                self.fail("unexpected connection")
            resolve.assert_not_called()
            resolve.return_value = [(2, 1, 6, "", ("127.0.0.1", 10001))]
            with (self.assertRaisesRegex(CCWError, "tcp_unsafe_peer"),
                  tcp.connect(remote, pinned=remote, deadline=0)):
                self.fail("unexpected connection")
            create.assert_not_called()

    def test_normalize_documented_fields_without_fabricating_time(self):
        item = {"code": "000001.SZ", "price": "13.23", "change_percent": "0",
                "total_hands": 123, "amount": 23400}
        result = tcp.normalized(item)
        self.assertEqual((result["f12"], result["f13"]), ("000001", 0))
        self.assertEqual((result["f2"], result["f3"], result["f5"]), (13.23, 0, 123))
        self.assertIsNone(result["f124"])
        self.assertEqual(tcp.normalized(item, 1797912000)["f124"], 1797912000)

    def test_truncated_or_inconsistent_pages_fail(self):
        first = tcp.QuotePage(2, [{"code": "000001"}])
        for error, page in [
            ("total_changed", tcp.QuotePage(3, [{"code": "600001"}])),
            ("duplicate_code", first), ("partial_page", tcp.QuotePage(2, [])),
        ]:
            with (patch.object(tcp, "SIZE", 1), self.assertRaisesRegex(CCWError, error)):
                list(tcp.batches(Mock(side_effect=[first, page]), progress={},
                                 deadline=time.monotonic()+10))

    def test_outline_hides_credentials_addresses_and_packets(self):
        folder = Path(__file__).resolve().parents[1] / "scripts"
        with patch.object(sys, "path", [str(folder), *sys.path]):
            import tcp_spec
        code = """import socket
HOST = 'internal.invalid'
TOKEN = 'private-key'
packet = b'abc123'
payload = struct.pack('<I', 100)
raise RuntimeError('must not run')"""
        result = tcp_spec.outline({"python_example": code,
                                   "connection": {"host": "internal.invalid", "port": 42197}})
        for text in ("internal.invalid", "42197", "private-key", "abc123", "must not run"):
            self.assertNotIn(text, result)
        self.assertIn("struct.pack('<I', 100)", result)
