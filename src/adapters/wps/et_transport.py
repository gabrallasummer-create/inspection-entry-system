"""M5-b-1 · S1：WPS365 普通表格（et）**只读**接入的**传输边界**（唯一出网口）。

本件**只有抽象与值对象**
------------------------
* **不含** HTTP 客户端、**不含**凭据、**不发**任何网络请求（S1 全程离线）；
* `Transport` 是适配层**唯一**的出网抽象 —— 适配器在任何读路径上都不得绕过它
  （M-13）；S2 的真实边界（将来的 `et_http_transport.py`）只需依赖本件的协议，
  **不必**反向依赖适配器模块。

限频口径（**两处原文并列，不调和**）
------------------------------------
`outputs/m5b-verify/60-WPS365普通表格原文/` 的两份落盘原文给了**两个不一致**的数字：

* `wps365-sheets-get-range-data.md.txt`（`bbe3b318…`）第 16 行：**「限频策略 | 无」**；
* 同一页的 HTML 完整版 `wps365-sheets-get-range-data.html.txt`（`45dde6a7…`）
  第 69 行：**「限频策略 | 应用 10 次/秒（按 app_id）；超限返回 429000001」**，
  第 280 行的错误表又写「429 / 429000001 / 请求频率超限」。

⇒ 两处**并列登记**，**不**把「10 次/秒」当成无矛盾的官方总额度。
⇒ 本件**不写死任何速率**：速率完全由**注入**的 `TokenBucket` 决定；
  5 QPS 只是本系统策略（`ratelimit.py:43`），**不是**官方额度。

未取证留白（不猜）
------------------
* `max_row` / `max_col` 的端点语义未核 ⇒ 本件**不承载**、不用于裁剪（见适配器说明）；
* 服务端是否返回 `Retry-After` **未取证** ⇒ 取不到就是 `None`，不猜、不补默认值。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class EtRequest:
    """一次出网请求的完整描述。

    **适配器不管理凭据**：`headers` 是调用方（S2 由 token 网关）**注入**的，
    本件与适配器都**不解析、不缓存、不落盘**它的值。
    """

    method: str
    path: str
    query: Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EtResponse:
    """一次出网响应的完整描述。

    `json_body=None` 表示**没能解出 JSON 对象**（含响应体是字面量 `null` 的情形）
    —— 两者同样不是 §2.4.3 的响应形态，适配器一律判失败。
    """

    status_code: int
    headers: Mapping[str, str] = field(default_factory=dict)
    json_body: object | None = None


@runtime_checkable
class Transport(Protocol):
    """唯一的出网抽象。**实现方**负责把传输层故障转成 `WpsTransportError`。"""

    def send(self, request: EtRequest) -> EtResponse:
        """发出一次请求并返回响应。

        超时 / 连接被拒等故障由**实现方**按 §5.4 抛出带 `possibly_delivered`
        与 `evidence` 的 `WpsTransportError`；**没有证据的 `False` 不被接受**。
        """
        ...
