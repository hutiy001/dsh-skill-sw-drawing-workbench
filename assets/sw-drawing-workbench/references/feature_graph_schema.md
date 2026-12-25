# Feature Graph IR 结构说明

IR（中间表示）是合同与 VBA 之间的桥梁，核心价值是**把「语义引用」和「具体坐标 / 拓扑选择器」
解耦**：AI 只写语义，`compile_ir.py` 负责把语义变成确定性的数。

## 顶层字段

```json
{
  "ir_version": "1.0",
  "kind": "assembly",
  "job_id": "asm-sw2024-001",
  "base": { "...": "..." },
  "components": [ "...": "..." ],
  "mates": [ "...": "..." ],
  "acceptance_ref": "cad_job.yaml#/acceptance",
  "meta": { "...": "..." }
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `ir_version` | ✅ | 当前 `1.0` |
| `kind` | ✅ | `assembly` \| `batch` |
| `job_id` | ✅ | 必须与合同 `job.id` 完全一致，否则 `IR_CONTRACT_MISMATCH` |
| `base` | ✅ | `{source, config?, placement}` |
| `components[]` | ❌ | 组件列表 |
| `mates[]` | ❌ | 顶层配合（也可以写在 `components[].mates` 里） |
| `acceptance_ref` | ❌ | 指向合同的验收章节，纯标注 |
| `meta` | ❌ | 自由备注 |

未知字段一律拒绝（`IR_SCHEMA_INVALID`）。

## base

```json
"base": {
  "source": "housing.SLDPRT",
  "config": "",
  "placement": { "semantic_ref": "housing.origin" }
}
```

`source` 必须已在合同 `source.files` 中声明。

## components[]

```json
{
  "name": "shaft",
  "source": "shaft.SLDPRT",
  "quantity": 1,
  "config": "",
  "placement": { "semantic_ref": "housing.main_bore_axis" },
  "mates": []
}
```

- `name`：后续配合引用这个组件时用的名字
- `quantity > 1` 时，`generate_recipe.py` 会展开成 `shaft_1`、`shaft_2` …
- `placement` 只能给 `semantic_ref`，**不能给 `[x,y,z]`**

## placement 的两种写法

```json
{ "semantic_ref": "housing.main_bore_axis" }   // 推荐
{ "origin": [0.0, 0.0, 0.0] }                  // 仅当该坐标已在合同 anchors 中声明
```

第二种写法如果没命中任何已声明锚点，直接报
`IR_LITERAL_ORIGIN_FORBIDDEN`——IR 里不许出现 AI 自己拍的坐标。

## mates[]

```json
{
  "type": "concentric",
  "target": "housing.main_bore",
  "between": ["shaft", "housing"],
  "lock_rotation": false,
  "entities": [
    {"component": "shaft",   "entity": "Axis1", "type": "AXIS"},
    {"component": "housing", "entity": "Axis1", "type": "AXIS"}
  ]
}
```

支持字段：`type` `target` `between` `lock_rotation` `value` `align` `axis` `entities` `note`。
`value` 可以是数值，也可以是 `param:<参数名>` / `lock:<硬锁名>`，由 Reference Resolver 展开。

## Reference Resolver 解析顺序

1. `geometry.anchors` 中声明的锚点
   - 先按全名匹配（`housing.main_bore_axis`）
   - 再按末段名匹配（`main_bore_axis`）
2. 基座原点：`<base_stem>.origin` → `[0, 0, 0]`
3. `assembly_origin` → `[0, 0, 0]`
4. 标量：`param:<name>` → `parameters.<name>.value`（null 视为未解析）
5. 标量：`lock:<name>` → `geometry.hard_locks.<name>.nominal`

解析不到就返回 `IR_SEMANTIC_REF_UNRESOLVED` 并列出**具体是哪几个引用**没解析出来，
绝不返回猜测值。

## 输出

`compile_ir.py --out <resolved.json>` 产出的已解析 IR：

```json
{
  "resolved": true,
  "base": { "placement": { "origin": [0.0, 0.0, 0.0], "origin_ref": "housing.origin" } },
  "components": [
    { "name": "shaft",
      "placement": { "origin": [0.0, 0.0, 0.0], "origin_ref": "housing.main_bore_axis" } }
  ],
  "resolution_log": ["base.placement: housing.origin -> [0.0, 0.0, 0.0]", "..."]
}
```

`generate_recipe.py` 只吃**已解析**的 IR（不带 `resolved: true` 会打印警告）。
