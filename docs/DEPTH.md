# 工程深度与模块边界登记 (`spare_bom_index`)

- 项目名称：轨交车辆备件清单增量索引与图号废止回滚引擎
- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 运行形态：纯后端 CLI + 诊断 HTTP API（Python 3.11 零第三方依赖）
- 持久化介质：SQLite WAL（`src/spare_bom_index/core/bom_store.py`）

## 功能模块

| 编号 | 模块 | 职责说明 | 核心文件 | 测试 |
|---|---|---|---|---|
| M1 | `bom_normalizer` | 轨交备件图号/中英规格文本保字符 Offset 清洗与厂内旧图号等价类归并 | `src/spare_bom_index/bom_normalizer/contracts.py`, `src/spare_bom_index/bom_normalizer/drawing_codec.py`, `src/spare_bom_index/bom_normalizer/service.py` | `tests/test_bom_normalizer.py` |
| M2 | `posting_builder` | 备件多字段倒排增量构建（BM25F）与结构属性 L2 归一化稀疏向量编码 | `src/spare_bom_index/posting_builder/contracts.py`, `src/spare_bom_index/posting_builder/inverted_encoder.py`, `src/spare_bom_index/posting_builder/service.py` | `tests/test_posting_builder.py` |
| M3 | `generation_lock` | 索引世代乐观锁原子提交、BOM 替代关系有向图环检测与激活世代指针切换 | `src/spare_bom_index/generation_lock/contracts.py`, `src/spare_bom_index/generation_lock/cycle_guard.py`, `src/spare_bom_index/generation_lock/service.py` | `tests/test_generation_lock.py` |
| M4 | `drawing_annulment` | 图号废止指令解析、受影响备件扫描、废止墓碑写入与安全回滚目标规划 | `src/spare_bom_index/drawing_annulment/contracts.py`, `src/spare_bom_index/drawing_annulment/annulment_planner.py`, `src/spare_bom_index/drawing_annulment/service.py` | `tests/test_drawing_annulment.py` |
| M5 | `multi_field_probe` | 绑定激活世代的多路混合检索（BM25F+属性余弦 RRF/分位数校准）、稳定 Softmax 与空命中安全返回 | `src/spare_bom_index/multi_field_probe/contracts.py`, `src/spare_bom_index/multi_field_probe/hybrid_ranker.py`, `src/spare_bom_index/multi_field_probe/service.py` | `tests/test_multi_field_probe.py` |
| M6 | `drift_verifier` | 索引世代指纹核验、废止/切版后陈旧检索缓存自动失效重算与召回退化检测 | `src/spare_bom_index/drift_verifier/contracts.py`, `src/spare_bom_index/drift_verifier/cache_auditor.py`, `src/spare_bom_index/drift_verifier/service.py` | `tests/test_drift_verifier.py` |
| M7 | `depot_manifest` | 车辆段备件索引发布/废止/回滚全链路 SHA-256 哈希链台账与可复核世代证明单 | `src/spare_bom_index/depot_manifest/contracts.py`, `src/spare_bom_index/depot_manifest/proof_ledger.py`, `src/spare_bom_index/depot_manifest/service.py` | `tests/test_depot_manifest.py` |

## 陷阱登记

| 编号 | 风险场景 | 工程防护措施 | 处理位置 | 测试 |
|---|---|---|---|---|
| TRAP-20 | 备件替代图号有向图存在自环、多跳环或跨世代闭合环，导致替代链查询死循环 | 采用确定性三色 DFS 环检测合并父世代边集，发现环即拒绝提交并返回规范化环路径 `SubstitutionCycleError` | `src/spare_bom_index/generation_lock/cycle_guard.py` | `tests/test_generation_lock.py::TestGenerationLock::test_trap_20_detects_multi_hop_substitution_cycle_and_returns_path` |
| TRAP-22 | 同一备件的多厂商旧图号别名在不同输入顺序或正反向配对下产生漂移代表元 | 基于并查集归并等价类，按固定前缀优先级与字典序选取代表元，确保全排列与反转配对结果完全一致 | `src/spare_bom_index/bom_normalizer/drawing_codec.py` | `tests/test_bom_normalizer.py::TestBomNormalizer::test_trap_22_alias_equivalence_order_invariance` |
| TRAP-26 | 并发或陈旧变更集携带过期版本号覆盖最新激活世代 | 在 SQLite `BEGIN IMMEDIATE` 事务中执行 `WHERE lock_version = ?` 原子 CAS，版本不符抛出 `OptimisticLockConflictError` | `src/spare_bom_index/generation_lock/service.py`, `src/spare_bom_index/core/bom_store.py` | `tests/test_generation_lock.py::TestGenerationLock::test_trap_26_optimistic_lock_rejects_stale_commit_version` |
| TRAP-31 | 多路融合后对极端正负打分做 Softmax/LogSumExp 发生 `exp` 上溢或下溢产生 `NaN`/`Inf` | 采用减最大值平移的 `stable_logsumexp` 与 `stable_softmax` 并做极小差值截断，保证概率有限且和为 1 | `src/spare_bom_index/multi_field_probe/hybrid_ranker.py` | `tests/test_multi_field_probe.py::TestMultiFieldProbe::test_trap_31_stable_softmax_and_logsumexp_extreme_logits` |
| TRAP-43 | 图号全部废止、查询零命中或离线评测相关集为空时发生 `0/0` 除零崩溃 | 检索返回显式状态码（`EMPTY_HIT_ALL_ANNULLED`、`EMPTY_HIT_NO_MATCH`），评测返回 `EMPTY_RELEVANT_SET` 且指标置 `None` | `src/spare_bom_index/multi_field_probe/service.py`, `src/spare_bom_index/drift_verifier/cache_auditor.py` | `tests/test_multi_field_probe.py::TestMultiFieldProbe::test_trap_43_empty_hit_and_all_annulled_return_explicit_status_without_zero_division`, `tests/test_drift_verifier.py::TestDriftVerifier::test_trap_43_empty_relevant_set_metrics_avoid_zero_division` |
| TRAP-45 | 中英混排、全角连字符、破折号及全角括号规格清洗后丢失原始字符偏移，高亮错位 | 逐字符记录 `char_spans` 与词元 `(raw_start, raw_end)` 映射，支持由归一化区间精确还原原始子串 | `src/spare_bom_index/bom_normalizer/drawing_codec.py` | `tests/test_bom_normalizer.py::TestBomNormalizer::test_trap_45_fullwidth_mixed_script_offset_recovery` |
| TRAP-50 | BM25F 无界词法分与 `[0, 1]` 属性余弦分异构尺度直接线性相加被大尺度通道劫持 | 采用秩倒数融合（RRF）与经验分位数校准融合，验证任意正数倍缩放任一通道后排序严格不变 | `src/spare_bom_index/multi_field_probe/hybrid_ranker.py` | `tests/test_multi_field_probe.py::TestMultiFieldProbe::test_trap_50_heterogeneous_fusion_scale_invariance_and_anti_naive_counterexample` |
| TRAP-54 | 图号废止或世代切版后检索继续命中旧缓存，导致已废止图号泄漏 | 检索缓存强绑定 `(generation_id, active_digest, policy_digest)`，废止/切版后自动拒绝陈旧缓存重算并由漂移核验审计 | `src/spare_bom_index/drift_verifier/cache_auditor.py`, `src/spare_bom_index/multi_field_probe/service.py` | `tests/test_drift_verifier.py::TestDriftVerifier::test_trap_54_stale_cache_detected_and_recomputed_after_drawing_annulment` |
| TRAP-58 | 回滚入口仅按件数挑选目标且不校验祖先链，可能回滚到旁支/后代世代；粗暴解封高代墓碑会连带解封基线隐患图号，全量留存又会误挡高代新件废止并污染替代排序 | 回滚目标强制落在当前分代 `parent_generation_id` 合法祖先链上（事务内二次校验），失败即保留原版分代与锁版本；墓碑按目标快照作用域收敛，目标内隐患墓碑永不解封，仅释放目标不存在的高代专属墓碑；回滚后由真实快照摘要重算生效摘要并在入口完成证明验收 | `src/spare_bom_index/drawing_annulment/annulment_planner.py`, `src/spare_bom_index/drawing_annulment/service.py`, `src/spare_bom_index/core/bom_store.py`, `src/spare_bom_index/depot_manifest/proof_ledger.py` | `tests/test_drawing_annulment.py::TestAncestorScopedRollback` |
