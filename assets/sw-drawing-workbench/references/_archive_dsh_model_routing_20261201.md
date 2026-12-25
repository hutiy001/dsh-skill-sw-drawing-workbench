# ⚠️ 2026-12-01 归档：本文档所述三模型白名单与八工位路由机制**已整体废除**

> **用户拍板（2026-12-01 原文）**：「sw工作台一律只使用我选择的模型，不要四个模型了」。
> SW 工作台一律使用用户在当前会话中选定的模型，不再维护白名单、不做工位自动路由、
> 不做升级切换。**本文档仅作历史溯源留存，不要照着执行**；现行规则见
> `dsh_model_routing.md`（2026-12-01 重写为废除说明）。
> 归档方式：原文件逐字 Copy-Item，未做任何删改。

---

# SW工作台模型调用规则（DSH 专用 · 三模型白名单）

> 目标：以**准确优先、尽量省钱**为原则，把 SolidWorks 装配自动化流程 W0–W7 分配到三个固定模型。  
> **白名单只有三个模型，不得使用列表之外的模型**：
>
> 1. `llama`（本地 `:8080`；2026-11-22 起仅 `Gemma4-MTP`（默认，`llama` 别名指向它）与
>    `Gemma4-26B`，共用 gemma4 MoE 26B-A4B heretic 主模型、131072 ctx、官方 mmproj 视觉走 CPU）
> 2. `glm-5.3-flash`（API，视觉/长文辅助）
> 3. `deepseek-v4.1-flash`（API，主力推理/后备）
>
> **2026-11-15 重大变更**：用户要求「把其它几个llama的本地模型和strata的本地模型全部删除，
> strata的守夜人相关的内容也停止并删除」。`strata` / `qwen3.8-flash-next-abliterated-iq3_xxs`
> / `:11500` / `:11501` / `F:\StrataData` / `F:\StrataApp` / 两个 strata 计划任务
> / Qwen3.8-9B 与 Qwen3.6-35B-A3B 的 GGUF **已全部删除**。
> 本文件里凡提到 strata 的段落都是**历史记录**（保留供溯源），不要再照着去调。
>
> 说明：SolidWorks 装配执行本身由 Python/comtypes 控制，不调用模型；本规则控制"DSH 驱动工作台"的模型编排。

---

## 0. 历史结论（2026-11-02 用户拍板；strata 已于 2026-11-15 删除）

**当年结论：Strata 冷启动慢可接受，不作为排除理由。** 该结论随 strata 一起作废，
保留下表只为说明「本地大模型做 SW 工位」当年实测到什么程度：

| 任务 | Strata IQ3_XXS 表现 | 结论 |
|---|---|---|
| 短合同 JSON | 4–5 秒，格式正确 | 可用 |
| 复杂合同 JSON（多字段） | 8–14 秒，成功输出 | 可用 |
| 取形通道判断 | 27 秒，答 `online_model` 正确 | 可用 |
| 简单失败诊断 | 12 秒，能指到 `shape_source.online_model.url` | 可用 |
| 6204 轴承数值 | `B=12`（应为 14），confidence 0.95 | **不可单独信任** |

**现在的对应关系**：合同草案/取形分流/首次诊断 → `deepseek`；日志压缩/摘要/清单/W7 草稿 → `llama`。

---

## 1. 三个模型的固定定位

| 模型 | 类型 | 端点 / 成本 | 定位 | 默认用途 |
|---|---|---|---|---|
| `llama`（`Gemma4-MTP` 默认 / `Gemma4-26B`） | 本地 | `http://127.0.0.1:8080/v1`，免费 | **预处理/压缩** | 日志摘要、网页资料压缩、零件清单整理、W7 报告草稿（视觉 CPU 解码，仅限读图，不用于缺件/数量判定） |
| `glm-5.3-flash` | API | WorkBuddy 目录，低倍率（0.08） | **视觉/长文辅助** | 图片初筛、PDF/长文理解、视觉证据摘要 |
| `deepseek-v4.1-flash` | API | WorkBuddy 目录，低成本（0.11） | **主力推理/高风险后备** | 合同草案、几何设计、连续失败诊断、DOF/干涉/包络争议、关键数值纠错、最终定稿 |

**禁止**：使用 `strata`（已删除）、`deepseek-v4-pro`、`hy3`、`kimi`、`minimax` 等白名单外模型。

---

## 2. 按 W0–W7 的默认路由

| 工位 | 任务 | 首选 | 次选 | 何时升级到 DeepSeek | 成本控制 |
|---|---|---|---|---|---|
| W0 定名 | 抽取产品名、边界、交付格式 | `llama` | `deepseek`（极简） | 几乎不需要 | 本地免费 |
| W1 取证 | 联网查规格，留 URL/query/spec_source | `glm-5.3-flash`（长文/网页理解） | `deepseek-v4.1-flash`（检索整合） | 来源冲突或规格缺失 | 每零件只查必要字段 |
| W2 合同 | 写 `cad_job.yaml` | `deepseek-v4.1-flash` 起草 | `llama` | 默认就用它（本地起草质量未验证） | 一次成形，别来回改 |
| W3 取形 | Toolbox/local_library/online_model/webshape/forge 分流 | `deepseek-v4.1-flash` | `glm-5.3-flash`（图片初筛） | 通道证据与合同来源冲突 | 先查 T-1/T0/T3 再降级 |
| W4 装配 | 编译 IR/recipe，跑 `build_assembly.py` | `deepseek-v4.1-flash` 编排 | — | 构建连续 2 次失败 | 脚本硬执行，模型只编排 |
| W5 七门禁 | 解释身份/mesh/干涉/配合/能动性/结构/目视 | `deepseek-v4.1-flash` 初诊 | `llama` | 门禁互相矛盾或连续失败 | 门禁脚本先跑，模型只解释 |
| W6 包络 | 整机尺寸、必装项、比例自洽 | `deepseek-v4.1-flash` | `glm-5.3-flash` | 默认就该用它 | 只在 W5 后复核 |
| W7 交付 | STEP 命名、报告、交付摘要 | `llama` 草稿 | `glm-5.3-flash` | 合同指纹不符时 | 本地免费优先 |

---

## 3. 省钱策略：本地打底，API 只做关键判断

### 3.1 默认免费层（本地）

```text
llama（Gemma4-MTP / Gemma4-26B）→ 压缩/摘要/清单/报告草稿
```

这一步覆盖 W0/W7 的绝大部分 token 消耗，且不产生 API 费用。
但**不做几何推理**——本地只有一个 35B-A3B，复杂推理实测没验过，别硬塞。

### 3.2 低成本 API 层

```text
glm-5.3-flash → 图片/PDF/长文理解、视觉证据摘要
```

只在需要"看图"或"读长文"时调用，不参与几何判定。

### 3.3 高风险 API 层

```text
deepseek-v4.1-flash → 连续失败、DOF/干涉/包络争议、数值纠错、合同终审
```

**这是唯一会产生明显费用的路径，必须设触发条件。**

### 3.4 明确不做的事

- 不用 DeepSeek 跑全程 W0–W7（太费钱）。
- 不用本地模型做最终数值裁决（6204 事故型风险）。
- 不用模型替代 `visual_signoff.py` 人工签认。
- 不用白名单外模型。

---

## 4. 升级到 DeepSeek-V4.1-Flash 的触发条件

满足任一即升级：

1. `validate_contract.py` / `validate_recipe.py` 同一工位**连续 2 次**失败；
2. `build_assembly.py` **连续 2 次**失败，且日志不是路径/权限问题；
3. `verify_mate_geometry.py` / `check_dof.py` 失败，涉及自由度、孔轴配合语义冲突；
4. `validate_mesh.py` / `validate_interference.py` 与 SolidWorks 树结果矛盾；
5. W5 多道门禁互相拉扯，需要重新解释装配语义；
6. W6 包络/比例争议，或 W7 合同指纹与交付名不一致；
7. 标准件/轴承/公差等**硬数值**需要交叉核对（本地模型数值不可靠——6204 轴承当年把 `B=14` 答成 12，confidence 还 0.95）；
8. 用户指出"形状不对 / 不是真装配 / 装不下 / 不是这个零件"。

---

## 5. 明确不升级的情况

- 错误是字段缺失、路径、模板选择、命名、简单对账；
- 日志已给出明确退出码和可操作修复；
- 任务已变成写报告、汇总状态、生成清单；
- 只需要压缩已读资料。

这些交回 `llama` 处理。

---

## 6. 本地模型使用约束（2026-11-15 只剩 Hermes 一个）

### llama（= Hermes3.6-35B-A3B，唯一本地模型）

- `Hermes3.6-35B-A3B`，**上下文 98304（96K）**，不是 81920 也不是 132K；
- 别名 `Hermes3.6-35B-A3B,Hermes3.6,llama`——`llama` 现在指向它；
- 冷启动约 **70 秒**（比已删除的 9B 慢一倍），走代理首次请求更慢；
- 自带 MTP 头做投机解码：`--spec-type draft-mtp --spec-draft-n-max 2`，decode ≈ **44 tok/s**；
- 视觉：mmproj F16 **走 CPU 解码**（`--no-mmproj-offload`），只证明"能读图"，不能数件/判缺件；
- `--load-mode none` 必需（CPU 张量覆盖 + mmap 会打架，实测慢 5~7%）；
- **`--moe-cache-mib` 在本机全部变慢**（10 GB 卡），别开；
- 与 API 模型（glm/deepseek）**不互斥**（API 不占显存），该用就用。

> 为什么选 ncmoe 33 而不是更快的 32：32 只快 3%，但 34739 token 长上下文峰值余量只剩
> 625 MiB（33 是 1033 MiB），10 GB 卡上扛不住桌面进程波动。详见 llama 技能 SKILL.md。

> **以下是 2026-11-03 的 strata 记录（该引擎已于 2026-11-15 删除，仅供溯源）**：
> `qwen3.8-flash-next-abliterated-iq3_xxs`，上下文 262144（2026-11-03 实配 131072）；
> 冷启动 35–100 秒；就绪判据 `/v1/models` 的 `status.value == "loaded"`；
> 代理端口常开（11500），不能用端口开放判断模型已加载，要看 11501 内部端口。
> 当年还固化过「长清单分批规则」（每批 5 件、按 X 坐标排序、带前批结论摘要）
> 与 `learned-profile.bin` 自学习机制——**这些都随 strata 一起作废**，
> 若将来重新引入同类 MoE 长上下文本地引擎，可回来读
> `dsh_model_routing.md.bak-20261115-before-strata-removal` 的原文。

---

## 7. 与 SW工作台脚本的关系

脚本负责硬事实，模型只负责编排与解释：

- 合同 schema / 字段闸：`validate_contract.py`
- IR 与配方：`compile_ir.py` / `generate_recipe.py` / `validate_recipe.py`
- 装配：`build_assembly.py`
- 门禁：`validate_assembly_tree.py` / `validate_mesh.py` / `validate_interference.py` / `verify_mate_geometry.py` / `check_dof.py` / `verify_structure.py` / `verify_visual.py`
- 总判：`assemble_report.py`
- 交付：`export_step.py` / `w7_package.py`

**模型说"应该没问题"不算通过，必须脚本落盘证据。**

---

## 8. 单轮提示词模板

### Llama（本地压缩/草稿）

```text
你只做摘要与压缩，不做几何判断、不写合同字段、不判定门禁。
输出：关键事实、来源、不确定点、给主模型的待确认清单。
```

### Llama（W2 合同草案，次选路径）

```text
你是 SW工作台的合同编排模型。按 W0–W7 输出结构化结果，不得编造规格来源。
环境：SolidWorks 2024，工作台根 C:/Users/Administrator/.dsh/skills/sw-drawing-workbench。
任务：<需求>
输出要求：合法 JSON / YAML，字段完整；shape_source 必须带通道证据；不确定处标注 TODO 而不是猜。
```

### GLM（视觉/长文）

```text
请描述图片/文档中与零件形状、接口、尺寸标注有关的事实。
只描述可见内容，不推断缺失信息；不确定处明确说不确定。
```

### DeepSeek（高风险后备）

```text
以下是 SW工作台连续失败/争议日志：<日志>
按"退出码 → 门禁 → 证据文件 → 根因 → 最小修复命令 → 是否需要重设计"输出。
缺证据就说缺证据，不要假设成功。
```

---

## 9. 调度器：把规则变成可执行代码

`sw_model_router.py`（技能根目录）实现本文件全部规则：

```bash
PY=C:/Users/Administrator/AppData/Local/Programs/Python/Python312/python.exe
T=C:/Users/Administrator/.dsh/skills/sw-drawing-workbench

$PY $T/sw_model_router.py status                     # 三模型可用性（本地探活 loaded/reachable）
$PY $T/sw_model_router.py pick --task W2             # 按工位选主模型
$PY $T/sw_model_router.py pick --task W5 --escalating # 选升级目标
$PY $T/sw_model_router.py ask --model llama --prompt "..."   # 本地真调用
$PY $T/sw_model_router.py ask --task W2 --prompt-file job.txt
$PY $T/sw_model_router.py escalate --task W5 --reason "门禁连续两次矛盾"
$PY $T/sw_model_router.py use --model llama          # 显式加载（唯一本地模型）
```

三种模型的调用方式（**这是本机实情，不是设想**）：

| 模型 | kind | 调用方式 |
|---|---|---|
| `llama` | `local` | 调度器直接 POST `http://127.0.0.1:8080/v1/chat/completions` |
| `glm` | `session` | `workflow` 的 `agent(prompt, {provider:'workbuddy', model:'glm-5.3-flash'})` |
| `deepseek` | `session` | `workflow` 的 `agent(prompt, {provider:'workbuddy', model:'deepseek-v4.1-flash'})` |

本地模型由调度器真实调用；两个 API 模型由 agent 直接以 model 覆盖方式调用，
**不要叫用户去手动切会话模型**，也不伪造 API 调用结果。

> 2026-11-15 前的旧做法是返回 `needs_session_switch: true` 让用户切模型。
> 现在 `workflow` 的 agent 支持直接指定 provider/model，已改为 agent 自己调，
> 用户不再需要参与。`handoff` 子命令仍保留作兼容，只生成调用指令、日志记 `ok=false`。

---

## 10. 默认结论

```text
DeepSeek 主力合同/取形/几何推理 → Llama 预处理压缩与草稿 → GLM 视觉长文 → DeepSeek 高风险复核
```

省钱靠"本地打底 + API 只做关键判断"，准确靠"脚本硬门禁 + DeepSeek 处理争议"。
