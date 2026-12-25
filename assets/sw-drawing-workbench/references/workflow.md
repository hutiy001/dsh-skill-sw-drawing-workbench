# sw绘图工作台 · 流程手册

> **工作台名称：sw绘图工作台**（技能目录 `sw2024-assembly-automation`）。
> 本文件是**流程的唯一真源**：SKILL.md 引用它，改流程先改这里。
> 一句话概括这条流水线：**先把「这东西真实长什么样」查明白并写进合同，
> 再让合同驱动 SolidWorks 建出真装配体，最后用八道门禁 + 包络闸证明它成立，
> 并以产品中文名的可编辑 STEP 交付。**

---

## 为什么是这条流程：三起真机事故定下的形状

| 事故 | 现象 | 根因 | 本流程的对应工位 |
|---|---|---|---|
| 6204 假轴承 | 两个同心光环、中间空 6mm，六道门禁全绿、报告 PASSED | 没有任何一步要求「先查这东西长什么样」 | **W1 规格取证** |
| 假失败刷屏 | 门禁不落盘 / 落别名 / 探针与门禁抢文件 | 生产者与消费者没对齐 | **W5 门禁** + 文件名唯一真源 `logio.py` |
| 电脑机箱三问 | 风扇尺寸对但整机 192×320×190 装不进 ATX 主板（305×244）；零件表没显卡；下压式散热写成塔式；交付叫 `assembly_v5.SLDASM` | ①没联网查规格 ②没有闸核对「整机 ≥ 必装件」③交付名与格式无人管 | **W1 / W6 包络闸 / W0+W7** |

三起事故的共同形状：**链路里每一步都"做了"，但没人核对做的那个东西是不是用户要的那个东西。**
所以流程的每一道闸都遵守同一条纪律——**不做提醒，做闸：不做就跑不下去。**

---

## 八个工位

```
W0 定名    →  W1 取证  →  W2 合同  →  W3 取形  →  W4 装配
                                                      ↓
W7 交付  ←  W6 包络复核  ←  W5 七门禁 + 目视签认
```

每一工位都有**出口闸**。闸不过，不许往下走——不是"记录一下继续"，是退出码非 0。

---

### W0 · 定名与交付声明

**输入**：用户的一句话需求（「做个电脑机箱」）。
**动作**：回答两个问题，写进合同 `job` 段——

1. **它叫什么**：`job.name` 用产品中文名（「电脑机箱」「ATX中塔机箱」）。
   禁止过程版本号（`assembly_v5` / `model_3` / `final`）——那些是 SW `SaveAs3`
   对已存在路径静默空操作逼出来的迭代编号，用户拿到手认不出这是什么。
2. **交什么格式**：`job.deliverable.formats` 必须含 `step`。
   `.SLDASM` 只有 SolidWorks 能开；`.STL` 是三角网格，导入任何 CAD 都是一坨
   面片，没有零件树、改不动尺寸。用户要的是**可编辑的装配体 STEP**。

**出口闸**：`CONTRACT_DELIVERABLE_UNDECLARED`（14）。
**回退**：改名 / 补格式声明。

---

### W1 · 规格取证（**不许跳过，不许用想象力补位**）

在写合同**之前**查清三件事，写进合同的 `evidence` + `envelope` + 每个零件的 `spec_source`。

#### 1.1 整机：三通道至少走两条

| 通道 | 做法 |
|---|---|
| 权威规格 | 联网查厂商手册 / 国标 / 产品页（如 ATX 2.2：305×244，9 安装孔） |
| 参考图 | 真实照片或剖面图，看不出内部结构就画一张剖面示意图当验收基准 |
| 本地真实模型 | `partlib.py` / Toolbox 里有真件就别自己造 |

产出写进 `evidence`：零件清单（含数量、是否传力）、装配关系、关键尺寸（带 `check`）、传力路径。
**关键尺寸必须写 `check`**——写了没人核等于没写（6204 的「外径 47」就是这么被无视的）。

#### 1.2 每个零件：单独交代一次 `spec_source`

整机查过 ≠ 零件查过。2026-10-26 机箱事故里整机 `sources` 写了两条（user + library），
通道看着走了两条，闸也放行了——**但没有一个零件的尺寸是查来的**。

```yaml
- name: 主板
  source: 主板.SLDPRT
  spec_source:
    kind: web_search        # web_search/web/standard/datasheet/vendor/partlib_measured/derived
    ref: "ATX 2.2 规范（305×244，9 安装孔）"
    query: "ATX motherboard form factor 305x244"   # 联网类必须留 url 或 query
    dims: "305×244×1.6"     # 查到的关键尺寸 = 建模依据
```

- `kind: user`（用户一句话）**不是规格来源**；
- `kind: design_brief` 等于自述「没查过」，写了即判死；
- `derived` 必须写 `from`（由哪个已检索尺寸推导）。

#### 1.2b 每个零件：形状也要有出处 `shape_source`（v1.8.3）

尺寸查对了，形状照样能画成方块——2026-10-26 之后的 pc-case-atx-002 就是这么栽的：
每件尺寸都检索过，主板/电源/散热器全是一模一样的长方体，spec 闸与八道门禁全绿。
**尺寸真 ≠ 形状真**，所以每个零件还要声明它的形状走 W3 哪条通道（T-1..T3，见下文）：

```yaml
- name: 机箱风扇
  source: 机箱风扇.SLDPRT
  spec_source: {kind: web_search, ref: "猫头鹰 NF-A12 规格页",
                query: "NF-A12 dimensions 120x120x25 hole spacing 105",
                dims: "120×120×25 / 孔距 105"}
  shape_source:
    kind: partforge           # toolbox_local/local_library/online_model/webshape_forge/partforge/derived_geometry
    forge_type: axial_fan     # 必须真的是 partforge 表里有的原型（AST 核，不许编）
    spec: "120x25"
```

通道专属证据（空填 = 闸等于没开）：`toolbox_local`→ref；`local_library`→ref+`scale_target_mm`；
`online_model`→url；`webshape_forge`→url+forge_type+spec；`partforge`→forge_type+spec；
`derived_geometry`→`derived_from`（真实硬件改用它时必须再写 `fallback_reason` **和
`probes`**，见 1.2d）；`design_brief` 写了判死。
教学夹具（spec=derived）豁免——夹具本来就该是方块。

#### 1.2c 建模之前先盘一遍：`evidence.shape_audit`（v1.8.3.4，W3 开工许可证）

**这是开工的前提，不是事后的清点。** 真机教训（用户当场指出）：
pc-case-atx-003 首版先挑了三个「好做的」件补锻造原型，散热器/显卡留到后面写
`fallback_reason` 兜底——工序做反了。根因不是懒，是**没有一步要求先整体扫一遍**：
逐件写 `shape_source`、边写边定，永远能凑出一份看起来完整的合同。

```yaml
evidence:
  shape_audit:
    status: done
    real_hardware:                   # 有市售型号 / 厂商规格 / 标准的件 → 形状必须去取
      - {name: 主板,      basis: "ATX 2.2 规范 305×244×1.6"}
      - {name: CPU散热器, basis: "市售塔式风冷 125×140×158（利民/九州同档）"}
      - {name: 支撑柱,    basis: "机箱五金标准件 M3×8 六角铜柱，对边5.0/对角5.77"}
    derived_design:                  # 形状由本案设计决定的件 → derived 正当
      - {name: 前面板, basis: "钣金件，外形由整机包络 215×470 决定，无市售型号"}
      - {name: 脚垫,   basis: "橡胶脚垫，φ20×8 由整机底面四角布置决定"}
```

闸怎么核（`CONTRACT_SHAPE_AUDIT_MISSING` 123）：
- 两张表的并集必须覆盖零件表**全部基名**（`支撑柱_1..4` 按基名 `支撑柱` 计）——
  漏一件就拒，写错名也拒；
- `real_hardware` 必须覆盖合同里所有 `spec_source` 为检索类的零件（与合同**自动对账**，
  抄上一版立刻暴露）；
- 每条真硬件必须有 `basis`——「凭什么说它是真硬件」正是判断力的落点；
  写不出来，说明这件没判过，只是被塞进了列表。

#### 1.2d 降级的唯一合法姿势：`probes` 逐通道查无（v1.8.3.4）

`fallback_reason` **不是免责声明，是检索结论**——结论要有检索记录撑着。

```yaml
  shape_source:
    kind: derived_geometry
    derived_from: "六角柱外形（对边5.0），高度由主板与侧板间隙 8mm 定"
    fallback_reason: "M3×8 六角铜柱无现成原型，以六棱柱近似、牙型以光孔代替"
    probes:                          # 至少 T-1 / T0 / T3 三条，且都必须 no_match
      - {channel: T-1, query: "六角铜柱 M3 standoff", result: no_match}
      - {channel: T0,  query: "partlib search 支撑柱 standoff", result: no_match}
      - {channel: T3,  query: "partforge list（无 hex_standoff）", result: no_match}
```

`result` 只有 `no_match` 能支撑「没原型可用」：
- `found` → 你查到了却不用，这叫**有原型没做**，不叫缺口；
- `found_but_skipped` → 跳过不是缺口，是选择；选择要回 W3 真做。

同时注意**品类**：T0 库里叫「散热器」的可能是 Koolance 水冷冷排（真机实测就是这样），
关键词命中不等于同一种东西。命中后必须核对品类，对不上按 `no_match` 记，并写进 `note`。

#### 1.3 可容纳类装配体：声明整机包络与必装项 `envelope`

凡是有"里面要装东西"的对象（机箱 / 机架 / 箱体 / 外壳 / 控制柜），
必须列出**它该装下的件**和**整机最小外形**：

```yaml
envelope:
  status: verified
  overall:
    min_bbox_mm: [180, 380, 400]      # 整机至少这么大（排序后逐轴比较）
    source: ATX 中塔典型外形
  holds:                               # 必装项：名字必须真在零件表里
    - name: 主板
      dims_mm: [305, 244, 1.6]
      clearance_mm: 5
      spec_source: {kind: standard, ref: "ATX 2.2 规范",
                    query: "ATX motherboard form factor 305x244", dims: "305×244×1.6"}
    - name: 显卡
      dims_mm: [320, 130, 55]
      clearance_mm: 5
      spec_source: {kind: web_search, ref: "厂商规格页",
                    url: "https://...", dims: "320×130×55"}
```

**出口闸**：`CONTRACT_EVIDENCE_MISSING`(11) / `CONTRACT_SPEC_UNSOURCED`(12) /
`CONTRACT_SHAPE_AUDIT_MISSING`(123) / `CONTRACT_SHAPE_FALLBACK_UNPROVEN`(122) /
`CONTRACT_ENVELOPE_UNDECLARED`(15)。
**回退**：回本工位重查。规格查不到就**停下来问用户**，不许用拍脑袋的整数值——
编一个"差不多"的尺寸比留空危险一万倍。

---

### W2 · 合同

以 `assets/contract_template.yaml` 为骨架生成 `<run>/cad_job.yaml`，跑：

```bash
python scripts/validate_contract.py <合同路径>
```

- 未知工程值一律 `value: null` + `status: unknown`；
- 组件名用真实语义名（中文可），禁止 `part1/part2`；
- `WARN` 行必须原样转述给用户，不许吞掉；
- 连续失败 3 次终止。

---

### W3 · 取形与锻造（五级，自上而下，能上就上）

> **开工第一步，不是最后一步：全量缺口盘点**（`evidence.shape_audit`，见 1.2c）。
> 先逐件判「真硬件 / 本案设计件」，真硬件再逐件定通道；定不下通道的**当场**决定
> 「补原型」还是「取证后降级」（1.2d），**不许边做边兜底**。
> 出口闸 `CONTRACT_SHAPE_AUDIT_MISSING`(123)：盘点表与零件表对不上就走不下去。
>
> **T3 缺原型 ≠ 走 derived 的理由。** 补原型是 W3 的正规动作，一整套共五处：
> `partforge.py` 加 `_forge_xxx` → 进 `REGISTRY` → 进 `ALIASES`（中文名）→
> `parse_spec` 加规格解析 → `part_archetypes.md` 补条目 + `selftest.py` 加用例。
> 只写一句「无原型可锻造」就降级，会在 122 被拦下——因为那句话背后没有查无记录。

| 级别 | 做法 | 何时用 |
|---|---|---|
| **T-1** SW Toolbox 直调 | `toolbox.py search/pick` 读本机 GB 标准件库 → `path@配置` | 标准件必先走这里 |
| **T0** 用户本地模型库 | `partlib.py search/fetch/scale`（`E:\专利\配件\SOLIDWORKS三维配件`） | 非标准件每次必先查 |
| **T1** 在线模型库 | 厂商站 / TraceParts 现成 STEP/SLDPRT | 型号确定且能拿到正版模型 |
| **T2** 网络取形校准 | WebSearch 真实图 → `webshape.py` 取形 → 校准原型 | 拿不到模型但有真实照片 |
| **T3** 原型锻造 | `partforge.py forge --type <原型> --spec <规格>` | 标准件 / 无网 |

三条硬纪律（都对应真机事故）：

1. **T0 必须缩放到装配比例**：`partlib.py scale --target-dim <mm>`。
   SLDPRT 走 STEP 往返后**特征树退化为导入实体**，必须向用户声明这一代价。
2. **分体零件不许用整体原型**：内部有相对运动的物体（轴承内外圈、活塞与缸筒）
   必须拆成多个零件，否则插进去就是焊死的一坨。
3. **quantity>1 的实例必须各自独立源文件**（B-SW11）：合同写 `脚垫_1..4`，
   组件名却来自**源文件名**（`脚垫.SLDPRT` → `脚垫-1..4`），配方名不落地，
   门禁按基名解析必然抓错实例。按 `销轴_A..D` 模式建文件。

最后 `step2sldprt.py` 转 SLDPRT，把路径回填合同与 IR。

---

### W4 · 装配构建

```bash
python scripts/compile_ir.py <合同> <IR> --out <resolved IR>
python scripts/generate_recipe.py <合同> <resolved IR> --out-dir <run>
python scripts/build_assembly.py <run>/vba_recipe.json --out <run>/assembly.SLDASM \
       --log-dir <run>/logs
```

能力边界（**诚实声明，不要假装能做**）：

- 几何寻址当前支持 `PLANEZ:<高度>`（水平面）与 `CYL:<r>@x,y,z`（**竖直轴**圆柱）。
  **水平轴孔（CYLX/CYLY）与非水平面寻址尚未打通**——这意味着需要"侧面开孔/卧式轴系"
  的设计会受限，选布局时先确认寻址能力，不要画到一半才发现装不上。
- 配合类型只有 `concentric / distance / parallel / perpendicular`；
  `coincident` 已被判死（会退化成过定义），面贴合一律 `distance: 0.02`。
- 默认只固定基座：配合前全量冻结会让固定件再叠配合直接过定义，出来是死机构。
- `SAVED_VERIFY ... MISMATCH` = 盘上是旧内容（`SaveAs3` 对已存在路径静默空操作），
  退出码 85，**必须重跑而不是当成功交付**。

---

### W5 · 八道门禁 + 目视签认

| # | 门禁 | 命令 | 查什么 |
|---|---|---|---|
| 1 | 身份 | `validate_assembly_tree.py` | N 个命名组件，非 COMPOUND |
| 2 | mesh | `validate_mesh.py` | 水密、体积/包围盒/连通体数 |
| 3 | 干涉 | `validate_interference.py` | 干涉对数 == 0（并做阳性对照） |
| 4 | 配合构型 | `verify_mate_geometry.py` | 孔心 XY / 层高 Z / 孔径 三重对账 |
| 5 | 能动性 | `check_dof.py` | 驱动后是否真动（带 0° 对照组） |
| 6 | 结构取证 | `verify_structure.py` + `validate_shape_faces.py` | 取证零件清单按数量比对 + 尺寸兑现 + **形态兑现**（`min_faces` 与零件 STEP 实测面数对账，闸 124） |
| 7 | **散落检测** | `check_scatter.py` | **装配体必须紧凑成组**：组件 bbox 间隙图连通分量 == 1（默认 20mm 容差）＋ 总 bbox ≤ `envelope.max_bbox_mm` |
| 8 | 目视 | `visual_signoff.py` + `verify_visual.py` | **必须有人看过并签认**（可以是 agent 视觉通道，见下） |

三条纪律：

- **干涉为 0 必须做阳性对照**（`interference_control.py`），否则分不清
  「真没干涉」和「检测器根本没跑」。
- **门禁缺证据时必须落盘诚实状态**（B-SW7）：不允许"以非零退出码静默不落盘"，
  那会让下游读到上一轮的旧结论。
- **目视必须签认**：`PREVIEW_OK` 只是渲染器自报「图不是白图」。
  没有 `visual_review.json` 的签认，总判直接 FAILED。

第四道视觉防线——**agent 视觉通道**（v1.24.0）：签认不等于只能等人；
用户不在场时，可让**当前会话选定的模型**（不是本地 llama，见
`dsh_model_routing.md` 废除说明）实读 `review/preview.png`：

```bash
python scripts/visual_signoff.py --sign <run> \
    --reviewer "agent:<本会话模型>" --method agent_vision \
    --verdict pass --finding "<模型看到的布局描述>"
```

纪律三条：

1. 模型**只描述不判门禁**——布局描述进 `visual_review.json` 的 `finding`
   字段当证据，门禁结论仍由数值闸 + `verify_visual.py` 独立判官给出；
2. 模型说「东一块西一块」时，agent_vision 签认只能给 **fail**——
   它与散落检测闸（#7）互为印证，一个看关系、一个看数字；
3. 本地模型校准实验已判定不成立（见 §「本地视觉结论」），本通道**不经过
   `vision_read.py`**，直接让会话模型读图。

### 推进裁决器（v1.25.0，2026-12-01）——工位之间谁说了算

八道门禁验证的是「这装配体对不对」，但此前**没有一道闸在工位之间拦人**：
闸红了自己悄悄重试，绕过出口闸直接往下跑，都没人喊停。吸收机械方案设计师
智能体的核心纪律——**停止条件由脚本判定，不交给模型自由裁量**：

```bash
python scripts/workbench_decide.py <run_dir>     # 唯一推进入口
python scripts/workbench_decide.py <run_dir> --show   # 只看缺陷台账
```

- **纯读裁决**：只读已落盘证据（`checkpoint.json` stages、`review/verdicts/`、
  总判），不执行判官、不联网、不开 SW；总线上没有的证据一律按「缺」处理，
  fail-closed；
- **工位出口闸表**（本脚本独占纪律，不接受调用方覆盖）：

| 前进目标 | 必须绿的东西 |
|---|---|
| W2 → W3 | 合同过 validate_contract 且指纹冻结（`contract_frozen`）|
| W3 → W4 | 配方就绪（IR↔合同对账，`recipe_ready`）|
| W4 → W5 | 装配落盘 + 几何证据齐（`assembly_saved`）|
| W5 → W6 | 判官全部出结论（PASS/弃权/未声明），不得有阻断态 |
| W6 → W7 | 总判整体 PASS |

- **缺陷台账**：闸红按 `gate::CODE` 编号落账（D1、D2…）存
  `review/defect_ledger.json`；同一缺陷连续两轮未解决 → ESCALATE
  （退出码 3）停下升级用户——不许模型无限自愈重试；缺陷解决进 `resolved`
  留痕（只增不减）。回滚目标引用 `contracts/checkpoints.yaml`，不另立一套；
- 退出码：0 PROCEED / 4 BLOCK / 3 ESCALATE / 2 INVALID。

---

### W6 · 包络复核（整机装得下吗？比例自洽吗？）

八道门禁验证的是**装配是否自洽**，没有一道核对**整机 ≥ 必装件**（W5 第 7 道
散落检测查的是「紧凑不紧凑」，W6 仍管「装上装不上」）。所以装配出来之后还有一道：

```bash
python scripts/check_envelope.py <cad_job.yaml> \
       --stl <run>/export/assembly.stl \        # 或 --bbox x,y,z
       --components <run>/components_bbox.json  # 逐组件实测包围盒，判比例用
```

判定三件事：

| 判据 | 抓什么 |
|---|---|
| 整机 bbox ≥ `overall.min_bbox_mm` | 机箱做得太小 |
| 每个 `holds[]` 装得下（排序后逐轴 + 余量） | 192×320×190 装不进 305×244 主板 |
| 没有组件 bbox 大于整机 | 零件比整机还大 = 比例画错 |

退出码：`0` 通过 / `72` 不成立 / `98` 缺输入（合同没写 envelope 或没给实测尺寸，
**会落盘诚实状态**，不是静默放行）。

---

### W7 · 交付

```bash
python scripts/export_step.py <assembly.SLDASM> --from-contract cad_job.yaml \
       --out-dir C:/cad/deliver --also-native \
       --parts-dir C:/cad/deliver/零件 \
       --report <run>/review/step_export.json
```

- **名字**：产品中文名（`电脑机箱.STEP`），不是 `assembly_v5`；
- **格式**：AP214 STEP（SW 默认 AP203，最保守一档不带外观/图层）；
- **回读再判一次**：无 `ISO-10303-21` 头 → 83；
  无 `NEXT_ASSEMBLY_USAGE_OCCURRENCE`（零件被拍平成一坨）→ 83；
- **零件也要给**：`--parts-dir` 逐组件出 STEP，下游不必先拆装配体。

最后两步（**透明化交付，缺一不可**）：

```bash
python scripts/assemble_report.py <run>            # W5 总判与验收报告
python scripts/w7_package.py <cad_job.yaml> \
       --deliver C:/cad/deliver --step C:/cad/deliver/电脑机箱.STEP \
       --parts-dir C:/cad/deliver/零件          # 透明化打包
```

`w7_package.py` 在交付目录一次性产出四件人话证据，回答用户此前反复追问的三件事
（箱子多大 / 检索的尺寸落没落地 / 这版改了啥）：

| 产物 | 回答什么 |
|---|---|
| `交付说明.md` | 总入口：整机实测尺寸 + 规格落地小结 + 包络结论 + 文件清单 |
| `规格落地对照表.md` | 逐件「检索值\|合同值\|实测几何\|判定」，硬源件偏差超差标红 |
| `尺寸标注图.png` | 三视图直接标出整机 215/460/470，无需用户自己量 |
| `交付清单.md` | 语义化版本 + 相对上一版变更 + 已知遗留项 |
| `包络结论.md` | 包络/比例闸的人话结论（装得下吗 / 比例自洽吗） |

**纪律**：交付目录里如果只有 `.STEP` 没有这四件，等于没交付——用户打开后
仍然分不清"是不是最新版 / 改了啥 / 箱子多大"，会重复来问（2026-10-27 信任危机
就是这样来的）。

---

## 几何变更标准流程：路径引用原地覆盖（不重建装配体）

SolidWorks 装配体按**路径引用** SLDPRT。只改零件内部几何、不动配合时，**不要重建
装配体**——重建本机极慢（实测 267–480s 且会超时 SIGTERM）。正确做法：

1. 用 build123d 重生成被改的零件 STEP → 经 `step2sldprt.py` 覆盖同名 SLDPRT；
2. 重新打开既有 `.SLDASM`（如 `build/atx4.SLDASM`），它会自动加载新几何；
3. 直接从它导出新 STEP（`export_step.py`），无需重跑 `build_assembly.py`。

导出前务必确认：新几何只是零件内部增删（如风扇加叶片），**配合关系与组件位姿未变**；
若动了配合，必须重跑门禁（见 W5）。这一条把"纯几何微调"的耗时从分钟级降到秒级，
也避开了重建超时把半成品当成品交付的坑。

## W7 质疑响应协议（被质疑时怎么答，而不是怎么糊弄）

2026-10-27 用户质疑"风扇尺寸对但整机 192×320×190 装不进主板"，我回了句
"120mm 对了"就把话题带偏——其实整机早已重建为 215×460×470，但**我从没把这件事
摆到用户面前**，用户只能凭印象猜，猜错就以为我糊弄。协议：

1. **被质疑先量再答**：对当前交付文件跑一次几何量测（整体外包盒 + 关键件），
   用数字回，不靠记忆、不靠"我上次说过"。
2. **正面回应核心疑点**：用户问"整机对不对"，就答整机；不要拿"某个零件对了"
   当 headline 去安抚——那叫偏转，比尺寸错更伤信任。
3. **主动给透明度证据**：直接指向 `交付说明.md` / `规格落地对照表.md` / `尺寸标注图.png`，
   让用户自己看见，而不是听我口头保证。
4. **猜错就认，并修机制**：若用户看到的确实是旧文件/旧尺寸，先指出重新打开最新
   交付物，再把"为何用户分不清版本"当作流程缺陷修（即本文件 W7 的透明化四件套）。

---

## 本轮实测问题 → 修正对照表

| # | 用户实测指出的问题 | 修法 | 落在哪 |
|---|---|---|---|
| 1 | 「零件的尺寸比例和整体机箱的比例不对」 | 逐组件 bbox 与整机 bbox 对账（排序后逐轴） | W6 `check_envelope.py` |
| 2 | 「机箱真的能装上主板/电源/散热器/显卡吗」 | 合同强制 `envelope.holds` 必装项清单 + 名字必须在零件表里 + 装得下 | W1.3 / W6，闸 15 + 72 |
| 3 | 「为什么叫 assembly_v5 不是电脑机箱」 | `job.name` 必填且禁过程版本号；交付 STEP 用产品名 | W0 / W7，闸 14 |
| 4 | 「为什么不是中文名命名的 STEP 装配体」 | `export_step.py` + 交付闸强制含 `step`；AP214 + 回读校验 | W7，闸 14 / 83 |
| 5 | 「为什么建模前不联网检索」 | 逐零件 `spec_source` 硬闸，联网类必须留 `url`/`query` | W1.2，闸 12 |
| 6 | 实例同名丢身份（`脚垫_1` 不落地） | 流程强制每实例独立源文件 | W3 纪律 3（B-SW11） |
| 7 | 门禁地址过时（孔 φ4.6→φ5.0 后 CYL 抓错） | 几何改动后必须重跑地址探测再改合同 | W4 纪律（B-SW11 同类） |
| 8 | STL 出现零体积薄片导致非水密 | 孔链级差、0.02 配合间隙、板间放置间隙的取值纪律 | W4/W5 |
| 9 | 水平轴/非水平面无法寻址，被迫卧式设计 | **已如实登记为能力边界**，未假装支持 | W4 能力边界 |
| 10 | 交付只有 `.STEP`，用户分不清"是否最新版/改了啥/箱子多大"，反复来问 | W7 强制透明化四件套：`交付说明.md`+`规格落地对照表.md`+`尺寸标注图.png`+`交付清单.md` | W7，新脚本 `w7_package.py` |
| 11 | 被质疑时拿"某个零件对了"当 headline 偏转核心疑点（"120mm 对了"带偏"整机对不对"） | 新增《W7 质疑响应协议》：先量再答、正面回应核心疑点、主动给透明度证据 | workflow 新增章节 |
| 12 | 验证链误报（`is_valid` wrapper 全 False）与中文名临时 STL 让 trimesh 崩溃 | `validate_solids.py` 改用 OCP `BRepCheck` 直查 + 临时文件全 ASCII | 新脚本 `validate_solids.py` |
| 13 | 比例误判方向错（风扇显大却去改风扇，真实因是整机太小） | `check_envelope.py` 加比例异常软预警（>0.7 提示先疑整机过小）；包络闸结论人话前置 | `check_envelope.py` |
| 14 | 纯几何微调也重建装配体，本机超时（480s SIGTERM） | 定为"路径引用原地覆盖"标准流程，不动配合就不重建 | workflow 新增章节 |
| 15 | 「为什么这两个锻造原型会缺失呢，你不应该在做之前就寻找好原型吗」——先补三个好做的，散热器/显卡留到最后写 fallback 兜底 | 把「全量缺口盘点」提为 W3 开工第一步并做成闸：`evidence.shape_audit` 逐件判真硬件/设计件，与零件表**自动对账**，漏判即拒 | W1.2c / W3 开头，闸 123 |
| 16 | `fallback_reason` 写一句话就放行——闸本该逼人去找原型，结果成了帮人把偷懒写在纸上 | 降级必须附 `probes`：T-1/T0/T3 逐通道的查询串 + `no_match`；`found` 判死（有原型没做），`found_but_skipped` 判死（跳过不是缺口） | W1.2d，闸 122 |
| 17 | 合同写「六棱柱」、`make_parts.py` 实物是 `Cylinder` 光圆柱——`derived_from` 文案没有回读校验，写什么都行 | `derived_geometry` 必须声明 `min_faces`（可被证伪的数字），W5 用零件 STEP 实测面数对账，实测 < 承诺即拒 | W1.2d（合同层 121）+ **W5 门禁 6（124）**，见下节「形态兑现」 |

---

## 形态兑现：把「形状长什么样」变成可被检验的数字

**病**：`shape_source.derived_from` 是一段散文。合同写「六棱柱，内孔 + 两端倒角」，
`make_parts.py` 里实际是 `Cylinder`（3 面光圆柱），所有闸绿灯——
因为**没有任何环节回读几何**。这跟 `fallback_reason` 写句话就放行是同一个病：
文案只要没人核对，它可以永远与实物不一致。

**为什么选面数当标尺**，而不是尺寸或包围盒：

| 形状 | 面数 | bbox（M3×8 铜柱） |
|---|---|---|
| 光圆柱 | **3** | 5.0 × 5.0 × 8.0 |
| 方块 | **6** | 5.0 × 5.0 × 8.0 |
| 六棱柱 + 内孔 + 倒角 | **21** | 5.774 × 5.0 × 8.0（对角 vs 对边） |

尺寸和 bbox 在 ±0.6 容差内分不出这三者——这正是当初 `derived_from` 蒙过去的原因。
面数一眼看穿，而且不需要额外依赖（`bld.import_step(p).faces()`）。

**两道闸分工**：

1. **合同层（121，validate_contract.py）**：`derived_geometry` 必须写 `min_faces`，
   整数且 ≥ 4（实体下界是四面体；写 3 等于自己承认「这是个圆柱」）。
   这一层只保证「有一个可被检验的承诺」——承诺本身是不是真的，合同层不知道。
2. **W5 层（124，validate_shape_faces.py）**：拿零件 STEP 实测面数对账。
   ```bash
   python scripts/validate_shape_faces.py cad_job.yaml --parts-dir parts \
          --report review/shape_faces.json
   ```
   实测 < 承诺 → 124。缺 STEP / 面数读不出 / 没声明 `min_faces` 同样 124——
   **对不了账不能算通过**，否则「零件目录里没这个文件」就成了新的后门。
   多实例按基名归并（`支撑柱_1..4` → `支撑柱`），与闸 123 口径一致。

**回退只有两条路**：要么改几何去兑现承诺，要么把合同改成实际形态（老实承认
「这就是个圆柱，3 面」）。**不许两边都不动**——那正是这条闸要拦的状态。

`evidence.status=waived` 的教学夹具豁免（夹具本来就该是方块）。

---

## 元闸门：持续扫描「这类缺陷还会不会再产生」

每一条闸都是针对某个已知缺陷修的，但本技能的历史故障有个共同形状：
**每一条当时都被修好了，然后下一轮又冒出一个新的同类问题。** 三类病各配一台扫描器：

| 病 | 形状 | 扫描器 |
|---|---|---|
| **A 断链** | 生产者与消费者没对齐：不落盘 / 落在别名 / 字段写了没人读 | `check_wiring.py --strict` |
| **B 闸门不在路径上** | 校验存在但数据不流经它 | 端到端正例（自检 [12]） |
| **C 伪通用** | 从某个成功用例反推的常量冒充通用判据 | `check_thresholds.py` |

新增合同字段后**必须**跑 `check_wiring.py --strict`；新增判定阈值**必须**
登记进 `check_thresholds.py` 的 `REGISTRY` 并写明「为什么它是通则」。
写不出理由，它多半就是某个用例的尺寸。

---

## 常用命令速查

```bash
python scripts/sw_native.py --probe                    # 前置：SW 宿主就位
python scripts/validate_contract.py <合同>             # W2 出口闸
python scripts/partlib.py search --q <中文名>          # W3 T0
python scripts/toolbox.py search --q <标准件名>        # W3 T-1
python scripts/build_assembly.py <配方> --out <装配体> # W4
python scripts/export_stl.py <装配体> <stl> --mass-props <json>   # W5 证据
python scripts/probe_interference.py <装配体> <合同> --log <log>  # W5 证据
python scripts/check_envelope.py <合同> --bbox x,y,z   # W6
python scripts/check_scatter.py <合同> --evidence <run>/scatter.json  # W5 第7道 散落检测
python scripts/visual_signoff.py --queue <run>         # W5 待签清单
python scripts/visual_signoff.py --sign <run> --reviewer "human:<你>" \
       --verdict pass --finding "<看到了什么>"          # W5 签认（人工）
python scripts/visual_signoff.py --sign <run> \
       --reviewer "agent:<本会话模型>" --method agent_vision \
       --verdict pass --finding "<模型看到的布局描述>"   # W5 签认（agent 视觉通道）
python scripts/verify_visual.py <run>                  # W5 复核
python scripts/export_step.py <装配体> --from-contract <合同> \
       --out-dir C:/cad/deliver --also-native --parts-dir C:/cad/deliver/零件
python scripts/assemble_report.py <run>                # 总判
python scripts/workbench_scan.py <run>                 # 只读看板（不判定）
python scripts/selftest.py                             # 全套自检
```

---

## 附：本地模型接入（设计稿，未实施）

`references/local_llm_bridge.md` —— 本机本地模型怎么接进工作台的设计稿。
**2026-12-01 用户拍板：一律使用用户在当前会话中选定的模型**——SW 工作台不维护
模型白名单、不做工位路由；本地模型以 `llama-local-autopilot` 技能的 config.json
为唯一真源（当前为 QwenPaw 默认 + Qwen3.6-FF36-Q6K，用户切换时以其为准），
模型调用策略见 [`references/dsh_model_routing.md`](dsh_model_routing.md)。
下面三条是设计原则、不是现状。

1. **本地模型不主控，只做第二双眼睛和廉价分类器**。判定权仍在闸上。
2. **一次任务只用一个本地模型，中途不切**（冷启动 ~70 s，切走再切回就是两次冷启动）。
   API 模型（glm/deepseek）不占显存，随时可插，不受这条约束。
3. **先校准再上闸**：品类判断一致率 ≥ 90%、**阴性对照与阳性对照各 ≥ 90%** 才允许模型碰闸；
   不达标就当没设计过，不许硬上一道不可靠的闸。

⚠️ 接入前的两个必查项（实测踩过，v1.8.6 已修）：`llama_lifecycle.py use --model X` 会因
别名指向的模型与目标不一致而**静默回落**，`status` 却报你要的那个 key（现改判 `model_key`
是否等于目标，失败返回 7）；请求里的 `model` 写别名也会被路由到别名所属模型，
带图时报 `image input is not supported`。**一律用完整 model key，并先跑能力探针确认实际加载的是哪个模型。**

⚠️ 第 3 条的「数量识别 ≥ 80%」用了错的标准，2026-11-02 实测修正两次：

第一次：光有阳性样本不够，**必须先跑阴性对照**。
第二次（推翻了第一次的结论）：第一次用的阴性图（机箱三视图）本身有歧义——
上面有 6 个圆形风扇开孔，测出来的是「分不分得清圆和球」而非「会不会无中生有」，
判分还留了「< 4 个就算过」的后门。改用程序生成的干净阴性件
（`C:/cad/run/_localtest/neg_control/`，L 型钣金 + 圆孔、0 个球）重测：

| | ~~Qwen3.8-9B~~（模型已于 2026-11-15 删除，下表是历史实测） |
|---|---|
| 6204 阳性（8 颗滚珠） | 3/3 ✅ |
| 干净阴性件·中性提示 | 3/3 答 2 ❌ |
| 干净阴性件·**暗示提示** | **3/3 答 2 ❌** |
| 机箱图（6 个圆形风扇位） | 4/4 答 2 ❌ |

真实结论（比前一次更深一层）：**答案由提示词决定，不由图决定**。同一张图、同一个模型，
换个措辞答案就变（组内 3/3 一致、组间相反）。所以本机视觉
**判据根本不成立**，不是精度问题——同一个模型对同一张图能给出相反答案。
门槛改为：**阳性与阴性两项均 ≥ 90%，且必须用中性措辞、阴性图必须干净**。
按此门槛，P1 目视预审**不达标，暂缓落地**。

⚠️ 这次还暴露了判分自身的漏洞：判分规则就是一道闸，写松了等于给结论开后门
（「< 4 个算过」直接把 Qwen 的错答放行，还让我写出一份「100% 正确」的结论）。
**凡是要写进文档的结论，判分脚本先当闸审一遍。**
