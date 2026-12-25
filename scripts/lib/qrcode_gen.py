"""Pure Python 3 stdlib QR Code encoder (ISO/IEC 18004, Byte mode, Versions 1-20).

Zero external dependencies: renders both compact Unicode half-block terminal QR
codes (matching `qrcode-terminal` small style) and crisp PNG images via `zlib`.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

# Alignment pattern center coordinates for Versions 1..20 (ISO/IEC 18004 Table E.1)
_ALIGNMENT_POSITIONS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
    13: (6, 34, 62),
    14: (6, 26, 46, 66),
    15: (6, 26, 48, 70),
    16: (6, 26, 50, 74),
    17: (6, 30, 54, 78),
    18: (6, 30, 56, 82),
    19: (6, 30, 58, 86),
    20: (6, 34, 62, 90),
}

# EC block parameters: (ec_codewords_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
_EC_TABLE: dict[str, dict[int, tuple[int, int, int, int, int]]] = {
    "L": {
        1: (7, 1, 19, 0, 0),
        2: (10, 1, 34, 0, 0),
        3: (15, 1, 55, 0, 0),
        4: (20, 1, 80, 0, 0),
        5: (26, 1, 108, 0, 0),
        6: (18, 2, 68, 0, 0),
        7: (20, 2, 78, 0, 0),
        8: (24, 2, 97, 0, 0),
        9: (30, 2, 116, 0, 0),
        10: (18, 2, 68, 2, 69),
        11: (20, 4, 81, 0, 0),
        12: (24, 2, 92, 2, 93),
        13: (26, 4, 107, 0, 0),
        14: (30, 3, 115, 1, 116),
        15: (22, 5, 87, 1, 88),
        16: (24, 5, 98, 1, 99),
        17: (28, 1, 107, 5, 108),
        18: (30, 5, 120, 1, 121),
        19: (28, 3, 113, 4, 114),
        20: (28, 3, 107, 5, 108),
    },
    "M": {
        1: (10, 1, 16, 0, 0),
        2: (16, 1, 28, 0, 0),
        3: (26, 1, 44, 0, 0),
        4: (18, 2, 32, 0, 0),
        5: (24, 2, 43, 0, 0),
        6: (16, 4, 27, 0, 0),
        7: (18, 4, 31, 0, 0),
        8: (22, 2, 38, 2, 39),
        9: (22, 3, 36, 2, 37),
        10: (26, 4, 43, 1, 44),
        11: (30, 1, 50, 4, 51),
        12: (22, 6, 36, 2, 37),
        13: (22, 8, 37, 1, 38),
        14: (24, 4, 40, 5, 41),
        15: (24, 5, 41, 5, 42),
        16: (28, 7, 45, 3, 46),
        17: (28, 10, 46, 1, 47),
        18: (26, 9, 43, 4, 44),
        19: (26, 3, 44, 11, 45),
        20: (26, 3, 41, 13, 42),
    },
}

# Format error-correction indicator bits (2-bit)
_EC_FORMAT_BITS: dict[str, int] = {"L": 0b01, "M": 0b00}


# ---------------------------------------------------------------------------
# GF(256) Reed-Solomon math (primitive polynomial 0x11D)
# ---------------------------------------------------------------------------

def _init_gf() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _init_gf()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor != 0:
            for j in range(ec_len):
                rem[j] ^= _gf_mul(gen[j + 1], factor)
    return rem


# ---------------------------------------------------------------------------
# Bit packing & codeword interleaving
# ---------------------------------------------------------------------------

def _select_version(byte_len: int, ecc: str) -> int:
    table = _EC_TABLE[ecc]
    for ver in range(1, 21):
        _, g1, d1, g2, d2 = table[ver]
        total_data_cw = g1 * d1 + g2 * d2
        count_bits = 8 if ver <= 9 else 16
        required_bits = 4 + count_bits + byte_len * 8
        if required_bits <= total_data_cw * 8:
            return ver
    raise ValueError(f"QR payload too long ({byte_len} bytes) for ECC={ecc} (max V20)")


def _encode_codewords(payload: bytes, version: int, ecc: str) -> list[int]:
    ec_per_block, g1, d1, g2, d2 = _EC_TABLE[ecc][version]
    total_data_cw = g1 * d1 + g2 * d2
    total_data_bits = total_data_cw * 8

    bits: list[int] = []

    def push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Mode indicator: Byte mode (0100)
    push(0b0100, 4)
    push(len(payload), 8 if version <= 9 else 16)
    for b in payload:
        push(b, 8)

    # Terminator (up to 4 zero bits)
    term_len = min(4, total_data_bits - len(bits))
    push(0, term_len)

    # Byte boundary padding
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw: list[int] = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for b in bits[i : i + 8]:
            byte_val = (byte_val << 1) | b
        data_cw.append(byte_val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    # Split into blocks and compute RS error correction codewords
    blocks_data: list[list[int]] = []
    blocks_ec: list[list[int]] = []
    pos = 0
    for count, size in ((g1, d1), (g2, d2)):
        for _ in range(count):
            blk = data_cw[pos : pos + size]
            pos += size
            blocks_data.append(blk)
            blocks_ec.append(_rs_remainder(blk, ec_per_block))

    # Interleave data codewords, then EC codewords
    out: list[int] = []
    max_data = max(len(b) for b in blocks_data)
    for i in range(max_data):
        for blk in blocks_data:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_per_block):
        for ec in blocks_ec:
            out.append(ec[i])
    return out


# ---------------------------------------------------------------------------
# Matrix construction, masking & format/version bits
# ---------------------------------------------------------------------------

def _bch_format_bits(ecc: str, mask_id: int) -> int:
    data = (_EC_FORMAT_BITS[ecc] << 3) | mask_id
    rem = data << 10
    for i in range(14, 9, -1):
        if (rem >> i) & 1:
            rem ^= 0x537 << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _bch_version_bits(version: int) -> int:
    rem = version << 12
    for i in range(17, 11, -1):
        if (rem >> i) & 1:
            rem ^= 0x1F25 << (i - 12)
    return (version << 12) | rem


def _build_base_matrix(version: int) -> tuple[list[list[int]], list[list[bool]]]:
    size = 17 + 4 * version
    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    # Finder patterns + 1-module white separator
    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    on = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    set_fn(r, c, 1 if on else 0)
                else:
                    set_fn(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Timing patterns
    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        set_fn(6, i, bit)
        set_fn(i, 6, bit)

    # Alignment patterns (skip only the 3 corners occupied by finder patterns)
    coords = _ALIGNMENT_POSITIONS[version]
    if coords:
        first_c, last_c = coords[0], coords[-1]
        for r in coords:
            for c in coords:
                if (r, c) in ((first_c, first_c), (first_c, last_c), (last_c, first_c)):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        dist = max(abs(dr), abs(dc))
                        set_fn(r + dr, c + dc, 1 if dist in (0, 2) else 0)

    # Dark module
    set_fn(4 * version + 9, 8, 1)

    # Reserve format info areas
    for i in range(9):
        if not func[8][i]:
            func[8][i] = True
        if not func[i][8]:
            func[i][8] = True
    for i in range(8):
        func[8][size - 1 - i] = True
        func[size - 1 - i][8] = True

    # Place version info for Version >= 7
    if version >= 7:
        vbits = _bch_version_bits(version)
        for i in range(18):
            bit = (vbits >> i) & 1
            a = size - 11 + (i % 3)
            b = i // 3
            set_fn(a, b, bit)
            set_fn(b, a, bit)

    return mat, func


def _place_codewords(mat: list[list[int]], func: list[list[bool]], codewords: list[int]) -> None:
    size = len(mat)
    bits: list[int] = []
    for cw in codewords:
        for s in range(7, -1, -1):
            bits.append((cw >> s) & 1)

    idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    mat[r][c] = bits[idx] if idx < len(bits) else 0
                    idx += 1
        upward = not upward
        col -= 2


def _apply_format_bits(mat: list[list[int]], ecc: str, mask_id: int) -> None:
    size = len(mat)
    fbits = _bch_format_bits(ecc, mask_id)
    # Bit 14 -> MSB, Bit 0 -> LSB
    seq_a = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    seq_b = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for i in range(15):
        bit = (fbits >> (14 - i)) & 1
        ra, ca = seq_a[i]
        rb, cb = seq_b[i]
        mat[ra][ca] = bit
        mat[rb][cb] = bit


def _mask_condition(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _penalty_score(mat: list[list[int]]) -> int:
    size = len(mat)
    score = 0

    # N1: 5+ consecutive same-colored modules in row or col
    for r in range(size):
        run_color = mat[r][0]
        run_len = 1
        for c in range(1, size):
            if mat[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color = mat[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)

    for c in range(size):
        run_color = mat[0][c]
        run_len = 1
        for r in range(1, size):
            if mat[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color = mat[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)

    # N2: 2x2 same-colored blocks
    for r in range(size - 1):
        row0 = mat[r]
        row1 = mat[r + 1]
        for c in range(size - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                score += 3

    # N3: finder-like 1:1:3:1:1 patterns with 4 light modules on either side
    pat1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(size):
        row = tuple(mat[r])
        for c in range(size - 10):
            seg = row[c : c + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(size):
        col = tuple(mat[r][c] for r in range(size))
        for r in range(size - 10):
            seg = col[r : r + 11]
            if seg == pat1 or seg == pat2:
                score += 40

    # N4: dark/light balance
    dark = sum(sum(row) for row in mat)
    total = size * size
    pct = (dark * 100) / total
    score += int(abs(pct - 50) // 5) * 10
    return score


def encode_matrix(text: str, ecc: str = "auto") -> list[list[int]]:
    """Encode UTF-8 text into a 2D QR module matrix (1 = dark, 0 = light)."""
    payload = text.encode("utf-8")
    if ecc == "auto":
        # Use M for short URLs, L for longer URLs so terminal QR stays airy & scannable
        level = "M" if len(payload) <= 120 else "L"
    else:
        level = ecc.upper()
    if level not in _EC_TABLE:
        raise ValueError(f"Unsupported ECC level: {ecc}")

    version = _select_version(len(payload), level)
    codewords = _encode_codewords(payload, version, level)
    base, func = _build_base_matrix(version)
    _place_codewords(base, func, codewords)

    size = len(base)
    best_mat: list[list[int]] | None = None
    best_score = 10**9

    for mask_id in range(8):
        cand = [row[:] for row in base]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_condition(mask_id, r, c):
                    cand[r][c] ^= 1
        _apply_format_bits(cand, level, mask_id)
        sc = _penalty_score(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    assert best_mat is not None
    return best_mat


# ---------------------------------------------------------------------------
# Renderers: Compact Terminal Unicode & Pure-Python PNG
# ---------------------------------------------------------------------------

def render_terminal(text: str, border: int = 2, invert: bool = True, ecc: str = "auto") -> str:
    """Render a compact half-block Unicode QR code (qrcode-terminal `small` style).

    `invert=True` (default) uses light foreground blocks (`█`) for light modules
    and spaces for dark modules — ideal for dark terminals (matches botmux/qrcode-terminal).
    """
    mat = encode_matrix(text, ecc=ecc)
    size = len(mat)
    full = size + 2 * border
    padded = [[0] * full for _ in range(full)]
    for r in range(size):
        for c in range(size):
            padded[r + border][c + border] = mat[r][c]

    lines: list[str] = []
    for r in range(0, full, 2):
        row_top = padded[r]
        row_bot = padded[r + 1] if (r + 1) < full else [0] * full
        chars: list[str] = []
        for c in range(full):
            top_fg = (row_top[c] == 0) if invert else (row_top[c] == 1)
            bot_fg = (row_bot[c] == 0) if invert else (row_bot[c] == 1)
            if top_fg and bot_fg:
                chars.append("█")
            elif top_fg and not bot_fg:
                chars.append("▀")
            elif not top_fg and bot_fg:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def encode_png_bytes(text: str, scale: int = 8, border: int = 4, ecc: str = "auto") -> bytes:
    """Render QR code into a crisp grayscale PNG byte string (pure Python stdlib)."""
    mat = encode_matrix(text, ecc=ecc)
    size = len(mat)
    modules = size + 2 * border
    img_size = modules * scale

    raw_rows = bytearray()
    white_row = b"\x00" + (b"\xff" * img_size)
    for _ in range(border * scale):
        raw_rows.extend(white_row)

    for r in range(size):
        line = bytearray(b"\x00")
        line.extend(b"\xff" * (border * scale))
        for c in range(size):
            px = b"\x00" if mat[r][c] else b"\xff"
            line.extend(px * scale)
        line.extend(b"\xff" * (border * scale))
        row_bytes = bytes(line)
        for _ in range(scale):
            raw_rows.extend(row_bytes)

    for _ in range(border * scale):
        raw_rows.extend(white_row)

    ihdr = struct.pack(">IIBBBBB", img_size, img_size, 8, 0, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def save_png(text: str, path: str | Path, scale: int = 8, border: int = 4, ecc: str = "auto") -> Path:
    """Save a crisp scannable QR code PNG to `path`."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    data = encode_png_bytes(text, scale=scale, border=border, ecc=ecc)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(out)
    return out


def render_svg(text: str, border: int = 4, ecc: str = "auto") -> str:
    """Render a crisp resolution-independent SVG QR code (pure Python stdlib)."""
    mat = encode_matrix(text, ecc=ecc)
    size = len(mat)
    total = size + 2 * border
    cmds: list[str] = []
    for r in range(size):
        row = mat[r]
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                cmds.append(f"M{start + border},{r + border}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    path_d = "".join(cmds)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges" role="img" aria-label="Feishu QR Code">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#1f2329"/>'
        f"</svg>"
    )
