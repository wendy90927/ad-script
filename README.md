# ad-script — 中文口述影像（无障碍电影）AI Agent Skill

一套面向电影与剧集的**中文口述影像（Audio Description / 无障碍电影解说）**脚本制作、修订、定点精修、自动体检与导出 Agent Skill，适用于 **Antigravity、Claude Code、Codex、Cursor** 等支持 `SKILL.md` 规范的 AI 编程与多模态代理。

> 遵循 ISO/IEC TS 20071-21、ADLAB、Ofcom、DCMP 与 Netflix AD Style Guide 的国际共同基线，并针对**中文纯听体验**制定了写作规则和正反例。

---

## 核心特性

- **先看清，再讲顺，最后拆条**
  - 按场或按完整事件推进：看画面、放大核对容易看错的地方、记笔记、用完整的话连讲一遍，再照着连讲拆成口述条目；
  - 每条都交代清楚在哪里、有谁、为什么、结果怎样，照片上的人、主角的名字和突然的响声都有专门的写法。
- **口述和对白分开写，导出时自动合并**
  - 口述写在三列 CSV（`开始时间,结束时间,口述文案`），对白字幕单独维护；
  - 中文片（`zh`）只输出口述，外语片（`non-zh`）加入中文译文，中外混语片（`mixed`）只加入需要翻译的部分；
  - 导出时检查字幕显示时间，有重叠或越界就报错。
- **按画面变化选帧**
  - 联系表带时间码，静止画面少取，动作密集处多取，看不清的地方可放大或逐帧核对；
  - 空档地图列出没有对白的时间，音量尖峰扫描帮助定位撞击、碎裂等声响。
- **写稿后自动检查**
  - 提示代词不清、缺少主语、估计读不完、可能压到对白等问题，只提示，不改稿。
- **三种工作方式**
  - `new` 全片新制、`revision` 全片修订、`patch` 只改指定区间。修订时核对原稿，未登记的改动会报错；
  - 中断后可以继续，校验通过后直接导出 SRT，可另加 LRC。

---

## 环境依赖

- Python 3.10+（仅使用标准库，无需额外 `pip install`）
- `ffmpeg` 与 `ffprobe`（已加入系统 `PATH`，用于媒体检查、联系表抽帧与原声切片，需支持 drawtext、showinfo 与 tile 滤镜）

---

## 安装方式

### 方式 1：Antigravity（推荐，保留在任意盘符通过全局索引加载）

1. 克隆本仓库到任意目录（例如 `D:\Skills\ad-script`）：
   ```bash
   git clone https://github.com/wendy90927/ad-script.git D:\Skills\ad-script
   ```
2. 在 `~/.gemini/config/skills.json` 中注册（Windows 路径为 `C:\Users\<用户名>\.gemini\config\skills.json`）：
   ```json
   {
     "entries": [
       {
         "path": "D:/Skills",
         "include_only": ["ad-script"]
       }
     ]
   }
   ```
3. 之后打开任意包含原片的目录作为工作区，直接对 Agent 下达制作指令即可。

### 方式 2：直接放入全局或项目技能目录

将本仓库克隆到对应工具的 `skills/` 目录即可：
- **Antigravity 全局**：`~/.gemini/config/skills/create-audio-description/`
- **单项目工作区**：`<项目根目录>/.agents/skills/create-audio-description/`
- **Claude Code / Codex**：放入对应平台的 `skills/` 目录（已内置 `agents/openai.yaml`）。

---

## 快速上手

在支持本 Skill 的 Agent 中直接自然语言调用即可，例如：

```text
制作口述影像：D:\Movies\示例电影\01.mp4，外语片，字幕在 D:\Movies\示例电影\01.srt，一次做完。
```

也可以直接运行内置脚本工具：

```bash
# 1. 检查媒体信息
python scripts/inspect_media.py <原片.mp4>

# 2. 建立工程（外语片示例）
python scripts/init_project.py <原片.mp4> --program-end 00:54:05.280 --genre drama --source-language non-zh --dialogue-srt <原字幕.srt>

# 3. 查看一段时间内的空档，生成联系表
python scripts/build_slot_map.py --project-dir <工程> --start 00:00:00.000 --end 00:02:30.000 --brief
python scripts/extract_contact_sheet.py <原片.mp4> --start 00:00:00.000 --end 00:02:30.000 -o <工程>/画面截图/000000_000230.jpg --fps adaptive

# 4. 写好口述 CSV 后检查并导出 SRT
python scripts/lint_script.py --project-dir <工程> --compact
python scripts/validate_and_export.py --project-dir <工程> --compact --no-lrc
```

---

## 仓库结构

```text
ad-script/
├── SKILL.md                 # 入口：制作步骤和常用命令
├── agents/openai.yaml       # Agent 元数据配置
├── references/              # 写作、信息取舍、时间与原声、字幕、片型、案例、工程流程等规则
├── scripts/                 # 建工程、抽图、空档地图、检查和导出脚本
├── assets/                  # 笔记和记录表模板
└── tests/                   # 自动测试
```

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
