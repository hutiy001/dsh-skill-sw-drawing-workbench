# 配方 JSON（vba_recipe.json）字段说明

配方是 IR 编译后的**纯数据中间产物**：只描述"建什么、放在哪、用什么配合"，不含任何
可执行代码。生成器 `scripts/generate_recipe.py`；门禁 `scripts/validate_recipe.py`；
消费者 `scripts/build_assembly.py`（原生 comtypes 直接建，不经模板渲染）。

> **文件名说明**：`vba_recipe.json` 是历史契约名，v1.6.3 起内容与 VBA 无关。
> 改名会打断已有运行目录与回读逻辑，故保留；凡是看到"渲染/模板/VBA"字样的旧描述
> 都已失效，以本文为准。

## 完整结构

```json
{
  "job_id": "asm-sw2024-001",
  "output_path": "C:/cad/run/asm-sw2024-001/assembly.SLDASM",
  "base": {
    "path": "C:/cad/source/housing.SLDPRT",
    "origin": [0.0, 0.0, 0.0],
    "origin_ref": "housing.origin",
    "config": ""
  },
  "components": [
    {
      "name": "shaft",
      "path": "C:/cad/source/shaft.SLDPRT",
      "origin": [0.0, 0.0, 0.0],
      "origin_ref": "housing.main_bore_axis",
      "config": "",
      "quantity": 1
    }
  ],
  "mates": [
    {
      "type": "concentric",
      "component_a": "shaft",
      "component_b": "housing",
      "axis": "Z",
      "lock_rotation": false,
      "align": "aligned",
      "value": null,
      "label": "concentric_shaft_housing",
      "entities": [
        {"component": "shaft",   "entity": "Axis1", "type": "AXIS"},
        {"component": "housing", "entity": "Axis1", "type": "AXIS"}
      ]
    }
  ],
  "interference": {
    "treat_coincidence": false,
    "scope": "all_components",
    "max_volume_mm3": 0.0
  },
  "policy": {
    "on_mate_failure": "fail",
    "source_policy": "copy_on_write"
  },
  "export": { "stl_path": "C:/cad/run/asm-sw2024-001/export/assembly.stl" },
  "outputs": {
    "log_path": "C:/cad/run/asm-sw2024-001/logs/vba_exec.log"
  }
}
```

## 字段表

### 顶层（白名单，多一个未知字段即 RECIPE_SCHEMA_INVALID）

| 字段 | 必填 | 说明 |
|---|---|---|
| `job_id` | ✅ | 与合同一致 |
| `output_path` | ✅ | 目标 `.SLDASM` 绝对路径 |
| `base` | ✅ | 见下 |
| `components` | ❌ | 组件数组 |
| `mates` | ❌ | 配合数组 |
| `interference` | ❌ | 干涉检查参数 |
| `policy` | ❌ | 执行策略 |
| `export` | ❌ | 导出路径 |
| `outputs` | ❌ | 日志路径 |

> 已移除：`template`（模板名）、`visual`（视图清单）、`outputs.view_dir`。
> 三者都只服务 VBA 渲染/截图，宏链路归档后由 `validate_recipe.py` 直接拒绝，
> 不是"忽略"。留着幽灵字段说明生成器还是旧版本。

### base / components[]

| 字段 | 必填 | 说明 |
|---|---|---|
| `path` | ✅ | 零件绝对路径（构建前做存在性检查） |
| `origin` | ✅ | `[x, y, z]`，单位 mm，相对装配体原点 |
| `origin_ref` | ❌ | 溯源：该坐标由哪个 semantic_ref 解析而来 |
| `config` | ❌ | 零件配置名，空串表示默认配置 |
| `name` | ✅(components) | 组件实例名 |
| `quantity` | ❌ | 生成后固定为 1（多件已在生成阶段展开） |

### mates[]

| 字段 | 必填 | 说明 |
|---|---|---|
| `type` | ✅ | 九种配合类型之一 |
| `component_a` / `component_b` | ❌ | 参与配合的组件名 |
| `axis` | ❌ | `X` \| `Y` \| `Z` |
| `lock_rotation` | ❌ | → `AddMate5` 的 `LockRotation` |
| `align` | ❌ | `aligned` \| `anti_aligned` \| `closest` |
| `value` | ❌ | `distance`(mm) / `angle`(deg) / `gear`(比值) |
| `entities` | ❌ | 恰好两项 `{component, entity, type}` |
| `label` | ❌ | 日志里的配合标识 |

### interference

| 字段 | 说明 |
|---|---|
| `treat_coincidence` | → `ToolsCheckInterference2` 的 `CoincidentInterference` |
| `scope` | `selected_components` \| `all_components` |
| `max_volume_mm3` | 门禁值，来自合同 |

### policy

| 字段 | 说明 |
|---|---|
| `on_mate_failure` | `fail`（默认，配合失败即整体失败） \| `warn` |
| `source_policy` | `copy_on_write` \| `in_place` |

## 单位约定（重要）

`AddMate5` 的 `Distance` 用**米**，`Angle` 用**弧度**。
换算发生在 `scripts/build_assembly.py` 建配合的那一刻（mm ÷ 1000、deg → rad）；
配方 JSON 里存的始终是**人类单位**。

不要在任何下游脚本里再乘一次 1000 —— 宏时代"生成器换算、模板直填"的双重换算，
是配合距离差 1000 倍的原始事故来源。

## 类型 → SW 常量映射

| type | 常量 | 默认 align |
|---|---|---|
| concentric | `swMateCONCENTRIC` | aligned |
| coincident | `swMateCOINCIDENT` | aligned |
| distance | `swMateDISTANCE` | aligned |
| parallel | `swMatePARALLEL` | closest |
| perpendicular | `swMatePERPENDICULAR` | closest |
| tangent | `swMateTANGENT` | closest |
| angle | `swMateANGLE` | aligned |
| gear | `swMateGEAR` | aligned |
| lock | `swMateLOCK` | aligned |
