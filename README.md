# QR Side-Channel File Transfer

Send a file from a computer to a phone using only the screen and the camera. The computer shows a continuous stream of QR codes; a web page on the phone scans them and rebuilds the file. The two devices need no network connection and no cable.

```
┌──────────────── Computer (sender) ─────────────────┐        ┌──────────── Phone (receiver) ─────────────┐
│ qrsend.py                                           │        │ index.html (web browser)                  │
│  file → zlib → K blocks → LT fountain code          │ screen │  camera → QR decode → Base45 → CRC check  │
│       → packet + CRC32 → Base45 → QR (alphanumeric) │ ─────▶ │  → LT peeling decoder → inflate           │
│       → tkinter window or browser page              │ camera │  → file CRC32 check → save / share        │
└─────────────────────────────────────────────────────┘        └───────────────────────────────────────────┘
```

| File | Description |
|---|---|
| `qrsend.py` | Sender. Python standard library and tkinter only, including a pure-Python QR encoder; nothing to `pip install` |
| `index.html` | Receiver. A single HTML file with jsQR (Apache-2.0) bundled; no app to install |

## Sender

```bash
python3 qrsend.py file.zip                   # defaults: QR version 20, ECC level M, 5 frames/s
python3 qrsend.py file.zip -v 25 -e L -f 8   # denser and faster (the phone must keep up)
python3 qrsend.py file.zip --browser         # play in a web browser instead of tkinter
python3 qrsend.py file.zip --export out/     # write the frames as PNG files, no window
python3 qrsend.py --list-html                # list browser players left in the temp folder
python3 qrsend.py --clean-html               # delete them
```

| Option | Default | Description |
|---|---|---|
| `-v` | 20 | QR version 1–40. Higher versions carry more data per frame but have smaller modules that are harder to focus on |
| `-e` | M | Error correction level L/M/Q/H. L holds the most data; H tolerates the most glare and blur |
| `-f` | 5 | Frames per second |
| `-s` | auto | Pixels per QR module |
| `--repair` | 1.0 | Browser and PNG modes only: number of fountain-coded frames, as a multiple of K. The tkinter window generates them endlessly |
| `--no-compress` | | Skip zlib compression (for browsers without `DecompressionStream`, such as iOS Safari before 16.4) |
| `--browser [HTML]` | | Generate an HTML player and open it in the default browser |
| `--tk` | | Force the tkinter window, skipping the Tk check |
| `--list-html` | | List generated browser players in the temp folder, with the file each one was made from |
| `--clean-html` | | Delete generated browser players from the temp folder |

Window keys: `Space` pause, `←/→` step, `↑/↓` speed, `+/-` zoom, `F` fullscreen, `Esc` quit. The browser player uses the same keys.

### Requirements

Python 3.6 or later. There are two ways to play the stream:

- **tkinter window** (default). The python.org installers for Windows and macOS include Tk. On Linux you may need `apt install python3-tk`.
- **Web browser** (`--browser`). Writes a standalone HTML player and opens it. No Tk needed.

The browser player is written to the system temp folder (`$TMPDIR` on macOS) as `qrsend_<session>.html`. It contains the whole file, so delete it with `--clean-html` after sending anything sensitive. Players written to a path given with `--browser PATH` are not tracked and must be deleted by hand.

The sender switches to the browser player automatically when tkinter is missing, or when it runs on macOS's bundled `/usr/bin/python3`. That Python ships the deprecated Tk 8.5, which draws blank windows on current macOS.

## Receiver

Browsers allow camera access only on **HTTPS** pages (or localhost), so `index.html` must be served from an HTTPS URL. Options:

- **GitHub Pages**: push `index.html` to a repository and enable Pages (free)
- Netlify Drop, Cloudflare Pages or any other static hosting
- An internal HTTPS server

On the phone: open the URL, tap 「開始掃描」 (Start scanning), allow camera access and point the camera at the screen. When the file is complete, tap 「儲存檔案」 (Save) or 「分享…」 (Share). On iOS, Share can save to the Files app.

- Android Chrome uses the browser's built-in `BarcodeDetector` (fast). iOS Safari and other browsers fall back to jsQR.
- Progress bar: bright green is solved blocks, dark green is distinct frames received. With a fountain code the solved count often jumps to 100% at the very end.
- The grid shows one cell per source block; green means solved.
- If the sender is restarted with the same file and options, the phone keeps its progress as long as the page stays open, because the session ID is derived from the content.

## How the fountain code works

The (compressed) file is split into **K** blocks of equal size. Every data frame carries a 32-bit **seed**:

- **seed < K**: the plain source block number `seed` (the systematic part). With good reception the phone is done after exactly K frames.
- **seed ≥ K**: the XOR of *d* distinct blocks. The degree *d* follows a robust soliton distribution, and both *d* and the block numbers are derived from the seed with a PRNG.

The sender plays the K source blocks first, then fountain-coded frames with new seeds. The tkinter window generates new seeds endlessly; the browser and PNG modes use a fixed set of `K × repair` coded frames and loop. The phone does not need any particular frame: any set of slightly more than K distinct frames is enough. A peeling decoder solves the blocks. Each frame is an equation of the form "XOR of these blocks = payload". Whenever an equation has one unknown block left, that block is solved and removed from every other equation, which can solve further blocks.

The sender and the receiver must pick exactly the same blocks for every seed. So the PRNG (xorshift32 seeded through a murmur3 finalizer) uses only 32-bit integer operations, and the degree distribution uses only `+` and `/` on doubles, which are correctly rounded in both Python and JavaScript. The two robust soliton parameters that need `log()` are computed by the sender and sent in the meta frame.

Measured in end-to-end tests with K = 64 (frames received until the file was complete):

| Scenario | Frames needed |
|---|---|
| No loss | 1.00 × K |
| 30% of frames missed | ~1.3–1.7 × K |
| Phone starts late (fountain-coded frames only) | ~1.15–1.5 × K (lower for larger K) |

Without a fountain code, the phone would have to wait for each missed frame to come around again in the next loop.

## Packet format

Each QR code holds a binary packet encoded as Base45 (RFC 9285) text in QR alphanumeric mode. Base45 maps every 2 bytes to 3 characters, which is about 97% space-efficient (Base64 in byte mode is 75%), and every QR decoder returns the text unchanged. All integers are big-endian.

```
Common header  'L'(0x4C) | type(1) | session(4) | K(4)
meta (type 1)  blob_len(4) orig_len(4) file_crc32(4) flags(1) chunk(2)
               lt_spike(4) lt_spike_weight(4) name_len(2) name(UTF-8)
data (type 2)  seed(4) payload(chunk bytes)
Trailer        CRC32(4) of the whole packet; corrupt packets and packets from another transfer are dropped
```

A meta frame is sent before every 20 data frames. Flags bit 0 means zlib compression, which is used only when it saves at least 5%. `lt_spike_weight` is a 32-bit fixed-point fraction.

## Throughput

| Setting | Bytes per frame | 5 fps | 10 fps |
|---|---|---|---|
| v15-L | 487 B | ~2.4 KB/s | ~4.8 KB/s |
| v20-M (default) | 628 B | ~3.1 KB/s | ~6.3 KB/s |
| v25-L | 1,217 B | ~6.1 KB/s | ~12 KB/s |

These are raw rates. Frame loss adds the fountain-code overhead shown above. Suitable for files from a few KB to a few MB, such as configuration files, keys, documents and small archives.

## Tuning

- QR codes not detected: lower `-v` (for example 12–15), use `-e Q`, enlarge the window, or dim the screen to reduce glare.
- Many frames missed: lower `-f` so that each frame stays on screen longer.
- Fast phone decoding (Android `BarcodeDetector`): try `-v 25 -f 10`.

## Security note

The QR stream is not encrypted: any camera that can see the screen can rebuild the file. Encrypt sensitive files before sending them (for example with `age`, `gpg` or a password-protected archive). Use this tool only on systems where you are authorized to move data.
