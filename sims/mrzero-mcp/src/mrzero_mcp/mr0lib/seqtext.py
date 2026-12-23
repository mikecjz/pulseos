"""Byte-level helpers for Pulseq 1.4 and 1.5 .seq files (8-column [BLOCKS]).

The carrier .seq is written by editing the text of the master file, not by
re-exporting through pypulseq: every RF, gradient, ADC and shape definition
stays byte-identical, only [BLOCKS] (which blocks, which durations) and
[DEFINITIONS] change. The file is then re-signed with MD5 in the input's
own trailer layout (or a standard trailer if the input was unsigned).
"""
from __future__ import annotations

import hashlib
import re

SIG_SEP = b"\n[SIGNATURE]\n"
DEFAULT_TRAILER = (b"# This is the hash of the Pulseq file, calculated right before the [SIGNATURE] section was added\n"
                   b"# It can be reproduced/verified with md5sum if the file trimmed to the position right above [SIGNATURE]\n"
                   b"# The new line character preceding [SIGNATURE] BELONGS to the signature (and needs to be stripped away for recalculating/verification)\n"
                   b"Type md5\nHash 00000000000000000000000000000000\n")


def unsigned_body(data: bytes):
    """Split a .seq into (body, trailer, old_hash). Unsigned files get a standard trailer."""
    n = data.count(SIG_SEP)
    if n == 0:
        body = data.rstrip(b"\n") + b"\n"
        return body, DEFAULT_TRAILER, b"0" * 32
    if n != 1:
        raise ValueError("More than one [SIGNATURE] section")
    body, trailer = data.split(SIG_SEP)
    m = re.search(rb"^Hash ([0-9a-f]{32})$", trailer, re.M)
    if b"Type md5\n" not in trailer or not m:
        raise ValueError("MD5 signature missing")
    if hashlib.md5(body).hexdigest().encode() != m[1]:
        raise ValueError("Input signature mismatch: the file was edited after signing")
    return body, trailer, m[1]


def sign(body: bytes, trailer_template: bytes, old_hash: bytes) -> bytes:
    new_hash = hashlib.md5(body).hexdigest().encode()
    trailer = trailer_template.replace(b"Hash " + old_hash, b"Hash " + new_hash)
    if trailer.count(b"Hash " + new_hash) != 1:
        raise ValueError("Could not place new hash")
    return body + SIG_SEP + trailer


def section(body: bytes, name: str):
    """(start, end) byte offsets of the lines after '[name]\\n' up to the next blank line."""
    tag = b"[" + name.encode() + b"]\n"
    if body.count(tag) != 1:
        raise ValueError(f"Section {name} missing or duplicated")
    start = body.index(tag) + len(tag)
    end = body.find(b"\n\n", start)
    end = len(body) if end < 0 else end + 1
    return start, end


def definitions(body: bytes) -> dict[str, str]:
    s, e = section(body, "DEFINITIONS")
    out = {}
    for line in body[s:e].decode("ascii").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, value = (line.split(None, 1) + [""])[:2]
        if key in out:
            raise ValueError("Duplicate definition " + key)
        out[key] = value.strip()
    return out


def block_rows(body: bytes) -> list[list[int]]:
    """[BLOCKS] rows as [id, dur, rf, gx, gy, gz, adc, ext] (dur in BlockDurationRaster units)."""
    if b"[VERSION]\nmajor 1\nminor 4\n" not in body and b"[VERSION]\nmajor 1\nminor 5\n" not in body:
        raise ValueError("Pulseq 1.4.x or 1.5.x file expected")
    s, e = section(body, "BLOCKS")
    rows = []
    for line in body[s:e].splitlines():
        if not line.strip() or line.lstrip().startswith(b"#"):
            continue
        vals = list(map(int, line.split()))
        if len(vals) != 8:
            raise ValueError("Expected Pulseq 1.4 eight-column blocks")
        rows.append(vals)
    if [r[0] for r in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("Block ids are not 1..N in order")
    return rows


def replace_blocks(body: bytes, rows: list[list[int]]) -> bytes:
    """Renumber rows 1..N and write them into [BLOCKS]."""
    s, e = section(body, "BLOCKS")
    text = "".join(" ".join(map(str, [k, *r[1:]])) + "\n" for k, r in enumerate(rows, 1)).encode()
    return body[:s] + text + body[e:]


def replace_definitions(body: bytes, defs: dict[str, str]) -> bytes:
    s, e = section(body, "DEFINITIONS")
    return body[:s] + "".join(f"{k} {v}\n" for k, v in defs.items()).encode() + body[e:]
