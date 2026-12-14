# 脚本工具与精简台账说明

> 本文件提供全部 9 个命令行脚本的用法速查、双轨 3 列工作表与按需台账表头规范，以及交付格式要求。

---

## 1. 工具脚本速查（均共享 `scripts/_common.py`）

### 1.1 检查媒体信息：`inspect_media.py`
```powershell
python scripts/inspect_media.py <原片路径> [--raw]
```
默认输出精简中文摘要（总时长 `HH:MM:SS.mmm`、分辨率、帧率、音轨、内嵌字幕流）；`--raw` 输出原始 `ffprobe` JSON。

### 1.2 初始化双轨项目：`init_project.py`
```powershell
# 全片新制（省略 --workspace-root 默认建在原片目录内并开启原片旁同名 SRT 自动同步；纯外语片用 non-zh，中外混语片用 mixed 并可传 --foreign-dialogue-srt；只要 SRT 可加 --no-lrc）
python scripts/init_project.py <原片> [--workspace-root <根目录>] --program-end HH:MM:SS.mmm --genre drama --source-language zh|non-zh|mixed [--dialogue-srt <全片对白.srt>] [--foreign-dialogue-srt <外文译文.srt>]

# 全片修订（revision）或局部精修（patch）——自动剔除对白并预填纯口述轨
python scripts/init_project.py <原片> [--workspace-root <根目录>] --program-end HH:MM:SS.mmm --project-mode patch --baseline-srt <只读基线.srt> [--dialogue-srt <对白.srt>]
```
省略 `--workspace-root` 时，项目直接建在 `<原片目录>/<片名或简写>口述影像工程/<集数或原片名>/`（例如 `示例剧集口述影像工程/02/`；片名较长时传 `--engineering-dir <简写>口述影像工程`），自动把原片旁原有同名字幕校验后收进 `<项目目录>/原始字幕/` 永久只读留底（导入 `草稿/基线/核准对白字幕.srt` 时默认自动清理常见下载站推广广告，可用 `--no-clean-subtitle-ads` 关闭），并在 `项目配置.json` 中默认开启 `sync_candidate_to_source_dir` 与 `sync_delivery_to_source_dir`（可用 `--no-sync-to-source-dir` 关闭）。

### 1.3 生成空档地图：`build_slot_map.py`
```powershell
python scripts/build_slot_map.py --project-dir <片名-口述影像> -o <草稿/临时证据/空档地图.md>
```
按对白字幕自动列出全片所有可用无对白空档（起止时间、时长、**篇幅节奏提示**与前后紧邻台词原文），同时预警 `< 800ms` 极短对白字幕（防一闪而过漏读）。

### 1.4 抽取带时间码联系表：`extract_contact_sheet.py`
```powershell
python scripts/extract_contact_sheet.py <原片> --start 00:08:34.000 --end 00:08:46.000 -o <草稿/临时证据/片段.jpg> [--fps 2] [--tile-width 360] [--quality 6]
```
封装 `ffmpeg`，在每帧左上角叠印帧号与原片绝对时间码（支持 `--fps 2` / `4` / `native`）。默认采用省流配置：`--tile-width 360`、`--quality 6`（JPEG 压缩）并输出文件大小 `SIZE_KB`；优先保存 `.jpg`（比 `.png` 省约 5 倍流量），看清小字或暗景时可显式传 `--tile-width 480` 或 `640`。

### 1.5 原声尖峰雷达 & 低体积切片提取：`analyze_audio.py`
```powershell
# 扫描非对白区间内的显著音量尖峰（纯本地 0 流量，定位撞击、碎裂、叫声、口哨等声响时间点）
python scripts/analyze_audio.py peaks <原片> --dialogue-srt <核准对白.srt> [--start HH:MM:SS.mmm --end HH:MM:SS.mmm] [--threshold-db -14]

# 提取低体积纯音频切片听审（默认单声道 32k，推荐 .m4a / .mp3，每分钟约 240 KB；.wav 自动降采样为 16kHz 单声道）
python scripts/analyze_audio.py clip <原片> --start 00:14:34.000 --end 00:15:34.000 -o <草稿/临时证据/对白段.m4a> --audio-only

# 仅在高速动作/暗景/声画疑难段截取瘦身带原声小视频（默认限宽 480px、2fps、crf 30、单声道 32k、单次 <=120s）
python scripts/analyze_audio.py clip <原片> --start 00:14:34.000 --end 00:14:46.000 -o <草稿/临时证据/院中冲突.mp4> [--fps 4] [--max-width 720] [--full-quality]
```
默认开启 AI 审片瘦身档（`PROFILE=ai-review-slim`）与 `--max-seconds 120` 保护，防止误切高码率长视频烧爆 VPN 流量与 Token；输出同步打印 `SIZE_KB`。极少数需核验左右声道或微小细节的极短片段，可显式传 `--channels 2`、`--max-width 720` 或 `--full-quality`。

### 1.6 SRT 转三列纯口述表：`srt_to_csv.py`
```powershell
python scripts/srt_to_csv.py <混合或纯口述.srt> -o <输出.csv> [--exclude-dialogue-srt <对白.srt>] [--overwrite]
```
一键剥离对白，提取干净的 3 列纯画面口述轨并预警原 SRT 时间重叠。

### 1.7 自动体检清单（只读）：`lint_script.py`
```powershell
python scripts/lint_script.py --project-dir <片名-口述影像> [--names 角色甲,角色乙] [--ref-cps 6.0] [--long-units 26] [--max-clauses 3]
```
只体检纯画面口述轨（无对白噪音），输出 12 类只读复核与无损瘦身清单：心理词、转场／取景框词、中文“他／她／它”同句多代词／连用／对白后首条代词、**超长句／多分句瘦身候选（默认 `>=26` 单位或 `>=3` 个分句）**、**常见注水套话提醒**、极短窗口、**疑似暗空白（读完余空 >=3s）**、防读屏重读间距、**疑似读不完／撞下一条口述或轻压下句对白（计入句内标点停顿，默认按 `6.0` 字/秒参考节奏估算）**、极短对白字幕、高密度 Top-N、角色点名索引。所有篇幅与密度提示绝不作为删减核心信息的硬门槛。

### 1.8 校验与混轨导出候选：`validate_and_export.py`
```powershell
python scripts/validate_and_export.py --project-dir <片名-口述影像> [--export-dialogue-srt <外文对白字幕.srt>] [--no-lrc] [--sync-to-source-dir]
```
自动读取 `草稿/项目配置.json`，执行纯口述轨校验、SRT 显示零重叠校验（针对全片中文+外文对白避让）、例外／原声／Diff 保真校验，按语言开关自动混轨导出 `<片名>_口述影像.srt`（`zh` 仅导纯口述，`non-zh` 混入全量核准对白，`mixed` 仅选择性混入 `外文对白字幕.srt`），并回读验证 UTF-8 BOM 一致性。若用户授权每次导出均同步放到原片目录，可加 `--sync-to-source-dir` 或在 `项目配置.json` 中设置 `"sync_candidate_to_source_dir": true`（以与原片完全一致的文件名 `<原片名>.srt` 写入原片旁，不带 `_口述影像` 后缀，覆盖前自动备份旧版至 `草稿/历史备份/`）。

### 1.9 一键安全晋升正式版：`promote.py`
```powershell
python scripts/promote.py --project-dir <片名-口述影像> --source "用户听审确认通过" [--sync-to-source-dir]
```
自动算哈希、追加 `用户接受记录.csv`、将已有旧版带时间戳备份至 `草稿/历史备份/`、跑正式校验并安全写入 `交付/`（加 `--sync-to-source-dir` 同步更新原片旁同名 SRT）。

---

## 2. 精简台账表头规范（统一时间戳锚定）

### 2.1 纯画面口述工作表（核心必填，极简 3 列；兼容旧 5 列）
- 表头：`开始时间,结束时间,口述文案`
- 规则：只写画面口述，不混入对白；按开始时间严格升序且不重复；`HH:MM:SS.mmm`；单行、无分类前缀、自然句末标点（含 `。！？!?…"”’」』）)》】—.`）；不越过硬终点；与对白显示时间零重叠。顺序号与毫秒时长在导出时自动计算。

### 2.2 同步与例外台账（`草稿/同步与例外台账.csv`，按需填写，平时可仅表头）
- 表头：`例外编号,口述开始时间,例外类型,真实画面开始,真实画面结束,合法空档开始,偏移毫秒,批准来源,理由与画面证据,复核结论`
- 编号：`EXC_0001`；`例外类型`：`获批提前 / 获批延后补述 / 获批语音轻压对白 / 获批超长画面`。
  - `获批语音轻压对白`：SRT 显示结束时间仍须早于下句对白起点（防读屏重读），用于记录经用户批准语音轻微压住对白开头的同步短句。

### 2.3 关键原声反查台账（`草稿/关键原声反查台账.csv`，按需填写，平时可仅表头）
- 表头：`声音事件编号,开始时间,结束时间,可听事件,仅凭原声能否唯一理解,连续画面证据,需补足的视觉关系,必需文案片段,成稿覆盖时间点,处理结论,复核结论`
- 编号：`SND_0001`；`成稿覆盖时间点` 填一个或多个口述开始时间 `HH:MM:SS.mmm`（或 `原声已足够`）；校验器自动验证 `关系=逐字片段` 逐字出现在对应口述正文中。

### 2.4 修订变更记录（`草稿/修订变更记录.csv`，`revision / patch` 模式 Diff 驱动）
- 表头：`变更编号,变更类型,区间开始,区间结束,旧基线时间范围,新候选时间点,变更内容与画面证据,原稿未录或变更理由,用户批准,复核结论`
- 编号：`CHG_0001`；`变更类型`：`改写 / 拆分 / 合并 / 新增 / 删除`。未变动旧条由校验器自动核验保真，仅需登记改动、新增或已批准删除的条目。

### 2.5 实测朗读记录（`草稿/实测朗读记录.csv`，可选）
- 表头：`试读编号,口述开始时间,实测方式,实测开始时间,实测完成时间,备注,复核结论`
- 编号：`READ_0001`；仅在真实秒表／配音／TTS 全量实测后填写，用以计算有效空隙与前后保护防撞。

### 2.6 用户接受记录（`草稿/用户接受记录.csv`，由 `promote.py` 自动维护）
- 表头：`接受记录编号,候选工作表SHA256,接受状态,接受来源,接受时间,接受范围,指定正式输出目录,复核结论`

---

## 3. 交付格式（SRT 主交付 + 可选 LRC）

- **SRT**（默认 `<片名>_口述影像.srt`）：主交付格式，UTF-8 BOM，`\r\n` 换行，完整保留并入对白的多行结构，显示时间严格零重叠。
- **LRC**（可选 `<片名>_口述影像.lrc`，`--no-lrc` 可关闭）：UTF-8 BOM，`[mm:ss.xxx]正文`，多行字幕以中文分号 `；` 连接，不写标题／作者／偏移／结束占位行。
