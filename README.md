# LexMask

面向法律文书的本地化脱敏工作台：判决书、笔录、合同、证据材料在本机或内网完成敏感信息识别、复核与真脱敏导出——原始文件不离开部署环境。

## 它做什么

上传文档 → OCR/版式解析 + 语义 NER（人物、机构、证件号、案号等）+ 视觉检测（印章、签字、证件、人脸、指印）→ 人工复核 → 打码 / 化名 / 替换输出。全程本地推理，支持批量队列与任务管理。

## 核心特性

- 中文与中英混排文书：PDF（含扫描件）、Word、图片、纯文本
- 文本链路：PP-StructureV3 OCR + HaS Text 语义 NER，正则兜底
- 视觉链路：LocateAnything-3B + OpenCV 骑缝章补全，章压文字找回
- 化名模式：组织分池化名、公共机构白名单保留
- PDF 双链路输出：MASK 真打码栅格化 / 替换走 docx 回转
- 供料模式（原名「喂Agent」）：PDF/Word/文本 → 脱敏 Markdown + 映射表 + 保留清单，可直接供给云端 AI；单文件走「喂料」页，批量走批量第四通道（[接口基线](./docs/接口基线-喂Agent模式-agentmd.md)）
- 国产算力：NVIDIA + 海光 DCU（DTK 25.04+）双栈
- 多用户隔离、Docker Compose 一键部署

## 快速开始

模型权重不入库，启动前放置（**默认走 ModelScope**，国内直连；org 与 HF 不同名，内容已 sha256 对账）：

| 服务 | 路径 | 来源 |
|---|---|---|
| ner | `backend/models/has/HaS_Text_0209_0.6B/` | ModelScope `TencentXuanwu/HaS_Text_0209_0.6B`（与 HF [xuanwulab/HaS_Text_0209_0.6B](https://huggingface.co/xuanwulab/HaS_Text_0209_0.6B)（MIT）逐字节一致） |
| visual-features | `backend/models/locateanything/LocateAnything-3B-HF/` | 官方权重（NVIDIA 非商用许可）；仅 `--with-visual` 视觉档需要，默认档可不放 |

```bash
docker compose --profile gpu up -d    # 打开 http://localhost:3000
```

> 无宿主前置：.doc 老格式转换所需 LibreOffice 已烘焙进 backend 镜像（2026-11 起），开箱即用。

本地开发与测试门禁：

```bash
cd backend && pytest tests/
cd frontend && npm run build && npm test && npm run lint
```

## 本地 NVIDIA 开发环境（Issue#217）

给谁用：在一台有 NVIDIA 显卡的机器上做日常功能调试的开发者——不必为了复现一个普通 bug 去开按小时计费的云实例。云实例（DCU）保留给三类场景：验收（门④）、性能/并发调优、DCU 特有行为确认。**分支模型不变**：本地与云只是运行环境不同，代码同源。

三个模型引擎各自可选「本地 GPU / 云端」：

| 档位 | 命令 | 起什么 | 本地显存 |
|---|---|---|---|
| 默认档 | `./start_local.sh` | 后端+前端+NER(GPU)+OCR(GPU)+**MinerU(GPU, flash 档)**；LA 关 | ≈7GB（脚本预算口径 7.2GB） |
| 视觉档 | `./start_local.sh --with-visual --no-mineru --ocr cloud` | 再加本地 LA（≈9GB）；12GB 卡装不下其余引擎——本地 MinerU/OCR 必须让位，漏给会**硬报错强制** | ≈11GB |
| 全云档 | `./start_local.sh --cloud` | 只起后端+前端，NER/OCR/LA/MinerU 全走云端隧道 | ≈0 |

- 引擎细粒度：`--ner gpu|cloud`、`--ocr gpu|cloud`、`--with-visual`（本地）/ `--visual cloud`（云端），LA 默认关（普通 Word 文档用不到它）。
- 云端 = **自有实例的 SSH 隧道**（转发现役端口 8080/8082/8090），不是第三方云 API；隧道你自己开，地址用环境变量或根目录 `.env` 的 `OCR_BASE_URL` / `VISUAL_FEATURES_BASE_URL` / `HAS_TEXT_VLLM_BASE_URL` 提供——`--xx cloud` 而地址没配会立即报错，不起半残栈。脚本不内嵌任何地址/口令；真实案卷禁止发往第三方云服务。
- 勾了视觉识别项但 LA 没起：上传页直接显示「服务未启动」（PR② 起），提交任务也会秒级明确失败——绝不静默跳过（印章是要打码的对象，漏检=泄漏）。
- MinerU 喂料：**默认启用（flash 档，Issue#226）**——flash 无常驻 vLLM 引擎、显存轻、单文件秒级；`--mineru-tier standard` 切标准档（≈6.5GB 含引擎，表格型/质量优先场景；与本地 OCR 互斥，脚本会明确报错给指引，完整形态建议上云实例）；`--no-mineru` 关闭；`--mineru cloud` 走云端隧道。**供料模式全链可用**（Issue#219 起）——backend 适配层按产物实际 schema 自动分流：3.x `content_list`（现役实例 3.4.5）与 4.x `docvortex.middle`（本地容器 4.1.3）归一到同一内部表示，将来 MinerU 再升大版本=新增解析分支；未知 schema 显式失败不静默。边界：4.x flash 档暂无公章哨兵来源（3.x 不受影响）。
- 停止：`./stop_local.sh`（数据卷保留）。原有部署方式完全不变：`docker compose --profile gpu up -d` 照旧可用（.doc 转换所需 LibreOffice 已烘焙进镜像，无需宿主安装）。

## 文档导航

| 主题 | 位置 |
|---|---|
| 云上源码部署 B 方案（NVIDIA / ModelScope 通用；`setup_cloud.sh`+`start_cloud.sh`） | [cloud-deploy/README_CLOUD.md](./cloud-deploy/README_CLOUD.md) |
| 海光 DCU（K100_AI / DTK 26.04）首次部署教程（历史参考） | [docs/deploy/](./docs/deploy/) |
| 海光 DCU 适配总览（镜像矩阵/卡型/坑清单） | [docs/dcu/海光DCU适配总览.md](./docs/dcu/海光DCU适配总览.md) |
| 开发工作流 / 测试门禁 / 仓库纪律 | [docs/WORKFLOW.md](./docs/WORKFLOW.md) · [docs/开发门禁-测试与独立评审规范.md](./docs/开发门禁-测试与独立评审规范.md) · [docs/协同开发规范-gh使用与仓库纪律.md](./docs/协同开发规范-gh使用与仓库纪律.md) |
| 用户文档中心（产品简介 / 功能介绍 / 配置 / 常见问题 / 更新日志） | 登录后左侧导航「文档中心」，或直接访问 `/docs` |
| 项目总文档（技术 / 证据 / 术语 / 维护规则，非用户文档） | [docs/项目总文档/](./docs/项目总文档/) |
| 性能与质量白皮书 | [docs/性能与质量白皮书.md](./docs/性能与质量白皮书.md) |
| NER 评测套件 | [eval/README.md](./eval/README.md) |

> **⚠️ 两条部署线不要混用**：`cloud-deploy/start_cloud.sh` 只服务上面的 B 方案（NVIDIA 环境：venv-vllm、CPU OCR、前端 3000）。**海光 DCU 租用实例（DTK 25.04.2）不适用**——其启动/运维走私有辅仓 `LexMask-workspace/docs/deploy/`（SSH 信息、环境清单、服务运维；冷启动脚本 `start_all_dcu.sh` 在云实例持久卷 `/root/private_data/redaction-persist/`）。注意本仓 `docs/deploy/` 是 DTK 26.04 的历史部署教程，不是 DCU 租用实例的运维入口；DCU 技术背景见 `docs/dcu/海光DCU适配总览.md`。

## 致谢

项目早期架构与技术思路参考了 [DataInfra-RedactionEverything](https://github.com/ttttccxxui/DataInfra-RedactionEverything)（source-available 项目）。当前前端、业务层与交付链路已为本项目独立重构实现，详情见各模块文档。

## 许可证

[Personal Use License 1.0](./LICENSE)——个人非商业使用免费；组织、生产与商业使用需商业授权，第三方组件授权亦须自行清理（详见 LICENSE 文件）。

