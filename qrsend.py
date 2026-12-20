#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qrsend.py — 以「循環播放的 QR code」傳送檔案（光學 side channel）的傳送端

只用 Python 標準函式庫 + tkinter（Python 內建），不需要安裝任何套件。
QR code 編碼器（Reed-Solomon、遮罩、格式資訊…）全部以純 Python 實作。

用法：
    python3 qrsend.py 檔案                 # 開視窗循環播放
    python3 qrsend.py 檔案 -v 15 -e M -f 8 # 指定 QR 版本 / 糾錯等級 / 每秒張數
    python3 qrsend.py 檔案 --browser       # 改用瀏覽器播放（Mac 內建 Python 的 Tk 壞掉時會自動使用）
    python3 qrsend.py 檔案 --export out/   # 不開視窗，把每一張輸出成 PNG

視窗快捷鍵：
    空白鍵 暫停/繼續    ←/→ 上一張/下一張（暫停時）
    ↑/↓ 加快/減慢       +/- 放大/縮小
    F / F11 全螢幕      Esc 離開全螢幕 / 結束
"""

import argparse
import os
import re
import struct
import sys
import threading
import time
import zlib

# ===========================================================================
# 1. 純 Python QR code 編碼器（只實作 alphanumeric 模式，夠用而且最省空間）
# ===========================================================================

ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
_ALNUM_IDX = {c: i for i, c in enumerate(ALNUM)}

ECL_NAMES = "LMQH"
_ECL_FORMAT_BITS = (1, 0, 3, 2)

# 每個區塊的 ECC codeword 數 [ecl][version]
_ECC_PER_BLOCK = (
    (-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    (-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26, 26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28),
    (-1, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30, 24, 28, 28, 26, 30, 28, 30, 30, 30, 30, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    (-1, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24, 30, 28, 28, 26, 28, 30, 24, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
)
# 區塊數 [ecl][version]
_NUM_BLOCKS = (
    (-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8, 8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25),
    (-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16, 17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49),
    (-1, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 8, 10, 12, 16, 12, 17, 16, 18, 21, 20, 23, 23, 25, 27, 29, 34, 34, 35, 38, 40, 43, 45, 48, 51, 53, 56, 59, 62, 65, 68),
    (-1, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18, 16, 19, 21, 25, 25, 25, 34, 30, 32, 35, 37, 40, 42, 45, 48, 51, 54, 57, 60, 63, 66, 70, 74, 77, 81),
)

# GF(256) 對數表，原始多項式 x^8+x^4+x^3+x^2+1 (0x11D)
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]

_GEN_LOG_CACHE = {}


def _rs_generator_logs(degree):
    """回傳 RS 生成多項式（去掉首項 1）各係數的 log 值。"""
    cached = _GEN_LOG_CACHE.get(degree)
    if cached is not None:
        return cached
    g = [1]
    for i in range(degree):  # g *= (x + α^i)
        ng = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            ng[j] ^= c
            if c:
                ng[j + 1] ^= _EXP[_LOG[c] + i]
        g = ng
    logs = [_LOG[c] if c else None for c in g[1:]]
    _GEN_LOG_CACHE[degree] = logs
    return logs


def _rs_remainder(data, degree):
    glogs = _rs_generator_logs(degree)
    res = [0] * degree
    exp = _EXP
    for b in data:
        f = b ^ res[0]
        del res[0]
        res.append(0)
        if f:
            lf = _LOG[f]
            for j, gl in enumerate(glogs):
                if gl is not None:
                    res[j] ^= exp[lf + gl]
    return res


def _raw_modules(ver):
    r = (16 * ver + 128) * ver + 64
    if ver >= 2:
        n = ver // 7 + 2
        r -= (25 * n - 10) * n - 55
        if ver >= 7:
            r -= 36
    return r


def data_codewords(ver, ecl):
    return _raw_modules(ver) // 8 - _ECC_PER_BLOCK[ecl][ver] * _NUM_BLOCKS[ecl][ver]


def _cc_bits(ver):
    return 9 if ver <= 9 else (11 if ver <= 26 else 13)


def alnum_capacity(ver, ecl):
    """此版本/糾錯等級下 alphanumeric 模式最多可放幾個字元。"""
    bits = data_codewords(ver, ecl) * 8 - 4 - _cc_bits(ver)
    return (bits // 11) * 2 + (1 if bits % 11 >= 6 else 0)


def _align_positions(ver):
    if ver == 1:
        return []
    n = ver // 7 + 2
    step = 26 if ver == 32 else (ver * 4 + n * 2 + 1) // (n * 2 - 2) * 2
    size = ver * 4 + 17
    return sorted([size - 7 - i * step for i in range(n - 1)] + [6])


def _build_codewords(text, ver, ecl):
    cap = data_codewords(ver, ecl) * 8
    acc = 0      # 以一個大整數累積 bit
    nbits = 0

    def app(val, n):
        nonlocal acc, nbits
        acc = (acc << n) | val
        nbits += n

    app(0b0010, 4)
    app(len(text), _cc_bits(ver))
    idx = _ALNUM_IDX
    n = len(text)
    for i in range(0, n - 1, 2):
        app(idx[text[i]] * 45 + idx[text[i + 1]], 11)
    if n % 2:
        app(idx[text[-1]], 6)
    if nbits > cap:
        raise ValueError("資料太大，放不進 QR 版本 %d" % ver)
    app(0, min(4, cap - nbits))
    app(0, (-nbits) % 8)
    data = list(acc.to_bytes(nbits // 8, "big"))
    pad = 0xEC
    while len(data) < cap // 8:
        data.append(pad)
        pad ^= 0xEC ^ 0x11

    nb = _NUM_BLOCKS[ecl][ver]
    ecc_len = _ECC_PER_BLOCK[ecl][ver]
    raw = _raw_modules(ver) // 8
    nshort = nb - raw % nb
    short_len = raw // nb
    blocks = []
    k = 0
    for i in range(nb):
        dl = short_len - ecc_len + (0 if i < nshort else 1)
        dat = data[k:k + dl]
        k += dl
        ecc = _rs_remainder(dat, ecc_len)
        if i < nshort:
            dat = dat + [0]
        blocks.append(dat + ecc)
    result = []
    skip = short_len - ecc_len
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != skip or j >= nshort:
                result.append(blk[i])
    return result


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)
_RUN_RE = re.compile(r"0{5,}|1{5,}")
_MASK_CACHE = {}


def _mask_pattern(ver, m, fn):
    """預先算好「某版本某遮罩」要翻轉的位置（每列一個整數 bitmask）。"""
    key = (ver, m)
    pat = _MASK_CACHE.get(key)
    if pat is None:
        size = ver * 4 + 17
        f = _MASKS[m]
        pat = []
        for y in range(size):
            row = 0
            for x in range(size):
                row <<= 1
                if not fn[y][x] and f(x, y):
                    row |= 1
            pat.append(row)
        _MASK_CACHE[key] = pat
    return pat


def _penalty(rows, size):
    """rows: 每列一個整數（最高位 = 最左邊）。"""
    p = 0
    strs = [format(r, "0%db" % size) for r in rows]
    cols = ["".join(c) for c in zip(*strs)]
    for line in strs + cols:
        for m in _RUN_RE.finditer(line):
            p += len(m.group()) - 2
        padded = "0000" + line + "0000"
        p += 40 * (padded.count("10111010000") + padded.count("00001011101"))
    full = (1 << (size - 1)) - 1
    for a, b in zip(rows, rows[1:]):
        e = ~(a ^ b)
        h = ~(a ^ (a >> 1))
        p += 3 * bin(e & (e >> 1) & h & full).count("1")
    dark = sum(s.count("1") for s in strs)
    total = size * size
    k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
    return p + k * 10


def make_qr(text, ver, ecl, mask=None):
    """產生 QR code。回傳每列一個整數的 list（bit=1 為黑；最高位 = 最左邊）。"""
    size = ver * 4 + 17
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        mod[y][x] = dark
        fn[y][x] = True

    for i in range(size):                       # timing patterns
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):   # finder patterns
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    pos = _align_positions(ver)                 # alignment patterns
    n = len(pos)
    for i in range(n):
        for j in range(n):
            if (i == 0 and j == 0) or (i == 0 and j == n - 1) or (i == n - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(pos[i] + dx, pos[j] + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(m):
        data = _ECL_FORMAT_BITS[ecl] << 3 | m
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412
        g = lambda i: (bits >> i) & 1 == 1
        for i in range(6):
            setf(8, i, g(i))
        setf(8, 7, g(6))
        setf(8, 8, g(7))
        setf(7, 8, g(8))
        for i in range(9, 15):
            setf(14 - i, 8, g(i))
        for i in range(8):
            setf(size - 1 - i, 8, g(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, g(i))
        setf(8, size - 8, True)

    draw_format(0)                              # 先佔位
    if ver >= 7:                                # version information
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = ver << 12 | rem
        for i in range(18):
            bit = (bits >> i) & 1 == 1
            a, b = size - 11 + i % 3, i // 3
            setf(a, b, bit)
            setf(b, a, bit)

    cw = _build_codewords(text, ver, ecl)       # 放資料（之字形）
    total_bits = len(cw) * 8
    i = 0
    for right in range(size - 1, 0, -2):
        if right <= 6:
            right -= 1
        upward = ((right + 1) & 2) == 0
        for vert in range(size):
            y = size - 1 - vert if upward else vert
            for x in (right, right - 1):
                if not fn[y][x] and i < total_bits:
                    mod[y][x] = (cw[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1

    def to_rows():
        out = []
        for r in mod:
            v = 0
            for b in r:
                v = (v << 1) | b
            out.append(v)
        return out

    candidates = range(8) if mask is None else (mask,)
    best = None
    for m in candidates:
        draw_format(m)
        base = to_rows()
        pat = _mask_pattern(ver, m, fn)
        rows = [a ^ b for a, b in zip(base, pat)]
        if len(candidates) == 1:
            return rows
        score = _penalty(rows, size)
        if best is None or score < best[0]:
            best = (score, rows)
    return best[1]


# ===========================================================================
# 2. Base45（RFC 9285）：二進位 <-> QR alphanumeric 字元，效率約 97%
# ===========================================================================

def b45encode(data):
    out = []
    for i in range(0, len(data) - 1, 2):
        n = data[i] * 256 + data[i + 1]
        out.append(ALNUM[n % 45] + ALNUM[n // 45 % 45] + ALNUM[n // 2025])
    if len(data) % 2:
        n = data[-1]
        out.append(ALNUM[n % 45] + ALNUM[n // 45])
    return "".join(out)


def b45len(nbytes):
    return nbytes // 2 * 3 + nbytes % 2 * 2


# ===========================================================================
# 3. 封包格式（全部 big-endian，最後 4 bytes 是 CRC32）
#    共同表頭: magic 'Q'(0x51) | type(1) | session(4) | total(4)
#    type 1 = meta: blob_len(4) orig_len(4) file_crc(4) flags(1) chunk(2)
#                   name_len(2) name(utf-8)
#    type 2 = data: index(4) payload
# ===========================================================================

MAGIC = 0x51
T_META, T_DATA = 1, 2
HDR = 10
DATA_OVERHEAD = HDR + 4 + 4
FLAG_ZLIB = 1


def _with_crc(b):
    return b + struct.pack(">I", zlib.crc32(b) & 0xFFFFFFFF)


class Transfer:
    def __init__(self, path, ver, ecl, compress=True):
        with open(path, "rb") as f:
            raw = f.read()
        self.name = os.path.basename(path)
        self.orig_len = len(raw)
        self.file_crc = zlib.crc32(raw) & 0xFFFFFFFF
        self.flags = 0
        blob = raw
        if compress and raw:
            z = zlib.compress(raw, 9)
            if len(z) < len(raw) * 0.95:
                blob, self.flags = z, FLAG_ZLIB
        self.blob = blob
        self.ver, self.ecl = ver, ecl
        chars = alnum_capacity(ver, ecl)
        pkt = chars // 3 * 2 + (1 if chars % 3 == 2 else 0)
        self.chunk = pkt - DATA_OVERHEAD
        if self.chunk < 8:
            raise SystemExit("QR 版本太小，請用較大的 -v")
        self.total = max(1, (len(blob) + self.chunk - 1) // self.chunk)
        # session 由內容決定：同一檔案同樣參數重開傳送端，手機端的進度不會遺失
        self.session = zlib.crc32(self.name.encode() + struct.pack(">HB", ver, ecl) + blob) & 0xFFFFFFFF
        name_b = self.name.encode("utf-8")
        max_name = pkt - (HDR + 17 + 4)
        while len(name_b) > max_name:   # 檔名太長就截斷（保留合法 UTF-8）
            name_b = name_b[:max_name].decode("utf-8", "ignore").encode("utf-8")
            max_name -= 1
        self.meta_packet = _with_crc(
            struct.pack(">BBII", MAGIC, T_META, self.session, self.total)
            + struct.pack(">IIIBHH", len(blob), self.orig_len, self.file_crc, self.flags, self.chunk, len(name_b))
            + name_b)

    def packet(self, fid):
        """fid = -1 表示 meta，否則為 data chunk 索引（0 起算）。"""
        if fid < 0:
            return self.meta_packet
        c = self.blob[fid * self.chunk:(fid + 1) * self.chunk]
        return _with_crc(struct.pack(">BBIII", MAGIC, T_DATA, self.session, self.total, fid) + c)

    def qr(self, fid, mask=None):
        return make_qr(b45encode(self.packet(fid)), self.ver, self.ecl, mask)

    def schedule(self, only=None, meta_every=20):
        ids = sorted(only) if only else list(range(self.total))
        seq = []
        for k, fid in enumerate(ids):
            if k % meta_every == 0:
                seq.append(-1)
            seq.append(fid)
        return seq


def parse_ranges(s, total):
    """'1-5, 9, 12-20' (1 起算) → set of 0 起算索引；空字串 → None（全部）"""
    s = s.strip()
    if not s:
        return None
    out = set()
    for part in re.split(r"[,\s]+", s):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a, b = int(a), int(b)
        else:
            a = b = int(part)
        for i in range(max(1, a), min(total, b) + 1):
            out.add(i - 1)
    return out or None


# ===========================================================================
# 4. PNG 輸出（--export 用，純 zlib）
# ===========================================================================

def write_png(path, rows, size, scale=4, border=4):
    w = (size + 2 * border) * scale
    white_row = b"\x00" + b"\xff" * w
    lines = []
    for _ in range(border * scale):
        lines.append(white_row)
    for r in rows:
        px = bytearray(b"\xff" * (border * scale))
        for x in range(size - 1, -1, -1):
            px += (b"\x00" if (r >> x) & 1 else b"\xff") * scale
        px += b"\xff" * (border * scale)
        line = b"\x00" + bytes(px)
        lines.extend([line] * scale)
    for _ in range(border * scale):
        lines.append(white_row)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, w, 8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"".join(lines), 9))
           + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


# ===========================================================================
# 5. tkinter 播放視窗
# ===========================================================================

class Player:
    BORDER = 4  # quiet zone（模組數）

    def __init__(self, tr, fps, scale, mask):
        import tkinter as tk
        self.tk = tk
        self.tr = tr
        self.fps = fps
        self.mask = mask
        self.size = tr.ver * 4 + 17
        self.cache = {}
        self.only = None
        self.seq = tr.schedule()
        self.pos = 0
        self.paused = False
        self.img = None

        self.root = root = tk.Tk()
        root.title("QR 傳送 — %s" % tr.name)
        root.configure(bg="white")
        n = self.size + 2 * self.BORDER
        if scale <= 0:
            sh, sw = root.winfo_screenheight(), root.winfo_screenwidth()
            scale = max(2, int(min(sh * 0.78, sw * 0.9) // n))
        self.scale = scale

        info = _info_line(tr)
        tk.Label(root, text=info, bg="white", font=("TkDefaultFont", 11)).pack(pady=(6, 0))
        self.canvas = tk.Canvas(root, bg="white", highlightthickness=0, width=n * scale, height=n * scale)
        self.canvas.pack(expand=True)
        self.item = self.canvas.create_image(0, 0, anchor="nw")

        bar = tk.Frame(root, bg="white")
        bar.pack(fill="x", pady=4)
        self.status = tk.Label(bar, text="", bg="white", font=("TkFixedFont", 11), width=34, anchor="w")
        self.status.pack(side="left", padx=8)
        tk.Label(bar, text="只播放(例 3,7,10-15)：", bg="white").pack(side="left")
        self.only_var = tk.StringVar()
        ent = tk.Entry(bar, textvariable=self.only_var, width=28)
        ent.pack(side="left")
        ent.bind("<Return>", lambda e: self.apply_only())
        tk.Button(bar, text="套用", command=self.apply_only).pack(side="left", padx=2)
        tk.Button(bar, text="全部", command=self.clear_only).pack(side="left", padx=2)
        tk.Label(bar, text="空白=暫停 ↑↓=速度 +/-=大小 F=全螢幕", bg="white", fg="#666").pack(side="right", padx=8)

        def key(fn):
            def h(e):
                if e.widget is ent:
                    return
                fn()
            return h
        root.bind("<space>", key(self.toggle_pause))
        root.bind("<Right>", key(lambda: self.step(1)))
        root.bind("<Left>", key(lambda: self.step(-1)))
        root.bind("<Up>", key(lambda: self.set_fps(self.fps * 1.25)))
        root.bind("<Down>", key(lambda: self.set_fps(self.fps / 1.25)))
        for k in ("<plus>", "<equal>", "<KP_Add>"):
            root.bind(k, key(lambda: self.set_scale(self.scale + 1)))
        for k in ("<minus>", "<KP_Subtract>"):
            root.bind(k, key(lambda: self.set_scale(self.scale - 1)))
        root.bind("<f>", key(self.toggle_full))
        root.bind("<F11>", lambda e: self.toggle_full())
        root.bind("<Escape>", lambda e: self.escape())

        self.stop = False
        threading.Thread(target=self.precompute, daemon=True).start()
        self.next_t = time.monotonic()
        self.show()
        root.after(10, self.tick)

    # ---- QR 產生與快取 ----
    def get(self, fid):
        r = self.cache.get(fid)
        if r is None:
            r = self.tr.qr(fid, self.mask)
            self.cache[fid] = r
        return r

    def precompute(self):
        for fid in [-1] + list(range(self.tr.total)):
            if self.stop:
                return
            if fid not in self.cache:
                self.cache[fid] = self.tr.qr(fid, self.mask)
            time.sleep(0.001)  # 讓出 GIL，避免播放卡頓

    # ---- 顯示 ----
    def show(self):
        fid = self.seq[self.pos % len(self.seq)]
        rows = self.get(fid)
        size, b = self.size, self.BORDER
        n = size + 2 * b
        white = "{" + " ".join(["#fff"] * n) + "}"
        lines = [white] * b
        for r in rows:
            bits = format(r, "0%db" % size)
            lines.append("{" + "#fff " * b + " ".join("#000" if c == "1" else "#fff" for c in bits) + " #fff" * b + "}")
        lines += [white] * b
        base = self.tk.PhotoImage(width=n, height=n)
        base.put(" ".join(lines))
        self.img = base.zoom(self.scale) if self.scale > 1 else base
        self.canvas.itemconfigure(self.item, image=self.img)
        self.canvas.configure(width=n * self.scale, height=n * self.scale)
        label = "META" if fid < 0 else "%d/%d" % (fid + 1, self.tr.total)
        extra = "  [只播 %d 張]" % len(self.only) if self.only else ""
        self.status.configure(text="%s %-11s %4.1f fps%s" % ("⏸" if self.paused else "▶", label, self.fps, extra))

    def tick(self):
        if not self.paused:
            now = time.monotonic()
            if now >= self.next_t:
                self.pos = (self.pos + 1) % len(self.seq)
                self.show()
                self.next_t = max(self.next_t + 1.0 / self.fps, now)
        self.root.after(5, self.tick)

    # ---- 控制 ----
    def toggle_pause(self):
        self.paused = not self.paused
        self.next_t = time.monotonic()
        self.show()

    def step(self, d):
        self.paused = True
        self.pos = (self.pos + d) % len(self.seq)
        self.show()

    def set_fps(self, f):
        self.fps = min(60.0, max(0.5, f))
        self.show()

    def set_scale(self, s):
        self.scale = max(1, s)
        self.show()

    def apply_only(self):
        try:
            self.only = parse_ranges(self.only_var.get(), self.tr.total)
        except ValueError:
            self.only_var.set("格式錯誤")
            return
        self.seq = self.tr.schedule(self.only)
        self.pos = 0
        self.show()
        self.root.focus_set()

    def clear_only(self):
        self.only_var.set("")
        self.apply_only()

    def toggle_full(self):
        self.root.attributes("-fullscreen", not self.root.attributes("-fullscreen"))

    def escape(self):
        if self.root.attributes("-fullscreen"):
            self.root.attributes("-fullscreen", False)
        else:
            self.stop = True
            self.root.destroy()

    def run(self):
        self.root.mainloop()
        self.stop = True


# ===========================================================================
# 6. 瀏覽器播放（--browser；Mac 內建 Python 的 Tk 壞掉時自動使用）
#    產生一個獨立 HTML 檔，用瀏覽器開啟播放，同樣不需安裝任何套件
# ===========================================================================

_PLAYER_HTML = """<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8"><title>QR 傳送 — __TITLE__</title>
<style>
 html,body{margin:0;height:100%;background:#fff;color:#222;font:14px system-ui,-apple-system,"PingFang TC",sans-serif}
 body{display:flex;flex-direction:column;align-items:center}
 #info{margin:6px 0 0} canvas{flex:none;margin:auto}
 #bar{display:flex;gap:10px;align-items:center;padding:6px 10px;width:100%;box-sizing:border-box}
 #st{font:14px ui-monospace,Menlo,monospace;min-width:19em} #help{margin-left:auto;color:#777}
</style></head><body>
<div id="info"></div><canvas id="c"></canvas>
<div id="bar"><span id="st"></span>只播放(例 3,7,10-15)：<input id="only" size="28">
<button id="ap">套用</button><button id="all">全部</button>
<span id="help">空白=暫停 ←→=逐張 ↑↓=速度 +/-=大小 F=全螢幕</span></div>
<script>
const D=__DATA__;
const size=D.size,B=4,n=size+2*B,nb=Math.ceil(size/8);
const frames=D.frames.map(s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0)));
const cv=document.getElementById("c"),ctx=cv.getContext("2d"),st=document.getElementById("st");
document.getElementById("info").textContent=D.info;
let fps=D.fps,scale=D.scale,paused=false,pos=0,only=null,seq=[];
function schedule(){const ids=only?[...only].sort((a,b)=>a-b):[...Array(D.total).keys()];seq=[];
 ids.forEach((f,k)=>{if(k%20===0)seq.push(-1);seq.push(f);});pos=0;}
function autoScale(){return Math.max(2,Math.floor(Math.min(innerHeight-80,innerWidth-20)/n));}
function draw(){const fid=seq[pos%seq.length],f=frames[fid+1],px=n*scale;
 if(cv.width!==px){cv.width=cv.height=px;}
 ctx.fillStyle="#fff";ctx.fillRect(0,0,px,px);ctx.fillStyle="#000";
 for(let y=0;y<size;y++)for(let x=0;x<size;x++)
  if(f[y*nb+(x>>3)]&(0x80>>(x&7)))ctx.fillRect((x+B)*scale,(y+B)*scale,scale,scale);
 st.textContent=(paused?"⏸ ":"▶ ")+(fid<0?"META":(fid+1)+"/"+D.total).padEnd(11)+fps.toFixed(1)+" fps"+(only?"  [只播 "+only.size+" 張]":"");}
let next=performance.now();
function tick(t){if(!paused&&t>=next){pos=(pos+1)%seq.length;draw();next=Math.max(next+1000/fps,t);}requestAnimationFrame(tick);}
function parse(s){s=s.trim();if(!s)return null;const o=new Set();
 for(const p of s.split(/[,\\s]+/)){if(!p)continue;const m=p.match(/^(\\d+)(?:-(\\d+))?$/);if(!m)throw 0;
  const a=+m[1],b=m[2]?+m[2]:a;for(let i=Math.max(1,a);i<=Math.min(D.total,b);i++)o.add(i-1);}
 return o.size?o:null;}
const inp=document.getElementById("only");
function apply(){try{only=parse(inp.value);}catch(e){inp.value="格式錯誤";return;}schedule();draw();inp.blur();}
document.getElementById("ap").onclick=apply;
document.getElementById("all").onclick=()=>{inp.value="";apply();};
inp.onkeydown=e=>{if(e.key==="Enter")apply();};
addEventListener("keydown",e=>{if(e.target===inp)return;const k=e.key;
 if(k===" "){paused=!paused;next=performance.now();}
 else if(k==="ArrowRight"||k==="ArrowLeft"){paused=true;pos=(pos+(k==="ArrowRight"?1:seq.length-1))%seq.length;}
 else if(k==="ArrowUp")fps=Math.min(60,fps*1.25);else if(k==="ArrowDown")fps=Math.max(0.5,fps/1.25);
 else if(k==="+"||k==="=")scale++;else if(k==="-")scale=Math.max(1,scale-1);
 else if(k==="f"||k==="F"){document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen();}
 else return;e.preventDefault();draw();});
addEventListener("resize",()=>{if(!D.fixedScale){scale=autoScale();draw();}});
if(!scale)scale=autoScale();schedule();draw();requestAnimationFrame(tick);
</script></body></html>
"""


def export_html(tr, path, fps, scale, mask):
    import base64
    import json
    size = tr.ver * 4 + 17
    nb = (size + 7) // 8
    shift = nb * 8 - size
    frames = []
    ids = [-1] + list(range(tr.total))
    for k, fid in enumerate(ids):
        rows = tr.qr(fid, mask)
        b = b"".join((r << shift).to_bytes(nb, "big") for r in rows)
        frames.append(base64.b64encode(b).decode("ascii"))
        if k % 20 == 0 or k == len(ids) - 1:
            print("\r產生 QR %d/%d" % (k + 1, len(ids)), end="", flush=True)
    print()
    data = {
        "size": size, "total": tr.total, "fps": fps, "scale": scale, "fixedScale": bool(scale),
        "frames": frames, "info": _info_line(tr),
    }
    title = tr.name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = _PLAYER_HTML.replace("__TITLE__", title).replace("__DATA__", js)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


def _info_line(tr):
    return "%s   %s bytes%s   |   %d 張 × %d bytes   |   QR v%d-%s" % (
        tr.name, format(tr.orig_len, ","),
        " (zlib→%s)" % format(len(tr.blob), ",") if tr.flags & FLAG_ZLIB else "",
        tr.total, tr.chunk, tr.ver, ECL_NAMES[tr.ecl])


def tk_problem():
    """回傳 None 表示 tkinter 可用；否則回傳原因。"""
    try:
        import tkinter
    except ImportError:
        return "這個 Python 沒有 tkinter"
    if sys.platform == "darwin" and tkinter.TkVersion < 8.6:
        return "這個 Python 使用 macOS 內建、已停止維護的 Tk %s，視窗會是一片空白" % tkinter.TkVersion
    return None


# ===========================================================================
# 7. main
# ===========================================================================

def main():
    ap = argparse.ArgumentParser(description="把檔案轉成循環播放的 QR code（純 Python）")
    ap.add_argument("file")
    ap.add_argument("-v", "--version", type=int, default=20, help="QR 版本 1-40（越大一張越多資料，但越難讀；預設 20）")
    ap.add_argument("-e", "--ecc", default="M", choices=list("LMQH"), help="糾錯等級（預設 M）")
    ap.add_argument("-f", "--fps", type=float, default=5, help="每秒張數（預設 5）")
    ap.add_argument("-s", "--scale", type=int, default=0, help="每個模組幾個像素（預設自動依螢幕大小）")
    ap.add_argument("--mask", type=int, default=None, choices=range(8), help="固定遮罩（預設自動挑最佳）")
    ap.add_argument("--no-compress", action="store_true", help="不要先用 zlib 壓縮")
    ap.add_argument("--export", metavar="DIR", help="不開視窗，把一輪所有畫面輸出成 PNG 到 DIR")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--browser", nargs="?", const="", metavar="HTML",
                   help="改用瀏覽器播放：產生 HTML 檔並自動開啟（可指定輸出路徑）")
    g.add_argument("--tk", action="store_true", help="強制使用 tkinter 視窗（略過 Tk 檢查）")
    a = ap.parse_args()
    if not 1 <= a.version <= 40:
        ap.error("版本需介於 1 到 40")

    tr = Transfer(a.file, a.version, ECL_NAMES.index(a.ecc), not a.no_compress)
    print("檔案 %s：%d bytes%s，共 %d 張（每張 %d bytes），QR v%d-%s"
          % (tr.name, tr.orig_len, "（壓縮後 %d）" % len(tr.blob) if tr.flags else "",
             tr.total, tr.chunk, tr.ver, a.ecc))
    print("session %08X  file CRC32 %08X" % (tr.session, tr.file_crc))

    if a.export:
        os.makedirs(a.export, exist_ok=True)
        size = tr.ver * 4 + 17
        scale = a.scale or 4
        for k, fid in enumerate([-1] + list(range(tr.total))):
            name = "meta.png" if fid < 0 else "frame_%05d.png" % (fid + 1)
            write_png(os.path.join(a.export, name), tr.qr(fid, a.mask), size, scale)
            print("\r輸出 %d/%d" % (k + 1, tr.total + 1), end="", flush=True)
        print("\n完成：", a.export)
        return

    use_browser = a.browser is not None
    if not use_browser and not a.tk:
        why = tk_problem()
        if why:
            print("注意：%s，改用瀏覽器播放。（想用視窗版請安裝 python.org 的 Python）" % why)
            use_browser = True
    if use_browser:
        import tempfile
        import webbrowser
        path = a.browser or os.path.join(tempfile.gettempdir(), "qrsend_%08X.html" % tr.session)
        export_html(tr, path, a.fps, a.scale, a.mask)
        path = os.path.abspath(path)
        print("已產生播放頁：", path)
        if not webbrowser.open("file://" + path):
            print("無法自動開啟瀏覽器，請手動用瀏覽器開啟上面的檔案。")
        return
    Player(tr, a.fps, a.scale, a.mask).run()


if __name__ == "__main__":
    main()
