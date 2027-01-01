# SW2024 真机验证记录（2027-01-01）

> 本文档记录 `fix/sw2024-real-machine-findings` 分支的实机验证证据。机器细节已脱敏。

## 环境

| 项 | 值 |
|---|---|
| SolidWorks | 2024 SP1（build 32.0.1.0004），COM 自动化 attach 模式 |
| Python | 3.12.10，64 位（含 pyyaml / numpy / pillow / trimesh / comtypes；无 scipy——mesh 分段走纯 numpy 并查集兜底路径） |
| 操作系统 | Windows x64 |
| 本地模型库 | 用户本地资产库（46,298 个模型文件，rebuild 索引 + fetch 逐字节 hash 校验） |

## 测试矩阵结果

| 编号 | 内容 | 结果 |
|---|---|---|
| CAD-01 / ASM-01 | 最小件 + 装配体真实建模 | 35/35 PASS |
| GATE-01..05 | 八道门禁对照（身份/网格/干涉/配合构型/能动性/结构取证/散落检测/目视），含负向与 waiver 路径 | 全过 |
| STEP-01 | AP214 装配 STEP 导出（167KB）+ 头部回验 | 通过（见下「STEP 重开边界」） |
| E2E-01 | 最小合同 → 建模 → 八闸 → STEP/STL → w7 交付包 | 全链一致 |
| ASM-02 | 失败检查点落盘 | 通过 |
| COM-03 | Attach 断连重连 | 复测 PASS |
| P1 | 本地资产库 rebuild/search/fetch/scale/hash 前后一致 | 通过 |
| P2 | 治理审计 + 异常恢复矩阵（中文/空格路径、权限拒绝、文件锁、幂等、只读资产） | 全过 |
| VIS-01/02 | 视觉模型签认 + 重渲染 STALE 传播 | 通过 |
| selftest --full | 修复后回归 | **122/122 PASS** |

## selftest 修复摘要（101/118 → 122/122）

1. **合同夹具漂移（12 项）**：selftest 内联合同与 sample_job 缺 `job.assembly_method` / `assembly.mates_allow_slide`，被新增 mate_coverage/textbook 闸拦截 → 补齐夹具字段。
2. **partlib 索引失效（2 项）**：selftest 段落 7 改 hermetic（tmp 伪库 + `PARTLIB_INDEX_OVERRIDE`），真实库连通性另走 P1 实测。
3. **mesh.split 缺 scipy（2 项）**：trimesh `mesh.split()` 无图引擎时抛 ImportError 且被 except 吞掉 → `verify_structure.py` / `validate_assembly_mesh.py` 增加纯 numpy 并查集兜底（5 个调用点全部覆盖）。
4. **元闸口径过期**：`check_wiring.py` 语义闸截取锚点停在 `evidence_checks` → 扩到 `mate_coverage_checks`；文档闸「七道」→「八道」口径统一。

## 运行态隔离修复（PR 审查意见落地）

- `validate_contract.py` 新增 `--no-fingerprint`（默认行为不变）；`selftest.py` 对 validate_contract 调用自动追加，并把 sample_job 复制到临时目录后运行——**selftest 运行后仓库 assets/ 零写入**（实测 `git status` 干净）。
- `check_fixtures.py` + `assets/fixture_hashes.json`：70 个 fixture 文件 SHA256 守闸，任何运行态污染立即可见。
- `partlib/index.json` 还原为仓库态（实测期间的机器态 rebuild 结果不进 PR）；本地库实测用环境变量 override，不落仓库。

## STEP 重开边界（新登记 quirk）

- `OpenDoc6` 打开导入 STEP 报 `2097152 = swFileRequiresRepairError`；官方解法 `OpenDoc7 + AutoRepair=True` 对纯导入 STEP 仍返回 doc=None（spec.Error=0, Warning=262144）。
- 替代验证：AP214 头解析 + SW 交互式手开 + STL 交叉证据，三方一致。
- 已登记进 `references/sw2024_api_quirks.md`（含 `GetOpenDocSpec` 返回值需 QI `IDocumentSpecification`）。

## 证据文件

证据目录（会话工作区，不入仓库）：`sw-workbench-evidence/20270101/`，含 selftest 全量日志（首跑 101/118、终跑 122/122）、P1/P2 审计报告、门禁 JSON、CAD 文件 SHA256 清单（`SHA256SUMS.txt`，197 文件）。
