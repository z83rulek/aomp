# aomp — 平行 aomenc (AV1) 影片編碼工具

`aomp` 是一個輕量、零依賴的命令列工具，用 `aomenc` 平行編碼影片：

```
輸入影片
   → frame-accurate 切割（以 frame 索引為邊界，而非粗略的時間切割）
   → N 個平行 ffmpeg | aomenc job（每個產生一個 AV1 IVF segment）
   → FFmpeg concat demuxer + stream copy 合併（video 絕不重新編碼）
   → 保留 subtitles / chapters / metadata（非 Opus 音訊轉為 Opus）
   → 最終容器 + 完整驗證
```

專為完全離線的 Linux 環境設計：只需要 **Python 3（標準函式庫）**、**ffmpeg**、
**ffprobe** 與 **aomenc**。不需要 pip package、不需要 Docker、不需要 AV1an。

---

## 系統需求

| 工具      | 備註                                                          |
|-----------|---------------------------------------------------------------|
| Python    | 3.9+（只用標準函式庫）                                        |
| ffmpeg    | 建議 >= 4.1（9.x 已測試）                                     |
| ffprobe   | 隨 ffmpeg 附帶                                               |
| aomenc    | 來自 libaom 套件（Debian/Ubuntu 是 `libaom-tools`）            |

執行 `aomp --check-env` 可確認三個二進位檔都有找到並顯示版本。

---

## 安裝

三種使用方式，差別只在「要不要安裝」與「能不能直接打 `aomp`」：

### 方式 A：免安裝（推薦，離線可用）

不需要安裝 — 把 `aomp/` 目錄（或整個專案）複製到目標機器，在**專案根目錄**執行：

```bash
# Linux / macOS（Python 指令名是 python3）
python3 -m aomp --help

# Windows（Python 指令名是 python）
python -m aomp --help
```

`-m aomp` 的意思是「由 Python 在**目前目錄**尋找 `aomp` 套件並執行」，因此必須在
專案根目錄執行。未安裝時**不能**直接打裸指令 `aomp`（shell 找不到）。

### 方式 B：安裝為套件（裝完可任意目錄打 `aomp`，需 PyPI）

```bash
pip install .
```

pip 會產生一支 `aomp` 執行檔（Windows 在 Python 的 `Scripts\aomp.exe`；Linux 在
`~/.local/bin/aomp` 等 PATH 目錄），之後**在任何目錄**都能直接：

```bash
aomp --help
```

- 需要連 PyPI（下載 setuptools）；離線機器請用方式 A。
- 修改程式碼後重跑 `pip install .` 即可更新已安裝的版本。

### 方式 C：launcher（僅 Linux / macOS / Git Bash / WSL）

`bin/aomp` 是一支 bash script，內部等同於 `python3 -m aomp`（自動設好 PYTHONPATH），
需在專案根目錄執行：

```bash
./bin/aomp --help
```

Windows 的 cmd/PowerShell **不能**執行它（沒有 bash）。

### OS 差異速查

| 動作 | Linux / macOS | Windows（cmd/PowerShell） |
|---|---|---|
| Python 指令名 | `python3` | `python` |
| 免安裝執行（方式 A） | `python3 -m aomp ...`（專案根目錄） | `python -m aomp ...`（專案根目錄） |
| launcher（方式 C） | `./bin/aomp ...` | ✗ 不可用 |
| `pip install .` 後（方式 B） | 任意目錄 `aomp ...` | 任意目錄 `aomp ...` |

離線部署：把整個專案（或只要 `aomp/`）複製到目標機器即可（方式 A）。二進位檔不在
PATH 時，用 `--ffmpeg`、`--ffprobe`、`--aomenc` 指定路徑。

---

## 使用方式

```
aomp [options] INPUT
```

| 選項 | 說明 |
|---|---|
| `-o, --output PATH` | 輸出檔（預設 `<input>.av1.mkv`） |
| `-w, --workers N` | 平行 aomenc job 數量（預設 1） |
| `-s, --segment-duration SEC` | segment 長度（秒，預設 60） |
| `--segment-frames N` | 每個 segment 的 frame 數（duration 的替代方案） |
| `--aomenc-args "STRING"` | 一整串 shell-quoted 的 aomenc 參數（可重複） |
| `-a, --aomenc-arg ARG` | 單一逐字 aomenc 參數（可重複） |
| `--container mkv\|webm` | 輸出容器（預設 mkv；輸出檔名為 `.webm` 時自動用 webm） |
| `--audio-bitrate N` | 非 Opus 音訊轉為 Opus 時的位元率（kbps；預設依頻道數自動） |
| `--threads N` | 每個 worker 的 aomenc threads（預設 `cpu_count // workers`） |
| `--aomenc-input auto\|y4m\|raw\|file` | 餵給 aomenc 的輸入方式（預設 auto；見「aomenc 輸入模式」） |
| `--strict-seek` | 每個 segment 從頭 decode（較慢，最大 seek 精確度） |
| `--keep-temp` | 成功後保留工作目錄 |
| `--no-verify` | 跳過最終驗證 |
| `--infer-color-metadata` | 把來源的 color primaries/transfer/matrix 注入 aomenc |
| `--allow-cfr-convert` | 允許 VFR 輸入重新定時為固定 frame rate |
| `--fast-count` | 信任 container 的 frame 數，跳過一次完整 decode |
| `--max-retries N` | 每個 segment 在標記失敗前重試次數（預設 2） |
| `--fresh` | 忽略現有 manifest，從零重新開始 |
| `--workdir DIR` | 自訂暫存工作目錄 |
| `--ffmpeg / --ffprobe / --aomenc PATH` | 覆寫二進位檔位置 |
| `--check-env` | 顯示工具版本後結束 |
| `--quiet` | 隱藏進度輸出 |

### 傳遞 aomenc 參數

支援兩種形式，會依序合併：

```bash
# 整串字串（POSIX quoting；含空白的值要加引號）
--aomenc-args "--cpu-used=6 --end-usage=q --cq-level=30"

# 或逐個參數
-a --cpu-used=6
-a --end-usage=q
-a --cq-level=30
```

短參數（`-w`、`-h`、`-t`、`-b`、`-p` 等，值用空格分隔）也支援，例如
`-w 1920 -h 1080 -t 8 -b 10 -p 2` 可直接放入 `--aomenc-args`。

由 aomp 自行管理的參數會被明確拒絕：`-o`、`--output-file`、`--y4m`、`--ivf`、
`--obu`、`--limit`、`--pass`、`--fpf`，以及非 `-` 開頭的 positional token。
`--webm` 會被自動忽略並警告（改用 `--container webm`）。

**aomenc 容器輸出**：aomenc 本身只支援 **IVF**、**OBU**（原始 AV1 bitstream）與
**WebM** 三種輸出容器，**不支援 MKV**。容器由 flag（`--ivf`/`--obu`/`--webm`）決定；
沒有 flag 時以輸出副檔名判定：`.ivf`→IVF、`.obu`→OBU，其他副檔名（含 `.mkv`）→
WebM。因此直接執行 `aomenc -o out.mkv` 寫出的其實是 WebM，檔名只是裝飾。**aomp 不受
影響**：aomp 固定用 `--ivf` 取得 segment，最後的 `.mkv`/`.webm` 由 aomp 自己用 ffmpeg
組出真正的 Matroska/WebM（含 audio/subs/chapters/metadata）。

**2-pass 支援**：`--passes=2`（或 `-p 2`）可用。每個 segment 各自執行一次
2-pass（工具會自動注入獨立的 `--fpf=<seg>.fpf` 避免平行碰撞）。
注意：segment 各自分配位元率，與整片 2-pass 的位元率分配略有不同。

### 音訊處理

非 Opus 音訊在 mux 階段一律轉為 **Opus**（避免 `pcm_bluray` 等無法寫進
Matroska/WebM 的 codec），因此 WebM 輸出可接受任何音訊來源；純 Opus 音訊則直接
stream copy，不做轉換。轉換位元率預設為 `max(64, 最大頻道數 × 48)` kbps，
可用 `--audio-bitrate N`（kbps）覆寫。此選項需要 ffmpeg 含 `libopus` encoder；
輸入含非 Opus 音訊而 ffmpeg 缺少該 encoder 時，aomp 會直接拒絕（exit 2）。
音訊只在 mux 時轉換一次，**video 從頭到尾不重新編碼**。

### Threads / oversubscription

`aomp` 預設使用 `aomenc --threads=<cpu_count // workers>`，避免
`workers × threads` 造成 CPU oversubscription。如果你的 `--aomenc-args`
已經含 `--threads`，則以你的值為準。也可以用 `--threads N` 明確指定。

### aomenc 輸入模式

`aomp` 一律用 Y4M 餵給 aomenc。現代 libaom（>= v1.0.0）已移除 `--y4m` flag，
改為自動偵測輸入的 `YUV4MPEG2` magic（stdin 與檔案皆然），因此不需要 `--y4m`。
`--aomenc-input`（預設 `auto`）決定怎麼餵：

| 模式 | 行為 |
|---|---|
| `auto`（預設） | Y4M。Linux/macOS → Y4M pipe（stdin，magic 自動偵測）；Windows → 寫暫存 `.y4m` 檔（因為部分 Windows build 的 good 模式吃 stdin 必當機） |
| `y4m` | 強制 Y4M pipe（stdin）；build 有 `--y4m` 就加，沒有就靠 magic 自動嗅探 |
| `raw` | 強制 raw planar pipe（`--i420/--i422/--i444 --width --height --fps`）——僅供極老/特殊 build |
| `file` | 每個 segment 先寫成暫存 `.y4m` 檔再餵給 aomenc（見下方說明） |

**Windows 特例**：部分 aomenc build（例如 Windows v3.14.1）在 **good-quality 模式 +
stdin 輸入**時必當機（access violation），改用檔案輸入則完全正常；`--rt` 模式 +
stdin 正常。因此 `auto` 在 Windows 上預設走 `file` 模式，避免先 crash 一輪。

**自動 fallback（安全網）**：若某個 build 吃 stdin 當機（例如你強制
`--aomenc-input y4m`），工具偵測到 segment 以 crash 方式失敗（exit code 異常）時，
會**自動切到 `file` 模式**重新編碼失敗的 segment，並顯示警告。你平常直接
`aomenc input.y4m -o out.webm ...` 的用法不受影響；用本工具時它會自己處理。
`file` 模式的代價是暫存檔佔磁碟（約等於各 segment 的原始大小），可用較短的
`--segment-duration` 控制。

各種模式的 frame-accurate 切割、IVF 輸出、合併與驗證流程完全相同。

---

## 範例

```bash
# 基本編碼：8 workers、每段 60 秒
aomp input.mkv -o output.mkv --workers 8 --segment-duration 60 \
  --aomenc-args "--cpu-used=6 --end-usage=q --cq-level=30"

# 短 segment 測試
aomp input.mkv -o test.mkv --workers 2 --segment-duration 10 \
  --aomenc-args "--cpu-used=8 --end-usage=q --cq-level=40"

# resume 中斷/失敗的執行（同一命令，已完成 segment 會被重用）
aomp input.mkv -o output.mkv --workers 8 --segment-duration 60 \
  --aomenc-args "--cpu-used=6 --end-usage=q --cq-level=30"

# 檢查環境（離線機器）
aomp --check-env

# 2-pass、good 模式（對應你平常的 aomenc 用法；--webm 會被自動處理）
aomp input.y4m -o output.mkv --workers 4 --segment-duration 60 \
  --aomenc-args "--cpu-used=8 -t 8 --end-usage=q --cq-level=40 -b 10 -p 2 \
                --kf-max-dist=48 --enable-fwd-kf=1 --lag-in-frames=35 \
                --frame-boost=1 --arnr-maxframes=15 --quant-b-adapt=1 \
                --bias-pct=100"

# 其他平台若要避免「stdin crash → 自動 fallback」多跑一輪可手動指定
# （Windows 的 auto 已預設 file 模式，不需要加）
aomp input.y4m -o output.mkv --workers 4 --segment-duration 60 \
  --aomenc-input file \
  --aomenc-args "--cpu-used=8 --end-usage=q --cq-level=40 -b 10 -p 2 ..."
```

### Resume 語意

每次執行都會寫入 `<output>.work/manifest.json`。之後以相同的輸入與設定重新執行時，
IVF 檔案存在**且**符合記錄的 size + SHA-256 的 segment 會被略過。編碼輸出先寫成
`seg_XXXXXX.ivf.part`，只有在正常結束後才改名，因此崩潰留下的半成品絕不會被誤認為完成。
失敗時 aomp 以 non-zero exit code 結束、保留工作目錄、列出失敗的 segment —
重新執行同一命令即可只完成剩下的工作。

如果輸入檔變更，或 aomenc 參數 / segment 計畫變更，manifest 視為過期並自動重啟
（會顯示警告）。

---

## 批次編碼（整個資料夾 / 多個檔案）

`aomp` 一次只接受單一輸入。要一次轉整個資料夾（或一連串檔案），專案提供兩支
行為相同的包裝腳本：

| 平台 | 腳本 | 範例 |
|---|---|---|
| Linux / macOS | `bin/batch.sh` | `./bin/batch.sh ./videos` |
| Windows（PowerShell 7+） | `bin/batch.ps1` | `pwsh bin/batch.ps1 C:\videos` |

行為重點：

- 每個輸入資料夾**只掃當層**（不遞迴）。輸出放在該資料夾的**兄弟資料夾**
  `<資料夾名>_out`（例如 `./videos` → `./videos_out/`），不同資料夾的同名檔案
  不會互相覆蓋；單獨指定的檔案則輸出在原始檔旁邊。
- 輸出檔名為 `<basename>.av1.mkv`。輸出已存在就**跳過**，所以重跑同一命令只會
  補齊缺失的輸出；未完成但留有 `<output>.work/manifest.json` 的檔案會自動續傳。
- 檔案依名稱排序、**逐檔執行**（一次只跑一個 aomp；`-w` 預設等於核心數，避免
  多檔並行搶 CPU）。
- 單檔失敗會記入失敗清單並繼續下一個，最後印出 `done: ok=... failed=... skipped=...`
  總結並以 exit 1 結束。

```bash
# Linux
./bin/batch.sh ./videos ./backup          # 兩資料夾各自輸出到 videos_out/、backup_out/
./bin/batch.sh clip1.mkv clip2.mkv        # 明確指定個別檔案
./bin/batch.sh ./videos -w 8              # 每個檔案 8 workers
./bin/batch.sh ./videos --dry-run         # 先印出將執行的指令，不實際執行
./bin/batch.sh ./videos -a "--cpu-used=8 --end-usage=q --cq-level=35"  # 覆寫 aomenc 參數
./bin/batch.sh ./videos -x ts -x m2ts     # 追加要收的副檔名

# Windows（PowerShell）
pwsh bin/batch.ps1 C:\videos -Workers 8
pwsh bin/batch.ps1 C:\videos -DryRun
```

| 選項 | 說明 |
|---|---|
| `-o, --out DIR`（ps1：`-Out`） | 所有輸出集中到單一資料夾（預設為每個輸入資料夾的 `<資料夾名>_out`） |
| `-w, --workers N`（ps1：`-Workers`） | 每個檔案的 aomp workers（預設＝核心數） |
| `-x, --ext EXT`（ps1：`-Ext`） | 追加要收的副檔名（預設 mp4 mkv mov avi m4v ts m2ts webm wmv flv mpg mpeg vob） |
| `-a, --aomenc-args S`（ps1：`-AomencArgs`） | 覆寫預設 aomenc 參數（預設 `--cpu-used=6 --end-usage=q --cq-level=30`） |
| `--aomp-flag FLAG`（ps1：`-AompFlag`） | 透傳給每次 aomp 呼叫的旗標（可重複，例：`--keep-temp`） |
| `--dry-run`（ps1：`-DryRun`） | 只印出將執行的指令，不執行 |
| `--log FILE`（ps1：`-Log`） | log 檔（預設 `batch.log`，寫在目前目錄） |
| `--failed FILE`（ps1：`-Failed`） | 失敗清單（預設 `batch.failed.txt`，寫在目前目錄） |

---

## 運作原理

1. **分析** — ffprobe 讀取 duration、frame rate、尺寸、pixel format、
   audio/subtitle/chapter/color metadata、SAR。
2. **計算 frame 數** — 一次 decode pass（`-count_frames`）同時取得權威 frame 數
   *以及*用於 VFR 偵測的 presentation-order 時間戳。
3. **切割** — segment 是 frame-index 區間（`[start_frame, end_frame)`），
   不會遺失、重複或亂序。
4. **編碼** — 每個 worker 執行
   `ffmpeg -ss <start> -i input -frames:v <n> -f yuv4mpegpipe - | aomenc [--y4m] - --ivf -o seg.ivf …`
   （Linux/macOS 預設無 intermediate raw 檔、Y4M 直接串流；Windows 預設先寫暫存
   `.y4m` 檔，見「aomenc 輸入模式」）。job 由 queue 依序取得，最多
   `--workers` 個同時執行。
5. **合併** — `ffmpeg -f concat` 用 `-c copy` 重組 IVF segment（video 從不重新編碼），
   並把 subtitles、chapters、metadata 一起複製進 MKV/WebM。音訊若非 Opus 一律轉為
   Opus（避免 `pcm_bluray` 等無法 stream copy 進 Matroska 的 codec；轉換位元率
   可用 `--audio-bitrate` 指定，預設依頻道數自動）；純 Opus 則直接 copy。
6. **驗證** — 對輸出做 probe 與完整 decode：container、codec、尺寸、frame rate、
   audio streams、duration 與精確 frame 數。

### 正確性備註

- **Frame 精確度**：`-ss` 放在 `-i` 前對 re-encode 輸出是 frame-accurate 的
  （ffmpeg 會 seek 到最近的 keyframe 再往前 decode）。最終驗證會完整 decode 整個輸出
  並斷言精確 frame 數，因此任何會 mis-seek 的病態 container 都會讓驗證失敗，
  而不是默默產出錯誤檔案。`--strict-seek`（decode-from-start）是更保守的選項。
- **VFR**：presentation timestamps 會變動的輸入**預設拒絕**（`--allow-cfr-convert`
  會以平均 frame rate 重新定時，duration 略變；frame 數不變）。
- **Interlaced 輸入**：自動用 `yadif` 去交錯（會警告）。
- **Anamorphic 影片**：來源 SAR 會保留在輸出中。
- **10/12-bit 影片**：以 10/12-bit Y4M 餵給 aomenc（`-strict -1`）；bit depth 保留。
  `--bit-depth` 可覆寫深度（由 ffmpeg 做轉換）。
- **Color metadata**：預設不設定；來源有回報時，用 `--infer-color-metadata` 把
  primaries/transfer/matrix 注入 aomenc。

---

## 工作目錄

```
<output>.work/
  manifest.json      # input signature、media 資訊、plan、args、每個 segment 的狀態
  segments/
    seg_000000.ivf        # 完成的 AV1 segment（從 .part atomic rename）
    seg_000000.ivf.part   # 進行中的輸出
    concat.txt            # concat demuxer 清單（mux 時產生）
  logs/
    seg_000000_ffmpeg.log
    seg_000000_aomenc.log
    mux.log
```

成功後工作目錄會被刪除，除非指定 `--keep-temp`。失敗後則一律保留，方便 resume。

---

## 測試

測試套件只用標準函式庫，並使用一個模仿 aomenc CLI 的 **stub `aomenc`**
（用 ffmpeg 的 `libaom` encoder），因此沒有真實 aomenc 二進位檔的機器
也能完整測試整條 pipeline：

```bash
python3 tests/run_tests.py
```

涵蓋的情境：基本流程（video+audio+subs+chapters+metadata）、workers=1、
多 segment、resume（只重編缺失的 segment）、segment 失敗後 resume、keep-temp、
`--check-env`、`--help`、參數驗證、輸入變更失效、VFR 拒絕/轉換、SAR 保留、
aomenc-arg quoting 透傳、Blu-ray PCM 音訊轉 Opus。

要對真實 aomenc 測試，在任何命令中把 `--aomenc` 指向 `/usr/bin/aomenc` 即可。

---

## 已知限制

- **Multi-pass**：`--passes=2` 支援（每個 segment 獨立 2-pass，位元率分配以 segment
  為單位）；3-pass（`--passes=3`）不支援。
- **多個 video stream**：只編第一個，其餘 video 軌會被捨棄。
- **VFR 輸入**除非使用 `--allow-cfr-convert`，否則拒絕；轉換會以平均 frame rate
  重新定時（duration 略變，frame 數不變）。
- **Interlaced 輸入**會自動去交錯，沒有保留交錯模式。
- **WebM 輸出**已可搭配任何音訊來源：非 Opus 音訊會在 mux 時自動轉為 Opus
  （需 ffmpeg 含 `libopus`；轉換位元率可用 `--audio-bitrate` 指定）；容器請用
  `--container webm`（aomenc 的 `--webm` 會被自動忽略）。
- **`file` 輸入模式**（`--aomenc-input file`）會產生等於各 segment 原始大小的暫存
  `.y4m` 檔；encode 成功後自動刪除。
- **Fast count 模式**（`--fast-count`）信任 container 的 frame 數並停用 VFR 偵測；
  只適用於確定是 CFR 的檔案。
- 工作目錄一次只能由一個執行例使用。
- 部分 aomenc build（Windows 為甚）的 good-quality 模式在 **stdin 輸入**時會當機
  （用檔案輸入正常）；`auto` 在 Windows 上預設已走 `file` 模式，其他平台若遇到也會
  自動 fallback，代價是暫存檔較大。某些 build 對**極短影片**也可能在 good 模式當機
  ——這與本工具無關（直接跑 aomenc 也一樣）。
- 完整的 `aomenc` CLI（colors、`--threads`、pass 處理）無法在開發機離線完整驗證；
  工具只硬編碼穩定的 aomenc 介面，其餘參數原樣透傳。請先在目標機執行 `aomp --check-env`。
