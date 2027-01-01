# 私有模型库配置

在工作台目录运行下列命令，将尖括号内容替换成本机路径。init 未指定目录时会交互询问。

```text
python scripts/partlib.py init --root "<模型库目录>"
python scripts/partlib.py roots add "<另一个目录>" --label "标准件"
python scripts/partlib.py roots list
python scripts/partlib.py scan --check-hash
python scripts/partlib.py search --q "轴承"
python scripts/partlib.py fetch --q "轴承" --out "<工作目录>" --check-hash
python scripts/partlib.py info --file "<工作副本>"
python scripts/partlib.py scale --file "<工作副本>" --target-dim 80 --out "<新文件>"
```

- 用户目录 `~/.dsh/sw-workbench/partlib/` 下的 roots.json 保存根路径与 root_id，index.json 保存相对路径、大小、修改时间及可选 SHA-256。仓库只分发空模板，初次安装需自行配置。禁止提交个人索引、表格或用户配置。
- 变更配置后重新 scan。roots remove <root_id> 经确认后仅移除配置。rebuild 与 scan 等价，显式 --root 会替换当前根列表，可重复指定。普通搜索结果使用 roots[hit.root_id] 和 hit.rel_path 定位源文件；旧版单库沿用 root。
- fetch 校验大小和修改时间。扫描和取用均加 --check-hash 可发现同大小同时间的内容变化。仅在取用时加此参数则校验源与副本一致。输出目录应在库外，缩放目标必须是新文件。
- 旧版单根索引可放在用户 index.json 只读查询。未创建 roots.json 时执行 rebuild --migrate，会先保存 index.json.v1.bak 再重扫旧根。旧根已失效时先另存原索引，使用 rebuild --root 指定正确位置。
- 设置 PARTLIB_INDEX_OVERRIDE 后仅读写该索引及相邻的 <索引文件名>.roots.json，缺失或损坏不回退。配置或索引缺失返回 56，库失效返回 59，文件缺失或校验失败返回 55。原缩放错误码 53、54、57 及参数错误码 58 保留。

### 精确取用和编辑

多库同名时，给 search 或 fetch 传入 --root-id 和 --rel-path，值取自搜索命中的 root_id 和 rel_path，保留原查询词。指定库时只检查该库的可用性。默认跨库查询在任一根失效时仍报 59，避免静默漏项。重复取用自动加数字后缀，使用返回的 dst 打开和修改副本。SLDASM 的 fetch 仅复制装配体本身，不打包引用件。编辑引用件前需先独立打包并核对引用。

工作副本的缩放输出默认与副本同目录。直接从库中缩放则默认输出到当前工作目录，禁止写入库内或覆盖已有文件。SLDPRT 和 SLDASM 经 STEP 中转得到导入实体，缩放结果不保留原有参数化特征树，原件与工作副本不变。
