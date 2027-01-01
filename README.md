# SW工作台技能插件（dsh-skill-sw-drawing-workbench）

把本机 **SW工作台**（`sw-drawing-workbench` v1.8.3.8）打包成 DeepSeek Harness 的全局技能插件：安装后任何智能体、任何会话都能在技能目录中发现并加载 `sw-drawing-workbench`，触发词如「用 SolidWorks 做装配体」「根据文字生成 SW 装配」「SW2024 自动装配」「检查是不是真装配体」。

## 它做什么

- 将自然语言设计方案自动转化为 **SolidWorks 2024 真实装配体**：设计合同 → Feature Graph IR → 构建配方 → `comtypes` 早绑定直接调用 `IAssemblyDoc`（不经过 VBA 宏）。
- 八道门禁：装配体身份（真实零件树，非复合体）、trimesh 外部断言、原生干涉检查、配合构型校验、机构能动性验证、结构取证、散落检测、目视签认；外加整机包络闸（装得下吗 / 比例自洽吗）。
- 五级取形：SW Toolbox 标准件直调（T-1）> 用户本地模型库（T0）> 在线模型库（T1）> 网络取形（T2）> 原型锻造（T3）。
- 最终以**产品中文名的可编辑 STEP 装配体**交付，并附规格落地对照表与交付清单。

## V2.1 增量能力与验证边界

当前 V2.1 在原生装配链之外，继续建设以下能力：

- **修复安全闭环（D3-G6.4/G6.5）**：修复审计、源文件完整性、审批与尝试绑定、未知结果对账；成功修复必须有可核验的 G5 后检报告。
- **工程图规划（H1/H1.1/H1.2）**：A 系列图幅、投影法、视图布局、BOM、模型尺寸引用、模板指纹、SLDDRW/PDF/DWG 交付证据闸。
- **版本与变更管理（H2/H2.1）**：设计基线差异、受影响零件与下游依赖分析、内容寻址基线快照，以及通过 RevisionManager 创建并冻结新版本。

以上新增的规划、基线、审计和交付证据模块均有离线测试，并纳入 Windows Python 3.8 / 3.12 CI。

**重要边界：**工程图目前已完成规划、模板绑定和交付验证框架，尚未完成 SolidWorks 2024 原生 SLDDRW 自动生成适配器；因此当前不能宣称已能自动生成完整工程图。真实 SolidWorks COM、装配修复、图纸生成、PDF/DWG 实际导出及整机安装验收，仍需在用户的 Windows + SolidWorks 2024 环境进行最终验证。离线 CI 通过不等于真机验收通过。

## 安装

在 DSH 插件管理器里安装本仓库即可（本地 git clone 后按目录安装）：

```bash
git clone https://github.com/hutiy001/dsh-skill-sw-drawing-workbench.git
```

在 DSH 会话中调用：

```text
plugin_manager({ action: "install_bundle", target: "<克隆目录>" })
```

或用 DSH 自带 CLI：

```text
dsh plugin --profile desktop add <克隆目录>
```

安装后本插件只向 `ctx.skills` 注册一个技能 provider，不挂工具、不改预设、不改其它插件配置。

## 用法

安装后直接说「用 SolidWorks 做装配体……」即可触发；技能正文包含完整八工位流程、脚本参数、错误码与自检命令。

运行入口（技能根目录即 `resourceBase` 指向的 `assets/sw-drawing-workbench/`）：

```bash
PY="${DSH_SW_PYTHON:-python}"
T="<技能根目录>"
"$PY" "$T/sw_workbench.py" probe          # 探测 SolidWorks 宿主与 COM 依赖
"$PY" "$T/sw_workbench.py" selftest       # 离线快速自检
"$PY" "$T/sw_workbench.py" selftest --full
```

> 已对打包副本做可移植化处理：技能根目录由 `__file__` 推导、解释器默认 `sys.executable`，可用 `DSH_SW_PYTHON` 或 `--python` 覆盖，不再硬编码 `C:\Users\Administrator\...`。

## 目录结构

```text
.
├── assets/sw-drawing-workbench/   # 完整技能本体（SKILL.md + scripts/references/partlib/...）
├── scripts/verify-bundle.mjs      # 本地自检脚本
├── index.js                       # DSH Host half：ctx.skills.registerProvider
├── cordis.patch.yml               # 插件注册补丁
├── locale/zh.json, en.json        # 插件详情标题与描述
├── docs/DETAIL.md, preview.svg    # 插件详情配图与说明
└── icon.svg                       # 原创插件图标
```

## 修改与自检

技能正文每次加载都会从 `assets/` 重读，改 `SKILL.md` 立即生效，无需改版本号或重启：

```bash
npm run verify
# 或
node scripts/verify-bundle.mjs .
```

## 依赖

运行装配链需要 Windows x64 + SolidWorks 2024 + Python 依赖（`pyyaml`、`trimesh`、`numpy`、`comtypes`、`pywin32`；图像/锻造路线另需 `opencv-python`、`pillow`、`build123d`），见 `assets/sw-drawing-workbench/requirements.txt`。

## 许可

MIT
