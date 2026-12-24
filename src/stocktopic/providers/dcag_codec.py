"""Native dcag v1 codec. Downloaded examples are parsed as data only at setup."""
from __future__ import annotations

import ast
import json
import math
import re
import struct
import time
import zlib
from dataclasses import dataclass

from .ccw import CCWError
from .dcag_tcp import Peer, QuotePage, batches, connect

# Wire order is part of the contract. Labels, units and executable statements never
# enter the configuration. The only variable formats are single scalar types.
COLUMNS = (
    (16, "previous_close"), (3, "price"), (4, "change_percent"), (5, "change_amount"),
    (13, "speed_percent"), (14, "turnover_percent"), (9, "total_hands"),
    (10, "current_hands"), (293, "amount"), (15, "volume_ratio"), (78, "net_inflow"),
    (220, "net_inflow_speed"), (18, "high"), (19, "low"), (20, "amplitude_percent"),
    (240, "rising_days"), (241, "month_change_percent"), (242, "year_change_percent"),
    (243, "one_month_change_percent"), (244, "one_year_change_percent"), (12, "pe"),
    (21, "pb"), (23, "total_market_value"), (25, "float_market_value"), (17, "open"),
)
IDS = (2, 1, *(i for i, _ in COLUMNS))
PRICES = {16, 3, 5, 18, 19, 17}
HUNDREDTHS = {4, 13, 14, 15, 20, 241, 242, 243, 244, 12, 21}
TEN_THOUSANDS = {78, 23, 25}


@dataclass(frozen=True)
class Plan:
    host: str
    port: int
    timeout: float
    interval: float
    command: int
    market: int
    layout: str
    formats: str
    mask: int

    def __post_init__(self):
        for n, lower, upper in ((self.port, 1, 65535), (self.command, 0, 65535),
                                (self.market, 0, 255), (self.mask, 0, 2**64-1)):
            if type(n) is not int or not lower <= n <= upper:
                raise CCWError("tcp_invalid_parameters")
        if (not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", self.host)
                or not math.isfinite(self.timeout) or not 0 < self.timeout <= 120
                or not 0 <= self.interval <= 10
                or not re.fullmatch("[bBhHiIlLqQ]{10}", self.layout)
                or not re.fullmatch("[bBhHiIlLqQfd]{25}", self.formats)):
            raise CCWError("tcp_invalid_parameters")


def _function(node, name):
    return next(n for n in node.body if isinstance(n, ast.FunctionDef) and n.name == name)


def _numbers(func, owner):
    # In a list comprehension the item precedes the length in SOURCE order.
    calls = [n for n in ast.walk(func) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "number"
             and isinstance(n.func.value, ast.Name) and n.func.value.id == owner
             and len(n.args) == 1 and isinstance(n.args[0], ast.Constant)]
    return "".join(n.args[0].value for n in sorted(calls, key=lambda n: (n.lineno, n.col_offset)))


def _extract(info):
    source = info["python_example"]
    if not isinstance(source, str) or not 0 < len(source) <= 100_000:
        raise CCWError("tcp_example_size")
    tree = ast.parse(source)
    if sum(1 for _ in ast.walk(tree)) > 12000:
        raise CCWError("tcp_example_size")
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    specs = next(n.value for n in tree.body if isinstance(n, ast.Assign)
                 and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "SPECS")
    columns = [tuple(x.value for x in row.elts[:3]) for row in specs.elts]
    if tuple(row[:2] for row in columns) != COLUMNS:
        raise CCWError("tcp_column_mismatch")
    formats = "".join(fmt for _, _, fmt in columns)
    parser = _function(tree, "parse_payload")
    layout = _numbers(parser, "reader") + _numbers(_function(classes["Reader"], "text"), "self")
    mask = next(n.value.value for n in ast.walk(parser) if isinstance(n, ast.AugAssign)
                and isinstance(n.op, ast.BitAnd) and isinstance(n.value, ast.Constant))
    init = _function(classes["DcagClient"], "__init__")
    # Match the version and method declared in the example's constructor.
    for check in ast.walk(init):
        if (isinstance(check, ast.Compare) and isinstance(check.left, ast.Call)
                and isinstance(check.left.func, ast.Attribute) and check.left.func.attr == "get"
                and isinstance(check.ops[0], ast.NotEq)):
            key = check.left.args[0].value
            if info.get(key) != check.comparators[0].value:
                raise CCWError("tcp_unknown_schema")
    assignment = next(n for n in init.body if isinstance(n, ast.Assign)
                      and isinstance(n.targets[0], ast.Attribute)
                      and n.targets[0].attr == "page_interval")
    index = next(n for n in ast.walk(assignment.value) if isinstance(n, ast.Subscript)
                 and isinstance(n.value, ast.Subscript))
    interval = float(info[index.value.slice.value][index.slice.value])
    page = _function(classes["DcagClient"], "fetch_page")
    command = next(n.slice.value for n in ast.walk(page) if isinstance(n, ast.Subscript)
                   and isinstance(n.value, ast.Attribute) and n.value.attr == "protocol"
                   and isinstance(n.slice, ast.Constant) and n.slice.value != "market")
    protocol = info["protocol"]
    peer = info["connection"]
    return Plan(peer["host"], peer["port"], float(peer["timeout"]), interval,
                protocol[command], protocol["market"], layout, formats, mask)


def extract(info):
    try:
        return _extract(info)
    except CCWError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError, SyntaxError, IndexError,
            StopIteration, RecursionError, OverflowError):
        raise CCWError("tcp_unknown_schema") from None


def request(plan, offset, size):
    body = struct.pack("<HHBHBHHBB", 1, 1, plan.market, 1, 1, offset, size, 1, len(IDS))
    body += struct.pack("<" + "H"*len(IDS), *IDS)
    return b"{" + struct.pack("<HHH", plan.command, 130, len(body)) + body + b"}"


def frame(stream, plan):
    marker, command, flags, length = struct.unpack("<BHHH", stream.read(7))
    if marker != 123 or command != plan.command or flags not in (128, 130):
        raise CCWError("tcp_bad_header")
    payload = stream.read(length)
    if stream.read(1) != b"}":
        raise CCWError("tcp_bad_trailer")
    if flags == 128:
        return payload
    if length < 4:
        raise CCWError("tcp_compressed_size")
    expected, compressed = struct.unpack_from("<HH", payload)
    if compressed != length - 4:
        raise CCWError("tcp_compressed_size")
    decoder = zlib.decompressobj()
    try:
        result = decoder.decompress(payload[4:], expected + 1)
    except zlib.error:
        raise CCWError("tcp_compression") from None
    if (len(result) != expected or not decoder.eof or decoder.unused_data
            or decoder.unconsumed_tail):
        raise CCWError("tcp_compression")
    return result


class Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, fmt):
        spec = struct.Struct("<" + fmt)
        if self.pos + spec.size > len(self.data):
            raise CCWError("tcp_truncated")
        result = spec.unpack_from(self.data, self.pos)
        self.pos += spec.size
        return result

    def text(self, fmt):
        size, = self.take(fmt)
        if not 0 <= size <= len(self.data) - self.pos:
            raise CCWError("tcp_invalid_text")
        self.pos += size
        try:
            return self.data[self.pos-size:self.pos].decode("utf-8")
        except UnicodeError:
            raise CCWError("tcp_invalid_text") from None


def decode(data, plan, offset, size):
    reader = Reader(data)
    fmt = plan.layout
    if reader.take(fmt[:4]) != (1, 1, plan.market, 1):
        raise CCWError("tcp_metadata")
    if reader.take(fmt[5]) != (len(IDS),) or reader.take(fmt[4]*len(IDS)) != IDS:
        raise CCWError("tcp_column_mismatch")
    total, count = reader.take(fmt[6:8])
    if count != max(0, min(size, total-offset)):
        raise CCWError("partial_page")
    rows = []
    for _ in range(count):
        decimals, = reader.take(fmt[8])
        if not 0 <= decimals <= 8:
            raise CCWError("tcp_precision")
        name, code = reader.text(fmt[9]), reader.text(fmt[9])[-6:]
        if not re.fullmatch("[0-9]{6}", code):
            raise CCWError("tcp_bad_code")
        row = {"name": name, "code": code}
        for (field, key), value in zip(COLUMNS, reader.take(plan.formats), strict=True):
            if field in PRICES:
                value /= 10**decimals
            elif field in HUNDREDTHS:
                value /= 100
            elif field in TEN_THOUSANDS:
                value *= 10000
            elif field == 10:
                value = int(value) & plan.mask
            row[key] = value
        rows.append(row)
    if reader.pos != len(data):
        raise CCWError("tcp_trailing_data")
    return QuotePage(total, rows)


def tcp_pages(config, *, progress):
    try:
        plan = Plan(**json.loads(config))
    except (TypeError, ValueError, OverflowError):
        raise CCWError("tcp_config_required") from None
    peer = Peer(plan.host, plan.port)
    deadline = time.monotonic() + 150

    def fetch(page, size):
        if page > 1:
            delay = max(0.2, plan.interval)
            if time.monotonic() + delay >= deadline:
                raise CCWError("tcp_deadline")
            time.sleep(delay)
        offset = (page - 1) * size
        end = min(deadline, time.monotonic() + plan.timeout)
        with connect(peer, pinned=peer, deadline=end) as stream:
            stream.send(request(plan, offset, size))
            payload = frame(stream, plan)
        return decode(payload, plan, offset, size)

    yield from batches(fetch, progress=progress, deadline=deadline)
