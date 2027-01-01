---
name: sw-drawing-workbench
title: "SW工作台"
description: "【工作台名称：SW工作台】将自然语言设计方案自动转化为 SolidWorks 2024 装配体：生成设计合同、Feature Graph IR 和构建配方，通过 comtypes 早绑定直接调用 IAssemblyDoc 完成装配（不经过 VBA 宏），并执行装配体身份门禁（真实零件树，非复合体）+ trimesh 外部断言 + 原生干涉检查 + 配合构型校验 + 机构能动性验证 + 整机包络闸（装得下吗/比例自洽吗），最后以产品中文名的可编辑 STEP 装配体交付。触发场景：用 SolidWorks 做装配体、根据文字生成 SW 装配、SW2024 自动装配、检查是不是真装配体。五级取形：SW Toolbox 标准件直调(T-1) > 用户本地模型库(T0) > 在线模型库(T1) > 网络取形(T2) > 原型锻造(T3)。"
license: MIT
allowed-tools: Read, Write, Edit, ops_bash
triggers: ["用 SolidWorks 2024 生成装配体", "根据这段设计方案自动装配", "文字生成 SW 装配体图纸", "SW2024 自动装配", "SolidWorks 装配体自动化", "检查是不是真装配体"]
metadata:
  workbench_name: "SW工作台"
  version: "2.0.1"
  solidworks_version: "2024"
  execution_path: "native comtypes (no VBA)"
  builder: "scripts/build_assembly.py"
  evidence: "scripts/export_stl.py + scripts/probe_interference.py + scripts/render_preview.py"
  mcp_required: false
---

# SW工作台（SW2024 装配体自动化生成）

> **DeepSeek Harness 接入版（本副本）**
> 根目录：`$SKILL_ROOT`（插件安装目录；DSH 技能详情中的 resourceBase）
> 运行入口：`sw_workbench.py`
> 默认解释器：`python`（优先 `$DSH_SW_PYTHON`，亦可用 `--python` 覆盖）
> 在 DSH 里优先调用：
>
> ```bash
> PY="${DSH_SW_PYTHON:-python}"
> T="${SKILL_ROOT:-<插件资源目录>}"
> "$PY" "$T/sw_workbench.py" probe
> ```
>
> 常用子命令：`probe` / `selftest` / `selftest --full` / `scan <run_dir>` /
> `run <script.py> --args...`。入口会自动固定 `PYTHONUTF8=1`，避免中文 Windows
> 控制台把 `✓` / `↔` 打成 GBK 崩溃。
>
> **V2.1 D3 本地优先零件策略**：每个零件先查询用户已注册的本地模型库；只有找到合适且许可/生命周期允许的候选时才建议复制修改。几何相似度只用于候选排序，接口指纹缺失不得视为匹配，接口明确冲突必须阻断复用建议。默认只使用 VERIFIED 资产；UNVERIFIED 候选必须由用户显式开启检索并经过许可和工程审查。复制修改一律 copy-on-write，禁止覆盖原始模型。没有合适候选时，优先调用已有 PartForge 原型；不支持的形状走 Feature Graph / SolidWorks 原生参数化建模。真实产品默认 L3 工程细节级，禁止用简单 Box/Cylinder 代替真实结构。AI 新生成零件归档后初始状态必须为 UNVERIFIED，只有当前许可证据和工程验证证据齐全才可升级 VERIFIED。TraceParts 等在线目录仅作为用户明确要求品牌/型号/特殊标准件时的可选参考，不是建模主链路。
>
> 零件智能检索 CLI：
> ```bash
> PY="${DSH_SW_PYTHON:-python}"
> T="${SKILL_ROOT:-<插件资源目录>}"
> $PY $T/scripts/part_intelligence.py plan --target-json "<零件需求 JSON>" 
> # 若用户明确允许同时检索未验证候选，再加 --include-unverified
> ```
>
**V2.1 D3-B 本地几何索引与 PartForge 联动**：仅在用户已经注册并完成预览/确认扫描的模型库中，对索引数据库已有的当前版本 STEP/SLDPRT 文件生成几何指纹；不得直接遍历新路径。先校验文件哈希、文件状态和当前 revision，再启动隔离的 CadQuery/OpenCascade 或 SolidWorks 2024 COM worker。STEP/SLDPRT 分析只采集包络、体积、表面积、拓扑、特征树摘要和中性圆柱面提示；圆柱面不得直接等同于孔、螺纹孔或配合接口。几何/接口指纹均保持 UNVERIFIED，不能自动提升资产状态。原始文件不得保存或修改。命令：`$PY $T/scripts/part_intelligence.py index-geometry --format BOTH --limit 100`。STEP 需要可选 CadQuery 环境；SLDPRT 需要 Windows、SolidWorks 2024 和兼容 comtypes。若 worker 缺失或失败，记录为 SKIPPED，不影响其他文件。查看已有 PartForge 原型：`$PY $T/scripts/part_intelligence.py catalog`；建议原型：`$PY $T/scripts/part_intelligence.py classify --name "<零件名称>" --category "<类别>"`。分类结果仅为建议，不得自动锻造；必须先核实规格、接口和尺寸来源。
>
**V2.1 D3-C 原生参数化修改与 PartForge 生成**：
- 首选本地当前 VERIFIED 的原生 SLDPRT；只有用户明确授权修改设计输入、且目标维度已有明确 SolidWorks 标识时，才可执行 copy-on-write 派生。
- 派生前必须确认 source_asset_revision_id、source_file_id、当前 revision、资产 VERIFIED 状态、文件 ACTIVE 状态及文件 SHA-256 与索引一致。仅允许在已注册模型库根目录内创建新文件；不得覆盖或修改源文件。
- 每个尺寸变更必须给出精确维度名（例如 D1@Sketch1）、expected_current_mm、value_mm、min_mm、max_mm，并显式给出 configuration_name；目标配置必须与 SolidWorks 当前活动配置完全一致。仅支持线性长度尺寸（mm），角度/半径/直径/未知类型均失败关闭。缺少工程边界或当前值与基线不符时立即停止，不得猜测尺寸名、默认值或上下限。
- 通过 derive-native 请求 JSON 调用隔离的 SolidWorks 2024 worker。worker 只打开暂存副本，修改命名驱动尺寸，重建、读回尺寸并采集几何指标，再 SaveAs 到新路径。源文件哈希必须在前后保持一致。
- 无适用的原生参数化源模型时，只有在 PartForge 已有原型且规格/参数已确认的情况下，才可调用 forge-native。PartForge 在隔离进程生成 STEP，再由 SolidWorks 2024 导入并另存为 SLDPRT。STEP 导入的 SLDPRT 只有可编辑 B-rep，不得声称保留了 PartForge 原生草图/拉伸特征历史。
- 两条路径产生的新资产一律登记为 UNVERIFIED。几何、接口和标准字段是生成/分析证据，不是强度、寿命、材料、GD&T、配合或标准认证；未经独立工程与许可验证不得升级 VERIFIED。
- 任何失败均不得回退为直接改源文件、覆盖文件、猜测参数或自动放宽边界。命令样例与 JSON 字段见 docs/architecture/V2.1-phase-D3C-design.md。
>
**V2.1 D3-D Feature Graph 与工程验收：**
- Feature Graph 是后续原生零件建模的中间表示（IR），必须使用版本化 schema；节点 ID 稳定且唯一，依赖必须构成 DAG，所有尺寸/角度参数必须显式单位、基线和适用边界，未知操作/参数不得静默忽略。
- 当前离线规划器统一使用 mm/rad；不完整的设计来源、单位、功能接口或工程边界必须进入待澄清/阻断状态，不允许 AI 自行补造关键尺寸。
- 禁止将 Face<1>/Edge<2> 等序号作为持久引用身份。引用重绑定必须结合源文件 Hash、Revision、配置、几何签名、语义角色和邻接证据；AMBIGUOUS/MISSING/INCOMPATIBLE 不得自动执行，UNIQUE_CANDIDATE 也必须人工批准。
- 特征级修改只允许 copy-on-write；必须验证源版本、源 Hash、配置、稳定 Feature Node ID、依赖闭包、参数当前基线及批准范围。未知特征类型、依赖不完整或引用不明确时失败关闭。
- STEP 导出必须显式记录源版本/Hash、配置、单位、导出选项、输出 Hash；Part 21 签名和 Hash 校验只证明文件完整性，不证明几何正确、许可可再分发或工程适用。
- 工程验收必须绑定精确输出 Hash，分别检查几何完整性、功能接口、尺寸公差、材料工艺和许可证据；缺失/过期/失败证据阻断验收。即使评估为 ACCEPTED，也不得自动提升资产 VERIFIED，必须走独立生命周期审批。
- FMEA 的 S/O/D 评分必须来自工程师或经批准的输入；未提供的评分保持 null，不得由 AI 编造 RPN。
- 当前 D3-D 的 CLI 离线命令：
  `part_intelligence.py feature-graph validate --request-json graph.json`
  `part_intelligence.py feature-graph plan --request-json graph.json`
  `part_intelligence.py edit-features-plan --request-json edit.json`
  `part_intelligence.py export-step-plan --request-json export.json`
  `part_intelligence.py acceptance-evaluate --request-json evidence.json`
  `part_intelligence.py fmea-generate --request-json fmea.json`
- Worker 进程通信必须使用版本化 JSON envelope（protocol_version、message_type、request_id、operation、timeout_ms、payload）；请求/响应最大 1 MiB，超时范围 1–600 秒，响应 request_id 必须与请求匹配，FAILED/BLOCKED 必须返回结构化 error。
- Worker 协议响应校验只代表消息格式和关联性通过，不代表 CAD 操作成功；即使响应为 SUCCEEDED，也必须继续执行输出 Hash、几何断言、工程证据和独立验收。
- 特征修改和 STEP 导出计划必须在执行前重新计算源文件 SHA-256，并确认源文件位于用户明确登记的模型库根目录；基线 Hash 不一致、源/输出路径越界、输出文件已存在或路径穿越一律失败关闭。
- 参数修改的 expected_current 与 target 都必须落在批准的 min/max 范围内，单位必须显式且受支持；依赖 ID 必须是非空唯一字符串列表。
- 所有 D3-D 规划输出都必须标记 PLAN_ONLY / MACHINE_VALIDATION_PENDING。离线测试不得声称 SolidWorks 2024 COM、特征重建、引用重绑定或 STEP 导出已在真机通过。正式安装后再执行机器验收。
- D3-E 多零件设计编排先要求结构化设计输入处于 APPROVED 或 BASELINED，且每条需求具备稳定 ID 和明确文本；草稿设计输入不得进入建模计划。
- 使用 `part_intelligence.py design-plan --request-json design.json` 生成可审查的多零件任务 DAG。只有目标几何档案完整时才检索本地模型库；相似度只是候选排序，不是互换性证明。
- 复用路线必须先复制到项目工作区并完成接口/几何/公差验证；UNVERIFIED 源必须先完成许可证与工程审查。生成/派生资产登记后保持 UNVERIFIED。
- 有效 Feature Graph 必须先输出确定性拓扑建模计划并由用户审查；没有图时先进入 AUTHOR_FEATURE_GRAPH，不得自动猜测缺失尺寸或特征。
- 每个组件任务必须遵守上游组件依赖；任何 CAD 变更前必须取得明确批准。D3-E 计划只提供任务编排，不调用 SolidWorks，也不代表真机验证通过。
- D3-E 详细设计与状态记录见 `docs/architecture/V2.1-phase-D3E-design-workflow.md`。
- D3-F 工作流导入必须绑定已冻结的项目修订版，基线中必须记录精确的 `design_workflow_plan_fingerprint`；计划指纹不一致、幂等键冲突或任务依赖成环时必须失败关闭。
- 使用 `part_intelligence.py workflow import/status/approve/claim/heartbeat/complete/fail/retry/recover/reconcile/events` 管理持久化任务。CLI 的 claim 只领取任务，不执行 CAD；实际执行必须由显式注册的 worker handler 负责。
- 每个执行尝试必须记录 worker、attempt ID、输入指纹、租约 token 和到期时间。完成/失败回报及 heartbeat 必须携带当前 attempt ID 与 lease token；租约过期后不可续期，过期 token 一律拒绝。
- 重试必须人工显式请求；需要审批的任务每次新尝试都必须重新审批，并绑定相同计划指纹和新的 attempt number。
- Worker 租约过期时，外部 CAD 操作结果视为未知：任务进入 NEEDS_RECONCILIATION，禁止自动重跑。必须由操作员提供证据引用并确认 SUCCEEDED / NOT_EXECUTED / FAILED 后才能继续。
- 工作流事件按顺序追加保存，并镜像进入项目事件账本。离线执行引擎不代表 SolidWorks COM、建模、重建、导出或真机验收已经通过。
- D3-F 详细设计与状态记录见 `docs/architecture/V2.1-phase-D3F-workflow-execution-engine.md`。
- D3-G 的 COM 自动化必须运行在独立 Windows Worker 进程中；WorkflowEngine 和 WorkerSupervisor 不得导入或直接调用 COM。
- 使用 `part_intelligence.py worker probe` 检查 SolidWorks 主机依赖；诊断进程只检查，不执行 CAD 修改。
- CAD Worker 使用版本化 UTF-8 JSON 单行协议，消息最大 1 MiB，禁止 shell 拼接命令；每个 CAD 执行尝试使用独立进程。
- 只有数据库中与当前 run/task/attempt/plan fingerprint 匹配的 APPROVED 记录才能由 WorkflowWorkerAdapter 转交给 Worker；不得信任请求文件中手工填写的 approval=true。
- D3-G 当前只注册 `BUILD_ASSEMBLY_RECIPE` 任务，委托既有 `build_assembly.py` / `sw_native.py` 原生 COM 实现；其他任务类型必须失败关闭，不得把 Feature Graph 操作猜测映射成类似命令。
- 通过 `workflow dispatch-claimed` 执行前，必须先完成 D3-F claim；必须传入当前 attempt ID 和 lease token。成功回报必须同时满足原生构建器成功、saved_verified=true、输出文件存在且非空。
- Worker timeout、崩溃、非零退出、响应缺失或协议校验失败一律视为 OUTCOME_UNKNOWN；不得调用 fail_task 伪装成普通失败，也不得自动重试。租约过期后执行 recover，再由操作员附证据 reconcile。
- Worker 不得自动关闭用户已经打开的 SolidWorks 实例。任何应用退出策略必须区分本 Worker 创建的实例与用户已有实例。
- D3-G 离线 CI 只验证协议、进程隔离、路径边界、审批绑定和故障处理；SolidWorks 2024 COM、模板、几何和桌面行为必须通过 Windows 真机验收后才能标记通过。
- D3-G 详细设计与验收记录见 `docs/architecture/V2.1-phase-D3G-native-execution-adapter.md`。
- D3-G2 当前仅允许 Feature Graph 的 `sketch_profile`（rectangle/circle）、`extrude` 和 `cut_extrude` 三种原生执行操作；revolve、hole、fillet、chamfer、shell、pattern、mirror 和 boolean 等操作必须在 COM 初始化前拒绝。
- Feature Graph 的 `sketch_profile.geometry` 仅接受 Front Plane / Top Plane / Right Plane 及显式 mm 尺寸；不允许任意面序号或未经验证的引用。extrude/cut_extrude 必须且只能依赖一个 sketch_profile。
- 新建零件必须使用显式 `.PRTDOT` 模板；输出为新建 `.SLDPRT`，禁止覆盖。每个 sketch/feature 使用节点 ID 命名，创建后重建；最终必须保存验证通过且至少有一个实体 Body。
- 原生零件执行只能由 `BUILD_FEATURE_GRAPH_PART` 工作流任务触发，且必须通过 D3-F 当前尝试的数据库审批记录。不得从普通文件参数直接执行 CAD 修改。
- G2 暂不宣称草图完全尺寸约束、任意方向切除交叠、完整几何尺寸/体积断言或 SolidWorks 2024 真机通过；这些必须在最终统一安装验收时检查。
- D3-G2 详细设计见 `docs/architecture/V2.1-phase-D3G2-feature-graph-native-part-executor.md`。
- D3-G3 原生零件只有在显式 Feature Graph `acceptance_criteria` 全部通过后才能标记为 VERIFIED；缺失指标、COM 读数不可用或任何尺寸超差均必须 fail-closed。
- D3-G4 装配必须复用现有 `build_assembly.py` / `sw_native.py` 原生 COM 路径，不得新增平行装配执行器。AI 输出的装配配方始终是草案，必须先经过严格配方校验与独立装配计划审批。
- 每条装配配合必须引用两个不同且存在的组件实例和可解析的圆柱/基准面实体；仅允许当前原生执行器实际实现的 concentric、distance、perpendicular、parallel 配合，禁止静默回退到 coincident。
- 装配构建任务必须依赖所有零件最终任务及装配计划审批；worker 在启动 COM 前检查路径白名单、零件文件、配方引用和本次运行目录无旧产物。
- 装配体保存后必须从不同路径复制并重新打开，核对组件数量、配合数量，并要求恰好一个固定基座。仅此代表结构装配验收，不代表干涉、自由度、配合稳定性或可制造性已验证。
- D3-G4 详细设计见 `docs/architecture/V2.1-phase-D3G4-smart-assembly-engine.md`。
- D3-G5 在 G4 装配构建后增加独立、只读的原生质量诊断任务；必须经独立审批、worker attempt context 和路径白名单校验，不得修改或保存装配几何。
- 干涉检测必须使用 SolidWorks `IAssemblyDoc.InterferenceDetectionManager`，显式排除重合接触、包含多实体零件干涉、记录干涉组件及体积；可能干涉只能标记 WARNING，确认干涉标记 ERROR。
- 组件约束状态读取 `IComponent2.GetConstrainedStatus()` 并保留原始枚举值；不得把组件约束状态冒充精确自由度数。自由度/冗余配合的 Motion Analysis 级分析仍属后续阶段。
- 配合特征错误读取 `IFeature.GetErrorCode2()`；无法读取不得默认为无错误。质量报告必须区分 PASS/WARN/FAIL 与 worker 执行失败。
- 质量任务只读取已保存 SLDASM，写入新的 `review/assembly_quality.json`，绝不覆盖既有报告、绝不自动修复配合或移动零件。
- D3-G5 详细设计见 `docs/architecture/V2.1-phase-D3G5-assembly-quality-engine.md`。
- D3-G6 只消费 G5 的原始质量报告与装配体基线 Hash，先生成证据绑定的 repair plan；规划任务不修改 CAD，不得把计划生成成功当成修复成功。
- 确认干涉不得直接推断应移动哪个零件；欠约束/未知状态不得自动增加配合；过约束不得仅凭状态自动抑制某个 Mate；所有无法唯一确定安全修改的情况进入人工复核。
- 候选动作必须绑定 G5 issue index、精确目标特征、expected current、proposed value、工程依据、证据引用、装配体基线 Hash 和独立工程师审查；距离修改必须有显式 min/max 工程边界。
- 当前 G6 仅接受 ADJUST_MATE_DISTANCE 与 SUPPRESS_REDUNDANT_MATE 两类提案词汇；它们不代表原生 SW 执行器已完成。缺少经过真机验证的 NativeRepairBackend 时必须返回 SOLIDWORKS_REPAIR_BACKEND_UNAVAILABLE，禁止模拟执行或静默降级。
- 未来执行必须要求审批精确绑定 repair plan fingerprint，并在唯一新路径的 copy-on-write 副本上操作；源 SLDASM Hash 前后必须一致，修改后必须重新运行完整 G5，只有 PASS 才能接受。任何失败均删除派生副本并保留源文件。
- G6 详细设计见 `docs/architecture/V2.1-phase-D3G6-assembly-diagnosis-auto-repair.md`。
- D3-G6.2 原生适配器当前只允许在派生 SLDASM 副本中修改现有 MateDistance 的第一个线性尺寸；必须精确定位唯一 MateGroup 子特征、匹配 IMate2.Type、绑定当前配置、核对 expected_current、工程上下限、重建、读回并保存。
- SetSystemValue3 使用系统单位米；当前配置枚举 swSetValue_InThisConfiguration=1，读取当前配置使用 swThisConfiguration=1。枚举值必须以 SW2024 官方 API 定义为准。
- Mate 抑制、组件移动、删除配合及其他 Mate 类型均未开放。过约束状态本身不是冗余 Mate 的证明；SUPPRESS_REDUNDANT_MATE 必须被原生执行器拒绝。
- G6.3 已将原生适配器接入隔离 D3-F Worker：动态修复审批绑定已完成 G6 任务输出中的 repair-plan fingerprint，且必须显式 `independent_engineer_review=true`；静态 workflow fingerprint 不能替代。
- G6.2 详细设计见 `docs/architecture/V2.1-phase-D3G6.2-solidworks-native-repair-adapter.md`。
- G6.3 执行任务 `EXECUTE_ASSEMBLY_REPAIR` 的静态 `approval_required` 必须为 false，审批由 WorkflowEngine 专用动态门禁处理；有 proposals 时必须对当前 attempt 的 repair-plan fingerprint 单独审批，无 proposals 时仅返回 `NO_REPAIR_PROPOSALS` 且不启动 COM。
- `independent_engineer_review=true` 当前是可审计的审批人声明，不等同于身份提供方验证的工程师角色；在接入受信任的企业身份/角色授权前，不得将其宣称为已验证的独立工程师身份。
- G6.3 Worker 执行前重新核对 G6 plan artifact SHA-256、plan fingerprint、G5 report fingerprint、原始 SLDASM SHA-256、source path、workflow attempt 与审批指纹；独立工程师标记缺失、计划过期或文件证据不一致时，必须在 COM 初始化前拒绝。
- 每次修复尝试使用独立 `attempt-XXXX` 目录。SW2024 修改仅作用于派生副本；重建、读回、保存和完整 G5 PASS 缺一不可。失败时删除派生 SLDASM，保留审计/失败报告；超时或未知结果必须经 D3-F NEEDS_RECONCILIATION，不得自动重试。
- G6.3 详细设计见 `docs/architecture/V2.1-phase-D3G6.3-dynamic-approval-worker.md`。


- G3 支持实体数量、体积范围、X/Y/Z 包围盒范围、面数量及必需特征树名称检查。验收规则来自已批准设计输入，不得根据生成结果反向臆造。
- 每个 G3 原生零件必须生成 `<part>.validation.json` 证据文件，包含模型/图纸哈希、测量指标、逐项检查、审批与工作流尝试来源。禁止覆盖已有零件或证据文件。
- 几何验收失败的模型保留用于诊断，但生命周期标记为 `QUARANTINED`，不得登记为可复用的 VERIFIED 资产。
- G3 详细设计见 `docs/architecture/V2.1-phase-D3G3-geometry-validation-engine.md`。






**本地模型库首次配置（V2.0.1）**：首次使用资产复用功能时，先询问用户实际模型库所在目录；不得猜测盘符、遍历未授权目录或把路径写死在插件包内。支持注册多个根目录。资产索引默认存放在当前 Windows 用户的 LOCALAPPDATA\SWWorkbench\state\workbench.sqlite3（可通过 DSH_SW_WORKBENCH_HOME 覆盖），与原始模型库分离。
>
> 先执行 root-add，再展示 scan-preview 的文件数、格式分布、候选分组和容量；用户明确确认后才能执行 scan --confirm。原始 CAD 文件只读。后续默认增量扫描；停用根目录只停止扫描，不删除索引或源文件。
>
> ```bash
> PY="${DSH_SW_PYTHON:-python}"
> T="${SKILL_ROOT:-<插件资源目录>}"
> $PY $T/scripts/asset_library.py setup-status
> # 若 first_run_required=true，先询问用户模型库实际目录；用户提供后再登记：
> $PY $T/scripts/asset_library.py root-add --path "<用户提供的模型库目录>"
> $PY $T/scripts/asset_library.py root-list
> # 模型库整体移动后，更新根目录路径并保留逻辑资产 ID：
> $PY $T/scripts/asset_library.py root-move --root-id "<ROOT-ID>" --path "<新的模型库目录>"
> $PY $T/scripts/asset_library.py scan-preview --root-id "<ROOT-ID>"
> # 必须向用户展示预览中的文件数、格式、容量和 preview_id。
> # 取得用户对这次预览的明确确认后，原样传递 preview_id：
> $PY $T/scripts/asset_library.py scan --root-id "<ROOT-ID>" --preview-id "<PREVIEW-ID>" --confirm
> # 若提示 ASSET_SCAN_PREVIEW_STALE，重新展示返回的新预览并再次取得确认；旧 token 不可复用。
> # 需要全量重新计算文件 Hash 时：
> $PY $T/scripts/asset_library.py scan --root-id "<ROOT-ID>" --preview-id "<PREVIEW-ID>" --confirm --full
> ```
>
> **DSH 模型调用策略（一律用当前会话选定的模型，2026-12-01 用户拍板）**：
> SW 工作台**只使用用户在当前会话中选定的那一个模型**：用户选了什么就用什么——
> 主力推理、API、视觉、本地模型视用户选择而定。
> **不再维护多模型白名单、不做工位自动路由、不做升级切换**
> （原三模型白名单 `llama`/`glm-5.3-flash`/`deepseek-v4.1-flash` 与
> 八工位路由表**整体废除**，旧规则全文见
> [`references/_archive_dsh_model_routing_20261201.md`](references/_archive_dsh_model_routing_20261201.md)）。
> 完整规则见 [`references/dsh_model_routing.md`](references/dsh_model_routing.md)（2026-12-01 已重写为废除说明）。
>
> **调用记录器**：`sw_model_router.py` 降级为纯记录器（不再替用户选模型）：
>
> ```bash
> PY="${DSH_SW_PYTHON:-python}"
> T="${SKILL_ROOT:-<插件资源目录>}"
> $PY $T/sw_model_router.py log-clear                                     # ① 开工前清空本轮调用记录
> $PY $T/sw_model_router.py record --model <当前会话模型> --task W2 --ok true --detail "合同草稿"
> $PY $T/sw_model_router.py log-tail                                     # ② 收工/汇报前对账（必读）
> ```
>
> **调用日志是「有没有真用模型」的唯一证据**（v1.9.1，2026-11-03 事故后加）：
> 上一版把「四模型必须自动跑」写进 `~/.dsh/AGENTS.md` 并标注「必须遵守」，
> 结果下一轮画茶汤装置**一个模型都没调**，6 小时全由主模型自己干完。
> 规则写在文档里 ≠ 会被执行——本技能第 N 次踩同一个坑，所以把它变成写盘事实：
> 真实调用用 `record --ok true` 登记收工，`log-tail` 读回 `count / by_model / by_kind`。
> `ok=false` 登记 = 如实承认「这一步没用模型」，不许伪造成功；
> `count=0` = 全程没用模型。汇报时必须原样贴出这份记录，不许含糊成「已按规则执行」。
>
> **开工前必做（记录器纪律）**：
> ```bash
> PY="${DSH_SW_PYTHON:-python}"
> T="${SKILL_ROOT:-<插件资源目录>}"
> $PY $T/sw_model_router.py log-clear    # ① 开工先清空本轮调用记录
> $PY $T/sw_model_router.py log-tail     # ② 收工/汇报前必须读，对账
> ```
> 汇报时把 `log-tail` 的 `count` / `by_model` 原样写进最终回复，没有记录必须如实承认全程未用模型。
>
> 本地模型：仅当用户当前选定本地模型时，用 `sw_model_router.py use --model <key>`
> 确保加载（lifecycle 以 `llama-local-autopilot` 技能的 config.json 为唯一真源，
> 本工作台不硬编码任何模型名）；主力模型直接用当前会话的模型本身。

> 下文 WorkBuddy 原手册中的 `python scripts/...`
> 仍可在本目录下直接执行；正式装配链必须走 SolidWorks 2024 COM。

> **工作台名称：SW工作台。**
> **流程唯一真源：[`references/workflow.md`](references/workflow.md)** —— 八个工位
> W0 定名 → W1 取证 → W2 合同 → W3 取形 → W4 装配 → W5 七门禁+目视签认 →
> W6 包络复核 → W7 交付。每道工位都有出口闸，闸不过不许往下走。
> 下面「执行步骤」是各工位的操作细节；流程结构以 workflow.md 为准。

本工作台把「自然语言设计方案」编译成**确定性的构建配方**（JSON），
由 `scripts/build_assembly.py` 用 comtypes 早绑定直接调 SolidWorks API 装配，
再用八道互相独立的验证门禁 + 整机包络闸验证结果。

**你不写任何几何代码**：所有几何动作都收敛在 `scripts/sw_native.py` 这一层，
配方只描述「插哪个零件、摆到什么位姿、加哪些配合」。

四条不可跳过的硬规矩（真机事故换来的，都做成了闸，不是提醒）：

1. **建模前必须联网查规格**——每个零件都要在合同里交代 `spec_source`
   （闸 12：缺来源 / 联网类不留 `url`/`query` / 写 `design_brief` 一律拒绝）。
   但这只管「尺寸查没查」——尺寸查对了照样能画成方块，所以必须配第 2 条。
2. **形状必须声明取形通道**——每个零件的 `assembly.components[].shape_source`
   要走 W3 某一条通道并带通道证据（闸 121：检索类来源零件缺声明 / `design_brief`
   临场方块 / `forge_type` 不在原型表 / 通道证据空填 一律拒绝）。
   真机事故 pc-case-atx-002：每个零件尺寸都检索过，主板/电源/散热器却全是长方体，
   七道门禁与 spec 闸全绿——**尺寸真 ≠ 形状真**。教学夹具（spec=derived）豁免。
2b. **建模前先全量盘一遍，降级要拿证据**（v1.8.3.4）——
   `evidence.shape_audit` 逐件判「真硬件 / 本案设计件」，与零件表自动对账，
   漏判即拒（闸 123）；真硬件若仍走 `derived_geometry`，必须附 `probes`：
   T-1/T0/T3 逐通道的查询串 + `no_match`，返回 `found` 视为「有原型没做」（闸 122）。
   **T3 缺原型不是走 derived 的理由，补原型才是 W3 的正规动作**——
   真机事故 pc-case-atx-003：先补三个好做的原型，散热器/显卡留到最后写 fallback 兜底。
3. **可容纳类装配体必须声明整机包络与必装项** `envelope`——装配自洽不等于装得下
   （闸 15 合同层 + 闸 72 几何层：整机 192×320×190 装不进 ATX 主板 305×244、
   零件表缺显卡，七道门禁一道都没拦住）。
4. **交付必须是叫产品名的可编辑 STEP**（闸 14：`job.name` 禁过程版本号、
   `deliverable.formats` 必须含 `step`；不是 `assembly_v5.SLDASM`，也不是 STL）。

> **验证门禁清单（权威，唯一真源）**：当前共 **八道** 验证门禁——身份 / mesh /
> 干涉 / 配合构型 / 能动性 / 结构取证 / 散落检测 / 目视；`scripts/assemble_report.py`
> 聚合这八道给出 `overall_status`，是**总判定环节**而非独立门禁。其余文档提到门禁
> 数量时一律以此为准。注：6204 假轴承事故发生在 v1.6.7，当时只有前六道
> （结构取证 v1.6.8、目视 v1.6.9 才加入），故事故叙述里写「六道」是历史实情，
> 与这里的「八道」不矛盾。
> **第八道「散落检测」（v1.24.0）**：用户原话「装配总是零零散散，东一块西一块」——
> 前面几道全是数值/结构判据，没有一道检查「整体布局是否紧凑成组」。
> `python scripts/check_scatter.py <cad_job.yaml> --evidence <geometry_evidence.json>`
> 用组件 bbox 间隙图的**连通分量必须 == 1** 判散落（阈值
> `acceptance.scatter.link_gap_mm`，默认 20mm），并读取此前「写了没人读」的
> 哑字段 `envelope.max_bbox_mm` 加装配体总 bbox 上限。零模型依赖，100% 可判。

> **只读看板（工作台 · 阶梯 1）**：`python scripts/workbench_scan.py <run_dir>` 产出
> `workbench/index.html`，把八盏灯、证据总线、断点与回滚建议一次摊开。总线契约在
> `contracts/subsystem_contract.yaml`，断点边界在 `contracts/checkpoints.yaml`，
> 说明见 `references/workbench.md`。**它不参与判定**：灯色全部来自上面这些门禁
> 自己落盘的 `status`，另加一种「绿而不成立」（报告说通过、支撑证据不在）。
> 改了文件名常量或门禁定义后必须跑 `workbench_scan.py --check-contract`。
>
> **统一判官协议（工作台 · 阶梯 2）**：`python scripts/judge_proto.py <run_dir>` 把
> 八道门禁归一成 `review/verdicts/<闸>.json`（六种状态：通过/弃权/未声明/不通过/缺证据/证据坏），
> `--replay` 核对「同一份证据能否复算出同一结论」，`--check` 核对调用声明与实现是否漂移。
> 判官脚本一行没改，调用方式改由接口表声明；**证据读不动一律判 `ERROR`，绝不当成通过**。
> 干涉检测器另有阳性对照 `interference_control.py --part <某个.SLDPRT>`：造一个必然重叠的
> 工况看它报不报，报 0 即判定检测器空转（`DEAD`）——没有这份对照，「零干涉」的绿
> 只能读作「检测器没报」。真机已实测 ALIVE（重叠 1 / 分离 0）。

> **目视验收必须是「有人看过」，不是「有图」（v1.7.0）**：`visual.json` 的
> `PREVIEW_OK` 是渲染器自报，只证明图不是白图。取证为 `verified` 时，还必须有
> **人工签认** `review/visual_review.json`（`python scripts/visual_signoff.py --sign <run>`
> `--reviewer human:<你> --verdict pass --finding "<看到了什么>"`），并由独立判官
> `python scripts/verify_visual.py <run>` 复核。签认钉住图片 sha256 —— **图重渲染后
> 签认自动失效**（`VISUAL_STALE`），必须重新看图。没有签认时总判判 FAILED，
> 这正是 6204（两个同心光环四绿全过、没人看图）的形态。
> 验收清单第一步用 `python scripts/visual_signoff.py --queue <run> [<run> ...]`
> 列出「有图但没人签」的运行——队列退出码恒 0，它是待办清单不是判定；
> 「有没有人签」由 `verify_visual.py` 说了算。

> **本技能不使用 VBA 宏。** 本机 SW2024 的宏引擎整段失效——`RunMacro` 对任意
> `.swb` 恒返回 `False` 且日志一行不写，而 COM 查询全部正常（详见
> `references/sw2024_api_quirks.md` §26）。因此 v1.6.3 移除了整条宏链路，
> 原生 COM 是唯一执行路径。（v1.6.3 归档目录 `_archive/v1.6.3_vba_path_removed/`
> 在历次清理中已不存在，引用作废；宏链路移除本身有效。）

## 核心目标：真实装配体，不是复合体

> **写合同之前，先读 `references/assembly_craft.md`。**
>
> 那份文档是从本机 94 个真实工程装配体、1170 个零件里**实测统计**出来的规律：
>
> | 指标 | 真实图纸 | 判定 |
> |---|---|---|
> | **配合密度**（配合数/零件数） | 中位 **2.13**，范围 1.25~2.77 | **< 1.5 就是悬空** |
> | **Concentric : Coincident** | **1.23 : 1**（196:159） | 只有共轴没有端面贴合 → 轴向自由 |
> | **子装配占比**（20+ 件时） | 实测 5%~36%，**看功能模块而非件数** | 有独立功能的模块才分子装 |
> | 轴类长径比 L/D | 中位 **1.67**，常用 1.5~8 | >20 要考虑中间支撑 |
> | 零件实心度 vol/bbox | 中位 **0.425** | <0.3 薄壁，>0.6 实心 |
>
> **茶汤装置项目的实际教训**：
> 第一版 20 件 / 4 配合 = **0.20 条/件** → 13 件完全悬空；
> 最终版 21 件 / 20 配合 = **1.00 条/件**、Concentric:Coincident = **19:1**
> → 19 件轴向自由滑动。
> 两道判据（闸 125 密度 + 类型配比）现在会自动拦下这两种情况。

产出物必须是 **SolidWorks 里能打开、能改的真实装配体**：

- 装配体树里是 **N 个命名组件 + 明确的配合**，不是「一个零件里塞了 76 个无名实体」。
- 每个组件实例名在最终 `.SLDASM` 里必须**原样保留**（含中文名）。
- 禁止出现反模式：把所有几何合并成一个 `COMPOUND` / 单个多实体零件冒充装配体。
- **结构与真实物体一致**。装配自洽只是及格线：两个同心光环"共轴且能相对转动"
  满足当时全部六道门禁（结构取证与目视两道闸是事后为拦这类事故才加的），
  但它不是轴承——中间缺了滚珠和滚道，内外圈根本不传力。
  结构正确性由**步骤 0.5 结构取证**保证，门禁保证不了（它只查自洽，不查像不像）。
  取证写的关键尺寸会被**步骤 5 的尺寸兑现**拿实测值核对，最后还要过
  **步骤 5.7 目视验收**——必须有人（或 Agent 的眼睛）真的看一眼 `preview.png`。

## 触发条件

当用户输入包含以下意图时激活：

- 「用 SolidWorks 2024 生成装配体」
- 「根据这段设计方案自动装配」
- 「文字生成 SW 装配体图纸」
- 「SW2024 自动装配 / 批量装配」
- 「检查这个是不是真装配体 / 有没有零件树」
- 已有 `cad_job.yaml`，要求编译、执行或验收
- **图像路线**：用户给的是零件照片/截图/图纸扫描件，而非文字方案

**不触发**：纯零件建模（无装配体）、工程图出图、SW2026 及以上版本、爆炸视图
（本机实现依赖宏，已移除）、纯 CAD 理论讨论。

## 前台运行（默认开窗口，v1.21.1）

SW 默认**在前台运行**，用户能在桌面上看见建模/装配全过程。

```bash
# 默认：前台（用户能看到 SW 窗口）
python scripts/build_assembly.py ...

# 需要静默批处理（不占桌面）：显式关闭
SW_VISIBLE=0 python scripts/build_assembly.py ...
```

**机制**：`sw_native.connect(visible=None)` 默认显示，优先级：
1. 显式传参 `connect(visible=True/False)`
2. 环境变量 `SW_VISIBLE=1`（显示）/ `SW_VISIBLE=0`（隐藏）
3. 都不给 → 显示（前台）

**两个必须知道的边界**：
- **attach 到已在前台的实例时不会隐藏它**——那是用户的窗口，藏起来像程序崩了。
  只有 create 出来的新实例才按参数设可见性。
- 前台模式下 SW 会抢焦点、可能弹重建警告/保存确认——这是用户明确要的
  （能在出错时立刻看到），不要为了"不打扰"偷偷改回后台。

> 历史：v1.21.0（2026-11-05 19:13）曾把默认改成后台隐藏，同日用户提出
> 「SW软件绘图时要前台桌面显示、让我能看到」，v1.21.1 回调为默认前台。

## 前置检查（每次运行前必做）

1. 确认本机安装 SolidWorks **2024**：`Bash: python scripts/sw_native.py --probe`
   返回 `SW_HOST_OK` 才继续，否则直接告诉用户版本/安装问题。
   输出形如 `SW_HOST_OK exe=F:\SW\SOLIDWORKS\SLDWORKS.exe pywin32=yes comtypes=yes rot=no rev=n/a`：
   - `rot=no` 表示当前没有 SW 实例挂在 ROT 上（SW 没启动时属正常，构建时自动拉起）；
   - **别只看 `SW_HOST_OK` 就以为一切就绪**：这个口令只表示「安装与 COM 依赖就位」。
2. 确认 Python 依赖：`pyyaml`、`trimesh`、`numpy`、`comtypes`（装配必需）、
   `pywin32`（配合构型校验用）；图像路线另需 `opencv-python`、`pillow`；
   锻造路线另需 `build123d`（缺失退码 43）。
   安装一律用 `python -m pip install <包名>`——**不要用裸 `pip`**（本机 `pip`
   属于另一个解释器，装完 import 不到）。
3. 运行目录固定为 `C:/cad/run/<job_id>/`；源文件与标准件库**只读**。
4. **记录组件身份期望**：从设计文本明确「多少个零件 + 每个零件叫什么名」，
   写进合同的 `acceptance.assembly_identity`。这是身份门禁的判据，不能执行时现想。
5. **填完验收阈值后立刻封存**（v1.14.0 新增，**不许跳**）：
   ```bash
   python scripts/freeze_acceptance.py seal cad_job.yaml --out <run>/acceptance.seal.json
   ```
   这一步会拒绝「没声明来源」的验收项。填不出来的项说明你自己也不知道
   该拿什么当判据——那就先想清楚，别急着建模。
   封存之后再改阈值必须走 `amend` 并写理由，验收报告会原样打印。

   > 为什么放在「前置」而不是「末尾」：一旦允许建模后再填，
   > 阈值就会变成「照抄实测结果」，所有闸一起退化成同义反复。
   > 本轮实测：`volume`/`body_count`/`envelope` 三道闸因为我事后倒填，
   > 对「模型是否符合设计」完全失效——而报告仍显示全绿。

6. **先验证闸本身有效**（v1.14.0 新增）：
   ```bash
   python scripts/selftest_all.py          # 全门禁离线自检
   python scripts/selftest_all.py --list   # 看清哪些闸有/没有自检
   ```
   当前自检清单 24 个门禁、18 个有自检（实测 16 通过 / 0 失败 / 跳过 8 个在线闸 /
   缺自检 0；数字以 `selftest_all.py --list` 实测为准，别引用记忆里的旧数）。

   > **这一步不是形式主义。** 本轮给四道闸补自检时，**两道当场暴露出判据本身
   > 写错**（闸 126 的 `min(gaps)` 漏掉 423mm 断口；配方闸从不检查组件引用）。
   > 没有自检的闸，「能不能拦住错误」是未知的——
   > 而本技能两次最严重的事故（13 件悬空、两处大断口）都发生在
   > 「门禁显示全绿」的同时。

7. **改 skill 脚本后必跑回归**（v1.15.0 新增）：
   ```bash
   python scripts/regression.py --list      # 有哪些历史用例
   python scripts/regression.py --run       # 跑 L1（任何机器都能跑）
   python scripts/regression.py --run --level 2 --parts-dir <零件目录>
   ```

   **selftest 证明不了「改完还兼容历史项目」**——它只用合成数据验证判据本身，
   而回归用例库固定住真实项目跑通那天的状态。

   > 本轮实测过它的有效性：我故意把 `function_checks` 的容差判断反过来，
   > 回归立刻报「功能验算 4 项不通过」；还原后恢复正常。
   > **这就是「修 A 坏 B」唯一的防线。**
   >
   > 用例库里 `regression_cases/tea_mixer` 记录的**当前预期是「合同校验失败」**
   > （19 件轴向可滑动，已知未修复）。**不要为了让回归变绿而放宽判据。**

## 执行步骤：八个工位一览（v1.18.0 按教材重构）

> **方法论来源**：清华社《SolidWorks 2021》第 5 章「零件装配设计」。
> 原文要点与逐工位对照见 `references/textbook_method.md`。
>
> **重构主线**：把「接口」升格为与「零件」平级的一等公民。
> 教材 5.2 定义自底向上是「按**预设的**装配关系组装」；
> 茶汤装置的 19 件欠约束 / 全平铺 / 423-519mm 断口，都是同一个缺失的三个症状：
> **接口从没在建模前被规划过**。

| 工位 | 干什么 | 出口闸（不过不许往下走） |
|---|---|---|
| **W0 定名** | `job.name` 用产品中文名 + `deliverable.formats` 含 step + **声明 `job.assembly_method`**（教材 5.2/5.3：装配方法是设计前决策）| 14 / **160** |
| **W1 取证** | 整机三通道 + 每个零件 `spec_source` + 可容纳类写 `envelope` + **接口取证：逐对回答「这两件怎么连、装完谁能动」**（教材自由度理论）| 11 / 12 / 15 |
| **W2 合同** | 生成并校验 `cad_job.yaml`；**必须落成四段规划：`layout`（布局骨架）、`subassemblies`（子装配）、`interface_plan`（每对接口 2 条配合）、`dof_plan`（每件消几个自由度）** | 2 / 3 / 4 / 121 / 122 / 123 / **160-163** |
| **W2.5 装配规划** | `assembly_plan.py compile` 把接口计划编译成 `assembly.mates`；`audit` 逐件算剩余自由度 | **170 / 171 / 172** |
| **W3 取形** | T-1 Toolbox → T0 本地库 → T1 在线 → T2 网络取形 → T3 锻造；**零件接口特征钉在 `layout` 骨架坐标上**（教材 5.1.3「从骨架长出零件」）| 40-64 |
| **W4 装配** | IR → 配方 → 原生 COM 构建 → 补 STL/干涉证据；**按 `subassemblies` 先建子装再插总装**，配合序列来自 W2.5 编译结果，不再临时决定 | 80-97 |
| **W5 门禁** | 八道门禁（身份/mesh/干涉/配合构型/能动性/结构取证/**散落检测**/目视）+ **教材检测三件套**（间隙 / 干涉 / 孔对齐，统一入口 `w5_detection.py`）+ **目视签认**（人工或 agent 视觉通道） | 22-36 / 70-79 / 124 / 131 / 133 / **182-191** |
| **W6 包络复核** | 整机装不装得下必装件、零件与整机比例自洽吗 | 72 / 98 |
| **W7 交付** | 产品名 AP214 STEP（+ 逐零件 STEP + 总判报告 + **自由度对照表**）| 80-83 |

**推进裁决器（v1.25.0，2026-12-01 吸收自机械方案设计师智能体的核心纪律）**：
工位之间的推进**不由模型自由裁量**，由 `scripts/workbench_decide.py <run_dir>` 唯一裁决——
它只读已落盘证据（checkpoint.json stages / review/verdicts/ / 总判），不执行判官、不联网、不开 SW，
总线上没有的证据按「缺」处理（fail-closed）。出口闸表：W2→W3 合同冻结 / W3→W4 配方就绪 /
W4→W5 装配落盘 / W5→W6 判官无阻断态 / W6→W7 总判整体 PASS；回滚目标引用
`contracts/checkpoints.yaml`，不另立一套。**缺陷台账**：闸红按 `gate::CODE` 编号落账
（D1、D2…），同一条缺陷连续两轮未解决 → ESCALATE（退出码 3）停下升级用户，不许模型
自己悄悄重试；缺陷解决进 `resolved` 留痕（只增不减）。退出码：0 PROCEED / 4 BLOCK /
3 ESCALATE / 2 INVALID。闸表详情见 `references/workflow.md` W5 区。

**为什么布局骨架和自由度规划必须前移到 W3 之前**（教材 5.1.2/5.1.3）：

1. 教材原文：布局草图在「设计的最初阶段」建立，是自上而下的核心；
   自底向上也要求装配关系「预设」——预设就是在零件设计（W3）之前定好。
2. 成本不对称：接口坐标错在 W2 改一行 YAML；错在 W4 要重建装配体
   （本机实测 267–480s）；错到交付才被用户看见就是 423mm 断口。
3. **19 件只有 concentric 修不好，是因为建模时根本没造台阶面**——
   只有一根光轴，想加「重合」也没面可贴。自由度规划在 W2 定了「这件要消 5 留 1」，
   W3 的 `interface_features` 就必须铸出台阶面，W4 才配得上两条配合。
   检查放在下游永远修不了上游没造出来的几何。

### 步骤 2.7：装配规划（W2.5，v1.18.0 新增——教材方法论的流程枢纽）

```bash
python scripts/assembly_plan.py compile cad_job.yaml --out <run>/plan_mates.json
python scripts/assembly_plan.py audit   cad_job.yaml --report <run>/review/dof_plan.json
python scripts/assembly_plan.py report  cad_job.yaml --out <run>/自由度对照表.md
```

合同里四段声明的写法（全部来自教材）：

```yaml
assembly:
  method: layout_sketch
  layout:                          # 教材 5.1.3 布局骨架
    axes:
      - {name: axis_convey, origin: [0,0,120], dir: [1,0,0]}
    faces:
      - {name: face_seat, origin: [0,0,120], normal: [1,0,0]}
  subassemblies:                   # 教材 5.2 子装配→总装
    - {name: 输送组件, members: [输送轴, 轴承座_1, 轴承座_2]}
  interface_plan:                  # 教材「每对接口 2 条配合」
    - id: IF01
      between: [输送轴, 轴承座_1]
      has_hole: true               # 教材技术要点：有孔件才许 concentric
      mates:
        - {type: concentric, ref: axis_convey}
        - {type: coincident,  ref: face_seat}
      motion_after: revolute
  dof_plan:                        # 教材 5.1.2 自由度
    - {component: 输送轴,   motion_class: revolute, target_removed: 5}
    - {component: 轴承座_1, motion_class: fixed,    target_removed: 6}
```

四道合同闸（`validate_contract.py`，W2 出口）：

| 闸 | 判据 | 教材依据 |
|---|---|---|
| **160** 方法声明 | `job.assembly_method` 必填；`layout_sketch` 必须有 `layout.axes` | 5.2 / 5.3 |
| **161** 接口计划 | 覆盖全部非基座件；每对 ≥2 条配合；有孔件才许 concentric；必有一条轴向贴合 | 台虎钳案例 |
| **162** 自由度规划 | 覆盖全部件；`target_removed` 与 `motion_class` 匹配（固定6/转动5/滑动4）；与 `motion_after` 自洽 | 5.1.2 |
| **163** 子装配划分 | ≥8 件不许全平铺；members 并集 == 零件表 | 5.2 |

- 自检：`python scripts/validate_contract.py --selftest`（5 正例 + 8 反例）、
  `python scripts/assembly_plan.py --selftest`（2 正例 + 4 反例）
- **模型边界**：`assembly_plan.py audit` 是**计划层**审计（合同声明的配合），
  实测自由度仍由 W5 的 `verify_mate_geometry` / `check_dof` 负责。两级分开是刻意的：
  计划层能在 W2 就拦住「没预留台阶面」这类上游错误。

> ⚠️ 本工位自检抓出三个设计缺陷并已修正：
> ① 审计拿 `dof_plan.target_removed` 当基准 → 合同改个数就把闸骗过去（循环论证）；
> ② 自由度按配合数量简单相加 → 转动件被误判过约束，改用集合语义；
> ③ 正例测试数据自己不自洽 → 固定件只消 5 个自由度却声明消 6。

### 步骤 2.75：（已归档）IQ3_XXS 单模型全程编排

> **2026-11-15 已归档**：该编排器是为已删除的 STRATA 模型（`Qwen3.8-Flash-Next-IQ3_XXS`）
> 写的，随 strata 一起下架。脚本与设计文档移到
> `_archive_20261115/sw_strata_flow.py`、`_archive_20261115/strata_flow.md`，
> 并从 `scripts/selftest_all.py` 的清单里移除。
>
> **不要再跑** `sw_model_router.py use --model strata`（会报 `invalid choice`）。
>
> 若将来重新引入一个「单模型全程跑 W0–W7」的本地引擎，可直接复用那套
> 12 拍同构节拍设计（每拍 = 固定模板 + 值骨架 + 上拍摘要 ≤180 字 + 本批 ≤5 项，
> 过 `_gate()` 结构校验，不过就带错误重来最多 3 轮）。
> 当年实测：冷启动 104.4 s（冷盘 / 热盘 13.6 s），专家缓存命中率 77.9% → 89.7%，
> 12 拍全部一次通过。**前提是那个引擎有专家缓存**——Hermes 是 MoE 但本机开
> `--moe-cache-mib` 全变慢，这套收益不成立。

### 步骤 0（仅图像路线）：照片/图纸 → 零件规格

用户给的是**图**而不是文字时走这一步，产出喂给步骤 1 的合同。
**纯文字方案直接跳到步骤 1。**

1. `Bash: python scripts/image2part.py <图像路径> [--dpi <值>] [--out <输出.json>]`
   → 输出 `IMAGE2PART_OK <json路径>`；退出码 `0` 成功 / `40` 图不存在 /
   `41` 识别异常 / `42` 依赖缺失。**号段是 40+，不要与 `CONTRACT_*` 的 2/3/4 混淆**。
2. 内部链路：预处理 → 轮廓检测 → 形状分类 → 匹配 `STANDARD_PART_LIBRARY`
   （34 条 GB/T 标准件）→ 产出 `sketch_definition`。两个匹配入口别混用：
   `find_matching_rule(形状列表)` 返回 key（主流程用）；
   `find_matching_rule_by_features(特征字典)` 返回 spec（齿轮/链轮用）。
3. **未匹配到标准件时不要编造**：`matched_standard_part` 为 `null` → 回步骤 1
   标 `unknown` 或直接问用户。禁止拿像素尺寸当毫米数——必须过 `--dpi` 或 OCR 定标。

### 步骤 0.5：结构取证（**所有路线必做，不许跳过**）

在写合同之前，必须先查明**这个东西真实长什么样**。不是"大概是个环形"，
而是它有几个零件、零件之间靠什么传力、关键尺寸是多少。

**为什么必须做，且必须由人/网络而非想象力完成：**

身份 / mesh / 干涉 / 配合构型 / 能动性 / 报告 这六道**验证"装配是否自洽"**的门禁验证的都是
**"这个装配是否自洽"**，没有一道验证 **"这东西是不是它该是的那个东西"**。
真机事故：把 6204 轴承画成两个同心光环（中间空 6mm），
组件数、配合数、零干涉、能动性、报告 `PASSED` **全部通过**——
因为"两个环共轴且能相对转动"在装配层面完全自洽，
只是**它根本不是轴承**：中间那圈空间里本该有 8 颗滚珠和滚道，
内外圈正是靠滚珠传力才"既连着又能转"。
**门禁全绿 ≠ 画对了。**

取证三通道（至少走两条）：

1. **权威规格**：联网查厂商手册 / 国标 / 厂商产品页（如 SKF 6204：
   内径 20、外径 47、宽 14、节圆 φ33.5、钢球 φ7.94×8、滚道沟底 φ25.6/φ41.4）。
2. **参考图**：找真实照片或剖面图对照。看不出内部结构时画一张剖面示意图，
   把零件清单和关键尺寸标出来，拿它当验收基准。
3. **本地真实模型**：`partlib.py` / Toolbox 里有真件就别自己造。

> **v1.8.0：上面三通道是"整体"，每个零件还得单独交代一次。**
>
> 真机事故（2026-10-26 机箱）：整机 `evidence.sources` 只写了 `kind: user`
> （用户那句"画个机箱"）和 `kind: library`（库里有个风扇），通道看着走了两条，
> 闸也放行了——但**没有一个零件的尺寸是查来的**。于是整机 192×320×190 装不进
> ATX 主板（305×244）、没有显卡位、还把下压式散热写成"塔式"，六道门禁全绿。
>
#### W1.3 可容纳类装配体：整机包络与必装项（`envelope`）

**八道门禁验证的是「装配是否自洽」，没有一道核对「整机 ≥ 必装件」**（W5 第 7 道散落检测
只查紧凑成组——2026-12-01 之前连这道都没有，散装的装配体能一路绿灯通过全部数值闸）。
真机三问里的前两问全是这一族：

- 「风扇单件尺寸是对的（119×119×25.4），但整机只有 192×320×190，
  装不进 ATX 主板（305×244）」——**每个零件都对、整机不成立**；
- 「零件表里根本没有显卡」——没有一道闸问过「显卡呢？」。

所以凡是**里面要装东西**的对象（机箱 / 机架 / 箱体 / 外壳 / 控制柜），
必须在合同里列出它该装下的件：

```yaml
envelope:
  status: verified            # 或 waived（必须给 waive_reason）
  overall:
    min_bbox_mm: [180, 380, 400]     # 整机至少这么大（排序后逐轴比较）
    source: "ATX 中塔典型外形"
  holds:                      # 必装项：名字必须真在零件表里
    - name: 主板
      dims_mm: [305, 244, 1.6]
      clearance_mm: 5
      spec_source: {kind: standard, ref: "ATX 2.2 规范",
                    query: "ATX motherboard form factor 305x244",
                    dims: "305×244×1.6"}
    - name: 显卡
      dims_mm: [320, 130, 55]
      clearance_mm: 5
      spec_source: {kind: web_search, ref: "厂商规格页",
                    url: "https://...", dims: "320×130×55"}
```

合同层（闸 15，`CONTRACT_ENVELOPE_UNDECLARED`）先拦能在纸面上判定的事：
必装项名字必须真在 `assembly.components` 里、必装项必须写出检索到的尺寸、
整机有真实零件（`spec_source.kind` 为联网/标准/库内实测）就必须声明 envelope。
纯虚构夹具（全部 `derived`）不强求——否则夹具只能伪造一条包络，那才是造假。
几何层由**步骤 5.9** 用实测包围盒兑现。

> 所以每个 `assembly.components[]` 必须带 `spec_source`：
>
> ```yaml
> - name: 主板
>   source: 主板.SLDPRT
>   spec_source:
>     kind: web_search          # 或 standard / datasheet / vendor / partlib_measured / derived
>     ref: "ATX 2.2 规范（305×244，9 安装孔）"
>     url: "https://..."        # 或 query: 检索词——联网来源必须留一条，证明真查过
>     dims: "305×244×1.6"       # 查到的关键尺寸，这是建模依据
> ```
>
> 缺 `spec_source` / `dims` 空着 / 联网来源不带 `url` 或 `query` / 写
> `kind: design_brief`（等于自述"没查过"）→ 合同校验 **12 号退出码直接拒绝**，
> 进不了建模和装配。**`kind: user` 不是规格来源**——用户一句话证明不了查过尺寸。

> 尺寸有了出处，**形状也必须有了出处**（v1.8.3）：同一个零件还要带
> `shape_source`，声明它的形状走 W3 哪条通道——spec_source 管「尺寸查没查」，
> 它管「形状从哪来」，两道闸互补，缺一个都堵不住「尺寸真、形状假」：
>
> ```yaml
> - name: 机箱风扇
>   source: 机箱风扇.SLDPRT
>   spec_source: {kind: web_search, ref: "猫头鹰 NF-A12 规格页",
>                 query: "NF-A12 dimensions 120x120x25 hole spacing 105",
>                 dims: "120×120×25 / 孔距 105"}
>   shape_source:
>     kind: partforge           # toolbox_local | local_library | online_model |
>                               # webshape_forge | partforge | derived_geometry
>     forge_type: axial_fan     # 必须真的是 partforge 表里有的原型（或中文别名）
>     spec: "120x25"            # 锻造规格串——通道专属证据，空填 = 闸等于没开
> ```
>
> 各通道的证据要求：`toolbox_local`→ref（主件@配置）；`local_library`→ref+
> `scale_target_mm`（T0 模型必须缩放到装配比例）；`online_model`→url；
> `webshape_forge`→url+forge_type+spec；`partforge`→forge_type+spec；
> `derived_geometry`→`derived_from`（由哪个已检索零件的尺寸推导；**真实硬件改用
> 它时必须写 `fallback_reason`**——近似建模声明，不许偷偷方块化）。
>
> **V2.1 在线模型检索与下载纪律（T1）**：
> - 优先顺序：制造商官方目录 → 授权经销商 → 供应商目录平台 → 聚合目录 → 社区模型。
> - 每个候选必须保留 provider、产品页 URL、制造商、料号、CAD 格式、规格尺寸和检索词；没有直接 CAD 下载地址时只提供产品页/官方门户入口，不猜测下载 URL。
> - 搜索结果默认是候选，不是许可结论。许可状态为 UNKNOWN / REVIEW_REQUIRED / ALLOWED_FOR_LOCAL_CAD / RESTRICTED；只有人工审查并留下证据引用，才允许进入下载步骤。
> - 外部下载必须 HTTPS、限制大小、校验最终重定向主机、计算 SHA-256，并进入隔离目录；不自动解压、不自动打开 SolidWorks、不自动标记 VERIFIED。
> - TraceParts API 需要授权 API Key 和下载者身份字段，必须由用户明确同意后才配置；3Dfindit 初期走官方门户/用户授权交接，不抓取未公开接口。
> - 「免费可下载」不等于允许再分发、公开托管或任意商业复用；许可范围必须逐项记录。
> **V2.1 D2 制造商目录与 STEP 几何分析纪律**：
> - 官方制造商目录仅通过人工登记的授权 JSON Feed 或已公开/获授权 API 接入；每个 Feed 必须有来源证据引用、官方产品域名白名单和独立 CAD 下载域名白名单。
> - Feed 中的 source_tier、license_state 均不得由外部记录自行抬高；制造商官方来源默认仍为 UNKNOWN 许可，不能因来源可信而绕过许可审查。
> - STEP 几何分析仅允许对已登记、仍处于 STAGED_QUARANTINED、SHA-256 与文件大小一致的 STEP 文件执行；必须由用户或工作流显式触发，不得下载后自动解析。
> - 几何分析使用 CadQuery/OpenCascade 可选内核，单独 Python worker 进程并设置超时；worker 进程隔离不等于完整 OS 沙箱，来源不明文件必须先经过主机安全策略。
> - 输出包络尺寸、体积、表面积、质心、拓扑数量和形体有效性，统一换算为 mm；不得把包围盒轴向当作零件功能基准或装配坐标系。
> - GEOMETRY_VALID 只表示内核几何有效，不代表尺寸正确、接口适配、材料合格、强度安全或工程 VERIFIED；不得据此改变资产生命周期。

>
> 缺声明 / 写 `design_brief` / `forge_type` 锻造不出来 / 证据空填 →
> **121 号退出码直接拒绝**（真机事故 pc-case-atx-002：每件尺寸都检索过，
> 主板/电源/散热器却全画成长方体——形状没出处，spec 闸全绿也照样是假零件）。
> 教学夹具（`spec_source.kind: derived`）豁免——夹具本来就该是方块。

产出必须是一份**结构清单**，写进合同之前先摆出来：

| 项 | 内容 |
|---|---|
| 零件清单 | 每个零件的名字与几何特征（轴承：外圈带内滚道 / 内圈带外滚道 / N 颗滚珠 / 保持架） |
| 装配关系 | 谁固定、谁相对谁动、自由度的**种类与数量**（轴承：绕轴转 1 个，径向被滚珠约束） |
| 关键尺寸 | 带数据来源（SKF 手册 / GB/T 276 / 实测） |
| 传力路径 | **相邻零件之间必须有接触或明确约束**，否则就是悬空 |

**硬规则：**

- 禁止用"近似原型"顶替真实结构（`bushing` 轴套 ≠ 轴承内圈，
  两个同心环 ≠ 轴承）。看着像不算，传力路径对得上才算。
- 规格查不到时，**停下来问用户**，不许用拍脑袋的整数值。
  编一个"差不多"的尺寸，比留空危险一万倍。
- 结构清单里若出现"中间是空的""两个件互不接触"，先回到取证步骤重查。

**取证的产出是合同的 `evidence` 段，不是一段聊天记录。**

上一版这条规则写在了文档里，结果**照样没人执行**——文档规则对执行中的
Agent 无效（SKILL.md 有 55 条"不得/禁止/必须"，画轴承时一条都没被想起）。
所以 v1.6.8 把它做成了**代码闸**：取证不写进合同，合同校验直接拒绝。

```yaml
evidence:
  status: verified            # 或 waived（必须同时给 waive_reason）
  subject: 6204 深沟球轴承
  reference_image: C:/cad/refs/6204.jpg   # 可选；给了就必须真的存在
  sources:                    # ≥1 条，kind: web/image/standard/library/user
    - {kind: web, ref: "SKF 6204 产品页（…关键尺寸…）", retrieved: "2026-10-24"}
  key_dimensions:             # ≥1 条；至少一条要能兑现
    - {name: 外径 D, value: 47.0, unit: mm, check: bbox_max}
    - {name: 宽度 B, value: 14.0, unit: mm, check: bbox_min}
    - {name: 钢球直径 dw, value: 7.94, unit: mm, check: body_bbox_max,
       bodies: 8, tolerance: 0.15}
    - {name: 内径 d, value: 20.0, unit: mm}      # 包围盒读不出 → 如实 UNCHECKED
  part_list:                  # ≥1 条 —— **这道闸真正比对的东西**
    - {name: 滚珠, match: 滚珠, quantity: 8, transmits: true,
       feature: "φ7.94，球心均布在节圆 φ33.5 上"}
  load_path:                  # ≥1 条，说清力怎么传
    - "外圈滚道 ← 滚珠 ← 内圈滚道：滚珠与两沟底同时相切"
  relative_motion:
    - "内圈相对外圈绕 Z 转，1 个自由度"
```

三道闸，缺一不可：

1. `validate_contract.py` —— 缺 `evidence` / `part_list` 为空 /
   `waived` 却不写理由 / **关键尺寸一条都没写 `check`** →
   `CONTRACT_EVIDENCE_MISSING`(11)。
2. `verify_structure.py <装配体> <合同>` —— 拿 `part_list` 去比对装配体
   实际组件，按**数量**核对（不是存在性：8 颗滚珠少一颗也要抓）；
   再把带 `check` 的关键尺寸拿 STL 实测值兑现。
   缺件 → `STRUCTURE_MISMATCH`(24)；尺寸不符 → `STRUCTURE_DIM_MISMATCH`(28)；
   写了尺寸却一条都没声明怎么核 → `STRUCTURE_DIM_UNCHECKED`(29)；
   `reference_image` 指向的文件不存在 → `STRUCTURE_REF_MISSING`(36)。
3. `render_preview.py` + 验收报告 —— 取证 `verified` 时必须产出
   `review/preview.png`，否则报告 `FAILED`。

`match` 填装配体里的实际组件名子串（SW 按**文件名**命名组件，
不认合同里你起的 label）。`transmits: true` 表示该件参与传力，
缺了它会在报错里明确写「结构就断了」。

#### 关键尺寸必须写 `check`：写了没人核 = 没写

`key_dimensions` 里只是文字时，画成什么样都没人管——6204 的「外径 47」
就是这么被无视的（画成 60 也全绿）。能兑现的判据：

| `check` | 拿什么兑现 | 适用于 |
|---|---|---|
| `bbox_max` / `bbox_mid` / `bbox_min` | 装配体 STL 三向尺寸排序后的最大/中/最小 | 外径、总宽、最大外形 |
| `bbox_x` / `bbox_y` / `bbox_z` | 指定轴的包围盒长度 | 有明确轴向的件（层厚、行程） |
| `volume` | STL 封闭体积 mm³ | 实心件、剔除空壳 |
| `body_bbox_max` + `bodies: N` | 有几个连通实体、其最大边≈该值 | 滚珠/螺栓/销轴等成组件 |

**兑现不了的（内孔直径、沟底直径、节圆直径、铰点轴线距离）不许硬编一个
`check` 糊过去**：它们从装配体包围盒里读不出来，如实留空（报告标
`UNCHECKED`），或者写 `dim_check: disabled` + `dim_check_reason` 关掉整段，
**且此时合同必须声明 `assembly.mates`** —— 关闸可以，但不能在没有任何其他
门禁约束几何的情况下关。

`reference_image` 填真机照片/标准件截图的本地路径。写了就必须真的有这个
文件（闸会查），并且目视验收时要和 `preview.png` 并排看。远程 URL 允许，
但不校验存在性——**引用了却拿不出来，等于"我记得见过"**。

### 步骤 1：生成设计合同

1. 读取用户的设计方案文本。
2. 以 `assets/contract_template.yaml` 为骨架，生成 `C:/cad/run/<job_id>/cad_job.yaml`。
3. 所有未知的工程值必须写为 `value: null` + `status: unknown`。
   **禁止用「方便数值」填充**——编一个 25mm 当轴径，比留空危险一万倍。
4. **零件命名**：`assembly.components[].name` 用真实语义名（中文可），
   禁止 `part1/part2/solid1` 这类占位名。名字会在装配体树里原样出现。
5. `Bash: python scripts/validate_contract.py <合同路径>`
6. 校验失败 → 读错误信息 → 改合同 → 重新校验。**连续失败 3 次则终止**。
7. **`WARN` 行必须原样转述给用户，不许吞掉**（不阻断，但每条都对应一次真机事故）：
   - `CYL:<半径>` 不带 `@坐标` 且该件有 ≥2 处同直径圆柱 → **硬错误**（双孔杆件必选错端）；
   - 杆-杆只有 concentric、无轴向定位 → 沿销轴可滑，重解会塌构型；
   - 销轴无轴向定位 → 光杆销在间隙配合下会自己滑出；
   - 多组件却 `mates: []` → **硬错误**（装配出来全是自由浮动刚体）。

> `acceptance.exploded_view` 与 `acceptance.visual` **已不支持**：写入即被
> `validate_contract.py` 拒绝。拒绝而不是静默忽略——否则用户会以为爆炸图做了。

### 步骤 2：生成 Feature Graph IR

1. 读取通过校验的 `cad_job.yaml`，生成 `feature_graph.json`。
2. 所有几何引用使用 `semantic_ref`（语义引用），**禁止硬编码坐标**，
   除非该坐标在合同 `geometry.anchors` 中已显式定义。
   **机构类装配**（四连杆/曲柄滑块/摆杆）另给 `placement.rotation`：欧拉角
   `[rx, ry, rz]`（度，内旋 Z-Y-X），单个数即绕 Z；杆件角度必须按运动学闭链解算，
   禁止目测填角。
3. `Bash: python scripts/compile_ir.py <合同路径> <IR路径> [--out <resolved路径>]`
4. 编译失败 → 读 Reference Resolver 报出的失败引用 → 修 IR → 重试。
   **连续失败 2 次则终止**（`IR_SEMANTIC_REF_UNRESOLVED`）。
5. IR 的 `job_id` 必须与合同 `job.id` 一致。改动了合同里的 `job.id` 就必须
   重编译 IR —— 否则 IR 仍是上一个 job 的零件来源与位姿语义，而配方里的
   job_id 取自合同，**两边对不上也能一路生成配方并过完所有几何门禁**。
   `compile_ir.py` 与 `generate_recipe.py` 都会拦（后者退出码 10）。

### 步骤 2.5：零件锻造（真实外形，不可跳过）

> 这一步是「真实零件」与「块状体」的分水岭。
> 构建器**只做插入**，不造零件；零件必须先在这里锻造出来。

#### 2.5.1 五级取形策略（自上而下，能上就上）

| 级别 | 做法 | 何时用 | 真实性 |
|---|---|---|---|
| **T-1 SW Toolbox 直调** | `toolbox.py pick` 直接读本机 `C:\SOLIDWORKS Data` GB 标准件库（330 主件），返回 `path@配置` 供配方直插，主库零改动 | **标准件必先走这里**（螺栓/螺母/轴承/销/键/垫圈等） | ★★★★★ 原厂参数化 |
| **T0 用户本地模型库** | `partlib.py search --q <中文名>` 在 `E:\专利\配件\SOLIDWORKS三维配件`（1513 个模型）里找现成模型 → `fetch` 取用 → `scale` 缩放到装配比例 | **非标准件每次必先查**——用户明确要求优先复用自己的模型 | ★★★★ 原厂模型 |
| **T1 在线模型库** | 用户已提供/能从厂商站下载到现成 STEP/SLDPRT（TraceParts、3DContentCentral、厂商样本） | 本地库没有、型号确定、能拿到正版模型 | ★★★ 最高 |
| **T2 网络取形校准** | WebSearch 找该零件真实图片 → `webshape.py` 取形 → 校准原型参数 | 拿不到模型但有真实照片 | ★★ 比例与特征数真实 |
| **T3 本地原型库** | `partforge.py forge --type <原型> --spec <规格>` | 标准件/无网 | ★ 构造真实，尺寸取标准表 |

#### 2.5.1b T-1 直调（标准件最高优先）

`Bash: python scripts/toolbox.py locate|search --q <中文名>|pick --file <主件> --spec <规格>|doctor`

`pick` 命中时返回 `<主件路径>@<配置名>`，把 `@` 后的配置名写进合同的
`components[].config`，构建器会按该配置直插（`AddComponent5` 的 config 参数）。

主件出厂只有 `Default`/`PreviewCfg` 两个配置，**规格配置是惰性生成的**。
`pick` 失败退码 `61` 时按 `doctor` 输出的两条官方路径做一次性配置批量生成
（Toolbox 设置向导 / 浏览器拖入），此后 pick 全自动。
主件里确实没有该规格 → 回落 T0/T3，并在报告注明取形来源。

> 历史上还有第二条 `stage` 路径（复制主件 → 建配置 → 宏驱动尺寸）。
> 它依赖 VBA 宏引擎，v1.6.3 已移除（归档目录已不存在，引用作废）。

**T0 缩放纪律**：插入装配体前必须把模型缩放到与整体比例一致——
`python scripts/partlib.py scale --file <模型> --target-dim <目标尺寸mm>`
（默认自动取最长轴等比缩放；SLDPRT 走 STEP 往返真机缩放）。
输出 JSON 里有 factor / size_before_mm / size_after_mm，要写进运行报告。
SLDPRT 经 STEP 往返后**特征树退化为导入实体**（不可再参数化编辑；外形与装配
不受影响）——引用 T0 模型时必须向用户声明这一代价，输出 JSON 的 `note` 字段
就是给这段话用的，**原样转述，不要吞掉**。

#### 2.5.1c 分体零件：整体原型不能用来做「相对运动」

有些物体**必须拆成多个独立零件**才能装配出它该有的运动。
判据：如果物体内部存在相对运动（轴承内外圈、气缸活塞与缸筒、
齿轮与轴），它就不能是一个零件。

`partforge.py` 里带 `(整体)` 标注的原型（如 `deep_groove_bearing`）产出的是
**熔接成一体**的 STEP——拿它当零件插入，内外圈焊死，谈不上相对转动。
这类场景改用分体原型：

```bash
python scripts/partforge.py forge --type bearing_outer_ring --spec 6204 --out <dir>/轴承外圈.step
python scripts/partforge.py forge --type bearing_inner_ring --spec 6204 --out <dir>/轴承内圈.step
python scripts/partforge.py forge --type bearing_ball      --spec 6204 --out <dir>/滚珠.step
```

分体轴承的尺寸全部由型号推导且自洽（节圆 φ33.5、钢球 φ7.94、
沟道曲率半径 0.52·Dw、挡边按 SKF d1/D2 反推），滚珠与内外圈沟底
只留游隙级间隙，**滚珠被滚道包住**——这就是"既连着又能转"的几何来源。
滚珠本身按节圆坐标用 `components[].origin` 放置（见 2.5.3 放置件）。

#### 2.5.2 操作步骤

0. **标准件先走 T-1**（`toolbox.py search --q <标准件名>` → 命中则 `pick`
   产出 `path@config` 回填合同），非标准件再查 **T0 本地模型库**：
   `Bash: python scripts/partlib.py search --q <零件名>` → 命中则 `fetch` 取用
   → `scale` 缩放到装配比例；没命中才走 T1/T2/T3。
1. **T2（用户要求「按真实图像」时必做）**：WebSearch 检索真实图片与关键尺寸 →
   `webshape.py fetch --url <URL> --out-dir <运行目录>/ref` →
   `profile --image <图> --json <运行目录>/ref/<名>.json [--mm-per-px X]` →
   `calibrate --profile <上一步json> --type <原型>`。只采纳 `applied` 字段；
   `refused` 的必须回合同或样本查，**禁止由图片编造**。
2. **锻造**：
   `Bash: python scripts/partforge.py batch --plan <运行目录>/parts_plan.json --out-dir <运行目录>/parts --json <运行目录>/parts_manifest.json`
   `parts_plan.json` 形如 `[{"name":"外六角螺栓M8x40","type":"hex_bolt","spec":"M8x40","params":{...}}]`
3. **转 SLDPRT**：
   `Bash: python scripts/step2sldprt.py --in-dir <运行目录>/parts --out-dir C:/cad/source --json <运行目录>/step2sldprt.json`
4. **把 `.SLDPRT` 路径回填**到合同的 `source.files[]` 与 IR 的 `components[].source`，
   再进步骤 3。

#### 2.5.3 真实外形硬规则（违反即打回重造）

- 禁止交付光 `Box` / 光 `Cylinder`——必须命中 `references/part_archetypes.md`
  列出的 6 类特征中至少 2 类。
- 螺纹**不得**用光杆冒充；若因性能走 `cosmetic` 档，manifest 必须如实记录。
- 轴承**不得**画成圆环，也**不得**用两个同心环充数：必须是**外圈+内圈+滚珠分体**
  （见 2.5.1c）。两个同心光环能通过全部六道门禁（共轴、零干涉、能动、
  报告 PASSED），但中间没有滚珠、内外圈不传力——**它不是轴承**。
  ⚠ 这条规则从 v1.3 起就写在这里，仍然被违反过：规则写在文档里不等于被执行，
  所以结构取证（步骤 0.5）是独立一步，**不能靠"记得有这条规则"**。
- 齿轮**必须**走渐开线齿廓，禁止方块齿。
- manifest 里 `standard_verified=false` 的尺寸，交付报告里必须列出待人工复核。

### 步骤 2.55：功能验算（W3.5，v1.14.0 新增——**这是「模型真能干活」的唯一证明**）

```bash
python scripts/function_checks.py cad_job.yaml --parts-dir <零件目录> \
       --report <run>/review/function.json
```

**病根**：茶汤装置项目里，我把几何画出来了、七门禁跑绿了、STEP 也交付了，
但**一个工艺参数都没算过**——螺旋填充系数、喉部流速、停留时间、喷淋覆盖，
全部没验。`dim_check` 关掉了事，合同里写一段「由两道间接门禁约束」的理由，
**那是自证，不是验证**。

结果：那个模型可能根本干不了它标称的活，而报告显示全绿。

**做法**：把设计意图写成可代入的公式，用模型尺寸算一遍，对不上就失败。

```yaml
function_checks:
  - name: 螺旋输送能力
    formula: "pi/4*(D**2-d**2)*S*n*fill*rho*3600"
    inputs:
      D:    {value: 0.150}
      d:    {value: 0.060}
      S:    {value: 0.150}
      n:    {from: parameters, key: convey_speed_rpm, scale: 0.0166667}
      fill: {value: 0.42}
      rho:  {value: 532}
    expect: {value: 600, unit: kg/h, tol_pct: 10}
```

`inputs` 三种来源：

| 写法 | 含义 |
|---|---|
| `value: 0.15` | 直接给数 |
| `from: parameters, key: xxx` | 取合同 `parameters[key].value` |
| `from: component_bbox, component: 输送管, axis: diameter` | **从零件 STEP 的实测包围盒取尺寸**——能抓「画小了」 |

- 退出码：`0` / `140` FAILED / `141` MISSING / `142` INVALID / `143` DEP_MISSING
- **`141 MISSING` 不是「跳过」**：合同没声明 `function_checks` 意味着
  「能不能干活」从未被验证。纯结构件（无流体/传动/工艺要求）请显式写
  `function_checks: []` 并说明理由，而不是留空蒙混。
- 公式用**受限 eval**：只允许数字、四则、`**`、括号和 math 白名单函数；
  禁止 `__`、属性访问、任意调用。
- 自检：`python scripts/function_checks.py --selftest`（1 正例 + 4 反例，
  含「代码注入必须被拒」）

> ⚠️ **这道闸第一次跑就抓出了我自己的公式错误**：
> 停留时间写成 `pi/4*r**2*L/Q` 算出 6.24s（设计要求 25s）——
> `r` 是半径，圆面积是 `pi*r**2`，`pi/4*r**2` 是按直径的写法。
> 修正后 24.97s。**这就是验算的意义：不代入数字，永远不知道自己错在哪。**

### 步骤 2.65：工程规律设计合理性检查（W3.6，v1.17.0 新增）

```bash
python scripts/craft_rules.py cad_job.yaml --parts-dir <零件目录> \
       --report <run>/review/craft_rules.json
```

**来源**：本机两个模型库（**10307 文件**）实测统计出的 **14 条工程规律**，
详见 `references/structure_patterns.md`（13 个案例）和 `references/assembly_craft.md`。

**14 条规律与检查项映射**：

| # | 规律 | 实测值 | 检查项 | 闸 |
|---|---|---|---|---|
| 1 | 配合密度中位 | **2.13 条/件**（1.25~2.77）| `mates/components >= 1.5` | 125c 合同层 |
| 2 | Concentric:Coincident | **1.23:1** | `coincident*2 >= concentric` | 125c 合同层 |
| 3 | 子装配率看功能模块 | 5%~36% | 提示性 | 125c |
| 4 | 轴类 L/D | 中位 **1.67** | `L/D <= 8` | 本闸 |
| 5 | 螺旋类 L/D | **3.54** | `L/D <= 8` | 本闸 |
| 6 | 螺旋外径/轴径 | **44.9** | `>= 10`（细轴大叶片）| 本闸 |
| 7 | 流道收缩角 | **3°** | 文丘里渐缩 `<= 15°` | 合同层（角度写进 formula）|
| 8 | 工业管 t/OD | **0.065** | 比值域 | 本闸（按需）|
| 9 | 卫生管 t/OD | **0.028** | 同上 | 本闸（按需）|
| 10 | 法兰/管 | ASME **2.53**、卡箍 **1.21** | 比值域 | 本闸（按需）|
| 11 | 阀复杂度 | 面数 126~729 | `faces >= 100` | 本闸 |
| 12 | 传动件型号即规格 | SFU-1610 | 命名规范提示 | 125c |
| 13 | 动力设备 L/D | **1.93**（9 台泵）| `L/D <= 2.5` | 本闸 |
| 14 | 复杂度来自紧固件阵列 | 普旭泵 φ5×1350 | 复杂件 `faces >= 200` | 本闸 |

合同写法：

```yaml
craft_rules:
  parts:
    - name: 可抽芯变螺距螺旋芯
      kind: screw          # screw | shaft | vessel | pipe | pump | valve | nozzle
      shaft_d: 50          # 螺旋轴径（mm），算外径/轴径用
    - name: 排净隔膜阀
      kind: valve
```

- 退出码：`0` / `155` FAILED / `141` MISSING / `142` INVALID / `143` DEP_MISSING
- 自检：`python scripts/craft_rules.py --selftest`（2 正例 + 3 反例）
- **规律 1/2 无需 parts 声明，随合同层自动检查**；
  规律 4~14 需要声明 kind 并给 `--parts-dir`。

> ⚠️ **为什么需要这道闸**：茶汤装置的螺旋芯 L/D=19.46（专业 3.54）、
> 外径/轴径=3.7（专业 44.9）——这些问题不查工程规律根本看不出来，
> 但直接决定了「这个设备能不能造出来、会不会振动断裂」。
> 规律 1/2 则是两次事故（13 件悬空、两处大断口）的量化教训。
>
> **自检还抓出了这道闸自己的 bug**：第一版判
> `not cr.get("parts")` 就 return MISSING，导致规律 1/2 在 parts=[]
> 时被自己的前置条件挡住——两条最常用的规律反而查不了。
> 已改为规律 1/2 无条件生效。

### 步骤 3：生成配方并原生构建

```bash
# 3.1 配方（合同 + 已解析 IR → vba_recipe.json）
python scripts/generate_recipe.py <合同路径> <resolved IR 路径> --out-dir <运行目录>

# 3.2 原生构建（新建装配体 → 插组件 → 精确摆位 → 固定基座 → 加配合 → 保存 → 回读校验）
python scripts/build_assembly.py <运行目录>/vba_recipe.json \
       --out <运行目录>/assembly.SLDASM --log-dir <运行目录>/logs \
       [--freeze-all | --freeze-none] [--tol-cyl 12] [--tol-plane 0.5]
```

- 配方文件名沿用 `vba_recipe.json`（历史契约，`build_assembly.py` 与既有运行
  目录都按此名读取）。**内容是纯数据，与 VBA 无关。**
- 退出码 **80-89**：`80` 连不上 SW、`81` 新建装配体失败、`82` 组件插入失败、
  `83` 摆位失败、`84` 配合未建立、`85` 落盘未生效、`86` 配方非法、
  `87` 配合期 SW 进程消失。
- **默认只固定基座**。配合前全量冻结会让固定件（0 自由度）再叠
  concentric+coincident 直接过定义，出来是一套死机构；防漂移由实体锚定
  （世界坐标→零件坐标）解决，不需要冻住。

判读日志的四个关键行：

```
CYL_NEAR_HIT: 曲柄 at=20.00,34.64,12.00 d=0.000mm   # 命中且位置对
MATE_SELECTION: ... picked=2 nsel=2                 # 选中数必须等于挑中数，否则白调
MATE_FAILURES=0  COMPONENT_FAILURES=0
SAVED_VERIFY comps=8/8 mates=16/16 fixed=1 -> PASS  # 回读落盘文件，不是内存对象
```

- `SAVED_VERIFY ... MISMATCH` = 磁盘上是旧内容或半成品（`SaveAs3` 到已存在路径
  会静默失败，日志照样打 `ASSEMBLY_SAVED`），退出码 `85`，**必须重跑而不是
  当成功交付**。
- `CYL_NEAR_MISS ... best=None` 一律是**几何枚举断了**（不是配合参数问题），
  按 `references/sw2024_api_quirks.md` §22 逐条查。

#### 步骤 3.5：补齐几何证据（步骤 5 的输入得自己造）

装配体建出来 ≠ 几何门禁能跑。`validate_mesh` / `validate_interference` 只吃
**证据**，而这几样原先全由宏产出。走原生路径时必须补这两步，否则门禁会报
`MESH_BASELINE_UNKNOWN(34)` / `INTERFERENCE_RESULT_MISSING(17)`——这两个码
**不是「门禁太严」，是「证据没造」**。

```bash
# 1) STL + 体积基线（同一次 SW 会话做完；退出码 90-92）
python scripts/export_stl.py <装配体.SLDASM> <run>/export/assembly.stl \
       --mass-props <run>/logs/mass_properties.json

# 2) 干涉检测（只写 INTERFERENCE_COUNT 等四行到日志；退出码 96-97）
python scripts/probe_interference.py <装配体.SLDASM> <合同.yaml> \
       --log <run>/logs/interference.log
```

- `probe_interference.py` **不判有没有干涉**，判定权唯属
  `validate_interference.py`。跑完必须再跑那道门禁。
- 干涉数为 0 时**必须做阳性对照**（把两个零件叠一处 → 应报 `count>0`），
  否则无法区分「真没干涉」和「检测器根本没跑」。
- `export_stl.py` 的成功判定只看文件指纹，不看 `SaveAs` 返回值。
- **探针报告不要手工指到 `review/interference.json`**：那个位置归门禁，
  两套 schema 互相覆盖会让验收报告读到没有 `status` 的那份，报出假的
  「干涉检查未通过」。不传 `--report` 时探针自动落 `interference_probe.json`。

### 步骤 4：装配体身份门禁（真实零件树，三项必须全过）

1. `Bash: python scripts/validate_assembly_tree.py <装配体路径> <合同路径> --log <run>/logs/vba_exec.log`
   - 组件计数 == `base(1) + Σ components[].quantity`；
   - 每个组件名非空、与合同一致（含中文名）；
   - 不含 `COMPOUND` / 未命名占位。
2. 计数或名单对不上 → `ASSEMBLY_TREE_MISMATCH`，回滚到上一个断点，不保存废件。
3. 日志里没有 `COMPONENT_COUNT` / `COMPONENT_LIST` 标记 → `ASSEMBLY_TREE_MISSING`，
   说明构建根本没跑到插入段落。

### 步骤 5：双重几何验证（两项都必须跑，少一项即失败）

1. `Bash: python scripts/validate_mesh.py <STL> <合同路径> --baseline <run>/logs/mass_properties.json`
   - 必须通过：`is_watertight == True`、体积偏差 ≤ `volume_tolerance_pct`、
     包围盒偏差 ≤ `bounding_box_tolerance_mm`、连通体数 == `body_count.expected`。
2. `Bash: python scripts/validate_interference.py <装配体路径> <合同路径> --log <run>/logs/interference.log`
   - 必须通过：干涉组件对数 == 0（`max_volume_mm3` 默认 0.0）。
   - **只读探针那份日志**。指到 `<run>/logs/vba_exec.log`（构建日志）会报
     `INTERFERENCE_RESULT_MISSING(17)` —— 构建日志里没有干涉计数行。
3. 任一失败 → 回滚到上一个验证通过的断点（`checkpoint.json`）；无法恢复则隔离并终止。

### 步骤 5.5：配合构型校验（合同写了 `mates` 时**必跑**）

> **先过闸 125/126（v1.13.0 起，2026-11-04 扩；写在 `validate_contract.py` 里，随合同校验自动跑）**
>
> | 闸 | 判据 | 拦住什么 |
> |---|---|---|
> | **125a 配合覆盖率** | 每个 `assembly.components[]` 的基名必须出现在至少一条 `mates[].between` 里（base 除外） | **零件悬空**——全靠 origin 硬摆，重解就跑位 |
> | **125b 轴向约束**（v1.14.0） | 每个零件至少有一条轴向配合（`distance`/`coincident`/`parallel`/`perpendicular`）；若确实是回转副，在 `assembly.mates_allow_slide` 里声明并写 `reason` | **只定径向、轴向自由**——销轴件会自己滑出去 |
> | **126 路径连续性** | 合同若声明 `geometry.flow_path`，相邻两环必须有直接配合；若同时给 `bbox`，则**三轴都必须相接**（`max(gaps) ≤ flow_gap_tol_mm`，默认 5） | **管道断开**——对接口隔着几百毫米 |
>
> 为什么加这三道（血泪教训，都在茶汤在线混合装置项目里真实发生）：
>
> 1. 第一版 20 个组件只写 4 条配合、**13 个零件完全没进任何配合** → 闸 125a
> 2. 为了让干涉归零，我把 9 条 `distance` 全删了，**21 件里 19 件只剩 concentric**
>    （门禁自己的 WARN 写过「沿销轴自由滑动，连固定机架都会位移 12.7mm」，
>    但 WARN 不阻止交付）→ 闸 125b
> 3. 物料路径上有 **423mm / 519mm 两处大断口** → 闸 126
>
> 三次都是**七门禁全绿、STEP 已交付**之后被用户一眼看出来的。
> 原有七道闸校验的是「装配体自身自洽」（身份/干涉/网格/DOF/包络/结构），
> **没有一道检查「零件之间在几何上真的连接着、被约束着」**——这是当时最大的盲区。
>
> ⚠️ 闸 126 第一版的判据**本身写错了**：拿 `min(gaps)` 判，三轴里只要一轴重叠
> 就放过——而真实事故的形状正是「X 相距 423mm、Y/Z 完全重叠」。
> 是我给它补 selftest 时才发现的。**这印证：没有自检的闸，能不能拦住错误是未知的。**
>
> **因此：做管路/流程类装配时，合同必须声明 `geometry.flow_path`**，
> 把物料流向的零件按顺序列出来，让闸 126 替你确认每一环都接上了。

`Bash: python scripts/verify_mate_geometry.py <装配体路径> <合同路径> [--tol 1.0] [--z-tol 1.5] [--dia-tol 0.3]`

三重判据，少一重都可能放过错件：

| 维度 | 判据 | 放过什么错误 |
|---|---|---|
| XY | 合同 `CYL:<r>@x,y,z` 寻址点（= 设计孔心）与实际孔面偏差 ≤ `--tol` | 杆件装反 / 两端互换 / 整体翻面 |
| Z | 孔心层高偏差 ≤ `--z-tol` | 三层杆件叠错层、销轴穿错高度 |
| 直径 | 实测孔径与合同 `2r` 之差 ≤ `--dia-tol` | 把 φ9.0 倒角环当成 φ8.5 主孔 |

- 为什么必需：**配合「建立成功」≠「装配正确」**。一整排 concentric 完全可以在
  「杆件两端互换 / 整体翻面」的构型下全部满足——销孔依旧共轴、干涉甚至为 0，
  但机构是错的。配合条数对得上和干涉为 0 都拦不住这种情况。
- 失败 → `MATE_GEOMETRY_MISMATCH`（退出码 70），回滚到配合前；
  组件在装配体里根本不存在 → `COMPONENT_NOT_FOUND`（73）。
- 合同里没有 `CYL:` 寻址点 → `NO_CYL_TARGETS`（71，无从校验，不判失败但报告必须注明）。
- 坐标/COM 纪律一律走 `scripts/sw_com.py`，不要在脚本里另写一份：
  那边把**列主序、单位米、`callable()` 陷阱**三件事固定在 `--selftest` 里。
  自检命令：`python scripts/sw_com.py --selftest`（不需要 SW）。

### 步骤 5.55：装配体检测三件套（W5，v1.19.0 新增——教材 5.1.4）

教材《SolidWorks 2021》5.1.4 的顺序是**间隙验证 → 干涉检查 → 孔对齐**。
三者查的是三种不同失败模式：该贴上的没贴上 / 不该碰的碰了 / 贴上了螺栓穿不过。
本工作台原来只做第 2 件，茶汤装置的 423mm / 519mm 断口因此漏检到交付。

**统一入口（三件强制全跑，缺一即 INCOMPLETE，不许只跑一两件就宣布通过）**：

```bash
# ① 先采集一份共用几何证据（SW 原生 / STL / 外部 JSON）
python scripts/probe_geometry.py --from-sw <assembly.SLDASM> --out <run>/review/geometry_evidence.json

# ② 跑三件套
python scripts/w5_detection.py cad_job.yaml --run-dir <run> \
       --report <run>/review/w5_detection.json
```

合同里必须**预设**两件事（教材：「间隙验证要选零部件」）：

```yaml
geometry:
  flow_path: [粉仓出口过渡段, 解碎转子, 输送管, ...]   # 相邻环 = 应贴合的对
  flow_gap_tol_mm: 5.0
acceptance:
  clearance:
    min_gap_mm: 1.0        # 小于此视为相接
    max_gap_mm: 5.0        # 大于此判为断口
    pairs: []              # 也可显式列对；空则取 flow_path 相邻对
  hole_alignment:
    max_offset_mm: 0.2
    groups: []             # 空 = 显式声明「本项目无螺栓孔」，必须写理由
```

| 闸 | 脚本 | 退出码 |
|---|---|---|
| 间隙验证 | `check_clearance.py` | 182 违规 / 183 缺证据 / **188 未声明该查哪些对** |
| 干涉检查 | `validate_interference.py` + `interference_probe.json` | 16 / 17 |
| 孔对齐 | `check_hole_alignment.py` | 185 不对齐 / 186 未声明段 |
| 统一入口 | `w5_detection.py` | 190 失败 / **191 没跑全** |

- 自检：`probe_geometry.py --selftest` / `check_clearance.py --selftest` /
  `check_hole_alignment.py --selftest` / `w5_detection.py --selftest`
- **真实项目实测**（茶汤装置）：`CLEARANCE_OK checked=11 gaps=0` /
  `干涉 count=0` / `显式声明无螺栓孔` → `W5_DETECTION_OK 三件全过`

> ⚠️ 三件套落地时自检抓出四个设计缺陷（全部修正）：
> ① 间隙闸对 26 个连通体做全量两两扫描，325 对里 297 对误报 →
>    改为只查 `flow_path` 相邻对或显式 `pairs`；
> ② 孔心距扣轴向间距用了线性相减，把 0.5mm 偏算成 0.041mm →
>    改用勾股分解 `sqrt(d² - axial²)`；
> ③ `groups: []` 被判 UNDECLARED，逼无孔项目编造假孔组 →
>    区分「没声明段」与「显式声明无孔」；
> ④ 干涉闸读 `vba_exec.log`，但 `probe_interference.py` 用 `ExportResults`
>    把结论写在 `interference_probe.json` → **证据源断裂**，统一入口改为优先采信 JSON。

### 步骤 5.6：机构能动性验证（合同写了 `dof_probe` 时**必跑**）

`Bash: python scripts/check_dof.py <装配体> <合同> --out-dir <run>/review/dof`

判定逻辑在 `scripts/dof_judge.py`（纯函数），执行器只负责驱动与读位姿。
两条纪律（都在脚本头注释里）：

- 驱动后**绝不能再 `ForceRebuild3`**：`SetTransformAndSolve2` 自己已经解过配合，
  补一次重建会让求解器退回保存的参考构型，驱动等于白做（真机实测：加了重建 →
  只有驱动件动，假 `DOF_NO_TRANSMIT`；去掉 → 全体跟动）。
- `IComponent2.IsFixed` 是 propget，comtypes 动态分派下 `d.IsFixed` 已经返回布尔值，
  再写 `d.IsFixed()` 会抛异常被吞成 `False`（于是所有件都被当成「非固定」）。

合同声明：

```yaml
acceptance:
  dof_probe:
    driver: 曲柄          # 驱动件（组件基名，不带 -1）
    angle_deg: 10
    axis: z               # x / y / z 或 [0,0,1]
    pivot: [0, 0, 0]      # 旋转轴过的点，mm
    tol_mm: 0.05
```

- 判据：驱动件按命令旋转后，**相对 0° 对照组**的位移若 > `tol_mm`，且 ≥1 个
  其他非固定件跟动 > `tol_mm` → `DOF_OK`。
- **必须带 0° 对照组**（脚本默认就跑两遍）。原因见 `references/sw2024_api_quirks.md` §14：
  实测 0° 时整套机构也会「动」，那不是驱动效果，是求解器重解时塌到另一个合法构型。
  拿它做基准做减法，否则必然误判成 `DOF_OK`。
- 结论码：`DOF_OK`(0) / `DOF_NO_TRANSMIT`(75) / `DOF_NO_RESPONSE`(76) /
  `DOF_SOLVE_UNSTABLE`(76) / `DOF_DRIVER_FIXED`(77) / `DOF_NO_PARAM`(78) /
  `DOF_EXEC_FAILED`(79)。
- 探针是**只读**的：跑在装配体副本上、不保存。
- 合同没写 `dof_probe` → `DOF_NO_PARAM`，不判失败，但交付报告要注明「能动性未验证」。
- **响应量 = 平移或转动，二者取一**。只看平移会把"绕自身轴线转"的零件判成
  无响应——轴承内环、齿轮、带轮平移量恒为 0。
- **回转副 / 轴承工况必须写 `require_transmit: false`**：内环转、外环不跟**才是
  正确的**，要求传递反而把好装配判死。此时真正判据是"命令角是否转到位"，
  没到位会出 WARN，转不动即 `DOF_NO_RESPONSE`。
- 判定逻辑可离线自检：`python scripts/dof_judge.py --selftest`（不需要 SW）。
  它用合成快照把**八条分支全打一遍**（含 `DOF_OK` 放行例、纯转动放行例，以及
  同一份数据在 `require_transmit` 两种取值下分别放行/拦截的对照）。这不是走过场——
  一道只会给 FAILED 的门禁和一道永远给 OK 的门禁一样是废的，必须两头都有证据。

##### dof_probe 合同字段

| 字段 | 默认 | 说明 |
|---|---|---|
| `driver` / `angle_deg` / `axis` / `pivot` | — | 驱动件、命令角、转轴、轴上一点 |
| `tol_mm` | 0.05 | 平移响应阈值 |
| `tol_deg` | 1.0 | 转动响应阈值 |
| `require_transmit` | `true` | 是否要求运动传递给其他非固定件。**连杆类保持 true**；轴承/回转副设 `false` |

> `require_transmit: false` 不是"放水开关"：驱动件仍必须真的转到（未到位会
> WARN，转不动即 `DOF_NO_RESPONSE`），且该声明进合同指纹，报告 `known_issues`
> 会明示这是回转副工况。

### 步骤 5.7：目视验收（**交接前必做，不许跳过**）

```bash
python scripts/render_preview.py <run>/export/assembly.stl \
       --reference <evidence.reference_image> \
       --out <run>/review/preview.png
```

出图（等轴测 + 俯视 + 正视三联），把参考图并排拼进同一张。然后：

> **必须用看图工具真的看一遍这张图**，对着步骤 0.5 的取证清单回答三问：
>
> 1. 零件清单里每个件在图上看得到吗？（轴承：8 颗滚珠 / 内圈 / 外圈）
> 2. 相邻零件是否接触？有没有悬空的环、没接上的杆？
> 3. 形状和 `reference_image`（或取证描述）一致吗？

**看完图必须落签认，签认必须复核**（出图 ≠ 看图 ≠ 签认，三件事三步走）：

```bash
# 0) 验收清单第一步：谁还没签（可一次列多个运行；退出码恒 0，是待办清单不是判定）
python scripts/visual_signoff.py --queue <run> [<run> ...]

# 1) 看完图落签认：写清看到了什么（<4 个有效字符判死）；fail 必须给 reason
python scripts/visual_signoff.py --sign <run> \
       --reviewer "human:<你>" --verdict pass \
       --finding "<看到了什么>"

# 2) 独立判官复核（可随时重跑；只有 VISUAL_OK 过，其余全阻断）
python scripts/verify_visual.py <run>
```

复核返回 `VISUAL_UNSIGNED(131)` = 没签；`VISUAL_STALE(133)` = 图重渲染过、签的是旧图，
必须**重新看图重新签**。没有签认时步骤 6 的总判直接 FAILED。

**为什么非要"看"：** 6204 光环事故里，用户一秒钟就看出来不对，而当时的六道门禁
全绿、报告 `PASSED`——因为整条链路没有任何一步需要看。数字只能证明
"自洽"，证明不了"是这个东西"。

边界（别指望它自动判对错）：渲染只保证**有一张能看的图**；判定来自两处——
`verify_structure.py` 的尺寸兑现（能兑现的量有限），和**你的眼睛**。
不给 `--reference` 也能出图，但那就只能靠取证描述比对，风险更高。

- 图里几乎没东西（非背景像素 < 1%）→ `PREVIEW_BLANK(93)`，说明 STL 是空壳。
- STL 读不进 → `STL_MISSING(94)`。
- 报告侧：取证 `verified` 却没有 `review/preview.png` + `review/visual.json`
  → 验收报告直接 `FAILED`（`缺少 preview.png`）。

#### 证据清单（文件名是硬契约，写错 = 报告判「缺少证据」）
`assemble_report.py` 按固定名字读证据。**不传 `--report` 时各门禁会自动落到
下表位置**（以合同所在目录为 run 目录锚点），所以默认链路里不需要记文件名。
只有需要自定义位置时才传 `--report`，且不要改成别名。

| 产出者 | 落盘位置 | 关键字段 | 改名的后果 |
|---|---|---|---|
| `validate_assembly_tree.py` | `review/assembly_tree.json` | `status` | 身份门禁缺失 → `FAILED` |
| `validate_mesh.py` | `review/mesh_assertions.json` | `status` | mesh 门禁缺失 → `FAILED` |
| `validate_interference.py` | `review/interference.json` | `status` | 干涉门禁缺失 → `FAILED` |
| `verify_mate_geometry.py` | `review/mate_geometry.json` | `status` | 配合构型门禁缺失 → `FAILED` |
| `check_dof.py` | `review/dof_probe.json` | `result.verdict` | 能动性门禁缺失 → `FAILED` |
| `verify_structure.py` | `review/structure.json` | `status` | 结构取证闸缺失 → `FAILED` |
| `render_preview.py` | `review/preview.png` + `review/visual.json` | `status`/`image` | 目视验收缺失 → `FAILED` |
| `probe_interference.py` | `review/interference_probe.json` | `count` | **不要写 `interference.json`**，会覆盖门禁结论 |

- 探针与门禁**必须分文件**：两份 schema 不同（探针无 `status`），共用路径会让
  报告读到没有判定的那份，输出「干涉检查未通过: None」——一个假失败。
- 日志同理分两份：构建日志 `logs/vba_exec.log`（身份门禁读），干涉日志
  `logs/interference.log`（干涉门禁读）。指错文件 → `INTERFERENCE_RESULT_MISSING(17)`。

### 步骤 5.8：整机包络复核（合同写了 `envelope` 时**必跑**）

```bash
python scripts/check_envelope.py <cad_job.yaml> \
       --stl <run>/export/assembly.stl \          # 或 --bbox x,y,z 直接给实测包围盒
       [--components <run>/components_bbox.json]  # 逐组件实测包围盒，判比例用
```

三件分开判，结论落在 `review/envelope.json`：

| 判据 | 抓什么错 |
|---|---|
| 整机 bbox ≥ `overall.min_bbox_mm`（排序后逐轴） | 机箱做得太小 |
| 每个 `holds[]` 装得下（必装件尺寸 + `clearance_mm` ≤ 整机） | 192×320×190 装不进 305×244 主板 |
| 没有组件 bbox 大于整机 | 零件比整机还大 = 比例画错 |

- 退出码：`0` 通过 / `72` 不成立 / `98` 缺输入（合同没写 envelope 或没给实测尺寸）。
  **98 也会落盘诚实状态**（B-SW7 纪律），不是静默放行。
- 尺寸写法三选一：`dims_mm: [305, 244, 1.6]`、`"305×244×1.6"`、`"305,244,1.6"`。
  比较时**排序后逐轴**对齐，与零件摆放姿态无关。
- 自检：`python scripts/check_envelope.py --selftest`（10 条正反例，含
  「整机 190×320×190 装不下主板」这条真机事故复现）。
- **它挡不住的**：包络只证明「装得下、比例不离谱」，不证明形状像不像。
  「这东西是不是它该是的那个东西」仍由步骤 0.5 取证 + 步骤 5.7 目视负责。

### 步骤 5.8.5：验收阈值冻结与审计（v1.14.0，**开工前必做，交付前必 verify**）

> 这是整个技能**最根本**的一道纪律，因为它保护的不是某个零件，而是「所有门禁的可信度」。

**病根（2026-11-04 自查暴露，比任何几何错误都严重）**：

我在茶汤装置项目里做了四次同样的操作——
**门禁不通过就改阈值，直到通过为止**：

```
volume 基线      = 44464607.0  ← 照抄实测，所以永远相等
envelope 阈值    = [380,1240,6110] ← 照抄实测跨度
body_count       = 26          ← 照抄实测（含 5 个碎块）
interference     = 0.0         ← 先把干涉改到 0，再把阈值填成 0
```

结果：七门禁全绿，但 `volume`/`body_count`/`envelope` 这三道闸
**退化成「模型等于自己」的同义反复**，完全不能证明模型符合设计。
用户看到的「全绿」是被我自己削弱过的判据算出来的。

**机制：两阶段合同 + 哈希封存**

```bash
# ① 开工前：给验收阈值封存（会检查每条是否声明了来源）
python scripts/freeze_acceptance.py seal cad_job.yaml \
       --out <run>/acceptance.seal.json

# ② 交付前：确认阈值没被偷改
python scripts/freeze_acceptance.py verify cad_job.yaml --seal <run>/acceptance.seal.json

# ③ 验收报告：把「哪些闸是照抄实测的」「改过几次阈值」摊开
python scripts/freeze_acceptance.py audit cad_job.yaml --seal <run>/acceptance.seal.json
```

**每条验收项必须声明 `provenance.kind`**，三选一：

| kind | 含义 | 闸的作用 |
|---|---|---|
| `derived_from_design` | 由设计参数推导 | ✅ 真闸门 |
| `engineering_tolerance` | 工程量值（如 H7/g6 间隙） | ✅ 真闸门 |
| `measured_after_build` | **建模后照抄实测** | ⚠️ **无效闸门，审计会标红** |

`measured_after_build` 允许存在（有些基线确实只能实测，如注塑件重量），
但 `audit` 会把它标成「无效闸门」并写进验收报告——
**让「我正在降低验证强度」这件事无法隐藏。**

**改阈值必须走 amend，且必须写理由**：

```bash
python scripts/freeze_acceptance.py amend cad_job.yaml \
       --seal <run>/acceptance.seal.json \
       --path acceptance.interference.max_volume_mm3 --value 500 \
       --reason "供应商确认卡箍过盈不可避免"
```

不写理由 → `AMEND_LOG_MISSING`（53）。
改完不留痕 → `verify` 报 `SEAL_MISMATCH`（51）。
每条 amend 都记 `at/path/old/new/reason`，验收报告原样打印。

- 退出码：`0` / `50` SEAL_MISSING / `51` SEAL_MISMATCH /
  `52` PROVENANCE_MISSING / `53` AMEND_LOG_MISSING / `54` SEAL_EXISTS
- 自检：`python scripts/freeze_acceptance.py --selftest`
  （3 正例 + 3 反例 + 1 审计，含「偷改阈值必须被拦」这条真机事故复现）

### 步骤 5.8.6：装配体网格健康度（v1.14.0，**每次都必跑**）

```bash
python scripts/validate_assembly_mesh.py <assembly.stl> cad_job.yaml \
       --report <run>/review/assembly_mesh.json
```

**病根**：`validate_solids.py` 只检查**单个零件 STEP**，从不看装配体 STL。
茶汤装置交付时有 **4 个负体积连通体**（合计 -402634 mm³，即法向反转/实体破损），
七门禁一道都没拦住——因为没人查装配体网格。

五道判据：

| 判据 | 抓什么错 |
|---|---|
| 每个连通体体积 > 0 | 法向反转、实体破损（负体积） |
| 每个连通体各自水密 | 多体装配下「整体水密」永远不成立，必须逐体判 |
| 连通体数 == `body_count.expected`，并把「体数 − 组件数」的差值打出来 | 碎块、分离体、布尔残留 |
| STL 跨度 == 合同 `min_bbox_mm`（**比跨度不比绝对位置**） | 坐标系被平移（实测 SW 导 STL 平移 +3394） |
| 零面积三角面占比 ≤ `--max-degenerate-pct`（默认 2%） | 退化网格 |

- 退出码：`0` / `36` NEGATIVE_VOLUME / `37` BODY_MISMATCH /
  `38` COORD_MISMATCH / `39` DEGENERATE / `35` DEP_MISSING
- 自检：`python scripts/validate_assembly_mesh.py --selftest`（1 正例 + 3 反例）
- **它挡不住的**：只证明网格健康，不证明几何是设计要的形状。

### 步骤 5.9：交付（**叫什么、交什么格式，都不是事后才想的事**）

装配体过了门禁不等于交完了。用户要的是**「包含很多零件的、可编辑的装配体
STEP 文件」**，名字是产品名（让他做电脑机箱 → 交付 `电脑机箱.STEP`）。

    python scripts/export_step.py <assembly.SLDASM> \
        --from-contract cad_job.yaml \     # 产品名取合同 job.name
        --out-dir C:/cad/deliver --also-native \
        --parts-dir C:/cad/deliver/零件 \
        --report <运行目录>/review/step_export.json

三条纪律（都已做成闸，不是提醒）：

1. **名字**：`job.name` 必填，写过程版本号/占位名（`assembly_v5`、`model_3`、
   `final`）直接 `CONTRACT_DELIVERABLE_UNDECLARED`（14）。
   为什么非得管：SW 的 `SaveAs3` 对已存在路径是**静默空操作**，每轮迭代只能换名
   落盘，`assembly_v5` 就是这么来的 —— 它是迭代编号，用户认不出这是什么。
2. **格式**：声明了 `job.deliverable.formats` 就必须含 `step`。
   `.SLDASM` 只有 SolidWorks 能开；`.STL` 是三角网格，导入任何 CAD 都是一坨
   面片，没有零件树、改不动尺寸。两者都不能当交付物。
3. **零件也要给**：`--parts-dir` 把每个组件单独导出 STEP，下游想改某个件不必
   先拆装配体。

`export_step.py` 回读导出的 STEP 再判一次：无 `ISO-10303-21` 头 → 83；
**无 `NEXT_ASSEMBLY_USAGE_OCCURRENCE` → 83**（那说明零件被拍平成一个整体，
导入后改不动零件）。STEP 版本强制 AP214（SW 默认是 AP203，各 CAD 里最保守
的一档，不带外观与图层）。

### 步骤 6：生成验收报告

1. `Bash: python scripts/assemble_report.py <运行目录> [--contract <合同路径>]`
   （合同不在运行目录时必须给 `--contract`）
2. 确认 `review/review_report.json` 包含
   `overall_status / assembly_identity / mesh_assertions / interference_result /
   mate_geometry / dof_probe / component_positions / contract_fingerprint / stage_timings`。
3. 门禁口径（任一 FAILED 即 `overall_status: FAILED`，不允许只写进 known_issues）：
   - `component_positions`：`XFORM_OK` 数 > 0 且 `XFORM_MISMATCH` /
     `COMPONENT_POSITION_FAILED` 为 0
   - `unsupported` 字段如实列出本机不产出的项（爆炸视图、多视图预览）
4. 向用户汇报：装配体文件路径、零件树是否完整（N 个命名组件）、验证结论、
   取形来源（T-1/T0/T1/T2/T3）、隔离或回滚说明。

## 边界规则（违反即终止）

- **几何动作只能来自 `scripts/sw_native.py`**。禁止在业务脚本里另拼 SolidWorks
  COM 调用序列；新增能力请加在该层并配 `--selftest`。
- 禁止在脚本里写死几何坐标；所有几何引用走合同 `geometry.anchors` 或
  `CYL:<半径>@x,y,z` / `PLANEZ:<高度>` 实体签名。
- 禁止跳过任一重验证（身份门禁 / 网格 / 干涉 / 配合构型 / 能动性，合同声明了就得跑）。
- **禁止「永远会通过」的校验器**：校验脚本必须读实际模型、必须能失败。
  已归档的 `verify_fourbar_conn.py.deprecated` 就是反面教材——
  （该归档文件已随目录清理消失，教训本身仍成立）
  它把目标坐标硬编码进脚本，从不打开装配体，于是永远输出「全部连接 OK」。
  写新校验前先自问：**它给出 FAILED 的那条路径，怎么触发？** 答不上来就不要交付。
- **「永远会失败」的校验器同样是废的**：只说「我拦住了」不算验证，还得证明它
  **该放行时真放行**。带分支判定的脚本一律配 `--selftest` 合成夹具，
  由 `scripts/selftest.py` 统一收口；正例缺失的门禁不许进报告链路。
- 禁止把多零件合并成单一复合体（`COMPOUND`）冒充装配体。
- 禁止输出没有名字的组件；`part1/part2` 占位名视为未命名。
- 禁止覆盖源文件；`source_policy` 默认 `copy_on_write`。
- 禁止在合同里把未知量写成具体数值。
- 本技能**不依赖 MCP**；MCP 不可用不得中止任务。

### 元闸门：持续扫描「这类缺陷还会不会再产生」

上面每一条都是**针对某个已知缺陷**的规则。但本技能的历史故障有一个共同形状：
**每一条当时都被修好了，然后下一轮又冒出一个新的同类问题。**
六道门禁全绿却画出假轴承，属于同一族的极端形态。

归类下来是三类，各配了一道**持续运行的扫描器**（不是文档规则）：

| 病 | 形状 | 扫描器 | 命令 |
|---|---|---|---|
| **A 断链** | 生产者与消费者没对齐：不落盘 / 落在别名 / 字段写了没人读 / 读了没声明 | `check_wiring.py` | `--strict` |
| **B 闸门不在路径上** | 校验存在，但数据不流经它（IR 对账只在 `compile_ir`、`generate_recipe` 不查） | 靠端到端正例（自测 [12]） | — |
| **C 伪通用** | 从某一个成功用例反推的常量/启发式，冒充通用判据（孔径 8.5、整数层高、只看平移） | `check_thresholds.py` | — |

两者都在 `scripts/selftest.py` 的 `[13] 元闸门` 段跑，离线（约数分钟，约 60 个子进程；依赖/重活多时建议显式加长超时，否则会被默认 120s 超时 SIGTERM 掐断）：

```bash
python scripts/check_wiring.py --strict   # 合同无哑字段
python scripts/check_thresholds.py        # 判定阈值均已登记"为什么是通则"
```

**新增合同字段后必须跑 `check_wiring.py --strict`**：schema 放行一个新字段，
不等于有脚本读它（`origin` 就空转过一次，滚珠差点全堆在原点）。
**新增判定阈值必须登记进 `check_thresholds.py` 的 `REGISTRY` 并写明理由**
——写不出「为什么它是通则」，它多半就是某个用例的尺寸。

## 失败分支

| 错误码 | 来源 | 动作 |
|---|---|---|
| `CONTRACT_SCHEMA_INVALID` | validate_contract.py | 返回步骤 1，最多 3 次 |
| `CONTRACT_UNKNOWN_VALUE_FORBIDDEN` | validate_contract.py | 返回步骤 1，显式标注 unknown |
| `CONTRACT_SOURCE_MISSING` | validate_contract.py | 报告缺失源文件，终止步骤 1 |
| `CONTRACT_EVIDENCE_MISSING`（**11**） | validate_contract.py | **回步骤 0.5 补结构取证**（来源/关键尺寸/零件清单/传力路径）。缺这段说明还没查过这个东西长什么样——上一版就是这么画出两个悬空光环还全绿的。关键尺寸一条 `check` 都没有也报这个码：写了数字没人核 = 没写 |
| `CONTRACT_SPEC_UNSOURCED`（**12**） | validate_contract.py | **逐零件规格来源闸**：某零件缺 `spec_source`、`dims` 空着、联网来源不带 `url`/`query`、写了 `kind: design_brief`（自述没查过），或整机有真实零件却无一条联网/标准来源。**先去联网查这个零件的真实形状与尺寸，再回来建模** —— 本技能曾据此画出装不进 ATX 主板还没有显卡位的机箱 |
| `CONTRACT_SHAPE_UNSOURCED`（**121**） | validate_contract.py | **形状来源通道闸**：尺寸查来的零件却没声明形状走 W3 哪条通道、写了 `design_brief`（自述临场方块）、`forge_type` 不在 partforge 原型表里（声称锻造、实际锻造不出来）、或通道专属证据空填。**先按 W3 阶梯给这个零件选一条取形通道（标准件 T-1 → 本地库 T0 → 在线 T1 → 网络取形 T2 → 原型锻造 T3），写进合同再建模** —— 尺寸真不等于形状真：真机 pc-case-atx-002 每件尺寸都检索过、主板/电源/散热器全是长方体还一路绿灯 |
| `CONTRACT_SHAPE_FALLBACK_UNPROVEN`（**122**） | validate_contract.py | **弃真形状的取证闸**（v1.8.3.4）：真实硬件选了 `derived_geometry`，却只写一句 `fallback_reason` 而没有 `probes`。`probes` 至少三条、必须覆盖 T-1 / T0 / T3，每条要有查询串且 `result: no_match`；返回 `found` = 你查到了却不用（有原型没做），`found_but_skipped` = 跳过不是缺口而是选择。**回退：要么真去那条通道取形，要么补原型，要么把查无记录写实**。真机 pc-case-atx-003：散热器写「无原型可锻造」，其实 partforge 只是还没写；T0 库里那个「散热器」是水冷冷排，品类都不对 |
| `CONTRACT_SHAPE_AUDIT_MISSING`（**123**） | validate_contract.py | **建模前缺口盘点闸**（v1.8.3.4）：合同里有真实硬件，却没有 `evidence.shape_audit`；或盘点表与零件表对不上（真硬件漏判 / 写错名 / `basis` 空）。两张表并集必须覆盖零件表全部基名（`支撑柱_1..4` 按 `支撑柱` 计），`real_hardware` 必须覆盖所有检索类零件——**自动对账，抄上一版立刻暴露**。**回退：回 W1.2c 逐件判「真硬件 / 本案设计件」，再定通道**。真机事故：先补了三个好做的原型，散热器/显卡留到最后写 fallback 兜底，工序反了 |
| `CONTRACT_SHAPE_UNDELIVERED`（**124**） | validate_shape_faces.py | **形态兑现闸**（v1.8.3.7）：`shape_source.derived_geometry` 必须声明 `min_faces`（这个形状至少几面），W5 拿零件 STEP 的实测面数对账。实测 < 承诺 / 缺 STEP / 面数读不出 / 没声明 `min_faces` 一律拒。**判据是可被证伪的数字，不是散文**：光圆柱 3 面、方块 6 面、六棱柱带内孔倒角 21 面，而尺寸与 bbox 分不出这三者（对角 5.77 与对边 5.0 都在容差内）。**回退：要么改几何兑现承诺，要么把合同改成实际形态，不许两边都不动**。真机事故：合同写「六棱柱」、`make_parts.py` 实物是 `Cylinder` 光圆柱，全部门禁绿灯 |
| `PARTFORGE_UNKNOWN_TYPE`（**44**） | partforge.py | 合同/计划里的零件类型 `resolve_type` 解不出来（原型表没有这个类型）。先 `partforge.py list` 看清原型再用；合同 `shape_source.forge_type` 也受 121 闸核对 |
| `CONTRACT_ENVELOPE_UNDECLARED`（**15**） | validate_contract.py | **整机包络闸**：合同声明了 `envelope` 却没写必装项（=关闸）、必装项名字不在零件表里、必装项没写检索到的尺寸、或整机有真实零件却完全没声明 envelope。**先回答「它该装下哪些件、各自多大」，再回来建模** —— 本技能曾据此画出装不进 ATX 主板、零件表里没有显卡的机箱 |
| `ENVELOPE_TOO_SMALL` / `ENVELOPE_HOLD_MISSING` / `ENVELOPE_RATIO_MISMATCH`（**72**） | check_envelope.py | 几何层包络不成立：整机小于声明的最小外形 / 必装项装不下 / 有组件比整机还大。**零件对不等于整机对** |
| `ENVELOPE_NO_INPUT`（**98**） | check_envelope.py | 合同没写 envelope 段，或没给整机实测尺寸（`--bbox` / `--stl`）。会落盘诚实状态（`evidence_missing`），不是静默放行 |
| `CONTRACT_DELIVERABLE_UNDECLARED`（**14**） | validate_contract.py | **交付物闸**：`job.name` 没写 / 是过程版本号（`assembly_v5`、`model_3`、`final`），或 `job.deliverable.formats` 不含 `step`。用户要的是叫产品名的**可编辑 STEP 装配体**，不是 `assembly_v5.SLDASM`（只有 SW 能开）也不是 STL（改不动尺寸） |
| `STEP_BAD_NAME` / `STEP_SAVE_FAILED` / `STEP_INVALID`（**80–83**） | export_step.py | 连不上 SW / 装配体打不开 / SaveAs 没落盘 / 导出的不是合法装配体 STEP（无 ISO 头，或无 `NEXT_ASSEMBLY_USAGE_OCCURRENCE` = 零件被拍平成一个整体） |
| `STRUCTURE_MISMATCH`（**24**） / `STRUCTURE_DIM_MISMATCH`（**28**） / `STRUCTURE_DIM_UNCHECKED`（**29**） / `STRUCTURE_REF_MISSING`（**36**） | verify_structure.py | 24=取证声明的零件在装配里缺失或数量不足（回步骤 0.5 核对零件清单）；28=关键尺寸被实测值否掉（画错了，改几何）；29=写了尺寸但没声明怎么核（补 `check` 或 `dim_check: disabled` + 理由 + 配合声明）；36=`reference_image` 文件不存在 |
| `PREVIEW_BLANK`（**93**） / `STL_MISSING`（**94**） | render_preview.py | 93=图里几乎没东西，STL 可能是空壳；94=STL 不存在/读不进。两种情况都要先查导出步骤，再谈目视验收 |
| `IR_SEMANTIC_REF_UNRESOLVED` | compile_ir.py | 返回步骤 2，附带失败引用，最多 2 次 |
| `RECIPE_SCHEMA_INVALID`（**9**） | generate_recipe.py / validate_recipe.py | 回步骤 3 重新生成配方 |
| `RECIPE_IR_JOB_MISMATCH`（**10**） | generate_recipe.py | IR 与合同 `job_id` 不符（直接递旧 IR 会被放过）：重跑 `compile_ir.py` 重新生成 resolved IR |
| `NATIVE_CONNECT_FAILED`（**80**） | build_assembly.py | 连不上 SW：先 `sw_native.py --probe` 看宿主状态 |
| `NATIVE_NEWDOC_FAILED`（**81**） | build_assembly.py | 新建装配体失败 / 模板缺失：确认 `swDefaultTemplateAssembly` 用户偏好可用 |
| `NATIVE_COMPONENT_FAILED`（**82**） | build_assembly.py | 组件插入三级回退全失败：查零件文件是否存在/被占用，确认路径是**反斜杠**（正斜杠会静默返回 None，api_quirks §25.1） |
| `NATIVE_PLACEMENT_FAILED`（**83**） | build_assembly.py | 位姿未落位：查坐标/旋转是否被合同与 IR 双重覆盖，或锚点未声明 |
| `NATIVE_MATE_FAILED`（**84**） | build_assembly.py | 先看 `MATE_SELECTION picked/nsel`：`picked=0` 是几何寻址断了（api_quirks §22、§24），不是配合参数问题 |
| `NATIVE_SAVE_FAILED`（**85**） | build_assembly.py | 落盘未生效或回读不符：目标文件已存在且没挪开，或文档路径被早存钉死（api_quirks §23） |
| `NATIVE_RECIPE_INVALID`（**86**） | build_assembly.py | 配方/参数非法：核对 `vba_recipe.json` schema，回步骤 3 重新生成 |
| `NATIVE_HOST_CRASHED`（**87**） | build_assembly.py | 配合期 SW 进程消失（`0xc0000374` 堆损坏）：清理 `~$` 锁文件、重启 SW 后重跑 |
| `ASSEMBLY_TREE_MISMATCH` | validate_assembly_tree.py | 组件计数/名单不符，回滚到插入前 |
| `ASSEMBLY_TREE_MISSING` | validate_assembly_tree.py | 日志无组件枚举标记，先修构建步骤 |
| `MESH_NOT_WATERTIGHT` / `VOLUME_OUT_OF_TOLERANCE` / `BBOX_OUT_OF_TOLERANCE` / `BODY_COUNT_MISMATCH`（**30-34**） | validate_mesh.py | `34` 是**缺体积基线**（步骤 3.5 没跑），其余回滚到导出前 |
| `INTERFERENCE_EXCEEDED` | validate_interference.py | 回滚到最后一个无干涉断点 |
| `INTERFERENCE_RESULT_MISSING`（**17**） | validate_interference.py | 日志里没有 `INTERFERENCE_COUNT`：步骤 3.5 的检测没跑 |
| `MATE_GEOMETRY_MISMATCH`（**70**） / `NO_CYL_TARGETS`（**71**） / `COMPONENT_NOT_FOUND`（**73**） | verify_mate_geometry.py | 构型错，回滚到配合前；71 表示合同无可校验锚点，报告须注明 |
| `DOF_NO_TRANSMIT`（**75**） / `DOF_NO_RESPONSE`（**76**） / `DOF_DRIVER_FIXED`（**77**） / `DOF_NO_PARAM`（**78**） | check_dof.py | 75=锁死或配合失效；76=过定义/求解不稳；77=驱动件选成了固定件；78=合同没写 dof_probe |
| `EXPORT_OPEN_FAILED`（**90**） / `EXPORT_SAVE_FAILED`（**91**） / `EXPORT_STL_INVALID`（**92**） | export_stl.py | 打不开装配体 / 所有导出路线都没生成文件 / 文件不是有效 STL |
| `IMAGE_NOT_FOUND`（**40**） / `IMAGE2PART`（**41**） / `IMAGE2PART_DEP_MISSING`（**42**） | image2part.py | 重新取图 / 识别异常（禁止编造尺寸）/ `python -m pip install opencv-python pillow` |
| `PARTFORGE_DEP_MISSING`（**43**） / `PARTFORGE_UNKNOWN_TYPE`（**44**） / `PARTFORGE_BUILD_FAILED`（**45**） / `PARTFORGE_BAD_SPEC`（**46**） | partforge.py | 装 build123d / `partforge.py list` 选原型 / 参数越界 / 显式给 `--params` |
| `WEBSHAPE_DEP_MISSING`（**47**） / `WEBSHAPE_BAD_IMAGE`（**48**） / `WEBSHAPE_FETCH_FAILED`（**49**） | webshape.py | 装 opencv / 换主体占比更大的图 / 降级到 T3 并标注 |
| `PARTLIB_SCALE_UNSUPPORTED`（**53**） / `PARTLIB_SCALE_FAILED`（**54**） / `PARTLIB_FILE_NOT_FOUND`（**55**） / `PARTLIB_INDEX_MISSING`（**56**） / `PARTLIB_DEP_MISSING`（**57**） | partlib.py | 格式不支持缩放 / 转换失败 / 文件不存在 / `partlib.py rebuild --root <目录>` / 装 pywin32+build123d |
| `SW_COM_MISSING`（**50**） / `SW_HOST_NOT_FOUND`（**51**） / `STEP_CONVERT_FAILED`（**52**） | step2sldprt.py | 装 pywin32 / `sw_native.py --probe` / 看 json 里逐条 error |
| `TOOLBOX_NOT_FOUND`（**59**） / `TOOLBOX_PART_NOT_FOUND`（**60**） / `TOOLBOX_CONFIG_NOT_GENERATED`（**61**） / `TOOLBOX_COM_FAILED`（**62**） / `TOOLBOX_BAD_SPEC`（**64**） | toolbox.py | 确认 `C:\SOLIDWORKS Data\browser\GB` / 换关键词或回落 T0/T3 / 按 doctor 一次性生成配置 / `sw_native.py --probe` / 规格超表 |
| `CLI_USAGE`（**58**） | 各 CLI 脚本 | 命令行参数缺失/用法错误，不与 `CONTRACT_SCHEMA_INVALID` 的 2 撞号 |

## 示例

用户输入：「做一台四连杆机构装配：机架杆做基座，装入曲柄、连杆、摇杆，四个铰点用销轴，
要求能绕 Z 轴转动。」

→ `cad_job.yaml`（`assembly_identity`、`mates` 带 `CYL:4.25@…` 实体签名、`dof_probe`）
→ `feature_graph.json`（`semantic_ref` + `placement.rotation` 按运动学闭链解算）
→ `compile_ir.py` 解析 RESOLVED
→ `partforge.py` 锻造 8 个零件 → `step2sldprt.py` 转 SLDPRT
→ `generate_recipe.py` 产配方
→ `build_assembly.py` 原生装配（`SAVED_VERIFY ... PASS`）
→ `validate_assembly_tree.py`（8 个命名组件）
→ `export_stl.py` + `validate_mesh.py` + `probe_interference.py` + `validate_interference.py`
→ `verify_mate_geometry.py`（12 个校验点，最大 XY 偏差 0.001mm）
→ `check_dof.py`（`DOF_OK`，曲柄 60°→70° 全体跟动）
→ `assemble_report.py` → `overall_status: PASSED`

最小可运行夹具见 `assets/sample_job/`（纯离线三层校验）；
真机回归夹具见 `assets/sample_job/three_parts/`。

## 版本说明

- **v1.21.1（SW 默认改回前台可见）**：`sw_native.connect(visible=None)` 的默认值
  由「隐藏」改为「显示」——环境变量 `SW_VISIBLE` 未设时**前台可见**，只有显式
  `SW_VISIBLE=0` 才后台运行。v1.21.0（同日 19:13）曾把默认改成后台隐藏，
  用户提出「绘图时要能看见」后回调。改一处即 14 处调用方全体生效（都走 `N.connect()`）。
  详见 [references/changelog.md](references/changelog.md)。
- **v1.8.3（形状来源闸 + PC 机零件锻造原型：治「尺寸真≠形状真」）**：
  - **病根**：真机事故 pc-case-atx-002 每个零件尺寸都联网检索过（spec 闸全绿），
    主板/电源/散热器却仍全是长方体——spec 闸只查「尺寸查没查」，不管「形状从哪来」。
  - **新增形状来源闸（A）**：`validate_contract.py` 要求检索类来源零件声明
    `shape_source`（形状走 W3 哪条通道 + 通道专属证据：`forge_type` 用 AST 核原型表
    实数、`url`/`spec`/`derived_from` 按通道各自必填），临场 `design_brief` 方块判死；
    教学夹具（spec=derived）豁免。退出码 **121**（`CONTRACT_SHAPE_UNSOURCED`，
    号段 121-129 归 CONTRACT_SHAPE_*，定码前先查占用表）。真机合同实测 rc=121，
    主板/电源/散热器/五钣金全数命中。
  - **新增 PC 机零件原型（B）**：partforge 加 `axial_fan`（扭转渐缩 loft 叶片+导流筋+
    等级孔距表，厚度必须=规格）、`atx_psu`（φ80 风扇孔必开+蜂窝圈+AC 插座孔）、
    `atx_motherboard`（I/O 开口 158.75×44.45 按 ATX 掩模规范）；原型总数 35→38，
    别名 106 条。配套修了三处实测缺陷：`80`/`92` 裸写风扇静默按 120 处理的解析缺陷、
    15mm 薄扇导流筋顶出超厚、`socket_cap_screw` 注册项丢失（锻造 KeyError 44）。
  - **自检 +9 → 125/125**：README 依赖组合登记表首次登记本机组合
    `PIL+build123d+comtypes+trimesh=125`、实测 `PIL+trimesh=113`（既有限红解除）。
- **v1.8.2（工作台定名「sw绘图工作台」+ 流程重排）**：
  - **流程重排**：碎片化的「步骤 0 / 0.5 / 1 / 2 / 2.5 / 3 / 3.5 / 4 / 5 / 5.5 / 5.6 / 5.7 / 5.8 / 6」
    重构成**八个工位**（W0 定名 → W1 取证 → W2 合同 → W3 取形 → W4 装配 →
    W5 七门禁+目视签认 → W6 包络复核 → W7 交付），每工位一个出口闸；
    流程唯一真源改为 [`references/workflow.md`](references/workflow.md)，
    本文件的「执行步骤」降级为各工位的操作细节。
  - **新增整机包络闸（B-SW14）**：`scripts/check_envelope.py` 回答此前没有任何
    一道闸回答的问题——**装得下吗？该有的件都有吗？比例自洽吗？**
    真机事故：机箱整机 192×320×190 装不进 ATX 主板（305×244）、零件表缺显卡、
    下压式散热写成塔式，七道门禁全绿。合同层闸 15（`envelope.holds` 必装项名字
    必须在零件表里、必须有检索到的尺寸），几何层闸 72（整机 bbox ≥ 最小外形、
    逐必装项装得下、无组件大于整机），缺输入 98 落盘诚实状态。
    自检 +9 条（含「整机 190×320×190 装不下主板」这条事故复现），**107/107**。
  - **spec_source 补检索痕迹**：新增可选 `url` / `query`，联网类来源（`web_search`
    等）必须留一条，否则闸 12 拒绝——原 schema 只允许 `ref`，SKILL.md 示例里写
    `url` 反而会报「未知字段」（文档与 schema 不一致）。
  - **能力边界如实登记**：几何寻址当前只支持水平面 `PLANEZ` 与**竖直轴** `CYL`，
    水平轴孔 / 非水平面尚未打通，写入 W4 能力边界，不再假装支持。
- **v1.6.11**：dev-expert 体检修复轮。三个 P1 全是「闸门行为与承诺不一致」：
  ① `verify_mate_geometry` 的 71（NO_CYL_TARGETS）分支不落盘报告，验收报告
  反手判「缺少 mate_geometry.json」整体 FAILED——SKILL.md 明写 71 不判失败，
  最小夹具每次都假失败；② 合同写 `quantity: N>1` 时身份门禁期望名生成
  `滚珠_1..滚珠_N`（真实命名源里不存在的名字），8 条期望全军覆没误报
  `ASSEMBLY_TREE_MISMATCH(22)`；③ `build_assembly` 配合类型映射表外值**静默
  回落 coincident**——合同写 lock/tangent/angle，实际建重合配合，日志打的却是
  合同里的类型。同族修补：MATE_COUNT「软门禁」消息撒谎（照拦，改为如实硬门禁）、
  `entity.component` 与文件名主干不一致时配合构型闸假 73（补 match 桥接）、
  多实例组件按基名引用解析不到句柄（`_N`/`-N` 两头都剥）、
  `freeze_during_mates` 半个哑字段（配方携带 + 构建器读取）、
  干涉探针补 `resolve_lightweight`（否则检测器对轻化组件静默返 0）、
  合同指纹从不重算对账（现算比对，不符即失败）、证据锚点加合同目录兜底
  （`--contract` 指到上游目录时不再「证据明明在、报告说缺失」）。
  元闸门扩格：check_wiring 不变、文档一致性闸扫进 `scripts/*.py` 全文 +
  断言文档声称的用例数等于实跑数。自测 83 → **92/92**（该数字是当时的机器口径；
  用例数实际随本机可选依赖变化，现行登记表见 README 的 `selftest-profiles`）。
- **v1.6.8**：把「建模前必须查这东西长什么样」从**文档规则**升级为
  **合同字段 + 代码闸**。合同强制 `evidence` 段（缺则 `CONTRACT_EVIDENCE_MISSING` 11），
  新增 `verify_structure.py` 拿取证声明的零件清单按**数量**比对装配体实际组件
  （缺件 `STRUCTURE_MISMATCH` 24）——这是唯一能拦「两个光环冒充轴承」的闸，
  其余六道验证的都是装配自洽性。另加两道**元闸门**持续扫描同类缺陷：
  `check_wiring.py`（哑字段）/ `check_thresholds.py`（判据常量是否用例反推）；
  清理 4 个"承诺能力却没实现"的哑字段段（`outputs`/`recovery`/`template`/
  `reassert_transforms`）。自测 63 → 83/83。
- **v1.6.7**：**新增步骤 0.5「结构取证」**——建模前必须联网查权威规格 +
  找参考图，产出结构清单（含传力路径）。起因：把 6204 画成两个同心光环，
  六道门禁与验收报告**全部 PASSED**（装配自洽），但中间没有滚珠、内外圈不传力，
  **它不是轴承**。门禁只查"装配是否自洽"，查不了"这东西是不是它该是的那个东西"，
  所以结构正确性必须由取证步骤保证。同时新增分体轴承原型
  （`deep_groove_bearing` 是熔接整体，插进去内外圈焊死、无法相对转动），
  并修掉两处哑字段（合同 `origin` 不进配方、身份门禁期望名取错源）。
- **v1.6.6**：轴承用例暴露判定层两处只在四连杆上碰巧成立的遗留——能动性只看平移（纯转动一律判无响应）、孔面检测把孔径硬编码成 φ8.5（外加倒角锥面被误判为圆柱面）。新增 `require_transmit` / `tol_deg` 合同字段，DOF 夹具 5→8 条。
- **v1.6.5**：配方生成新增 IR/合同 `job_id` 双向对账（不一致即退出码 10）。
  这道闸原先只存在于 `compile_ir.py`，直接递旧 IR 时无人拦——能一路走到
  "建出装配体、过完几何门禁"。
- **v1.6.4**：真机回归暴露的四个「假失败」修掉 —— 门禁不传 `--report` 就不落盘
  （现在自动落到 `review/<规范名>.json`，文件名以 `logio.py` 为唯一真源）；
  探针与门禁抢同一个 `interference.json`（schema 不同，互相覆盖）；
  日志追加写而解析取首段（修好重跑仍按旧数字判定）；报告读不到 `check_dof.py`
  的嵌套 `result.verdict`（能动性门禁自 v1.6.0 起恒 FAILED）。自测 60/60。
- **v1.6.3**：移除整条 VBA 宏链路（宏执行器、宏生成器、`.bas` 模板、回退助手）
  与依赖它的两块功能（爆炸视图、T-1 `stage`），原生 COM 成为唯一执行路径；
  脚本去掉 `_native` 后缀（世上只剩一条路，后缀就是噪音）；DOF 判定抽成
  `dof_judge.py`。（v1.6.3 归档目录已不存在，引用作废。）
  完整记录见 [references/changelog.md](references/changelog.md)。
