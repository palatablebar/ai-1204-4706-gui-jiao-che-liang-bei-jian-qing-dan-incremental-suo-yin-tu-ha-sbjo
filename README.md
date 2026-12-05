> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 轨交车辆备件清单增量索引与图号废止回滚引擎 (`spare_bom_index`)

面向动车组与机车车辆段修程备件管理的纯 Python 3.11 标准库混合索引引擎：接收轨交备件图号变更集与废止指令，完成图号等价类归并、多字段 BM25F 倒排与结构属性稀疏向量增量构建、BOM 替代关系环检测、乐观锁分代提交、废止墓碑过滤、陈旧缓存自动失效重算及可复核世代证明单输出。

## 核心特性

- **零第三方依赖**：仅依赖 Python 3.11 标准库（`sqlite3`、`http.server`、`argparse`、`dataclasses`、`math`、`json`、`hashlib`、`re`、`unicodedata`、`unittest`），兼容 Apple Silicon (`arm64`) 与 `amd64` 镜像。
- **7 个物理独立业务子包（无环 DAG）**：
  1. `bom_normalizer`：中英混排/全角连字符/括号规格文本保字符 Offset 清洗与厂内旧图号等价类归并。
  2. `posting_builder`：五字段 BM25F 倒排增量构建与结构属性 L2 归一化稀疏向量编码。
  3. `generation_lock`：SQLite `BEGIN IMMEDIATE` 乐观锁分代提交、BOM 替代有向图环检测与激活指针切换。
  4. `drawing_annulment`：图号废止指令扫描、受影响备件影响面评估、废止墓碑写入与安全回滚目标计算。
  5. `multi_field_probe`：绑定激活世代的 BM25F + 属性余弦 RRF/分位数校准融合、数值稳定 Softmax 与空命中安全返回。
  6. `drift_verifier`：世代摘要指纹核验、废止/切版后陈旧检索缓存自动识别重算与召回退化审计。
  7. `depot_manifest`：车辆段发布/废止/回滚/审计 SHA-256 哈希链台账与可复核世代证明单。
- **SQLite WAL 跨模块版本传播**：所有分代快照、别名等价表、替代关系边、废止墓碑、乐观锁版本号、带世代摘要的检索缓存与车辆段台账均持久化在 SQLite WAL 中；废止或回滚操作立即传播至检索与漂移核验模块。

## 快速运行

### 运行完整测试集

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 演练与命令

```bash
# 运行完整增量发布、图号废止、缓存核验与证明单演示
PYTHONPATH=src python3 -m spare_bom_index.cli demo

# 运行脏数据、环依赖、锁冲突、极端分值与空命中退化演练
PYTHONPATH=src python3 -m spare_bom_index.cli degraded

# 有状态操作：提交变更集 -> 混合检索 -> 废止图号 -> 安全回滚
PYTHONPATH=src python3 -m spare_bom_index.cli --db data/depot.sqlite3 commit --file sample_data/crh_bogie_baseline_bom.json
PYTHONPATH=src python3 -m spare_bom_index.cli --db data/depot.sqlite3 commit --file sample_data/depot_incremental_delta.json
PYTHONPATH=src python3 -m spare_bom_index.cli --db data/depot.sqlite3 search --query "CRH380A 盘形制动夹钳" --attr vehicle_series=CRH380A
PYTHONPATH=src python3 -m spare_bom_index.cli --db data/depot.sqlite3 annul --order-id ANNUL-001 --drawing CRH380A-BR11-02
PYTHONPATH=src python3 -m spare_bom_index.cli --db data/depot.sqlite3 rollback
```

### 诊断 HTTP API 服务

```bash
PYTHONPATH=src python3 -m spare_bom_index.server --host 0.0.0.0 --port 8000
```

Docker Compose 默认将容器 `8000` 端口映射到宿主机 `18206`：

```bash
docker compose up --build
curl http://127.0.0.1:18206/healthz
curl http://127.0.0.1:18206/routes
```

## 文档索引

- 契约与接口规范：[docs/SPEC.md](docs/SPEC.md)
- 模块边界与工程陷阱登记：[docs/DEPTH.md](docs/DEPTH.md)
