# full 首批候选验证

本目录验证首批语法糖与结构元组的待确认快照，不代表规格确认或正式发布收据。各语法边界见 [语法糖索引](../../spec/lang/sugar.md) 和 [状态迁移条件](../../spec/proc/status.md)。

在目标原生宿主执行（目标选 `linux-x64` 或 `win-x64`）：

```sh
bash test/full/run.sh --target linux-x64 --native-compiler PATH_TO_MAIN --native-scanner PATH_TO_IMPORTS
```

使用仓库锁定的构建工具；Win64 从 `YAK_RUNTIME_OBJ` 或已有默认路径读取运行时对象，Linux 从源码构建运行时。入口在 `tmp/full-stage-*` 创建独占快照并保留产物，运行显式用例，检查 min 拒绝、基座字节对照、批量析构逆序和动态闭区间溢出。元组用例包含跨模块结构签名与坏接口拒绝、owning 与首批语法组合，并用[清理观测器](obs/README.md)核对原生析构与失败回滚。专项负例同时校验诊断码、关键位置和无对象或接口。
