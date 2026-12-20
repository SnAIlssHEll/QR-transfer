#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qrsend.py - sender side of an optical (screen -> camera) file transfer.

The file is compressed, split into blocks, protected with a systematic LT
fountain code and shown as an endless stream of QR codes. A phone running
index.html decodes the stream and rebuilds the file. Because of the fountain
code the phone does not need any particular frame: any set of slightly more
than K distinct frames (K = number of blocks) is enough.

Only the Python standard library is used. The QR encoder (Reed-Solomon,
masking, format/version information) is implemented here in pure Python.
Playback uses tkinter, or a generated HTML page opened in a web browser.

Usage:
    python3 qrsend.py FILE                  # play in a tkinter window
    python3 qrsend.py FILE -v 15 -e M -f 8  # QR version / ECC level / frames per second
    python3 qrsend.py FILE --browser        # play in a web browser instead of tkinter
    python3 qrsend.py FILE --export out/    # write frames as PNG files, no window
    python3 qrsend.py --list-html           # list browser players left in the temp folder
    python3 qrsend.py --clean-html          # delete them

Window keys:
    Space  pause / resume       Left/Right  previous / next frame (pauses)
    Up/Down  faster / slower    +/-  zoom in / out
    F, F11  fullscreen          Esc  leave fullscreen / quit
"""

import argparse
import math
import os
import re
import struct
import sys
import tempfile
import threading
import time
import zlib

# ===========================================================================
# 1. Pure-Python QR code encoder (alphanumeric mode only: it is all we need
#    and it is the densest mode for Base45 text)
# ===========================================================================

ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
_ALNUM_IDX = {c: i for i, c in enumerate(ALNUM)}

ECL_NAMES = "LMQH"
_ECL_FORMAT_BITS = (1, 0, 3, 2)

# ECC codewords per block, indexed [ecl][version]
_ECC_PER_BLOCK = (
    (-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    (-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26, 26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28),
    (-1, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30, 24, 28, 28, 26, 30, 28, 30, 30, 30, 30, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
    (-1, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24, 30, 28, 28, 26, 28, 30, 24, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
)
# Number of error correction blocks, indexed [ecl][version]
_NUM_BLOCKS = (
    (-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8, 8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25),
    (-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16, 17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49),
    (-1, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 8, 10, 12, 16, 12, 17, 16, 18, 21, 20, 23, 23, 25, 27, 29, 34, 34, 35, 38, 40, 43, 45, 48, 51, 53, 56, 59, 62, 65, 68),
    (-1, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18, 16, 19, 21, 25, 25, 25, 34, 30, 32, 35, 37, 40, 42, 45, 48, 51, 54, 57, 60, 63, 66, 70, 74, 77, 81),
)

# GF(256) exp/log tables, primitive polynomial x^8+x^4+x^3+x^2+1 (0x11D)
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
    """Logs of the Reed-Solomon generator polynomial coefficients (leading 1 dropped)."""
    cached = _GEN_LOG_CACHE.get(degree)
    if cached is not None:
        return cached
    g = [1]
    for i in range(degree):  # g *= (x + alpha^i)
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
    """Number of data modules (bits) available in a symbol of this version."""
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
    """Width of the character count field in alphanumeric mode."""
    return 9 if ver <= 9 else (11 if ver <= 26 else 13)


def alnum_capacity(ver, ecl):
    """Maximum number of alphanumeric characters for this version / ECC level."""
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
    """Encode text as data codewords, add RS error correction and interleave blocks."""
    cap = data_codewords(ver, ecl) * 8
    acc = 0      # bit buffer accumulated in one big integer
    nbits = 0

    def app(val, n):
        nonlocal acc, nbits
        acc = (acc << n) | val
        nbits += n

    app(0b0010, 4)                      # mode indicator: alphanumeric
    app(len(text), _cc_bits(ver))
    idx = _ALNUM_IDX
    n = len(text)
    for i in range(0, n - 1, 2):
        app(idx[text[i]] * 45 + idx[text[i + 1]], 11)
    if n % 2:
        app(idx[text[-1]], 6)
    if nbits > cap:
        raise ValueError("data does not fit in QR version %d" % ver)
    app(0, min(4, cap - nbits))         # terminator
    app(0, (-nbits) % 8)                # pad to a byte boundary
    data = list(acc.to_bytes(nbits // 8, "big"))
    pad = 0xEC
    while len(data) < cap // 8:         # pad bytes alternate 0xEC / 0x11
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
            dat = dat + [0]             # placeholder, skipped when interleaving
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
    """Precomputed modules flipped by mask m for this version (one int bitmask per row)."""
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
    """Mask penalty score. rows: one int per row, most significant bit = leftmost module."""
    p = 0
    strs = [format(r, "0%db" % size) for r in rows]
    cols = ["".join(c) for c in zip(*strs)]
    for line in strs + cols:
        for m in _RUN_RE.finditer(line):            # rule 1: runs of 5+ same-color modules
            p += len(m.group()) - 2
        padded = "0000" + line + "0000"             # rule 3: finder-like patterns
        p += 40 * (padded.count("10111010000") + padded.count("00001011101"))
    full = (1 << (size - 1)) - 1
    for a, b in zip(rows, rows[1:]):                # rule 2: 2x2 same-color blocks
        e = ~(a ^ b)
        h = ~(a ^ (a >> 1))
        p += 3 * bin(e & (e >> 1) & h & full).count("1")
    dark = sum(s.count("1") for s in strs)          # rule 4: dark/light balance
    total = size * size
    k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
    return p + k * 10


def make_qr(text, ver, ecl, mask=None):
    """Build a QR code. Returns one int per row (bit 1 = dark, MSB = leftmost module)."""
    size = ver * 4 + 17
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]     # True = function module (not data)

    def setf(x, y, dark):
        mod[y][x] = dark
        fn[y][x] = True

    for i in range(size):                           # timing patterns
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):   # finder patterns + separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    pos = _align_positions(ver)                     # alignment patterns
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
        setf(8, size - 8, True)                     # the always-dark module

    draw_format(0)                                  # reserve the format areas
    if ver >= 7:                                    # version information
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = ver << 12 | rem
        for i in range(18):
            bit = (bits >> i) & 1 == 1
            a, b = size - 11 + i % 3, i // 3
            setf(a, b, bit)
            setf(b, a, bit)

    cw = _build_codewords(text, ver, ecl)           # place data in the zigzag order
    total_bits = len(cw) * 8
    i = 0
    for right in range(size - 1, 0, -2):
        if right <= 6:
            right -= 1                              # skip the vertical timing column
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
# 2. Base45 (RFC 9285): binary <-> QR alphanumeric characters, ~97% efficient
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
# 3. LT fountain code
#
#    The blob is split into K blocks of `chunk` bytes (the last one is padded
#    with zeros). Each data frame carries a 32-bit seed:
#      seed <  K : the source block number `seed` itself (systematic part)
#      seed >= K : XOR of d distinct blocks; d and the block numbers are
#                  derived from the seed with the PRNG and degree
#                  distribution below
#    The receiver (index.html) implements the same functions bit-for-bit and
#    decodes with a peeling (belief propagation) decoder.
#
#    Determinism matters: Python and JavaScript must pick exactly the same
#    blocks for a seed. So the PRNG uses only 32-bit integer operations, and
#    the degree CDF uses only + and / on doubles (correctly rounded in both
#    languages). The two robust soliton parameters that need log() are
#    computed here and sent to the receiver in the meta frame.
# ===========================================================================

M32 = 0xFFFFFFFF


def _imul(a, b):
    return (a * b) & M32


class Prng:
    """xorshift32, seeded through a murmur3-style finalizer."""

    def __init__(self, seed):
        x = (seed + 0x9E3779B9) & M32
        x = _imul(x ^ (x >> 16), 0x85EBCA6B)
        x = _imul(x ^ (x >> 13), 0xC2B2AE35)
        x ^= x >> 16
        self.x = x or 0x6D2B79F5

    def next(self):
        x = self.x
        x ^= (x << 13) & M32
        x ^= x >> 17
        x ^= (x << 5) & M32
        self.x = x
        return x


def robust_soliton_params(k, c=0.1, delta=0.5):
    """Spike position S and spike weight (as a 32-bit fixed-point fraction)."""
    if k <= 1:
        return 1, 0
    r = c * math.log(k / delta) * math.sqrt(k)
    s = max(1, min(k, int(round(k / r))))
    w = r * math.log(r / delta) / k if r > delta else 0.0
    return s, max(0, min(M32, int(round(w * 4294967296.0))))


def degree_cdf(k, spike, spike_w):
    """Unnormalized cumulative robust soliton distribution for degrees 1..k."""
    w = spike_w / 4294967296.0
    cdf = []
    cum = 0.0
    for d in range(1, k + 1):
        p = 1 / k if d == 1 else 1 / (d * (d - 1))     # ideal soliton
        if d < spike:
            p += 1 / (d * spike)                        # robust part
        elif d == spike:
            p += w                                      # spike
        cum += p
        cdf.append(cum)
    return cdf


def lt_indices(seed, k, cdf):
    """Source block numbers combined into the frame with this seed."""
    if seed < k:
        return [seed]
    rng = Prng(seed)
    u = rng.next() / 4294967296.0 * cdf[-1]
    lo, hi = 0, k - 1                   # first degree whose CDF exceeds u
    while lo < hi:
        mid = (lo + hi) // 2
        if cdf[mid] > u:
            hi = mid
        else:
            lo = mid + 1
    d = lo + 1
    picked = []
    seen = set()
    while len(picked) < d:
        i = rng.next() % k
        if i not in seen:
            seen.add(i)
            picked.append(i)
    return picked


# ===========================================================================
# 4. Packet format (big-endian; the last 4 bytes are a CRC32 of the rest)
#    Common header: magic 'L'(0x4C) | type(1) | session(4) | K(4)
#    type 1 = meta: blob_len(4) orig_len(4) file_crc(4) flags(1) chunk(2)
#                   lt_spike(4) lt_spike_w(4) name_len(2) name(UTF-8)
#    type 2 = data: seed(4) payload(chunk bytes)
# ===========================================================================

MAGIC = 0x4C
T_META, T_DATA = 1, 2
HDR = 10
DATA_OVERHEAD = HDR + 4 + 4
META_FIXED = HDR + 4 + 4 + 4 + 1 + 2 + 4 + 4 + 2 + 4
FLAG_ZLIB = 1
META_EVERY = 20                         # one meta frame before every 20 data frames


def _with_crc(b):
    return b + struct.pack(">I", zlib.crc32(b) & M32)


class Transfer:
    def __init__(self, path, ver, ecl, compress=True):
        with open(path, "rb") as f:
            raw = f.read()
        self.name = os.path.basename(path)
        self.orig_len = len(raw)
        self.file_crc = zlib.crc32(raw) & M32
        self.flags = 0
        blob = raw
        if compress and raw:
            z = zlib.compress(raw, 9)
            if len(z) < len(raw) * 0.95:            # only when it saves at least 5%
                blob, self.flags = z, FLAG_ZLIB
        self.blob = blob
        self.ver, self.ecl = ver, ecl
        chars = alnum_capacity(ver, ecl)
        pkt = chars // 3 * 2 + (1 if chars % 3 == 2 else 0)
        self.chunk = pkt - DATA_OVERHEAD
        if self.chunk < 8:
            raise SystemExit("QR version too small; use a larger -v")
        self.k = max(1, (len(blob) + self.chunk - 1) // self.chunk)
        padded = blob + b"\0" * (self.k * self.chunk - len(blob))
        self.blocks = [int.from_bytes(padded[i * self.chunk:(i + 1) * self.chunk], "big")
                       for i in range(self.k)]
        self.spike, self.spike_w = robust_soliton_params(self.k)
        self.cdf = degree_cdf(self.k, self.spike, self.spike_w)
        # The session id depends only on the content and parameters, so restarting
        # the sender with the same file and options keeps the phone's progress.
        self.session = zlib.crc32(b"LT1" + self.name.encode() + struct.pack(">HB", ver, ecl) + blob) & M32
        name_b = self.name.encode("utf-8")
        max_name = pkt - META_FIXED
        while len(name_b) > max_name:   # truncate long names, keeping valid UTF-8
            name_b = name_b[:max_name].decode("utf-8", "ignore").encode("utf-8")
            max_name -= 1
        self.meta_packet = _with_crc(
            struct.pack(">BBII", MAGIC, T_META, self.session, self.k)
            + struct.pack(">IIIBHIIH", len(blob), self.orig_len, self.file_crc, self.flags,
                          self.chunk, self.spike, self.spike_w, len(name_b))
            + name_b)

    def payload(self, seed):
        v = 0
        for i in lt_indices(seed, self.k, self.cdf):
            v ^= self.blocks[i]
        return v.to_bytes(self.chunk, "big")

    def packet(self, fid):
        """fid -1 is the meta frame; otherwise fid is the LT seed."""
        if fid < 0:
            return self.meta_packet
        return _with_crc(struct.pack(">BBIII", MAGIC, T_DATA, self.session, self.k, fid)
                         + self.payload(fid))

    def qr(self, fid, mask=None):
        return make_qr(b45encode(self.packet(fid)), self.ver, self.ecl, mask)


def frame_at(pos):
    """Frame id at playback position pos: a meta frame, then META_EVERY seeds, and so on.

    Seeds count up from 0, so the first K data frames are the plain source
    blocks and every later one is a fresh fountain-coded frame.
    """
    q, r = divmod(pos, META_EVERY + 1)
    return -1 if r == 0 else q * META_EVERY + r - 1


def loop_length(n_data):
    """Number of positions needed to show n_data data frames with their meta frames."""
    return n_data + (n_data + META_EVERY - 1) // META_EVERY


# ===========================================================================
# 5. PNG output (for --export), using zlib only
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
        line = b"\x00" + bytes(px)                  # filter type 0 per scanline
        lines.extend([line] * scale)
    for _ in range(border * scale):
        lines.append(white_row)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & M32)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, w, 8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"".join(lines), 9))
           + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


# ===========================================================================
# 6. tkinter player
# ===========================================================================

def _info_line(tr):
    return "%s   %s bytes%s   |   K=%d blocks × %d bytes   |   QR v%d-%s   |   LT fountain code" % (
        tr.name, format(tr.orig_len, ","),
        " (zlib→%s)" % format(len(tr.blob), ",") if tr.flags & FLAG_ZLIB else "",
        tr.k, tr.chunk, tr.ver, ECL_NAMES[tr.ecl])


def _frame_label(fid, k):
    if fid < 0:
        return "META"
    if fid < k:
        return "%d/%d" % (fid + 1, k)
    return "LT #%d" % (fid - k + 1)


class Player:
    BORDER = 4      # quiet zone, in modules
    AHEAD = 40      # frames precomputed ahead of the playback position

    def __init__(self, tr, fps, scale, mask):
        import tkinter as tk
        self.tk = tk
        self.tr = tr
        self.fps = fps
        self.mask = mask
        self.size = tr.ver * 4 + 17
        self.cache = {}                 # playback position -> QR rows
        self.pos = 0
        self.paused = False
        self.img = None

        self.root = root = tk.Tk()
        root.title("QR Send — %s" % tr.name)
        root.configure(bg="white")
        n = self.size + 2 * self.BORDER
        if scale <= 0:
            sh, sw = root.winfo_screenheight(), root.winfo_screenwidth()
            scale = max(2, int(min(sh * 0.78, sw * 0.9) // n))
        self.scale = scale

        tk.Label(root, text=_info_line(tr), bg="white", font=("TkDefaultFont", 11)).pack(pady=(6, 0))
        self.canvas = tk.Canvas(root, bg="white", highlightthickness=0, width=n * scale, height=n * scale)
        self.canvas.pack(expand=True)
        self.item = self.canvas.create_image(0, 0, anchor="nw")

        bar = tk.Frame(root, bg="white")
        bar.pack(fill="x", pady=4)
        self.status = tk.Label(bar, text="", bg="white", font=("TkFixedFont", 11), width=30, anchor="w")
        self.status.pack(side="left", padx=8)
        tk.Label(bar, text="Space=pause ←→=step ↑↓=speed +/-=size F=fullscreen Esc=quit",
                 bg="white", fg="#666").pack(side="right", padx=8)

        root.bind("<space>", lambda e: self.toggle_pause())
        root.bind("<Right>", lambda e: self.step(1))
        root.bind("<Left>", lambda e: self.step(-1))
        root.bind("<Up>", lambda e: self.set_fps(self.fps * 1.25))
        root.bind("<Down>", lambda e: self.set_fps(self.fps / 1.25))
        for k in ("<plus>", "<equal>", "<KP_Add>"):
            root.bind(k, lambda e: self.set_scale(self.scale + 1))
        for k in ("<minus>", "<KP_Subtract>"):
            root.bind(k, lambda e: self.set_scale(self.scale - 1))
        root.bind("<f>", lambda e: self.toggle_full())
        root.bind("<F11>", lambda e: self.toggle_full())
        root.bind("<Escape>", lambda e: self.escape())

        self.stop = False
        threading.Thread(target=self.precompute, daemon=True).start()
        self.next_t = time.monotonic()
        self.show()
        root.after(10, self.tick)

    # ---- QR generation and caching ----
    def get(self, pos):
        r = self.cache.get(pos)
        if r is None:
            r = self.tr.qr(frame_at(pos), self.mask)
            self.cache[pos] = r
        return r

    def precompute(self):
        """Background thread: keep the next AHEAD frames ready, drop old ones."""
        while not self.stop:
            base = self.pos
            for p in list(self.cache):
                if p < base - 2:
                    self.cache.pop(p, None)
            todo = [p for p in range(base, base + self.AHEAD) if p not in self.cache]
            if not todo:
                time.sleep(0.05)
                continue
            p = todo[0]
            self.cache[p] = self.tr.qr(frame_at(p), self.mask)
            time.sleep(0.001)   # release the GIL so playback stays smooth

    # ---- drawing ----
    def show(self):
        fid = frame_at(self.pos)
        rows = self.get(self.pos)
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
        self.status.configure(text="%s %-12s %4.1f fps" % (
            "⏸" if self.paused else "▶", _frame_label(fid, self.tr.k), self.fps))

    def tick(self):
        if not self.paused:
            now = time.monotonic()
            if now >= self.next_t:
                self.pos += 1
                self.show()
                self.next_t = max(self.next_t + 1.0 / self.fps, now)
        self.root.after(5, self.tick)

    # ---- controls ----
    def toggle_pause(self):
        self.paused = not self.paused
        self.next_t = time.monotonic()
        self.show()

    def step(self, d):
        self.paused = True
        self.pos = max(0, self.pos + d)
        self.show()

    def set_fps(self, f):
        self.fps = min(60.0, max(0.5, f))
        self.show()

    def set_scale(self, s):
        self.scale = max(1, s)
        self.show()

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
# 7. Browser player (--browser; used automatically when Tk is unusable)
#    Generates a standalone HTML page with a finite, looping set of frames:
#    the K source blocks followed by K * repair fountain-coded frames.
# ===========================================================================

_PLAYER_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>QR Send — __TITLE__</title>
<style>
 html,body{margin:0;height:100%;background:#fff;color:#222;font:14px system-ui,-apple-system,"PingFang TC",sans-serif}
 body{display:flex;flex-direction:column;align-items:center}
 #info{margin:6px 0 0} canvas{flex:none;margin:auto}
 #bar{display:flex;gap:10px;align-items:center;padding:6px 10px;width:100%;box-sizing:border-box}
 #st{font:14px ui-monospace,Menlo,monospace;min-width:19em} #help{margin-left:auto;color:#777}
</style></head><body>
<div id="info"></div><canvas id="c"></canvas>
<div id="bar"><span id="st"></span>
<span id="help">Space=pause ←→=step ↑↓=speed +/-=size F=fullscreen</span></div>
<script>
const D=__DATA__;
const size=D.size,B=4,n=size+2*B,nb=Math.ceil(size/8),EVERY=D.every;
const frames=D.frames.map(s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0)));
const cv=document.getElementById("c"),ctx=cv.getContext("2d"),st=document.getElementById("st");
document.getElementById("info").textContent=D.info;
// Same layout as frame_at() in qrsend.py: a meta frame, then EVERY data frames, repeat.
const nData=frames.length-1,L=nData+Math.ceil(nData/EVERY);
function frameAt(p){p%=L;const q=Math.floor(p/(EVERY+1)),r=p%(EVERY+1);return r===0?-1:q*EVERY+r-1;}
function label(f){return f<0?"META":f<D.k?(f+1)+"/"+D.k:"LT #"+(f-D.k+1);}
let fps=D.fps,scale=D.scale,paused=false,pos=0;
function autoScale(){return Math.max(2,Math.floor(Math.min(innerHeight-80,innerWidth-20)/n));}
function draw(){const fid=frameAt(pos),f=frames[fid+1],px=n*scale;
 if(cv.width!==px){cv.width=cv.height=px;}
 ctx.fillStyle="#fff";ctx.fillRect(0,0,px,px);ctx.fillStyle="#000";
 for(let y=0;y<size;y++)for(let x=0;x<size;x++)
  if(f[y*nb+(x>>3)]&(0x80>>(x&7)))ctx.fillRect((x+B)*scale,(y+B)*scale,scale,scale);
 st.textContent=(paused?"⏸ ":"▶ ")+label(fid).padEnd(12)+fps.toFixed(1)+" fps";}
let next=performance.now();
function tick(t){if(!paused&&t>=next){pos=(pos+1)%L;draw();next=Math.max(next+1000/fps,t);}requestAnimationFrame(tick);}
addEventListener("keydown",e=>{const k=e.key;
 if(k===" "){paused=!paused;next=performance.now();}
 else if(k==="ArrowRight"||k==="ArrowLeft"){paused=true;pos=(pos+(k==="ArrowRight"?1:L-1))%L;}
 else if(k==="ArrowUp")fps=Math.min(60,fps*1.25);else if(k==="ArrowDown")fps=Math.max(0.5,fps/1.25);
 else if(k==="+"||k==="=")scale++;else if(k==="-")scale=Math.max(1,scale-1);
 else if(k==="f"||k==="F"){document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen();}
 else return;e.preventDefault();draw();});
addEventListener("resize",()=>{if(!D.fixedScale){scale=autoScale();draw();}});
if(!scale)scale=autoScale();draw();requestAnimationFrame(tick);
</script></body></html>
"""


def export_html(tr, path, fps, scale, mask, repair):
    import base64
    import json
    size = tr.ver * 4 + 17
    nb = (size + 7) // 8
    shift = nb * 8 - size               # left-align each row in whole bytes
    n_data = tr.k + max(10, int(math.ceil(tr.k * repair)))
    ids = [-1] + list(range(n_data))    # frames[0] is meta, frames[1 + seed] is data
    frames = []
    for j, fid in enumerate(ids):
        rows = tr.qr(fid, mask)
        b = b"".join((r << shift).to_bytes(nb, "big") for r in rows)
        frames.append(base64.b64encode(b).decode("ascii"))
        if j % 20 == 0 or j == len(ids) - 1:
            print("\rGenerating QR %d/%d" % (j + 1, len(ids)), end="", flush=True)
    print()
    data = {
        "size": size, "k": tr.k, "fps": fps, "scale": scale, "fixedScale": bool(scale),
        "every": META_EVERY, "frames": frames, "info": _info_line(tr),
    }
    title = tr.name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = _PLAYER_HTML.replace("__TITLE__", title).replace("__DATA__", js)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return n_data


# Default location of generated browser players: the system temp folder
# (on macOS, $TMPDIR), named qrsend_<session>.html.
_PLAYER_RE = re.compile(r"^qrsend_[0-9A-F]{8}\.html$")


def player_path(session):
    return os.path.join(tempfile.gettempdir(), "qrsend_%08X.html" % session)


def find_players():
    """Generated players in the temp folder, oldest first."""
    d = tempfile.gettempdir()
    try:
        names = [n for n in os.listdir(d) if _PLAYER_RE.match(n)]
    except OSError:
        return []
    paths = [os.path.join(d, n) for n in names]
    return sorted(paths, key=lambda p: os.path.getmtime(p))


def _player_source(path):
    """Name of the file a player was generated from, read from its <title>."""
    import html
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(4096)
    except OSError:
        return "?"
    m = re.search(r"<title>QR (?:Send|傳送) — (.*?)</title>", head)
    return html.unescape(m.group(1)) if m else "?"


def list_players():
    paths = find_players()
    print("Temp folder: %s" % tempfile.gettempdir())
    if not paths:
        print("No generated HTML players.")
        return
    total = 0
    for p in paths:
        size = os.path.getsize(p)
        total += size
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(p)))
        print("  %s  %10s bytes  %s  ← %s" % (when, format(size, ","), os.path.basename(p), _player_source(p)))
    print("%d in total, %s bytes. Delete them with --clean-html." % (len(paths), format(total, ",")))
    print("(Players written with --browser FILE.html are not listed here and must be deleted by hand.)")


def clean_players():
    paths = find_players()
    if not paths:
        print("No generated HTML players to delete. (Temp folder: %s)" % tempfile.gettempdir())
        return
    removed = 0
    for p in paths:
        source = _player_source(p)
        try:
            os.remove(p)
            removed += 1
            print("Deleted %s  ← %s" % (p, source))
        except OSError as e:
            print("Could not delete %s: %s" % (p, e))
    print("Deleted %d in total." % removed)


def tk_problem():
    """None if tkinter is usable, otherwise the reason (shown to the user)."""
    try:
        import tkinter
    except ImportError:
        return "this Python has no tkinter"
    if sys.platform == "darwin" and tkinter.TkVersion < 8.6:
        # Apple's bundled Tk 8.5 draws blank windows on current macOS.
        return "this Python uses the deprecated Tk %s bundled with macOS, which draws blank windows" % tkinter.TkVersion
    return None


# ===========================================================================
# 8. main
# ===========================================================================

def main():
    ap = argparse.ArgumentParser(description="Turn a file into a looping stream of QR codes (LT fountain code, pure Python)")
    ap.add_argument("file", nargs="?", help="file to send")
    ap.add_argument("-v", "--version", type=int, default=20, help="QR version 1-40 (higher holds more data per frame but is harder to read; default 20)")
    ap.add_argument("-e", "--ecc", default="M", choices=list("LMQH"), help="error correction level (default M)")
    ap.add_argument("-f", "--fps", type=float, default=5, help="frames per second (default 5)")
    ap.add_argument("-s", "--scale", type=int, default=0, help="pixels per module (default: auto from screen size)")
    ap.add_argument("--mask", type=int, default=None, choices=range(8), help="fixed mask pattern (default: pick the best automatically)")
    ap.add_argument("--no-compress", action="store_true", help="skip zlib compression")
    ap.add_argument("--repair", type=float, default=1.0,
                    help="browser / PNG modes: number of fountain-coded frames as a multiple of the block count (default 1.0; the window mode generates them endlessly)")
    ap.add_argument("--export", metavar="DIR", help="write all frames as PNG files to DIR instead of opening a window")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--browser", nargs="?", const="", metavar="HTML",
                   help="play in a web browser: write an HTML player and open it (output path optional)")
    g.add_argument("--tk", action="store_true", help="force the tkinter window (skip the Tk check)")
    ap.add_argument("--list-html", action="store_true", help="list generated HTML players in the temp folder")
    ap.add_argument("--clean-html", action="store_true", help="delete generated HTML players from the temp folder")
    a = ap.parse_args()
    if a.list_html or a.clean_html:
        if a.list_html:
            list_players()
        if a.clean_html:
            clean_players()
        return
    if not a.file:
        ap.error("no file to send was given")
    if not 1 <= a.version <= 40:
        ap.error("version must be between 1 and 40")
    if a.repair < 0:
        ap.error("--repair cannot be negative")

    tr = Transfer(a.file, a.version, ECL_NAMES.index(a.ecc), not a.no_compress)
    print("File %s: %d bytes%s, split into K=%d blocks (%d bytes each), QR v%d-%s"
          % (tr.name, tr.orig_len, " (%d compressed)" % len(tr.blob) if tr.flags else "",
             tr.k, tr.chunk, tr.ver, a.ecc))
    print("session %08X  file CRC32 %08X  LT spike=%d" % (tr.session, tr.file_crc, tr.spike))

    if a.export:
        os.makedirs(a.export, exist_ok=True)
        size = tr.ver * 4 + 17
        scale = a.scale or 4
        n_data = tr.k + max(10, int(math.ceil(tr.k * a.repair)))
        ids = [-1] + list(range(n_data))
        for j, fid in enumerate(ids):
            name = "meta.png" if fid < 0 else "frame_%05d.png" % (fid + 1)
            write_png(os.path.join(a.export, name), tr.qr(fid, a.mask), size, scale)
            print("\rWriting %d/%d" % (j + 1, len(ids)), end="", flush=True)
        print("\nDone: %s (the first %d frames are source blocks, the rest are fountain-coded)" % (a.export, tr.k))
        return

    use_browser = a.browser is not None
    if not use_browser and not a.tk:
        why = tk_problem()
        if why:
            print("Note: %s; playing in the browser instead. (For the window, install Python from python.org.)" % why)
            use_browser = True
    if use_browser:
        import webbrowser
        path = a.browser or player_path(tr.session)
        n_data = export_html(tr, path, a.fps, a.scale, a.mask, a.repair)
        path = os.path.abspath(path)
        print("Wrote player (%d source + %d fountain-coded frames, looping): %s" % (tr.k, n_data - tr.k, path))
        if not webbrowser.open("file://" + path):
            print("Could not open a browser automatically; open the file above by hand.")
        return
    Player(tr, a.fps, a.scale, a.mask).run()


if __name__ == "__main__":
    main()
