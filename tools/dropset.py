#!/usr/bin/env python3
"""Parse and patch Crimson Desert dropsetinfo body/header tables.

The 2.06.01 table layout (used from v2.2.0, unchanged in 2.07.01 / v2.3.0):

* The header starts with a two-byte prefix (b'<<' in 2.06.01, b'=<' in
  2.07.01; the first byte is a revision counter and is copied through
  unchanged), then one variable-length entry per record:
  ``u32 key``, ``u32 name_len``, ``name[name_len]``, ``u32 body_offset``,
  ``u32 body_size``. Record names live in the header, not the body.
* Each body record starts at its key (no name). After a ``u32 key`` comes a
  sequential ``u32 rec_index`` (0..n-1), then ``is_blocked``,
  ``is_equal_percent``, ``drop_roll_type`` (three u8s), ``nee_slot_count``
  (u16), tag, roll_count, and the drop list.
* A present list entry has a 7-byte field after the dtag (four u32s in
  2.05.00) and no extra u8 after the enchant u16.

``load_index`` / ``write_table`` convert to and from an in-memory record
that still starts with a length-prefixed name, so ``rec_name`` keeps working.
"""
from __future__ import annotations

import struct
from typing import Iterable

# Trailing bytes after the common drop-entry fields, keyed by the entry's dtag.
# Taken from the 2.05.00 / 2.06.01 table layouts. Do not invent tags.
VARIANT_TAIL = {
    0: 4,
    1: 4,
    2: 4,
    3: 4,
    4: 4,
    5: 4,
    6: 4,
    7: 34,
    8: 34,
    9: 4,
    0xA: 8,
    0xB: 0,
    0xC: 4,
    0xD: 5,
    16: 10,
    0xE: 3,
    0xF: 34,
    0x11: 2,
}

# Body record header after the in-memory name: key, rec_index, 3 flags, slot, tag, roll, nlist.
RECORD_HEADER_SIZE = 25  # <I I BBB H I I I>
# After dtag: 7-byte field, four u64s, u16 enchant. No trailing u8.
ENTRY_AFTER_DTAG = 7 + 8 + 8 + 8 + 8 + 2
ARTIFACT_ENTRY_SIZE = 55


def _pack_name(name: str) -> bytes:
    raw = name.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def load_index(body: bytes, hdr: bytes) -> tuple[bytes, list[tuple[int, bytes]]]:
    # The first prefix byte is a table revision counter ('<' in 2.06.01, '=' in
    # 2.07.01); the second has been '<' in every version. The prefix is copied
    # through verbatim, and the strict span checks below catch any layout change.
    if len(hdr) < 2 or hdr[1:2] != b"<":
        raise ValueError(f"unexpected dropset header prefix: {hdr[:2]!r}")
    recs: list[tuple[int, bytes]] = []
    off = 2
    while off < len(hdr):
        if off + 8 > len(hdr):
            raise ValueError(f"truncated header entry at {off}")
        key, name_len = struct.unpack_from("<II", hdr, off)
        off += 8
        if off + name_len + 8 > len(hdr):
            raise ValueError(f"truncated header name/span at {off} key={key}")
        name = hdr[off : off + name_len]
        off += name_len
        body_off, body_sz = struct.unpack_from("<II", hdr, off)
        off += 8
        if body_off + body_sz > len(body):
            raise ValueError(f"record {key} spans {body_off}+{body_sz} past body {len(body)}")
        recs.append((key, struct.pack("<I", name_len) + name + body[body_off : body_off + body_sz]))
    if off != len(hdr):
        raise ValueError(f"header has {len(hdr) - off} trailing bytes")
    return hdr[:2], recs


def write_table(prefix: bytes, recs: Iterable[tuple[int, bytes]]) -> tuple[bytes, bytes]:
    body = bytearray()
    hdr = bytearray(prefix)
    for key, raw in recs:
        name_end = cstr_end(raw)
        name = raw[4:name_end]
        payload = raw[name_end:]
        off = len(body)
        hdr += struct.pack("<II", key, len(name))
        hdr += name
        hdr += struct.pack("<II", off, len(payload))
        body += payload
    return bytes(body), bytes(hdr)


def cstr_end(b: bytes, off: int = 0) -> int:
    ln = struct.unpack_from("<I", b, off)[0]
    return off + 4 + ln


def rec_name(b: bytes) -> str:
    end = cstr_end(b)
    return b[4:end].decode("utf-8")


def parse_record(b: bytes) -> dict:
    off = cstr_end(b)
    key, rec_index, is_blocked, is_eq, roll_type, slot, tag, roll_count, nlist = struct.unpack_from(
        "<IIBBB H II I", b, off
    )
    list_start = off + RECORD_HEADER_SIZE
    off = list_start
    entries = []
    for _ in range(nlist):
        start = off
        presence = b[off]
        off += 1
        if presence == 0:
            entries.append(b[start:off])
            continue
        off += 8
        dtag = b[off]
        off += 1
        off += ENTRY_AFTER_DTAG
        tail = VARIANT_TAIL.get(dtag)
        if tail is None:
            raise ValueError(f"unknown tag {dtag} at {start} in key={key}")
        off += tail
        entries.append(b[start:off])
    trailer = b[off:]
    if len(trailer) < 28:
        raise ValueError(f"short trailer {len(trailer)} key={key}")
    need, total, skip = struct.unpack_from("<QQQ", trailer, 0)
    return {
        "key": key,
        "rec_index": rec_index,
        "nlist": nlist,
        "list_count_off": list_start - 4,
        "entries": entries,
        "trailer": trailer,
        "need": need,
        "total": total,
        "skip": skip,
        "raw": b,
    }


def make_artifact_entry(item_key: int, rate: int) -> bytes:
    entry = (
        bytes([1])
        + struct.pack("<Q", item_key)
        + bytes([0])
        + bytes(7)
        + struct.pack("<Q", rate)
        + struct.pack("<Q", 0)
        + struct.pack("<Q", 1)
        + struct.pack("<Q", 1)
        + struct.pack("<H", 65535)
        + struct.pack("<I", item_key)
    )
    if len(entry) != ARTIFACT_ENTRY_SIZE:
        raise RuntimeError(f"artifact entry size {len(entry)} != {ARTIFACT_ENTRY_SIZE}")
    return entry


def patch_record(raw: bytes, item_key: int, rate: int) -> bytes:
    p = parse_record(raw)
    new_count = p["nlist"] + 1
    entry = make_artifact_entry(item_key, rate)
    new_total = p["total"] + rate
    new_trailer = struct.pack("<Q", p["need"]) + struct.pack("<Q", new_total) + p["trailer"][16:]
    head = bytearray(raw[: p["list_count_off"]])
    head += struct.pack("<I", new_count)
    return bytes(head) + b"".join(p["entries"]) + entry + new_trailer


def verify_patch(
    vanilla_recs: list[tuple[int, bytes]],
    patched_recs: list[tuple[int, bytes]],
    target_keys: set[int],
    item_key: int,
    rate: int,
) -> list[int]:
    """Raise if anything other than the appended artifact entry and total bump differs."""
    if len(vanilla_recs) != len(patched_recs):
        raise RuntimeError(f"record count {len(vanilla_recs)} vs {len(patched_recs)}")
    if [k for k, _ in vanilla_recs] != [k for k, _ in patched_recs]:
        raise RuntimeError("key order changed")
    artifact = make_artifact_entry(item_key, rate)
    changed: list[int] = []
    for (vk, vb), (pk, pb) in zip(vanilla_recs, patched_recs):
        if vk != pk:
            raise RuntimeError("key mismatch")
        if vb == pb:
            if vk in target_keys:
                raise RuntimeError(f"target key {vk} was not changed")
            continue
        if vk not in target_keys:
            raise RuntimeError(f"non-target key {vk} changed")
        vp, pp = parse_record(vb), parse_record(pb)
        if pp["nlist"] != vp["nlist"] + 1:
            raise RuntimeError(f"{vk} nlist {vp['nlist']} -> {pp['nlist']}")
        if pp["entries"][:-1] != vp["entries"]:
            raise RuntimeError(f"{vk} existing entries changed")
        if pp["entries"][-1] != artifact:
            raise RuntimeError(f"{vk} appended entry mismatch")
        if pp["total"] != vp["total"] + rate:
            raise RuntimeError(f"{vk} total {vp['total']} -> {pp['total']}")
        if pp["need"] != vp["need"] or pp["skip"] != vp["skip"]:
            raise RuntimeError(f"{vk} trailer neighbours changed")
        if pp["trailer"][16:] != vp["trailer"][16:]:
            raise RuntimeError(f"{vk} trailer tail changed")
        if rec_name(vb) != rec_name(pb):
            raise RuntimeError(f"{vk} name changed")
        changed.append(vk)
    if set(changed) != target_keys:
        raise RuntimeError(f"changed {len(changed)} expected {len(target_keys)}")
    return changed
