# QR Side-Channel File Transfer

電腦端把檔案切成一連串 QR code 循環播放，手機用網頁相機掃描、組回原檔。全程只走「螢幕 → 鏡頭」這個光學通道，兩邊不需要網路連線，也不用接線。

```
┌──────────── 電腦（傳送端）────────────┐        ┌────────── 手機（接收端）──────────┐
│ qrsend.py                              │        │ index.html（瀏覽器）               │
│  檔案 → zlib → 切塊 → 封包+CRC32       │  螢幕  │  相機 → 解 QR → Base45 → 驗 CRC    │
│      → Base45 → QR (alphanumeric)      │ ─────▶ │  → 依編號組合 → 解壓 → 驗檔案 CRC  │
│      → tkinter 循環播放                │  鏡頭  │  → 儲存 / 分享                     │
└────────────────────────────────────────┘        └────────────────────────────────────┘
```

| 檔案 | 說明 |
|---|---|
| `qrsend.py` | 傳送端。只用 Python 標準函式庫和 tkinter，QR 編碼器是自己寫的，不用 `pip install` |
| `index.html` | 接收端。單一 HTML 檔，內含 jsQR（Apache-2.0），不需要裝 App |

## 傳送端

```bash
python3 qrsend.py 檔案.zip                  # 預設 QR v20-M、每秒 5 張
python3 qrsend.py 檔案.zip -v 25 -e L -f 8  # 較密、較快（要手機跟得上）
python3 qrsend.py 檔案.zip --browser        # 改用瀏覽器播放（不需要 Tk）
python3 qrsend.py 檔案.zip --export out/    # 不開視窗，把每張輸出成 PNG
```

| 參數 | 預設 | 說明 |
|---|---|---|
| `-v` | 20 | QR 版本 1–40。越大每張資料越多，但模組越細、越難對焦 |
| `-e` | M | 糾錯等級 L/M/Q/H。L 容量最大，H 最耐反光、模糊 |
| `-f` | 5 | 每秒幾張 |
| `-s` | 自動 | 每個模組幾個像素 |
| `--no-compress` | | 不先壓縮（瀏覽器沒有 `DecompressionStream` 時用，例如 iOS 16.4 以前） |

視窗快捷鍵：`空白` 暫停、`←/→` 逐張、`↑/↓` 調速、`+/-` 縮放、`F` 全螢幕、`Esc` 離開。

**只重播缺少的張數**：手機頁面會列出缺少的編號（例如 `12,40-43`），把它輸入視窗下方「只播放」欄位按 Enter，就只循環播放這幾張。按「全部」恢復播放全部。

需求：Python 3.6+。有兩種播放方式：

- **tkinter 視窗**（預設）：Windows 和 macOS 的 python.org 安裝版已內建 Tk；Linux 可能要 `apt install python3-tk`。
- **瀏覽器**（`--browser`）：產生一個 HTML 播放頁並自動用瀏覽器開啟，操作方式和視窗版相同，完全不需要 Tk。

沒有 tkinter，或是 macOS 內建的 `/usr/bin/python3`（附的是已停止維護的 Tk 8.5，視窗會一片空白）時，會自動改用瀏覽器播放。加 `--tk` 可以強制使用視窗版。

## 接收端

瀏覽器只有在 **HTTPS**（或 localhost）頁面上才允許使用相機，所以 `index.html` 要放在 HTTPS 網址上，例如：

- **GitHub Pages**：把 `index.html` 推到 repo，開啟 Pages（免費）
- Netlify Drop、Cloudflare Pages 等任何靜態網站服務（拖曳上傳即可）
- 公司內部的 HTTPS 伺服器

手機開啟網址 → 按「開始掃描」→ 允許相機 → 對準螢幕。收齊後按「儲存檔案」或「分享…」（iOS 可以存到「檔案」App）。

- Android Chrome 會使用內建的 `BarcodeDetector`（很快）；iOS Safari 和其他瀏覽器會改用 jsQR
- 進度格子：綠色是已收到；框線閃綠代表收到新的一張，閃藍代表重複的
- 同一個檔案用相同參數重新開傳送端，只要手機頁面沒關，進度都會保留（session ID 由內容決定）

## 傳輸格式

每張 QR 是一個二進位封包經過 Base45（RFC 9285）編碼的文字，使用 QR alphanumeric 模式：每 2 bytes 用 3 個字元表示，空間效率約 97%，比 Base64 + byte 模式（75%）高，而且各種解碼器都能讀出正確的文字。

```
共同表頭  'Q'(0x51) | type(1) | session(4) | total(4)
meta      blob_len(4) orig_len(4) file_crc32(4) flags(1) chunk(2) name_len(2) name(UTF-8)
data      index(4) payload
結尾      CRC32(4)      ← 整個封包的 CRC，錯誤或混到別的傳輸的封包會被丟棄
```

meta 封包每 20 張插播一次。flags bit0 表示用 zlib 壓縮（只有能省 5% 以上才會壓縮）。

## 傳輸速度參考

| 設定 | 每張資料 | 5 fps | 10 fps |
|---|---|---|---|
| v15-L | 487 B | ~2.4 KB/s | ~4.8 KB/s |
| v20-M（預設） | 628 B | ~3.1 KB/s | ~6.3 KB/s |
| v25-L | 1,217 B | ~6.1 KB/s | ~12 KB/s |

實際速度取決於手機解碼速度和對焦，通常要多跑一兩輪才能補齊漏掉的張數。適合幾 KB 到幾 MB 的檔案（例如設定檔、金鑰、文件、小型壓縮檔）。

## 調整建議

- 讀不到：降低 `-v`（例如 12–15）、改用 `-e Q`、把視窗放大，或調暗螢幕減少反光
- 一直漏張：降低 `-f`，讓每張停久一點
- 手機解碼很快（Android `BarcodeDetector`）：可以試 `-v 25 -f 10`
