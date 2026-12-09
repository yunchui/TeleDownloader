"""零依赖纯 Python QR Code SVG 生成器(ISO/IEC 18004, Byte 模式, Version 1-10, ECC-M)。

用于 Web 端渲染 Telegram 扫码登录二维码(`tg://login?token=...`),
不依赖第三方库与外网 CDN,适合离线/内网 NAS 环境。
"""
from __future__ import annotations

# (version, total_data_cw, ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw, align_centers)
_VERSIONS_M = [
    (1, 16, 10, 1, 16, 0, 0, ()),
    (2, 28, 16, 1, 28, 0, 0, (6, 18)),
    (3, 44, 26, 1, 44, 0, 0, (6, 22)),
    (4, 64, 18, 2, 32, 0, 0, (6, 26)),
    (5, 86, 24, 2, 43, 0, 0, (6, 30)),
    (6, 108, 16, 4, 27, 0, 0, (6, 34)),
    (7, 124, 18, 4, 31, 0, 0, (6, 22, 38)),
    (8, 154, 22, 2, 38, 2, 39, (6, 24, 42)),
    (9, 182, 22, 3, 36, 2, 37, (6, 26, 46)),
    (10, 216, 26, 4, 43, 1, 44, (6, 28, 50)),
]

# GF(256) 指数/对数表(本原多项式 x^8 + x^4 + x^3 + x^2 + 1 = 0x11d)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_encode(data: bytes, nsym: int) -> bytes:
    gen = [1]
    for i in range(nsym):
        nxt = [0] * (len(gen) + 1)
        alpha = _GF_EXP[i]
        for j, coef in enumerate(gen):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, alpha)
        gen = nxt
    buf = list(data) + [0] * nsym
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return bytes(buf[len(data):])


def _bch_format(mask: int) -> int:
    """ECC-M(00) + 3-bit mask -> 15-bit 格式信息(含 BCH(15,5) 与 0x5412 掩码)。"""
    data = mask  # (0b00 << 3) | mask
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data << 10) | rem) ^ 0x5412


def _bch_version(version: int) -> int:
    """7..10 -> 18-bit 版本信息(BCH(18,6))。"""
    rem = version << 12
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= 0x1F25 << shift
    return (version << 12) | rem


def _encode_codewords(payload: bytes) -> tuple:
    for spec in _VERSIONS_M:
        ver, total_data, ec_len, g1_n, g1_k, g2_n, g2_k, _ = spec
        cc_bits = 8 if ver < 10 else 16
        cap_bytes = (total_data * 8 - 4 - cc_bits) // 8
        if len(payload) <= cap_bytes:
            break
    else:
        raise ValueError("QR 内容过长(超过 Version 10-M 上限)")

    bits: list = []

    def push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte 模式
    push(len(payload), cc_bits)
    for b in payload:
        push(b, 8)
    # 终止符(最多 4 个 0)与字节对齐
    term = min(4, total_data * 8 - len(bits))
    for _ in range(term):
        bits.append(0)
    while len(bits) % 8:
        bits.append(0)
    data_bytes = bytearray()
    for i in range(0, len(bits), 8):
        byte = 0
        for j in range(8):
            byte = (byte << 1) | bits[i + j]
        data_bytes.append(byte)
    pad = (0xEC, 0x11)
    idx = 0
    while len(data_bytes) < total_data:
        data_bytes.append(pad[idx & 1])
        idx += 1

    # 分块并生成 RS 纠错码,然后按规范交织
    data_blocks: list = []
    ec_blocks: list = []
    pos = 0
    for count, length in ((g1_n, g1_k), (g2_n, g2_k)):
        for _ in range(count):
            blk = bytes(data_bytes[pos:pos + length])
            pos += length
            data_blocks.append(blk)
            ec_blocks.append(_rs_encode(blk, ec_len))

    stream = bytearray()
    max_data = max(len(b) for b in data_blocks)
    for i in range(max_data):
        for blk in data_blocks:
            if i < len(blk):
                stream.append(blk[i])
    for i in range(ec_len):
        for ec in ec_blocks:
            stream.append(ec[i])
    return spec, bytes(stream)


def _build_matrix(spec: tuple, codewords: bytes) -> list:
    ver, _, _, _, _, _, _, centers = spec
    n = 21 + 4 * (ver - 1)
    mat = [[None] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def set_func(r: int, c: int, val: int) -> None:
        mat[r][c] = val
        func[r][c] = True

    # 3 个定位符 + 分隔区
    for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < n and 0 <= c < n:
                    if 0 <= dr <= 6 and 0 <= dc <= 6:
                        on = (
                            dr in (0, 6) or dc in (0, 6)
                            or (2 <= dr <= 4 and 2 <= dc <= 4)
                        )
                        set_func(r, c, 1 if on else 0)
                    else:
                        set_func(r, c, 0)

    # 对齐符
    for ar in centers:
        for ac in centers:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    on = abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)
                    set_func(ar + dr, ac + dc, 1 if on else 0)

    # 定位时序线
    for i in range(8, n - 8):
        v = 1 if (i % 2 == 0) else 0
        if not func[6][i]:
            set_func(6, i, v)
        if not func[i][6]:
            set_func(i, 6, v)

    # 暗模块与格式/版本保留区
    set_func(n - 8, 8, 1)
    for i in range(9):
        if i != 6:
            func[8][i] = True
            func[i][8] = True
    for i in range(n - 8, n):
        func[8][i] = True
    for i in range(n - 7, n):
        func[i][8] = True
    if ver >= 7:
        vbits = _bch_version(ver)
        for i in range(18):
            bit = (vbits >> i) & 1
            r, c = i // 3, n - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # Z 字形填充数据比特
    bit_idx = 0
    total_bits = len(codewords) * 8
    col = n - 1
    up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if up else range(n)
        for r in rows:
            for c in (col, col - 1):
                if not func[r][c]:
                    if bit_idx < total_bits:
                        b = (codewords[bit_idx >> 3] >> (7 - (bit_idx & 7))) & 1
                        bit_idx += 1
                    else:
                        b = 0
                    mat[r][c] = b
        col -= 2
        up = not up

    # 8 种掩码并按惩罚分选最优
    best_mat = None
    best_score = 10 ** 9
    for mask in range(8):
        cand = [row[:] for row in mat]
        for r in range(n):
            for c in range(n):
                if func[r][c]:
                    continue
                if (
                    (mask == 0 and (r + c) % 2 == 0)
                    or (mask == 1 and r % 2 == 0)
                    or (mask == 2 and c % 3 == 0)
                    or (mask == 3 and (r + c) % 3 == 0)
                    or (mask == 4 and (r // 2 + c // 3) % 2 == 0)
                    or (mask == 5 and (r * c) % 2 + (r * c) % 3 == 0)
                    or (mask == 6 and ((r * c) % 2 + (r * c) % 3) % 2 == 0)
                    or (mask == 7 and ((r + c) % 2 + (r * c) % 3) % 2 == 0)
                ):
                    cand[r][c] ^= 1
        _apply_format(cand, n, _bch_format(mask))
        score = _penalty(cand, n)
        if score < best_score:
            best_score = score
            best_mat = cand
    return best_mat


def _apply_format(mat: list, n: int, fmt: int) -> None:
    for i in range(6):
        bit = (fmt >> i) & 1
        mat[8][n - 1 - i] = bit
        mat[i][8] = bit
    mat[8][n - 7] = (fmt >> 6) & 1
    mat[7][8] = (fmt >> 6) & 1
    mat[8][n - 8] = (fmt >> 7) & 1
    mat[8][8] = (fmt >> 7) & 1
    mat[8][7] = (fmt >> 8) & 1
    mat[n - 7][8] = (fmt >> 8) & 1
    for i in range(9, 15):
        bit = (fmt >> i) & 1
        mat[8][14 - i] = bit
        mat[n - 15 + i][8] = bit


def _penalty(mat: list, n: int) -> int:
    score = 0
    # 规则 1: 同色连续 >= 5
    for line_is_row in (True, False):
        for i in range(n):
            run = 0
            prev = -1
            for j in range(n):
                v = mat[i][j] if line_is_row else mat[j][i]
                if v == prev:
                    run += 1
                    if run == 5:
                        score += 3
                    elif run > 5:
                        score += 1
                else:
                    prev = v
                    run = 1
    # 规则 2: 2x2 同色块
    for r in range(n - 1):
        for c in range(n - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    # 规则 3: 类似定位符图案 (10111010000 或 00001011101)
    p1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    p2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for i in range(n):
        row = mat[i]
        col = [mat[r][i] for r in range(n)]
        for seq in (row, col):
            for j in range(n - 10):
                sl = tuple(seq[j:j + 11])
                if sl == p1 or sl == p2:
                    score += 40
    # 规则 4: 暗模块比例偏离 50%
    dark = sum(sum(r) for r in mat)
    pct = dark * 100 // (n * n)
    prev5 = abs(pct - 50) // 5
    score += prev5 * 10
    return score


def render_qr_svg(text: str, quiet: int = 4) -> str:
    """将文本编码为标准 QR Code 并返回内联 SVG 字符串。"""
    spec, codewords = _encode_codewords(text.encode("utf-8"))
    mat = _build_matrix(spec, codewords)
    n = len(mat)
    size = n + quiet * 2
    parts = []
    for r, row in enumerate(mat):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                parts.append(f"M{start + quiet},{r + quiet}h{c - start}v1h{start - c}z")
            else:
                c += 1
    path_d = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'shape-rendering="crispEdges" role="img" aria-label="Telegram 登录二维码">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#131a2b"/>'
        f"</svg>"
    )
