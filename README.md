# ad-script — 中文口述影像（无障碍电影）AI Agent Skill

一套面向电影与剧集的**中文口述影像（Audio Description / 无障碍电影解说）**脚本制作、修订、定点精修、自动体检与导出 Agent Skill，适用于 **Antigravity、Claude Code、Codex、Cursor** 等支持 `SKILL.md` 规范的 AI 编程与多模态代理。

> 遵循 ISO/IEC TS 20071-21、ADLAB、Ofcom、DCMP 与 Netflix AD Style Guide 的国际共同基线，并针对**中文纯听体验**（同音代词消歧、去电报腔、防读屏重读）做了系统工程化设计。

---

## 核心特性

- **双轨分离写作，导出自动混轨**
  - **核准对白轨**（`草稿/基线/核准对白字幕.srt`）与**纯画面口述轨**（极简 3 列 CSV：`开始时间,结束时间,口述文案`）彻底解耦；
  - 支持三档语言模式：中文片（`zh`）不导对白、外语片（`non-zh`）混入全量中文字幕、**中外混语片（`mixed`）中文仅避让不导字幕而仅选择性混入 `外文对白字幕.srt`**，全程强制校验 **SRT 显示时间零重叠**（彻底杜绝读屏工具重读两遍）；
  - 导入外挂字幕时自动清理常见下载站推广广告行，原字幕全程只读留底。
- **原片目录收拢管理 + 自动安全备份**
  - 默认收拢建在 `<原片目录>/<片名或简写>口述影像工程/<集数或片名>/`，不弄乱原片根目录；
  - 候选稿与正式版均可自动同步为原片旁同名 `<原片名>.srt`（双击原片直接听审），每次更新前旧版自动收进 `草稿/历史备份/`。
- **三级省流看听取证 + 长片串行子代理接力**
  - **L0（0 流量）**：本地生成全片无对白空档地图 + 原声尖峰雷达，跳过对白占满区；
  - **L1（主力省流）**：低体积 JPG 带时间码联系表 + 32k 单声道纯音频切片听审原声；
  - **L2（按需精查）**：仅对高速动作、暗景或声画疑难处切 10–30 秒瘦身小视频；
  - 超过 20 分钟的长片自动采用**主代理轻调度 + 12–15 分钟串行子代理接力**，单会话一次跑完全片且避免多模态上下文滚雪球。
- **中文纯听自动体检（12 类只读审查与无损瘦身清单）**
  - 自动定位高风险心理词、转场套语、中文 `他/她/它` 同句多代词／连用／对白后首条代词、**超长句／多分句瘦身候选**、**常见注水套话**、极短窗口、疑似暗空白、防读屏重读间距（`<150ms`）、**疑似读不完／撞下一条口述或轻压对白（计入标点停顿）**、极短对白字幕、高密度 Top-N 与角色点名索引。
- **三大工作模式与一键晋升**
  - 支持 `new`（全片新制）、`revision`（全片修订，Diff 自动保真）、`patch`（局部定点精修，严禁改动声明区间外旧条）；
  - 获用户确认后用 `promote.py` 一键计算 SHA-256、记录接受台账、自动备份旧版并安全写入 `交付/`。

---

## 环境依赖

- Python 3.10+（仅使用标准库，无需额外 `pip install`）
- `ffmpeg` 与 `ffprobe`（已加入系统 `PATH`，用于媒体检查、联系表抽帧与原声切片）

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

# 2. 初始化双轨项目（外语片示例）
python scripts/init_project.py <原片.mp4> --program-end 00:54:05.280 --genre drama --source-language non-zh --dialogue-srt <原字幕.srt>

# 3. 生成全片无对白空档地图与原声尖峰雷达
python scripts/build_slot_map.py --project-dir <项目目录> -o <项目目录>/草稿/临时证据/空档地图.md
python scripts/analyze_audio.py peaks <原片.mp4> --dialogue-srt <项目目录>/草稿/基线/核准对白字幕.srt

# 4. 自动体检与混轨导出候选 SRT / LRC
python scripts/lint_script.py --project-dir <项目目录> --names 角色甲,角色乙
python scripts/validate_and_export.py --project-dir <项目目录>

# 5. 听审确认后一键安全晋升正式版
python scripts/promote.py --project-dir <项目目录> --source "用户听审确认通过"
```

---

## 仓库结构

```text
ad-script/
├── SKILL.md                          # 核心入口指令与不可妥协红线
├── agents/openai.yaml                # Agent 元数据配置
├── references/
│   ├── writing-rules.md              # 口述影像分析与写作核心规范
│   ├── examples.md                   # 13 类黄金正反例速查卡
│   ├── workflow-and-modes.md         # 双轨架构、三大模式与片型适配
│   ├── tools-and-schema.md           # 9 个工具脚本与精简台账表头
│   └── international-baselines.md    # 国际标准交集参考
├── scripts/                          # 9 个零依赖 Python CLI 工具
│   ├── inspect_media.py
│   ├── init_project.py
│   ├── build_slot_map.py
│   ├── extract_contact_sheet.py
│   ├── analyze_audio.py
│   ├── srt_to_csv.py
│   ├── lint_script.py
│   ├── validate_and_export.py
│   ├── promote.py
│   └── _common.py
├── assets/                           # 精简工作表与笔记模板
└── tests/test_skill.py               # 端到端自动化单元测试
```

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
