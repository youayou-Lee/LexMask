# 后端测试分层与命名说明

> 本文件是 Issue #377（环节二）的交付物之一：统一自建与继承测试的分层与命名口径，并给出可核对的一致性检查。
> 编号说明：本文件的「层级」是**后端测试的组织轴**，与 `docs/WORKFLOW.md` §3 的 L1/L2/L3（单元 / 构建静态 / 端到端）**不是同一套编号**，对应关系见下表末列。

## 一、层级（后端测试组织轴）

| 层级 | 位置 | 测什么 | 运行条件 | 对应 WORKFLOW §3 |
|---|---|---|---|---|
| **单元** | `backend/tests/test_<module>.py` | 纯逻辑：解析、匹配、判据、几何、配置默认值 | 默认运行；少数带条件 skip（见下） | L1 |
| **契约** | `backend/tests/test_*_contract.py`、`test_*_wiring.py` | 模块间接线与响应模型字段（防「删键/改键无人知」） | 默认运行 | L1 |
| **外部依赖集成** | `backend/tests/test_*_integrations.py`、`test_dicom_*_realdata.py`、`test_dicom_real_samples.py`、`test_dicom_compat_tools.py`、`test_dicom_api.py`、`test_dicom_single_batch_roundtrip.py` | 需要 MySQL/PostgreSQL/DCMTK/真实 DICOM 语料 | 缺依赖时 `pytest.skip`，在 `-rs` 清单可见 | L3（需外部服务） |
| **支持模块** | `conftest.py`、`dicom_test_support.py`、`evalng_bootstrap.py`、`process_pool_guard.py` | 夹具与进程池守卫，不含用例 | 被 import | — |

**层级是归类提示，不是互斥划分**：`test_dicom_api_contract.py` 同时具契约与外部依赖两重属性，按「外部依赖」归类（有 skip 守卫者优先归集成层）。

**条件 skip 的单元层文件**（不违反「默认运行」，属环境前置门）：`test_issue273_perf_replay.py`（私有 testdata）、`test_gt_select.py`（pypdf）、`test_eval46_format_matrix.py`（fontconfig）、`test_public_tree_scanner.py`（git）、`test_watermark_overlay_strip.py`（root 语义）、`test_issue139_pipeline_asyncio_timeout.py`（3.10 专属）。

## 二、命名

- `test_<module>.py`——按被测主题命名；**能一一对应实现模块者优先**（如 `test_retention_service.py` ↔ `app/services/retention_service.py`）。现存 200 个该前缀文件中仅 26 个可对上 `app/**` 模块路径，其余为按主题/事件命名，属历史既成事实。
- `test_issue<N>_<topic>.py`——回归/事件驱动用例，`<N>` 为 Issue 编号，`<topic>` 为多词主题。
  - **新增文件从本说明起 `<topic>` 用 kebab-case**；现存 109 个 `test_issue*.py` 中 94 个为 snake_case 多词（如 `test_issue103_ner_batch_planner.py`），**不追溯改名**。
- 禁止无 `test_` 前缀的用例文件；非 `test_` 前缀只允许上表 4 个支持模块。

## 三、一致性检查（可复跑）

```bash
cd backend && python3 - <<'PY'
import os, collections
fs = sorted(f for f in os.listdir("tests") if f.endswith(".py"))
pat = collections.Counter(
    "test_issue<N>_<topic>" if f.startswith("test_issue")
    else "test_<module>" if f.startswith("test_")
    else "support/other" for f in fs)
print(len(fs), dict(pat))
print("非 test_ 前缀:", [f for f in fs if not f.startswith("test_")])
print("kebab-case 的 test_issue*:",
      sum(1 for f in fs if f.startswith("test_issue") and "-" in f))
PY
```

当前输出（preview `a39851e`；#375 合入后 +2 个测试文件）：

```
315 {'test_<module>': 202, 'test_issue<N>_<topic>': 109, 'support/other': 4}
非 test_ 前缀: ['conftest.py', 'dicom_test_support.py', 'evalng_bootstrap.py', 'process_pool_guard.py']
kebab-case 的 test_issue*: 0
```

判定：
- 315 = 202 + 109 + 4；非 `test_` 前缀恰为 4 个支持模块 ⇒ 前缀口径一致；
- kebab-case 计数为 0 ⇒ 与「新增文件从本说明起适用、现存不追溯」一致（非违规）。

## 四、继承测试的归属

- 与参考实现逐字节相同的测试文件：72（环节一基线）→ **71**（#373 将 `test_vision_quality_filters.py` 注释里的原作者名清零，该文件不再逐字节相同；非版权头变更）。
- 其中所测实现已变化者（失效候选）：52 → **53**（补录 `test_batch_export_task.py`——环节一导入解析漏掉 `from app.services import export_service` 的子模块）。
- 环节二结论：**53 条全部判「留」**（0 删 / 0 改），逐条证据见 Issue #377 评论「v4f 定稿」；机器产物归档在私有仓 `docs/acceptance/issue377-v4f-evidence/`。
- 一致继承模块归属决策见下「一致继承模块归属（#378）」。
- 静态无法映射（无 `app.*` 导入）的 8 个文件 = 支持模块与夹具，见第三节「支持模块」行，不纳入继承归属。

### 一致继承模块归属（#378）

「一致继承」= 测试文件与参考实现逐字节相同，且其 import 的 `app.*` 实现亦逐字节相同。环节一原记 12 条，其中 `test_batch_export_task.py` 已因实现演进移出（归环节二「留」），**当前 11 条**：

| 模块 | 归属决策 | 理由 / 触发条件 |
|---|---|---|
| `test_dicom_core.py` | **保留继承** | 实现原样；DICOM 为稳定领域，无重构计划 |
| `test_dicom_end_to_end_redaction.py` | **保留继承** | 同上 |
| `test_dicom_pixel_redaction.py` | **保留继承** | 同上 |
| `test_ocr_column_split.py` | **保留继承** | 实现原样；OCR 列拆分逻辑稳定 |
| `test_ocr_artifact_selfcalibrated.py` | **保留继承** | 同上 |
| `test_gpu_memory_filter.py` | **保留继承** | 实现原样 |
| `test_model_config_service.py` | **保留继承** | 实现原样 |
| `test_structured_db_host_allowlist.py` | **保留继承** | 实现原样 |
| `test_visual_query_field.py` | **保留继承** | 实现原样 |
| `test_bottom_edge_date_recall.py` | **保留继承** | 实现原样 |
| `test_checklist_grounding_query_line.py` | **保留继承** | 实现原样 |

**统一触发条件**：上述任一实现文件未来被重构（sha 变化），该模块立即按环节二流程重跑变异自证，不再适用「保留继承」。

### 测试口径与环境差异（#378）

- **收集数**：`pytest --collect-only` 以当前 preview 为准（`a39851e` 时 3775 = 3725 passed + 50 skipped；#375 合入后）。
- **skip 差异来源**：`.env` 有无、私有 testdata 是否挂载、MySQL/PostgreSQL/DCMTK/真实 DICOM 语料是否就绪、Python 3.10 专属门。CI 无 `.env`、无私有 testdata ⇒ skip 集合与本地不同，属预期。
- **对外引用**：一律写「以 `pytest --collect-only` 为准」，不写死历史数字（如「582 条」）。
- 自建数量以第三节脚本为准（315 − 4 支持 − 71 继承 = 240），不引用历史「217」口径。
