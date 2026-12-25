"""Validated configuration; only loaded explicitly by the composition root."""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="forbid", hide_input_in_errors=True
    )

    app_env: Literal["dev", "test", "staging", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    db_url: SecretStr = SecretStr("sqlite:///./var/inspection.db")
    redis_url: SecretStr = SecretStr("redis://127.0.0.1:6379/0")
    ocr_provider: Literal["mock", "paddle", "tencent", "vision"] = "mock"
    ocr_confidence_threshold: float = Field(default=0.85, ge=0, le=1)
    enable_cloud_ocr: bool = False
    # B4 (step-06)：Apple Vision 受控 runner 真实 OCR 链路的可选装配点。
    # 默认空字符串 -> 不启用真实链路，fallback 到 SyntheticOcrProvider（并存）。
    # 仅当 ocr_provider == "vision" 且 binary 存在且 sha256 匹配时才构建真实链路。
    vision_probe_binary: str = ""
    vision_probe_binary_sha256: str = ""
    wps_mode: Literal["mock", "live"] = "mock"
    wps_role_mapping_path: Path | None = None
    wps_app_id: str = ""
    wps_app_secret: SecretStr = SecretStr("")
    wps_redirect_uri: str = ""
    wps_sheet_backend: Literal["et", "ksheet"] = "et"
    wps_qps_limit: float = Field(default=5, gt=0, le=100)
    wps_default_file_id: str = ""
    # -- C1b：HTTP 超时与 base_url（仅配置，无自动装配） -------------------------
    wps_api_base_url: str = ""
    wps_timeout_connect: float = 5.0
    wps_timeout_read: float = 30.0
    wps_timeout_write: float = 30.0
    wps_timeout_pool: float = 5.0

    @field_validator(
        "wps_timeout_connect",
        "wps_timeout_read",
        "wps_timeout_write",
        "wps_timeout_pool",
        mode="before",
    )
    @classmethod
    def _validate_wps_timeout(cls, v: object) -> float:
        # before coercion：禁 bool
        if isinstance(v, bool):
            raise ValueError("timeout 禁 bool")
        # 允许数字文本 / int / float
        if isinstance(v, str):
            s = v.strip().lower()
            if s in ("none", "true", "false", "nan", "inf", "+inf", "-inf"):
                raise ValueError(f"timeout 非法文本: {v}")
            try:
                v = float(s)
            except ValueError as err:
                raise ValueError(f"timeout 非数: {v}") from err
        if v is None:
            raise ValueError("timeout 禁 None")
        if not isinstance(v, (int, float)):
            raise ValueError(f"timeout 类型非法: {type(v)}")
        fv = float(v)
        import math

        if not math.isfinite(fv) or fv <= 0:
            raise ValueError(f"timeout 须有限正值: {v}")
        return fv

    # -- M5-a 阶段 3：token 续期余量与退避重试策略 ------------------------------
    #
    # 四个键**全部带默认值**，且**全部可注入**（§5.5 / §13 D2）。
    # 这里定义的是"默认值策略"，不是"唯一取值"：
    # 组合根可用环境变量覆盖，测试直接构造策略对象注入。
    #
    # 「最多 3 次（含首次）」是**本系统的选择**，**不冒充平台要求**。
    #
    # **不新增任何数据库相关键**（§11.3 #24 硬约束 + G5 守卫意图）。
    wps_token_refresh_margin_seconds: int = Field(default=600, ge=1)
    wps_retry_max_attempts: int = Field(default=3, ge=1, le=10)
    wps_retry_backoff_base_seconds: float = Field(default=0.5, gt=0)
    wps_retry_backoff_max_seconds: float = Field(default=8.0, gt=0)
    model_confidence_auto_accept: float = Field(default=0.90, ge=0, le=1)
    model_confidence_review: float = Field(default=0.60, ge=0, le=1)
    model_ambiguity_margin: float = Field(default=0.05, ge=0, le=1)
    enable_cloud_llm: bool = False
    llm_base_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_path: Path = Path("var/storage")
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_access_key_id: SecretStr = SecretStr("")
    s3_secret_access_key: SecretStr = SecretStr("")
    # M3-a2 ingestion switches. Both attempt limits are inclusive of the first try
    # (first run sets attempt_count=1) and must be positive integers.
    ingestion_max_batch_attempts: int = Field(default=2, ge=1)
    ingestion_max_stage_attempts: int = Field(default=2, ge=1)
    # Synthetic page-bundle input contract: image extensions only (never PDF), a
    # single-file byte ceiling and a page-count ceiling.
    ingestion_allowed_extensions: tuple[str, ...] = ("png", "jpg", "jpeg", "tif")
    ingestion_max_file_bytes: int = Field(default=50_000_000, ge=1)
    # Structural ceiling on how many pages one upload may contain. It is an *absolute*
    # bound on the page structure and says nothing about how big those pages may be.
    ingestion_max_pages: int = Field(default=200, ge=1)

    # -- M3-b1 local synthetic PDF pagination ----------------------------------------
    #
    # Everything below concerns the PDF input path. Note the relationship to the three
    # image-side limits above: those are INPUT-side ceilings (bytes, pages), while the
    # ones here are OUTPUT-side budgets on the rendered bitmaps. They are all in force
    # *simultaneously* — a document must satisfy every one of them, so "200 pages" is
    # not a promise that a 200-page document of any size is accepted (§5.1 / §5.9).
    #
    # The capability itself is OFF by default: turning it on must not bypass the
    # registered-synthetic-fixture gate (415 SYNTHETIC_FIXTURE_REQUIRED).
    pdf_ingest_enabled: bool = False
    # DPI actually used for rendering, and the hard ceiling it may be raised to. The
    # default 150 sits deliberately below ``DEFAULT_SKIP_DPI`` (300, see
    # ``src/application/ingestion_service.py``) so that a PDF batch rendered at the
    # default never skips the preprocess stage (§5.12).
    pdf_render_dpi: int = Field(default=150, ge=72)
    pdf_render_max_dpi: int = Field(default=300, ge=72)
    # Output-side budgets against decompression bombs: a small PDF may render into an
    # enormous bitmap, which no input-side limit can see coming.
    pdf_max_page_pixels: int = Field(default=20_000_000, ge=1)
    pdf_max_document_bitmap_bytes: int = Field(default=128 * 1024 * 1024, ge=1)
    pdf_page_render_timeout_seconds: float = Field(default=5.0, gt=0)
    pdf_document_render_timeout_seconds: float = Field(default=60.0, gt=0)

    @model_validator(mode="after")
    def validate_modes(self) -> Self:
        if self.model_confidence_review >= self.model_confidence_auto_accept:
            raise ValueError("MODEL_CONFIDENCE_REVIEW must be below AUTO_ACCEPT")
        if self.enable_cloud_llm:
            raise ValueError("Cloud LLM is disabled by the confirmed project policy")
        if self.ocr_provider == "tencent" and not self.enable_cloud_ocr:
            raise ValueError("Tencent OCR requires explicit ENABLE_CLOUD_OCR")
        if self.wps_mode == "live" and not all(
            (self.wps_app_id, self.wps_app_secret.get_secret_value(), self.wps_redirect_uri)
        ):
            raise ValueError("Live WPS requires app ID, app secret and redirect URI")
        if self.pdf_render_dpi > self.pdf_render_max_dpi:
            raise ValueError(
                f"PDF_RENDER_DPI {self.pdf_render_dpi} exceeds PDF_RENDER_MAX_DPI "
                f"{self.pdf_render_max_dpi}"
            )
        return self


def load_settings() -> Settings:
    return Settings()
