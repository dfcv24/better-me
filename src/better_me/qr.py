"""Zero-dependency ISO/IEC 18004 QR Code encoder (Byte mode, ECC Level L, Versions 1–12).

Used locally by Better Me Brain `/setup` to render offline SVG QR codes for one-time
`bm://pair?...` Edge pairing URIs without ever leaking pairing secrets to external APIs.
"""

from __future__ import annotations

# (version, ecc_per_block, blocks: tuple[(num_blocks, data_codewords_per_block), ...])
_VERSION_L_SPECS: tuple[tuple[int, int, tuple[tuple[int, int], ...]], ...] = (
    (1, 7, ((1, 19),)),
    (2, 10, ((1, 34),)),
    (3, 15, ((1, 55),)),
    (4, 20, ((1, 80),)),
    (5, 26, ((1, 108),)),
    (6, 18, ((2, 68),)),
    (7, 20, ((2, 78),)),
    (8, 24, ((2, 97),)),
    (9, 30, ((2, 116),)),
    (10, 18, ((2, 68), (2, 69))),
    (11, 20, ((4, 81),)),
    (12, 24, ((2, 92), (2, 93))),
)

_ALIGNMENT_CENTERS: dict[int, tuple[int, ...]] = {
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
}


def _gf_mul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1D
        b >>= 1
    return res


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(poly) + 1)
        for i, c in enumerate(poly):
            nxt[i] ^= c
            nxt[i + 1] ^= _gf_mul(c, root)
        poly = nxt
        root = _gf_mul(root, 2)
    return poly


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(degree):
            rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _bch_format_bits(ecc_bits: int, mask: int) -> int:
    data = (ecc_bits << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _bch_version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


def _select_version_and_codewords(payload: bytes) -> tuple[int, list[int]]:
    n = len(payload)
    for version, ecc_len, blocks in _VERSION_L_SPECS:
        data_cap = sum(cnt * k for cnt, k in blocks)
        cc_bits = 8 if version <= 9 else 16
        # 4-bit mode (0100) + cc_bits + 8*n payload bits
        needed_bits = 4 + cc_bits + 8 * n
        if needed_bits <= data_cap * 8:
            bits: list[int] = []

            def _push(val: int, width: int) -> None:
                for shift in range(width - 1, -1, -1):
                    bits.append((val >> shift) & 1)

            _push(0b0100, 4)
            _push(n, cc_bits)
            for b in payload:
                _push(b, 8)
            # Terminator (up to 4 zero bits)
            term = min(4, data_cap * 8 - len(bits))
            bits.extend([0] * term)
            # Pad to byte boundary
            while len(bits) % 8 != 0:
                bits.append(0)
            data_cw = [
                sum(bits[i + j] << (7 - j) for j in range(8))
                for i in range(0, len(bits), 8)
            ]
            # Pad alternating 0xEC, 0x11
            pad_bytes = (0xEC, 0x11)
            pi = 0
            while len(data_cw) < data_cap:
                data_cw.append(pad_bytes[pi & 1])
                pi += 1

            # Split into RS blocks & compute ECC
            data_blocks: list[list[int]] = []
            ecc_blocks: list[list[int]] = []
            pos = 0
            for cnt, k in blocks:
                for _ in range(cnt):
                    blk = data_cw[pos : pos + k]
                    pos += k
                    data_blocks.append(blk)
                    ecc_blocks.append(_rs_remainder(blk, ecc_len))

            # Interleave data codewords, then ECC codewords
            max_k = max(len(b) for b in data_blocks)
            interleaved: list[int] = []
            for i in range(max_k):
                for blk in data_blocks:
                    if i < len(blk):
                        interleaved.append(blk[i])
            for i in range(ecc_len):
                for eblk in ecc_blocks:
                    interleaved.append(eblk[i])
            return version, interleaved
    raise ValueError(f"QR payload too long ({n} bytes; max 367 bytes)")


def _draw_function_patterns(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    size = 17 + 4 * version
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = dark
            is_func[r][c] = True

    # Timing patterns
    for i in range(size):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    # 3 Finder patterns + separators
    for fr, fc in ((3, 3), (3, size - 4), (size - 4, 3)):
        for dr in range(-4, 5):
            for dc in range(-4, 5):
                dist = max(abs(dr), abs(dc))
                _set_func(fr + dr, fc + dc, dist != 2 and dist != 4)

    # Alignment patterns
    centers = _ALIGNMENT_CENTERS[version]
    for r in centers:
        for c in centers:
            if (r == 6 and c == 6) or (r == 6 and c == centers[-1]) or (r == centers[-1] and c == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    _set_func(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)

    # Reserve format info areas + fixed dark module (preserve timing pattern at row/col 6!)
    for i in range(9):
        if i == 6:
            continue
        _set_func(8, i, False)
        _set_func(i, 8, False)
    for i in range(8):
        _set_func(8, size - 1 - i, False)
        _set_func(size - 1 - i, 8, False)
    _set_func(size - 8, 8, True)

    # Version info (Versions 7+)
    if version >= 7:
        vbits = _bch_version_bits(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a = size - 11 + (i % 3)
            b = i // 3
            _set_func(a, b, bit)
            _set_func(b, a, bit)

    return modules, is_func


def _write_format_bits(modules: list[list[bool]], mask: int) -> None:
    size = len(modules)
    # ECC Level L = 0b01; bit 14 is MSB, bit 0 is LSB (ISO/IEC 18004 Fig. 25)
    bits = _bch_format_bits(0b01, mask)
    # Copy 1: around top-left finder
    for i in range(6):
        modules[i][8] = bool((bits >> i) & 1)
    modules[7][8] = bool((bits >> 6) & 1)
    modules[8][8] = bool((bits >> 7) & 1)
    modules[8][7] = bool((bits >> 8) & 1)
    for i in range(9, 15):
        modules[8][14 - i] = bool((bits >> i) & 1)
    # Copy 2: top-right & bottom-left
    for i in range(8):
        modules[8][size - 1 - i] = bool((bits >> i) & 1)
    for i in range(8, 15):
        modules[size - 15 + i][8] = bool((bits >> i) & 1)
    modules[size - 8][8] = True


def _place_codewords(modules: list[list[bool]], is_func: list[list[bool]], codewords: list[int]) -> None:
    size = len(modules)
    bit_idx = 0
    total_bits = len(codewords) * 8
    upward = True
    col = size - 1
    while col >= 1:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    dark = False
                    if bit_idx < total_bits:
                        dark = bool((codewords[bit_idx >> 3] >> (7 - (bit_idx & 7))) & 1)
                    modules[r][c] = dark
                    bit_idx += 1
        upward = not upward
        col -= 2


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty_score(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0
    # Rule 1: runs of 5+ same color in rows and columns
    for r in range(size):
        run_c = modules[r][0]
        run_len = 1
        for c in range(1, size):
            if modules[r][c] == run_c:
                run_len += 1
                if run_len == 5:
                    score += 3
                elif run_len > 5:
                    score += 1
            else:
                run_c = modules[r][c]
                run_len = 1
    for c in range(size):
        run_c = modules[0][c]
        run_len = 1
        for r in range(1, size):
            if modules[r][c] == run_c:
                run_len += 1
                if run_len == 5:
                    score += 3
                elif run_len > 5:
                    score += 1
            else:
                run_c = modules[r][c]
                run_len = 1
    # Rule 2: 2x2 blocks of same color
    for r in range(size - 1):
        for c in range(size - 1):
            v = modules[r][c]
            if v == modules[r][c + 1] == modules[r + 1][c] == modules[r + 1][c + 1]:
                score += 3
    # Rule 3: finder-like 1:1:3:1:1 patterns with 4 light modules on either side
    pat1 = (True, False, True, True, True, False, True, False, False, False, False)
    pat2 = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(size):
        row = modules[r]
        for c in range(size - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(size):
        for r in range(size - 10):
            seg = tuple(modules[r + k][c] for k in range(11))
            if seg == pat1 or seg == pat2:
                score += 40
    # Rule 4: dark/light balance
    dark = sum(1 for row in modules for cell in row if cell)
    k = abs(dark * 20 - size * size * 10) // (size * size)
    score += k * 10
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """Encode a UTF-8 string into an ISO/IEC 18004 QR Code matrix (True = dark module)."""
    payload = text.encode("utf-8")
    version, codewords = _select_version_and_codewords(payload)
    base, is_func = _draw_function_patterns(version)
    _place_codewords(base, is_func, codewords)

    size = len(base)
    best_mask = 0
    best_score = 1 << 30
    best_grid: list[list[bool]] = base

    for mask in range(8):
        grid = [row[:] for row in base]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _mask_bit(mask, r, c):
                    grid[r][c] = not grid[r][c]
        _write_format_bits(grid, mask)
        sc = _penalty_score(grid)
        if sc < best_score:
            best_score = sc
            best_mask = mask
            best_grid = grid

    _ = best_mask
    return best_grid


def encode_qr_svg_path(text: str, *, quiet_zone: int = 4) -> tuple[int, str]:
    """Return `(viewbox_size, svg_path_d)` for zero-innerHTML client-side SVG rendering."""
    matrix = encode_qr_matrix(text)
    n = len(matrix)
    parts: list[str] = []
    for r, row in enumerate(matrix):
        y = r + quiet_zone
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                width = c - start
                parts.append(f"M{start + quiet_zone},{y}h{width}v1h-{width}z")
            else:
                c += 1
    return n + 2 * quiet_zone, "".join(parts)


def render_qr_svg(text: str, *, quiet_zone: int = 4) -> str:
    """Render a standalone crisp SVG QR code string (white background, black modules)."""
    vb, path_d = encode_qr_svg_path(text, quiet_zone=quiet_zone)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{vb}" height="{vb}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#000000"/>'
        f"</svg>"
    )
