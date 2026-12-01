"""
应用配置管理
支持从环境变量和 .env 文件加载配置
"""
import json
import logging
import os
import secrets
import socket
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
_LOCAL_MODEL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_WSL_URL_CACHE_TTL_SEC = 30.0
_WSL_URL_CACHE: dict[tuple[str, int], tuple[float, str | None]] = {}


def _resolve_local_path(raw: str, *, base_dir: Path = BACKEND_DIR) -> str:
    """Resolve relative repo-local paths against the backend root, not the process CWD."""
    value = str(raw or "").strip()
    if not value:
        return ""
    expanded = Path(os.path.expandvars(os.path.expanduser(value)))
    if expanded.is_absolute():
        return str(expanded.resolve())
    return str((base_dir / expanded).resolve())


def _hide_file_windows(path: str) -> None:
    """Best-effort: set the 'hidden' attribute on Windows via kernel32."""
    try:
        import ctypes
        # FILE_ATTRIBUTE_HIDDEN = 0x2
        ctypes.windll.kernel32.SetFileAttributesW(path, 0x2)  # type: ignore[union-attr]
    except Exception:
        pass


def _tcp_connects(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wsl_host_candidates() -> list[str]:
    candidates: list[str] = []
    explicit = os.environ.get("WSL_MODEL_HOST", "").strip()
    if explicit:
        candidates.append(explicit)
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["wsl.exe", "-e", "bash", "-lc", "hostname -I"],
                capture_output=True,
                encoding="utf-8",
                errors="ignore",
                text=True,
                timeout=2.0,
                check=False,
            )
            for token in (result.stdout or "").split():
                parts = token.split(".")
                if len(parts) == 4 and all(part.isdigit() for part in parts):
                    candidates.append(token)
        except Exception:
            logging.getLogger(__name__).debug("Unable to resolve WSL host", exc_info=True)
    seen: set[str] = set()
    return [item for item in candidates if item and not (item in seen or seen.add(item))]


def _url_with_host(base_url: str, host: str) -> str:
    parsed = urlparse(base_url)
    netloc = host
    if parsed.port:
        netloc = f"{host}:{parsed.port}"
    return urlunparse((parsed.scheme or "http", netloc, parsed.path.rstrip("/"), "", "", ""))


def _resolve_wsl_localhost_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if host not in _LOCAL_MODEL_HOSTS:
        return base
    if _tcp_connects(parsed.hostname or host, port):
        return base

    cache_key = (base, port)
    now = time.monotonic()
    cached = _WSL_URL_CACHE.get(cache_key)
    if cached and now - cached[0] <= _WSL_URL_CACHE_TTL_SEC:
        return cached[1] or base

    for candidate in _wsl_host_candidates():
        if _tcp_connects(candidate, port):
            resolved = _url_with_host(base, candidate)
            _WSL_URL_CACHE[cache_key] = (now, resolved)
            logging.getLogger(__name__).info("Resolved local model service %s through WSL host %s", base, candidate)
            return resolved

    _WSL_URL_CACHE[cache_key] = (now, None)
    return base


def _load_or_create_jwt_secret(data_dir: str) -> str:
    """Load or generate a JWT secret.

    Resolution order:
    1. ``LEGAL_REDACTION_JWT_SECRET`` environment variable (highest priority)
    2. Persisted file in *data_dir* (``jwt_secret.json``)
    3. Generate a new secret, persist it, and return it.

    On Windows the file is marked *hidden* as a best-effort protection
    (``os.chmod 0o600`` has no effect on NTFS).
    """
    logger = logging.getLogger(__name__)

    # --- 1. Environment variable -------------------------------------------------
    env_secret = os.environ.get("LEGAL_REDACTION_JWT_SECRET", "").strip()
    if env_secret:
        logger.debug("JWT secret loaded from LEGAL_REDACTION_JWT_SECRET env var")
        return env_secret

    # --- 2. Existing file --------------------------------------------------------
    secret_path = os.path.join(data_dir, "jwt_secret.json")
    if os.path.exists(secret_path):
        try:
            with open(secret_path) as f:
                secret = json.load(f).get("secret", "")
            if secret:
                return secret
        except (json.JSONDecodeError, OSError, KeyError) as e:
            logger.warning("JWT secret file corrupted, regenerating: %s", e)

    # --- 3. Generate & persist ---------------------------------------------------
    secret = secrets.token_urlsafe(32)
    os.makedirs(data_dir, exist_ok=True)
    try:
        with open(secret_path, "w") as f:
            json.dump({"secret": secret}, f)
    except OSError as e:
        logger.error("Failed to persist JWT secret: %s", e)

    # Platform-specific file protection
    if os.name == "nt":
        _hide_file_windows(secret_path)
        logger.warning(
            "Windows: JWT secret file '%s' is hidden but NOT permission-protected "
            "(NTFS does not honour POSIX chmod). Consider setting the "
            "LEGAL_REDACTION_JWT_SECRET environment variable instead.",
            secret_path,
        )
    else:
        try:
            os.chmod(secret_path, 0o600)
        except OSError:
            pass

    return secret


class Settings(BaseSettings):
    """应用配置"""

    # 应用基础配置
    APP_NAME: str = "DataShield 脱敏数据基础设施"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    # Session/CSRF cookies carry the Secure flag by default (HTTPS-only). A
    # plain-HTTP intranet deployment (e.g. accessed over an SSH-tunnelled
    # http://localhost) MUST set COOKIE_SECURE=0, or the browser silently
    # drops the Secure cookie and every mutating request fails CSRF (403).
    COOKIE_SECURE: bool = True

    # API 配置
    API_PREFIX: str = "/api/v1"

    # "本地服务"面板只显示本项目使用的 GPU 卡（nvidia-smi 物理 index，逗号/空格分隔）。
    # 共享多卡机上其它卡属于别的项目；空=显示全部（单机/开发向后兼容）。如 "6,7"。
    VISIBLE_GPU_INDICES: str = ""

    # CORS 配置
    CORS_ORIGINS: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # 文件上传配置
    UPLOAD_DIR: str = "./uploads"
    OUTPUT_DIR: str = "./outputs"
    DATA_DIR: str = "./data"
    # 文档中心内容根目录（Markdown 知识库，见 app/services/docs_service.py）。
    # 相对路径按 backend 根解析；生产可用卷挂载覆盖以实现热更新。
    DOCS_ROOT: str = "./docs-content"
    # 单文件上传上限（字节）；0 = 不限制。部署方需要时用环境变量恢复，如 MAX_FILE_SIZE=52428800。
    # ge=0：负数在启动时即报错——各校验点只对「0=不限 / 正数=上限」两种取值有定义
    MAX_FILE_SIZE: int = Field(default=0, ge=0)
    # DICOM 专用上传上限（字节）；0 = 跟随 MAX_FILE_SIZE（主变量默认 0=不限制，故整体语义不变）。
    # ge=0：显式设负数（如 DICOM_MAX_UPLOAD_BYTES=-1）在启动时即 ValidationError，
    # 不再被 dicom.py 的 max(0, ...) 静默夹成 0=不限（fail-open，Issue #24）。
    DICOM_MAX_UPLOAD_BYTES: int = Field(default=0, ge=0)
    # Issue #92：.doc 解禁——#46 判「转换链不可用」实为当时实例宿主未装 LibreOffice，
    # 2026-09-18 实例探针（含 WPS 真实样本）转换/解析/脱敏 0 残留；.rtf 仍不予受理
    # （解析毁 CJK 转义、成品残留原文）。
    ALLOWED_EXTENSIONS: list[str] = [
        # Documents
        ".docx",
        ".doc",
        ".txt",
        ".md",
        ".html",
        ".htm",
        # PDF
        ".pdf",
        # Images
        ".jpg",
        ".jpeg",
        ".png",
        ".bmp",
        ".gif",
        ".webp",
        ".tif",
        ".tiff",
    ]

    # LocateAnything visual feature service
    VISUAL_FEATURES_BASE_URL: str = "http://127.0.0.1:9090"
    VISUAL_FEATURES_MODEL_NAME: str = "LocateAnything-3B"
    VISUAL_FEATURES_TIMEOUT: float = 240.0
    VISUAL_FEATURES_CONF: float = 0.25
    # LA 多采样共识: 同图跑 N 次 seedless 采样, 只保留多数次都出现的框, 压 temp0.7
    # 开放采样的波动(不动采样参数)。1=关(默认,向后兼容); 建议 3。
    # MIN_VOTES=0 表示自动取多数(N//2+1)。结果按图片hash缓存, 重新识别返回同一结果。
    LOCATE_ANYTHING_CONSENSUS_SAMPLES: int = 1
    LOCATE_ANYTHING_CONSENSUS_MIN_VOTES: int = 0
    LOCATE_ANYTHING_CONSENSUS_IOU: float = 0.5
    # Issue#96: 公章框来源。mineru = 公章框改由 MinerU sidecar 的 seal 块提供，
    # **框级替换**：LA 请求类别一字不改（official_seal 仍在下传列表，VL 印章通道
    # 因此照旧活跃），只在框合并前把 LA 产出的 `locate_anything:*` 章框整批换成
    # MinerU 章框；la = 维持现役 LA 通道（逐位等价改前行为）。
    # Issue#96 门④ AC2 判定：生产链下 MinerU 章框的章级召回 0.5652 < 现役 LA 0.5942 − 0.02
    # （噪声地板 0.00 pp，差异真实）⇒ 不满足「默认换源」验收线，故**默认保持 la（零行为变化）**；
    # 想用 MinerU 章框（精确率 +5.6 pp、误报/页减半、LA 不可用时仍出章）需显式设 mineru。
    VISUAL_SEAL_SOURCE: str = "la"
    # MinerU 单文件解析的等待上限（秒）；超时/异常按「MinerU 失败态」处理。
    VISUAL_SEAL_MINERU_TIMEOUT: float = 60.0
    # MinerU 失败/形态漂移时是否回落 LA 公章通道。
    # True（默认）=保召回：LA 章框照旧参与链路；False=严格换源：宁缺毋滥。
    VISUAL_SEAL_MINERU_FALLBACK_TO_LA: bool = True
    # HaS-Image YOLO supplement service (empty = disabled). Runs every page
    # alongside the grounding model: native-resolution small-object recall
    # (stacked seal halves, watermark QR codes) at ~100ms.
    HAS_IMAGE_URL: str = ""
    # Specialized signature detector (conditional-detr, Apache-2.0) — a single-
    # class model that never learned to box printed text, so it does NOT fire on
    # 乙方:/甲方: labels the way the LocateAnything grounding VLM does, and it is
    # deterministic (no sampling variance). When set, it REPLACES the LA signature
    # channel: hybrid full-page-640 + tile-fallback, then OCR-prune + seal absorb.
    # Empty = keep the LA signature grounding.
    SIGNATURE_DETECTOR_URL: str = ""
    # Base URL of the specialized YOLO11 inked-fingerprint (捺印) detector service.
    # When set, it REPLACES the LA/YOLO fingerprint channel (recalls pale/red prints
    # the VLM missed, no bare-finger/seal FP — trained grayscale on synthetic
    # 捺印-on-document data). Empty = keep the LA fingerprint grounding.
    FINGERPRINT_DETECTOR_URL: str = ""
    # Dedicated LocateAnything signature-only pass, higher recall on faint
    # handwritten signatures than the shared multi-category detect. Scoped to
    # signatures — seals/codes come from the main LA detect + YOLO. Empty = off.
    LA_SIGNATURE_URL: str = ""
    # Fold signature boxes centered inside a seal into the seal hull —
    # LocateAnything misreads stamp content as phantom signatures, so absorb them.
    ABSORB_SIGNATURES_IN_SEALS: bool = True
    # In-flight cap for the model-centric verify re-ground (one native-res crop
    # per grounding box). Same shared-LA-card resource limit as the fragment
    # cap, not a detection knob.
    VISUAL_VERIFY_CONCURRENCY: int = 4
    # Merge the per-category visual fan-out into ONE /detect request when the
    # LA server runs in vLLM prompt-embeds mode (single MoonViT vision encode
    # shared across categories). Off by default; enable together with the
    # vLLM deploy (LOCATE_ANYTHING_VLLM_URL) — in HF mode a merged request is
    # SLOWER (server runs categories serially inside one lock slot; measured
    # 5.4s vs 3.3s fan-out).
    VISUAL_DETECT_BATCH_CATEGORIES: bool = False
    # Physical seal arbiter: a 公章 is a sparse ink impression (paper shows
    # through; colored coverage ≤0.18 on real stamps), while a printed
    # masthead/banner/logo is a solid colored fill (≥0.59). Drop official_seal
    # boxes that are majority-colored — kills the 中国裁判文书网 banner the
    # cascade grows a seed into, source-independent. Real stamps always pass.
    VISUAL_SEAL_SOLID_FILL_REJECT: bool = True
    VISUAL_FEATURES_COORD_MODE: int = 1000
    VISUAL_FEATURES_MAX_IMAGE_SIDE: int = 1408
    VISUAL_FEATURES_SIGNATURE_MAX_IMAGE_SIDE: int = 1280
    LOCATE_ANYTHING_MAX_NEW_TOKENS: int = 8192

    # 本地持久化（空串 = 跟随 DATA_DIR 自动派生，见 model_validator）
    FILE_STORE_PATH: str = ""
    JOB_DB_PATH: str = ""
    # 单文件供料任务持久索引（Issue #282）；空 = DATA_DIR/agent_md_tasks.sqlite3
    AGENT_MD_TASK_DB_PATH: str = ""
    PIPELINE_STORE_PATH: str = ""
    PRESET_STORE_PATH: str = ""
    ENTITY_TYPES_STORE_PATH: str = ""
    WORD_POOL_STORE_PATH: str = ""
    MODEL_CONFIG_PATH: str = ""

    # PaddleOCR-VL 微服务配置（独立进程，端口8082）
    OCR_BASE_URL: str = "http://127.0.0.1:8082"
    # MinerU sidecar（喂Agent模式，独立 venv 常驻 16581，Issue#75）
    MINERU_API_BASE_URL: str = "http://127.0.0.1:16581"
    # MinerU 异步解析任务轮询间隔（秒）
    MINERU_POLL_INTERVAL: float = 2.0
    # 单个解析任务整体超时（秒）；350 页实测约 29min，默认 2h
    MINERU_TASK_TIMEOUT: float = 7200.0
    # 喂Agent模式 NER 分块字符数（防止超长文本截断重试风暴，Issue#41 教训）
    AGENT_MD_CHUNK_CHARS: int = 6000
    # ---- Issue#375 供料模式脱敏引擎（skill = 服务端 agent 运行时 / local = 旧 NER 链）----
    # 默认 skill；local 仅运维/对照/救火用，**不设用户面切换入口**（Issue 正文 §7-1）。
    # 运行时覆盖：data/agent_md_engine.json（super_admin 面写入，见 app/core/agent_md_runtime.py）。
    AGENT_MD_ENGINE: str = "skill"
    # agent 进程命令（JSON 数组或 shell 词法字符串）；**空 = 未配置 → 显式失败 fail-closed**，
    # 绝不回落 local（Issue 正文 §4）。测试/开发用假 agent 脚本注入。
    AGENT_MD_AGENT_CMD: str = ""
    # run 目录根（空 = DATA_DIR/agent_runs）；用户面过程事件也落这里（与 page_event_log 诊断面分离）。
    AGENT_MD_RUN_DIR: str = ""
    # agent 进程整体超时（秒）；0 = 用 skill_engine 的 base(1800s) + 每页增量(120s/页)。
    AGENT_MD_AGENT_TIMEOUT: float = 0.0
    # VL 推理常 >120s（大图 CPU/显卡繁忙时）；可用环境变量 OCR_TIMEOUT 覆盖
    OCR_TIMEOUT: float = 360.0
    # PaddleOCR-VL generation budget. Long scanned contract pages can exceed
    # 512 tokens; keep this configurable so accuracy and latency can be tuned
    # per GPU.
    OCR_MAX_NEW_TOKENS: int = 2048
    # 主后端探测 OCR /health 的超时（秒）；首次加载模型较慢，过短会被显示「离线」
    OCR_HEALTH_PROBE_TIMEOUT: float = 5.0
    # 单页视觉识别门限（秒）。#198：病理页（复读截断→补查逃逸）全链 =
    # OCR + 种子循环烧满 max_tokens（实测 ~84s，保确定性不可免）+ 逃逸补查
    # + 同页其余类型批 + 核验，实测 ~140-200s；180 无尾部余量会贴线误杀
    # （真实案卷第 34 页 179.99s vs 180.0s 差 72ms 整卷作废）。300 = 门④
    # 实测病理链耗时 ×1.5 余量；#199 落地后超时不再致命，本值仅剩止血意义。
    BATCH_RECOGNITION_PAGE_TIMEOUT: float = 300.0
    # Per-file page-level concurrency for vision recognition. This is not batch
    # item concurrency; JOB_CONCURRENCY controls how many job items the worker
    # consumes at once. The runtime caps this value to the current file's page
    # count, and the validator below clamps operator overrides to 1..8. Lower
    # this to 1 when GPU memory is already above the saturation ratio or model
    # services are cold.
    BATCH_RECOGNITION_PAGE_CONCURRENCY: int = 2
    # Page concurrency for the multi-page visual-features merge pass. Default 1
    # keeps the historical serial behaviour (safe on a single GPU); deployments
    # with one LocateAnything instance per card can raise to 2.
    BATCH_VISUAL_MERGE_PAGE_CONCURRENCY: int = 1
    # Issue#274：首段第 1 页独占首发——调度器结构性保证「最先调度 + 最先落账」
    #（非并发参数的巧合）。触发面 = 卷页数 > 2 且 > 并发槽位（#175 门①.5 教训：
    # N=k 碰撞区须覆盖；N ≤ 2 时页 1 本就在首发窗口，独占无收益只牺牲并发峰值）。
    # 置 False 回退「全部页同时入信号量池」的旧行为。窗口墙钟代价见方案 §2.2.1
    #（page 模式 <1%、file 回滚模式 <10%）。
    BATCH_RECOGNITION_FIRST_PAGE_PRIORITY: bool = True
    # GPU memory used/total ratio at/above which vision page concurrency is
    # forced down to 1. Raise on multi-service cards whose *static* residency is
    # already high (e.g. dual-GPU prod ~80% at idle) so healthy load is not
    # misread as saturation.
    GPU_SATURATION_RATIO: float = 0.90
    # Single-GPU safety: OCR/HaS and LocateAnything run SEQUENTIALLY. On one GPU,
    # running both heavy VLMs at once causes ~5-10x slowdown from contention
    # (measured: 54s parallel vs ~10s serial on one file).
    SERIALIZE_SHARED_GPU_MODELS: bool = True
    VISION_DUAL_PIPELINE_PARALLEL: bool = False
    # R7w gray-launch switch: adopt LocateAnything handwriting-grounding row
    # geometry to coverage-preservingly tighten over-tall OCR value boxes.
    # Default OFF — the tighten is leak-safe (hull(LA∪measured-ink), never below
    # ink) but the LA grounding pass costs a GPU round-trip, so it is opt-in
    # until validated on real forms.
    VISION_LA_VERTICAL_TIGHTEN: bool = False
    # PaddleOCR-VL toggle. Dropped from the default deployment: when false the
    # backend never calls the VL /ocr endpoint and routes all OCR through
    # PP-StructureV3 (the current, faster, more precise path).
    OCR_VL_ENABLED: bool = False
    # PP-StructureV3 is the document OCR/layout path now that PaddleOCR-VL is
    # dropped. Keep enabled.
    OCR_STRUCTURE_ENABLED: bool = True
    OCR_STRUCTURE_MIN_VL_BOXES: int = 12
    # PP-StructureV3 is the primary (and only) document OCR path. The VL fusion
    # supplement below stays off unless VL is re-enabled.
    OCR_STRUCTURE_PRIMARY: bool = True
    OCR_STRUCTURE_PRIMARY_MIN_BOXES: int = 8
    OCR_MAX_IMAGE_SIDE: int = 2048
    # When PP-StructureV3 already returns enough text boxes, use it directly by
    # default. Enable this only when tighter PaddleOCR-VL text fusion is worth
    # the extra GPU pass on the current hardware.
    OCR_STRUCTURE_PRIMARY_SUPPLEMENT_VL: bool = False
    # Use PP-StructureV3 as a short-field precision supplement for OCR/HaS
    # semantic detection. Disabled by default to keep the OCR path VL-only.
    OCR_STRUCTURE_TEXT_PRECISION_ENABLED: bool = False
    OCR_TEXT_BLOCK_CACHE_TTL_SEC: float = 300.0
    OCR_TEXT_BLOCK_CACHE_MAX_ITEMS: int = 128
    # For born-digital PDFs, use the native text layer as OCR coordinates and
    # still let HaS Text decide semantics. Scanned PDFs automatically fall back
    # to the image OCR path when the text layer is too sparse.
    PDF_TEXT_LAYER_VISION_ENABLED: bool = True
    PDF_TEXT_LAYER_MIN_CHARS: int = 80
    # True: OCR 服务离线时直接报错而非尝试 CPU 回退（防止超慢推理阻塞队列）
    OCR_REQUIRE_GPU: bool = False
    # Issue#347：扫描页 ±90° 方向归一（关键词清醒判别 try-and-pick）总开关。
    # False = ops 急停：全部页按原样 OCR（回到 #347 修复前行为）。
    SCAN_ORIENTATION_NORMALIZE_ENABLED: bool = True

    # VL-MD 管线（Issue #66/#50）：PaddleOCR-VL 转 MD 服务（独立进程，端口8095，
    # POST /parse {"path","raw":true} -> {"markdown","raw_texts"}；实例侧部署见 #40 实录）
    VL_PARSE_BASE_URL: str = "http://127.0.0.1:8095"
    # VL 页级转 MD 实测 12-50s/页（DCU 300W 功耗帽），留足余量
    VL_PARSE_TIMEOUT: float = 600.0

    # 文本 NER：HaS Text（默认 vLLM 8080/v1，OpenAI 兼容；llama.cpp 仅保留为旧调试入口）
    HAS_LLAMACPP_BASE_URL: str = "http://127.0.0.1:8080/v1"
    HAS_MODEL_PATH: str = "./models/has/HaS_Text_0209_0.6B_Q4_K_M.gguf"
    HAS_TEXT_RUNTIME: str = ""
    HAS_TEXT_VLLM_BASE_URL: str = "http://127.0.0.1:8080/v1"
    HAS_TEXT_MODEL_NAME: str = ""
    HAS_TIMEOUT: float = 120.0
    HAS_NER_CONTEXT_TOKENS: int = 8192
    # Issue#104：上下文探测（GET /v1/models → max_model_len）失败时的安全回落值。
    # 4096 = 已知最小部署链上下文（docker-compose 与 cloud start_cloud 都是 4096）；
    # 探测失败时回落到 min(HAS_NER_CONTEXT_TOKENS, 本值)——绝不允许回落到比它
    # 更大的数（4096 链上回落 8192 = 原样退回被 400 的旧病）。
    HAS_NER_CONTEXT_FALLBACK_TOKENS: int = 4096
    HAS_NER_MAX_TOKENS: int = 8192
    # Second-pass HaS query label that extracts the bare value token from an
    # AMOUNT entity（人民币每亩每年100元 → 100元）. Queried as 金额, HaS keeps
    # the unit context (its training semantics); queried as 数值 it returns
    # the value itself — so the narrowing is the model's own judgment, no
    # hand-written token grammar. Verified stable on the 5090 corpus (5 cases
    # x2 runs: business-context amounts, 保底 CJK amounts, 40% percents,
    # thousands separators, multi-value spans). Empty string disables.
    AMOUNT_VALUE_QUERY_LABEL: str = "数值"
    HAS_NER_MAX_TYPES_PER_REQUEST: int = 12
    HAS_NER_CUSTOM_MAX_TYPES_PER_REQUEST: int = 16
    # Owner decision (2026-07-10): NER batch token budget runs at the
    # model context scale — 900 split batches too aggressively and diluted
    # recall; 8072 keeps one batch for typical pages (context ceiling 8192).
    HAS_NER_TYPE_BATCH_TARGET_TOKENS: int = 8072
    HAS_NER_SINGLE_PASS_MAX_TYPES: int = 96
    HAS_NER_SINGLE_PASS_MAX_TEXT_CHARS: int = 1600
    # Issue#103：4 → 8。同款 prompt 直压 vLLM 实测（2026-10-15 DCU，
    # HaS_Text_0209_0.6B @ 8192 ctx）：短文本 1600 字 7 型 k=1 3.62s→k=16 4.26s
    # （0.28→3.76 req/s，13.4×）、19 型 13.7×、38 型 14.1×；长 prompt 6000 字/38 型
    # k=1 8.15s / k=4 9.23s / k=8 10.38s（甜点）/ k=16 20.41s / k=32 32.61s
    # —— 长 prompt 在 k≈8 之后转差，故统一取 8（validator 上限亦为 8）。
    # 同卷 A/B：78 页文本卷闸门 4→8 = 53.30s→33.03s（1.61×），36 次调用与 1468
    # 实体逐条不变（同工作量、仅更并行）。
    HAS_NER_MAX_PARALLEL_REQUESTS: int = 8
    # Issue #23 轴A：类型语义分组并发。off = 现状（token 预算单批/自适应分批）；
    # semantic = 按 G1 人员/组织、G2 标识号码、G3 时空固定映射拆组并发，每组
    # 输出 token 少（60~100），配合服务端 batch（轴B）摊薄 decode 带宽。
    # 组间类型按构造不相交；未映射类型（自定义/扩展）全部落入兜底批。
    HAS_NER_TYPE_GROUPING: str = "off"
    # 全进程 HaS NER 并发闸门（shared_gpu_inference_slot 的信号量大小）。
    # 1 = 历史串行行为（单卡小显存部署安全默认）；vLLM 多实例部署可放开。
    # Issue#33: 默认 4——vLLM 服务端 continuous batching 需要看到并发请求；
    # inflight registry 保证同负载不重复计算。
    # Issue#103：4 → 8，与 HAS_NER_MAX_PARALLEL_REQUESTS 同源同值（同一条实测
    # 曲线）。这是**唯一真正绑定并发**的闸门（shared_gpu_inference_slot 的信号量），
    # 但 SERIALIZE_SHARED_GPU_MODELS=False 时整闸被旁路。
    # 注意：8 的证据来自 DCU 云实例（单卡专跑 HaS）。**双卡 5090 生产机的 KV cache
    # 预算更紧**（双实例 × 每实例 ~3），该部署在 deploy/dual-5090/backend_g0.sh 里
    # 显式钉住改前档位——未在该机实测前，不要跟随本默认值放开。
    HAS_NER_GLOBAL_MAX_INFLIGHT: int = 8
    # residual verify 段的页内并发窗口（Issue#33 PR-B）。独立于闸门的硬界：
    # 闸门旁路（SERIALIZE_SHARED_GPU_MODELS=False）时防止 N 个值同时砸 vLLM。
    # 实际并发 = min(CAP, GLOBAL_MAX_INFLIGHT, 待验证值数)。
    # Issue#103：4 → 8。生产台账 9845 次带槽位调用里 9743 次（99.0%）是
    # `OCR HaS Text residual verify NER`，即扫描件逐页耗时几乎全由本窗口决定；
    # verify 是"单值单类型"短 prompt，实测短文本曲线支持到 k=16，取 8 留余量。
    HAS_NER_VERIFY_PARALLEL_CAP: int = 8
    # 批量自证（第二级杠杆，默认关）。>0 时同类型待验证值按 N 个一批合并问。
    # 长列表召回稀释正是 residual 机制诞生的原因（0712 实证），开启前必须
    # 在真实案卷页 A/B 实证。
    HAS_NER_VERIFY_BATCH_SIZE: int = 0
    # 页内自证任务条数硬上限（Issue#136）。0 = 不限。病态密页主查收编数百
    # 数字串后，残余逐值自证会把单页模型调用推到 500+（云实测 519 次 /
    # 211.5s 模型耗时）。>0 时按「值在原文
    # 首次出现的位置」升序取前 N 条（不随模型 JSON key 顺序漂移），被截断的值
    # 不进入结果——与「自证未确认」同一语义（保守、不新增假阳性），代价是
    # 可能少召回。默认值由真实案卷 A/B 定档（见 issue136-verify-cap-plan §3）。
    HAS_NER_VERIFY_MAX_JOBS_PER_PAGE: int = 200
    # NER 完成帽（Issue#41 截断风暴治理；Issue#209 从 2048 放开到 4096）。
    # >0 时帽参与 max_tokens 预算，且预算>帽的调用**前置**沿类型轴主动分批
    # （跳过注定截断的整页调用）；≤0 = 关闭（退回现状）。
    #
    # 为什么放开（Issue#209，2026-10-29 真实第四卷第 133 页实测）：该页真实
    # 实体值 ≈200 个 ⇒ 一次问全需 ≥2048 token 输出，2048 帽下主查**必然**
    # 截断（实测 70–124s 烧满帽）→ 截断恢复（分块补查 + 残差整页重发 + 逐值
    # 自证）把同一页排成 2 次整页 + 20 余次子请求 = 300–427s > 300s 页墙。
    # 同页隔离实测帽=4096 ⇒ **85.3s / 154 值 / 一次收敛**，比"问两遍"更快更全。
    # 上限仍受上下文余量硬约束（`_resolve_ner_budget` 的 context_room）：8k
    # 上下文 + 4k 提示词时实际可用 ≈3.6k，4096 即"放开但不越上下文"的值。
    # 抬高时必须同步复核 #103/#104 的 fill-budget 不变式（实发
    # prompt+max_tokens 必须装进 context - reserve - safety）。
    HAS_NER_COMPLETION_HARD_CAP: int = 4096
    # 每类型完成 token 成本（Issue#41 S1 校准）。原公式 72 token/型对密集 CJK
    # 页低估 ~2.4 倍：S1 实测（2026-10-06，DCU 实例）12 型批请求 2032 自截断、
    # 11 型重查 1960、5 型重查 1528 仍截断——批调用被"自己的预算"腰斩，与模型
    # 卡帽无关（提帽口径实测零变化）。160 = 按截断观测反推（~150-190 取整），
    # 用于预算公式与分批容量反推，批预算回到真实需求之上。
    HAS_NER_TOKENS_PER_TYPE: int = 160
    # 自洽多趟 NER 采样（R4 leak-safe 并集）。K = 主 payload 的采样趟数。
    # K=1 = 现状：单趟 temp=0 贪心种子，与历史逐字等价。并集只增不减 => 恒 ⊇
    # 种子 = 现状超集；temp>0 趟采出的幻觉值交下游 matcher 网住（不匹配 OCR 块
    # 即产 0 region），故放大 K 不新增泄露。第 0 趟恒 temp=0 种子，>=1 趟用
    # HAS_NER_SELF_CONSIST_TEMPERATURE 采样。默认保守（K=1 关闭），人类 GPU
    # 验证 temp>0 是否提升召回 / 是否 2-3 趟饱和 / 是否触发 EngineDead 后再灰度。
    HAS_NER_SELF_CONSIST_SAMPLES: int = 1
    HAS_NER_SELF_CONSIST_TEMPERATURE: float = 0.7
    # 截断补查（truncation re-query）采样温度下限，只升不降（max 语义，消费侧
    # has_client.ner_checked）。Issue#198：temp=0 贪心复读截断后，同温度补查=
    # 同贪心轨迹必然复发（真实案卷 134 页卷第 34 页实测 84s+76s 双循环烧满两次
    # max_tokens）；换采样轨迹才能逃逸。与自洽采样温度同默认值。
    HAS_NER_TRUNCATION_RETRY_TEMPERATURE: float = 0.7
    # 流式复读掐断（Issue#202 生成侧止损）：流式增量解码 + 复读签名实时检测，
    # 命中即断开（复读 ~66s 烧满 → ~5-10s 掐断），finish_reason 按 length 收口
    # 接截断恢复链路（json_repair→分块补查）。通道异常自动回落非流式。
    HAS_STREAM_LOOP_ABORT: bool = True
    # 归一化行复读掐断（Issue#209 生成侧止损②，复用 HAS_STREAM_LOOP_ABORT 之外的
    # 独立判据）：#202 的复读签名抓不到"同一行结构、只差数字"的枚举式复读——真实
    # 案卷 133 页在水印碎片（姓名碎片+17 位编号，每段编号不同）上正是这种形态：
    # 模型一行一行枚举近似重复行，签名匹配不到，只能烧满 max_tokens=2048（实测单
    # 请求 83.4s / 65.5s）。本判据按「数字归一化后的行」计数，同一族出现
    # ≥HAS_STREAM_LINE_REPEAT_MIN_OCCURRENCES 次即断开，finish_reason 按 length
    # 收口（接截断恢复链路）。≤0/关闭时行为与现状一致。
    #
    # **默认关（Issue#209 门④实测）**：模型输出的是 JSON 行
    # `{"text": "*721720240174000394", "type": "编号"}`（≈45 字符，含 CJK「编号」）
    # ⇒ 同一归一化键会重复 74 次，本判据在第 4 行就断开。而该枚举是**真实报关单号
    # 列**（页 133 真值 编号 83 个值、车牌号 29 个），断开后截断恢复只补查"完全缺失
    # 的类型"，正在枚举的类型只留切点前的 ~4 个值 ⇒ 直接砍召回。只有在确认某类卷
    # 的枚举确为水印碎片（而非真实业务值）时才打开；打开前必须复测召回。
    HAS_STREAM_LINE_REPEAT_ABORT: bool = False
    HAS_STREAM_LINE_REPEAT_MIN_OCCURRENCES: int = 4
    HAS_STREAM_LINE_REPEAT_MAX_LINE_CHARS: int = 48
    # 参与归一化行计数的行至少含几个 CJK 字符（默认 1）：纯数字枚举（身份证号列、
    # 卡号列、流水号列）**不**掐断，避免误伤真实的长枚举；水印碎片是「中文碎片+
    # 编号」故必然命中。
    HAS_STREAM_LINE_REPEAT_MIN_CJK_CHARS: int = 1

    # 页级 HaS NER 预算（Issue#209 服务侧止损）：页 133 实测在主查复读（83.4s/次）
    # + 9~12 段补查 + 外层整页重发上烧掉 >420s，撞 300s 页墙后整页清零。给页级
    # NER 一条自己的墙：超预算时**停发剩余阶段**（剩余组/复查/残差），用已聚合的
    # 部分结果收尾并显式记账（stage_status/metrics + WARNING），而不是死在页门限上。
    # 0 = 关闭（退回"只受页门限看管"）。
    # 默认 255s 的来历（门④实测，2026-10-29）：C2 生效后同一病态页在**页级隔离**
    # 探针里（payload 3928 字符 / 13 类型）OCR 20s + NER 159.7s 能收敛（ok=True、
    # 222 个实体值）⇒ 预算必须高于 160s，否则会把"能跑完"的页重新判成失败。
    # 但在**真实流水线**里同一页的 payload 最多 5393 字符 / 20 类型：主查 50s 被
    # #202 签名掐断 → 按缺失类型切 12 段补查、每段仍塞 4 个类型（max_tokens≈860
    # 装不下，反复 finish_reason=length、confirmed=False）⇒ 单次 ner() 内就能吃满
    # 240s，贴住 300s 页墙（06:41 首测：预算应在页墙前 ~33s 触发，演示不出"先于
    # 页墙收尾"）。故取 255s：覆盖最坏一轮（见下"页总量口径"）。
    HAS_NER_PAGE_BUDGET_SEC: float = 255.0
    # 口径（2026-10-29 门⑥ I1 订正）：**从页入口起算的页总量**（含 OCR 与预处理），
    # 不是「只给 NER 的额度」。真实 NER 可用额度 ≈ 255 − OCR ≈ 230s（OCR 实测
    # 20–25s，本卷 149 页全部扫描件，未见过 30s 以上）。
    # 取 255 的来历：页墙 `BATCH_RECOGNITION_PAGE_TIMEOUT=300`（本文件 :331），
    # 留 45s 给视觉通道（LA ~3.6s）+ 区域合并 + 落库，其余给 OCR+HaS NER。
    # 门④实测该页 NER 真实耗时 163–216s（最坏一轮=主查 106s 只出 3 桶 ⇒ 补查集合
    # 变大），加 OCR 25s ⇒ 241s < 255 装得下；再坏一档则该页**显式失败**（strict，
    # 见 HAS_NER_PAGE_BUDGET_STRICT_FAIL），不会静默少扫。
    # 运维口径（门⑥ I2，措辞已按增量复核收回过度断言）：同一个 budget 下重跑**基本
    # 复现**同样的结局（补查温度下限 0.7 会让个别补查批有微小差异，故不是 bit 级幂等，
    # 但「指望重试碰运气跑过」不成立）。「必须过」的卷要么调高本键、要么走 #208 的
    # 页级续跑/提额。`HAS_NER_PAGE_BUDGET_STRICT_FAIL=False` 不是备选：那会退回
    # 「completed 但只扫了一部分」的静默少扫（`has_text_partial_scan` 目前只写不读，
    # 交付面只认 `recognition.failed_pages`）。

    # 预算耗尽后是否把该页判为**失败**（Issue#209）。True（默认）=抛
    # HasTextNerPageBudgetExceeded ⇒ 页级 stage 记入 recognition.failed_pages
    # （与页超时同一条交付拦截链：界面可查 + 有失败页时导出 ZIP 拒绝）；
    # False = 用已聚合的部分结果收尾（仍记 metrics + WARNING），不判失败。
    HAS_NER_PAGE_BUDGET_STRICT_FAIL: bool = True

    # NER **服务级失败**是否把该页判为失败（Issue#263）。True（默认，fail-closed）=
    # 组失败（retry 耗尽后上抛）或负健康 TTL 内跳过 ⇒ 抛 HasTextNerUnavailable ⇒
    # 页级 stage 记入 recognition.failed_pages（与 #209 同一条交付拦截链：失败页
    # 不随交付出厂、单页重试可用）。判据是「该页没被 NER 扫过」而非零实体——空白页/
    # 纯图片页/文本低于最短阈值的页零实体是合法结论，不经本闸。整页缓存命中页
    # 同样不经本闸（缓存即正确实体，NER 无需服务）。False = 回落现状静默口径的
    # 运维阀（组失败/负健康仍记 metrics，页照常 completed）。
    HAS_NER_UNAVAILABLE_PAGE_FAIL: bool = True

    # 视觉列失败是否把页判为失败（Issue#276 §3.4，默认关=本设计口径）。
    # False（默认）：视觉列与文本列正交记账——LA 阶段异常只记
    # `visual_column.failed_reason="visual_stage_error"`（页账机读码 + 投影琥珀
    # chip），页照常 completed、不进 failed_pages（`is_page_fatal_stage_error`
    # 既有语义）。True：用户显式勾选了视觉类型（勾选侧非空）且 LA 阶段异常时，
    # 异常包成 `VisualStageError` 专类升级页级失败（参照 RoutingEvidenceTimeout
    # 先例）；理由码不变。云门④可在隔离栈开 True 观察，不开不阻塞。
    VISUAL_EXPLICIT_TYPE_PAGE_FAIL: bool = False

    # HaS 提示词近似重复折叠（Issue#209 提示词侧止损）：页 133 的 HaS 提示词 323 行
    # 里 293 行（≈90%）是"只差数字"的近似重复行（水印碎片：映峰1450120 /
    # 映峰1450120141 / 术映峰1450120141…）——精确去重杀不掉（每段编号独立），
    # 模型在其上枚举复读。本闸把**短行**（≤MAX_LINE_CHARS）且**归一化后同族
    # ≥FAMILY_MIN_MEMBERS 行**的族折成一行（保留首个），并把丢弃数计入 payload
    # 统计 + WARNING 日志（可审计）。只在提示词行数 ≥MIN_PAYLOAD_LINES 时启用
    # （正常页字节不变；页 133=323 行、页 134=147 行命中，页 132=67 行不命中）。
    # 保守面：要求归一化前含 ≥MIN_CJK_CHARS 个 CJK 字符，纯数字列（身份证号列、
    # 卡号列等）不折叠；长行（真实表格行）不折叠。
    #
    # 默认 **False**（门⑥ 2026-10-29 F1 判定）：族键把一切数字抹成 `#` 后，
    # 「水印碎片「映峰1450120141」→ 映峰#」 与「真实表单列「身份证号
    # 370702199001014521」→ 身份证号#」**同形**。实测 120 行「标签+不同数字」
    # 表单（身份证号/电话/住址各 40 行、每行值不同）折叠后只剩 5 行 ⇒ 115 行
    # 真实值进不了 NER 提示词，而 ADDRESS/单位名等 open-vocab 类型没有正则
    # 兜底 ⇒ 静默少打码。且该能力在本件目标页（第四卷第 133 页）实测折叠
    # **0 行**（病态重复是纯数字列，被 CJK 闸正确挡掉）⇒ 零收益、有损风险。
    # 保留为可开关的辅助能力，等有「族键能区分水印与标签列」的判据再默认开。
    HAS_NER_NEAR_DUP_COLLAPSE: bool = False
    HAS_NER_NEAR_DUP_MIN_PAYLOAD_LINES: int = 120
    HAS_NER_NEAR_DUP_FAMILY_MIN_MEMBERS: int = 3
    HAS_NER_NEAR_DUP_MAX_LINE_CHARS: int = 40
    HAS_NER_NEAR_DUP_MIN_CJK_CHARS: int = 2

    # 截断补查的**每请求类型数上限**（Issue#209 成本结构修复③）。门④实测（一
    # 轮）：同一段 3928 字符文本上「2 类型 / 640 帽」的补查块收敛
    # （finish_reason=stop recovered=2/2），而流水线实际发的「4 类型 / ≈860 帽」
    # 块反复 finish_reason=length、confirmed=False——补查自己又被截断。
    # 该上限**只在整批真装不下完成帽时**生效（容量算术与 #103/#104 同源）；
    # 装得下就单批，不做无谓的类型切分。
    HAS_NER_REQUERY_MAX_TYPES_PER_CALL: int = 2
    # 截断补查的**并发窗口**（Issue#216 补查并行化 / 单文件提速试点）。默认 1 =
    # 串行（与 preview 行为逐字节等价）；>1 时补查任务（文本块 × 类型批）按
    # 窗口线程池并发派发，vLLM 连续批处理吃并发。运行时按 HAS_NER_GLOBAL_MAX_
    # INFLIGHT 钳制——那是**单个闸位内**的扇出上限；各持闸位的调用方（视觉组/
    # docline/批派发）各自在窗口内并发 ⇒ 全局有效并发天花板 = 闸宽 × 窗口
    # （默认配置 8×8=64），不是「不越过闸」。vLLM 服务端排队兜底；闸=1 部署
    # 退化为串行。是否加进程级补查闸待门④实测。
    HAS_NER_SUPPLEMENT_CONCURRENCY: int = 1
    # 补查时**整段单次**的文本字符上限。默认 0 = 始终按行边界分块：门④二轮
    # 实测（2026-10-29 15:27）「整段 3924 字符 × 2 类型」单请求生成 72.6s
    # （模型重读整页再枚举该类全部值），比 450 字符块慢一个数量级。
    HAS_NER_REQUERY_SINGLE_PASS_MAX_CHARS: int = 0

    # 残差 payload 相对主查 payload 的字符上限比（Issue#209 成本结构修复②，
    # 禁「整页重发」）。截断时 `_block_residual_ink` 会判定"几乎整页墨迹都
    # 未被解释"⇒ 残差 payload ≈ 整页（实测 3928 → 5372 字符），用 32000 上限
    # 再发一次 20 类型 ⇒ 又截断 ⇒ 又 12 段补查，这是页内 2 次整页请求的来源。
    # 超过本比例即判定为「截断而非遗漏」：跳过残差重发（记
    # has_text_residual_skipped_oversize + WARNING），缺的类型交给补查链。
    HAS_NER_RESIDUAL_MAX_PAYLOAD_RATIO: float = 0.35
    # 残差跳闸的**绝对字符下限**：只有"绝对量大 + 相对主查也大"才算整页重发。
    # 小页的残差（几十字符、占比天然偏高）照旧发，避免把既有召回路径误杀。
    HAS_NER_RESIDUAL_MIN_CHARS: int = 2000

    # --- 批量异步导出（万级文件：分卷落盘，见 services/export_service.py） ---
    EXPORT_VOLUME_MAX_BYTES: int = 2 * 1024**3   # 每卷 zip ≤2GB
    EXPORT_VOLUME_MAX_FILES: int = 1000          # 每卷 ≤1000 文件
    EXPORT_TTL_HOURS: float = 72.0               # 导出产物保留时长
    EXPORT_SYNC_MAX_FILES: int = 200             # 超过则旧同步 zip 端点拒绝并引导异步
    EXPORT_SYNC_MAX_BYTES: int = 500 * 1024**2
    EXPORT_TABLE_ROWS_PER_FILE: int = 50_000     # 明细/表格类导出每卷行数（Excel 体验线）
    STRUCTURED_MAX_EXPORT_ROWS: int = 5_000_000  # 库表导出硬护栏：超限报错，绝不静默截断
    STRUCTURED_MAX_FILE_SIZE: int = 200 * 1024**2  # /structured/files 上传上限
    HAS_NER_BUILTIN_GUIDANCE_ENABLED: bool = False
    # Issue#103：300/256 → 1800/2048。单文件页反复预览、同文件重识别、同一
    # 页在批量向导里被多次触达时命中率显著提高；TTL 取 30min 覆盖一次人工
    # 复核节奏，容量 2048 覆盖多卷并发。注意 config.py 另有 inflight 去重
    # （_begin_ner_request），它只是"同负载合并计算"，不改变调用次数台账——
    # 验收必须用调用次数**精确相等**取证，防拿去重当提速。
    HAS_NER_CACHE_TTL_SEC: float = 1800.0
    HAS_NER_CACHE_MAX_ITEMS: int = 2048
    # Structured table profiling uses HaS only as an enrichment layer. Keep it
    # short so a cold or busy text model cannot block table review and delivery.
    STRUCTURED_HAS_TIMEOUT: float = 6.0
    # Keep HaS Text OCR requests bounded. Scanned PDFs can produce coarse page
    # aggregates; HaS still decides semantics, but the backend should not send
    # unbounded OCR text into a cold local NER queue.
    HAS_VISION_MAX_TEXT_CHARS: int = 32_000
    HAS_VISION_MAX_BLOCK_CHARS: int = 8_000
    # Issue#104：分组派发的页内独立并发窗口（与 GPU 闸门无关的硬界）。闸门被
    # SERIALIZE_SHARED_GPU_MODELS=False 整体旁路时，组扇出仍被本信号量钳住。
    HAS_VISION_MAX_GROUPS_INFLIGHT: int = 4
    # Conservative default keeps existing recall; raise only to skip low-signal
    # OCR pages before sending them to HaS Text.
    HAS_VISION_MIN_TEXT_CHARS_FOR_NER: int = 1

    # --- Issue#115 扫描件内嵌文本层 → 文档级 NER 链 ---
    # Issue#129 起**默认开启**：本链接管「扫描页 + 可用内嵌文本层」的页，逐页 OCR 归零。
    # 置 False 时行为与 Issue#115 改动前**完全一致**（验收 G4 的硬前提）。
    # 开启代价：任一页**首次**请求须等整卷分块建流完成（60 页约 115s、189 页约 231s；
    # memo 命中后逐页秒级）。无可用文本层的页 / 卷级门不达标 / 建卷异常一律逐页回落旧视觉线。
    TEXT_LAYER_DOCLINE_ENABLED: bool = True
    # Issue#204 缺陷 B：建链被取消（页超时/用户取消等一切取消原因）时落的负缓存
    # TTL。取消是暂态（服务恢复/负载回落即可重试成功），与 `_NEGATIVE_TTL_SEC`
    # 同口径取有限值；TTL 内重试直接短路，不再从零重放 O(整卷) 建链。
    TEXT_LAYER_DOCLINE_CANCEL_NEGATIVE_TTL_SEC: float = 300.0
    # 文档级分块的段长。实测 2000 字档比 6000 字档**又快又全**（6000 字档
    # 6/30 块撞 2048 完成帽、召回只有页线的 40%，2000 字档 73%）。
    TEXT_LAYER_DOCLINE_CHUNK_CHARS: int = 2_000
    # 相邻块重叠：保证跨块边界的实体不被切碎（验收 D9）。
    TEXT_LAYER_DOCLINE_CHUNK_OVERLAP: int = 200
    # 文档级并发（块级）。块级派发走 shared_gpu_inference_slot，不绕开既有闸门。
    TEXT_LAYER_DOCLINE_CONCURRENCY: int = 4
    # 单卷上限：超过则**只处理前 N 页**（不做分段落盘，见 Issue#115 评审 M-3）。
    # 注意：<=0 表示无上限（不推荐，长卷会把整卷词框常驻内存）。
    TEXT_LAYER_DOCLINE_MAX_PAGES: int = 1_000
    # **建流预算闸**（Issue#129 评审 I1）：整卷建流是**在首个请求里同步跑完**的，
    # 若预计耗时超预算，本卷就不走文档级线、逐页回落旧视觉线——否则首发请求会超过
    # 网关 `proxy_read_timeout`（`frontend/nginx.conf.template`，与前端
    # `VISION_TIMEOUT=900s` 对齐）被打成 504，而**这条路径不经过任何回落**。
    # 0 = 不限制（不推荐）。默认 600s 覆盖到约 375 页（按下面的 s/页 估算）。
    TEXT_LAYER_DOCLINE_MAX_BUILD_SEC: float = 600.0
    # 建流速率的保守估算值（秒/页），仅用于上面的预算闸。实测：189 页卷 231s
    # ≈ 1.22 s/页（并发 8）；60 页卷 115–171s。取 1.6 留约 1.3× 余量。
    TEXT_LAYER_DOCLINE_BUILD_SEC_PER_PAGE: float = 1.6
    # **页级**覆盖下限（评审 C-2）：该页自身文本层的字符数低于此值就**不算被覆盖**，
    # 该页回落 OCR+HaS 旧路径。卷级平均（TEXT_LAYER_MIN_CHARS_PER_PAGE）不能代替
    # 页级判据——薄挂层页会被卷平均「救」进来，从而被永久摘出 OCR 链。
    TEXT_LAYER_PAGE_MIN_CHARS: int = 60
    # 块级模型调用失败数上限（评审 I-5）。超过即**整卷回落**旧路径，
    # 不允许「部分块失败」表现为「成功且覆盖 100%」。
    TEXT_LAYER_MAX_BLOCK_ERRORS: int = 0
    # --- 文本层质量判定阈值（Issue#115 C1）---
    # 不对称代价（用户 2026-10-15 拍板）：漏用可用层的代价可接受，
    # **错用不可用层不可接受**，因此阈值偏保守。
    TEXT_LAYER_MIN_CHARS_PER_PAGE: int = 120
    TEXT_LAYER_MAX_SHORT_WORD_RATIO: float = 0.55
    TEXT_LAYER_MAX_GARBAGE_RATIO: float = 0.15
    TEXT_LAYER_MIN_AVG_WORD_LEN: float = 1.6
    # 词框内暗像素中位数的下限。真卷实测 0.1183、随机空白 0.0000；
    # 合成对齐样本 0.1778、下移半行 0.0614 ⇒ 取 0.02 只拦「层与图完全不对齐」。
    TEXT_LAYER_MIN_INK_ALIGNMENT: float = 0.02
    # 单「词」最大字数（C1 粘连层判据）：真实卷 60 页样本实测最长 48 字（999 分位 34），
    # 而把整页文字拼成一个 word 的坏层会到 2000+。上限取 400，离真实分布有 8× 余量。
    TEXT_LAYER_MAX_WORD_CHARS: int = 400
    # 墨迹采样页数（每卷取前 N 页做一次渲染采样）。
    TEXT_LAYER_INK_SAMPLE_PAGES: int = 3
    # **卷级覆盖率下限**（门⑥ 二轮 Important#5）：覆盖率 = 成功块长度**并集** /
    # 文档流总长；低于它整卷放弃文档级链、回落旧路径。
    TEXT_LAYER_MAX_TRUNCATED_RATIO: float = 0.50
    TEXT_LAYER_MIN_COVERAGE: float = 0.90
    # **回映失败率上限**：模型给出的值在文本层里定位不到（或跨页拼接）的比例，
    # 超过它就整卷放弃 —— 否则「模型复读/文本层不同源」会被当成正常结果。
    TEXT_LAYER_MAX_MAP_FAILURE_RATIO: float = 0.30
    # --- 跨页高频重复长词闸（Issue#203）---
    # 事故形态：扫描件内嵌文本层被防泄漏水印的打散碎片词支配（真实正文极薄），
    # 文档级链照常接管 → 整卷十几万字符切成上百块 NER → 建链撞单页页超时整卷作废。
    # 判据 = 字符数 ≥TOKEN_MIN_CHARS 的长词（高熵 token，如水印工号串）出现
    # ≥MIN_REPEATS 次且跨越 ≥MIN_PAGES 个不同页，其覆盖字符占文档流比例超
    # MAX_COVERAGE ⇒ 在 **run_document_ner 之前** 拒绝并回落逐页线。
    # 为什么是「长词」不是跨词 n-gram：真实卷模板样板（讯问笔录第X页…每行共享
    # 前后缀）会让跨词精确重复率高到 0.99，淹没水印信号；而模板词因数字变化
    # 各不相同，长词级重复只属于水印/盖章类高熵 token（r1 评审「夹具须按实测
    # 碎片形态构造」的红测实证）。阈值语义向「宁可错拒」偏置：错拒代价=回落
    # 逐页线（慢、召回不降），漏拒代价=整卷作废。默认值为 AC0 测量冻结前占位。
    TEXT_LAYER_REPEATED_TOKEN_MIN_CHARS: int = 10
    TEXT_LAYER_REPEATED_FRAGMENT_MIN_REPEATS: int = 8
    TEXT_LAYER_REPEATED_FRAGMENT_MIN_PAGES: int = 5
    TEXT_LAYER_MAX_REPEATED_FRAGMENT_COVERAGE: float = 0.15
    # （门⑥ 三轮 Minor#4：原 `TEXT_LAYER_EMPTY_PAGE_FALLBACK` 开关已删除。
    # 原因：置 False 会把「覆盖页 0 框」当成「这页已由文档级链处理」⇒ 整页丢检，
    # 一行配置就能把上一轮修掉的 C-1 重新打开。现在 0 框页**无条件**回落旧路径。）

    # --- Issue#273 P0 页级路由（阈值语义见设计底稿 §2.2/§2.3；复用 TEXT_LAYER_* 族不另立口径）---
    RECOGNITION_ROUTING_MODE: str = "page"          # page|file；file = 今天的行为（回滚开关）
    ROUTING_VERSION: int = 1                        # 判定/仲裁行为版本，进缓存签名与账本
    ROUTING_CHARS_MULTIPLE: float = 1.3             # K1：chars_ocr > chars_tl×K1 ⇒ 改判 OCR
    ROUTING_ENTITIES_MULTIPLE: float = 1.5          # K2：entities_ocr > entities_tl×K2 ⇒ 改判 OCR
    ROUTING_VERIFY_UPGRADE_PASS: int = 3            # 连续对账通过升档（用户拍板 3）
    ROUTING_SAMPLE_PAGES: int = 2                   # 每卷抽样双跑页数；0=关
    ROUTING_MAX_PAGE_REPEAT_RATIO: float = 0.30     # 页内高频重复串率上限（水印串支配页）
    ROUTING_MIN_READING_ORDER_AGREEMENT: float = 0.80  # 阅读顺序相邻对一致率下限
    ROUTING_BOUNDARY_CHARS_BAND: float = 1.5        # chars 贴近下限的灰区带倍数
    ROUTING_MAX_TYPE3_RATIO: float = 0.5            # 灰区：Type3 字体占比上限
    ROUTING_MIN_EMBEDDED_RATIO: float = 0.5         # 灰区：嵌入字体占比下限
    ROUTING_FULLPAGE_IMAGE_COVERAGE: float = 0.9    # 整页图像覆盖 ≥ 此值且有文本层 ⇒ 判 ocr（扫描页 OCR 产物层语义，宁慢不漏）；与执行层 SCAN_PAGE_IMAGE_COVERAGE_RATIO 同值软耦合，改动须同步
    ROUTING_L2_RENDER_DPI: int = 100                # L2 渲染 DPI
    ROUTING_VERIFY_OCR_TIMEOUT_SEC: int = 90        # 证据 OCR 阶段死线（超时⇒verify_incomplete）
    ROUTING_VERIFY_OCR_EVIDENCE_ENABLED: bool = True  # 证据 OCR 逃生口（False⇒verify 降级直信）
    # --- Issue#275 P2：整卷链默认关（B）+ 页级邻居上下文 ---
    RECOGNITION_NEIGHBOR_CONTEXT_CHARS: int = 200   # 页级 NER 邻居上下文字符数（前页尾+后页首）；0=关闭。只辅助召回不参与判定
    RECOGNITION_ACCELERATOR_ENABLED: str = "off"    # off|auto|on；整卷链压力阀（Issue#275 A），本期无消费者、仅留缝（accelerator.stub 恒 False）

    @field_validator("ROUTING_FULLPAGE_IMAGE_COVERAGE")
    @classmethod
    def _validate_routing_fullpage_image_coverage(cls, v: float) -> float:
        return max(0.0, min(1.0, v))

    # 兼容旧环境变量 HAS_BASE_URL
    HAS_BASE_URL: str | None = None

    # 认证配置（JWT_SECRET_KEY 若未通过环境变量指定，则自动持久化到 data 目录）
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440  # 24 hours
    AUTH_ENABLED: bool = os.environ.get("AUTH_ENABLED", "true").lower() == "true"

    # 企业目录（LDAP/AD）登录。默认关闭：登录行为与纯本地账号完全一致。
    # 开启后 /auth/login 先走目录认证（本地 super_admin 保留 break-glass 本地
    # 通道）；两种模式与组→角色映射见 app/core/ldap_auth.py。
    LDAP_ENABLED: bool = False
    LDAP_SERVER_URL: str = ""  # 生产要求 ldaps://（见 LDAP_TLS_REQUIRED）
    LDAP_BIND_DN_TEMPLATE: str = ""  # 直接绑定模式，如 "uid={username},ou=people,dc=corp,dc=com"
    LDAP_SEARCH_BASE: str = ""  # 设置后启用 搜索+绑定 模式（优先于直接绑定）
    LDAP_SERVICE_BIND_DN: str = ""
    LDAP_SERVICE_BIND_PASSWORD: str = ""
    LDAP_USER_FILTER: str = "(sAMAccountName={username})"
    LDAP_GROUP_ROLE_MAP: str = ""  # JSON 对象文本：{"组DN": "角色"}，声明顺序优先
    LDAP_DEFAULT_ROLE: str = "user"
    LDAP_TIMEOUT_SECONDS: float = 5.0
    LDAP_TLS_REQUIRED: bool = True
    LDAP_CA_CERT_FILE: str = ""
    LDAP_ROLE_SYNC: bool = True  # 每次登录按目录组重算并落库角色

    @field_validator("LDAP_TIMEOUT_SECONDS")
    @classmethod
    def _validate_ldap_timeout_seconds(cls, v: float) -> float:
        return max(1.0, min(30.0, v))

    # 不 import app.core.auth（避免循环依赖），直接对照角色字面量集合。
    @field_validator("LDAP_DEFAULT_ROLE")
    @classmethod
    def _validate_ldap_default_role(cls, v: str) -> str:
        value = str(v or "user").strip().lower()
        if value not in {"super_admin", "user", "reviewer", "operator", "viewer"}:
            raise ValueError("LDAP_DEFAULT_ROLE must be one of: super_admin, reviewer, user, operator, viewer.")
        return value

    # 数据保留策略（天）。0 = 关闭（默认，行为不变）；>0 时后台每 6 小时清理
    # 超龄上传文件及其成品（走 delete_file 全量清除 + 审计留痕）。
    DATA_RETENTION_DAYS: int = 0

    # 例行备份（R1-1）。默认值 = 既有行为（每小时、保留 24 份、DATA_DIR/backups）。
    # 文件树（uploads/outputs）刻意不进应用进程备份——见 scripts/backup_files.sh
    # 与 docs/backup-restore.md：库备份 ≠ 文件备份。
    BACKUP_INTERVAL_SEC: int = 3600
    BACKUP_RETENTION_COUNT: int = 24
    BACKUP_DIR: str = ""  # 空 = DATA_DIR/backups
    BACKUP_INCLUDE_FILES: bool = False  # True 时 health 检查文件备份 marker 是否新鲜

    # 内网落地目录导入（第五段方案一）：运维把文件 scp/rsync 到
    # <IMPORT_INBOX_DIR>/<用户名>/，界面一键登记进批量任务（本地 move 零 HTTP）。
    # 空 = DATA_DIR/import_inbox。
    IMPORT_INBOX_DIR: str = ""
    # SFTP 拉取源主机允许清单（逗号分隔；空 = 不限制，交付文档建议配置）
    SFTP_HOST_ALLOWLIST: str = ""

    # 回收站保留天数（R1-4）：软删文件超期后由 retention 循环真删。
    TRASH_RETENTION_DAYS: int = 7

    @field_validator("TRASH_RETENTION_DAYS")
    @classmethod
    def _validate_trash_retention_days(cls, v: int) -> int:
        return max(1, min(365, v))

    # ---- Issue#279 页级结构化事件日志（JSONL）----
    # 目录空=跟随 DATA_DIR/logs；TTL 天=孤儿日志清扫阈值（0=关，仅随任务删除）。
    PAGE_EVENT_LOG_ENABLED: bool = True
    PAGE_EVENT_LOG_DIR: str = ""
    PAGE_EVENT_LOG_TTL_DAYS: int = 14

    @field_validator("PAGE_EVENT_LOG_TTL_DAYS")
    @classmethod
    def _validate_page_event_log_ttl_days(cls, v: int) -> int:
        return max(0, min(365, v))

    # 全局限流（R1-3）。按用户主体计数；上传默认 240/min（4 并发万级批量
    # ≈4 文件/秒，留足余量），导出 20/min。0 不可取——validator 夹下限。
    UPLOAD_RATE_PER_MIN: int = 240
    EXPORT_RATE_PER_MIN: int = 20
    # 解密是敏感端点且单文件可重复尝试密码，按导出同一保守档位限流（Issue #32 P2-5）。
    DECRYPT_RATE_PER_MIN: int = 20

    @field_validator("UPLOAD_RATE_PER_MIN")
    @classmethod
    def _validate_upload_rate(cls, v: int) -> int:
        return max(10, min(100000, v))

    @field_validator("EXPORT_RATE_PER_MIN")
    @classmethod
    def _validate_export_rate(cls, v: int) -> int:
        return max(2, min(10000, v))

    @field_validator("DECRYPT_RATE_PER_MIN")
    @classmethod
    def _validate_decrypt_rate(cls, v: int) -> int:
        return max(2, min(10000, v))

    @field_validator("BACKUP_INTERVAL_SEC")
    @classmethod
    def _validate_backup_interval_sec(cls, v: int) -> int:
        return max(300, min(86400, v))

    @field_validator("BACKUP_RETENTION_COUNT")
    @classmethod
    def _validate_backup_retention_count(cls, v: int) -> int:
        return max(1, min(168, v))

    # 批量任务并发配置
    JOB_CONCURRENCY: int = 3  # Number of concurrent job items to process

    # 离线 License（Ed25519 签名校验，见 app/core/license.py）。默认关闭 =
    # 现有部署行为完全不变；开启后 License 缺失/过期/无效时，变更类 /api 请求
    # 由 LicenseEnforcementMiddleware 拒绝（403），席位数在创建用户时受限。
    LICENSE_ENFORCEMENT_ENABLED: bool = False
    LICENSE_FILE_PATH: str = ""  # 空 = DATA_DIR/license.json（license.py 内解析）
    LICENSE_RECHECK_INTERVAL_HOURS: float = 24.0
    LICENSE_EXPIRY_WARN_DAYS: int = 30
    LICENSE_GRACE_DAYS: int = 14

    @field_validator("LICENSE_RECHECK_INTERVAL_HOURS")
    @classmethod
    def _validate_license_recheck_interval_hours(cls, v: float) -> float:
        return max(1.0, min(168.0, v))

    @field_validator("LICENSE_EXPIRY_WARN_DAYS")
    @classmethod
    def _validate_license_expiry_warn_days(cls, v: int) -> int:
        return max(1, min(120, v))

    @field_validator("LICENSE_GRACE_DAYS")
    @classmethod
    def _validate_license_grace_days(cls, v: int) -> int:
        return max(0, min(90, v))

    @field_validator("DATA_RETENTION_DAYS")
    @classmethod
    def _validate_data_retention_days(cls, v: int) -> int:
        return max(0, min(3650, v))

    @field_validator("JOB_CONCURRENCY")
    @classmethod
    def _validate_job_concurrency(cls, v: int) -> int:
        return max(1, min(16, v))

    @field_validator("BATCH_RECOGNITION_PAGE_CONCURRENCY")
    @classmethod
    def _validate_batch_page_concurrency(cls, v: int) -> int:
        return max(1, min(8, v))

    @field_validator("BATCH_VISUAL_MERGE_PAGE_CONCURRENCY")
    @classmethod
    def _validate_batch_visual_merge_page_concurrency(cls, v: int) -> int:
        return max(1, min(4, v))

    @field_validator("GPU_SATURATION_RATIO")
    @classmethod
    def _validate_gpu_saturation_ratio(cls, v: float) -> float:
        return max(0.5, min(0.99, v))

    @field_validator("OCR_MAX_NEW_TOKENS")
    @classmethod
    def _validate_ocr_max_new_tokens(cls, v: int) -> int:
        return max(128, min(8192, v))

    @field_validator("OCR_MAX_IMAGE_SIDE")
    @classmethod
    def _validate_ocr_max_image_side(cls, v: int) -> int:
        return max(640, min(4096, v))

    @field_validator("PDF_TEXT_LAYER_MIN_CHARS")
    @classmethod
    def _validate_pdf_text_layer_min_chars(cls, v: int) -> int:
        return max(0, min(10_000, v))

    @field_validator("TEXT_LAYER_DOCLINE_CHUNK_CHARS")
    @classmethod
    def _validate_text_layer_chunk_chars(cls, v: int) -> int:
        return max(200, min(20_000, v))

    @field_validator("TEXT_LAYER_DOCLINE_CHUNK_OVERLAP")
    @classmethod
    def _validate_text_layer_chunk_overlap(cls, v: int) -> int:
        return max(0, min(4_000, v))

    @field_validator("TEXT_LAYER_DOCLINE_CONCURRENCY")
    @classmethod
    def _validate_text_layer_docline_concurrency(cls, v: int) -> int:
        return max(1, min(32, v))

    @field_validator("TEXT_LAYER_PAGE_MIN_CHARS")
    @classmethod
    def _validate_text_layer_page_min_chars(cls, v: int) -> int:
        return max(0, min(10_000, v))

    @field_validator("TEXT_LAYER_MAX_BLOCK_ERRORS")
    @classmethod
    def _validate_text_layer_max_block_errors(cls, v: int) -> int:
        return max(0, min(1_000, v))

    @field_validator("TEXT_LAYER_MIN_COVERAGE")
    @classmethod
    def _validate_text_layer_min_coverage(cls, v: float) -> float:
        return max(0.0, min(1.0, v))

    @field_validator("TEXT_LAYER_MAX_MAP_FAILURE_RATIO")
    @classmethod
    def _validate_text_layer_max_map_failure_ratio(cls, v: float) -> float:
        return max(0.0, min(1.0, v))

    @field_validator("TEXT_LAYER_MAX_REPEATED_FRAGMENT_COVERAGE")
    @classmethod
    def _validate_text_layer_max_repeated_fragment_coverage(cls, v: float) -> float:
        # 0 = 关闸（不推荐：#203 事故形态回到无防护）；上限 1.0 等于永不该越。
        return max(0.0, min(1.0, v))

    @field_validator("RECOGNITION_ROUTING_MODE")
    @classmethod
    def _validate_routing_mode(cls, v: str) -> str:
        if v not in ("page", "file"):
            raise ValueError("RECOGNITION_ROUTING_MODE must be 'page' or 'file'")
        return v

    @field_validator("RECOGNITION_NEIGHBOR_CONTEXT_CHARS")
    @classmethod
    def _validate_neighbor_context_chars(cls, v: int) -> int:
        # 上限 2000 防把邻居配成半页文本挤爆组预算（与 _NER_CONTEXT_RESERVE_TOKENS
        # 的量级错配防护）；0 = 关闭（等价 #273 现状、签名键消失）。
        if not 0 <= v <= 2000:
            raise ValueError("RECOGNITION_NEIGHBOR_CONTEXT_CHARS must be in [0, 2000]")
        return v

    @field_validator("RECOGNITION_ACCELERATOR_ENABLED")
    @classmethod
    def _validate_accelerator_enabled(cls, v: str) -> str:
        if v not in ("off", "auto", "on"):
            raise ValueError("RECOGNITION_ACCELERATOR_ENABLED must be 'off'|'auto'|'on'")
        return v

    @field_validator("TEXT_LAYER_REPEATED_TOKEN_MIN_CHARS")
    @classmethod
    def _validate_text_layer_repeated_token_min_chars(cls, v: int) -> int:
        # <8 会把「恰好同名的正常短语/短编号」也算进来；>64 对水印长 token 太钝。
        return max(8, min(128, v))

    @field_validator("TEXT_LAYER_REPEATED_FRAGMENT_MIN_REPEATS")
    @classmethod
    def _validate_text_layer_repeated_fragment_min_repeats(cls, v: int) -> int:
        return max(2, min(10_000, v))

    @field_validator("TEXT_LAYER_REPEATED_FRAGMENT_MIN_PAGES")
    @classmethod
    def _validate_text_layer_repeated_fragment_min_pages(cls, v: int) -> int:
        return max(2, min(10_000, v))

    @field_validator("TEXT_LAYER_MAX_WORD_CHARS")
    @classmethod
    def _validate_text_layer_max_word_chars(cls, v: int) -> int:
        return max(40, min(100000, v))

    @field_validator("TEXT_LAYER_DOCLINE_MAX_BUILD_SEC")
    @classmethod
    def _validate_text_layer_docline_max_build_sec(cls, v: float) -> float:
        # 0 = 不限制；上限 3600s 与其它长任务（MINERU_TASK_TIMEOUT 等）同量级。
        return max(0.0, min(3600.0, v))

    @field_validator("TEXT_LAYER_DOCLINE_BUILD_SEC_PER_PAGE")
    @classmethod
    def _validate_text_layer_docline_build_sec_per_page(cls, v: float) -> float:
        # 只影响预算闸的估算，钳到 (0, 60] 防止除零/荒谬值。
        return max(0.01, min(60.0, v))

    @field_validator("OCR_TEXT_BLOCK_CACHE_TTL_SEC")
    @classmethod
    def _validate_ocr_text_block_cache_ttl_sec(cls, v: float) -> float:
        return max(0.0, min(3600.0, v))

    @field_validator("OCR_TEXT_BLOCK_CACHE_MAX_ITEMS")
    @classmethod
    def _validate_ocr_text_block_cache_max_items(cls, v: int) -> int:
        return max(0, min(4096, v))

    @field_validator("HAS_NER_CACHE_TTL_SEC")
    @classmethod
    def _validate_has_ner_cache_ttl_sec(cls, v: float) -> float:
        return max(0.0, min(3600.0, v))

    @field_validator("HAS_NER_MAX_TOKENS")
    @classmethod
    def _validate_has_ner_max_tokens(cls, v: int) -> int:
        return max(128, min(32768, v))

    @field_validator("HAS_NER_CONTEXT_TOKENS")
    @classmethod
    def _validate_has_ner_context_tokens(cls, v: int) -> int:
        return max(512, min(262_144, v))

    @field_validator("HAS_NER_CONTEXT_FALLBACK_TOKENS")
    @classmethod
    def _validate_has_ner_context_fallback_tokens(cls, v: int) -> int:
        # 上限 8192：回落值比现网最大链还大就失去「安全小值」意义。
        return max(512, min(8192, v))

    @field_validator("HAS_VISION_MAX_GROUPS_INFLIGHT")
    @classmethod
    def _validate_has_vision_max_groups_inflight(cls, v: int) -> int:
        return max(1, min(16, v))

    @field_validator("HAS_NER_SUPPLEMENT_CONCURRENCY")
    @classmethod
    def _validate_has_ner_supplement_concurrency(cls, v: int) -> int:
        return max(1, min(16, v))

    @field_validator("HAS_NER_MAX_TYPES_PER_REQUEST")
    @classmethod
    def _validate_has_ner_max_types_per_request(cls, v: int) -> int:
        return max(1, min(96, v))

    @field_validator("HAS_NER_SINGLE_PASS_MAX_TYPES")
    @classmethod
    def _validate_has_ner_single_pass_max_types(cls, v: int) -> int:
        return max(1, min(128, v))

    @field_validator("HAS_NER_SINGLE_PASS_MAX_TEXT_CHARS")
    @classmethod
    def _validate_has_ner_single_pass_max_text_chars(cls, v: int) -> int:
        return max(128, min(16384, v))

    @field_validator("HAS_NER_MAX_PARALLEL_REQUESTS")
    @classmethod
    def _validate_has_ner_max_parallel_requests(cls, v: int) -> int:
        return max(1, min(8, v))

    @field_validator("HAS_NER_GLOBAL_MAX_INFLIGHT")
    @classmethod
    def _validate_has_ner_global_max_inflight(cls, v: int) -> int:
        return max(1, min(12, v))

    @field_validator("HAS_NER_VERIFY_PARALLEL_CAP")
    @classmethod
    def _validate_has_ner_verify_parallel_cap(cls, v: int) -> int:
        return max(1, min(12, v))

    @field_validator("HAS_NER_VERIFY_BATCH_SIZE")
    @classmethod
    def _validate_has_ner_verify_batch_size(cls, v: int) -> int:
        return max(0, min(32, v))

    @field_validator("HAS_NER_VERIFY_MAX_JOBS_PER_PAGE")
    @classmethod
    def _validate_has_ner_verify_max_jobs_per_page(cls, v: int) -> int:
        return max(0, min(4096, v))

    @field_validator("HAS_NER_SELF_CONSIST_SAMPLES")
    @classmethod
    def _validate_has_ner_self_consist_samples(cls, v: int) -> int:
        return max(1, min(8, v))

    @field_validator("HAS_NER_SELF_CONSIST_TEMPERATURE")
    @classmethod
    def _validate_has_ner_self_consist_temperature(cls, v: float) -> float:
        return max(0.0, min(2.0, v))

    @field_validator("HAS_NER_TRUNCATION_RETRY_TEMPERATURE")
    @classmethod
    def _validate_has_ner_truncation_retry_temperature(cls, v: float) -> float:
        return max(0.0, min(2.0, v))

    @field_validator("HAS_NER_CUSTOM_MAX_TYPES_PER_REQUEST")
    @classmethod
    def _validate_has_ner_custom_max_types_per_request(cls, v: int) -> int:
        return max(1, min(16, v))

    @field_validator("HAS_NER_TYPE_BATCH_TARGET_TOKENS")
    @classmethod
    def _validate_has_ner_type_batch_target_tokens(cls, v: int) -> int:
        return max(128, min(8192, v))

    @field_validator("HAS_NER_CACHE_MAX_ITEMS")
    @classmethod
    def _validate_has_ner_cache_max_items(cls, v: int) -> int:
        return max(0, min(4096, v))

    @field_validator("HAS_VISION_MAX_TEXT_CHARS")
    @classmethod
    def _validate_has_vision_max_text_chars(cls, v: int) -> int:
        return max(1_000, min(1_000_000, v))

    @field_validator("HAS_VISION_MAX_BLOCK_CHARS")
    @classmethod
    def _validate_has_vision_max_block_chars(cls, v: int) -> int:
        return max(0, min(100_000, v))

    @field_validator("HAS_VISION_MIN_TEXT_CHARS_FOR_NER")
    @classmethod
    def _validate_has_vision_min_text_chars_for_ner(cls, v: int) -> int:
        return max(1, min(10_000, v))

    # 后台工作循环 / 清理
    ORPHAN_CLEANUP_AGE_SEC: int = 3600

    REDACTION_PDF_JPEG_QUALITY: int = 88

    # 扫描件判定阈值（原 FileParser 类常量，提升为 settings 以便 env 覆盖调优）。
    # 整页图片覆盖率达到该值时，视为扫描页（扫描件常内嵌一层低质量 OCR 文本叠在整页图片上）。
    # 注意取舍：带整页背景图的文本型 PDF（导出的演示文稿、信纸模板）会被误判走图像 OCR——
    # 但图像 OCR 对这类文件仍能正确识别，代价只是变慢；反向漏判（扫描件走文本层）才是漏脱敏。
    SCAN_PAGE_IMAGE_COVERAGE_RATIO: float = 0.9
    # 扫描页（或碎片化文本层页）占比达到该值时，整份 PDF 按扫描件处理
    SCAN_PAGE_MAJORITY_RATIO: float = 0.5
    # 文本层碎片化（断行严重）判定：平均行长过短且超短行占比过高
    SCAN_FRAGMENT_MIN_AVG_LINE_LEN: int = 12
    SCAN_FRAGMENT_SHORT_LINE_RATIO: float = 0.3

    @field_validator("SCAN_PAGE_IMAGE_COVERAGE_RATIO")
    @classmethod
    def _validate_scan_page_image_coverage_ratio(cls, v: float) -> float:
        return max(0.0, min(1.0, v))

    @field_validator("SCAN_PAGE_MAJORITY_RATIO", "SCAN_FRAGMENT_SHORT_LINE_RATIO")
    @classmethod
    def _validate_scan_ratio(cls, v: float) -> float:
        return max(0.0, min(1.0, v))

    @field_validator("SCAN_FRAGMENT_MIN_AVG_LINE_LEN")
    @classmethod
    def _validate_scan_fragment_min_avg_line_len(cls, v: int) -> int:
        return max(1, min(10_000, v))

    PDF_PAGE_IMAGE_CACHE_PAGES: int = 32
    PDF_PAGE_TEXT_BLOCK_CACHE_PAGES: int = 64

    # Issue#236：独立矢量覆盖水印流的检测与摘除（识别前预处理，仅内部副本）。
    # 出厂默认**开**（2026-11-04 用户拍板）：只把**渲染取图**换成净化副本，
    # 文本层建链/闸/预览/交付光栅化仍吃原件；任何异常 fail-open 回原件。
    # 关掉即回到「零预处理」的旧行为（见 docs/issue-236-watermark-overlay-strip.md §7）。
    WATERMARK_OVERLAY_STRIP_ENABLED: bool = True
    # 每卷抽样页数/最少命中页（探针是卷级决策：抽样未达命中数则整卷弃权）。
    WATERMARK_OVERLAY_PROBE_PAGES: int = 5
    WATERMARK_OVERLAY_MIN_HIT_PAGES: int = 3
    # 指纹闸：同一水印的页间一致性（实测族 A 卷 size 极差比 1.02、alpha 恒定）。
    WATERMARK_OVERLAY_MIN_REPEATS: int = 3
    WATERMARK_OVERLAY_MAX_SIZE_SPREAD: float = 1.5
    WATERMARK_OVERLAY_MAX_ALPHA_SPREAD: float = 2.0
    # 旋转/半透明判定阈值（dir.y 绝对值下限、alpha 上限）；本族实测 0.707 / 51。
    WATERMARK_OVERLAY_TILT_MIN: float = 0.2
    WATERMARK_OVERLAY_ALPHA_MAX: int = 220
    # 体积闸与副本 TTL（副本只供渲染，过期即删；不参与交付/归档）。
    WATERMARK_OVERLAY_MAX_FILE_MB: int = 400
    WATERMARK_OVERLAY_COPY_TTL_HOURS: int = 24
    # 交付物是否保留水印。
    # 2026-11-04 用户裁定（第二次）：交付件**同样去水印** —— 原件不动（取证/法规），
    # 但交付 PDF 的整页图从净化副本光栅化，水印不进交付物；置 True 可退回「交付保留水印」。
    WATERMARK_OVERLAY_DELIVERY_KEEP_WATERMARK: bool = True

    @field_validator("REDACTION_PDF_JPEG_QUALITY")
    @classmethod
    def _validate_redaction_pdf_jpeg_quality(cls, v: int) -> int:
        return max(60, min(95, v))

    @field_validator("PDF_PAGE_IMAGE_CACHE_PAGES")
    @classmethod
    def _validate_pdf_page_image_cache_pages(cls, v: int) -> int:
        return max(0, min(256, v))

    @field_validator("PDF_PAGE_TEXT_BLOCK_CACHE_PAGES")
    @classmethod
    def _validate_pdf_page_text_block_cache_pages(cls, v: int) -> int:
        return max(0, min(512, v))

    @field_validator("WATERMARK_OVERLAY_PROBE_PAGES")
    @classmethod
    def _validate_wm_overlay_probe_pages(cls, v: int) -> int:
        return max(1, min(64, v))

    @field_validator("WATERMARK_OVERLAY_MIN_HIT_PAGES", "WATERMARK_OVERLAY_MIN_REPEATS")
    @classmethod
    def _validate_wm_overlay_positive_ints(cls, v: int) -> int:
        return max(1, min(10_000, v))

    @field_validator("WATERMARK_OVERLAY_TILT_MIN")
    @classmethod
    def _validate_wm_overlay_tilt_min(cls, v: float) -> float:
        return max(0.0, min(1.0, v))

    @field_validator("WATERMARK_OVERLAY_ALPHA_MAX")
    @classmethod
    def _validate_wm_overlay_alpha_max(cls, v: int) -> int:
        return max(1, min(255, v))

    @field_validator("WATERMARK_OVERLAY_MAX_FILE_MB")
    @classmethod
    def _validate_wm_overlay_non_negative_ints(cls, v: int) -> int:
        return max(0, min(1_000_000, v))

    @field_validator("WATERMARK_OVERLAY_COPY_TTL_HOURS")
    @classmethod
    def _validate_wm_overlay_copy_ttl(cls, v: int) -> int:
        # 下限 1：0 会让 sweep/memo 双双「永不过期」，AC9 的 TTL 实清被静默废掉（门⑥ I3）。
        return max(1, min(1_000_000, v))

    @field_validator("VISUAL_SEAL_SOURCE", mode="before")
    @classmethod
    def _validate_visual_seal_source(cls, v: object) -> str:
        normalized = str(v or "").strip().lower()
        if normalized not in {"mineru", "la"}:
            raise ValueError("VISUAL_SEAL_SOURCE must be 'mineru' or 'la'")
        return normalized

    @field_validator("VISUAL_SEAL_MINERU_TIMEOUT", mode="before")
    @classmethod
    def _validate_visual_seal_mineru_timeout(cls, v: object) -> float:
        try:
            number = float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("VISUAL_SEAL_MINERU_TIMEOUT must be a number") from exc
        return max(1.0, min(600.0, number))

    # 病毒扫描：True 时对上传文件跑 ClamAV（daemon 不在线则优雅降级放行）；False 显式跳过。
    VIRUS_SCAN_ENABLED: bool = True

    # 可信代理 IP / CIDR（只有 request.client.host 匹配时才信任 X-Forwarded-For）。
    # 默认只信 loopback 与 172.16.0.0/12（docker compose 网桥网段，保证容器内
    # nginx 反代链路可用）；不再默认信任 10.0.0.0/8 与 192.168.0.0/16，防止同
    # 内网直连客户端伪造 X-Forwarded-For 绕过按 IP 的登录限速。反向代理部署在
    # 10.x / 192.168.x 网段时需通过环境变量显式配置 TRUSTED_PROXIES。
    TRUSTED_PROXIES: list[str] = [
        "127.0.0.1",
        "::1",
        "172.16.0.0/12",
    ]

    # 结构化数据库连接主机白名单（SSRF 防护）。None = 不限制（默认，保持
    # 本地工具连接用户自有数据库的正当功能）；设置后，非 sqlite 连接的 host
    # 必须命中列表中的精确主机名或 IP / CIDR 网段，否则拒绝建立连接。
    STRUCTURED_DB_HOST_ALLOWLIST: list[str] | None = None

    # 文本 NER 后端（llama-server）地址主机白名单（SSRF 纵深防御）。该配置端点
    # 现已限 super_admin，此为二道防线：None = 不限制（默认，保持本地/内网自建
    # NER 服务的正当功能）；设置后，llamacpp_base_url 的 host 必须命中列表中的
    # 精确主机名或 IP / CIDR 网段，否则拒绝保存/测试。
    NER_BACKEND_HOST_ALLOWLIST: list[str] | None = None

    # 结构化日志（默认生产 JSON，DEBUG 文本）
    LOG_JSON: bool = True

    @field_validator("DEBUG", mode="before")
    @classmethod
    def _coerce_debug_bool(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"release", "prod", "production"}:
                return False
            if normalized in {"debug", "dev", "development"}:
                return True
        return value

    @model_validator(mode="after")
    def _derive_paths_and_secrets(self) -> "Settings":
        """Derive repo-local paths after environment overrides are parsed."""
        self.DATA_DIR = _resolve_local_path(self.DATA_DIR)
        self.UPLOAD_DIR = _resolve_local_path(self.UPLOAD_DIR)
        self.OUTPUT_DIR = _resolve_local_path(self.OUTPUT_DIR)
        self.DOCS_ROOT = _resolve_local_path(self.DOCS_ROOT)
        self.HAS_MODEL_PATH = _resolve_local_path(self.HAS_MODEL_PATH)

        d = self.DATA_DIR
        if not self.FILE_STORE_PATH:
            self.FILE_STORE_PATH = os.path.join(d, "file_store.json")
        else:
            self.FILE_STORE_PATH = _resolve_local_path(self.FILE_STORE_PATH)
        if not self.JOB_DB_PATH:
            self.JOB_DB_PATH = os.path.join(d, "jobs.sqlite3")
        else:
            self.JOB_DB_PATH = _resolve_local_path(self.JOB_DB_PATH)
        if not self.AGENT_MD_TASK_DB_PATH:
            self.AGENT_MD_TASK_DB_PATH = os.path.join(d, "agent_md_tasks.sqlite3")
        else:
            self.AGENT_MD_TASK_DB_PATH = _resolve_local_path(self.AGENT_MD_TASK_DB_PATH)
        if not self.PIPELINE_STORE_PATH:
            self.PIPELINE_STORE_PATH = os.path.join(d, "pipelines.json")
        else:
            self.PIPELINE_STORE_PATH = _resolve_local_path(self.PIPELINE_STORE_PATH)
        if not self.PRESET_STORE_PATH:
            self.PRESET_STORE_PATH = os.path.join(d, "presets.json")
        else:
            self.PRESET_STORE_PATH = _resolve_local_path(self.PRESET_STORE_PATH)
        if not self.ENTITY_TYPES_STORE_PATH:
            self.ENTITY_TYPES_STORE_PATH = os.path.join(d, "entity_types.json")
        else:
            self.ENTITY_TYPES_STORE_PATH = _resolve_local_path(self.ENTITY_TYPES_STORE_PATH)
        if not self.WORD_POOL_STORE_PATH:
            self.WORD_POOL_STORE_PATH = os.path.join(d, "word_pools.json")
        else:
            self.WORD_POOL_STORE_PATH = _resolve_local_path(self.WORD_POOL_STORE_PATH)
        if not self.MODEL_CONFIG_PATH:
            self.MODEL_CONFIG_PATH = os.path.join(d, "model_config.json")
        else:
            self.MODEL_CONFIG_PATH = _resolve_local_path(self.MODEL_CONFIG_PATH)
        # JWT 密钥：优先环境变量，否则从 data 目录加载或首次生成并持久化
        if not self.JWT_SECRET_KEY:
            env_key = os.environ.get("JWT_SECRET_KEY", "") or os.environ.get("LEGAL_REDACTION_JWT_SECRET", "")
            if env_key:
                self.JWT_SECRET_KEY = env_key
            else:
                self.JWT_SECRET_KEY = _load_or_create_jwt_secret(d)
        return self

    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """Return cached settings."""
    return Settings()


settings = get_settings()


def get_has_chat_base_url() -> str:
    """Return the OpenAI-compatible base URL used by HaS Text."""
    s = get_settings()
    if s.HAS_TEXT_RUNTIME.strip().lower() == "vllm":
        return _resolve_wsl_localhost_url(s.HAS_TEXT_VLLM_BASE_URL)
    if s.HAS_BASE_URL:
        return _resolve_wsl_localhost_url(s.HAS_BASE_URL)
    if s.HAS_LLAMACPP_BASE_URL:
        return _resolve_wsl_localhost_url(s.HAS_LLAMACPP_BASE_URL)
    from app.core.ner_runtime import load_ner_runtime
    rt = load_ner_runtime()
    if rt is not None:
        return _resolve_wsl_localhost_url(rt.llamacpp_base_url)
    return _resolve_wsl_localhost_url("http://127.0.0.1:8080/v1")


def get_has_health_check_url() -> str:
    """Return the HaS Text health check URL."""
    return f"{get_has_chat_base_url()}/models"


def get_has_display_name() -> str:
    """Return the display name used by /health/services."""
    import os
    custom = (os.environ.get("HAS_NER_DISPLAY_NAME") or "").strip()
    if custom:
        return custom
    s = get_settings()
    if s.HAS_TEXT_MODEL_NAME:
        return s.HAS_TEXT_MODEL_NAME
    return "HaS-Text-0209-Q4"
