import struct
import zlib
from pathlib import Path

colors = [
    "#00666B", "#872C55", "#F3F6F7", "#FFFFFF", "#182534",
    "#526272", "#7B8794", "#176B46", "#875000", "#A12642",
]

width, height = 40, 16

def chunk(kind, data):
    body = kind + data
    return (
        struct.pack(">I", len(data))
        + body
        + struct.pack(">I", zlib.crc32(body) & 0xffffffff)
    )

palette = [
    bytes.fromhex(color.lstrip("#"))
    for color in colors
]

rows = []

for y in range(height):
    row = bytearray([0])

    for x in range(width):
        index = (y // 8) * 5 + (x // 8)
        row.extend(palette[index])

    rows.append(bytes(row))

raw = b"".join(rows)

png = (
    b"\x89PNG\r\n\x1a\n"
    + chunk(
        b"IHDR",
        struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    )
    + chunk(b"IDAT", zlib.compress(raw))
    + chunk(b"IEND", b"")
)

output = Path("maestro-daylight.png")
output.write_bytes(png)

print(f"Created {output.resolve()}")