# Windows 剪映 6.0.0 雙軌自動化剪輯引擎（`win_engine`）指南

本文件說明 `yichen-jianying-edit` 在 Windows 11 / 剪映專業版 6.0.0（實測版本 `6.0.0.11707`）下的原生雙軌自動化架構、資料契約、資源規範、「環境檢測中...」根因與修復方式，以及端對端 CLI 操作範例。

> **適用範圍與邊界**
> - 本指南僅針對 Windows 原生引擎 `win_engine`（統一入口 `scripts/win_jianying.py`）。
> - macOS 既有無界面流程（`scripts/headless_draft.py` 搭配 `JIANYING_HEADLESS_ROOT`）與口播編譯器（`scripts/edit_plan.py`）均保持原樣。
> - 嚴禁修改全域技能目錄 `~/.gemini/config/skills/jianying-editor`。

---

## 1. 架構總覽：雙軌出片與自動環境引導

`win_engine` 以統一的 `win-jianying-plan/v1` 剪輯計畫作為單一事實來源（Single Source of Truth），提供兩條互補的交付軌道：

| 軌道 | 模組與指令 | 產出物 | 核心用途 |
|---|---|---|---|
| **Track 1A（原生明文草稿）** | `win_engine/draft_builder.py`<br>`win_jianying.py build-draft` / `verify-draft` | 剪映草稿資料夾內的明文 `draft_info.json`、`draft_meta_info.json`、`draft_settings` | 交付可在剪映 6.0.0 開啟與繼續細調的完整多軌專案（含 MixMode、外部 `.cube` LUT、內建濾鏡、轉場、字幕、音訊）。 |
| **Track 1B（UI 自動化匯出，選配）** | `win_engine/ui_exporter.py`<br>`win_jianying.py export-ui` | 透過剪映視窗匯出的原生 `.mp4` | 當需要 100% 依賴剪映用戶端專屬雲端特效／花字進行成片匯出時使用；執行完畢於 `try/finally` 釋放視窗置頂，並經 `ffprobe` 驗收。失敗時回傳 `{"success": False, "fallback": "ffmpeg"}`。 |
| **Track 2（FFmpeg NVENC 直出）** | `win_engine/ffmpeg_exporter.py`<br>`win_jianying.py export-ffmpeg` | 高速硬體編碼 `.mp4` + `manifest.json` | 不需開啟剪映 UI 即可穩定產出成片：`--preset fast`（預設）採用 `h264_nvenc` **10Mbps**；`--preset high` 採用 `hevc_nvenc` **25Mbps**。僅當 NVENC 不可用或顯式傳入 `--allow-cpu-fallback`（且 GPU 編碼執行期失敗）時退回 `libx264`。 |

### Python 環境自動引導與 `headless_draft.py` 相容層

- **雙啟動模式皆可執行**：`win_engine/__init__.py` 與 `scripts/win_jianying.py` 會在啟動時強制設定 `stdout`/`stderr` 為 UTF-8，並自動將 `<repo_root>/.venv/Lib/site-packages` 與唯讀備援 `jianying-editor/scripts/vendor` 注入 `sys.path`。無論直接以系統 `python` 或 `.venv\Scripts\python.exe` 執行，行為皆完全一致：
  ```powershell
  $env:PYTHONUTF8="1"
  python yichen-jianying-edit/scripts/win_jianying.py doctor
  .\.venv\Scripts\python.exe yichen-jianying-edit/scripts/win_jianying.py doctor
  ```
- **`headless_draft.py` Windows 引導層**：在 Windows 下且未設定 `JIANYING_HEADLESS_ROOT` 時，執行 `scripts/headless_draft.py` 會在進入頂層 `PINS` SHA-256 驗證之前先行攔截，印出繁體中文與英文引導訊息並以結束碼 `2` 乾淨退出；若加上 `--win-native` 旗標（例如 `python yichen-jianying-edit/scripts/headless_draft.py --win-native doctor`），則會直接轉發給 `win_jianying.py`。若於 macOS 或已顯式設定 `JIANYING_HEADLESS_ROOT` 時，原有流程完全不變。

---

## 2. `win-jianying-plan/v1` JSON Schema 與規範

所有時間與來源偏移欄位皆為**非負整數微秒（`_us`）**。

```json
{
  "schema": "win-jianying-plan/v1",
  "name": "Project_Name",
  "canvas": { "width": 1920, "height": 1080, "fps": 30 },
  "tracks": [
    {
      "type": "video",
      "name": "VideoTrack",
      "segments": [
        {
          "source": "D:/abs/clip1.mp4",
          "start_us": 0,
          "duration_us": 3000000,
          "source_start_us": 0,
          "source_duration_us": 3000000,
          "speed": 1.0,
          "volume": 1.0,
          "x": 0.0,
          "y": 0.0,
          "scale": 1.0,
          "rotation": 0.0,
          "opacity": 1.0,
          "blend_mode": { "mode": "overlay", "opacity": 0.85 },
          "lut": {
            "path": "<LOCALAPPDATA>/JianyingPro/User Data/Resources/Lut/DJI OSMO Action 5 Pro D-Log M to Rec.709 V1.cube",
            "intensity": 1.0
          },
          "filters": [ { "name": "黑金", "intensity": 0.8 } ],
          "transition_out": { "name": "闪黑", "duration_us": 500000 }
        }
      ]
    },
    {
      "type": "filter",
      "name": "FilterTrack",
      "segments": [
        {
          "name": "黑金",
          "lut": null,
          "start_us": 0,
          "duration_us": 3000000,
          "intensity": 0.85,
          "keyframes": [
            { "at_us": 0, "value": 0.0 },
            { "at_us": 500000, "value": 0.85 },
            { "at_us": 3000000, "value": 0.0 }
          ]
        }
      ]
    },
    {
      "type": "text",
      "name": "SubtitleTrack",
      "segments": [
        {
          "text": "字幕內容",
          "start_us": 0,
          "duration_us": 2000000,
          "size": 6.0,
          "x": 0.0,
          "y": -0.78,
          "color": "#FFFFFF",
          "border_color": "#000000",
          "border_width": 0.05,
          "font_path": null
        }
      ]
    },
    {
      "type": "audio",
      "name": "BgmTrack",
      "segments": [
        {
          "source": "D:/abs/bgm.wav",
          "start_us": 0,
          "duration_us": 3000000,
          "source_start_us": 0,
          "source_duration_us": 3000000,
          "volume": 0.15,
          "fade_in_us": 500000,
          "fade_out_us": 500000
        }
      ]
    }
  ]
}
```

### 核心驗證規則

1. **畫布與影格率**：支援 `fps` 為 `{24, 25, 30, 50, 60}`；`width > 0`、`height > 0`。
2. **主軌與疊加軌**：第一條 `video` 軌為主軌，首段必須自 `start_us == 0` 開始，片段之間必須嚴格連續且無間隙；第二條起的 `video` 軌為畫中畫／覆疊軌，允許時間軸空隙。
3. **靜態圖片與速度邊界**：
   - `speed` 允許範圍 `[0.1, 8.0]`；`volume` 允許範圍 `[0.0, 4.0]`。
   - 影片與音訊須滿足 `|source_duration_us / speed - duration_us| <= 2` 微秒。
   - 靜態圖檔（`.png`、`.jpg`、`.jpeg`、`.webp`、`.bmp`）不限制 `source_duration_us`，`speed` 固定為 `1.0`，可指定任意 `duration_us`。
4. **強度與透明度 `[0.0, 1.0]` 嚴格邊界（100x 陷阱防護）**：
   - `opacity`、`blend_mode.opacity`、`lut.intensity`、`filters[].intensity`、全域 `filter` 軌的 `intensity` 及 `keyframes[].value` 全部嚴格限制於 `[0.0, 1.0]`。
   - **重要**：`pyJianYingDraft` 原生 `VideoSegment.add_filter()` 與 `FilterSegment()` 對強度單位的期望不一致（前者期望 `0..100` 再除以 100，後者直接傳 `0.0..1.0`）。`draft_builder.py` 會繞過此陷阱並於輸出 `draft_info.json` 時直接正規化與夾限 `materials.effects[*].value` 至 `[0.0, 1.0]`。
5. **外部 `.cube` 3D LUT 規則**：
   - **絕不複製 `.cube` 檔案進草稿目錄**；`verify-draft` 若在草稿目錄下發現任何 `.cube` 檔案將直接判為驗證失敗。
   - `draft_info.json` 的 `materials.effects`（`type: "filter"`）直接以正斜線路徑（`/`）指向原始 `.cube` 位置，`effect_id` 與 `resource_id` 為正規化路徑的 MD5；片段層級同時設定 `enable_lut: true` 與 `enable_adjust: true`。
6. **轉場（`transition_out`）規則**：
   - 禁止放在軌道的最後一個片段上。
   - 同一軌道（含主軌與覆疊軌）中，帶有 `transition_out` 的片段與下一片段之間必須**嚴格連續**（`next_seg.start_us == seg.start_us + seg.duration_us`），且 `0 < duration_us <= min(seg.duration_us, next_seg.duration_us)`。
7. **全域濾鏡軌（`type: "filter"`）規則**：
   - 每個片段必須在 `"name"`（剪映內建濾鏡）與 `"lut"`（`.cube` 檔案路徑或名稱）之間**二選一互斥**。
   - `draft_builder.py` 注入 `draft_info.json` 時，每個全域濾鏡片段固定寫入 `render_index: 11000`、`enable_lut: true`、`enable_adjust: true`，並支援 `KFTypeFilter` 線性關鍵影格（`at_us` 相對於片段起點且嚴格遞增）。
   - 注意：Track 2 FFmpeg 會完整套用 `.cube` LUT，但剪映專屬內建濾鏡（如 `黑金`）僅於 Track 1 剪映內生效，Track 2 會略過並於 `manifest.json` 的 `warnings` 中記錄提示。

### 10 種 `MixMode` 原生對照表（`MixMode.json`）

`normal` 不寫入 `mix_mode` 材質，僅設定 `clip.alpha = opacity`。其餘 10 種原生混合模式於 `draft_info.json` 寫入 `materials.effects`（`type: "mix_mode"`、`effect_id = MixMode.resourceId`、`resource_id = MixMode.effectId`、`value = opacity`）並同步設定 `clip.alpha = opacity`；Track 2 FFmpeg 則先將覆疊片段依 `x/y/scale/rotation/opacity` 合成至全畫布 `rgba`/`gbrp` 圖層，再進行 `blend` 與 `maskedmerge`：

| `nameId`（`MixMode.json`） | 簡 / 繁名稱 | 常用英文別名 | `effect_id` (`resourceId`) | `resource_id` (`effectId`) | Track 2 FFmpeg 對應 |
|---|---|---|---|---|---|
| `over_lay` | 叠加 / 疊加 | `overlay`, `over_lay` | `6758324989931295240` | `871340` | `blend=all_mode=overlay` |
| `multiply_blend_mode` | 正片叠底 / 正片疊底 | `multiply`, `multiply_blend_mode` | `6758325895519277582` | `871333` | `blend=all_mode=multiply` |
| `color_filter` | 滤色 / 濾色 | `screen`, `color_filter` | `6758325170760323597` | `871339` | `blend=all_mode=screen` |
| `soft_light` | 柔光 | `soft_light`, `softlight` | `6758325439212556814` | `871337` | `blend=all_mode=softlight` |
| `glare_pc` | 强光 / 強光 | `hard_light`, `glare_pc` | `6758325264670790152` | `871338` | `blend=all_mode=hardlight` |
| `dark_en` | 变暗 / 變暗 | `darken`, `dark_en` | `6758324839670354445` | `871342` | `blend=all_mode=darken` |
| `bright_en` | 变亮 / 變亮 | `lighten`, `bright_en` | `6758324919789949453` | `871341` | `blend=all_mode=lighten` |
| `color_dodge` | 颜色减淡 / 顏色減淡 | `color_dodge`, `dodge` | `6758325800031752712` | `871334` | `blend=all_mode=dodge` |
| `linear_deepening` | 线性加深 / 線性加深 | `linear_burn`, `linear_deepening` | `6758325619253056013` | `871336` | `blend=all_expr='max(0,A+B-255)'`（8-bit GBR） |
| `darken_color` | 深色 | `darker_color`, `darken_color` | `6758325724848853518` | `871335` | `blend=all_mode=darken`（近似並寫入警告） |

---

## 3. 草稿覆寫與檔案鎖定安全原則

- **預設不覆寫既有草稿**：`build-draft` 與 `run` 預設 `overwrite=False`、`--on-conflict error`，遇到同名草稿直接拋出 `FileExistsError` 拒絕寫入；若傳入 `--on-conflict timestamp`，則自動改為 `<專案名>_YYYYMMDD_HHMMSS` 建置新草稿。
- **顯式 `--overwrite` 清除舊加密檔**：唯有明確傳入 `--overwrite` 時，才會完整清空目標草稿資料夾，並刻意刪除剪映 6.0.0 遺留的加密／暫存檔（`draft_content.json`、`draft_content.json.bak`、`crypto_key_store.dat*`、`template*.tmp`），確保剪映重新啟動後直接讀取新的明文 `draft_info.json`。
- **安全鎖定處理**：若目標草稿正於剪映編輯視窗開啟而觸發 `PermissionError`，引擎會明確提示使用者先關閉該草稿或退回剪映首頁後再重試，**絕不強制結束 `JianyingPro.exe`**。

---

## 4. 剪映 6.0.0「環境檢測中...」根因與 `doctor --fix-env-detect`

### 實證根因

透過檢查 `VECreator.dll`、`VEDetector.exe`、`User Data\Log\VeDetector_*.log`、`User Data\Config\{EnvDetect.json, EnvDetectSimulate.json, commonSetting.ini}` 與登錄檔 `HKCU\Software\Bytedance\JianyingPro`，確認「每次啟動剪映都跳出『環境檢測中...』」並非草稿內容造成，而是以下連鎖條件所致：

1. **啟動閘門（`VECreator.dll` + `VEConfig.dll`）**：`CheckEnvDetectorTask::needStartVEDetectorUI` 入口（`0x7e2500`）會先透過 `VEConfig::getBuriedPointLogCfgIni()` 讀取 `User Data\Config\buriedPointLogCfg`（無 `.ini` 副檔名）底下 `[General]` 的 `disable_env_detector`；唯有該值未設為 `true` 時，才會繼續讀取登錄檔 `HKCU\Software\Bytedance\JianyingPro` 的 `env_detector_version` 與 `need_recheck`。當 `need_recheck == 1` 且 `buriedPointLogCfg` 未啟用 `disable_env_detector=true` 時，主程式會立即退出並改啟動前景 `VEDetector.exe`（環境檢測中...）。
2. **新驅動無限重觸發迴圈（`VEDetector.exe`）**：在較新的 NVIDIA 驅動（如本機 RTX 5060 Ti 由 `32.0.15.9579` 升級至 `32.0.16.1692` / `616.92`）上，前景 `VEDetector.exe`（`CheckAll`）每次都會在 `type:11`（`NvSettingsCheck` -> `updateDriver.cpp:1226`）提早中斷（`finish=False`），永遠無法抵達 `checkFinish`。
3. **版本狀態脫鉤**：因前景檢測中斷，`EnvDetect.json` 停留在舊版驅動 `32.0.15.9579`、`commonSetting.ini` 停留在 `nv_driver_branch_version=595.79`，而背景首頁模擬檢測（`EnvDetectSimulate.json`）測得新驅動 `32.0.16.1692` 並保持 `need_recheck=1`，導致每一次重開剪映（例如新建草稿後冷啟動）都會無限重觸發「環境檢測中...」。
4. **草稿中繼資料與 `root_meta_info.json` 原則**：`pyJianYingDraft` 範本預設的 `draft_meta_info.json` 與 `draft_settings` 時間與路徑欄位多為空值或 `0`。`draft_builder.py` 會正確填入 `draft_id`、`draft_name`、`draft_fold_path`、`draft_root_path`、`tm_draft_create`、`tm_draft_modified`、`tm_duration`、`draft_settings` 時間戳以及 `platform.os = "windows"`，同時**不改寫全域 `root_meta_info.json`**，讓剪映 6.0.0 在啟動時依碟上草稿目錄自然掛載。

### 診斷與安全冪等修復

執行 `doctor` 可即時檢查上述所有項目（確認剪映已完全關閉後再加 `--fix-env-detect`）：

```powershell
$env:PYTHONUTF8="1"
# 僅診斷不改機
python yichen-jianying-edit/scripts/win_jianying.py doctor

# 安全修復（須先手動關閉 JianyingPro.exe 與 VEDetector.exe）
python yichen-jianying-edit/scripts/win_jianying.py doctor --fix-env-detect
```

`repair_env_detect_state()` 執行前會先檢查是否仍有 `JianyingPro.exe` / `VEDetector.exe` 在執行（若有則安全中止，絕不殺進程），建立不覆蓋既有備份的 `.bak`（`buriedPointLogCfg.bak`、`EnvDetect.json.bak`、`commonSetting.ini.bak`、`hkcu_jianyingpro.envdetect.bak.json`），接著設定：
- `User Data\Config\buriedPointLogCfg`（`[General]`）：寫入 `disable_env_detector=true`（`VECreator.dll` 真正讀取的開關，即使背景 `CheckAllSimulate` 後續將登錄檔 `need_recheck` 設回 `1` 也能徹底阻斷前景彈窗）
- `HKCU\Software\Bytedance\JianyingPro\need_recheck = 0`（`REG_DWORD`）
- 同步 `EnvDetect.json` 的 NVIDIA `driver_version` 與 `commonSetting.ini` 的 `nv_driver_branch_version` 至現行安裝驅動版本。

---

## 5. 端對端操作範例

### 5.1 環境健檢與資產目錄同步 / 搜尋

```powershell
$env:PYTHONUTF8="1"

# 1. 檢查雙軌環境與依賴健康度
python yichen-jianying-edit/scripts/win_jianying.py doctor

# 2. 掃描 MixMode.json (10)、LutImportCfg.json (6)、本機明文草稿與 pyJianYingDraft 資產
python yichen-jianying-edit/scripts/win_jianying.py sync-catalog

# 3. 搜尋特定混合模式、LUT、濾鏡或轉場
python yichen-jianying-edit/scripts/win_jianying.py search-asset 疊加 --kind mix_mode
python yichen-jianying-edit/scripts/win_jianying.py search-asset "D-Log M" --kind lut
python yichen-jianying-edit/scripts/win_jianying.py search-asset 閃黑 --kind transition
```

### 5.2 銜接 `edit_plan.py`（口播剪輯編譯產物 `compiled.json`）

```powershell
$env:PYTHONUTF8="1"

# 由 edit_plan.py 產生的 compiled.json 轉成 win-jianying-plan/v1
# 若本機沒有「啵1」音效快取，加上 --allow-missing-sfx 改以警告略過
python yichen-jianying-edit/scripts/win_jianying.py from-compiled `
  yichen-jianying-edit/work/demo/compiled.json `
  -o yichen-jianying-edit/work/demo/plan.json `
  --name Demo_Speech_Edit `
  --lut "DJI OSMO Action 5 Pro D-Log M to Rec.709 V1.cube" `
  --filter 黑金 `
  --transition 閃黑 `
  --allow-missing-sfx
```

### 5.3 銜接 `yichen-content-archive`（抖音／小紅書下載目錄）

支援三種輸入來源：
1. **抖音單檔或目錄**：`*.mp4.metadata.json` 或含 `douyin_*.mp4` 的目錄。
2. **小紅書單筆或目錄**：`xhs_<note_id>.metadata.json` 或筆記目錄。影片筆記自動綁定單一優先 `.srt` 字幕（順序：`*.source_*.srt` > `*.zh*.srt` > 第一個排序 `.srt`，可用 `--no-subtitles` 關閉）；圖文筆記依序號載入 `images/xhs_<note_id>_*` 並依 `--image-duration-us`（預設 `3000000` 微秒）建立連貫片段。
3. **封存根目錄 / 清單**：含 `archive-manifest.jsonl`（僅納入 `status == "success"` 之紀錄）或 `handoff.json` 的目錄。

```powershell
$env:PYTHONUTF8="1"

python yichen-jianying-edit/scripts/win_jianying.py from-archive `
  "D:/path/to/archive_dir" `
  -o yichen-jianying-edit/work/archive_demo/plan.json `
  --name Archive_Highlight `
  --canvas 1080x1920 `
  --fps 30 `
  --image-duration-us 3000000 `
  --transition 疊化
```

### 5.4 建置草稿、結構驗證與雙軌出片

```powershell
$env:PYTHONUTF8="1"

# Track 1A：僅建置並驗證原生草稿
python yichen-jianying-edit/scripts/win_jianying.py build-draft `
  yichen-jianying-edit/work/demo/plan.json `
  --on-conflict timestamp

# 單獨結構驗收指定草稿資料夾
python yichen-jianying-edit/scripts/win_jianying.py verify-draft `
  "%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft\Demo_Speech_Edit"

# Track 2：僅跑 FFmpeg NVENC（fast = h264_nvenc 10Mbps；high = hevc_nvenc 25Mbps）
python yichen-jianying-edit/scripts/win_jianying.py export-ffmpeg `
  yichen-jianying-edit/work/demo/plan.json `
  -o yichen-jianying-edit/work/demo/render_high.mp4 `
  --preset high `
  --overwrite

# Track 1B（選配）：若剪映已開啟在首頁，透過 UI 自動化匯出
python yichen-jianying-edit/scripts/win_jianying.py export-ui `
  Demo_Speech_Edit `
  -o yichen-jianying-edit/work/demo/ui_export.mp4 `
  --resolution 1080 `
  --fps 30 `
  --overwrite

# 一次執行雙軌（Track 1A 原生草稿 + Track 2 FFmpeg NVENC 10Mbps）並產出 manifest.json
python yichen-jianying-edit/scripts/win_jianying.py run `
  yichen-jianying-edit/work/demo/plan.json `
  --mode both `
  --out-dir yichen-jianying-edit/work/demo_run `
  --preset fast `
  --overwrite
```

### 5.5 `manifest.json`（`win-jianying-manifest/v1`）交接格式

`run`、`build-draft --manifest`、`export-ffmpeg --manifest` 與 `export-ui --manifest` 皆會產出標準化交接檔，供下游工具（如社群發布或驗收檢核）直接讀取成片路徑、編碼規格、草稿路徑與警告訊息：

```json
{
  "schema": "win-jianying-manifest/v1",
  "created_at": "2026-12-25T16:00:00+00:00",
  "plan_name": "Demo_Speech_Edit",
  "mode": "both",
  "draft": {
    "name": "Demo_Speech_Edit",
    "path": "<LOCALAPPDATA>\\JianyingPro\\User Data\\Projects\\com.lveditor.draft\\Demo_Speech_Edit",
    "verified": true,
    "overwritten": true
  },
  "outputs": {
    "ffmpeg": {
      "path": "<REPO_ROOT>\\yichen-jianying-edit\\work\\demo_run\\render.mp4",
      "preset": "fast",
      "codec": "h264_nvenc",
      "target_bitrate": "10M",
      "duration_sec": 6.0,
      "width": 1920,
      "height": 1080,
      "audio_streams": 1,
      "bit_rate": 10123456,
      "warnings": []
    },
    "ui_export": null
  }
}
```
