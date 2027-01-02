# 脚本工具与记录表

查阅用，不必通读。常用命令在入口第 3、4 节，这里是各脚本的其余参数、记录表格式和输出的含义。每个脚本都可以加 `--help` 看全部参数。

## 1. 脚本

### 1.1 检查媒体：inspect_media.py

```powershell
python scripts/inspect_media.py "<原片>" [--raw]
```

打印时长、分辨率、帧率、音轨和内嵌字幕。`--raw` 输出完整的 ffprobe JSON。

### 1.2 建工程：init_project.py

```powershell
# 全片新制
python scripts/init_project.py "<原片>" [--workspace-root "<根目录>"] --program-end HH:MM:SS.mmm --genre drama --source-language zh|non-zh|mixed [--dialogue-srt "<全片对白.srt>"] [--foreign-dialogue-srt "<外文译文.srt>"]

# 全片修订（revision）或局部精修（patch），自动分开对白，并把旧稿的口述填进工作表
python scripts/init_project.py "<原片>" [--workspace-root "<根目录>"] --program-end HH:MM:SS.mmm --project-mode patch --baseline-srt "<只读基线.srt>" [--dialogue-srt "<对白.srt>"]
```

- 桌面版加 `--in-place`，工程直接建在 `--workspace-root` 里，见 [工程流程](workflow-and-modes.md)。
- 独立运行省略 `--workspace-root` 时，工程建在 `<原片目录>/<片名或简写>口述影像工程/<集数或原片名>/`，名字太长可用 `--engineering-dir` 指定。这时默认开启原片旁同名 SRT 的同步，用 `--no-sync-to-source-dir` 关闭。原片旁原有的字幕会先复制到“原始字幕”留底。
- 导入对白字幕时会清掉常见的下载站广告，用 `--no-clean-subtitle-ads` 关闭。

### 1.3 空档地图：build_slot_map.py

入口的命令加了 `--start`、`--end` 和 `--brief`，只列本段的对白和空档。跨边界的对白保留真实起止，空档裁到本段。短于 0.8 秒的空档不列，要看时用 `--min-slot-ms` 调小。没有对白轨时，空档仅供定位。

### 1.4 联系表：extract_contact_sheet.py

通看和放大的用法见入口，选帧和分页的看法见 [选帧和看图](visual-analysis.md)。一次命令只截一个区间。

- `--fps` 可用 `adaptive`、固定帧率或 `native`。不写时固定每秒 2 帧，每格宽 360 像素。
- `--columns` 默认 4 列，`--max-frames` 限制每页或单张的格数，默认 64。
- 提示选中画面过多时，缩短区间。

### 1.5 响声和切片：analyze_audio.py

```powershell
# 找对白以外的突然响声
python scripts/analyze_audio.py peaks "<原片>" --dialogue-srt "<校对字幕.srt>" [--start HH:MM:SS.mmm --end HH:MM:SS.mmm] [--threshold-db -14]

# 截一段声音来听，用 .m4a 或 .mp3，每分钟约 240 KB
python scripts/analyze_audio.py clip "<原片>" --start 00:14:34.000 --end 00:15:34.000 -o "<工程>/画面截图/对白段.m4a"

# 截一小段带原声的视频，默认宽 480 像素、每秒 2 帧
python scripts/analyze_audio.py clip "<原片>" --start 00:14:34.000 --end 00:14:46.000 -o "<工程>/画面截图/院中冲突.mp4" [--fps 4] [--max-width 720]
```

每次最多 120 秒。要分辨左右声道时加 `--channels 2`，极短的精查片段可用 `--full-quality`。

### 1.6 SRT 转口述表：srt_to_csv.py

```powershell
python scripts/srt_to_csv.py "<稿子.srt>" -o "<输出.csv>" [--exclude-dialogue-srt "<对白.srt>"] [--dialogue-output "<译文.srt>"] [--overwrite]
```

带类型标记的稿子按标记分开，加 `--dialogue-output` 把译文另存为不带标记的 SRT。没有标记的，靠 `--exclude-dialogue-srt` 逐条比对。原稿时间有重叠时会提醒。

### 1.7 局部反查：review_events.py

```powershell
python scripts/review_events.py --project-dir "<工程>" --start 00:00:42.500 --end 00:00:43.500 --exact
python scripts/review_events.py --project-dir "<工程>" --start 00:00:30.000 --end 00:01:00.000
```

`--exact` 直接截出指定的区间，最多三秒，列出全部原有帧。不加时自动找候选，每次最多 60 秒，只给两个优先区间制图，其余显示 ALSO_CHECK。SHOWN 是展示的帧数和区间的总帧数。什么时候用哪一种，见 [放大以后怎么查](visual-analysis.md)。

### 1.8 体检：lint_script.py

```powershell
python scripts/lint_script.py --project-dir "<工程>" --compact --from HH:MM:SS.mmm [--names 角色甲,角色乙]
python scripts/lint_script.py "<稿子.srt>" --dialogue-srt "<对白.srt>"
```

第二条不用工程，只检查一份稿子。体检只提示，不改稿，各类提示怎样处理见 [导出前复核](quality-control.md)。

- `--compact` 每类只列数量和两例，完整清单存为工程里的“检查报告.md”。再加 `--from`，只看这个时间以后的条目，并全部列出，其中超长、暗空白和紧贴对白举两例，其余只列时间，极短对白只举两例。ROUND_DESCRIPTIONS 是这个时间以后的口述条数。
- 称谓核对用分析笔记的“人物与称谓表”，关键事件核对用“覆盖与关键事件”表第四列的〔圈词〕，在这一行的时间范围内按字面查找。没有工程时用 `--names` 给出角色名。
- NARRATIVE_NAMES 和 KEYWORD_RANGES 是参与核对的称谓数和圈词区间数。零表示没有可核对的内容，不表示通过。
- “关键画面反查”只看覆盖表末列有没有邻近的反查记录，无法证明画面事实。程序也判断不了视线、因果、原声和时机对不对。
- 估时默认按每秒 7 个字，加上标点停顿，用 `--ref-cps` 调整。

### 1.9 导出：validate_and_export.py

桌面版和续写用入口第 4 节的命令。独立运行：

```powershell
python scripts/validate_and_export.py --project-dir "<工程>" --no-lrc --no-sync-to-source-dir
```

- 默认写进工程文件夹，可用 `--output-dir` 和 `--export-basename` 改。省略同步选项时按工程配置。`--export-lrc` 另存歌词格式。
- 提示中文变成问号或乱码时，按给出的时间对照原字幕改回来。
- 以前的 `--export-kind authoritative` 和 promote.py 仍可用，等同直接导出。`--export-kind candidate` 只用于预览。

## 2. 记录表

时间一律写 `HH:MM:SS.mmm`。除了口述表，其余有内容才建。

### 2.1 画面口述表（必填）

- 表头：`开始时间,结束时间,口述文案`，也兼容旧的五列格式。
- 只写画面口述，按开始时间升序，不重复，不和对白的显示时间重叠，不越过节目终点。正文单行，不加分类前缀，句末用自然标点。

### 2.2 修订变更记录（`修订变更记录.csv`，revision 和 patch 用）

- 表头：`变更编号,变更类型,区间开始,区间结束,旧基线时间范围,新候选时间点,变更内容与画面证据,原稿未录或变更理由,用户批准,复核结论`
- 编号从 `CHG_0001` 起连续。类型为 `改写 / 拆分 / 合并 / 新增 / 删除`。复核结论填“通过”，每一格都要填。
- “新候选时间点”填改后口述的开始时间，拆分至少填两个，删除填“不适用”。“旧基线时间范围”逐条写出这一行改动、合并或删除的每条旧口述的开始时间，照基线抄，用顿号隔开，不能只写一个大范围。新增填“不适用”。改动过或不见了的旧口述有一条没写到，就不能导出。
- “用户批准”填“不需要”，删除填“已批准”，什么算批准见 [工程流程](workflow-and-modes.md)。没动的条目不登记，脚本会自己核对。

### 2.3 特殊口述记录（`特殊口述记录.csv`，可复制 `assets/exception-audit-template.csv`）

只有用户或委托方事先明确允许提前、大幅延后、轻压对白或超长时才用，桌面版无人值守不用。时限以内的补述不用登记。

- 表头：`例外编号,口述开始时间,例外类型,真实画面开始,真实画面结束,合法空档开始,偏移毫秒,批准来源,理由与画面证据,复核结论`
- 编号从 `EXC_0001` 起。类型为 `获批提前 / 获批延后补述 / 获批语音轻压对白 / 获批超长画面`。
- 轻压对白的，“合法空档开始”填下一句目标对白的起点，“偏移毫秒”填最多可压住多久，要为正，并短于该对白。字幕显示时间仍不能重叠。旧记录缺边界时重新核对，不代填。

### 2.4 实测朗读记录（`实测朗读记录.csv`，可复制 `assets/reading-audit-template.csv`）

- 表头：`试读编号,口述开始时间,实测方式,实测开始时间,实测完成时间,备注,复核结论`
- 编号从 `READ_0001` 起。真的用秒表、配音或 TTS 全量试读过才填。建工程时加 `--with-reading-audit`。

以前的工程里若有“关键原声记录.csv”，导出时仍会核对，新工程不用建。

## 3. 交付格式

- **SRT**：`<片名>_口述影像.srt`，UTF-8 带 BOM，Windows 换行，对白保留多行，显示时间不重叠。
- **LRC**（可选）：UTF-8 带 BOM，`[mm:ss.xxx]正文`，多行字幕用中文分号连接，不写标题、作者和偏移。
- **类型标记**：稿子里有对白译文时，两种格式都由脚本给每条加上，共 52 个空格和制表符。SRT 在时间码行末尾，LRC 在时间戳之后。

## 4. 导出时打印的内容

- SRT_VERIFIED=1 表示已经写好并回读核对。CUE_ROLES 是口述和译文各多少条，NONE 表示只有口述，没有加标记。
- UNLOGGED_VISUAL_RANGE 是覆盖表没有登记的时间段。覆盖表的一行像这样：`| 00:00:00.000--00:00:10.000 | 抽帧核查 | 字幕推演 | 门口换人 | | 00:00:06.500 | 待听音 |`。它只统计登记的范围，无法证明实际看过。patch 不统计。
- ESTIMATED_WINDOW_OVERRUNS 是预计超出显示时长的条数，ESTIMATED_RISK 分为仅超显示窗、需复核（侵入后面内容不超过 500 毫秒）和高风险（超过 500 毫秒）。体检只算口述，导出还算上要朗读的译文。估算不阻止写入，也不代表可以压住对白。
- MEASURED_READING_OCCUPANCY 只在有实测朗读记录时计算。
- SYNC_STATUS=SKIPPED 表示原片旁的同名副本没有更新，工程里的结果仍可用。
