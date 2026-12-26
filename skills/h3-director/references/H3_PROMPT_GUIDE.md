# MiniMax-H3 与 H3-Image 提示词教学示范

> **定位**：给无审核 LLM（Claude / Codex / Grok / 本地 27B / DeepSeek）与高阶创作者看的**提示词写法示范**，不是硬护栏。  
> **核心原则**：代码只守协议、尺寸、预算与引用就绪；**光影、构图、肤质、镜头调度与自然语言节奏交给作者和模型自己决定**。若需要原样直达 H3 网关，直接加 `--raw-prompt --prompt-file <UTF-8文件>`。

---

## 一、快速决策：默认编译器 vs `--raw-prompt`

| 场景 | 推荐通道 | 原因 |
| --- | --- | --- |
| 常规多镜短剧、无字定妆、团队快速出片 | 默认编译（可选 `--style none`） | 自动拼装 `r2v` / `i2v` / `t2v` 协议头、`subject_definitions` 与资产绑定校验 |
| **海报/带文字生图** | `--raw-prompt --prompt-file` | 跳过默认追加的 `no_text_clause` 与固定风格句 |
| **去油腻真皮肤微距 / 定制光影影调** | `--raw-prompt --prompt-file` | 保留 `subsurface scattering`、换行及精确光色控制 |
| **原生中文 7 层 / 自定义 6 段 H3-IR / 单图干净自然 English `r2v`** | `--raw-prompt --prompt-file` | 零包壳、零注入 `Start state:` 或 `Continue smoothly...` |
| **A/B 提示词科研对照** | `--raw-prompt --prompt-file` + `--tier turbo8` | `dry-run` 直接回显 `final_prompt` 与 `sha256`，单条 768P 5s 仅约 `$0.193` |

> 注：`--raw-prompt` 仅清理 `\x00` / 不可见控制符、统一 `\r\n`→`\n` 并去除首尾空白/末尾换行；仍严格保留 7,000 字符视频硬上限、图像 4,096 token 提示、参考图就绪校验、`INV-23` 互斥与预算/幂等护栏。

---

## 二、`MiniMax-H3-Image` 最优实践与正反示范

### 1. 院线定妆光影积木（实测胜出配方 · 按场景选用）

实测对照（`I0` 默认室内平光 vs `I1` 冷灰雾化 + 侧后暖橙逆光）：平均饱和度从 `0.335` 降至 `0.181`，骨相与轮廓层次显著提升。**仅用于定妆、海报、情绪镜**，日常居家/日光戏不要强套雾背景：

```text
Candid cinema lead casting portrait of an East Asian adult woman in her late 20s,
wearing a dark charcoal silk slip dress.
Soft low-saturation cool-gray misty background, gentle natural frontal fill preserving true skin tone,
warm amber-orange rim light tracing strictly along the hair strands, jaw edge, and shoulders from behind-side.
Low-contrast 35mm Kodak film texture, natural fine film grain, shallow depth of field, sharp focus on eyes.
```

### 2. 去油腻真实肤质（跨模型避坑：正例 vs 反例）

- **推荐克制版（`H3-Image` 实测干净自然）**：保留冷白/自然薄透、细腻毛孔、微细绒毛、极少量痣与柔和次表面透光。
  ```text
  Macro close-up of natural adult skin under soft directional side light,
  fine visible pores, delicate peach fuzz, a few tiny faint moles, subtle realistic subsurface scattering,
  dry matte-luminous texture with crisp soft highlights, zero oily plastic sheen.
  ```
- **高危反例（勿从 Qwen-Image 照搬到 `H3-Image`）**：`红疹 / rash`、`明显血色不均 / mottled uneven redness`、`蓝绿色毛细血管 / branching blue-green capillaries` —— 在 `H3-Image` 上会被过度放大为明显红斑和粗大蓝色静脉网。

### 3. 海报与画内文字（避坑规则）

- **必须走 `--raw-prompt`**，否则默认编译器会追加 `The image contains no text, letters, or numbers.`。
- **不要混写中文括号副标题或否定句**：例如 `ROMAN HOLIDAY（罗马假日）` + `禁止生成中文` 会导致模型概念泄漏，直接输出中文和伪中文乱码。
- **推荐做法**：纯英文排版只用全英文提示词并精确写清唯一标题内容与位置；需要 100% 零错字发行级海报时，先出无字底图，再由本地工具/设计师后期叠字。

---

## 三、`MiniMax-H3` 视频三路线最优实践

| 路线 | 适用场景 | 核心禁忌 |
| --- | --- | --- |
| **`I2VA`（单首帧 `i2v`）** | 固定机位微表情、精密对话、严格衔接上一镜尾帧 | **禁大运镜**（明显推拉/环绕实测 12/12 重影撕裂）；**禁把无人空镜作首帧却写人已在画内** |
| **`FL2VA`（首尾双帧 `i2v`） / `L2VA`（仅尾帧 `i2v`）** | 起止构图已锁定且空间变化可控的过渡镜，或从已知尾帧反推开场 | 不要在首尾图之间强塞与起止态冲突的动作或跨房间跳场 |
| **`Ref2VA`（`1..9` 图 `r2v`）** | **推拉 / 环绕 / 越肩 / 人物大幅换位 / 单图自由动作**（实测明显运镜 0/12 严重破损） | `r2v` **默认不强锁参考图背景**——想保留参考图雾背景或室内布局，必须在正文显式写出；首帧构图可能略微重排 |

### 范例 A：单图 `r2v` 干净自然透传（实测 `Turbo8 768P 5s` 一次干净通过）

```text
The adult woman in <Picture 1> is the only subject. Keep her face, facial features, long black wavy hair, skin tone and body shape consistent with the reference picture.

She stands in a quiet interior room beside a window, with a simple wooden armchair behind her. Over 5 seconds she moves naturally from standing to sitting: she turns slightly toward the chair, lowers herself down with smooth weight shift, rests her hands on the armrests, and sits relaxed looking calmly toward the camera.

Static camera, full body visible from head to feet the whole time. Realistic motion, stable anatomy.
Audio: quiet room tone, soft natural movement sounds. No music. No on-screen text, no subtitles, no watermark.
```

> **经验**：只写清「谁是唯一主体 + 服装当前层/是否穿着 + 环境背景 + 按秒主动作 + 机位 + 音画」。不要堆砌与参考图冲突的静态脸部形容词或相互矛盾的焦段/运镜词。

### 范例 B：标准 `Ref2VA` 6 段 H3-IR（多图绑定 / 复杂对白）

```text
subject_definitions:
<Subject 1> Lin from <Picture 1>, wearing a grey coat, standing screen-left.
<Subject 2> Zhou from <Picture 2>, wearing a blue shirt, standing screen-right.

summary:
Live-action drama in a quiet corridor. Lin stops Zhou from leaving with one line of Mandarin dialogue.

retention_analysis:
Keep both faces, exact outfits, and screen sides consistent. Only two people in frame. No on-screen text.

detailed_description:
[Shot 1] Locked eye-level medium two-shot, both faces readable. 0-2s: <Subject 1> takes one step forward and stops, weight settling before the coat hem. 2-4s: <Subject 1> looks at <Subject 2> and softly says <d>[Mandarin] 你先别走。</d> 4-5s: <Subject 2> nods once, remaining silent.

overall_soundscape:
Quiet indoor room tone, one soft footstep, subtle fabric rustle, clear dialogue.

non_diegetic_music:
No background music.
```

> **多镜连贯接续技巧**：用 `studio continue-frame PROJECT --shot 2 --as-ref --replace-refs --source-run <RUN_ID>` 提取前镜尾帧作 `r2v` 参考图，**不会把模式强切成 `i2v`**，同时规避首尾硬锁导致的大动作撕裂。

### 范例 C：实体与衣物分层守恒（防脱衣/道具穿帮）

无需穷举词表，只需保持**同名同层**：
- 连衣裙始终叫 `dress`（拉拉链、从肩头褪到腰际），**不要**半路改叫 `top` / `shirt`；
- 多层穿脱（例如穿着白衬衫脱胸罩）必须明确写出**哪件外层仍在身上、哪件内层被解开移出**；
- 克制或悬停动作（例如“举起酒瓶停在半空没砸”）直接写出静止悬停态，不要附加流血/碎玻璃示例。

---

## 四、模型档位与硬边界速查

- **视频档位选择**：
  - `--tier draft`：`MiniMax-H3-Turbo4` `480P`（快速试走位/对白；**高露肤大动作易灰黑涂抹**，勿用它评判最终肤质）；
  - `--tier turbo8`：`MiniMax-H3-Turbo8` `768P`（**性价比主力档**，单图 5s 约 `$0.193`，皮肤与动作干净，且不受 draft 门禁阻断）；
  - `--tier final`：`MiniMax-H3` `768P`（全精度关键镜精修，单图 5s 约 `$0.386`）；
  - `--tier 2k`：`MiniMax-H3` `2K`；
  - 也可用 `--model <M> --resolution <R>` 显式覆盖。
- **硬边界**：
  - 视频提示词硬上限：**7,000 字符**（`>6,200` 触发软提示）；时长 **`4..15`** 秒整数；
  - 视频模型×分辨率硬矩阵：`MiniMax-H3` 支持 `768P`/`2K`（禁 `480P`）；`Turbo4`/`Turbo8` 支持 `480P`/`768P`（禁 `2K`）；
  - `H3-Image` 有效文本编码窗口：**4,096 token**（`>3,600` token 强提示截断风险）；edits 支持 **`1..16` 张**参考图（`>8` 张同步耗时较长，`48 MiB` JSON 上限）、**`n=1..10`**、`output_format` ∈ `{png, jpeg, webp}`；
  - 参考图数量：`r2v` 支持 **`1..9` 张**（音频参考须至少伴随 1 张图片或视频参考）；`i2v` 支持 `I2VA`（首帧）、`FL2VA`（首尾双帧）及 **`L2VA`（仅尾帧）**（均强制 `ratio=adaptive`，与声线参考、动作参考视频互斥 `INV-23`）；
  - Tier 0 `--raw-prompt` 协议检查：保留正文零改写，同时输出非阻断告警（`<Picture N>`/`<Video N>`/`<Audio N>` 越界、无视觉参考却出现 `<Subject N>`、FL2VA 首行时间戳超出镜头时长）。
  - 协议标签：`<Subject N>` / `<Picture N>` / `<Video N>` / `<Audio N>` / `<d>[Lang] 原文</d>`，编号按预检后的实际输入顺序核对。
- **预算与幂等**：`--raw-prompt` 同样先跑 `--dry-run` 核对 `final_prompt`、`final_prompt_sha256` 与 `estimated_cost_usd`；遇到超时或 `unknown_submit` 严禁盲目重提，先查 `status` 与 `billing --since $T0`。

---

## 外部公开案例索引（按需参考）

- **15 秒时间轴与社区写法（MIT）**：[`ZeroLu/awesome-minimax-h3`](https://github.com/ZeroLu/awesome-minimax-h3) — 可用于借鉴单条 15 秒时间轴节拍（如 `0–3s / 3–7s / 7–12s / 12–15s`）的写法结构。
  - **授权边界**：仓库文本为 MIT，但链接的 X 原帖视频素材需另看原帖授权，勿直接复用第三方成片素材。
  - **制作单场景边界**：当用户输入的是多镜头产品制作单时，不要为了套用 15 秒模板而静默合并镜头；先按 [SCENARIO_BRIEF_TO_VIDEO.md](SCENARIO_BRIEF_TO_VIDEO.md) 拆解交付项、定妆要求与后期缺口。
