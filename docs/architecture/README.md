# V2.0.1 Architecture Baseline

本目录是 SW Workbench V2.0.1 架构评审的唯一文档入口。

## 阅读顺序
1. V2.0.1-architecture.md — 总体架构、职责边界、质量与发布原则
2. V2.0.1-interface-contracts.md — 模块协议、核心数据合同、错误码和 API 边界
3. V2.0.1-state-machine.md — P0-P13、旧 W0-W7 映射、状态与恢复
4. V2.0.1-migration-map.md — 现有仓库脚本和资产迁移保护
5. V2.0.1-testing-and-acceptance.md — 测试矩阵、负向用例和发布阻断条件
6. V2.0.1-adr.md — 架构决策记录
7. V2.0.1-implementation-plan.md — A-H 分阶段实施计划

## 评审状态
这些文档是架构基线草案，不代表功能已经实现或通过测试。迁移映射是根据仓库树和已读取模块形成的初始清单；正式编码前必须逐项核对所有脚本、CLI 参数、退出码、文件副作用、外部依赖和测试。

## 不变式
- main 分支不在本阶段修改。
- 旧 W0-W7、八道 CAD 门禁和 logio 证据文件名必须兼容。
- 资产父版本不可被派生操作覆盖。
- NOT_RUN、BLOCKED、STALE 不得计为 PASS。
- SolidWorks 真机测试不得由 mock 测试代替。
