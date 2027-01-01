# SolidWorks 2024 API 已知坑与规避清单

> **阅读约定（v1.6.3 起）**：本文件按时间顺序累积，只增不减。历史章节里提到的
> `run_vba.py` / `generate_vba.py` / `fallback_helpers.py` / `assets/vba_templates/*.bas`
> 已随宏链路归档到 `_archive/v1.6.3_vba_path_removed/`。这些章节保留，是因为它们
> 记录的 **SolidWorks 行为**依然成立（换台机器宏引擎正常时同样适用），只是本技能
> 不再使用这条执行载体。


**规则：`sw_native.py` 里出现的每个 COM 调用，都必须能在本文件里找到出处。**
没有登记的 API 一律不许用——凭记忆写的 COM 调用最常见的死法就是方法名或枚举值对不上版本。

## 1. AddComponent5 —— 8 个参数，别写成 7 个

```
AssemblyDoc.AddComponent5(CompName, ConfigOption, NewConfigName,
                          UseConfigForPartReferences, ExistingConfigName,
                          X, Y, Z)
```

- 官方签名（SW 2010 FCS 起可用，SW2024 有效）
- 常见错误：漏掉中间某个字符串/布尔参数，导致「参数个数不对」编译失败，
  或者更糟——把 `ExistingConfigName` 当成坐标传进去
- `X/Y/Z` 是**相对组件包围盒中心**的位置，只用于粗略定位；精确定位要用 `Component2::Transform2`

## 2. AddComponent4 —— 旧签名回退

```
AssemblyDoc.AddComponent4(CompName, Configuration, X, Y, Z)
```

5 个参数。SW2024 上 `AddComponent5` 偶尔静默返回 `Nothing`，模板的回退链是：

1. `AddComponent5`
2. `AddComponent4`
3. `OpenDoc6` 静默打开零件 → `ActivateDoc3` 切回装配 → 再 `AddComponent5`

三步都失败才写 `ADD_COMPONENT_FAILED`。

## 3. 轻化组件：GetModelDoc2() 返回 Nothing

大装配体默认轻化加载。轻化组件的 `GetModelDoc2()` 返回 `Nothing`，
后续取特征/面全线崩溃。规避：

```vba
On Error Resume Next
swModel.ResolveAllLightWeightComponents True
On Error GoTo 0
```

在**读任何组件特征之前**调用。现行实现见 `scripts/sw_native.py` 的 `components()`
（特征树遍历求 `Reference` 特征）。旧版 `fallback_helpers.py` 已随宏链路归档。

## 4. AddMate5 —— 15 个参数，且 SW2026 起已过时

```
AddMate5(MateType, Align, Flip,
         Distance, DistanceAbsUpperLimit, DistanceAbsLowerLimit,
         GearRatioNumerator, GearRatioDenominator,
         Angle, AngleAbsUpperLimit, AngleAbsLowerLimit,
         ForPositioningOnly, LockRotation, WidthMateOption, ErrorStatus)
```

- 在 SW2024 有效；SW2026 被 `CreateMate` 取代。**本技能锁 2024，不改。**
- 单位：`Distance` 是米，`Angle` 是弧度
- 调用前必须**先选中两个实体**，Mark 分别用 1 和 2
- 返回值 `Nothing` 不代表没报错，必须同时看 `ErrorStatus`

## 5. swMateType_e / swMateAlign_e 取值

```
swMateCOINCIDENT 0    swMateCONCENTRIC 1    swMatePERPENDICULAR 2
swMatePARALLEL   3    swMateTANGENT    4    swMateDISTANCE      5
swMateANGLE      6    swMateSYMMETRIC  8    swMateGEAR         10
swMateLOCK      16
swMateAlignALIGNED 0  swMateAlignANTI_ALIGNED 1  swMateAlignCLOSEST 2
```

## 6. 装配体里的实体名带后缀

`SelectByID2` 在装配体里要传完整名字：

```
<实体名>@<组件实例名>@<装配体名>      例：Axis1@shaft-1@assembly
```

组件实例名通常带 `-1` 后缀。`add_mate.bas` 生成的候选名链是：

1. `Axis1@shaft-1@assembly`
2. `Axis1@shaft-1`
3. `Axis1@shaft`
4. `Axis1`

全部选不中就记 `MATE_FAILED`，不猜。

## 7. ToolsCheckInterference2 —— 只回答"有没有"

```
ToolsCheckInterference2(NumComponents, ComponentArray,
                        CoincidentInterference, IntCompArray, IntFaceArray)
```

- 要求装配体**完全解析**（先 `ResolveAllLightWeightComponents`）
- 面重合且 `CoincidentInterference=False` 时，`IntFaceArray` 为空但 `IntCompArray` 非空
  ——所以计数应以 `IntCompArray` 为准
- 用 `AssemblyDoc::GetComponents(TopLevelOnly)` 拿组件数组，不用手工选择

## 8. InterferenceDetectionMgr —— 体积单位与签名不确定性

- `Interference.Volume` 返回的是 **m³**，日志统一乘 `1e9` 换成 mm³
- `InterferenceDetection` 的参数表在 SW 各版本间有过调整，
  模板用 `On Error Resume Next` 包住，失败就写 `INTERFERENCE_MAX_VOLUME_MM3=UNKNOWN`
- `validate_interference.py` 遇到「count>0 但体积 UNKNOWN」按**失败**处理（fail-closed）

## 9. 单位换算速查

| API 参数 | 单位 |
|---|---|
| `AddComponent5` X/Y/Z | 米（模板里配方给 mm，渲染时换算…注意：本技能配方直接给 mm，模板按 mm 传入并由 SW 按文档单位解释，实机验证时务必核对） |
| `AddMate5` Distance | 米 |
| `AddMate5` Angle | 弧度 |
| `MassProperty::Volume` | m³ |
| `Interference::Volume` | m³ |

> ⚠️ 上表第一行的 AddComponent5 坐标单位需在真机上用一件已知尺寸的零件校准一次，
> 校准结果写回本文件。不要相信任何"应该没问题"。

## 10. 保存与导出

```
ModelDocExtension::SaveAs(Name, Version, Options, ExportData, Errors, Warnings)
```

- `Version` = `swSaveAsCurrentVersion`
- `Options` = `swSaveAsOptions_Silent`（静默，不弹对话框）
- 导出 STL / PNG 走同一个 `SaveAs`，靠扩展名区分
- PNG 导出在部分 SW 安装上不可用，失败时记 `VIEW_SAVE_FAILED`（不致命），
  但报告要求至少 4 张视图，缺图会让 `overall_status` 变 FAILED

## 11. 宏安全性

SW 的宏安全设置可能阻止自动执行。要么把安全级别调到「中/低」，要么用受信任的宏签名。
旧版 `run_vba.py` 的 COM 策略依赖 `ISldWorks::RunMacro`（3 参数），受此设置影响。
**v1.6.3 起本技能不执行任何宏**，这条设置与当前链路无关。

## 12. 本技能明确禁止出现在宏里的东西

`Kill` `Shell` `RmDir` `SetAttr` `SendKeys` `Scripting.FileSystemObject`
`CreateObject("WScript...")` `DeleteFile` `DeleteFolder` `Name ... As`
以及对 `standard_library` 路径的任何引用。命中即 `VBA_SAFETY_VIOLATION`，不重试。

唯一豁免见 §17：`Kill "<run_dir>\*.stl"`（只清本轮 STL 分件）。

## 13. AddExplodeStep2 —— 爆炸视图步骤（2026-10-21 真机钉死）

真实签名（从 `sldworks.tlb` 读出来的，**不是**网上流传的三元向量版本）：

```vba
cfg.AddExplodeStep2(ExplDist, ExplDirIndex, ReverseDir, ExplAng,
                    RotAxisIndex, ReverseAng, RotateAboutOrigin,
                    AutoSpaceComponentsOnDrag, ByRef Error)   ' 9 参数，返回 IExplodeStep
```

官方 Remarks（本地帮助 `F:\SW\SOLIDWORKS\api\sldworksapi.chm`）列了三条前置条件，
少任何一条都返回 `Nothing` + `Error = 3`：

1. 用 `IConfigurationManager::ActiveConfiguration` 取配置对象
2. `IAssemblyDoc::ShowExploded2(True, <真视图名>)` 把某个爆炸视图**激活**
3. 用 `SelectByID2` / `Component2::Select2` 选中要移动的组件，**Mark = 1**

> 历史教训：前四轮探针全在 1、2 上打转，用 `Component2::Select` / `Select4`
> 选组件（不带 Mark），于是永远 `Error=3`，最后误判成"SW2024 这个 API 坏了"，
> 降级成 `AutoExplode`，方向失控。真正的原因只是选择没带 Mark。

实测结论（`assembly.SLDASM`，三零件）：

| 参数 | 实测语义 |
| --- | --- |
| `ExplDirIndex` | `0 = +X`、`1 = +Y`、`2 = +Z` |
| `ReverseDir` | `True` 把方向翻成负向 |
| `ExplDist` | 单位**米**；加步后 `GetTotalTransform` 的平移增量与之精确相等 |
| 多次调用 | 位移**累加**（同一组件加 3 步 X/Y/Z 各 50mm，三个方向都动了） |

其它真机行为：

- 该方法**会清空选择集**，所以每个组件都要"先选再加步"，不能批量选。
- **Explode PropertyManager 打开时调用无效**；组件处于上下文编辑时也无效。
- 加完步必须 `IModelDoc2::EditRebuild3`，位姿才会更新。
- `IAssemblyDoc::CreateExplodedView` 会顺手建一个**距离 0、包含全部组件**的链步
  （`Name` 形如「链1」）。它不产生位移，但会让"爆炸步数"虚高、
  用户拖动时按 SW 自己的规则自动排布，所以要删掉：
  `IConfiguration::DeleteExplodeStep(<步名>)`，删到只剩合同步数为止。
- `IAssemblyDoc::ShowExploded2` 是**方法**（`ShowIt`, `ExplodeViewName`），
  第二个参数不能传空串，必须取自 `GetExplodedViewNames`，否则静默无效。

### 13.1 `Component2::Select2` 会"选中却返回 False"

```
okSel = c.Select2(False, 1)      ' Mark = 1
' 实测：okSel = False，Err.Number = 0，但 SelectionManager 里确实有 1 个对象
```

判定标准必须是**选择集里有没有东西**：

```vba
selCnt = swModel.SelectionManager.GetSelectedObjectCount2(-1)
```

只看返回值会把"已经选上了"误判成"选择失败"，一路退化成 `AutoExplode`。

### 13.2 `GetSelectByIDString` 里的装配体标题可能是旧的

刚 `SaveAs` 过的文档，`GetSelectByIDString` 可能还返回 `"法兰盖-1@装配体5"`
这样的旧标题，此时 `SelectByID2` 静默返回 `False`。所以顺序是：
`Select2(Append, 1)` 优先 → 失败再退回 `SelectByID2(GetSelectByIDString, ...)`。


## 14. 宿主探测的两种安装形态

`scripts/sw_native.py --probe` 覆盖两种安装：

1. **标准安装**：`HKLM\SOFTWARE\SolidWorks\Setup` 的 `SolidWorks Folder`
2. **自定义路径安装**（如装在 F 盘）：`SldWorks.Application` ProgID → CLSID →
   `LocalServer32` 的默认值里拿到 `sldworks.exe` 路径

第二种形态下 `Setup` 键不存在，旧版探测会误报 `SW_HOST_NOT_FOUND`。
真机实例：`F:\SW\SOLIDWORKS\sldworks.exe`（CLSID `{AFBEC3B2-...}`），
COM `Dispatch("SldWorks.Application")` 4.8s 连上，`RevisionNumber=32.0.1`。

## 15. RunMacro 的返回值不可信，而且可能永远不返回

```
sw.RunMacro(<macro.swb 绝对路径>, "Macro1", "main")
```

- `ModuleName` 必须是 `"Macro1"`（`.swb` 加载后的真实模块名），传 `"assembly_main"`
  或 `""` 一律 `False`。
- **宏已经完整跑完（日志里有 `VBA_DONE`）它仍可能返回 `False`。** 以前照返回值
  重试，2 轮 × 3 个模块名 = 同一份宏执行 6 次，白卡 5 分钟，还会把装好的装配体重装。
  现在每次失败先读日志增量，出现 `VBA_DONE` / `FATAL` 立即收手。
- **它也可能永远不返回**（真机卡过一次整整 10 分钟，进程 CPU 不动、日志一行没有）。
  所以整段调用跑在工作线程里，主线程按 `--timeout` 收口，超时返回 `VBA_TIMEOUT`。
- 工作线程必须自己 `pythoncom.CoInitialize()` 并在**本线程内** `Dispatch`；
  把主线程创建的对象跨线程用会 `AttributeError('SldWorks.Application.RunMacro')`。
- 跑宏前先 `sw.CloseAllDocuments(True)`。残留的同名文档会让宏的 `SaveAs`
  撞到"文件已打开"（表现为最后 `Save3` 返回 `False`、`Errors = 2`）。
- COM 策略超时后 `run_vba` 会退到 CLI 策略（`sldworks.exe /m`），
  由新起的 SW 实例执行，日志同样是唯一判据。

## 16. 日志轮转：上一轮的 VBA_DONE 会伪造成功

`logs/vba_exec.log` 是追加写的。上一轮留下的 `VBA_DONE` 会让这一轮的
`fallback_helpers.classify()` 直接判 OK —— 哪怕这一轮宏根本没跑起来。
`run_vba.py` 每轮开跑前把旧日志改名为 `vba_exec.prev-<时间戳>.log`，
并把"成功判定"限定在本轮新增的日志片段上。

## 17. `Kill` 的唯一豁免：清本轮的 `*.stl` 分件

SW2024 偶发把装配体按实体导出成多个 STL，宏必须清掉这批分件再重试。
VBA 里能删文件的只有 `Kill` / `FileSystemObject`，两个都在安全门禁名单里 ——
于是"技能自己的模板"永远过不了"技能自己的安全门"（真机踩到：`VBA_SAFETY_VIOLATION`）。
现行规则：只放行 `Kill "<run_dir>\*.stl"` 这一种形态（目标必须在本次运行目录内、
且必须是 `*.stl` 通配）；指向别处的、删非 stl 的、`run_dir` 前缀相似的路径一律照旧拦下。

## 18. 能动性探针的五个坑（`dof_probe` / `check_dof.py`，2026-10-23 真机钉死）

探针要做的事只有一件：把驱动件按命令转 X 度，看谁跟着动。下面每一条都是
"看起来对、结果全错"的形态。

1. **轻化组件：`SetTransformAndSolve2` 返回 True 但位姿没变。**
   `GetSuppression2() == 2` 的组件，直接设变换会被静默忽略。
   必须先 `swModel.ResolveAllLightWeightComponents(True)`。加了这一句才算真动。
2. **`ForceRebuild3` 会把驱动"回滚"掉。** 重建让求解器退回到参考构型，
   驱动等于白做（表现为"转了 10° 和没转一样"）。探针里**不要再重建**。
3. **矩阵合成要按列主序取元素。** `MathTransform.ArrayData` 是**列主序**，
   `CreateTransform` 的入参是**行主序**。合成 `nR = Rth · a` 时正确写法是
   `nR(i,j) = Σ_k Rth(i,k) * a(j*3+k)`；写成 `a(k*3+j)` 会合成出非刚体矩阵，
   求解器直接静默丢弃（返回 True、无报错、零件不动）。真机因此空跑两轮。
4. **`InStrRev` 切组件名会 `Error=5`。** `Name2` 形如 `曲柄-1`，用
   `InStr(1, c.Name2, base & "-") = 1` 做前缀匹配，别做倒序切分。
5. **必须带 0° 对照组。** 实测 0° 时整套机构也会"动"——那不是驱动效果，
   是求解器重解时塌到了另一个合法构型。判定用「驱动组 − 对照组」，
   否则会把"求解坍塌"读成 `DOF_OK`。这也是 `DOF_SOLVE_UNSTABLE` 的由来。

另外两条工程纪律：

- `SetTransformAndSolve2` 的**返回值要接住**：它可能返回 `False` 而 `Err = 0`。
- 探针是只读的：跑在装配体副本上、不保存；`Fail:` 分支也必须 `CloseDoc`，
  否则下一次 `shutil.copy2` 会撞 `PermissionError(WinError 32)`（文件被占用）。
  副本名带秒级时间戳，避免覆盖。

## 19. 宏引擎会整段失效，而 COM 查询依然正常（2026-10-23 实测）

现象（真机，SW2024 SP0.1）：

- 任意 `.swb`（含 6 行对照宏、含此前跑通过的原封宏）`RunMacro` 一律返回 `False`，
  `RunMacro2` 的 `err = 0`，宏日志**一行不写**；
- 与此同时 COM 完全正常：`RevisionNumber = 32.0.1`、`GetDocumentCount = 0`；
- 进程健康：`Responding = True`、49 线程、5 秒 0 CPU、无任何模态对话框
  （`EnumWindows` 里没有 `#32770`）；
- 换全新实例、`sw.ExitApp()` 优雅退出后再启（`Finished Last Time` 从 0 变 1）、
  三个候选模块名逐个试，**全部无效**。

结论：**"`RunMacro` 返回 False" 不能直接归因到宏代码。**
没有对照时，这种宿主故障会被读成"装配宏写错了"，然后 CLI 兜底再烧满一个 timeout
（实测白等 486 秒，`strategy: cli` 同样无日志）。

现行做法：`run_vba.py` 在跑真宏前先跑一个 6 行对照宏（只写一个标记文件、不碰模型）。
标记文件不出现 → `SW_MACRO_ENGINE_BLOCKED`（退出码 **24**），40 秒内停下，
并说明"问题在 SolidWorks 本身，与装配/配合逻辑无关"。
处置顺序：整洁重启 SW → 重跑 → 仍失败则请用户手工在 SW 里运行任意宏验证宏功能 →
如实告知本轮无法真机验证，**不得伪造 PASSED**。

注意 `--probe` 的 `SW_HOST_OK` **不能**作为宏可用的证据：它只表示
"注册表里找得到 exe + pywin32 可导入"。旧实现甚至连 COM 是否连得上都没验
（`com=yes` 实际等于 `import win32com` 成功，恒真）。现在它输出
`exe=... pywin32=... rot=... rev=...`，`rot=no` 就是"没有实例挂在 ROT 上"。

## 20. 绕开 VBA：`ICreateTransform` 能调，`CreateTransform` 不能（2026-10-23 定位）

`sw_com.py` 记过一条"`MathUtility.CreateTransform` 晚绑定不可调用（找不到成员）"。
今天把根因和绕法都钉死了：

- **`sw.GetMathUtility()` 在 pywin32 晚绑定下直接报"找不到成员"** —— 不只是
  `CreateTransform`，连拿 `MathUtility` 这一步就失败。这也是当年判定
  "Python 驱动不了曲柄"的直接原因。
- typelib 里每个方法都有**两套**：
  `GetMathUtility` / `IGetMathUtility`、`CreateTransform` / `ICreateTransform`。
  `I*` 版本是 COM 原生签名（返回真接口指针），非 `I*` 版本是 VARIANT 包装。
- 正确通路（comtypes + `sldworks.tlb`）：

  ```python
  SW = comtypes.client.GetModule(r"F:/SW/SOLIDWORKS/sldworks.tlb")
  sw = comtypes.client.CreateObject("SldWorks.Application", interface=SW.ISldWorks)
  mu = sw.IGetMathUtility()                      # → POINTER(IMathUtility)
  a  = (comtypes.c_double * 16)(...)             # 布局见下
  xf = mu.ICreateTransform(a)                    # → POINTER(IMathTransform)
  ```

  注意 `GetMathUtility()` 返回的是 `comtypes` 的动态 `_Dispatch`，
  `mu.CreateTransform` 会被当**属性**取回一个 `_Dispatch`，再调用就是
  `'_Dispatch' object is not callable` —— 别在这上面绕，直接用 `I*` 版本。

- `CreateTransform` 的入参布局（与 `assets/vba_templates/assembly_create.bas`
  里 `SetCompTransform` 完全一致，**已由 VBA 侧多年验证**）：
  `a[0..8]` 3x3 旋转**行主序**、`a[9..11]` 平移（**米**）、`a[12]` 缩放=1、`a[13..15]` 保留。
  **不要把平移写进 3/7**——那会污染旋转矩阵，组件被"扭曲+旋转"而不是平移
  （v1.4.x 真机踩过，几何散在 66 米跨度内，而所有门禁照样通过）。
- comtypes 在本机有两个坑，已就地修补（`site-packages/comtypes/...`）：
  1. 代码生成器写上 `# -*- coding: mbcs -*-` 头，Python 3.13 导入直接 `SyntaxError`；
     改为 `utf-8`。
  2. `_create_module` 用系统 locale(cp936) 落盘，与头部声明不一致；
     改为显式 `encoding="utf-8"`。

**这意味着"只读的 Python 原生探针"技术上是可行的**（不再依赖宏引擎）。
但今天没做：v5 装配体本身也是靠宏建的，宏引擎死了产品链路仍然断，
先把资源花在诊断与门禁上，原生探针列为后续项。

## 21. `Dispatch` 拉起的 SW 不进 ROT，而宏引擎的故障与 ROT 无关

同日实测两种启动方式的表现差异：

| 启动方式 | `GetActiveObject`（ROT） | `Dispatch` | `RunMacro` |
|---|---|---|---|
| COM `Dispatch` 自启 | **失败**（`MK_E_UNAVAILABLE` / `0x800401D3`） | 正常 | **False** |
| 先起 `SLDWORKS.exe` 再附着 | 正常（约 10s 后注册） | 正常 | **False** |

两条结论：

1. `--probe` 的输出里 `rot=no` **只说明**"当前没有实例挂在 ROT 上"，
   不代表 COM 不可用（`Dispatch` 照样能连）；不要据此判宿主不可用。
2. **宏引擎失效与 ROT 无关**：手动启动、ROT 正常注册的实例同样 `RunMacro=False`。
   所以对照宏门禁不能建立在"ROT 通"这个前提上，必须真的跑一次宏看标记文件。

另一个环境事实：本会话里由命令拉起的 `SLDWORKS.exe` 会在命令结束时被一并回收，
所以"先启动再附着"这条路径在自动化里不稳定；跨命令保留实例只能靠 COM `Dispatch`
（它对多实例复用服务会连回已存在进程）。

**2027-01-01 SW2024 SP0.1 真机复核（DSH）**：`comtypes.client.CreateObject` 拉起的实例同样
不进 ROT（此时 `GetActiveObject` 报 `OSError [WinError -2147221021]`，pywin32
`GetActiveObject` 报 `com_error (-2147221021, '操作无法使用', ...)`）；而对已运行的
PID 5696 再次 `CreateObject` 会复用同一进程（0.3s 返回，PID 不变）却仍不在 ROT。
因此 `sw_native.connect()` 不能再以 `GetActiveObject` 成败区分 attach/create：
调用前用 `tasklist` 查到已有 `SLDWORKS.exe` 且 `CreateObject` 后原 PID 仍在 → 判 **attach**；
调用前无进程 → 判 create。修正后 `probe_host` 仍如实报 `rot=no rev=n/a`
（只代表 ROT 里没有；连接本身已成功，Rev 由 `sw.RevisionNumber()` 读得 32.0.1）。
另：`sw_math.create_transform()` 原先硬编码 `F:/SW/.../sldworks.tlb` 取 `IMathTransform`，
本机 TLB 在 D 盘会取不到类型而退化成 `c_void_p`，`set_placement` 的
`SetTransformAndSolve2`/`Transform2` 两条路线全部失败；已改为复用 `sw_native.load_typelib()`
返回的模块（实测 `SetTransformAndSolve2` 设置 (10,0,10)mm 偏差 0.000mm）。

## 22. 原生 COM 装配路径：comtypes 早绑定的九个坑（2026-10-23 真机钉死）

宏引擎整段失效后，装配链路改走 `sw_native.py`（comtypes 早绑定，不经过 VBA）。
以下每条都是真机上"看起来成功、实际没发生"的静默失败，改代码前必读。

### 22.1 `IGetComponents` 完全忽略下标

```python
asm.IGetComponents(True, 1)  # → '曲柄-1'
asm.IGetComponents(True, 2)  # → '曲柄-1'
asm.IGetComponents(True, 8)  # → '曲柄-1'
```

连取 1..8 全返回同一个组件；继续取下标还可能把服务端打崩
（`0x800706BE 远程过程调用失败`，进程直接消失）。`GetComponents()` 则抛
`KeyError: 9`（comtypes 的 SAFEARRAY 返回转换缺陷）。

**替代路线：特征树遍历。** 装配体里每个组件在 FeatureManager 中是一个
`"Reference"` 特征，`IFeature.GetSpecificFeature2()` 直接给出 `IComponent2`：

```python
def _walk_features(doc):
    f = _prop(doc, "FirstFeature")
    while f is not None:
        yield _prop(f, "GetTypeName2"), f
        f = _prop(f, "GetNextFeature")
# type_name == "Reference" 的项，specific 就是 IComponent2
```

真机验证：8 个组件全部正确识别、顺序与插入顺序一致。
已知名字时 `asm.GetComponentByName("曲柄-1")` 更快更直接。

### 22.2 `GetBodies2` 抛 `KeyError: 9`，必须走 `EnumBodies3`

```python
part.GetBodies2(0, False)   # KeyError: 9
part.GetBodies2(0)          # TypeError: required argument 'BVisibleOnly' missing
part.EnumBodies3(0, False)  # ✓ 返回 IEnumBodies2
```

**而且 `IEnumBodies2.Next(1)` 返回的是 list `[<IBody2>, <fetched>]`**，
不是裸指针。按 tuple 判断会把整个 list 当成 body 返回，于是"枚举出 64 个体"
全是假的，下游一个面都取不到 —— 这条曾让 16 条配合全部 `best=None`。

```python
got = enum.Next(1)          # [<POINTER(IBody2)>, 1]
body = got[0] if isinstance(got, (list, tuple)) else got
```

### 22.3 `ISurface.IsCylinder` / `IsPlane` 是**方法**，不是属性

```python
bool(sf.IsCylinder)     # ✗ 绑定方法恒为真 → 每个面都"是圆柱面"
bool(sf.IsCylinder())   # ✓
```

写成属性判断后，会对平面调 `CylinderParams`，拿到 denormal 垃圾
（`5.4e-315`）。它既 finite 又为正，只判 `<= 0` 拦不住，**半径必须设下限**
（本技能取 0.01mm）。

### 22.4 `IFace2.IGetBox()` 只返回 1 个 float

`IGetBox` 的签名带 `[in] IBody2*`，实际只吐出 1 个值。面包围盒必须走
`GetBox()`，返回 6 元 `(xmin,ymin,zmin,xmax,ymax,zmax)`（米）。

### 22.5 `IModelDoc2` 上没有 `GetSelectedObjectCount2`

```python
doc.GetSelectedObjectCount2(-1)                      # AttributeError
doc.SelectionManager.GetSelectedObjectCount2(-1)     # ✓
```

配合前必须核这个数：`AddMate5` **只看当前选中集**，选中数不对就是白调，
而且它照样返回一个 `IMate2` 指针 + `NoError`。

### 22.6 `swAddMateError_NoError = 1`，不是 0

`swconst.tlb` 实测：`0=ErrorUknown 1=NoError 2=IncorrectMateType
3=IncorrectAlignment 4=IncorrectSelections 5=OverDefinedAssembly
6=IncorrectGearRatios`。把 1 当"选错实体"会冤枉正确的配合。

### 22.7 `AddMate5` 的返回元组顺序是 `(ErrorStatus, IMate2)`

comtypes 把 `[out] long ErrorStatus` 提到返回元组第 0 位。解包写反了就会
把错误码当成 mate 指针。

### 22.8 插入组件前必须先打开零件，且装配体必须是活动文档

`AddComponent5` 在零件未打开时**静默返回 None**，组件数、文档数都不变，
两个客户端（comtypes / pywin32）表现一致 —— 是 SW 的行为，不是封送问题。
三级回退：直接插 → `OpenDoc6` 预打开后重试 → `AddComponent4` 旧签名。

### 22.9 绝不要调 `CloseAllDocuments`

COM 拉起的实例在最后一个文档关闭时**自毁**，随后所有调用
`RPC failed (0x800706BA)`，进程消失且不再自动起来。

---

## 23. 保存：`SaveAs` 到已存在路径会静默失败（2026-10-23 受控实验）

这一条极其阴险——日志写着 `ASSEMBLY_SAVED size=143935`，磁盘上那份却是**旧内容**。

受控实验结果（单进程、单文档、可复现）：

| 操作 | 结果 |
|---|---|
| `SaveAs3` 到**全新路径** | ✅ 成功，文件生成，尺寸变化 |
| `SaveAs3` 到**已存在路径** | ❌ `Errors=1`，文件零变化 |
| `Save3`（文档当前路径） | ❌ 一直 `Errors=1` |
| `Save2(True)` | ❌ 不落地 |
| `GetSaveFlag`（脏标记） | ❌ 不可信：打开即为 True，改完还可能是 False |

**决定能否落盘的唯一因素是"目标文件是否已存在"。** 所以：

1. 覆盖前必须把旧文件**挪开**。用 `os.replace(path, path + ".prev")` 改名，
   **不要用 `os.remove`** —— 受限环境会拦删除（`SAFE_DELETE_FAIL_CLOSED`），
   一旦被拦，整个保存看起来成功、实际没写。
2. **"先存一次盘防崩溃"不能存到最终路径**：存过一次之后文档路径就等于目标，
   后续再也覆盖不了它。早存必须存到旁边（如 `logs/_early.SLDASM`），
   最终落盘才是一次干净的 `SaveAs`。
3. **不信任何返回值/脏标记，只信文件指纹 `(size, mtime_ns)` 变了**。

真机后果：早存版（8 组件已摆位、无固定、无配合）被当成了最终交付物，
于是"16 条配合全成功"的日志配上一个 0 配合、基座未固定的装配体。
`MateGroup` 子特征数为 0 是识破它的最短路径。

---

## 24. `MathTransform` 的旋转块是**列主序** —— 镜像 bug 的总根（2026-10-23）

这条是整个原生路径上最贵的一个坑：自检全绿、位姿核对 0.000mm 偏差，
零件在空间里却是**镜像的姿态**。

### 现象

- 组件全部按设计坐标摆位、`GetTotalTransform` 读回与写入完全一致；
- 一加配合，SW 把零件搬到与孔位毫无关系的奇怪位置（曲柄被纯平移 -34.641mm）；
- 装配体整体呈"沿 X 轴翻面"的样子：所有组件的 Y 平移符号取反，X/Z 不变；
- 配合日志全 `NoError`，但孔位同轴度差 20~58mm —— 配合其实全被违反。

### 根因

16 元数组里 `a[0..8]` 的旋转块是**列主序**：`a[0..2]` 是矩阵的第一**列**
`(R11, R21, R31)`，不是第一行。

于是"按行主序写入 + 按行主序读取"形成一个**自洽的闭环错误**：

- `CreateTransform` 施加的实际旋转 = 我们想给的 R 的**转置**；
- `ArrayData` 又把同一个转置读回来 → 写入 == 读出，自检永远通过；
- 只有**几何与配合求解器**知道真相，而它们不参与自检。

### 三条独立证据

1. 曲柄 rz=60、t=(10,17.321) 时加同轴配合，t 精确变成 `(10,-17.321)` ——
   正是"真实旋转 = 读取值转置"预测的值；
2. 故意写入转置矩阵后，同一条配合**纹丝不动** —— 说明那才是真正到位的姿态；
3. 宏模板 `dof_probe.bas` 自己的读法是 `r11 = a(0): r21 = a(1)`
   （列主序），而装配宏按行主序写 —— **宏路径也一直是镜像的**。

### 正确做法

```python
def array_to_matrix(a16):          # 列主序读
    R = [[float(a16[j*3 + i]) for j in range(3)] for i in range(3)]
    return R, (a16[9], a16[10], a16[11])

def matrix_to_array(R, t_m, scale=1.0):   # 列主序写
    a = [0.0] * 16
    for i in range(3):
        for j in range(3):
            a[j*3 + i] = R[i][j]
    a[9], a[10], a[11] = t_m; a[12] = scale
    return a
```

一切矩阵运算都在"数学矩阵"层面做，序列化只经过这两个函数，不要再直接拼下标。
`sw_native.py --selftest` 里钉了列主序指纹：`a[1] = +sin60`、`a[3] = -sin60`
（行主序会把这两个符号写反）。

### 修复后的真机结果

```
CYL_NEAR_HIT: 曲柄   at=20.00,34.64,12.00  d=0.000mm   # 配合全程不再漂移
CYL_NEAR_HIT: 连杆   at=104.19,88.60,20.00 d=0.000mm
MATE_OK × 16  NoError
DOF_OK        曲柄 60°→70°，连杆/摇杆/销轴_B/销轴_C 全部跟动
```

### 宏路径也中招，且是**两处**（v1.6.0 一并整改）

这条坑不分 Python / VBA，凡是碰 16 元数组的地方都有风险。整改清单：

| 位置 | 错法 | 后果 | 状态 |
|---|---|---|---|
| `assembly_create.bas` `SetCompTransform` | `a(0..8)` 按行主序填 R | 所有组件姿态镜像 | 已改列主序 |
| `assembly_create.bas` 孔位世界点计算 | `a(0),a(1),a(2)` 当行 0 | 孔位算偏（与上一条叠加） | 已改取 `a(0),a(3),a(6)` |
| `dof_probe.bas` 驱动变换 | `na(i*3+j) = nR(i*3+j)` | **驱动 +10° 实际转 -10°** | 已改 `na(j*3+i)` |

最后一条最阴：宏版 `dof_probe` 的读法本来是对的（`r11=a(0)` 列主序），
只有**写**那一步是行主序。驱动角反向之后，曲柄照样在动、其余件照样跟动，
判定依旧 `DOF_OK` —— 整个错误完全不体现在结论上，只体现在"方向不对"。

> 教训升级：**"回读自己写进去的值"和"看结论是否通过"都不足以发现这类错误。**
> 前者被自洽的转置闭环骗过，后者被"动没动"这种粗判据放过。
> 唯一有效的办法是让**外部独立量**说话：配合求解器的落位结果、或
> `rot_z_deg` 这种姿态量。所以自检里同时钉了数值指纹和源码特征两道闸。

### 「打开副本」才能验证落盘内容

`verify_saved()` 曾写成对原路径 `OpenDoc6` —— 那是**恒真门禁**：
文档此刻就在内存里，SW 直接把同一个对象还给你，一个字节都没从磁盘读。
正确做法是先 `shutil.copyfile` 一份改动名，再打开副本；
路径不同，才必然是真实磁盘读取。离线自检里用假 `OpenDoc6`（必然打不开）
断言它返回 `False`，防止哪天有人把 `return ok` 改成 `return True`。

## 25. 原生链路补几何证据时踩到的三个坑（2026-10-23 真机）

宏引擎死了之后，"装配体能建出来"和"几何门禁能跑"是两件事。
`validate_mesh` / `validate_interference` 都只吃**证据**（STL、体积基线、日志行），
而这三样原先全由宏产出。补生产者的过程中又踩了三个坑。

### 25.1 `AddComponent5` 只认反斜杠路径，正斜杠静默返回 None

受控实验（同一进程、同一文档、同一零件，唯一变量是分隔符）：

| 传入 | 结果 |
|---|---|
| `C:/cad/source/曲柄.SLDPRT` | `None`，**不抛异常、无错误码** |
| `C:/cad/source/曲柄.SLDPRT` | 立刻返回 `IComponent2` |

为什么一直没暴露：配方 (`vba_recipe.json`) 里本来就是反斜杠。
一旦路径来自 POSIX 侧、手写、或 `os.path.join` 在别的平台拼过，就会演变成
"插入三级回退全失败"而查不出原因。

修法：`add_component()` / `preload_part()` 入口一律 `os.path.normpath()`，
自检里用假 `AddComponent5` 记录实参、断言不含 `/`。

### 25.2 `GetInterferences()` 是个不对称触发器

`IInterferenceDetectionMgr` 的正确用法与真机行为：

```python
mgr = asm.InterferenceDetectionManager        # propget，直接取
mgr.TreatCoincidenceAsInterference = False    # 必须先设，后算
mgr.GetInterferences()                        # 这一步才真正计算
n = mgr.GetInterferenceCount()                # 计数单独问
mgr.Done()                                    # 必须释放
```

坑在第三行：

| 情况 | `GetInterferences()` 的行为 |
|---|---|
| 无干涉 | 返回 `None`，安静 |
| **有干涉** | 抛 `KeyError: 9`（comtypes 封送不了 `VT_DISPATCH` 变体数组） |

于是"捕获异常 = 检测失败"会造出一个**只有好消息能通过的假门禁**：
真出了问题反而报错。正确做法是吞掉 `KeyError`、继续问 `GetInterferenceCount()`，
只丢明细、不丢计数；明细丢了就把体积记 `UNKNOWN`，判据自然 fail-closed。

`GetInterferences()` 的返回值长度也**不能**当数量用（正常时是 `None`）。

### 25.3 没有宏就没有体积基线，`validate_mesh` 会报 34

`validate_mesh.py` 要体积基线（`--baseline` / `MASS_VOLUME_MM3` / 合同期望值），
原先由宏打 `MASS_VOLUME_MM3 = ...` 到日志。原生路径补法：

```python
mp = doc.Extension.CreateMassProperty()   # 无参，返回 IMassProperty
mp.Volume                                 # 立方米 → ×1e9 得 mm³
mp.Mass / mp.Density / mp.CenterOfMass
```

写成 `{"volume_mm3": ...}` 的 JSON 即可被 `--baseline` 直接读。
放在 STL 导出脚本里同会话做——连接一次 SW 要 20~30 秒，不值得为称重再连一次。

### 25.4 顺带：STL 导出的可用路线

`doc.Extension.SaveAs(path, 0, 1, None, 0, 0)` 一次命中（0=当前版本，1=Silent）。
`doc.SaveAs3(path, 0, 1)` 作为兜底。判成功仍然只看文件指纹，不看返回值——
与 §23 同一条纪律。STL 统计要注意 SolidWorks 会写出**以 `solid` 开头的二进制 STL**，
必须用"文件长度 == 84 + n*50"来判 ASCII/二进制，不能看头五个字母。

### 25.5 门禁活性的阳性对照（这次的教训）

`INTERFERENCE_COUNT=0` 有两种可能：真没干涉，或检测器根本没跑。
两者在日志里长得一模一样。所以对 `0` 这类"阴性结论"必须做**阳性对照**：
把两个零件叠到同一处，确认 `count > 0`。

实测：`曲柄` + `机架杆` 都摆到原点 → `count = 1`（`DETECTOR_ALIVE`）；
四连杆成品 → `count = 0`。有了这一正一负，"0 干涉"才算结论。


## 26. 本机 SW2024 宏引擎整段失效（v1.6.3 移除宏链路的依据）

**现象**：`ISldWorks::RunMacro` 对任何 `.swb` 恒返回 `False`，且宏一行都没执行
（标记日志文件不存在）。同样的 COM 通道做其他调用全部正常。

**2026-10-23 22:26 最后一次复验**（SW 32.0.1，写法对齐 `run_vba.py` 的结论
「必须用 3 参数 `RunMacro`」）：

```
SWB 311 bytes                       # 6 行对照宏，只写一个标记文件
REV 32.0.1                          # COM 通，版本读得到
pywin32.RunMacro(第一次) -> False
pywin32.RunMacro(第二次) -> False
comtypes.RunMacro        -> False   # 早绑定同样是 False
MACRO_LOG_EXISTS False              # 宏确实没跑
VERDICT MACRO_DEAD
```

**已排除的方向**（都是真机上逐个试过的）：

| 怀疑点 | 做法 | 结果 |
|---|---|---|
| 宏内容写错 | 换成 6 行、只 `OpenTextFile` 写一行的对照宏 | 仍 False |
| 安全级别拦截 | 选项 → 安全性调到「中/低」 | 仍 False |
| 编码问题 | `.swb` 按 GBK + CRLF 写（中文注释会触发字节错位） | 仍 False |
| 路径问题 | 单反斜杠绝对路径（双反斜杠会让 `Open` 抛错） | 仍 False |
| 调用方式 | `RunMacro`(3 参) / `RunMacro2`(带 out 参) / pywin32 / comtypes | 全 False |
| SW 进程脏 | 强杀 SW、清 `~$` 锁文件、重启后重试 | 仍 False |

**为什么容易误判**：`RunMacro` 的返回值**双向不可信**——宏完整跑完也可能返回
`False`（见 §15）。所以判"宏死没死"**只看产物**：标记文件生成没有、日志有没有新增行。
返回值仅作参考。这一点让当年"宏明明成功却报失败"和现在"宏真死了却没人发现"
成了同一枚硬币的两面。

**结论**：这是宿主环境问题，与装配/配合逻辑无关，重装 SW 才可能恢复。
继续保留宏链路意味着：每次运行先烧 40 秒对照宏、失败后再烧满一个 CLI 超时
（实测白等 486 秒），最后仍要走原生路径——净损失约 9 分钟且**一行几何都不会多出来**。

**决策（v1.6.3）**：整条宏链路归档，原生 COM 成为唯一执行路径。
依赖宏的两块功能同步移除，而不是留下"永远失败的校验器"：

| 功能 | 依赖的宏 | 移除后的处理 |
|---|---|---|
| 爆炸视图 | `exploded_view.bas` | 合同写 `acceptance.exploded_view` → `validate_contract.py` **直接拒绝** |
| 多视图预览 | 宏内 `ShowNamedView2` + `SaveBMP` | 合同写 `acceptance.visual` → 同样拒绝；报告 `unsupported` 字段如实列出 |
| T-1 Toolbox `stage` | `toolbox_stage.bas` | 只保留 `pick`（不依赖宏），`stage` 子命令删除 |

**同时修掉的两处"永远失败"门禁**：`assemble_report.py` 里"多视图不足 4 张"和
"四张图 md5 不得重复"——宏不再截图后，这两条必然 FAILED，属于本技能明令禁止的
「永远会失败的校验器」。它们被判为比缺失更坏的东西：**制造噪音，掩盖真正的失败**。

## 2027-01-01 实机复核（DSH lead，SW2024 SP1 32.0.1.0004）

### STEP 导入件的 OpenDoc6 失败：2097152 = swFileRequiresRepairError

- **现象**：OpenDoc6 打开自己刚导出的 AP214 装配 STEP 返回 2097152（swFileRequiresRepairError）；
  LoadFile2 变体则长时间无应答。错误码即 swFileLoadError_e 枚举值 0x200000。
- **官方解法**：OpenDoc7 + DocumentSpecification.AutoRepair=True（配合 Silent=True）。
- **实测边界（重要）**：对「自动导入」的 STEP，即便 spec.Error=0、Warning=262144，
  OpenDoc7 仍返回 doc=None——SW 对纯导入 STEP 的修复路径不给可自动化文档对象。
  导入 STEP 的可验证性要走：(a) 直接手开确认（人工），或 (b) 导入后 SaveAs 成 SLDPRT/SLDASM
  再自动化验证（SaveAs 产物 OpenDoc7 正常）。不要把"OpenDoc6 打不开 STEP"误判成导出失败——
  导出本身是好的（AP214 头、组件树、包围盒都能从其它通道证真）。
- **comtypes 细节**：sw.GetOpenDocSpec(path) 返回裸 IDispatch，直接设属性会
  COMError: (-2147352570, '未知名称。')；必须先
  spec = spec_raw.QueryInterface(comtypes.gen.SldWorks.IDocumentSpecification)。
- **复测结论**：STEP-01 的"重新打开验证"以 AP214 头解析 + SW 手开 + STL 三方证据替代
  doc 对象自动化验证；该 quirk 已同步登记到本文件，防止下任接手者重蹈。

### 其它当日实测

- mesh.split()（trimesh 5.2.6）在缺 scipy 时抛 ImportError: no graph engines available!——
  所有依赖 mesh.split 的校验器必须有 numpy 并查集兜底（verify_structure.py 有，
  validate_assembly_mesh.py 曾漏，已补 _split_union_find）。
- partlib rebuild 的写路径原先不尊重 PARTLIB_INDEX_OVERRIDE（读路径尊重）——hermetic
  测试与实机测试会悄悄改写仓库正式索引，已同步。
