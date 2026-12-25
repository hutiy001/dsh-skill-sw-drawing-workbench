# sw绘图工作台（阶梯 1）— 只读看板与证据总线契约

> **工作台名称：sw绘图工作台**（技能目录 `sw2024-assembly-automation`）。
> 本文件讲**看板与判官协议**；**流程**见 [`workflow.md`](workflow.md)（八个工位）。

> 一句话：**它不产生任何新判定**，只把既有门禁自己落盘的东西收拢成一条可读的链，
> 顺手做两件既有脚本不做的事——把「绿灯但证据不成立」单独标出来，
> 把「全绿」本身当成需要解释的信号。

## 为什么需要它

技能的历史缺陷清点下来，几何算错只有 3 条，其余二十余条是**接线、承诺、判据登记、
文档漂移**。这些病有一个共同形状：**每处单看都「有代码在处理」**，但处理的和对外的
承诺不是一回事（盲区册 B-SW5）。

工作台治的就是这一族：把散落的证据链、缺失的线束、失效的绿灯一次性摊开。

## 三个交付物

| 文件 | 是什么 | 谁维护 |
|---|---|---|
| `contracts/subsystem_contract.yaml` | 证据总线契约：8 个子系统的边界、20 个构件的生产者/消费者、七盏灯的定义、5 条可疑签名 | 人 |
| `contracts/checkpoints.yaml` | 回滚断点表：7 个正向断点 + 8 条回滚规则（退到哪、作废哪些证据、最小重跑集、是否占用 SW） | 人 |
| `scripts/workbench_scan.py` | 只读扫描器：契约自检、单/多目录扫描、看板渲染、合成夹具自检 | 代码 |

产物落在 `workbench/index.html`（可离线打开）与 `workbench/workbench.json`（机读）。

## 六种灯态

| 灯态 | 含义 | 阻断 |
|---|---|---|
| 绿 | 门禁报告存在且状态在 pass 列表内 | 否 |
| 弃权 | 门禁合法弃权（`NO_CYL_TARGETS` / `DOF_NO_PARAM` / `STRUCTURE_WAIVED`） | 否 |
| 缺证 | 合同要求但证据未落盘 | **是** |
| 红 | 报告存在且状态不在 pass / waiver 内 | **是** |
| 绿而不成立 | 报告说通过，但支撑它的证据不在 | **是** |
| 未声明 | 合同没声明这道门禁（不是没跑） | 否 |

「绿而不成立」是本工作台新增的第五种灯态，也是唯一一处**比总判更严**的口径：

- 干涉判绿但 `interference_probe.json` 缺失 → 无法区分真没干涉与检测器空转；
- mesh 判绿但 `assembly.stl` 缺失 → 结论没有实物支撑；
- 目视判绿但 `preview.png` 缺失 → 屏幕上没有那张图，等于没人看过。

## 五条可疑签名

声明在接口表 `suspicions`，实现在 `SUSPICION_RULES`，**两边 id 必须一一对应**
（缺一边漂移检查即 101，与 `check_thresholds.py` 的 REGISTRY 同规矩）。

| id | 含义 |
|---|---|
| `all_green_without_visual` | 其余灯全绿/未声明，唯目视未跑 —— 6204 事故的签名 |
| `geometry_unverified` | 配合构型与能动性都没在约束几何（弃权也算） |
| `structure_waived` | 结构取证被豁免：「是不是那个东西」无人验证 |
| `detector_may_be_dead` | 干涉灯绿/绿而不成立，且没有探针证据 |
| `checkpoint_stale` | 断点记 `last_status=PASSED`，当前实测有灯不通过 |

## 命令

```bash
# 契约漂移检查（改名、改路径、改门禁后必跑）
python scripts/workbench_scan.py --check-contract

# 合成夹具自检（不碰真实数据、不碰 SW；正反两头都有用例）
python scripts/workbench_scan.py --selftest

# 出看板（一个或多个运行目录；默认扫 assets/sample_job）
python scripts/workbench_scan.py <run_dir> [<run_dir> …] [--out <目录>]

# 生成看板视觉回归夹具（4 份合成运行目录，非真实装配体）
python scripts/workbench_scan.py --emit-fixtures assets/workbench_fixtures
```

退出码：`0` 正常 / `100` 无可扫目录 / `101` 契约漂移 / `102` 自检未通过。

## 三道契约守护（都在 `--check-contract` 里）

1. **文件名**：构件声明的 `logio_const` 必须存在且与 `file` 相等 —— 文件名真源
   永远只有 `scripts/logio.py` 一处。
2. **路径**：门禁的 `requires.path` 必须是 `validate_contract.SCHEMA` 里真实存在的
   点分路径。写错的后果不是报错，而是**门禁静默变成「未声明」** —— 这是本工作台
   自己最可能制造的事故，所以做成启动即校验。
3. **声明与实现对称**：可疑签名、回滚规则引用的门禁与构件、子系统声明的脚本，
   全部要真实存在。

三条都有负向用例锁定（`--selftest` 里伪造常量 / 写错路径 / 少登记一条，都必须报红）。
只会放行的对账脚本和不会红的对账脚本一样是废的。

## 刻意不做的事

- **不判定**：灯色全部来自既有门禁落盘的 status，扫描器不重新解释几何。
- **不写断点**：`checkpoint.json` 仍由 `assemble_report.py` 独占写权。
- **不 import 生产者的判定逻辑**：唯一复用的是 `assemble_report.unwrap_result`
  （解包口径，不是判定口径），且 import 失败时退回本地同构实现。
- **不改任何既有脚本行为**：阶梯 1 是纯加法。看板能看见问题之前，不动闸门。

## 与既有闸门的关系

- `assemble_report.py` 仍是唯一总判，结论只看它；
- 工作台若给出「绿而不成立」而总判 PASSED，**以工作台为准去补证据**，
  而不是改工作台去迁就总判 —— 那盏灯存在的意义就是指出总判缺了哪块砖。

## 已知边界

- **包络闸（W6 / `check_envelope.py`，v1.8.2）尚未接入看板契约**：它不在七盏灯里，
  也不在 `contracts/subsystem_contract.yaml` 的构件表中。理由：加一盏灯要同步改灯定义、
  接口表与全部"七道门禁"的表述，属独立改动，本轮不做半拉子接线。
  当前以独立命令运行，结论落在 `review/envelope.json`，不进看板、不进总判。
  这是**刻意登记的断链**，不是遗漏。
- 工作台看不懂几何，`UNSOUND` 只覆盖"证据缺失"这一种不成立，覆盖不了"证据本身错"；
- 目视那盏灯的最终判官仍是**人眼**，看板只负责把 `preview.png` 和体检项摆到台面上；
- 回滚规则不会自动执行，它是给人（或下一轮 Agent）看的路线图。

---

# 阶梯 2：统一判官协议

阶梯 1 只做到"把灯摆出来"。灯为什么亮、亮了还能不能复现，阶梯 1 回答不了。
阶梯 2 补的就是这一层。

## `scripts/judge_proto.py`

把七道判官统一成 `judge(总线) -> verdict.json`。**判官脚本一行没改**，
调用方式改由接口表声明（`invoke.script` / `invoke.args`），协议层负责
解析路径 → 调起判官 → 归一化结论 → 记证据指纹。

```bash
python scripts/judge_proto.py <run_dir>              # 算 + 落 review/verdicts/
python scripts/judge_proto.py <run_dir> --replay     # 与存档 verdict 对账
python scripts/judge_proto.py <run_dir> --execute interference
python scripts/judge_proto.py --check                # 契约与实现是否漂移
python scripts/judge_proto.py --selftest             # 23 条正反例
```

### 归一化的六种状态

| 状态 | 含义 | 是否阻断 |
|---|---|---|
| `PASS` | 状态字在判绿集合内 | 否 |
| `WAIVED` | 合法弃权（合同写明的 `NO_CYL_TARGETS` 等） | 否 |
| `NOT_REQUIRED` | 合同根本没声明这道闸该生效 | 否 |
| `FAIL` | 状态字既不在判绿也不在弃权集合 | 是 |
| `MISSING` | 证据没落盘 | 是 |
| `ERROR` | 证据损坏 / `status_path` 指不到字段 | 是 |

**fail-closed 的具体含义**：证据读不动、状态字缺失、路径写错，一律 `ERROR`，
绝不"读不出来就当通过"。这一条专门防 `status_path` 写错导致门禁静默变成
「不需要」——那是本技能历史上真实发生过的缺陷形态。

## 判官「缺证据 / 缺依赖」也落盘诚实状态（v1.7.2 已落地）

阶梯 2 的 `execute_and_judge` 用「运行前后证据哈希快照 + 非零退出」把旧证据判死，
但**判官本体在缺证据分支仍可能不写文件**——上一轮的 `review/<name>.json` 原地保留，
下游读到的是历史结论（文件在、状态字合法、sha256 对得上，看不出旧）。这就是盲区
B-SW7 的残留风险。v1.7.2 把收口下推到判官层：

- 生产者层新增 `logio.write_judge_absent(report_path, status, code, detail, kind, missing)`：
  缺证据分支主动落盘一份带标记的状态——`kind="evidence"` 写 `evidence_missing:true`、
  `kind="tooling"` 写 `tooling_missing:true`，并带上 `judged_at` 时间戳 + `sha256`，
  **证明这条结论来自本次运行，而非上一轮残留**，并覆盖重写上一轮留下的旧 PASSED/FAILED。
- `validate_interference / validate_mesh / validate_assembly_tree` 的缺证据分支、
  `verify_mate_geometry / verify_structure / check_dof` 的缺依赖（pywin32 / SW / trimesh 缺失）分支，
  全部改走该辅助函数，旧文件被本次诚实状态覆盖。
- `normalize` 在 `_load` 成功后插入识别块：`evidence_missing` → 判 `MISSING`
  （append `judge_inputs_present` 检查）、`tooling_missing` → 判 `ERROR`
  （append `judge_tooling_ok` 检查）。下游因此读到的是「缺证 / 工具不可用」的诚实结论，
  而不是上一轮假绿。

退出码语义不变（如干涉 17 / mesh 30·34·35 / 结构 26 / dof 等），只是**从「静默不落盘」变成「落一份诚实的 MISSING/ERROR」**。
哈希快照兜底保留：`execute_and_judge` 仍能在判官层漏写时把旧证据判死。

### `--replay` 能回答什么，不能回答什么

- **能**：同一份证据字节，重算结论是否与存档一致（`bus_fingerprint` + `sha256`）。
  证据被人改过一个字节 → 报 `stale`；结论跟着变了 → 报 `changed` 并退出 106。
- **不能**：重跑几何判定。七道闸里只有干涉 / 网格 / 装配树三道能在离线重跑
  **判定逻辑**（读日志、读 STL），其余四道要打开 SolidWorks。
  接口表里的 `rerun: offline|sw` 是**声明性的**，协议层不对它做断言 ——
  没能力验证的声明，就明确标成声明，不伪装成已验证。

### 「自证」被显式登记，而不是假装不存在

`--check` 会检查每道闸的 `invoke.script` 与它证据的生产者是否同一个脚本。
实际结果是：**七道闸全部命中**。这不是新缺陷，是架构事实——

| 闸 | 谁造证据 | 谁判定 | 登记情况 |
|---|---|---|---|
| 身份 / 网格 / 干涉 / 构型 / 能动 / 结构 | 判官自己（要打开 SW 才能量） | 同一个脚本 | `self_measured: true` + `evidence_replay` |
| 目视 | `render_preview.py` | 也是它自己 | `script: null` + 理由（见下） |

对"判官自己量、自己判"的处理不是禁止（禁止了就没法工作），而是要求它
**能被人复算**：接口表必须声明 `evidence_replay`（证据里哪些原始读数
能让别人重算判决）。缺这一项就报红 —— 因为"量了、判了、但判决只能由作者
相信"正是 6204 四绿全过的形状。

归一化时还会检查这些字段是否真的在证据里，不在就记一条 `⚠ 判决无法由证据复算`。

## 目视闸：从「有图」改成「有人看过」（v1.7.0 已落地）

### 原来错在哪

`visual.json` 里的 `PREVIEW_OK` 由 `render_preview.py` 自己写，而这道闸对外
叫「目视验收」。**它证明的是"图渲染成功且不是白图"，不是"有人看过这张图"。**
6204 事故（两个同心光环四绿全过）恰恰就是"没人看"造成的——用户一秒看出不对，
流水线一路绿灯。生产者兼任判官，登记在案。

### 现在的链路

拆成两个文件、两个动作、两道角色：

| 文件 | 谁写 | 证明什么 |
|---|---|---|
| `preview.png` | `render_preview.py` | 有一张能看的图 |
| `visual.json` | `render_preview.py` | 图不是白图/空壳（机器证据） |
| `visual_review.json` | **人**（`visual_signoff.py`） | 谁、何时、看了哪张图、看到了什么、结论 |
| `visual_verdict.json` | `verify_visual.py` | 这份签认**现在**是否仍然成立 |

判官 `verify_visual.py` **不 import 签认工具**（校验逻辑独立重写一遍），
也不进 SolidWorks。它是本技能里唯一一道**证据不是自己采的**闸——
`judge_proto --check` 会把它单列为「独立复核」而不是「自证闸」。

### 关键机制：sha256 是签认唯一的锚

签认记录里钉住的是**图片的 sha256**。图一旦重渲染，签认立刻失效（`VISUAL_STALE`）。
这解决的是最容易造假的一种情况：**签过一张图，然后图被换掉，绿灯还挂着。**
「签过的那张图」与「现在的图」之间，只有哈希这一条联系。

### 命令

```bash
# 1) 谁还没签
python scripts/visual_signoff.py --queue <run> [<run> ...]

# 2) 看了之后落签认（必须写清看到了什么）
python scripts/visual_signoff.py --sign <run> \
    --reviewer "human:张三" --verdict pass \
    --finding "左右轴承座同轴，无明显偏心" --finding "无悬空件"

# 3) 独立复核（判官，可随时重跑）
python scripts/verify_visual.py <run>
```

判官有 6 种结论，只有第一种过：

| 结论 | 含义 |
|---|---|
| `VISUAL_OK` | 签认有效、图没变、结论 pass |
| `VISUAL_UNSIGNED` | 图在，但没人签 —— **6204 形态** |
| `VISUAL_STALE` | 图已重渲染，签的是旧图 |
| `VISUAL_REJECTED` | 签认结论就是 fail |
| `VISUAL_MALFORMED` | 空签 / 裸词签认人 / 缺 sha256 / 字段残缺 |
| `VISUAL_NO_IMAGE` | 连图都没有 |

### 它挡得住什么，挡不住什么

挡得住：**没人看**（未签认即阻断）、**看的是旧图**（哈希变更即失效）、
**空口签认**（findings 少于 4 个有效字符即判死）、**"自动通过"**
（`auto`/`self`/裸 `agent` 不算签认人）、**悄悄改签**
（重复签认要 `--force`，旧签进 `supersedes`）。

挡不住：**看了却说没问题**。判官只能证明"有人以某个身份、在某个时刻、
对某张具体的图写下了一条具体的结论"。它无法判断那条结论是否诚实——
这是目视验收的本质边界，不该假装能补。

### 一个刻意的取舍

`--queue` 发现未签认时**退出码仍是 0**。队列是给人看的待办清单，
"有活没干"和"闸没通过"是两件事：前者是工作状态，后者是判定结果。
把待办当失败，会让人学会忽略退出码。


## `scripts/interference_control.py`：干涉检测器的阳性对照

七道闸里，干涉最容易被"空转通过"：探针跑完 `count=0`，门禁判绿。
但这个 0 有两种含义，证据上长得一模一样——

1. 装配真没干涉；
2. 检测器根本没在检测（管理器为 None、轻化未解析、COM 方法空转）。

用**同一个** `probe_interference.detect()`（不另写一套，否则证明不了探针自身）
造两个已知答案的工况：

| 工况 | 摆法 | 应有结果 |
|---|---|---|
| 重叠 | 两个实例同位置 | **必须 > 0** |
| 分离 | 第二个平移 1000mm | **必须 == 0** |

结论只有四种，且**三种是坏消息**：

- `ALIVE` —— 两工况都对，此时的 `count=0` 才有意义；
- `DEAD` —— 重叠报 0，检测器空转，任何"零干涉"的绿都是废的；
- `OVERREACTIVE` —— 分离还报干涉，绿不可信；
- `INCONCLUSIVE` —— 没建成工况，不许当成通过。

真机实测（SW2024，罗茨风机轴件）：**重叠 count=1、分离 count=0 → ALIVE**，耗时 6 秒。
结果落在 `workbench/interference_control.json`，看板页脚会显示；若结论不是
`ALIVE`，`detector_may_be_dead` 可疑签名会对所有干涉判绿的任务亮出来。

它需要真机，所以是**按需运行**，不是每次跑链都跑。未做过对照时，页脚会明说
「零干涉的绿只能读作检测器没报」——而不是默默显示一片绿。

