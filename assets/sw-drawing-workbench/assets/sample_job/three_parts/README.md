# three_parts —— 真机端到端回归夹具（三零件装配）

`samples/job` 只能跑离线三层校验（合同 / IR / 配方）。这份夹具是**真机**用的：
从零建三个零件 → 装成装配体 → 过全部门禁。

> **当前合同已不支持爆炸视图**（v1.6.3 起 `validate_contract.py` 直接拒绝 `acceptance.exploded_view`），
> 且 v1.6.8 起合同强制 `evidence` 结构取证段（6204 假轴承事故后加的闸）。
> 本夹具只验证三零件装配体本身：位姿 / 包围盒 / 体积 / 干涉 / 组件树 / 目视。

2026-10-21 曾用它定位 `AddExplodeStep2` 的 `Error=3` 根因（当时爆炸视图尚在）；
v1.6.3 移除爆炸视图后，该夹具改为仅验证三零件装配体本身，之后每次改模板都复跑一遍。

## 一次性准备零件

```bash
# 1) 造 STEP（build123d；装在哪套 python 就用哪套）
python assets/sample_job/three_parts/make_parts.py
#    -> three_parts/step/{base_plate,column,flange_cap}.step

# 2) STEP -> SLDPRT（SW2024 COM，中文文件名）
python assets/sample_job/three_parts/step_to_sldprt.py
#    -> C:/cad/source/{底座板,立柱,法兰盖}.SLDPRT
```

## 跑一遍完整管线

```bash
RUN=C:/cad/run/asm-three-parts-001
mkdir -p $RUN && cp assets/sample_job/three_parts/cad_job.yaml $RUN/

python scripts/validate_contract.py $RUN/cad_job.yaml
python scripts/compile_ir.py $RUN/cad_job.yaml $RUN/feature_graph.json \
       --out $RUN/feature_graph.resolved.json
python scripts/generate_recipe.py $RUN/cad_job.yaml $RUN/feature_graph.resolved.json --out-dir $RUN
python scripts/build_assembly.py $RUN/vba_recipe.json \
       --out $RUN/assembly.SLDASM --log-dir $RUN/logs
python scripts/validate_mesh.py $RUN/export/assembly.stl $RUN/cad_job.yaml
python scripts/validate_interference.py $RUN/assembly.SLDASM $RUN/cad_job.yaml
python scripts/validate_assembly_tree.py $RUN/assembly.SLDASM $RUN/cad_job.yaml \
       --log $RUN/logs/vba_exec.log --report $RUN/review/assembly_tree.json
python scripts/render_preview.py $RUN/export/assembly.STL \
       --out $RUN/review/preview.png --report $RUN/review/visual.json
python scripts/assemble_report.py $RUN
```

## 期望值（回归基线）

| 项 | 期望 |
| --- | --- |
| 组件 | 3 个命名组件：底座板-1 / 立柱-1 / 法兰盖-1，底座固定 |
| 位姿 | Z = 0 / 12 / 68（`XFORM_OK` 三条） |
| STL 包围盒 | 120 × 90 × 76 mm |
| 体积 | ~153014 mm³（与 SW 质量属性 153040 差 0.017%） |
| 干涉 | 0 对 |
| 目视 | `render_preview.py` 产出 `review/preview.png` + `review/visual.json`，三视图与配合关系目视无误 |
| 报告 | `review/review_report.json` 中 `overall_status: PASSED` |
