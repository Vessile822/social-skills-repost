---
name: yichen-jianying-edit
description: 在 Windows 剪映 6.0.0 上透過 `win_engine` 執行雙軌自動化剪輯（原生明文草稿建立、10 種混合模式／Overlay、3D LUT／調色濾鏡、轉場、UI 自動匯出、FFmpeg NVENC GPU 直出，以及抖音／小紅書 `yichen-content-archive` 與口播 `edit_plan.py` 橋接），同時保留 Apple Silicon Mac 無界面剪輯入口。
---

# 剪映自動化剪輯（Windows 6.0.0 雙軌 + macOS 無界面）

## Windows 剪映 6.0.0 雙軌工作流（預設主力）

在 Windows 環境下，直接使用本 Skill 內建的 `win_engine` 與統一 CLI `scripts/win_jianying.py`（無需 macOS `jianying-headless`，且會自動載入專案 `.venv`；不要改動全域 `jianying-editor` 目錄）。完整規格、JSON Schema 與 10 種混合模式對照見 [Windows 6.0.0 雙軌指南](references/windows-6.0-dual-track.md)。

### 常用指令（執行前設 `PYTHONUTF8=1`）

```powershell
# 1. 環境健檢（含剪映 6.0.0、MixMode/LUT、FFmpeg NVENC 與 EnvDetect 狀態；修復加 --fix-env-detect）
python "<SKILL_DIR>/scripts/win_jianying.py" doctor

# 2. 搜尋本機可用資產（mix_mode / lut / filter / transition）
python "<SKILL_DIR>/scripts/win_jianying.py" search-asset 疊加 --kind mix_mode
python "<SKILL_DIR>/scripts/win_jianying.py" search-asset "D-Log M" --kind lut

# 3. 橋接上游素材為 win-jianying-plan/v1
python "<SKILL_DIR>/scripts/win_jianying.py" from-archive "<ARCHIVE_DIR>" -o "<WORK>/plan.json" --name "<PROJECT>" --canvas 1080x1920 --fps 30
python "<SKILL_DIR>/scripts/win_jianying.py" from-compiled "<WORK>/compiled.json" -o "<WORK>/plan.json" --name "<PROJECT>"

# 4. 雙軌執行（Track 1A 原生草稿 + Track 2 FFmpeg NVENC 10Mbps/25Mbps + manifest.json）
python "<SKILL_DIR>/scripts/win_jianying.py" run "<WORK>/plan.json" --mode both --out-dir "<WORK>/out" --preset fast --on-conflict timestamp

# 5. 單軌指令（僅建草稿 / 僅 GPU 直出 / 剪映 6.0.0 UI 自動匯出）
python "<SKILL_DIR>/scripts/win_jianying.py" build-draft "<WORK>/plan.json" --on-conflict timestamp
python "<SKILL_DIR>/scripts/win_jianying.py" export-ffmpeg "<WORK>/plan.json" -o "<WORK>/render.mp4" --preset fast
python "<SKILL_DIR>/scripts/win_jianying.py" export-ui "<DRAFT_NAME>" -o "<WORK>/ui_render.mp4" --resolution 1080 --fps 30
```

### Windows 執行紀律
- 預設不覆寫既有同名草稿（`--on-conflict error|timestamp`）；唯有明確確認覆寫時才加 `--overwrite`（會同步清除殘留的舊加密 `draft_content.json`）。
- 濾鏡強度與不透明度嚴格限制在 `[0.0, 1.0]`；外部 `.cube` 3D LUT 直接引用原路徑，**絕不複製進草稿資料夾**。
- 軌 2 編碼預設 `--preset fast`（`h264_nvenc` `10Mbps`），高畫質請用 `--preset high`（`hevc_nvenc` `25Mbps`）。
- 若需執行 `doctor --fix-env-detect`，必須先由使用者手動關閉剪映，**嚴禁強制結束程序**。

---

## Apple Silicon macOS 無界面剪輯（原版路徑）

默认交付可继续编辑的原生草稿。用户明确要求成片时才运行原生导出。
无界面不等于无需安装剪映；此 Skill 不包含官方程序库或完整剪辑后端。
主版本为 11.5.0，兼容 11.4.2；按当前安装的精确版本和指纹选择配置，不能混用两版导出快照。
高清黑白滤镜与橙色描边花字已移除，不再列为待验功能；旧计划或快照含这两项时明确拒绝，不静默去掉效果。

## 先确认依赖和本次范围

1. 按 [安装说明](README.md) 定位已获授权的核心项目检出目录。Skill 与核心项目
   同仓时自动定位；独立安装时设置 `JIANYING_HEADLESS_ROOT`。不要从用户其他
   项目、浏览器或聊天中搜集访问凭据，也不要自动复制官方库。
2. 运行 `python3 SKILL/scripts/headless_draft.py doctor`。核心项目缺失或版本/hash
   不符时停止原生操作；按报错修复依赖，不改固定版本和哈希来通过检查。
3. 从请求确定素材、新建或修改、速度、音效/BGM及剪辑力度。沿用本次明确参数，
   不沿用历史项目的速度和删减偏好；不明确的语义删减集中询问。
4. 转写属于独立的可选依赖。存在 `$yichen-asr` 时按其说明执行；已提供逐词稿时
   直接使用。需要付费转写必须有本次授权，不自动充值、切换服务商或重复提交。

## 选择入口

- 新建：读 [无界面计划与命令](references/headless-macos.md)。直接创建独立草稿，
  不要求先在 UI 里准备模板；在线模板不在此发行范围。
- Hypit 工程交接：读 [素材与字体交接](references/hypit-handoff.md)，将选定成片的素材、时间线和
  实际字体文件写入新建计划；文字片段可用 `font_path` 直接指定字体。
- 修改已有草稿：读 [独立副本编辑](references/edit-existing-macos.md)，保留原项目。
- 明确要求成片：读 [原生导出](references/export-macos.md)，只导出已验证的冻结快照。
- 口播语义剪辑：读 [语义与音频质检](references/editing-and-qc.md) 和
  [口播计划格式](references/plan-format.md)，由 `scripts/edit_plan.py` 统一编译时间映射。

## 执行与验收

- 源片保持不动；使用已授权的本地素材。字幕默认需要，样式按本次画面调整。
  BGM 未提出则不加。不要删除难以确认的数字、产品名或核心判断。
- `build` 只写本次隔离工作目录。`publish` / `resume-publish` 是本机剪映首页登记，
  不是线上发布；执行前让用户保存工作并完全退出剪映，不强制结束进程。
- 所有输出使用本次 `work/` 下的新目录。素材副本、hash、一致性和目录锁由工具核对；
  不把 `--expect-*` 等一致性参数误当成需要用户逐项填写的审批问题。
- 特效资源只能来自本机已合法取得的匹配缓存，保持原有许可字段与字节校验。
  不下载、解锁、伪造授权，不能把缓存存在或技术渲染成功当作会员/商用许可。
- 复合片段只能作为实验性的离线构建、修改与冻结快照导出；正式首页登记仍被阻止。
  不把它交付成已经通过原生保存持久化验收的嵌套草稿。
- 草稿需在剪映中检查画面、字幕、音量和切口，保存、退出并冷重开后回读。
  缺少 UI 条件时继续离线部分，但明确标注原生验收未完成。
- 导出后检查实际画面和声音。`encoded-and-decoded` 不代表全部内容正确；
  默认草稿交付不生成临时 MP4。失败保留现场，不自动重试、去掉效果或替换成旧快照。
- 保留原始素材和现有草稿；清理仅按本次明确授权执行，不自动永久删除文件。

## 安装范围与许可

该 Skill 与公开核心项目分别安装；只安装 Skill 不包含完整后端。
代码许可、剪映协议、素材许可和账号权益分别适用。相关声明见
[运行依赖与来源](references/dependencies-and-notices.md)。
