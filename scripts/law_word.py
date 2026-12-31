"""Read the main text story of unencrypted Word 97–2003 compound files."""
import struct

MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
END = 0xFFFFFFFE


def _uint(data, offset, size=4):
    if offset + size > len(data):
        raise ValueError("truncated Word data")
    return int.from_bytes(data[offset:offset + size], "little")


def _chain(data, size, fat, start, offset=0):
    blocks, seen = [], set()
    while start != END:
        pos = offset + start * size
        if start in seen or pos + size > len(data):
            raise ValueError("invalid Word sector chain")
        seen.add(start)
        blocks.append(data[pos:pos + size])
        start = _uint(fat, start * 4)
    return b"".join(blocks)


def _allocation(data, size):
    ids = list(struct.unpack_from("<109I", data, 76))
    sector = _uint(data, 68)
    seen = set()
    while sector != END:
        pos = (sector + 1) * size
        if sector in seen or pos + size > len(data):
            raise ValueError("invalid DIFAT")
        seen.add(sector)
        ids.extend(struct.unpack_from(f"<{size // 4}I", data, pos))
        sector = ids.pop()
    count = _uint(data, 44)
    sectors = set(ids[:count])
    if len(sectors) != count or max(sectors, default=0) + 2 > len(data) // size:
        raise ValueError("invalid FAT")
    return b"".join(data[(i + 1) * size:(i + 2) * size] for i in ids[:count])


def _streams(data):
    size = 1 << _uint(data, 30, 2)
    if size not in (512, 4096) or len(data) < size:
        raise ValueError("invalid compound file")
    fat = _allocation(data, size)

    def read(start):
        return _chain(data, size, fat, start, size)

    directory = read(_uint(data, 48))
    entries = {}
    for i in range(0, len(directory), 128):
        name = directory[i:i + 64].decode("utf-16le").rstrip("\0")
        entries[name] = (_uint(directory, i + 116), _uint(directory, i + 120))

    def stream(name):
        start, length = entries[name]
        if length < 4096:
            small = read(entries["Root Entry"][0])
            raw = _chain(small, 64, read(_uint(data, 60)), start)
        else:
            raw = read(start)
        if len(raw) < length:
            raise ValueError("truncated Word stream")
        return raw[:length]

    word = stream("WordDocument")
    flags = _uint(word, 10, 2)
    if _uint(word, 0, 2) != 0xA5EC or flags & 0x8100:
        raise ValueError("unsupported Word file")
    return word, stream("1Table" if flags & 0x200 else "0Table")


def _piece_table(word, table):
    # FibRgFcLcb97.fcClx and lcbClx. Skip property groups preceding Pcdt.
    pos, size = _uint(word, 418), _uint(word, 422)
    clx = table[pos:pos + size]
    i = 0
    while clx[i:i + 1] == b"\x01":
        i += 3 + _uint(clx, i + 1, 2)
    length = _uint(clx, i + 1)
    if clx[i] != 2 or length < 16 or length % 12 != 4 or i + 5 + length > len(clx):
        raise ValueError("invalid Word piece table")
    return clx[i + 5:i + 5 + length]


def read_doc(data):
    word, table = _streams(data)
    pieces = _piece_table(word, table)
    count = (len(pieces) - 4) // 12
    limit = _uint(word, 76)  # ccpText excludes notes, headers and other stories.
    end = 0
    text = []
    for i in range(count):
        start, end = _uint(pieces, i * 4), min(_uint(pieces, i * 4 + 4), limit)
        fc = _uint(pieces, 4 * (count + 1) + 8 * i + 2)
        compressed = bool(fc & 0x40000000)
        pos = (fc & 0x3FFFFFFF) // (2 if compressed else 1)
        stop = pos + (end - start) * (1 if compressed else 2)
        if start > end or stop > len(word) or limit > len(word):
            raise ValueError("invalid Word text range")
        text.append(word[pos:stop].decode("cp1252" if compressed else "utf-16le"))
        if end == limit:
            break
    if end != limit or _uint(pieces, 0):
        raise ValueError("incomplete Word text")
    return "".join(text).replace("\r", "\n")
