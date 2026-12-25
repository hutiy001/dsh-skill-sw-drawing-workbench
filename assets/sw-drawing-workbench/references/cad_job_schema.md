# cad_job 合同字段完整说明

合同是**唯一的设计意图真相源**。它在 AI 生成任何 IR 或 VBA 之前被固定，后续每一步验证都对照它执行。
校验器：`scripts/validate_contract.py`（严格 schema，未知字段一律拒绝）。

## 顶层结构

| 节 | 必填 | 说明 |
|---|---|---|
| `job` | ✅ | 任务标识与来源策略 |
| `source` | ✅ | 输入文件与只读约束 |
| `parameters` | ❌ | 命名参数，可含未知量 |
| `geometry` | ❌ | 硬锁与语义锚点 |
| `assembly` | ✅ | 基座、组件、配合 |
| `acceptance` | ✅ | 验收门禁（干涉门禁必填） |
| `outputs` | ❌ | 期望产物清单 |
| `recovery` | ❌ | 失败重试与隔离策略 |

## job

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | str | 必填。运行目录名 `C:/cad/run/<id>/` |
| `type` | enum | `assembly` \| `batch` |
| `source_policy` | enum | `copy_on_write`（默认，强制） \| `in_place`（不推荐） |
| `note` | str | 可选备注 |

## source

| 字段 | 类型 | 说明 |
|---|---|---|
| `base_dir` | str | 必填，必须真实存在 |
| `files[]` | list | 必填，非空。每项 `{path, role, config?}` |
| `files[].role` | enum | `base` \| `component`。基座必须有且只有一个 |
| `standard_library` | str | 可选；存在时**只读**，宏中出现即触发 `VBA_SAFETY_VIOLATION` |

## parameters（map）

每个参数是一个对象：

```yaml
shaft_diameter: {value: 25.0, unit: mm, provenance: design_brief}
center_distance: {value: null, status: unknown, unit: mm}
```

- `value: null` **必须**同时写 `status: unknown`，否则 `CONTRACT_UNKNOWN_VALUE_FORBIDDEN`
- 有具体数值的参数**不得**带 `status: unknown`
- `unit` 必填；`provenance` 可选但强烈建议写

## geometry

| 字段 | 类型 | 说明 |
|---|---|---|
| `hard_locks[]` | list | 每项必须含 `name` / `nominal` / `tolerance` / `unit`；`tolerance` 不能为负 |
| `anchors[]` | list | **semantic_ref 的解析来源**，见下 |
| `coordinate_system` | str | 默认 `assembly_origin` |

`anchors[]` 项：
- `name`：锚点名，如 `main_bore_axis`
- `component`：可选；填了以后引用名变成 `housing.main_bore_axis`
- `at`：`[x, y, z]`，相对装配体原点，**必须是三元数组**

> 没有 anchors，IR 里的 `semantic_ref` 全部无法解析，`compile_ir.py` 直接返回
> `IR_SEMANTIC_REF_UNRESOLVED`。这是故意的：宁可报错，也不要猜坐标。

## assembly

| 字段 | 类型 | 说明 |
|---|---|---|
| `base_component` | str | 必填；必须在 `source.files` 中且 `role: base` |
| `components[]` | list | `{name, source, quantity?, config?, spec_source?, shape_source?}`——后两项 v1.8.0/v1.8.3 起生效，真实来源零件缺 `shape_source` 判死（闸 121），详见 workflow W2/W3 |
| `mates[]` | list | 见下 |
| `template` | str | 可选，SW2024 `.asmdot` 模板路径 |

### mates[]

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | enum | `concentric` `coincident` `distance` `parallel` `perpendicular` `tangent` `angle` `gear` `lock` |
| `between` | list[str] | 恰好两个组件名；基座用去掉扩展名的零件名 |
| `axis` | enum | `X` \| `Y` \| `Z`（辅助信息） |
| `lock_rotation` | bool | 传给 `AddMate5` 的 `LockRotation` |
| `value` | num | `distance`(mm) / `angle`(deg) / `gear`(比值或 `[num, den]`) |
| `align` | enum | `aligned` \| `anti_aligned` \| `closest`；缺省按类型推断 |
| `entities` | list | **有配合时必填**，恰好两项 `{component, entity, type}` |
| `entities[].type` | enum | `PLANE` `FACE` `AXIS` `EDGE` `SKETCH` `DATUMPOINT` `VERTEX` |

**为什么 `entities` 是强制的**：装配体里同一个面的完整名字形如
`Face<1>@shaft-1@assembly`，AI 几乎不可能凭空猜对。猜错的配合不会报错，只会静默生成
一个"看起来装好了"的装配体——这正是本技能要消灭的"假成功"。所以不给实体名就不生成。

## acceptance

| 字段 | 类型 | 说明 |
|---|---|---|
| `rebuild.max_errors` | int | 重建错误上限，通常 0 |
| `interference.max_volume_mm3` | num | **必填**，装配体默认 `0.0`（零干涉） |
| `interference.treat_coincidence_as_interference` | bool | 面重合是否算干涉，默认 false |
| `body_count.expected` | int | STL 连通体数期望值 |
| `stl_assertions.watertight` | bool | 默认 true |
| `stl_assertions.volume_tolerance_pct` | num | 体积偏差百分比上限 |
| `stl_assertions.bounding_box_tolerance_mm` | num | 包围盒偏差上限 |
| `stl_assertions.expected_volume_mm3` | num | 可选；不填则以 SW 质量属性为基线 |
| `stl_assertions.expected_bbox_mm` | [x,y,z] | 可选；不填则跳过包围盒门禁 |
| `assembly_identity` | object | 可选，装配体身份门禁，见下 |
| `dof_probe` | object | 可选，机构能动性探针（`driver` / `angle_deg` / `axis` / `pivot` / `tol_mm`），见 SKILL.md 步骤 5.6。写了就必须跑，不跑报告判缺失 |

### assembly_identity（装配体身份门禁）

对抗「复合体反模式」——一个零件里塞了一堆无名实体的 `COMPOUND`，看起来像装配体、
打开却没有组件树、无法编辑、无法爆炸。门禁脚本 `validate_assembly_tree.py` 读取宏写的
组件清单日志，对照合同判定产出物是否「真实装配体」。

| 字段 | 类型 | 说明 |
|---|---|---|
| `expected_components` | int | 期望组件实例总数（base 1 + Σ components[].quantity） |
| `require_named` | bool | 要求每个组件有非空名字（默认 true） |
| `forbid_compound` | bool | 名单出现 `COMPOUND`/`PART1` 等占位名即判失败（默认 true） |

### ~~exploded_view~~ / ~~visual~~（v1.6.3 已移除）

这两个字段依赖 VBA 宏（`AddExplodeStep2` / `ShowNamedView2` + `SaveBMP`），而本机
SolidWorks 2024 的宏引擎整段失效（`RunMacro` 恒返回 `False`，详见
`references/sw2024_api_quirks.md` §26）。宏链路已整体归档，两项能力不再提供。

- 合同里**仍然写这两段 → `validate_contract.py` 直接报错**（不再静默忽略）。
  静默忽略的后果是「合同写着要爆炸图、交付物里没有，而报告一片 PASSED」。
- 需要爆炸图请在 SolidWorks 界面里手工创建；本技能只负责构件与几何验证。
- 验收报告里的 `unsupported` 字段会如实列出这两项，不留「假装做了」的空间。

## outputs / recovery

**v1.6.8 已删除。** `check_wiring.py` 查出它们是**哑字段**——schema 放行但没有任何
脚本读取，等于**承诺了能力却没实现**（`recovery` 声称支持断点续跑与失败隔离，
实际从未实现过）。这类字段比"没有"更糟：用户写了以为生效。
现在写它们会得到「未知字段」，而不是让人误以为断点续跑真的在跑。

## evidence（结构取证，v1.6.8 起强制）

唯一一道防「画错东西」的闸。其余六道验证的都是*装配是否自洽*，
两个同心光环共轴且能相对转动在装配层面完全自洽——所以六道全绿也可能是假的。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `status` | `verified` / `waived` | ✅ | `waived` 必须同时给 `waive_reason` |
| `subject` | str | | 取证对象（如「6204 深沟球轴承」） |
| `sources[]` | list | verified 时 ≥1 | `{kind, ref}`，kind ∈ `web`/`image`/`standard`/`library`/`user` |
| `key_dimensions[]` | list | verified 时 ≥1 | `{name, value, unit}` |
| `part_list[]` | list | verified 时 ≥1 | `{name, quantity, match, transmits, feature}` —— **真正被比对的字段** |
| `load_path[]` | list[str] | verified 时 ≥1 | 力怎么传；相邻件之间必须有接触或明确约束 |
| `relative_motion[]` | list[str] | | 谁相对谁动、自由度种类与数量 |
| `waive_reason` | str | waived 时必填 | 豁免理由，防止空豁免把闸架空 |

`part_list[].match` 填**装配体里的实际组件名子串**——SW 按文件名命名组件，
不认合同里你起的 label（合同写 `滚珠1`、装配里 8 个实例全叫 `滚珠`）。
`transmits: true` 表示参与传力，缺了它报错会明确写「结构就断了」。

缺失 / `part_list` 为空 / 空豁免 → `CONTRACT_EVIDENCE_MISSING`(11)。
装配体里零件缺失或数量不足 → `verify_structure.py` 报 `STRUCTURE_MISMATCH`(24)。

## 合同指纹

`validate_contract.py` 对 `{job.id, source.files, geometry.hard_locks, assembly, acceptance}`
做规范化 JSON 后取 SHA-256，写入 `contract_fingerprint.json`，最终进入 `review_report.json`。
指纹变了就说明验收标准和当初的合同不是同一份。
