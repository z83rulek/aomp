# aomenc 整合問題記錄：預設兩段式編碼 與 執行緒上限

日期：2026-12-01
地點：HPE Cray XD295v（`chihyaoxd295v`，192.168.8.125，SSH 別名 `ubuntu125`）
狀態：**已修正（2026-12-01，本 repo 已落地）**——修 A/B/C 與 threads 上限皆已實作並有回歸測試（見 §0.1）。本文件保留原始失敗分析與實測數據，作為修正的依據與日後查核依據。

---

## 0. 摘要

| # | 問題 | 嚴重度 | 症狀 | 當時的繞法（現已由程式強制） |
|---|---|---|---|---|
| 1 | aomenc `--passes` **預設為 2**，但 Y4M **管線（pipe）輸入只能讀一次**；第二趟沒資料時 aomenc 仍回 `exit 0` 並留下僅 32 bytes 的 IVF 表頭。aomp 只檢查「輸出檔 > 0 bytes」→ 誤判 segment 成功，最終產出**無法解碼的 mkv** | 高（靜默資料損毀級） | 輸出檔案小得可疑、編碼速度快得可疑、驗證階段 `decoded 0 frames` | 管線模式加 `-p 1`；要兩段式改用 `--aomenc-input file` |
| 2 | aomp auto threads = `cpu_count // workers`，**可能超過 libaom 的 `MAX_NUM_THREADS = 64`**，aomenc 初始化即拒絕 | 中（大聲失敗，不產壞檔） | `g_threads out of range [..MAX_NUM_THREADS]`；在 >64 核機器上 `-w 1` 永遠跑不起來 | 明確給 `--threads ≤ 64`，或讓 `-w ≥ 2` |

兩者都是「**aomp 對真實 aomenc 的假設，與上游實際行為不一致**」，且都屬於在開發環境（Windows + stub + <64 核）不會觸發的組合。

### 0.1 修正狀態（已落地）

| # | 修正 | 位置 |
|---|---|---|
| 1 | **永遠顯式傳 pass 數**（`--passes=N`），不再依賴 aomenc 的 build 預設；使用者明確給的 `-p`／`--passes` 優先且不重複附加 | `encode.py:build_aomenc_cmd()` |
| 1 | **pipe + 2-pass 在啟動時就拒絕**（`ConfigError` → exit 2），訊息指向 `--aomenc-input file`，不浪費時間編出空片段 | `cli.py:run()`（輸入模式決定後） |
| 1 | **segment 驗證改為解析 IVF 實際 frame record 數**，必須等於 `seg.frames`；空 IVF（0 幀）直接判定 segment 失敗 | `encode.py:ivf_frame_count()`、`encode_segment()` |
| 1 | **resume 時也複驗幀數**：舊 workdir 裡「done 但 0 幀」的 segment 會被判損壞、只重編那一段（升級後自動修復受害者） | `cli.py:reconcile()` |
| 2 | **auto threads 夾在 `AOMENC_MAX_THREADS = 64`**；明確超限的 `--threads N` 與 `--aomenc-args --threads=N` 啟動即 exit 2 | `util.py:auto_threads()`、`cli.py:collect_aomenc_args()`／`run()` |

回歸測試（`tests/run_tests.py`，全部使用 stub）：

| 測試 | 覆蓋 |
|---|---|
| `test_ivf_frame_count_unit` | IVF record 計數（含 8-byte timestamp、空表頭、非 IVF、截斷） |
| `test_empty_ivf_segment_fails` | stub 只寫 32-byte 表頭且 rc=0 → segment 失敗、整體 exit 1、不產出 `.ivf` |
| `test_pass_count_always_explicit` | 未指定時 cmd 必含 `--passes=1`；使用者 `-p 2`（file 模式）不重複附加且每 segment 有獨立 `--fpf` |
| `test_pipe_twopass_rejected` | `--aomenc-input y4m` + `-p 2` → exit 2 且提示 `--aomenc-input file` |
| `test_thread_limits` | `auto_threads()` 在 128 核下給 64；`--threads 128`／`--threads=128`／負值皆 exit 2 |
| `test_reconcile_rejects_empty_segment` | 舊 workdir 中「done 但 0 幀」的 segment，resume 時會被 reconcile 判為損壞並只重編那一段 |

§2.5／§3.3 的原始建議程式碼有兩處錯誤，落地版已修正：`-p=…` 改用較通用的 `--passes=N`；
IVF frame record 的步進是 `12 + payload`（4-byte size + **8-byte timestamp** + payload），
不是 `4 + payload`。

### 0.2 同輪複查另外修掉的小問題

| 問題 | 現象 | 修正 |
|---|---|---|
| `--check-env` 在非 UTF-8 console 崩潰 | Windows（cp950）執行 `python -m aomp --check-env`，列工具版本時 `UnicodeEncodeError: 'cp950' codec can't encode character '\ufffd'` 直接 traceback（版本字串以 `decode(..., "replace")` 解出替代字元） | `cli.main()` 開頭把 stdout/stderr `reconfigure(errors="replace")`；任何不可編碼字元改印 `?`，不再中斷 |
| `--check-env` 相對路徑失效 | `--check-env --aomenc tests/aomenc-stub.cmd`（相對路徑）在 Windows 回 `WinError 193`；但正常編碼流程的 `which_or()` 會轉絕對路徑而可用 | `check_env()` 改用 `which_or()`，與實際執行一致；`test_check_env` 增加相對路徑斷言 |

兩者都與 aomenc 行為無關，屬工具本身的健壯性；修好後 `--check-env` 才真的能當「部署前先在
目標機跑一次」的檢查。

---

## 1. 測試環境

| 項目 | 值 |
|---|---|
| OS | Ubuntu 24.04.5 LTS，kernel 6.8.0-139-generic |
| CPU | 2 × AMD EPYC 9335（Zen 4）→ **128 vCPU** |
| aomenc | libaom **v3.15.3**，commit `daa4d0b`，自行編譯於 `/root/aom/build-avx512`，安裝至 `/opt/aom/bin`（PATH：`/usr/local/bin/aomenc`）<br>編譯參數含 `-DENABLE_AVX512=1 -DCONFIG_HIGHWAY=1` |
| ffmpeg / ffprobe | 6.1.1-3ubuntu5（apt，含 libaom、libopus） |
| aomp | `/home/a/aomp`（本 repo 的部署複製），啟動器 `/usr/local/bin/aomp` |
| Python | 3.12.3 |
| 測試素材 | ffmpeg lavfi `testsrc2` 6 秒 1280×720@24fps（**144 幀**）+ 440 Hz sine → AAC，封裝 mp4 |

已先排除「編譯器本身有問題」：同一支 aomenc 以 `-p 1` 編出的 IVF，ffprobe 可讀、ffmpeg 可解碼、`-c copy` 轉 mkv 後亦可解碼，aomdec 正常；且 AVX-512 路徑與純 AVX2 路徑輸出**逐位元組相同**。故下列失敗與 SIMD/編譯設定無關。

---

## 2. 問題一：預設兩段式 × 一次性管線 → 靜默產出空片段

### 2.1 症狀（實測數值）

指令（`-w 8 --threads 16 -s 2`，未指定 `-p`）：

```
segments: 3  frames per segment: 48
Segments: 3   Completed: 3   Running: 0   Pending: 0   Failed: 0
Frames: 144/144 (100%)   Speed: 358.86 fps        ← 720p 不可能這麼快
VALIDATION FAILED
  ok   codec: av1
  ok   dimensions: 1280x720 vs 1280x720
  FAIL decode_and_frame_count: decoded 0 frames, expected 144 (rc=183)
```

輸出檔案：`60505 bytes`（其中幾乎只有 Opus 音軌；影片軌實質為空）。

```console
$ ffprobe -select_streams v:0 -count_frames -show_entries stream=nb_read_frames out.mkv
[NULL @ ...] No sequence header available
nb_read_frames=N/A
```

不論 `-w`／`--threads` 怎麼調（實測 A: `w4/auto32`、B: `w8/t16`、C: `w16/t8`），輸出大小**恆為 60505 bytes** → 表示每個 segment 內容相同且皆為空殼，與平行度無關。

### 2.2 根因鏈

1. **libaom aomenc 在 AV1 + good quality（預設 usage）下，`--passes` 的預設值是 2**。
   上游原始碼寫得很明白（v3.15.3 `apps/aomenc.c:729-740`）：

   ```c
   /* Validate global config */
   if (global->passes == 0) {
   #if CONFIG_AV1_ENCODER
       // Make default AV1 passes = 2 until there is a better quality 1-pass
       // encoder
       if (global->codec != NULL)
         global->passes =
             (strcmp(get_short_name_by_aom_encoder(global->codec), "av1") == 0 &&
              global->usage != AOM_USAGE_REALTIME) ? 2 : 1;
   #else
       global->passes = 1;
   #endif
   }
   ```

   * 會被強制降為 1 趟的只有 **realtime**（`--rt`，同檔 744-750 行，會印 `Enforcing one-pass encoding in realtime mode`）與 **all-intra**（751-754 行）。
   * **`--end-usage=q`（CRF）不影響趟數**，只決定率控模式；第一趟仍會跑統計。
   * **`--cpu-used=N` 不變更 usage mode**，要 realtime 必須明寫 `--rt`。
   * 常見誤解源自 x264/x265：它們的 CRF 預設單趟，aomenc 在此行為不同。
   * 未帶 `-p` 時，aomenc 的進度訊息即出現 `Pass 1/2 ...`。

2. aomp 在 Linux 預設以 **Y4M over stdin** 餵 aomenc（見 `encode.py:build_aomenc_cmd()`，`src = "-"`；平台預設差異記於 commit `537d126`）。pipe 為**不可重讀**的一次性資料流。
3. 第一趟讀光所有幀並寫出 `.fpf` 統計檔；第二趟再次要求輸入時，管線已 EOF：

   ```
   Pass 1/2 frame   24/25      6000B ... (472.86 fps)
   Pass 2/2 frame    0/0          0B       0b/f       0b/s       0 us (0.00 fps)
   ```

   → 第二趟編了 **0 幀**。
4. aomenc 此時**回傳 exit code 0**，輸出檔只有 **32 bytes**（IVF `DKIF` 檔案表頭，零個 frame record）。
5. aomp 的 segment 成敗判定（**修正前**）只看「exit code 為 0 且檔存在、大小 > 0」：

   ```python
   # encode.py:encode_segment()（修正前）
   if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
       return False, "aomenc produced no output", ...
   ```

   `32 > 0` → 判定成功，`.part` 原子改名為正式 segment 並記入 manifest（含 SHA-256）。
6. concat + stream copy 把空片段拼起來 → mkv 有 av1 影片軌、但沒有 sequence header，任何播放器/ffmpeg 都解不出幀。

### 2.3 為什麼開發流程沒抓到

* `tests/stub_aomenc.py` 以 **ffmpeg 的 libaom encoder** 取代真實 aomenc；ffmpeg 自己管理 pass，不會出現「第二趟 EOF 後回 rc=0 的空 IVF」。
* Windows 開發預設走 `--aomenc-input file`（每段暫存 `.y4m`），**檔案可重讀**，兩段式本來就正常。
* 因此「pipe + aomenc 預設 2-pass」這條路徑在修正前完全沒有測試覆蓋。修正後以 stub 開關
  `AOMP_STUB_EMPTY_IVF=1` 重現同一症狀（寫 32 bytes 表頭、rc=0），由
  `test_empty_ivf_segment_fails` 守住計數驗證；另有 `test_pipe_twopass_rejected`
  守住組合拒絕。

### 2.4 最小重現（不經 aomp）

```bash
# 未帶 -p：第二趟 0 幀、輸出 32 bytes、rc=0
ffmpeg -v error -i input.mp4 -frames:v 6 -f yuv4mpegpipe - \
  | aomenc --ivf -o /tmp/nop.ivf --cpu-used=8 --threads=16 - ; echo "rc=$?"
stat -c %s /tmp/nop.ivf          # → 32

# 帶 -p 1：正常
ffmpeg -v error -i input.mp4 -frames:v 6 -f yuv4mpegpipe - \
  | aomenc -p 1 --ivf -o /tmp/ok.ivf --cpu-used=8 --threads=16 - ; echo "rc=$?"
stat -c %s /tmp/ok.ivf           # → 數萬 bytes，ffprobe 可解碼
```

### 2.4b 趟數實測矩陣（320×240、24 幀，`--threads=4`）

| 輸入方式 | 參數 | aomenc 實際趟數 | 輸出大小 | 可解碼 |
|---|---|---|---|---|
| pipe | 無 `-p`、無 end-usage | `Pass 1/2` → `Pass 2/2 frame 0/0` | **32 B** | ✗ 0 幀 |
| pipe | 無 `-p`、`--end-usage=q --cq-level=40` | `Pass 1/2` → `Pass 2/2 frame 0/0` | **32 B** | ✗ 0 幀 |
| pipe | 無 `-p`、`--end-usage=vbr --target-bitrate=500` | `Pass 1/2` → `Pass 2/2 frame 0/0` | **32 B** | ✗ 0 幀 |
| pipe | `--rt --cpu-used=8` | `Pass 1/1` | 9,154 B | ✓ |
| pipe | `--rt -p 2`（被上游夾成 1 趟） | `Pass 1/1` | 9,154 B | ✓ |
| **file** | 無 `-p`（與上面相同的預設） | `Pass 1/2` → `Pass 2/2` | 6,226 B | ✓ **24/24 幀** |

判讀：

* good quality 模式下，**三種 `end-usage` 的預設趟數都是 2**；`--end-usage` 不影響趟數。
* realtime（`--rt`）與 all-intra 會把趟數強制為 1，因此管線輸入在 realtime 下不會踩到本問題。
* **對照組是最後一列**：完全相同的預設值，只要輸入是可重讀的檔案，兩趟就正常完成並產出可解碼的 24 幀。
  → 根因是「pipe 不可重讀 + 第二趟 EOF 時 aomenc 仍回 rc=0」，不是兩段式編碼本身有問題。

### 2.5 修法（已實作，依優先序）

**修 A（已實作）：永遠顯式傳 pass 數**（`encode.py:build_aomenc_cmd()`，在 `cmd += ["--ivf", "-o", out]` 之後）

```python
    cmd += ["--ivf", "-o", out]
    # aomenc's own default is 2 passes in good-quality AV1 mode, while a
    # one-shot pipe cannot be re-read for pass 2 (pass 2 then encodes 0 frames
    # and aomenc still exits 0). Always state the pass count so behaviour never
    # depends on the build default; an explicit user -p/--passes wins.
    if not getattr(cfg, "has_passes_arg", False):
        cmd.append(f"--passes={getattr(cfg, 'passes', 1)}")
```

`has_passes_arg` 由 `cli.collect_aomenc_args()` 解析（回傳值新增第 5 個元素）後放進
`EncodeConfig`，因此使用者給的 `-p 2`／`--passes=2` 原樣透傳，不會被覆寫或重複附加。
形式用 `--passes=N` 而非 `-p=N`：長選項的 `=` 形式在各版 aomenc 都保證可用。

**修 B（已實作）：pipe + 2 pass 是無效組合，啟動時擋下**
在 `cli.py:run()` 決定完輸入模式之後：

```python
    if passes >= 2 and not file_input:
        raise ConfigError(
            "2-pass encoding needs re-readable input: aomenc's second pass cannot "
            "re-read a one-shot pipe and would silently write an empty segment. "
            "Add --aomenc-input file (or drop -p 2)."
        )
```

採「明確拒絕」路線（exit 2）而非自動降檔：`--aomenc-input auto` 在 Linux 是 pipe，
自動切成 file 會讓使用者沒預期到磁碟佔用（每段一份 `.y4m`）。Windows 的 `auto`
本來就是 file 模式，因此 `-p 2` 照舊可用。

**修 C（已實作）：segment 驗證不能只看 size > 0**（`encode.py:ivf_frame_count()`／`encode_segment()`）
IVF 格式極易解析，stdlib 即可數出實際 frame record 數，零額外行程：

```python
def ivf_frame_count(path):
    """Count frame records in an IVF file; -1 if the file is not IVF.

    IVF layout: a 32-byte file header ('DKIF'), then per frame a 4-byte
    little-endian payload size, an 8-byte timestamp and the payload. ...
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return -1
    if size < 32:
        return -1
    n = 0
    offset = 32
    with open(path, "rb") as f:
        if f.read(4) != b"DKIF":
            return -1
        while offset + 12 <= size:
            f.seek(offset)
            raw = f.read(4)
            if len(raw) < 4:
                break
            payload = int.from_bytes(raw, "little")
            if payload == 0:          # trailing zero-size record
                break
            n += 1
            offset += 12 + payload    # 4-byte size + 8-byte timestamp
    return n
```

> 原始版本（本文件先前貼的片段）有兩個錯誤：步進漏算 8-byte timestamp，且未驗 `DKIF`
> magic；那會把後續 record 當成大小讀，數出來的幀數不可信。

`encode_segment()` 在 rc 檢查後：

```python
    got = ivf_frame_count(tmp)
    if got < 0:
        return False, (f"aomenc output is not a readable IVF file "
                       f"({os.path.getsize(tmp)} bytes)\n"
                       f"--- aomenc log ---\n{tail(log_ao)}"), 0, time.time() - t0, None, rc2
    if got != seg.frames:
        err = (f"aomenc wrote {got} frame(s), expected {seg.frames}"
               + (" (empty IVF: a 2-pass run cannot re-read a one-shot pipe)"
                  if got == 0 and getattr(cfg, "passes", 1) > 1 else "")
               + f"\n--- aomenc log ---\n{tail(log_ao)}")
        return False, err, 0, time.time() - t0, None, rc2
```

另外 `cli.reconcile()` 在 resume 時也對每個 done segment 複驗幀數（比對 manifest 的
`plan.segments[i].frames`）：升級前留下的「done 但 0 幀」workdir 只要重跑同一命令，就會
自動判為損壞並只重編那幾段，不必 `--fresh` 整個重來。

比對 aomenc log 的 `Encoded N frames` 亦可，但解析 log 較脆，故採計數 IVF。這條修好後，
即使上游 aomenc 有靜默失敗的行為，aomp 也不會再交付壞檔（`.part` 不會被改名為 `.ivf`）。

**修 D（上游 libaom，未動）**：第二趟讀不到輸入時應回非零 exit code／明確錯誤訊息，而不是 `rc=0` + 空輸出。建議回報 aomedia gerrit/issue tracker。

---

## 3. 問題二：auto threads 超過 libaom 的 64 上限

### 3.1 症狀

```
Failed to initialize encoder: Invalid parameter
    g_threads out of range [..MAX_NUM_THREADS]
```

aomp 端顯示為每個 segment 失敗（`segment N: ffmpeg rc=0, aomenc rc=1`），並在 shim 攔截中看到實際指令：

```
AO: --ivf -o job.work/segments/seg_000000.ivf.part --cpu-used=8 --threads=128 -
```

### 3.2 根因

* aomp（修正前）：`cli.py` 的 threads 計算

  ```python
  if threads is None and not has_threads:
      threads = max(1, (os.cpu_count() or 1) // args.workers)
  ```

  `--workers` 預設為 1，故 128 核機器算出 **128**。
* libaom：`av1/encoder/enc_enums.h:21` → `#define MAX_NUM_THREADS 64`，`av1_codec_initialize()` 直接拒絕更大值。

實測（同一素材、4 幀）：

| `--threads` | 結果 |
|---|---|
| 8 / 32 / 64 | OK（輸出 23363 B，可解碼） |
| 128 | FAIL：`g_threads out of range [..MAX_NUM_THREADS]` |

### 3.3 修法（已實作）

`util.py`：

```python
# libaom's av1/encoder/enc_enums.h: MAX_NUM_THREADS. aomenc rejects larger
# values at encoder init ("g_threads out of range [..MAX_NUM_THREADS]").
AOMENC_MAX_THREADS = 64


def auto_threads(cpu_count, workers):
    """Per-worker aomenc thread count, capped at libaom's MAX_NUM_THREADS."""
    return max(1, min((cpu_count or 1) // max(1, workers), AOMENC_MAX_THREADS))
```

`cli.py:run()` 在參數驗證階段（probe 之前）就擋掉明確超限值：

```python
    if args.threads is not None:
        if args.threads < 0:
            raise ConfigError("--threads must be >= 0")
        if args.threads > AOMENC_MAX_THREADS:
            raise ConfigError(
                f"--threads must be <= {AOMENC_MAX_THREADS} (libaom MAX_NUM_THREADS)"
            )
```

`cli.py:collect_aomenc_args()` 也檢查 `--aomenc-args` 裡的 `--threads=N`／`-t N`（>64 → exit 2）；
auto 值則改呼叫 `auto_threads(os.cpu_count(), args.workers)`。

要點：

* auto 值夾到上限（避免預設組合直接壞掉）：128 核 + `-w 1` → 64。
* 使用者**明確**指定的過大值在啟動時 `ConfigError`（exit 2、可立即修正），而不是等到每個 segment 各失敗一次。
* 註：`MAX_NUM_THREADS` 是編譯期常數，不同 build 可能不同；若要更穩，可在 `--check-env` 或首次執行時用一段極短的探測（例如 `-p 1 --limit=1` 搭配 `--threads=N`）找出上限並快取到 manifest。目前仍用 64 這個常數（libaom 上游未變動）。

---

## 4. 其他於本次驗證中留意到的點

| 項目 | 說明 |
|---|---|
| `--end-usage` 取值 | 只有 `q`、`vbr`、`cbr`。**沒有** `bitrate`；寫錯時 aomenc 回 `Option end-usage=bitrate: Invalid value` 並 rc=1（會正確地被 aomp 回報為 segment 失敗）。README/文件若出現 `bitrate` 建議修正。 |
| 輸出參數 `-o` | 新版 libaom 用 `-o <file>`；舊版為 `-b`。本 repo `encode.py:build_aomenc_cmd()` 已用 `-o`，且 `collect_aomenc_args()` 把 `-o/--output/--output-file` 列為 managed 參數 ✓（僅提醒：若日後要相容「只有 `-b`」的舊/特殊 build，需要探測）。 |
| `--keep-temp` 在驗證失敗時 | 修正後已複查：`cli.py:run()` 只在**成功**（且沒有 `--keep-temp`）時刪 workdir；validation-failure 分支直接 `return 1`，workdir 依設計保留。原本觀察到的「驗證失敗後 work dir 不見」最可能是之後重跑同一命令時走 fresh 重啟路徑（`fresh_manifest()` 會 `rmtree`）所造成。若要在現場確認，跑完立刻 `ls <out>.work` 即可。 |
| 兩段式的位元率語意 | 每個 segment 獨立 2-pass，等於每段各自重新分配位元率；長片分段邊界處碼率會抖動。文件宜註明（DESIGN.md 已有部分描述）。 |
| 升級相容性（舊 workdir） | 修正後 `passes` 仍預設 1、args hash 不變，因此舊 workdir 中「合法但以 aomenc 預設 2 趟編出」的 segment 會被沿用（可解碼，僅碼率分配不同）；「0 幀」的壞片段則由 `reconcile()` 的幀數複驗抓出、只重編那幾段。若要整支影片的趟數一致，重跑時加 `--fresh`。 |
| 幀數驗證的嚴格度 | 若 ffmpeg 取段實際產出少於計畫幀數（病態 seek／截斷的來源），segment 現在直接判失敗並依 `--max-retries` 重試，不再靜默交付；代價是這類輸入要試滿次數才報錯，但不會產出壞檔。 |

---

## 5. 修正後的標準指令（皆已完整通過 aomp 自帶驗證）

```bash
# 單趟 CRF（管線；Linux 預設輸入模式）→ 144/144 幀解碼通過，輸出 714813 B
# pass 數現在由 aomp 自動補（--passes=1），不需要再手動寫 -p 1
aomp input.mp4 -o out.mkv -w 16 --threads 8 \
  --aomenc-args "--cpu-used=5 --end-usage=q --cq-level=32"

# 兩趟 VBR（必須用檔案輸入，讓 aomenc 能重讀；不給 --aomenc-input file 會被拒絕）
aomp input.mp4 -o out.mkv -w 8 --threads 16 --aomenc-input file \
  --aomenc-args "-p 2 --cpu-used=6 --end-usage=vbr --target-bitrate=1200"
```

規則記憶（aomp 現在會自己把關前兩條）：

* **管線（`auto` 在 Linux/macOS、`y4m`、`raw`）⇒ 只能單趟**；寫了 `-p 2` 會在啟動時 exit 2。
* **兩段式 ⇒ 必須 `--aomenc-input file`**（Windows 的 `auto` 本來就是 file，可直接用 `-p 2`）。
* **threads 不超過 64**：auto 會被夾到 64，明確超限值啟動即 exit 2。

機上備忘：`/home/a/AOMP-NOTES.md`。libaom 建置細節與 AVX-512 驗證：`/root/aom/README.md`。

---

## 6. 回歸測試（已加入 `tests/run_tests.py`，stdlib only）

1. **stub 模擬靜默空輸出**（`AOMP_STUB_EMPTY_IVF=1`）：stub 讀完輸入、只寫 32 bytes IVF 表頭並回 rc=0。
   → `test_empty_ivf_segment_fails` 斷言 segment 全部 failed、整體 exit 1、沒有 `.ivf` 被交付。
   `test_ivf_frame_count_unit` 另外直接測 `ivf_frame_count()`（record 步進、空表頭、非 IVF、截斷）。
2. **pass 數被顯式傳遞**（`AOMP_STUB_ARGV_LOG=<path>` 記錄 argv）：`test_pass_count_always_explicit`
   斷言未指定時每個 cmd 恰好一個 `--passes=1`；使用者給 `-p 2`（file 模式）時不重複附加、
   且每個 segment 有自己的 `--fpf`。
3. **pipe + passes>=2**：`test_pipe_twopass_rejected` 斷言 exit 2、訊息含 `--aomenc-input file`。
4. **threads 上限**：`test_thread_limits` 直接測 `auto_threads()`（128 核 → 64、`-w 8` → 16、下限 1），
   並以子行程斷言 `--threads 128`、`--aomenc-args --threads=128`、`--threads -1` 都是 exit 2。
   （`os.cpu_count()` 無法跨行程 monkeypatch，故把夾值邏輯抽成純函式測試。）
5. **resume 複驗幀數**：`test_reconcile_rejects_empty_segment` 把一個 done 的 segment 換成
   32-byte 空表頭並同步更新 manifest 的 size/SHA（模擬升級前留下的 workdir），斷言重跑時
   只有那一段被重編、成品 288/288。
6. （可選，未做）真實 aomenc 的 smoke test 標記為 manual/nightly，避免 CI 依賴外部二進位；
   若要在 ubuntu125 上做，仍建議先跑 `--aomenc-input y4m` 單趟與 `--aomenc-input file -p 2` 各一次。
