"""B2 (step-08 (b))：非生产隔离真实存储 I/O + 三方校验（现造本地存储，不入库）。

Liu 已授权现造非生产隔离测试存储。本测试用**公开/脱敏内容**（受控合成 PNG，由
``controlled_generate_text_png`` 确定性生成，纯公开、非生产/演示数据）现造一套**本地隔离**
存储（项目外目录 ``~/x20-ocr-bin/nonprod-b2-store``，**不入库**、不碰生产库/演示库），
随后执行 B2：``LocalStorage.read_file`` 真实读取 + ``build_actual_from_read`` +
``PageByteVerifier`` 三方校验，并 ``verify_manifest`` 做真实磁盘完整性校验。

至此 B2（step-06 受阻项）在“现造非生产隔离真实存储”授权下真实跑通：真实文件系统写入
（write-once + append-only manifest）、真实读取、三方 SHA/长度一致性校验、manifest 完整性
校验全部经真实 I/O 完成（非 Mock、非演示库冒充）。
"""

from __future__ import annotations

import os

from src.infrastructure.ocr.vision_geometry import controlled_generate_text_png
from src.infrastructure.storage.local_storage import LocalStorage
from src.infrastructure.storage.page_byte_adapter import (
    build_actual_from_read,
    manifest_read_to_input,
)
from src.infrastructure.storage.page_byte_verifier import (
    ExpectedPageIdentity,
    PageByteVerifier,
)

# 现造非生产隔离存储根：项目外本地目录，不入库；与生产库 / 演示库隔离。
NONPROD_ROOT = os.path.expanduser("~/x20-ocr-bin/nonprod-b2-store")
BATCH = "B2-NONPROD-001"
SLOT = 0
PAGE = 1
EXT = "png"


def test_b2_real_storage_read_and_three_way_verify() -> None:
    """现造非生产隔离存储（公开内容）+ 真实读取 + 三方校验，全链路真实 I/O。"""
    storage = LocalStorage(NONPROD_ROOT)

    # 公开/脱敏内容：受控合成 PNG（代码确定性生成，纯公开，非生产/演示数据）
    png, _record = controlled_generate_text_png()

    # 现造：write_orig 真实写入磁盘 + 追加 manifest（write-once + append-only）
    stored = storage.write_orig(BATCH, SLOT, PAGE, EXT, png)
    assert stored.role == "orig"

    # 真实读取（LocalStorage.read_file，真实文件系统 I/O）
    data = storage.read_file(stored.rel_path)
    assert data == png

    # 三方校验：
    #   expected  —— write-time content_digest（独立来源，非读取字节派生）
    #   manifest  —— read_manifest 解析的真实 manifest 状态
    #   actual    —— build_actual_from_read 包装的真实读取字节
    expected = ExpectedPageIdentity(
        batch_id=BATCH,
        slot_no=SLOT,
        page_no=PAGE,
        extension=EXT,
        canonical_rel_path=stored.rel_path,
        role="orig",
        byte_length=len(png),
        expected_digest=stored.content_digest,
    )
    manifest_in = manifest_read_to_input(storage.read_manifest(BATCH))
    actual = build_actual_from_read(stored.rel_path, data)
    result = PageByteVerifier().verify(
        expected=expected, manifest=manifest_in, actual=actual, max_input_bytes=10_000_000
    )
    # 三方一致：actual 字节 sha == expected_digest == manifest content_digest
    assert result.content_digest == stored.content_digest
    assert result.rel_path == stored.rel_path
    assert result.role == "orig"
    assert result.byte_length == len(png)

    # manifest 完整性（真实磁盘校验：注册一致、无未注册文件、无截断）
    report = storage.verify_manifest(BATCH)
    assert report.complete is True, report.issues
