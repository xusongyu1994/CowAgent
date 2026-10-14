"""Online collaboration flows (``/collab``): 流程树 + 讨论 + 文件 + 时限流转。

Module map (see ``docs/collab-workflow-design.md`` §11.2 for the full WBS):

- ``lock``    — 单实例锁 + 启动自检（根目录可写 / ``.part`` 残留清理）
- ``store``   — 独立 SQLite（十一张表）+ CRUD + 树构建 + 事务
- ``service`` — 业务编排 + 五个权限判定（唯一入口）+ 成员继承 / 移出 / 归档
- ``files``   — 上传 / 同名去重 / 配额 / 回收站三态 / 查询 / 流式 zip 分卷
- ``reads``   — 未读与已读（时间戳口径）
- ``sla``     — 任务状态推导（不落库）+ 每分钟扫描 + 三级提醒 + 去重位
- ``notify``  — 一期 4 类通知 + 幂等键 + 每分钟上限

Everything outside this package talks to it through ``service`` (and, for the
HTTP layer, ``channel/web/api/collab.py``); the storage layout itself only
changes here.
"""
