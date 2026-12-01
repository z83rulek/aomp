# aomp 技術設計與驗證文件

本文件說明「平行 aomenc 影片編碼工具」的架構、關鍵設計決策、驗證結果與已知限制。
使用說明與安裝方式請見根目錄的 `README.md`。

---

## 1. 總覽

```
輸入影片
   → ffprobe 分析（媒體資訊）
   → 一次 decode pass 取得權威 frame 數 + presentation-order 時間戳（兼作 VFR 偵測）
   → frame-index 切割為 N 個 segment
   → 平行執行 N 個 worker（最多 --workers 個同時）
      每個 worker: ffmpeg -ss <start> -i input -frames:v <n> -f yuv4mpegpipe -
                   | aomenc --y4m - --ivf -o seg_XXXXXX.ivf.part
   → .part 成功後 atomic rename 為 .ivf，並記錄 size + SHA-256 到 manifest
   → FFmpeg concat demuxer + stream copy 合併（video 零 re-encode）
   → subtitles / chapters / metadata / SAR 一起 stream copy（非 Opus 音訊轉為 Opus）
   → 完整驗證（container、codec、dimensions、fps、audio、duration、精確 frame 數）
   → 成功後清理 workdir（--keep-temp 可保留）
```

### 模組架構

```
cli.py        CLI 解析、argv 預處理、流程編排、manifest 生命週期、exit code
media.py      ffprobe 分析、frame count、VFR 偵測、pixel format 映射
segment.py    frame-accurate 切割（[start_frame, end_frame)）
encode.py     Job queue + worker 線程、ffmpeg|aomenc pipe、atomic rename、retry、中斷處理
manifest.py   manifest/resume、input+args hash、checksum 驗證
mux.py        concat demuxer 合併 + audio/subs/chapters/metadata/SAR 保留
verify.py     輸出驗證（probe + 全 decode frame 計數）
progress.py   進度 UI（TTY 多行 / 非 TTY 週期摘要）
util.py       共用工具（subprocess、sha256、kill、atomic write）
```

---

## 2. 關鍵設計決策

### 2.1 Pipeline：FFmpeg pipe → aomenc（預設不產生 intermediate raw file）

評估過三種方案：

| 方案 | 缺點 | 結論 |
|---|---|---|
| A. 先切出 intermediate segment 檔（Y4M/raw） | 1080p 約 60 MB/s，2 小時影片的暫存檔非常大；disk I/O 成為瓶頸 | 預設捨棄 |
| B. **FFmpeg pipe → aomenc** | 部分 aomenc build（以 Windows 為甚）的 good 模式吃 stdin 會當機 | **預設採用**：無中間 raw 檔；Windows 上自動改用 file 模式（§4），Linux/macOS 走 Y4M stdin；resume 用「IVF 存在 + size + SHA-256」判斷；失敗只需重跑單一 segment |
| C. 直接餵 MKV segment 給 aomenc | aomenc 不吃 MKV（只吃 Y4M/raw） | 不可行 |

每個 segment 的預設命令（Y4M pipe 版）：

```
ffmpeg -hide_banner -loglevel error -nostdin
       -ss <keyframe_time> -i INPUT -ss <residual> -frames:v <N> -an -sn -dn
       [-vf yadif] -pix_fmt <fmt> -strict -1 -f yuv4mpegpipe -
       | aomenc [--y4m] - --ivf -o seg_XXXXXX.ivf.part <user args> [--threads=N]
```

`<keyframe_time>` 是 ≤ `<start_time>` 最近的 keyframe 時間，`<residual>` 是兩者之差；
keyframe 清單由 ffprobe packet 掃描取得（見 §2.2）。

**`--aomenc-input file` 模式**：對「good 模式吃 stdin 會當機」的 build（Windows 為甚），
預設（`auto`）改為先寫暫存 `.y4m` 檔再餵給 aomenc（見 §4）。Linux/macOS 預設走
Y4M pipe（stdin，靠 magic 自動偵測）。仍有 build 吃 stdin 當機時，工具會偵測 crash
並自動 fallback 到 file 模式（見 §4），因此一般使用者不需要手動指定。

### 2.2 Frame-accurate 切割

- **權威 frame 數**：`ffprobe -count_frames` 完整 decode 一次，得到 `nb_read_frames`。
  ffprobe 解碼執行緒預設是 **1**（不像多數工具有 auto），所以命令一律明確帶
  `-threads <min(cpu_count, 32)>`（`util.probe_threads()`）：907s 的 1080p H.264 實測
  273s → 15.5s，且 `nb_read_frames` 在 threads 1/4/8/16/32/auto 下逐值相同（只影響速度）。
  上限 32 是因為再上去收益趨平、只有記憶體上升；probe 只在每個輸入跑一次、發生在
  segment worker 啟動之前，所以不會與 `--workers × --threads` 搶核心。
  注意 MPEG-TS 有 program 結構，ffprobe 會把 stream **同時列在 `programs[].streams[]`
  與頂層 `streams[]`**，`-of default` 因此把同一個數字印兩次（MKV 只印一次）；
  `count_frames()` 以「所有非空行去重後必須只有一個值」解析，衝突就報錯而不是猜。
- **切割邊界**：以 **frame index** 為單位（`[start_frame, end_frame)`），不依賴粗略時間切割。
  `frames_per_segment = round(fps × segment_duration)`，最後一段取餘數。
- **keyframe + residual seek**：快速 seek 到「目標時間前最近的 keyframe」，
  再用 output-side `-ss <residual>` 從 keyframe 向前 decode 並丟棄到精確 frame。
  純 input seeking（`-ss` 在 `-i` 之前）在部分串流（m2ts 的 open-GOP / 非 IDR
  keyframe，H.264 B-frame 用 temporal-direct 參考）上不 frame-accurate：
  ffmpeg 會整段跳過「參考畫面不完整」的 frame 並重複第一個可解碼 frame 填補 PTS 間隙，
  造成輸出每段 segment 開頭約 16 frame 的凍結（frame 數不變但內容重複，驗證不會抓到）。
  aomp 以 `ffprobe -show_entries packet=pts_time,flags` 一次 container 掃描取得
  keyframe 列表（不需 decode），找不到時才退回純 input seeking；`--strict-seek`
  （decode-from-start）仍是最保守選項。
- **安全網**：最終驗證會完整 decode 輸出並比對 frame 數；frame 數相符可擋住
  mis-seek 造成的缺幀，但**無法**擋住「重複+缺幀數量相等」的凍結型損壞——
  這類損壞由上述 keyframe+residual seek 在源頭解決。
- **VFR 不允許默默轉換**：VFR 輸入預設拒絕（exit 2 + 明確訊息），除非 `--allow-cfr-convert`。

### 2.3 VFR 偵測

- 不可依賴 `avg_frame_rate != r_frame_rate`（MKV 對兩者常誤報為相同，即使實際 VFR）。
- 也不可依賴 packet pts 差值（B-frame 重排序會讓 CFR 檔的 deltas 大量跳動）。
- **解法**：在 `-count_frames` 的同一次 decode pass 中同時輸出 `frame=pts_time`
  （presentation order），對連續 frame 的 pts 差值做 median + 相對容差（2ms 或 5% × median），
  偏差 > 1% 的 frame 比例超過門檻即判為 VFR。CFR 檔因 container timebase（1ms）量化造成的
  ±1ms 抖動不會誤判。

### 2.4 平行化與 oversubscription

- worker 數由 `--workers` 指定，不猜測 CPU 數。
- aomenc 預設可吃到所有核心；若使用者未指定 `--threads`，工具自動注入
  `--threads=<min(cpu_count // workers, 64)>`，避免 `workers × threads` oversubscription。
  上限 64 是 libaom 的 `MAX_NUM_THREADS`（`av1/encoder/enc_enums.h`），超過會讓 aomenc
  初始化直接失敗；夾值邏輯集中在 `util.auto_threads()`。
- 使用者若有指定（`--aomenc-arg --threads=N` 或 `--threads N`），一律尊重；但超過 64 的
  明確值會在啟動時 `ConfigError`（exit 2），不必等到每個 segment 各失敗一次。
- **Job queue**：worker 以「atomic claim」方式從 manifest 取 segment（在鎖內同時標記
  running），杜絕兩個 worker 搶到同一 segment 的 race condition。

### 2.5 合併（零 re-encode）

- aomenc 輸出 IVF segment；全部完成後用 `ffmpeg -f concat`（demuxer）讀取，
  `-c:v copy` 組合，**AV1 video 從頭到尾不 re-encode**。
- IVF 本身不含 fps；依賴 AV1 sequence header 的 timing info 讓 ffmpeg 判讀。
  為防真實 aomenc 輸出不帶 timing info 的 edge case，mux 時額外加
  `-r <fps>`（精確分數格式，如 `-r 24000/1001`）強制 output frame rate。
- 字幕/chapters/metadata/SAR 全部從原檔 stream copy 保留：
  `-map 0:v:0 -map 1:a? -map 1:s? -map 1:d? -map_chapters 1 -map_metadata 1`。
- **有字幕時分兩段 mux**（`mux._mux_with_subtitles`，2026-12-01 修正）：第一段只混
  video+audio（+chapters/metadata），第二段才 `-map 0 -map 1:s? -map 1:d? -c copy`
  掛上字幕。原因：PGS 封包稀疏、且 **dts 比 pts 早約 65 ms**（來源實測
  `pts=4200.083411, dts=4200.018589`），單趟混流時 ffmpeg 的交錯器會把它們扣到檔尾才寫，
  後面那批封包自成一個 cluster、Timecode 被打回更早的值 → **cluster 順序倒退**
  （130 s 檔案實測 `119.981s → 0.876s`）。Cues 只索引 video/subtitle，播放器 seek 到
  受影響區間會只解到 video、**完全沒有聲音**（1422 s 檔案實測 seek 69–100 s 得到 0 bytes
  音訊），線性播放則正常（demuxer 會依時間戳排序）。移除字幕 mapping 或改成兩段式都能
  讓 cluster 恢復單調。
- 第二段的字幕輸入要位移 `(字幕 start_time − 檔案 start_time)`：ffmpeg 會用「字幕 stream
  自己的 start_time」歸零這個只有字幕的輸入，不補償的話 PGS 會早 `(sub−file)`（S2 素材
  實測 83 ms）。位移量由 `media.stream_start_times()` 取得。
- 沒有字幕時（例如 ch2 的素材）維持單趟 mux，cluster 本來就正常。
- 音訊處理（`mux._audio_args`）：純 Opus → `-c:a copy`；否則一律 `-c:a libopus`
  重編為 Opus（位元率預設 = `channels × 48k`、至少 64k，可用 `--audio-bitrate N`
  覆寫）。原因是 `pcm_bluray` 等 codec 沒有 Matroska tag、WebM 也只接受
  Opus/Vorbis，stream copy 會 mux 失敗。啟動時若來源含非 Opus 音訊而 ffmpeg 缺
  `libopus`，直接以 exit 2 拒絕。
- concat list 內的路徑做單引號 escaping（`'` → `'\''`），絕對路徑用 `/` 分隔。

### 2.6 Resume / Manifest

- 每次執行寫入 `<output>.work/manifest.json`，內容含：
  input signature（路徑、size、mtime_ns）、media 資訊、segment 計畫與邊界、
  aomenc args hash、worker/threads 設定、每個 segment 的狀態/IVF 檔名/size/SHA-256/
  exit code/錯誤/耗時/完成時間。
- **編碼原子性**：aomenc 寫 `.part`，成功 exit 0 **且** IVF frame 數正確才
  `os.replace` 為 `.ivf`；因此「半成品被誤認成功」不可能發生。
- **frame 數驗證**（`encode.ivf_frame_count()`）：exit code 0 不足以判定成功——aomenc 在
  2-pass 的第二趟讀不到輸入時會回 0 並只留下 32 bytes 的 IVF 表頭。因此每個 segment
  完成後解析 IVF 的 frame record 數（4-byte size + 8-byte timestamp + payload），必須等於
  `seg.frames`，否則該 segment 判失敗（`.part` 不改名）。
- **resume 驗證**：重跑時對每個 done segment 比對檔案存在 + size + SHA-256 **+ IVF frame 數**
  （必須等於 manifest 裡該 segment 的 `frames`）；任何不符 → 重設 pending 並刪除該檔。
  `running`/`failed` 狀態 → 重設 pending。
- **失效判定**：input signature 或 args hash（含 aomenc args、threads、pix_fmt、
  strict、deinterlace、segment 邊界）任一改變 → 自動重啟（警告 + 清空 workdir）。
- **升級相容性**：pass 數修正不改 args hash（未指定時仍是 `passes: 1`），所以舊 workdir 裡
  「合法但以 aomenc build 預設 2 趟編出」的 segment 會被沿用——可解碼，只是碼率分配與新
  編的段落不同；要整支一致就重跑時加 `--fresh`。真正壞掉的（0 幀）片段由上面的幀數複驗
  抓出，只重編那幾段。
- **失敗處理**：segment 失敗先 retry（`--max-retries`，預設 2），仍失敗則標記 failed、
  保存錯誤、終止時 exit non-zero，**已完成 segment 全部保留**；重新執行同一命令即續傳。

### 2.7 中斷與 process 清理

- 每個 ffmpeg/aomenc 用 `start_new_session=True` 建立獨立 process group；
  中斷（Ctrl-C）時對整個 group `killpg(SIGKILL)`，避免 orphan process。
- worker 在等待迴圈中每 0.2s 檢查 stop_event；被取消的 segment 回到 pending，
  下次 resume 重新處理。
- 非預期例外（如 `os.replace` OSError）會被捕獲並把該 segment 標記 failed，
  不會讓 worker 線程死亡造成 segment 卡在 running。

### 2.8 驗證

1. ffprobe 檢查 container（matroska/webm）
2. video stream：codec = av1、dimensions 一致、fps 在 1% 內
3. audio stream：數量一致；Opus 來源比對 sample rate 與 channels，非 Opus 來源
   預期為 48kHz Opus（channel 數一致）
4. **完整 decode**（`-f framecrc`）：frame 數必須等於來源 frame 數（同時驗證可解碼性）
5. duration 比對「影片推算長度 `frame_count / fps`」與「來源 container duration」兩者
   **取較接近的一個**，容差 = `max(2 frame, 250 ms)`。為什麼不能只比 `frame_count / fps`：
   輸出 container 的長度是「**最長那一條軌**的結束點」，通常是音訊，而音訊會因為來源
   priming 與目標 codec 的 padding 比最後一個 video frame 多出幾十 ms（實測 7–67 ms）；
   舊的「1.5 frame」容差（24 fps 只有 62.5 ms）會把正常成品判成失敗，batch 於是反覆重跑
   同一支。為什麼也不能只比來源長度：`--allow-cfr-convert` 會把 VFR 重新定時，輸出長度
   等於 `frame_count / fps`、與來源差很多。真正的損壞（掉幀、截斷）兩個基準都對不上，
   而精確的 frame 數由第 4 點負責。

### 2.9 來源處理與正確性備註

- **Frame 精確度**：`-ss` 放在 `-i` 前對 re-encode 輸出是 frame-accurate 的（ffmpeg
  會 seek 到最近的 keyframe 再往前 decode）。最終驗證會完整 decode 整個輸出並斷言
  精確 frame 數，因此任何會 mis-seek 的病態 container 都會讓驗證失敗，而不是默默
  產出錯誤檔案。`--strict-seek`（decode-from-start）是更保守的選項。另外每個 segment
  在 `os.replace` 前就比對 IVF 幀數與計畫值（§2.6），失敗的取段會提早報出來（依
  `--max-retries` 重試），而不是等到最後 mux + 驗證才發現。
- **VFR**：presentation timestamps 會變動的輸入預設拒絕（exit 2）；
  `--allow-cfr-convert` 會以平均 frame rate 重新定時（duration 略變，frame 數不變）。
- **Interlaced 輸入**：自動用 `yadif` 去交錯（會警告），不保留交錯模式。
- **Anamorphic 影片**：來源 SAR 保留在輸出中。
- **10/12-bit 影片**：以 10/12-bit Y4M 餵給 aomenc（`-strict -1`），bit depth 保留；
  `--bit-depth` 可覆寫深度（由 ffmpeg 做轉換）。
- **Color metadata**：預設不設定；來源有回報時，用 `--infer-color-metadata` 把
  primaries/transfer/matrix 注入 aomenc。
- **音訊**：純 Opus → stream copy；其餘一律在 mux 時轉為 Opus，位元率預設
  `max(64, channels × 48)` kbps（`--audio-bitrate` 覆寫）。來源含非 Opus 音訊而
  ffmpeg 缺 `libopus` 時啟動即 exit 2。video 從頭到尾零 re-encode。

---

## 3. 已驗證的行為（測試矩陣）

`python3 tests/run_tests.py`（stdlib-only，用 ffmpeg libaom 的 stub aomenc）全部通過：

| 情境 | 結果 |
|---|---|
| 基本流程（video + AAC + SRT + chapters + title） | 288/288 frame、24fps、audio/subs/chapters/metadata 保留 |
| workers=1、多 segment、單一 segment | frame 數精確 |
| resume（刪除一個 IVF） | 只重編被刪的那一段 |
| segment 失敗（注入失敗）後 resume | 只重編失敗的那一段，exit code 正確 |
| `running` 狀態殘留（模擬 crash） | reconcile 重設並重編 |
| IVF 被截斷 | size/checksum 不符 → 重編 |
| 輸入檔內容變更 | 自動重啟 |
| `--fresh` | 清空重來 |
| VFR 輸入 | 預設拒絕（exit 2）；`--allow-cfr-convert` 後 80/80 frame 正確 |
| SAR（4:3 anamorphic） | 輸出 SAR = 4:3 |
| 10-bit（yuv420p10le） | 輸出維持 10-bit |
| interlaced | 自動 yadif，frame 數不變 |
| `--strict-seek` | frame 數精確 |
| 30 segments × 8 workers 壓力 | 150/150 frame 精確，無 race |
| open-GOP / 非 IDR keyframe（真實 m2ts，24fps 2207 frame） | 每 48 frame 邊界 frame-accurate，無重複/掉幀（keyframe+residual seek） |
| `--check-env` / `--help` | 正常；`--check-env` 也支援相對路徑（與執行期同樣走 `which_or()`），且 cp950 console 不會因版本字串含非本字集字元而崩潰 |
| 參數驗證（`-o`、3-pass、positional） | 明確拒絕（exit 2） |
| aomenc-args quoting（含空格/等號/短參數） | 正確傳遞 |
| 2-pass + 短參數（`-w/-h/-t/-b/-p`）+ `--webm` 剝除 | 288/288 frame |
| 空 IVF 表頭（`AOMP_STUB_EMPTY_IVF=1`） | 全部 segment 判 failed、exit 1、不產出成品 |
| IVF frame 計數（`encode.ivf_frame_count`） | record 步進 `12 + payload`、空表頭 0、非 IVF／截斷 -1 |
| pass 數一律顯式（`AOMP_STUB_ARGV_LOG`） | 預設 cmd 含 `--passes=1`；使用者 `-p 2`（file）不重複附加、`--fpf` 每段獨立 |
| pipe + `-p 2` | exit 2、訊息指向 `--aomenc-input file`，不建 workdir |
| threads 上限 | 128 核 auto → 64；`--threads 128`／`--aomenc-args --threads=128`／負值 → exit 2 |
| resume 複驗幀數（`test_reconcile_rejects_empty_segment`） | 「done 但 0 幀」的舊 segment 被判損壞，只重編那一段，成品 288/288 |
| raw 輸入模式（`--aomenc-input raw` + `AOMP_STUB_NO_Y4M=1`） | 288/288 frame、AV1、audio 保留 |
| y4m 嗅探（`--aomenc-input y4m`） | 288/288 frame |
| file 輸入模式（`--aomenc-input file`） | 288/288 frame、暫存 .y4m 事後刪除 |
| auto 平台預設（`AOMP_STUB_NO_Y4M=1`） | Windows → file 模式、其他 → Y4M stdin（讀 manifest 斷言） |
| 輸出目錄不存在 | 明確錯誤（exit 2） |

另外以真實驗證：`-ss` + `-frames:v` 精確取段（240 frame 切成 80/80/80）、
IVF concat → MKV 後 24fps 正確判讀、AAC 48kHz 完整保留、yuvj→yuv420p range 轉換正確
（128→126，無色偏）。**真實 Windows aomenc v3.14.1** 以使用者實際命令參數
（good 模式 + 2-pass + 短參數 + `--webm`）端到端通過：300/300 frame、全驗證項目 ok，
且驗證了「stdin+good 會當機 → 自動 fallback 到 file 模式」的路徑（現在 Windows 的
`auto` 已預設 file 模式，該 fallback 仍保留作為強制 stdin 時的安全網）。

---

## 4. 對 aomenc CLI 的依賴（不可離線驗證的部分）

工具對 aomenc CLI 的依賴分幾種輸入模式，啟動時以 `aomenc --help` 執行時期偵測，
並由 `--aomenc-input`（預設 `auto`）決定：

| 模式 | 使用的 aomenc 選項 | ffmpeg 餵入格式 |
|---|---|---|
| `auto`（預設） | `--y4m`（僅當 build 支援；否則靠 magic 自動偵測）。Windows 上直接改走 file 模式（寫 `.y4m` 暫存檔），因為 good 模式吃 stdin 必當機 | `-f yuv4mpegpipe` |
| Y4M pipe（`--aomenc-input y4m`） | `--y4m`（僅當 build 支援）、`--ivf`、`-o FILE`、`--threads=N`、`--passes=N`；無 flag 時靠 stdin 的 `YUV4MPEG2` magic 自動偵測 | `-f yuv4mpegpipe -` |
| Raw pipe（`--aomenc-input raw`） | `--i420/--i422/--i444`、`--width`、`--height`、`--fps=N/D`、`[--input-bit-depth=D]`、`--ivf`、`-o FILE`、`--threads=N`、`--passes=N`（僅供極老/特殊 build，現代 build 一律自動偵測 Y4M） | `-f rawvideo -` |
| File（`--aomenc-input file`） | `--y4m`（僅當 build 支援；否則靠副檔名偵測）、`--ivf`、`-o FILE`、`--threads=N`、`--passes=N` | 暫存 `.y4m` 檔（encode 後刪除） |

其餘使用者參數全部原樣透傳；短參數（`-w/-h/-t/-b/-p` 等）的值會被正確保留，
`--webm` 自動剝除並警告。2-pass（`--passes=2`/`-p 2`）時工具會為每個 segment 注入
獨立的 `--fpf=<seg>.fpf`，避免平行執行時 pass 統計檔互相碰撞。

**Pass 數由 aomp 顯式控制**：使用者在 `--aomenc-args` 沒寫 `-p`/`--passes` 時，指令固定
追加 `--passes=1`（或解析出的趟數）。原因是 aomenc 在 good-quality AV1 模式的預設趟數是
**2**（只有 `--rt`/all-intra 會夾成 1，`--end-usage` 不影響），而 pipe 只能讀一次——第二趟
會編 0 幀卻仍回 `rc=0`，只留下 32 bytes 的 IVF 表頭。因此：

- `--aomenc-input y4m`／`raw`／Linux、macOS 的 `auto`（pipe）＋ `passes >= 2` → 啟動即
  `ConfigError`（exit 2），訊息指向 `--aomenc-input file`；不自動降檔（會讓使用者沒預期
  產生的 `.y4m` 暫存檔）。
- 每個 segment 完成後仍驗證 IVF frame record 數（§2.6），作為對任何 aomenc 靜默失敗的
  最後防線。

**aomenc 輸出容器**：aomenc 只支援 **IVF**、**OBU**（raw AV1 bitstream）與 **WebM**
三種容器，**沒有 MKV**。容器由 `--ivf`/`--obu`/`--webm` flag 決定；無 flag 時以輸出
副檔名判定——`.ivf`→IVF、`.obu`→OBU、其他（含 `.mkv`）→ WebM（WebM IO 有編譯時；
實測 Windows v3.14.1：`-o out.mkv` 實際寫出 EBML/WebM，`--ivf` 可覆寫）。aomp 固定
用 `--ivf` 取得 segment，最終 `.mkv`/`.webm` 由 mux 階段（§2.5）自行組出，不依賴
aomenc 的容器支援。

### 真實 Windows aomenc v3.14.1 的行為（開發機實測）

- **沒有 `--y4m` flag**，但會自動嗅探 stdin 的 `YUV4MPEG2` magic → Y4M pipe 照樣可用；
  這是 libaom 自 v1.0.0（2019）起的統一行為，非 Windows 特有。
- **good-quality 模式（預設）+ stdin 輸入 → 必 crash**（access violation、
  輸出損壞）；**改用檔案輸入則完全正常**。已驗證使用者的日常命令
  （`aomenc ... -b 10 -p 2 --webm -o out.webm input.y4m`，good 模式）可正常執行。
  → 因此在 **Windows** 上，`--aomenc-input auto` 預設直接採用 `file` 模式
  （寫暫存 `.y4m` 檔），不會先 crash 一輪；Linux/macOS 預設走 Y4M stdin
  （magic 自動偵測）。
- 若使用者強制 stdin（`--aomenc-input y4m`），或非 Windows build 仍吃 stdin 當機，
  工具偵測到 segment 以 crash exit code 失敗時，**自動 fallback 到 `file` 模式**
  重試失敗的 segment（安全網；也可手動 `--aomenc-input file` 直接指定）。
- 該 build 對**極短影片**（約 <50 frames）即使檔案輸入也可能在 good 模式 crash——
  與工具無關（直接跑 aomenc 一樣），segment 夠長就不會遇到。
- `--rt` 模式 + stdin 正常。
- raw / y4m-sniffing / file 三種輸入模式的端到端正確性另以 stub
  （`AOMP_STUB_NO_Y4M=1`）覆蓋測試。

被拒絕/限制的使用者參數（避免衝突）：`-o`、`--output-file`、`--y4m`、`--ivf`、
`--obu`、`--limit`、`--pass`、`--fpf`、`--input-bit-depth`、非 `-` 開頭的
positional token（但 `-w/-h/-t/-b/-p` 等短參數的值除外）。`--passes=3` 不支援。

開發機（Windows）無真實 aomenc 二進位，故上述介面假設以 aomenc 官方 CLI 文件為準；
部署後請先在目標機執行 `aomp --check-env` 確認版本。

---

## 5. 已知限制

- **2-pass**：`--passes=2` 支援，但每個 segment 各自跑 2-pass（位元率分配以 segment
  為單位，與整片 2-pass 略有差異）；且必須搭配 `--aomenc-input file`（pipe 無法被第二趟
  重讀，見 §4）；3-pass 不支援。
- 輸入含多個 video stream 時只編第一個，其餘 video 捨棄。
- VFR 預設拒絕；`--allow-cfr-convert` 會將影片 re-time 為平均 frame rate
  （duration 略變，frame 數不變）。
- interlaced 一律自動 yadif，無保留交錯模式。
- 非 Opus 音訊一律在 mux 階段轉為 Opus（需 ffmpeg 含 `libopus`，位元率可用
  `--audio-bitrate` 指定）；無此 encoder 時 exit 2 拒絕，因此 WebM 輸出可接受任何
  音訊來源。
- `--aomenc-input file`（及 Windows 的 `auto` 預設）會產生等於各 segment 原始大小的
  暫存 `.y4m` 檔（成功後刪除）；這是為了相容「good 模式吃 stdin 會當機」的
  Windows aomenc build。
- `--fast-count` 信任 container 的 frame 數並停用 VFR 偵測，僅適用於確定為 CFR 的檔案。
- workdir 一次只能被一個執行例使用（無 lock 檔；並發執行同一 workdir 未定義行為）。
- attachments（內嵌字型）不保留。
- ffprobe/framecrc 的完整 decode 驗證對極長影片需要一至數分鐘（正確性優先）。

### 5.1 已評估但未實作的啟動優化

probe（權威 frame 數 + VFR）已經是 `-count_frames -threads min(cpu,32)`：907 s 的 1080p
H.264 實測 273 s → 15 s。以下兩項還能再省，但都**尚未實作**：

**② demux-only 掃描（約再快 8 倍，整體約 130×）**

新增 `media.scan_packets(ffprobe, path)`，用一次
`ffprobe -select_streams v:0 -show_entries packet=pts_time,flags -of csv=p=0` 同時取得
frame 數（行數）、VFR 判定（PTS 排序後餵 `_vfr_from_pts()`）與 keyframe 清單（`K` flag），
取代現在「`analyze_frames()` 全檔解碼 + `keyframe_times()` 再掃一次全檔」的兩趟。

- 依據：5 個實檔上 `-count_packets` 與解碼計數完全相同（21766 / 21128 / 2208 / 3834 / 4692），
  且 packet PTS 排序後與 frame PTS 逐值相同（multiset identical）。
- 風險：**封包數 ≠ 可解碼幀數**。標頭/內容不符或封包損壞時 demux 會多算，而這正是現行
  decode 路徑能提早攔下的情況。segment 端 `ivf_frame_count()` 仍會抓到（`got != seg.frames`
  → 該 segment 失敗、exit 1 可續傳），所以不會靜默產出壞檔，但會從「啟動就報錯」變成
  「跑到編碼階段才失敗」。
- 必須搭配：`--strict-count`（強制走 decode 路徑）＋ 自動回退
  （`|packet_count - duration × fps| > 1%` 就 fallback 到解碼計數；`duration` 由
  `probe_input()` 已有，判斷免費）。
- 前置驗證：對實際素材全量比對 packet 數 vs 解碼數（XD295 上 94 檔 / 43885 s 約 15 分鐘），
  全數一致才值得信任這個預設。

**③ probe 結果快取**

以 `(路徑, size, mtime_ns)` 為 key，把 frame 數 / VFR / keyframe 清單寫進
`<output>.work/probe.json`。`cli.run()` 目前是「先 probe 再載入 manifest」，所以續傳與
`batch.sh` 重跑都會重付一次 probe；快取後只省這兩種情況，第一次跑仍有成本。

- 風險：快取失效條件要含 aomp 版本與影響結果的參數（`-threads`、`--strict-count`），
  否則換版本後會沿用舊值；manifest 已有 `args_hash` 可複用同一機制。
- 注意：workdir 在輸出旁，使用者刪掉 `<output>.work` 就得重 probe（可接受）。

---

## 6. 檔案清單

```
aomp/
  __init__.py   __main__.py
  cli.py        CLI + 編排
  media.py      媒體分析 / frame count / VFR / pix_fmt
  segment.py    frame-accurate 切割
  encode.py     job queue + workers + pipe + atomic rename
  manifest.py   resume / checksum
  mux.py        concat + stream copy
  verify.py     輸出驗證
  progress.py   進度 UI
  util.py       共用工具
bin/aomp              免安裝 launcher
tests/run_tests.py    測試套件（stdlib-only）
tests/stub_aomenc.py  aomenc 測試替身（ffmpeg libaom）
pyproject.toml        可選 pip install
README.md             安裝與使用說明
```
