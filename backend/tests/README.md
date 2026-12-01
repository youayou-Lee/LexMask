# 后端测试分层与命名说明

> 本文件是 Issue #377（环节二）的交付物之一：统一自建（217）与继承（72）测试的分层与命名口径，并给出可核对的一致性检查。

## 一、分层

| 层 | 位置 | 测什么 | 运行条件 |
|---|---|---|---|
| **L1 单元** | `backend/tests/test_<module>.py` | 纯逻辑：解析、匹配、判据、几何、配置默认值 | 默认运行 |
| **L1 契约** | `backend/tests/test_*_contract.py`、`test_*_wiring.py` | 模块间接线与响应模型字段（防「删键/改键无人知」） | 默认运行 |
| **L2 集成（外部依赖）** | `backend/tests/test_*_integrations.py`、`test_dicom_*` | 需要 MySQL/PostgreSQL/DCMTK/真实 DICOM 语料 | 缺依赖时 `pytest.skip`，并在 `-rs` 清单中可见 |
| **支持模块** | `conftest.py`、`dicom_test_support.py`、`evalng_bootstrap.py`、`process_pool_guard.py` | 夹具与进程池守卫，不含用例 | 被 import |

**不新增第 5 层**。跨层用例（既测逻辑又依赖外部服务）归 L2，并在 docstring 写明依赖。

## 二、命名

- `test_<module>.py`——镜像被测实现路径，一个实现模块一个文件（如 `test_retention_service.py` ↔ `app/services/retention_service.py`）。
- `test_issue<N>_<topic>.py`——回归/事件驱动用例，`<N>` 为 Issue 编号，`<topic>` 为 kebab-case 主题。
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
PY
```

当前输出（preview `a2927ed`）：

```
313 {'test_<module>': 200, 'test_issue<N>_<topic>': 109, 'support/other': 4}
非 test_ 前缀: ['conftest.py', 'dicom_test_support.py', 'evalng_bootstrap.py', 'process_pool_guard.py']
```

判定：313 = 200 + 109 + 4；非 `test_` 前缀恰为 4 个支持模块 ⇒ 命名口径一致。

## 四、继承测试的归属

- 与参考实现逐字节相同的测试文件：72（环节一基线）→ **71**（#373 版权头更新后 `test_vision_quality_filters.py` 不再逐字节相同）。
- 其中所测实现已变化者（失效候选）：52 → **51**（同上）。
- 环节二结论：51 条全部判 **留**（0 删 / 0 改），逐条证据见 Issue #377 评论「三清单」。
- 一致继承（实现原样）12 条、静态无法映射 8 条的归属决策见 #378。