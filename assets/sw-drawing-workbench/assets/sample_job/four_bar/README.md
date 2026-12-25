# 四连杆机构真机夹具（v1.4.7）

平面四连杆曲柄摇杆机构，9 组件，真机全流程 `status=PASSED`。
本夹具专门锁住 **机构类装配** 的能力：杆件角度定位（`placement.rotation`）
+ 连杆原型（`link_bar`）+ 销孔贯穿。

## 机构参数（Grashof：40 + 120 ≤ 100 + 90）

| 杆 | 长度（孔心距） | 说明 |
|---|---|---|
| 机架 L1 | 120 | 固定杆 A-D，z 12~20 |
| 曲柄 L2 | 40 | 最短杆，整周回转，输入角 60°，z 20~28 |
| 连杆 L3 | 100 | 浮动杆 B-C，z 28~36 |
| 摇杆 L4 | 90 | 摆动杆 D-C，z 20~28 |

铰点（运动学闭链解，残差 < 1e-4 mm）：
A(0,0) · B(20, 34.641) · C(104.192, 88.601) · D(120, 0)

销轴：φ8 × 20，孔 φ8.5（单边间隙 0.25）；A/D 销 z 12~32，B/C 销 z 20~40。

## 复跑

```bash
cd <skill_root>
python scripts/partforge.py batch --plan assets/sample_job/four_bar/parts_plan.json \
    --out-dir C:/cad/run/four-bar-001/parts --json C:/cad/run/four-bar-001/parts_manifest.json
python scripts/step2sldprt.py --in-dir C:/cad/run/four-bar-001/parts \
    --out-dir C:/cad/source --json C:/cad/run/four-bar-001/step2sldprt.json
# 把 cad_job.yaml / feature_graph.json 复制到 C:/cad/run/four-bar-001/ 后：
python scripts/validate_contract.py C:/cad/run/four-bar-001/cad_job.yaml
python scripts/compile_ir.py C:/cad/run/four-bar-001/cad_job.yaml \
    C:/cad/run/four-bar-001/feature_graph.json \
    --out C:/cad/run/four-bar-001/feature_graph.resolved.json
python scripts/generate_recipe.py C:/cad/run/four-bar-001/cad_job.yaml \
    C:/cad/run/four-bar-001/feature_graph.resolved.json --out-dir C:/cad/run/four-bar-001
python scripts/build_assembly.py C:/cad/run/four-bar-001/vba_recipe.json \
    --out C:/cad/run/four-bar-001/assembly.SLDASM \
    --log-dir C:/cad/run/four-bar-001/logs
# 三个验证都要带 --report，否则 assemble_report 判 FAILED
python scripts/validate_assembly_tree.py C:/cad/run/four-bar-001/assembly.SLDASM \
    C:/cad/run/four-bar-001/cad_job.yaml --log C:/cad/run/four-bar-001/logs/vba_exec.log \
    --report C:/cad/run/four-bar-001/logs/assembly_tree.json
python scripts/validate_mesh.py C:/cad/run/four-bar-001/export/assembly.STL \
    C:/cad/run/four-bar-001/cad_job.yaml --report C:/cad/run/four-bar-001/logs/mesh_assertions.json
python scripts/validate_interference.py C:/cad/run/four-bar-001/assembly.SLDASM \
    C:/cad/run/four-bar-001/cad_job.yaml --log C:/cad/run/four-bar-001/logs/vba_exec.log \
    --report C:/cad/run/four-bar-001/logs/interference.json
python scripts/assemble_report.py C:/cad/run/four-bar-001
```
