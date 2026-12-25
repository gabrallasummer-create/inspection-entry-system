"""m4 a2 run input snapshot

第二轮返修：**运行现场重建**。

``judgment_run`` 原来 12 列，唯一与输入相关的是 ``input_digest`` —— 一枚 sha256。
它是**单向**的：只能回答「这两次运行的输入是不是同一份」，回答不了「当时的输入到底
是什么」。所以「阻断只返回 HTTP 错误、结果只存 digest ⇒ 从库里重建不出当时的输入」
这条复核意见，**加了 ``judgment_run`` 表也只修好一半**：阻断确实留痕了，但留下来的
是一枚无法恢复的哈希。

这一枚迁移给 ``judgment_run`` 加 ``input_snapshot``（``Text``，NOT NULL）：喂给
``input_digest`` 的那段**规范化文本本身**。落库之后：

* 快照**可回算** —— ``sha256(input_snapshot) == input_digest``（契约用例钉住）；
* 快照**不可伪造** —— 改了快照而摘要不变是不可能的；
* 成功与阻断**两个写侧调用点都写**它；标准项还没读出来就阻断的分支，标准侧如实
  留空，**不**拿 ``spec_version`` 冒充标准内容。

SQLite 给已有表加 NOT NULL 列**必须**先带 ``server_default=""`` 建出来，再把默认值摘
掉 —— 照 ``f3c9a1d7b84e`` 那一枚迁移的同一套路（它给 ``judgment_record`` 加
``input_digest`` 就是这么做的）。库里留着默认值会与 ORM 声明不一致，``alembic check``
会把它报成 drift。

**第四轮返修：建列与摘缺省必须拆成两个 batch 块**（原先挤在一块，是有缺陷的）。
``recreate="always"`` 的数据拷贝是 ``INSERT INTO _alembic_tmp_judgment_run (<旧列>)
SELECT <旧列> FROM judgment_run`` —— **新列不在拷贝清单里**，只能靠建表时挂的
``DEFAULT`` 兜底；而同一 batch 块里紧随的 ``alter_column(server_default=None)`` 会让
落库的 DDL **不带**这个缺省 ⇒ 只要 ``judgment_run`` 有存量行，upgrade 就撞
``NOT NULL constraint failed: _alembic_tmp_judgment_run.input_snapshot``，版本卡在
``f3c9a1d7b84e`` 升不上来（第四轮实测复现）。**空表不撞**，所以这个缺陷在只跑空库的
验证里是看不见的 —— 本枚当初就是在空库上验的。

``downgrade()`` 反向 ``drop_column``。

Revision ID: 96e4164b5838
Revises: f3c9a1d7b84e
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "96e4164b5838"
down_revision: str | Sequence[str] | None = "f3c9a1d7b84e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 拆成**两个** batch 块，顺序不能并。
    #
    # 并成一个会炸：``recreate="always"`` 的数据拷贝是
    # ``INSERT INTO _alembic_tmp_judgment_run (<旧列>) SELECT <旧列> FROM judgment_run`` ——
    # **新列不在拷贝清单里**，只能靠建表时挂的 ``DEFAULT`` 兜底。而同一 batch 块里紧跟着
    # 的 ``alter_column(server_default=None)`` 会让落库的 DDL **不带**这个缺省，于是只要
    # ``judgment_run`` 里有存量行，拷贝就撞 ``NOT NULL constraint failed:
    # _alembic_tmp_judgment_run.input_snapshot``（第四轮实测复现，升级卡在
    # ``f3c9a1d7b84e``）。空表不撞 —— 这正是本枚当初漏掉它的原因。
    #
    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    # 第一块：带 ``server_default=""`` 建列 —— 存量行拷贝时由 DEFAULT 兜成空串，数据一条不丢。
    with op.batch_alter_table("judgment_run", recreate=recreate_mode) as batch_op:
        batch_op.add_column(
            sa.Column("input_snapshot", sa.Text(), nullable=False, server_default="")
        )
    # 第二块：单独把缺省摘掉。此时列已经有值（存量行是 ""、新行由写侧给），再 recreate 一次
    # 不会碰 NOT NULL。留着缺省会与 ORM 声明不一致，``alembic check`` 会把它报成 drift。
    with op.batch_alter_table("judgment_run", recreate=recreate_mode) as batch_op:
        batch_op.alter_column("input_snapshot", server_default=None)


def downgrade() -> None:
    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    with op.batch_alter_table("judgment_run", recreate=recreate_mode) as batch_op:
        batch_op.drop_column("input_snapshot")
