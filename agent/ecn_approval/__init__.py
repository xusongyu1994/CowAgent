"""ECN（工程变更）审批模块。

分层（与旧协作模块同一套约定，但互不依赖）：

- ``store``     SQLite（独立 ``ecn.db``），16 张表，唯一写 SQL 的地方；
- ``engine``    审批引擎：建单、推进、同意/拒绝/退回、改派、撤销、附件；
- ``files``     附件落盘（白名单 / 配额 / 磁盘余量 / 回收站，代码独立）；
- ``directory`` 企微通讯录只读副本（选人器 / 显示名 / 在职校验）；
- ``templates`` 模板 JSON 的解析与校验（36 节点 / 28 字段 / 44 边）；
- ``notify``    企微推送（失败只降级，不影响业务）；
- ``lock`` + ``bootstrap`` 单实例锁与启动自检。

HTTP 面在 ``channel/web/api/ecn.py``，页面在 ``channel/web/ecn.html``。
"""

from agent.ecn_approval import (  # noqa: F401
    bootstrap, directory, engine, errors, files, store, templates,
)

__all__ = ["bootstrap", "directory", "engine", "errors", "files", "store", "templates"]
