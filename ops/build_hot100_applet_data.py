#!/usr/bin/env python3
"""Rebuild the chart data for the "Hot 100 by alpha" applet.

Input is the public Billboard Hot 100 CSV from utdata/rwd-billboard-data
(data-out/hot-100-current.csv). Output is src/static/applets/hot-100-by-alpha.data.js,
which sets window.HOT100_DATA = {hex, last}: a gzipped, hex-encoded blob of every
song's weekly positions, and the date of the latest chart in the file. Hex rather than
base64 limits the blob's letters to a-f, so it doesn't spell out stray words.

Blob layout (little-endian), before gzip:
  header   u32 week count, u32 song count, u32 position-stream length,
           then the first chart date as 10 ASCII bytes
  songs    per song: u16 index of its first chart week, u32 offset into the stream
  stream   per song, its positions (1-100) in week order; a 0 byte marks a gap and is
           followed by a u16 count of chart weeks skipped before the next position
  years    u16 calendar year of each chart week
  names    JSON array of [title, performer], UTF-8

A song is one title and performer as printed on the chart. Weeks are indexed by chart
issue, since the issue weekday changed over the years. A song listed twice in one week
keeps its better position.

Usage: python ops/build_hot100_applet_data.py path/to/hot-100-current.csv
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import json
import struct
import sys
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent.parent / "src/static/applets/hot-100-by-alpha.data.js"


def build(csv_path: Path) -> tuple[str, str, int]:
    rows: dict[tuple[str, str], dict[dt.date, int]] = {}
    with csv_path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            week = dt.date.fromisoformat(r["chart_week"])
            song = rows.setdefault((r["title"], r["performer"]), {})
            song[week] = min(song.get(week, 101), int(r["current_week"]))

    weeks = sorted({week for song in rows.values() for week in song})
    index = {week: i for i, week in enumerate(weeks)}
    songs = sorted(rows.items(), key=lambda kv: (min(kv[1]), kv[0]))

    table = bytearray()
    stream = bytearray()
    for _, entries in songs:
        ordered = sorted(entries)
        first = index[ordered[0]]
        table += struct.pack("<HI", first, len(stream))
        prev = first - 1
        for week in ordered:
            i = index[week]
            if i != prev + 1:
                stream += b"\x00" + struct.pack("<H", i - prev - 1)
            stream.append(entries[week])
            prev = i

    header = struct.pack("<III", len(weeks), len(songs), len(stream)) + weeks[0].isoformat().encode()
    years = b"".join(struct.pack("<H", week.year) for week in weeks)
    names = json.dumps([list(key) for key, _ in songs], ensure_ascii=False, separators=(",", ":"))
    blob = header + table + stream + years + names.encode()
    packed = gzip.compress(blob, compresslevel=9, mtime=0).hex()
    return packed, weeks[-1].isoformat(), len(songs)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__.strip().splitlines()[-1])
    packed, last, count = build(Path(sys.argv[1]))
    OUTPUT.write_text(
        "// Billboard Hot 100 positions for hot-100-by-alpha.html.\n"
        "// Built by ops/build_hot100_applet_data.py; rebuild it rather than editing.\n"
        f"window.HOT100_DATA = {json.dumps({'hex': packed, 'last': last})};\n",
        encoding="utf-8",
    )
    print(f"{count} songs through {last}: wrote {OUTPUT.name} ({OUTPUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
