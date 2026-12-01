"""redaction-execute 三件套（脱敏 skill）主仓库化包 —— Issue#375 子任务 1。

来源：私有仓 ``LexMask-workspace/scripts/redact-skill/``（skill 的官方生产形态是服务端
agent 运行时，本包是它的库化载体；判定逻辑与 fail-closed 行为逐条保留）。

模块：
  * :mod:`app.services.redact_skill.parse`       第①步 MinerU 解析（``parse_file()``）
  * :mod:`app.services.redact_skill.ledger`      第③步 账本 → 三件套（``apply_ledger()``，fail-closed 12 项）
  * :mod:`app.services.redact_skill.review_pack` 第⑤步 逐页复核包（``build_review_pack()``）
  * ``docs/``                                    《脱敏规范》《账本格式契约》（判定标准与账本 schema 正文）

三个模块都保留 ``__main__`` CLI（``python3 -m app.services.redact_skill.<module> ...``），
库化入口不 print、不 ``sys.exit``，失败抛各自的 ``*Error``（``exit_code`` 保留原 CLI 退出码）。

本 ``__init__`` 刻意不 import 任何子模块：``ledger`` 纯标准库、``parse`` 需 httpx、
``review_pack`` 需 PyMuPDF，按需导入以免把重依赖拖进无关调用方。
"""
