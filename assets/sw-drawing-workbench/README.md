# SW工作台（sw-drawing-workbench）

> **工作台名称：SW工作台。** 流程的唯一真源是
> [`references/workflow.md`](references/workflow.md)——八个工位（W0 定名 → W7 交付），
> 每道工位都有出口闸。改流程先改那边。

把自然语言设计方案编译成**确定性的构建配方**（JSON），由 comtypes 早绑定直接调用
SolidWorks 2024 的 `IAssemblyDoc` 完成装配，再用八道互不相干的验证门禁 + 整机包络闸
验证结果，最后以**产品中文名的可编辑 STEP 装配体**交付。

一句话原则：**AI 负责把规则翻译成参数，几何动作全部收敛在 `sw_native.py` 这一层。**

四条不可跳过的硬规矩（都是真机事故换来的）：

1. **建模前必须联网查规格**，每个零件都要在合同里交代 `spec_source`；
2. **形状必须声明取形通道**——`shape_source` 走 W3 哪条通道、带什么证据，见下 §6.5
   （尺寸真 ≠ 形状真：真机机箱每件尺寸都查过、主板/电源还是全长方体，闸 121 拦这个）；
3. **可容纳类装配体必须声明整机包络与必装项** `envelope`——装配自洽不等于装得下；
4. **交付必须是叫产品名的可编辑 STEP**，不是 `assembly_v5.SLDASM`，也不是 STL。

> **不使用 VBA 宏。** 本机 SW2024 宏引擎整段失效（`RunMacro` 对任意 `.swb` 恒返回
> `False`、日志一行不写，而 COM 查询全部正常，见 `references/sw2024_api_quirks.md` §26）。
> v1.6.3 已移除整条宏链路及其依赖功能（爆炸视图、T-1 `stage`），
> 归档在 `_archive/v1.6.3_vba_path_removed/`。

---

## 1. 安装

```bash
# 方式一：命令行安装
DSH 插件：已安装在 ~/.dsh/skills/sw-drawing-workbench

# 方式二：手动放入用户技能目录
cp -r sw-drawing-workbench ~/.dsh/skills/
```

确认加载：

```bash
DeepSeek Harness 可用技能列表中出现 sw-drawing-workbench，工作台显示名称为 SW工作台
```

## 2. 环境依赖

| 组件 | 要求 | 必需性 |
|---|---|---|
| Windows | 10/11 x64 | 必需 |
| SolidWorks | **2024** | 必需（执行层） |
| DeepSeek Harness | DSH skills 加载 | 必需 |
| Python | ≥ 3.8（推荐 3.12/3.13） | 必需 |
| pyyaml | 最新稳定版 | 必需 |
| trimesh + numpy | 最新稳定版 | 必需（第一重验证） |
| pywin32 | 最新稳定版 | 配合构型校验（`verify_mate_geometry.py`）与宿主探测需要 |
| comtypes | 最新稳定版 | **装配必需**（`sw_native.py` 早绑定 `IAssemblyDoc`） |
| build123d | >=0.9 | **零件锻造**（步骤 2.5）需要；`partforge.py` 硬依赖，缺失退出码 43 |
| opencv-python | 最新稳定版 | **仅图像/照片输入路线**需要（`image2part.py` 硬依赖，缺则退出码 42） |
| pillow | 最新稳定版 | **仅图像/照片输入路线**需要（DPI 估算 / 尺寸 OCR） |
| scipy 或 networkx | 最新稳定版 | 可选；装了 trimesh 的 `split()` 更快，没装则自动退回内置并查集 |

安装依赖：

```bash
# 文字方案路线（默认）
python -m pip install pyyaml trimesh numpy comtypes pywin32

# 图像/照片输入路线，再补
python -m pip install opencv-python pillow
```

> ⚠️ **务必用 `python -m pip`，不要用裸 `pip`**：本机 `pip` 可能指向系统 Python 3.12，
> 而 DSH 副本默认跑在本机 Python 3.12 上。用错会把包装进另一个解释器，
> 表现为「pip 报安装成功，但 import 仍然失败」。

> DeepSeek Harness 的 Python 脚本受会话工作区与沙箱权限限制。所有脚本随技能包分发，
> 运行时**不**向白名单外路径写文件，也不要在运行时 `pip install`。

## 3. 关于 MCP

本技能的**默认执行路径不依赖任何 MCP**：
- 执行层走 comtypes 直调 SolidWorks COM API，不需要外部服务
- 如果将来要接可选的外部 MCP（比如封装 trimesh 的验证服务）：
  1. 在 `~/.dsh/mcp.json` 的 `mcpServers` 中**合并**写入配置，别覆盖已有条目
  2. 到 DeepSeek Harness 插件/MCP 配置页面**手动点「信任」**才会启动进程
  3. MCP 不可用时，技能必须仍能靠本地 `scripts/` 跑完闭环

## 4. SolidWorks 2024 侧配置

1. **装配体模板**：无需在合同里指定。构建器直接用 SW 用户偏好 `swDefaultTemplateAssembly` 新建装配体（旧版合同里的模板字段已于 v1.6.8 从 SCHEMA 删除，写了会被 `CONTRACT_SCHEMA_INVALID` 拒绝）。
2. **后台执行**：SolidWorks 设为可见但非前台，COM 才能正常操作文档又不抢焦点。
3. 宏安全性设置与本技能无关——本技能不执行任何宏。

## 5. 快速开始

```bash
cd ~/.dsh/skills/sw-drawing-workbench
R=C:/cad/run/asm-001

# W0/W1（在写合同之前，不是画完之后）：定名 + 联网查规格
#   job.name 用产品中文名（"电脑机箱"），deliverable.formats 必须含 step；
#   每个零件都要写 spec_source（联网类留 url/query）；里面要装东西的
#   （机箱/机架/箱体）还要写 envelope.holds 必装项清单。闸：11 / 12 / 14 / 15。

# 0) 探测宿主（装没装、COM 依赖在不在）
python scripts/sw_native.py --probe

# 1) 合同
python scripts/validate_contract.py $R/cad_job.yaml

# 2) IR 编译（解析 semantic_ref）
python scripts/compile_ir.py $R/cad_job.yaml \
       $R/feature_graph.json --out $R/feature_graph.resolved.json

# 3) 配方（合同 + resolved IR -> vba_recipe.json）
python scripts/generate_recipe.py $R/cad_job.yaml \
       $R/feature_graph.resolved.json --out-dir $R

# 4) 装配（不用宏，comtypes 直调；退出码 80-89）
python scripts/build_assembly.py $R/vba_recipe.json \
       --out $R/assembly.SLDASM --log-dir $R/logs

# 5) 补齐几何证据（步骤 5 的输入）
python scripts/export_stl.py $R/assembly.SLDASM $R/export/assembly.stl \
       --mass-props $R/logs/mass_properties.json
python scripts/probe_interference.py $R/assembly.SLDASM $R/cad_job.yaml \
       --log $R/logs/interference.log

# 6) 验证门禁（身份/mesh/干涉/配合构型/能动性；不传 --report 会自动落到
#    $R/review/<规范名>.json。结构取证/散落检测/目视见 7 / 7.4 / 7.5）
python scripts/validate_assembly_tree.py $R/assembly.SLDASM $R/cad_job.yaml --log $R/logs/vba_exec.log
python scripts/validate_mesh.py $R/export/assembly.stl $R/cad_job.yaml \
       --baseline $R/logs/mass_properties.json
python scripts/validate_interference.py $R/assembly.SLDASM $R/cad_job.yaml \
       --log $R/logs/interference.log
python scripts/verify_mate_geometry.py $R/assembly.SLDASM $R/cad_job.yaml
python scripts/check_dof.py $R/assembly.SLDASM $R/cad_job.yaml \
       --out-dir $R/review/dof
# 7) 结构取证闸：拿取证声明的零件清单按**数量**比对装配体实际组件，
#    再把带 check 的关键尺寸拿 STL 实测值兑现（28/29/30）。
#    其余门禁验证的都是"装配是否自洽"，只有这道问"是不是那个东西"。
python scripts/verify_structure.py $R/assembly.SLDASM $R/cad_job.yaml

# 7.5) 目视验收：出三视图 PNG（有参考图就并排拼上），然后**真的看一遍**。
#      渲染不判对错，但没有图 = 从头到尾没人看过这个东西。
python scripts/render_preview.py $R/export/assembly.stl \
       --reference <参考图> --out $R/review/preview.png
# 看完必须落签认，再由独立判官复核（出图 ≠ 看图 ≠ 签认，三步走）
python scripts/visual_signoff.py --sign $R --reviewer "human:<你>" \
       --verdict pass --finding "<看到了什么>"
python scripts/verify_visual.py $R

# W6) 整机包络复核：装得下吗？该有的件都有吗？比例自洽吗？（闸 72 / 98）
python scripts/check_envelope.py $R/cad_job.yaml \
       --stl $R/export/assembly.stl --components $R/components_bbox.json

# 8) 报告（取证 verified 时缺 preview.png 直接 FAILED）
python scripts/assemble_report.py $R --contract $R/cad_job.yaml

# W7) 交付：产品中文名的可编辑 STEP 装配体（AP214）+ 逐零件 STEP
python scripts/export_step.py $R/assembly.SLDASM --from-contract $R/cad_job.yaml \
       --out-dir C:/cad/deliver --also-native --parts-dir C:/cad/deliver/零件 \
       --report $R/review/step_export.json

# 元闸门（离线、约数分钟；新增合同字段或判定阈值后必跑）
python scripts/check_wiring.py --strict    # 合同无哑字段（写了不生效）
python scripts/check_thresholds.py         # 判定阈值均已登记"为什么是通则"
```

证据文件名是**硬契约**（`assemble_report.py` 按固定名字读）：`review/` 下依次是
`assembly_tree.json` / `mesh_assertions.json` / `interference.json` /
`mate_geometry.json` / `dof_probe.json` / `structure.json`。探针的 `interference_probe.json` 独立
存放 —— 与门禁同名会互相覆盖，报告读到没有 `status` 的那份会报假失败。
日志同理：构建日志 `logs/vba_exec.log` 归身份门禁，`logs/interference.log`
归干涉门禁，指错会报 `INTERFERENCE_RESULT_MISSING(17)`。

## 6. 目录结构

```
sw2024-assembly-automation/
├── SKILL.md                      # 必需：触发条件、步骤、边界、失败分支
├── config.yaml                   # 元数据、依赖、策略
├── scripts/
│   ├── validate_contract.py      # 合同 schema 校验 + 指纹
│   ├── image2part.py             # 图像/照片 -> 标准件规格（步骤 0，可选路线）
│   ├── compile_ir.py             # IR 校验 + Reference Resolver
│   ├── partforge.py              # 参数化「真实外形」零件锻造（步骤 2.5）
│   ├── partlib.py                # 用户本地模型库：搜索/取用/缩放（T0 优先源）
│   ├── webshape.py               # 网络取形：零件图片 -> 形貌指纹（T2）
│   ├── step2sldprt.py            # STEP -> SLDPRT 批量转换（SW COM）
│   ├── validate_recipe.py        # 配方 JSON schema 门禁
│   ├── generate_recipe.py        # 配方生成（合同 + IR -> vba_recipe.json）
│   ├── sw_math.py                # MathTransform 构造（手工 IDispatch::Invoke 传 SAFEARRAY）
│   ├── sw_native.py              # 原生装配层（IAssemblyDoc 全部原语 + --probe）
│   ├── build_assembly.py         # 构建器：配方 -> 装配体（退出码 80-89）
│   ├── dof_judge.py              # 能动性**纯判定**库（五分支离线夹具）
│   ├── check_dof.py              # 能动性执行器（原生驱动 + 读位姿）
│   ├── export_stl.py             # STL 导出 + 质量属性称重（退出码 90-92）
│   ├── probe_interference.py     # 干涉检测日志生产者（退出码 96-97）
│   ├── validate_mesh.py          # trimesh 外部几何断言
│   ├── validate_interference.py  # 干涉判定（唯一裁判）
│   ├── validate_assembly_tree.py # 装配体身份门禁（真实装配体 vs 复合体）
│   ├── verify_mate_geometry.py   # 配合构型校验（孔位三重量）
│   ├── verify_structure.py       # 结构取证闸：取证零件清单 + 关键尺寸兑现（24-30）
│   ├── render_preview.py         # 三视图渲染：STL -> preview.png（93-94）
│   ├── check_wiring.py           # 元闸：合同字段接线扫描（哑字段，12-15）
│   ├── check_thresholds.py       # 元闸：判据常量审计（用例反推，20-23）
│   ├── assemble_report.py        # 汇总 -> review_report.json
│   └── selftest.py               # 离线自检（不需要 SW）
├── references/                   # 字段/API 参考
├── assets/
│   ├── contract_template.yaml
│   ├── ir_template.json
│   └── sample_job/               # 离线夹具 + three_parts/（三零件真机回归）
├── _archive/                     # 历史快照（v1.6.3 起含整条 VBA 链路）
└── README.md
```

> 设计文档 §2.2 说「拆成七个 Python 文件」，但 §1.3 原则四又要求 `validate_recipe.py`。
> 两条冲突，本实现以原则四为准，多拆一个 `validate_recipe.py` 作为配方门禁。

## 6.5 零件锻造：真实外形，不是块状体（步骤 2.5）

> `generate_recipe.py` **只做 AddComponent5 插入**，不造零件。零件必须先锻造出来，
> 否则真实作业只能临场写几行 `Box`/`Cylinder`，于是所有零件都变成块状体。

### 取形通道（自上而下，能上就上）

> 完整五级序列 **T-1 SW Toolbox → T0 用户本地模型库 → T1 → T2 → T3**
> 见 SKILL.md 2.5.1 与 `references/workflow.md` W3（标准件必先走 T-1，
> 非标准件每次必先查用户自己的模型库）。本表只列锻造引擎相关的后三级：

| 级别 | 做法 | 真实性 |
|---|---|---|
| T1 在线模型库 | 用厂商/公共库现成 STEP（TraceParts、3DContentCentral、厂商样本） | ★★★ |
| T2 网络取形校准 | WebSearch 找真实图片 → `webshape.py` 取形 → 校准原型参数 | ★★ |
| T3 本地原型库 | `partforge.py forge --type <原型> --spec <规格>` | ★ |

### 一条命令锻造

```bash
python scripts/partforge.py list                       # 看当前全部原型（41 个，含 PC 机零件/散热器/显卡/铜柱）
python scripts/partforge.py forge --type hex_bolt --spec M8x40 --out bolt.step
python scripts/partforge.py forge --type deep_groove_bearing --spec 6204 --out 6204.step
# 需要相对运动的物体必须用**分体**原型（整体原型插进去是焊死的）:
python scripts/partforge.py forge --type bearing_outer_ring --spec 6204 --out 外圈.step
python scripts/partforge.py forge --type bearing_inner_ring --spec 6204 --out 内圈.step
python scripts/partforge.py forge --type bearing_ball      --spec 6204 --out 滚珠.step
python scripts/partforge.py batch --plan parts_plan.json --out-dir parts --json mf.json
python scripts/step2sldprt.py --in-dir parts --out-dir C:/cad/source   # STEP -> SLDPRT
```

中文零件名可直接用：`--type 齿轮 --spec "m2 z20"`（`ALIASES` 收录 100+ 条中文别名，
含 PC 机零件「主板 / 电源 / 机箱风扇」——注意「主板托板」走安装底板、不会被「主板」误路由）。
轴承/气缸/齿轮-轴这类内部有相对运动的物体，**整体原型（如 `deep_groove_bearing`）
熔接成一体，插进装配体后内外圈焊死**——要用上面的分体原型，见 SKILL.md 2.5.1c。

### 真实外形判据（见 references/part_archetypes.md）

一个零件要至少命中 2 类特征：工艺倒角/圆角、功能性沟槽、真实牙型/齿形、
标准减重结构、装配接口、分体构造。

manifest 里 `face_count` / `edge_count` 是可量化的「反块状体」指标——
**光 Box 只有 6 面 12 边**；真实零件必然远高于此（实测：直齿轮 365 面、链轮 195 面）。

### 取形通道与合同声明（v1.8.3 硬闸）

零件锻造完后，**形状来源必须写进合同** `components[].shape_source`——
闸 121 `CONTRACT_SHAPE_UNSOURCED` 会在合同层拦下「尺寸查了、形状没出处」的零件：
检索类来源的零件必须声明走 W3 哪条通道（toolbox_local / local_library /
online_model / webshape_forge / partforge / derived_geometry），并带通道专属证据
（partforge→forge_type+spec，且 forge_type 必须真的在原型表里；
derived_geometry→derived_from，真实硬件近似时还要 fallback_reason；
`design_brief` 写了判死）。详见 SKILL「四条不可跳过的硬规矩」与 workflow W2。

manifest 里 `face_count` / `edge_count` 是可量化的「反块状体」指标——
**光 Box 只有 6 面 12 边**；真实零件必然远高于此（实测：直齿轮 365 面、链轮 195 面）。

### 螺纹档位（manifest 如实记录实际采用值）

| 档位 | 做法 | 适用 |
|---|---|---|
| `revolved`（默认） | 60° 锯齿轴向剖面回转一次，牙型/牙距/牙高全真，牙是环状非螺旋 | 通用，1 次回转，最稳 |
| `helix` | 真螺旋扫掠（失败自动回退 `revolved` 并记录原因） | 需要螺旋升角可见时 |
| `cosmetic` / `none` | 光杆（+端部倒角） | 大规格批量 |

## 7. 错误码表

| 退出码 | 错误码 | 来源 |
|---|---|---|
| 0 | `CONTRACT_VALID` / `IR_OK` / `RECIPE_OK` / `MESH_ASSERTIONS_PASSED` / `INTERFERENCE_OK` | 各脚本成功 |
| 2 | `CONTRACT_SCHEMA_INVALID` | validate_contract.py |
| 3 | `CONTRACT_UNKNOWN_VALUE_FORBIDDEN` | validate_contract.py |
| 4 | `CONTRACT_SOURCE_MISSING` | validate_contract.py |
| 5 | `CONTRACT_DEP_MISSING` | 依赖缺失 |
| 6 | `IR_SEMANTIC_REF_UNRESOLVED` | compile_ir.py |
| 7 | `IR_SCHEMA_INVALID` | compile_ir.py |
| 8 | `IR_CONTRACT_MISMATCH` | compile_ir.py |
| 9 | `RECIPE_SCHEMA_INVALID` | validate_recipe.py / generate_recipe.py |
| 10 | `RECIPE_IR_JOB_MISMATCH` | generate_recipe.py（IR 与合同不是同一个 job） |
| 11 | `CONTRACT_EVIDENCE_MISSING` | validate_contract.py（缺结构取证 / part_list 空 / 空豁免） |
| 16 | `INTERFERENCE_EXCEEDED` | validate_interference.py |
| 24 | `STRUCTURE_MISMATCH` | verify_structure.py（取证声明的零件在装配体里缺失或数量不足） |
| 28 | `STRUCTURE_DIM_MISMATCH` | verify_structure.py（关键尺寸被实测值否掉：画错了） |
| 29 | `STRUCTURE_DIM_UNCHECKED` | verify_structure.py（写了关键尺寸，但一条都没声明 `check`） |
| 36 | `STRUCTURE_REF_MISSING` | verify_structure.py（`reference_image` 指向的文件不存在） |
| 12 | `WIRING_DUMB_FIELD` | check_wiring.py --strict（合同有字段无人读） |
| 20 | `THRESHOLD_UNREGISTERED` | check_thresholds.py（判定阈值未登记"为什么是通则"） |
| 121 | `CONTRACT_SHAPE_UNSOURCED` | validate_contract.py（**形状来源通道闸**：尺寸是检索来的零件没声明形状走 W3 哪条通道 / 通道专属证据空填 / `design_brief`（自述临场方块）/ `forge_type` 不在 partforge 原型表里） |
| 122 | `CONTRACT_SHAPE_FALLBACK_UNPROVEN` | validate_contract.py（**弃真形状的取证闸**：真实硬件降级成 `derived_geometry` 只有 `fallback_reason` 一句话，没有 `probes` 逐通道查无记录；或 `probes` 缺 T-1/T0/T3；或返回 `found`/`found_but_skipped`＝有原型没做） |
| 123 | `CONTRACT_SHAPE_AUDIT_MISSING` | validate_contract.py（**建模前缺口盘点闸**：有真实硬件却没有 `evidence.shape_audit`，或盘点表与零件表对不上／真硬件漏判／`basis` 空——逐件声明通道 ≠ 开工前盘过） |
| 124 | `CONTRACT_SHAPE_UNDELIVERED` | validate_shape_faces.py（**形态兑现闸**：合同 `shape_source.min_faces` 承诺至少 N 面，W5 用零件 STEP 实测面数对账，实测 < 承诺即拒；缺 STEP／读不出面数／`derived_geometry` 没声明 `min_faces` 也拒——对不了账不能算通过） |
| 17 | `INTERFERENCE_RESULT_MISSING` | validate_interference.py |
| 18 | `REPORT_ASSEMBLY_FAILED` | assemble_report.py |
| 19 | `REPORT_FAILED` | assemble_report.py |
| 22 | `ASSEMBLY_TREE_MISMATCH` | validate_assembly_tree.py |
| 23 | `ASSEMBLY_TREE_MISSING` | validate_assembly_tree.py |
| 30 | `MESH_NOT_WATERTIGHT` | validate_mesh.py |
| 31 | `VOLUME_OUT_OF_TOLERANCE` | validate_mesh.py |
| 32 | `BBOX_OUT_OF_TOLERANCE` | validate_mesh.py |
| 33 | `BODY_COUNT_MISMATCH` | validate_mesh.py |
| 34 | `MESH_BASELINE_UNKNOWN` | validate_mesh.py |
| 35 | `MESH_DEP_MISSING` | validate_mesh.py |
| 40 | `IMAGE_NOT_FOUND` | image2part.py |
| 41 | `IMAGE2PART` | image2part.py |
| 42 | `IMAGE2PART_DEP_MISSING` | image2part.py |
| 43 | `PARTFORGE_DEP_MISSING` | partforge.py（build123d 未装） |
| 44 | `PARTFORGE_UNKNOWN_TYPE` | partforge.py |
| 45 | `PARTFORGE_BUILD_FAILED` | partforge.py（几何不成立，如弹簧线径越界） |
| 46 | `PARTFORGE_BAD_SPEC` | partforge.py |
| 47 | `WEBSHAPE_DEP_MISSING` | webshape.py |
| 48 | `WEBSHAPE_BAD_IMAGE` | webshape.py（图片无轮廓） |
| 49 | `WEBSHAPE_FETCH_FAILED` | webshape.py（下载失败，降级本地原型） |
| 50 | `SW_COM_MISSING` | step2sldprt.py（pywin32 未装） |
| 51 | `SW_HOST_NOT_FOUND` | step2sldprt.py |
| 52 | `STEP_CONVERT_FAILED` | step2sldprt.py |
| 53 | `PARTLIB_SCALE_UNSUPPORTED` | partlib.py（x_b/catpart 等不支持缩放） |
| 54 | `PARTLIB_SCALE_FAILED` | partlib.py |
| 55 | `PARTLIB_FILE_NOT_FOUND` | partlib.py |
| 56 | `PARTLIB_INDEX_MISSING` | partlib.py（先 rebuild 重建索引） |
| 57 | `PARTLIB_DEP_MISSING` | partlib.py（pywin32 / build123d） |
| 58 | `CLI_USAGE` | 各 CLI 脚本（用法错误统一 58：argparse 经 `logio.parse_cli` 重映射原生 `SystemExit(2)`；手工解析脚本 `return logio.EXIT_CLI_USAGE`，防与码 2 撞号） |
| 59 | `TOOLBOX_NOT_FOUND` | toolbox.py（找不到本机 Toolbox 库，确认 `C:\SOLIDWORKS Data\browser\GB`） |
| 60 | `TOOLBOX_PART_NOT_FOUND` | toolbox.py（主件/检索无命中，回落 T0/T3） |
| 61 | `TOOLBOX_CONFIG_NOT_GENERATED` | toolbox.py（主件缺规格配置，按 `doctor` 引导一次性批量生成） |
| 62 | `TOOLBOX_COM_FAILED` | toolbox.py（COM 连接/执行失败，先跑 `sw_native.py --probe`） |
| 64 | `TOOLBOX_BAD_SPEC` | toolbox.py（规格非法/超出 GB/T 5782 表） |
| 70 | `MATE_GEOMETRY_MISMATCH` | verify_mate_geometry.py（孔面实际位置与合同 `CYL:..@x,y,z` 偏差超限） |
| 71 | `NO_CYL_TARGETS` | verify_mate_geometry.py（合同里没有可校验的 `CYL` 目标；**不判失败**，仍落盘 `status=NO_CYL_TARGETS` 报告，验收报告记入 known_issues） |
| 72 | `MATE_GEOMETRY_OPEN_FAILED` | verify_mate_geometry.py（装配体打不开/被占用） |
| 73 | `MATE_GEOMETRY_COMPONENT_NOT_FOUND` | verify_mate_geometry.py（合同组件在实例里找不到） |
| 75 | `DOF_NO_TRANSMIT` | check_dof.py（驱动件动了、没人跟动 → 锁死或配合失效） |
| 76 | `DOF_NO_RESPONSE` / `DOF_SOLVE_UNSTABLE` | check_dof.py（前者驱动无响应；后者 0° 对照组自己就在飘 → 配合欠约束） |
| 77 | `DOF_DRIVER_FIXED` | check_dof.py（驱动件被设成固定件，合同配错） |
| 78 | `DOF_NO_PARAM` | check_dof.py（合同未声明 `acceptance.dof_probe`，不判失败但要注明"能动性未验证"） |
| 79 | `DOF_EXEC_FAILED` | check_dof.py（探针未执行/无位姿快照） |
| 80 | `NATIVE_CONNECT_FAILED` | build_assembly.py（连不上 SW） |
| 81 | `NATIVE_NEWDOC_FAILED` | build_assembly.py（建不了装配体/模板缺失） |
| 82 | `NATIVE_COMPONENT_FAILED` | build_assembly.py（组件插入三级回退全失败） |
| 83 | `NATIVE_PLACEMENT_FAILED` | build_assembly.py（位姿未落位） |
| 84 | `NATIVE_MATE_FAILED` | build_assembly.py（配合未建立：实体没选中 / AddMate5 返回 None） |
| 85 | `NATIVE_SAVE_FAILED` | build_assembly.py（落盘未生效**或回读内容与本次构建不符**——含终局 `SAVED_VERIFY` 不一致） |
| 86 | `NATIVE_RECIPE_INVALID` | build_assembly.py（配方/参数非法） |
| 87 | `NATIVE_HOST_CRASHED` | build_assembly.py（配合阶段 SW 进程消失，`0xc0000374` 堆损坏一类） |
| 90 | `EXPORT_OPEN_FAILED` | export_stl.py（装配体打不开/连不上 SW） |
| 91 | `EXPORT_SAVE_FAILED` | export_stl.py（Extension.SaveAs / SaveAs3 都没生成文件） |
| 92 | `EXPORT_STL_INVALID` | export_stl.py（文件生成了但三角面数为 0 / 太小 / 无组件） |
| 93 | `PREVIEW_BLANK` | render_preview.py（图里几乎没东西，STL 可能是空壳） |
| 94 | `STL_MISSING` | render_preview.py（STL 不存在或读不进） |
| 96 | `INTERFERENCE_OPEN_FAILED` | probe_interference.py（装配体打不开） |
| 97 | `INTERFERENCE_DETECT_FAILED` | probe_interference.py（检测接口调用失败，**未写日志行** → 下游报 17，fail-closed） |

> **90-99 号段归"原生几何证据生产者"**。注意 `probe_interference.py`
> **不判有没有干涉**（它退出 0 只代表"算完了、日志写了"）——
> 判定权唯属 `validate_interference.py`（16/17）。一门手艺两个裁判，迟早互相打脸。

> **号段纪律**：退出码是全局约定，2/3/4/11 归 `CONTRACT_*`、30-35 归 `MESH_*`、
> 12-15 归字段接线扫描、**20-23 归判据常量审计**、**24-30 归结构取证闸（24 缺件 / 25 无取证 / 26 COM / 27 豁免 / 28 尺寸不符 / 29 尺寸未兑现 / 30 参考图缺失）**、
> 40-42 归 `IMAGE*`、50-57 归 SW/partlib、58 归 CLI 用法错误、59-65 归 `TOOLBOX_*`、
> 70-79 归配合与能动性验证、**80-89 归原生构建（`build_assembly.py`）**、
> **90-99 归原生几何证据生产者**（`export_stl.py` 90-92 / `render_preview.py` 93-94 /
> `probe_interference.py` 96-97）、**118-120 归干涉对照分类器、121-129 归
> `CONTRACT_SHAPE_*`（121 形状来源闸）、130-134 归目视判官**。
> `check_dof.py` 沿用 70-79：它与 `check_dof.py` 是**同一个门禁**的两种驱动
> 实现，结论码必须一致，否则报告与退出码会互相打脸。
> 新增脚本**必须申请独立号段**，禁止复用，否则调用方会把「图像没找到」误判成「合同 schema 错」。
> 反例就在历史版本：`SW_MACRO_ENGINE_BLOCKED` 一度想用 16，而 16 已被
> `INTERFERENCE_EXCEEDED` 占用——**先查这张表再定码**。
> argparse 的默认退出码 2 **不属于任何业务号段**——所有 argparse 脚本必须经
> `logio.parse_cli` 取参，用法错误一律映射为 58。

## 8. 测试

### 离线自检（不需要 SolidWorks）

<!-- selftest-profiles: PIL+trimesh=116 PIL+build123d+trimesh=139 PIL+build123d+comtypes+trimesh=139 PIL+comtypes+trimesh=122 -->

**用例数不是常数，是本机可选依赖的函数。** 缺 `opencv-python` / `build123d` /
`comtypes` 时，对应用例被跳过，总数就会变。上表按「依赖组合 → 用例数」登记，
自检里的文档闸只对**当前**组合断言；遇到没登记的组合，它会明确报「未登记」，
而不是给出一个看着像漂移的红。

| 依赖组合 | 用例数 | 说明 |
|---|---|---|
| `PIL+trimesh` | 116 | 本机日常档（缺 cv2 / build123d / comtypes）。v1.8.0 起含 3 条逐零件规格来源闸用例；v1.8.1 起含 5 条交付物闸/命名闸用例；v1.8.2 起含 9 条整机包络闸用例（[1d] 段）；v1.8.3 起含 6 条形状来源通道闸用例（14b-2b 段——纯合同层，两种组合都计入）；v1.8.3.7 起含 3 条 `min_faces` 声明闸用例（14b-2e 段，纯合同层）；4 条实测对账用例需 build123d，本档 SKIP。⚠️ 本档未复跑，数字按同构推算 |
| `PIL+build123d+trimesh` | 139 | 有 build123d 无 comtypes（跳过 SW COM 相关用例）。v1.8.3.2 起含散热器/显卡 2 个锻造原型（并入 [7] 段 PC 原型列表）+ 1 条中文别名路由用例；v1.8.3.4 起加 6 条取证/盘点闸用例（14b-2c / 14b-2d 段）；v1.8.3.7 起加 7 条形态兑现闸用例（14b-2e 段：3 条合同层 + 4 条实测对账）。**本机 2026-11-02 实测 139** |
| `PIL+build123d+comtypes+trimesh` | 139 | 本机全装档（缺 cv2 → T2 网络取形 6 条用例跳过）。v1.8.3.4 起含 6 条形状来源通道闸用例（14b-2b）+ 6 条取证/盘点闸用例（14b-2c 段 4 条 122、14b-2d 段 2 条 123）+ v1.8.3.7 的 7 条形态兑现闸（14b-2e）+ 3 条 PC 原型锻造用例（[7] 段）。⚠️ 无 comtypes 档本轮未复跑，数字按同构推算 |
| 全依赖（含 cv2） | 未登记 | 装齐后请实测并补进本表，别照抄旧数字 |

```bash
python scripts/selftest.py
```

覆盖：合同正向 + 未知值/未知字段/已移除字段三个负向、IR 解析正向 +
未解析引用/硬编码坐标两个负向、配方生成与 schema 门禁、装配体身份门禁
（命名组件树正向 + COMPOUND 复合体 / 无组件清单两个负向）、干涉判定四个用例、
trimesh 四门禁 + 不水密 STL 的负向，image2part 四个用例、
partforge 原型锻造用例（12 条：标准件几何对账、PC 机零件批次、
风扇档位级联不得静默回落 120、中文别名锻造不得丢注册项）、
T-1 Toolbox 解析与已移除子命令、
第 9 组 COM 纪律与验证门禁（`sw_com --selftest` 的列主序/单位/面箱断言、
`sw_math` 手搓 SAFEARRAY 封送、`sw_native` 的列主序指纹/枚举形态/路径分隔符、
`build_assembly --selftest` 的实体声明解析 + 配合计数 + **终局门禁负向控制**、
`dof_judge --selftest` 的五分支判定），v1.6.11 修复回归段（假失败族：
71 弃权落盘 / 弃权进 known_issues / 指纹重算对账 / 证据锚点兜底；
静默错建族：quantity>1 多重集、表外配合类型判死、基名句柄解析、
CYL 寻址点解析），以及负向断言：
旋转块按行主序写即镜像 bug、驱动件不动时判定不得放行、
**技能目录里不得残留指向已归档脚本的活引用**。

> 第 9 组的意义：`sw_com` 和 `check_dof` 承载的是"会给错结论"的那类逻辑，
> 必须能在**不开 SolidWorks** 的情况下被反复验证。正例（`DOF_OK` 放行）在夹具里，
> 负例（锁死/坍塌/无响应）也在夹具里——两头都有证据，才敢说这是门禁。

> 关于「终局门禁负向控制」：`verify_saved()` 会在离线夹具里被喂一个假的
> `OpenDoc6`（必然打不开），断言它返回 `False` 而不是 `True`。没有这一条，
> 明天有人把 `return ok` 改成 `return True`，自检照样全绿。
> 同一个道理也促使它**打开副本而不是原路径**——对原路径调 `OpenDoc6`，
> SW 会把内存里那份直接还回来，门禁就变成了恒真。

### 原生链路的证据生产者（宏引擎坏掉时几何门禁靠它们）

`validate_mesh` / `validate_interference` 只吃**证据**，而证据原先全由宏产出。
宏死了要补三个生产者：

```bash
# 1) STL + 体积基线（同一次 SW 会话做完，别为称重再连一次）
python scripts/export_stl.py <装配体.SLDASM> <export/assembly.stl> \
       --mass-props logs/mass_properties.json
# 2) 干涉检测（写 INTERFERENCE_COUNT=... 进日志，判不判由门禁说）
python scripts/probe_interference.py <装配体.SLDASM> <合同.yaml> \
       --log logs/interference.log
# 3) 然后照原样跑门禁（--report 可省，会自动落到 review/ 的规范文件名）
python scripts/validate_mesh.py export/assembly.stl 合同.yaml --baseline logs/mass_properties.json
python scripts/validate_interference.py 装配体.SLDASM 合同.yaml --log logs/interference.log
```

> `INTERFERENCE_COUNT=0` 必须做**阳性对照**才有意义：把两个零件叠到同一处，
> 确认检测器能报出 `count>0`。否则"0 干涉"和"检测器没跑"在日志里长得一模一样。

> 第 6 段依赖 opencv-python；**未安装时是 SKIP 而不是 FAIL**（不计入通过数），
> 避免把"依赖没装"误报成"技能有病"。

也可以手工逐步跑：
python scripts/validate_contract.py assets/sample_job/cad_job.yaml --skip-source-check
python scripts/compile_ir.py assets/sample_job/cad_job.yaml \
       assets/sample_job/feature_graph.json --out /tmp/fg.resolved.json
python scripts/generate_recipe.py assets/sample_job/cad_job.yaml /tmp/fg.resolved.json \
       --out-dir /tmp/run-sample
python scripts/validate_recipe.py /tmp/run-sample/vba_recipe.json
```

### 负向测试（必做）

- 一个**故意不水密**的 STL → `validate_mesh.py` 必须返回 `MESH_NOT_WATERTIGHT`
- 一个体积偏差超限的 STL → 必须返回 `VOLUME_OUT_OF_TOLERANCE`
- 如果负向用例"通过"了，说明断言逻辑本身失效，先修断言再谈别的

### 真机回归（必须有 SW2024）

- `AddComponent5` 正常返回时不回退到 `AddComponent4`
- `AddComponent5` 返回 `Nothing` 时回退成功
- 轻化组件场景下 `ResolveAllLightWeightComponents` 后 `GetModelDoc2()` 不再为 `Nothing`
- 50+ 组件装配体的干涉检查性能基线（快速判定 / 精确体积两段耗时）

## 9. 已知限制（别装看不见）

1. **宿主探测**已覆盖两种安装方式：标准 `Setup` 键 + 自定义路径的 CLSID 注册
   （如装在 F 盘的 SW）。`sw_native.py --probe` 返回 `SW_HOST_OK` 只说明"探测到
   安装 + COM 依赖可用"，不代表 COM 一定连得上。
2. **`AddComponent5` 的 X/Y/Z 单位**需在真机上校准一次（见 `references/sw2024_api_quirks.md` §9）。
4. **配合实体名必须人工/从特征树给出**。技能拒绝猜测面名——猜错的配合会静默通过，
   那比报错危险得多。
5. **爆炸视图与多视图预览不支持**：两者实现都在 VBA 宏里，本机宏引擎失效后
   一并移除。需要在 SW 界面手工做。
6. **图像路线的尺寸精度完全取决于 DPI**：不给 `--dpi` 时走启发式估算
   （假设最大特征约 100mm 占图像对角线 10%），只够定性、不够出图。
   要拿识别尺寸当合同初值，**必须显式给 `--dpi` 或用标注 OCR 定标**，
   否则量出来的毫米数没有工程意义。
9. **标准件库 13 条标准号已全部核实**（`standard_verified` 全绿，依据 std.samr.gov.cn）。
   历轮订正 13 条（v1.4.1：轴承 → GB/T 276-2013、开槽圆柱头螺钉 → GB/T 65-2016、
   链轮 → GB/T 1243-2024、齿轮 → GB/T 1357-2008；v1.4.2：螺纹 → GB/T 196-2025（2003 版已废止）、
   V 带轮 → GB/T 10412-2025、平键尺寸 → GB/T 1096-2003；v1.4.3：沉头螺钉 → GB/T 68-2016
   （GB/T 64 系错配）、光轴 → GB/T 1800.1-2020（2009 版已于 2020-11-01 废止））。
   国家标准持续更替，出正式图纸前建议复核时效。

## 10. 打包分发

打包/分享本技能时**必须排除**以下目录（本地备份与隔离产物，不属于技能本体，
`config.yaml` 的 `pack_exclude` 已声明）：

- `_archive/` —— 历轮修改前的脚本备份（约 554 KB）
- `_deprecated_fork/`（如存在）—— 已隔离的陈旧分叉

```bash
# 例：zip 排除打包
cd ~/.dsh/skills
zip -r sw2024-assembly-automation.zip sw2024-assembly-automation \
    -x "sw2024-assembly-automation/_archive/*" \
    -x "sw2024-assembly-automation/_deprecated_fork/*"
```
