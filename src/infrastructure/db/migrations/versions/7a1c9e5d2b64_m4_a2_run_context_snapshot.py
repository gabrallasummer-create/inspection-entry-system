"""m4 a2 run context snapshot

第四轮返修：**策略与标准内容快照**（复核意见第 ② 条原文 —— 「保存完整策略与标准内容
快照或不可变引用，补历史运行重建用例」）。

上一枚迁移（``96e4164b5838``）把「输入」这一半救了回来：``judgment_run`` 现在有
``input_snapshot``，``sha256(input_snapshot) == input_digest`` 可回算。但重建一次历史
运行需要**三样东西**：输入、策略、标准内容。后两样当时仍然只有单向哈希 ——

* ``policy_version`` 存的是 ``policy_digest(policy)``：能回答「这两次运行的策略是不是
  同一份」，回答不了「当时的策略参数是什么」；
* ``spec_digest`` 同理，恢复不出标准项本体；而 ``spec_version`` 更糟 —— 它是**身份**
  不是**内容**，同一个版本字符串下面的判据是可以被改掉的（本项目自己的老病）。

所以只存摘要 ⇒ 历史运行**重建不出来**，只能**比较**：你能证明「两次输入不同」，却拿不
回当年那版判据。这一枚迁移给 ``judgment_run`` 加 ``context_snapshot``（``Text``，
NOT NULL），承载 ``{"policy": …, "spec_version": …, "spec_digest": …,
"spec_items": […]}`` 的规范化 JSON 文本（``json.dumps(..., ensure_ascii=False,
sort_keys=True)``，本仓禁 JSON 列，故以文本存）。落库之后，一次历史运行可以原样
``json.loads`` 回当时的策略参数与完整标准项，重建用例才有东西可断言。

不变式：成功与阻断**两个写侧调用点都写**它（阻断的那次恰恰最需要复查）；标准项还没
读出来就阻断的分支，``spec_items`` 如实留 ``[]``，**不**拿 ``spec_version`` 冒充标准
内容。

SQLite 给已有表加 NOT NULL 列**必须**先带 ``server_default=""`` 建出来，再把默认值摘掉 ——
与 ``96e4164b5838``（本枚的 ``down_revision``）同一套路，但本枚**多拆了一步**：建列与摘
缺省分别在两个 batch 块里，因为合在一块会让有存量行的库在 upgrade 时撞 NOT NULL（详见
``upgrade()`` 里的注释）。库里留着默认值会与 ORM 声明不一致，``alembic check`` 会把它报
成 drift。

``downgrade()`` 反向 ``drop_column``。

Revision ID: 7a1c9e5d2b64
Revises: 96e4164b5838
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7a1c9e5d2b64"
down_revision: str | Sequence[str] | None = "96e4164b5838"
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
    # _alembic_tmp_judgment_run.context_snapshot``（实测复现，见报告）。空表不撞，所以这个
    # 缺陷在只跑空库的验证里是看不见的。
    #
    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    # 第一块：带 ``server_default=""`` 建列 —— 存量行拷贝时由 DEFAULT 兜成空串，数据一条不丢。
    with op.batch_alter_table("judgment_run", recreate=recreate_mode) as batch_op:
        batch_op.add_column(
            sa.Column("context_snapshot", sa.Text(), nullable=False, server_default="")
        )
    # 第二块：单独把缺省摘掉。此时列已经有值（存量行是 ""、新行由写侧给），再 recreate 一次
    # 不会碰 NOT NULL。留着缺省会与 ORM 声明不一致，``alembic check`` 会把它报成 drift。
    with op.batch_alter_table("judgment_run", recreate=recreate_mode) as batch_op:
        batch_op.alter_column("context_snapshot", server_default=None)


def downgrade() -> None:
    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    with op.batch_alter_table("judgment_run", recreate=recreate_mode) as batch_op:
        batch_op.drop_column("context_snapshot")
