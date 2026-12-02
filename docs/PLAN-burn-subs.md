# aomp 字幕燒錄（burn-in）功能計畫書

日期：2026-12-02　狀態：**提案，待審核**（尚未實作）

## 1. 動機與現況

- `--container webm` 的輸入只要有字幕軌，目前 **100% 失敗**：單趟 mux 仍 `-c copy`
  字幕，ffmpeg 寫檔頭時才報 `Could not write header`（PGS/SubRip 都放不進 WebM）。
- S2 素材（`/home/a/S2/ch1/**.m2ts`）全部帶 **PGS（hdmv_pgs_subtitle）點陣圖字幕**
  （ch2 部分檔案的字幕軌是空的，見事實 #7），所以對 S2 而言 webm ＝ 必壞。
- PGS 無法轉成文字字幕（無損的 bitmap→text 轉換不存在，OCR 不在考慮範圍），
  要在 WebM 裡保留字幕，唯一路線是**把字幕渲染後燒進畫面**。

## 2. 目標 / 非目標

**目標**

1. `--container webm` 可用：有 PGS 字幕時能選擇「燒錄」或「丟棄」，不再延遲爆錯。
2. 燒錄對 mkv 也可用（輸出無字幕軌、字幕已在畫面內）。
3. 零第三方依賴：純 stdlib Python + 既有 ffmpeg，維持 aomp 現行部署方式。
4. 不燒錄時（預設路徑）**行為完全不變**。

**非目標（v1 不做）**

- PGS 的淡入／淡出特效與物體動畫（一律以「直接顯示／直接消失」處理）。
- 文字字幕（SRT/ASS 輸入）的燒錄——理論上 libass 可行，但每段 seek 的時間軸
  問題另案處理；v1 遇到文字字幕要求燒錄時明確報錯。
- 多條字幕軌同時燒錄：只燒第一條，其餘忽略並警告（S2 均為單一 PGS）。

## 3. 已驗證事實（2026-12-02，XD295／ffmpeg 6.1.1）

| # | 事實 | 證據 |
|---|---|---|
| 1 | `subtitles`/`ass` 濾鏡**拒絕 PGS**：`Only text based subtitles are currently supported`（上游同） | 00016.m2ts 實測 |
| 2 | libass **不支援嵌入位圖的 ASS**（該能力屬 VSFilterMod 私有能力）；PGS→ASS 無損轉換器不存在 | libass README／生態調查 |
| 3 | ffmpeg 字幕編碼器 only text→text / bitmap→bitmap；本機無 dvdsub muxer；`.sup` 可 `-c copy` 導出（1207 s 素材 ≈ 38.8 MB） | 實測錯誤訊息與導出 |
| 4 | **XD295 與開發用 Windows 皆連不到 PyPI**（apt 走內網 mirror 可用；探測時已裝 python3-pip，保留無害） | pip download 失敗於兩機 |
| 5 | **overlay 機制可行**：`-i ev.png` + `overlay=x:y:enable='between(t,S,E)'` 掛在 seek 後的分段上，受影響幀**精確落在指定視窗**（t=2.0–4.5、8.0–9.0），輸出走 y4m pipe 正常（W1920 H1080 C420）；overlay disabled 時為 passthrough，未觀察到延遲 | burnov4 實測（YAVG 每 0.5 s 取樣比對） |
| 6 | 輸入 `-ss` 是**內容起點相對值**：S2 的 PTS 從 ~4412 s 起，拿原始 PTS 當 `-ss` 會越過 EOF 且 rc=0、零輸出（不報錯）。aomp 段時間軸本就是相對值，不受影響 | mdbg4/mdbg5 實測 |
| 7 | S2 字幕密度差異極大：00014/00016 全檔僅 2 個事件、ch2/00021 為 0、00024（1207 s）453 個事件。PNG 依 bbox 裁切後每張僅幾 KB | ffprobe packet 統計 |

## 4. 已評估但拒絕的替代方案

| 方案 | 拒絕原因 |
|---|---|
| libass `subtitles` 濾鏡直燒 PGS | 事實 #1、#2，根本不支援 |
| PGS→嵌圖 ASS 再給 libass | 無轉換器且連不到 PyPI（事實 #3、#4）；格式本身 libass 不收 |
| HandBrakeCLI / mpv 代燒 | 引入整套轉錄器或不可靠的幀導出管線，偏離 aomp 架構 |
| OCR（pgsrip/tesseract 等） | 有損、需中文語系檔、慢，且改變字幕本質 |
| 只用 mkv 不支援 webm 字幕 | 逃避問題；webm 是 CLI 明示支援的選項 |

## 5. 解決方案總覽

```
                ┌─（每個輸入檔一次）────────────────────────────┐
 m2ts ──ffprobe──> 字幕軌存在且 codec==hdmv_pgs?                    │
                │   └─ ffmpeg -map s:0 -c copy work/subs/subs.sup    │
                │       └─ aomp/pgs.py（純 stdlib）              │
                │           ├─ work/subs/ev_0000.png …（RGBA，bbox 裁切）
                │           └─ work/subs/events.json             │
                │              [{start,end,x,y,w,h,file}, …]     │← 時間已轉成「相對內容起點」
                └────────────────────────────────────────────────┘
                                     │
   每個分段（encode.build_ffmpeg_cmd）：
     ffmpeg -ss <rel> -i input -i ev_a.png -i ev_b.png … \
       -filter_complex "[0:v]yadif[v0];[v0][1:v]overlay=x:y:enable='between(t,S0,E0)'[v1];…[out]" \
       -pix_fmt … -f yuv4mpegpipe -   → aomenc
```

- **時間公式**：PGS 事件絕對 pts − 檔 `format.start_time` ＝ 相對時間；
  每段 enable 視窗再減 `seg.start_time` ＝ 段內本地時間。跨段事件被 enable 自動切開，兩段各顯示一半（正確行為）。
- mux 階段：燒錄後字幕已在畫面內 → **不掛字幕軌**，mkv/webm 都走單趟 `_mux_single_pass`。

## 6. 詳細設計

### 6.1 CLI（cli.py）

新增 `--sub-mode {copy,burn,drop}`，預設依容器：

| 容器 | 有字幕、未指定 --sub-mode | 說明 |
|---|---|---|
| mkv | `copy`（現行兩段式掛回） | **行為不變** |
| webm | `drop` ＋ 一行醒目警告「字幕已丟棄，欲保留請用 --sub-mode=burn」 | 把現行 100% 爆錯變成可用輸出；不自動改畫面像素 |

- `--sub-mode burn`：任何容器皆可；輸入無字幕時 no-op ＋提示。
- `--sub-mode copy` + webm → 提前 exit 2 明確報錯（WebM 不收 PGS/SRT）。
- sub-mode 記入 manifest 的 args/encode 區（沿用既有 hash 失效機制：改旗標自動重跑）。

### 6.2 新模組 `aomp/pgs.py`（核心，約 200–250 行）

**輸入**：`.sup`（PGM segment 串接）。**輸出**：每事件一張 RGBA PNG ＋ events.json。

PGS segment 解析（magic `PGM` + type + 90 kHz pts + len）：

| type | 名稱 | 用途 |
|---|---|---|
| 0x14 PCS | Presentation Composition Segment | 一次顯示：畫布尺寸、視窗→物件對應、palette id；**事件 start = 本段 pts，end = 下一個 PCS 的 pts**（檔尾以 END/EOF 收） |
| 0x15 PDS | Palette Definition Segment | 256×(index, Y, chroma in-phase, chroma quadrature, alpha)——Cr/Cb 順序以真實素材校色為準（通道互換是此類實作最典型的 bug） |
| 0x16 ODS | Object Definition Segment | RLE 位圖（可跨多段拼接，依 leading/continuing/closing 旗標）；以 object_id 快取重用 |
| 0x17 WDS | Window Definition Segment | 視窗 (x,y,w,h)＝裁切範圍 |
| 0x19 END | End of Presentation Stream | 收尾 |

RLE 解碼規則（HDMV「run-length encoding of a bitmap data stream」）：非零位元組＝調色盤索引；`00 00`＝行尾；`00 FF n`＝n 個透明像素；`00 F0..FE n8`＝`((b&0x0F)<<8)|n8` 個透明像素。

合成：依 PCS 的視窗清單把物件畫到畫布（裁到視窗內），顏色 YCbCr→RGB（BT.601 limited range，純整數式），alpha 取調色盤 alpha。取非零 alpha 的 bbox 輸出 **RGBA PNG**（自寫 ~40 行 zlib/struct PNG writer，含 CRC），events.json 記 bbox 左上座標與尺寸。

校驗錨點：PGS 自帶 WDS 視窗尺寸＝ground truth，單元測試可直接斷言 bbox 落在視窗內、物件寬高等於 ODS header 的 image_width/height。

效能預估：453 事件全檔光柵化 ＝ 數百萬像素等級的純 Python 迴圈，約 1–3 s／檔；`.sup` 導出數秒。相對 AV1 編碼時間可忽略（仍納入日誌）。

### 6.3 pipeline 整合時機（cli.py）

- `fresh_manifest()` 之後、encode 之前：若 sub-mode==burn 且 subtitle_count>0 →
  建立 `work/subs/`，導出 `.sup`、呼叫 `pgs.rasterize()`、產生 events.json。
- **每次執行都重新生成**（冪等、便宜；resume 時也重建，避免 workdir 內舊產物與來源不一致）。
- burn 模式下字幕 codec 必須是 `hdmv_pgs_subtitle`，否則明確報錯退出（見非目標）。
  注意：現行 `media.probe_input()` 只記 `subtitle_count`，需補記字幕 **codec 清單**。

### 6.4 encode.py：overlay chain 組裝

`build_ffmpeg_cmd()` 變更（僅 burn 模式）：

1. 依 `seg.start_time ~ +frames/fps` 從 events.json 挑出重疊事件。密度參考事實 #7：
   00024 為 453 事件/1207 s ≈ 每 120 s 段 45 個；filter graph 大小與指令長度 ffmpeg 可承受，
   但超過閾值（如 >200/段）時改為合併相鄰事件或分段縮小 segment——實測後定案。
2. 每個事件加 `-i ev_xxxx.png`（**一律擺在主輸入之後**）；filter graph：
   `[0:v]` →（需要的話 `yadif`）→ 依序 `overlay=x:..:y:..:enable='between(t,S,E)'` → `[out]`，
   `-map [out]`。無字幕的段維持現行 `-vf` 簡易路徑不變。
   strict／keyframes／plain **三種 seek 路徑都要覆蓋**（§5 圖只畫最簡單的一種）。
3. S/E 為段內本地時間（§5 公式），小數 3 位。
4. 座標映射：PGS 畫布尺寸 ≠ 影片編碼尺寸時等比換算 x/y/w/h，PNG 必要時先縮放
   （v1 假設等尺寸並加防呆：不等時自動產生縮放後 PNG；S2 皆 1920×1080 直過）。
5. 注意 ffmpeg 組裝陷阱（已踩）：`-frames:v`/`-t` 必須擺在**所有 `-i` 之後**；
   有 filter_complex 時不可再對同一輸出路徑疊加 `-vf`。

### 6.5 mux / verify / manifest

- mux：burn／drop 模式下把 manifest 視為 `subtitle_count=0` → 單趟、不 map 字幕（webm/mkv 皆然）。
- verify：既有檢查全數沿用（幀數、duration 不受影響）；新增一條 `no_subtitle_stream`
  （burn／drop 的輸出若還有字幕軌＝整合漏網，報 FAIL）。
- manifest：`encode.sub_mode = "copy"|"burn"|"drop"` 記入 args hash 來源；workdir 保留除錯時
  `subs/` 直接可看。

## 7. 邊界情況與限制

| 情境 | 處置 |
|---|---|
| 事件跨分段／恰在段邊界 | enable 自動切開，兩段各顯示一半（正確） |
| 同檔多條字幕軌 | 只燒第一條，警告其餘忽略 |
| 輸入無字幕 + --sub-mode=burn | no-op ＋提示，正常完成 |
| mkv+copy 現行行為 | 完全不變（含兩段式與 itsoffset 修正） |
| PGS fade／動畫 | v1 以事件 start/end 硬切顯示 |
| SAR≠1（anamorphic） | overlay 在像素域定位；等比映射後以 anamorphic fixture 實測把關 |
| 磁碟峰值 | +`.sup`（≤幾十 MB）+ PNG（KB 級），可忽略 |
| `.sup` 內含 HD-DVD SUP 等變體 | v1 只認 HDMV PGS；解析異常→明確報錯不硬燒 |

## 8. 測試計畫

1. **單元（tests/run_tests.py，本機可跑）**
   - `test_pgs_rasterize`：用測試專用的微型 RLE/PDS/PCS 產生器合成 `.sup`
     → 斷言 PNG 像素值、bbox、事件起訖時間、透明處理、物件重用於多事件。
   - `test_sub_mode_policy`：webm+subs 未指定→警告 drop；copy+webm→exit 2；burn+無字幕→no-op。
   - `test_burn_ffmpeg_cmd`：monkeypatch events.json，斷言 overlay 參數、本地時間、
     `-i`／`-frames:v` 順序正確。
2. **XD295 整合**（沿用 burnov4 的 YAVG 法）：00024.m2ts 分段燒錄 vs clean，
   受影響取樣點必須落在 events.json 宣稱的時間窗內；ch2/00021（字幕軌為空）驗證
   burn 的 no-op／空事件清單路徑。
3. **端到端**：`aomp ch1/00016.m2ts --container webm --sub-mode burn` → ffprobe 無字幕軌、
   幀數＝來源、驗證通過；mkv+burn 一支；全套既有測試綠燈（含 `test_mux_two_pass`、
   `test_verify_duration_tolerance`）。

## 9. 實作步驟與 commit 切分

每個 commit 後全套 `tests/run_tests.py` 保持綠燈（專案慣例）。

1. `aomp/pgs.py` + 單元測試（純函式，先獨立於 pipeline）
2. CLI `--sub-mode` ＋ workdir/subs 生成階段 ＋ manifest 欄位
3. encode overlay 整合 ＋ `test_burn_ffmpeg_cmd`
4. mux/verify 調整（burn→單趟、no_subtitle_stream 檢查）
5. XD295 整合＋端到端驗證 → 更新 `docs/DESIGN.md` §2.5/§2.8 與 README → 同步遠端

## 10. 風險與退路

- **最大風險＝光柵化正確性**（RLE/palette/window 合成寫錯會「有字幕但內容錯」）。
  緩衝：WDS/ODS header 提供 ground truth 斷言；YAVG 整合測試抓時間錯；
  端到端另以肉眼抽驗一張事件 PNG。
- **退路**：`--sub-mode` 預設值 = 現行行為，不燒錄的用戶零影響；burn 出問題時改用
  drop（webm）或 copy（mkv）即可繞過。
- PGS 規格細節（palette update flag、object caching、fragments）若遇罕見素材組合出錯，
  錯誤訊息要求附上 `.sup`，再迭代修正——不影響主線。
