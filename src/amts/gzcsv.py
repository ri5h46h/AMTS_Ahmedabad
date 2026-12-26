"""Read and write the collector's .csv.gz files.

The same layout as the Delhi collector: one file per Indian day, and every write adds ONE new gzip block to
the end (a gzip file may hold many blocks; gzip, zcat and Python's gzip module read them as one file).
Appending never rewrites what is already saved, so a crash can only damage the block being written.

Blocks are written for a batch of rows, not for one row: gzip squeezes a long run of similar rows far better
than one row at a time (on a real saved day: 1 row per block = 1.1 times smaller, 50 rows = 4 times, whole file = 4.7 times).
"""

from __future__ import annotations

import csv
import gzip
import io
import zlib
from collections.abc import Sequence
from typing import Any

LEVEL = 6
_STEP = 1 << 16


def pack(columns: Sequence[str] | None, rows: Sequence[Sequence[Any]]) -> bytes:
    """One gzip block holding the rows (and the header line when columns is given). mtime 0: same input, same bytes."""
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    if columns is not None:
        w.writerow(columns)
    w.writerows(rows)
    return gzip.compress(buf.getvalue().encode("utf-8"), LEVEL, mtime=0)


def split_blocks(data: bytes) -> tuple[list[bytes], int, bool]:
    """Cut a byte string into its complete gzip blocks.

    Returns (decompressed blocks, number of bytes they used, damaged). When the end is not a complete block
    (still being written, or cut by a crash) it is left out and `used` stops before it. `damaged` is True only when
    the bytes are not gzip at all from that point.
    """
    mv = memoryview(data)
    n, pos, out = len(data), 0, []
    while pos < n:
        d = zlib.decompressobj(wbits=31)
        parts: list[bytes] = []
        p = pos
        while p < n and not d.eof:
            chunk = mv[p : p + _STEP]
            try:
                parts.append(d.decompress(chunk))
            except zlib.error:
                return out, pos, True
            p += len(chunk)
        if not d.eof:
            return out, pos, False
        pos = p - len(d.unused_data)
        out.append(b"".join(parts))
    return out, pos, False


def first_line(data: bytes) -> str:
    """The first text line of a file, without reading all of it. '' for an empty or unreadable file."""
    d = zlib.decompressobj(wbits=31)
    try:
        text = d.decompress(data[:_STEP])
    except zlib.error:
        return ""
    return text.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()


def read_dicts(data: bytes) -> tuple[list[dict[str, str]], bool]:
    """All rows of a .csv.gz as dicts, and whether the end was cut or damaged (the rows before it are still returned)."""
    blocks, used, damaged = split_blocks(data)
    cut = damaged or used < len(data)
    text = b"".join(blocks).decode("utf-8", errors="replace")
    return list(csv.DictReader(io.StringIO(text, newline=""))), cut
