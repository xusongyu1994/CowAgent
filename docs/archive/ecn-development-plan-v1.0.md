# ECN 审批系统 · 开发规划 v1.0

> 2026-11-16 ｜ 前提：`/collab` 已确认放弃，只做 ECN；旧方案与旧原型保留存档。
> 本文只做**规划**：复用清单、开源对标、缺口清单、架构与排期。**方案与原型本轮不改**，确认后按 §9 的顺序动。

---

## 0. 一句话结论

ECN 不需要从零写：**collab 约 8900 行里有 2600 行"管道层"可直接搬（连接/事务/文件/锁/通知队列/企微目录/HTTP 管道），1900 行前端壳可搬 700 行**；真正要新写的是**审批引擎与单据语义**（约 2500 行）。
同时方案有 **18 处缺口**（P0 10 处）、原型有 **10 处缺口**，其中"草稿、附件、通知中心、打印、离职兜底、分页"是必须在开发前补进方案的。

| 维度 | 结论 |
|---|---|
| 可复用代码 | 后端 ≈ 2600 行（约 52% 的 collab 后端），前端 ≈ 700 行 |
| 需新写 | 审批引擎、单据模型、审批中心四列表、详情三视图、模板校验 |
| 开源参考 | 借 **flowlong / Warm-Flow** 的表模型与"中国式审批"语义，借 **jeeflow** 的 JSON 流程定义，**不引入任何引擎依赖** |
| 工期 | 约 **7 周 / 34 人日**（单人），分 S0~S6 六个阶段 |
| 风险 | 审批人写死 userid 的离职兜底、附件与打印、collab 历史数据处置 |

---

## 1. collab 复用策略

### 1.1 总原则：分三层，不整体搬

| 层 | 内容 | 处置 |
|---|---|---|
| **管道层**（与业务无关） | SQLite 连接/事务/迁移、文件落盘与回收站、单实例锁与启动自检、通知队列与限流、企微通讯录缓存、错误码→HTTP、扫描器外壳、HTTP handler 基类 | **复制 + 改名**，几乎不改逻辑 |
| **语义层**（与协作业务绑定） | 流程树、节点成员、讨论/@提及/未读、任务双时限、SLA 升级、归档只读 | **不搬**，按审批语义重写 |
| **前端壳** | 页面骨架、请求封装、弹层、选人器、上传、保滚/保焦点、URL 同步、CSS 变量与按钮体系 | **复制 + 换数据源** |
| **前端业务渲染** | 流程树、讨论区、文件台账、待办卡、SLA 条 | **不搬**，按审批中心四列表重写 |

### 1.2 后端：可直接复制（改前缀/常量即可）

| 能力 | 来源 | 迁移到 | 说明 |
|---|---|---|---|
| 错误码与中文文案闸门 | `agent/collab/errors.py:17-91` | `agent/ecn_approval/errors.py` | 整体复制，改类名前缀；`_fail` 的"无中文换通用中文"必须保留 |
| SQLite 连接/事务/迁移 | `agent/collab/store.py:127,225,200,468,157,177` | `ecn_store.py` | `connection / transaction / _begin_immediate / init_schema / close_all / now_ms / new_id`，只改 `_db_key` |
| 行映射助手 | `store.py:264,268,273` | 同上 | `_rows/_row/_one` |
| 文件落盘与校验 | `agent/collab/files.py:306,277` | `ecn_files.py` | `save_upload`（边写边校验）、`check_upload`；白名单补 `.dwg/.step/.stp` |
| 文件类型/安全名 | `files.py:98,103,120,137,141,152` | 同上 | `ext_of / check_ext / inline_kind / content_type / safe_filename` |
| 路径越界守卫 | `files.py:167,195,380,388,401` | 同上 | `abs_path / _part_path / _unlink / delete_bytes`，**不可省** |
| 回收站 | `files.py:416,428,437,478,462` | 同上 | `trash_entry / trash_view / purge_expired / stream_file / content_disposition` |
| 单实例锁与自检 | `agent/collab/lock.py:47,74,100,124,245,267,271,296` | `ecn_lock.py` | 改 `LOCK_FILENAME`、root、日志前缀 |
| 启动自检三态 | `bootstrap.py:51,119,124,129,134,138,151` | `ecn_bootstrap.py` | disabled / read_only / warning，避免拖垮控制台 |
| 通知队列 | `agent/collab/notify.py:150,234,239,87,332,343,378,399` | `ecn_notify.py` | 限流 + 幂等键 + 守护线程 + flush，只换事件 kind |
| 定时扫描外壳 | `agent/collab/sweep.py:35,83,117,138` | `ecn_sweep.py` | `run_once / tick_in_background`，换 `JOB_NAME` |
| 企微通讯录（只读） | `agent/collab/wecom_cache.py:56-181` | `ecn_directory.py` | 只用 `load_details / candidates / duplicate_names`，**不写回** |
| 补名 | `agent/collab/directory.py:144,52,81` | 同上 | `attach_names` 签名已泛化，直接可用 |
| HTTP 管道 | `channel/web/api/collab.py:49,59,94,102,125,645` | `channel/web/api/ecn.py` | `_REASONS / _json / _fail / _Handler / _current_user / _chunks` |
| 独立页渲染 | `api/collab.py:232-258` | 同上 | `{{CACHE_BUST}}` 替换 + 企微配置注入，换文件名与 target |
| 多附件 multipart | `api/collab.py:645-652,707-726` | 同上 | 流式分块，ECN 附件直接复用 |

**预计直接复用 ≈ 2600 行**（store 骨架 ~300、files 535、lock 267、bootstrap 121、notify 340、sweep 118、errors 53、wecom 210、directory 134、api 管道 ~250、schema 骨架 ~250）。

### 1.3 后端：改造后可用

| 对象 | 来源 | 改造要点 |
|---|---|---|
| `_SCHEMA` / `TABLES` | `store.py:280-465` | 表名换 `ecn_*`；**保留 `uq_files_display` / `uq_files_current` 两个部分唯一索引**（同名文件去重就靠它） |
| 状态枚举 | `store.py:51,52,57,64` | `FLOW_STATUSES → INSTANCE_STATUSES`（draft/doing/approved/rejected/revoked） |
| 权限判定 | `service.py:80,89,108,120,128,153,160` + 守卫 `169-226` | 角色换发起人/审批人/办理人/抄送人/管理员；**允许审批自己发起的单**（与方案 §5.2/§12 一致，不拦截）；403/404 口径不变 |
| 原子三件套 | `service.py:510-556` | `invite` → `assign_node`（阶段成员 + 待办 + 通知同事务） |
| 事件发射 | `service.py:49,55` | `_emit` / `register_notifier` 保留"通知失败不回滚业务" |
| 任务复用规则 | `store.py:1399,1514,1544` | **保留"活跃任务复用只改截止时间、终态才全量重置"**，否则加签/转交会出现关不掉的任务 |
| SLA 预设解析 | `sla.py:66,97,107,112,136` | 预设换审批节奏（8h/24h/48h/72h），"实质响应"判定保留 |
| 保留期清理 | `service.py:734,749,765` | **保留"先删行再删字节"**，换 `ecn_trash_days` |
| 编号序列 | 无（collab 无此需求） | 新写 `ecn_seq` + 同日序号，参考 `store.new_id` 的事务写法 |

### 1.4 前端：可直接复制（≈700 行）

| 组件 | 来源（`channel/web/static/js/pages/collab.js`） | 用途 |
|---|---|---|
| `esc/request/post/toast/fail/run` | `:36,50,70,74,82,87` | 请求与提示基座 |
| `scrollables/snapshotScroll/restoreScroll` | `:245-265` | 渲染保滚（**审批详情最容易踩的坑**） |
| `captureFocus/restoreFocus` | `:267-283` | 输入框保焦点 |
| `syncUrl` | `:294-320` | 字段表换成 `tab/id/view/q/st` |
| `sheet/confirm` 弹层框架 | `:1171-1307,1406-1504` | 同意/拒绝/退回/加签/转交五个弹层 |
| `picker/picked` 选人器 | `:1313-1334,1381-1389` | 加签、转交选人 |
| `pickUpload/saveBlob` | `:1390-1404,1337-1344` | 附件上传、导出下载 |
| 事件委托 `bind` 骨架 | `:1776-1895` | 换成 `data-act` 表 |
| CSS 基座 | `collab.css:14-26,89-111,125-130,196-215,234-249` | 变量、按钮、状态胶囊、输入、弹层、响应式 |
| 页面外壳 | `channel/web/collab.html:1-44` | 改 title / 资源路径 / 四个 window 常量 |

### 1.5 明确不复用（避免踩坑）

- 流程树渲染（`treePane`、`defaultCollapsed`）、讨论区（`discussPane/msg`）、文件台账与多维筛选（`filesQuery`）、待办卡与升级催办（`taskBlock/nudge/reassign`）——语义完全不同。
- 协作事件辞书（`ACTION_LABEL/OWNER_ACTION/eventSummary`）——ECN 要重写为审批动作。
- `collab.js` 的 `window.confirm` 写法（`:1740,1747,1751`）——ECN 统一自绘确认弹层。
- **不要把 `collab.css` 与控制台 `base.css` 混引**（类名冲突）。
- `api/collab.py:330-352` 有一份**重复定义的 `CollabDirectoryHandler`**，别照抄。

---

## 2. GitHub 对标（借模型，不引依赖）

| 项目 | 定位 | 借什么 | 为什么不直接用 |
|---|---|---|---|
| **flowlong**（aizuda/flowlong，8 张表） | 国产轻量工作流 | **表分层**：定义 / 节点 / 连线 / 实例 / 任务 / 历史任务 / 参与人；"任意驳回、加签、撤回、已阅"的动作集 | Java；AGPL 授权需商业许可 |
| **Warm-Flow**（dromara/warm-flow） | 仿钉钉审批 | 节点配置形态（审批人三种策略、驳回任意节点、转办）、**"仿钉钉"的字段权限表达** | Java |
| **jeeflow**（宣称 pip 即用的 Python 审批流） | 嵌入式审批流 | **JSON 流程定义 + 单一门面 API + 少表契约**；"不引入 BPMN XML"的思路与我们一致 | 需先核实其维护状态、许可与真实代码质量（目前多为推广文，未见权威仓库）；我们的模板已自研 |
| **Flowable / Camunda** | BPMN 引擎 | 网关语义（排他/并行/会签）、"任务与执行分离" | 重（Java + BPMN XML + 建模器），与"零新增依赖"冲突 |
| **RuoYi Office** | Flowable + OA 全家桶 | **双设计器（BPMN / SIMPLE）**思路；业务单据如何嵌进统一待办详情 | Java + Vue + Flowable，侵入重 |
| **SpiffWorkflow** | Python BPMN 引擎 | 未来若要"标准 BPMN"可作替换候选 | BPMN XML 与中国式审批语义不匹配 |

**落点（写进方案的 4 条）**：

1. **表模型向 flowlong 靠**：`定义 → 节点 → 连线 → 实例 → 节点实例 → 任务 → 历史`，我们已有的 11 张表基本对齐，只需补 3 张（见 §5）。
2. **动作集向 flowlong/Warm-Flow 靠**：同意、拒绝、退回（任意节点）、加签、转办、撤回、已阅、评论 —— 我们已有 6 个，补"已阅"（抄送）。
3. **流程定义向 jeeflow 靠**：一份 JSON 里同时描述表单、节点、连线、审批人；引擎只认 JSON，不认数据库里的可视化模型。
4. **不引入引擎库**：自己实现约 900 行的状态机 + 分支求值即可覆盖 ECN；引入任何引擎都会带来许可、依赖、调试三层成本。

---

## 3. 现状缺口清单

### 3.1 方案缺口（`docs/ecn-approval-design.md`）

**P0（开发前必须补，否则返工）**

| # | 缺口 | 现状 | 建议 |
|---|---|---|---|
| G1 | **草稿** | 只在发起页写了"存草稿"，无表、无接口、无列表 | 新增 `ecn_drafts` 表 + 草稿 Tab；草稿不占编号 |
| G2 | **审批人异常兜底** | 只有"管理员可改派"一句 | 补三条规则：模板加载时校验 userid 在职；运行期审批人离职/停用 → 转管理员；审批人为空 → 阻断并提示（不自动通过） |
| G3 | **自我审批** | 未定义 | 发起人同时是审批人：**自动跳过该票并留痕**（或禁止提交，二选一，见待确认 Q4） |
| G4 | **附件能力** | 只有 `ecn_files` 表 + 上传接口 | 补：类型白名单、单文件 50MB / 单据总量 500MB、图片/PDF 在线预览、下载鉴权、回收站 30 天 |
| G5 | **字段校验** | 只写了"必填" | 补字段级规则（金额 > 0、日期不早于今天、料号格式）+ **条件必填**（风险=高 → 风险对策必填；影响含模具 → 模具评估必填） |
| G6 | **通知中心** | 只有企微推送 | 补站内通知中心（角标 + 未读 + 抄送已读），复用 `notify` 队列落库 |
| G7 | **打印 / 导出** | 只有 Markdown 导出 | 补 PDF 审批单（表单 + 流程 + 意见 + 附件清单 + 页脚编号），供客户/审计归档 |
| G8 | **分页与筛选** | API 有 `page`，规则未定义 | 补：默认 20/页、加载更多；筛选 = 状态/来源/发起人/部门/时间范围/关键字；筛选条件进 URL |
| G9 | **审计与字段 diff** | 只有 `ecn_actions` | 补 `ecn_field_changes`（谁在哪个节点改了哪个字段的前后值），详情页"字段改动记录"折叠区 |
| G10 | **模板版本兼容** | 有版本快照，无 UI 规则 | 补：老单顶部提示"按 v1.0.0 执行"；模板升版时校验旧单未完成节点仍存在；模板下线不影响在途单 |

**P1（体验/运维，可在开发中补）**

| # | 缺口 | 建议 |
|---|---|---|
| G11 | 重复发起 | 同料号 30 天内已有在途单 → 提交前黄条提醒（不阻断） |
| G12 | 退回循环 | 同一节点退回 ≥3 次 → 提醒发起人 + 管理员；不设硬上限 |
| G13 | 批量操作 | 一期只做批量"已阅"（抄送），不做批量审批 |
| G14 | 附件预览 | 图片/PDF 内嵌预览，其余下载 |
| G15 | 移动端 | 底部操作抽屉（同意/拒绝常驻，其余收纳）、图片预览、签名位预留 |
| G16 | 通知聚合 | 同日同单多次提醒合并为一条；免打扰时段 |
| G17 | 历史数据 | collab 单据只读归档页（或导出后下线，见 Q1） |
| G18 | 性能 | 待办计数缓存（30s）、`(userid,status)` 复合索引、列表只查必要列 |

**P2（二期）**：可视化流程设计器、钉钉/企微审批双向同步、多语言、审批效率报表（部门/节点/卡点）。

### 3.2 原型缺口（`prototype/ecn-approval-prototype.html`）

| # | 缺失 | 影响的验收点 |
|---|---|---|
| P1 | 关键字搜索可用，但**没有高级筛选**（发起人/部门/时间范围）与筛选持久化 | 列表检索（G8） |
| P2 | 没有草稿入口与草稿列表 | 草稿（G1） |
| P3 | 没有通知中心 / 角标只算待办 | 通知（G6） |
| P4 | 附件只展示，不能上传/预览/下载 | 附件（G4） |
| P5 | 没有打印/导出按钮与版式 | 打印（G7） |
| P6 | 表单无字段级错误提示（只有 toast） | 校验（G5） |
| P7 | 退回后没有"重新提交"编辑态 | 退回闭环（G12） |
| P8 | 没有"审批人离职/为空"的异常态 | 兜底（G2） |
| P9 | 流程图不能全屏，移动端无横向适配 | 体验 |
| P10 | 抄送人视角没有"已阅"按钮 | 抄送（G6） |

> 原型 v1.2 状态：上表 P1~P10 **已全部补齐**；另外补了 4 项原表没列但流程必需的能力——**节点办理表单**（按节点填本节点字段并校验）、**演示视角切换 + 权限拦截**（发起人/审批人/办理人/抄送人/管理员/无关人）、**动作守卫**（撤销需无人处理、退回目标必须在当前节点之前、转交排除发起人、加签仅知会）、**打印全文**（表单 + 流程 + 意见 + 附件清单）。
>
> 结论：原型**主链路完整**（发起 → 五列表 → 详情三视图 → 六动作 → 流程图），缺的是**边界态与配套能力**，不需要重画。

---

## 4. 目标架构

```
agent/ecn_approval/
├── __init__.py          # 模块地图（照 collab 的约定：HTTP 层不碰 store）
├── errors.py            # 复制 collab/errors.py，改前缀
├── templates.py         # 新写：模板加载 + 静态校验（JSON → 内存模型）
├── form.py              # 新写：表单 schema 校验 / 条件必填 / 字段权限
├── engine.py            # 新写：状态机、推进、分支求值、计票、退回、加签
├── store.py             # 复制 collab/store.py 的连接/事务/迁移骨架 + 新表
├── files.py             # 复制 collab/files.py（改白名单/配额/根目录）
├── directory.py         # 复制 collab/directory.py + wecom_cache.py（只读）
├── actions.py           # 新写：六动作 + 权限判定 + 字段 diff
├── notify.py            # 复制 collab/notify.py（换 kind）
├── sweep.py             # 复制 collab/sweep.py（超时三档）
├── lock.py              # 复制 collab/lock.py（换锁名/root）
├── bootstrap.py         # 复制 collab/bootstrap.py（换 conf 键）
├── export.py            # 新写：审批单渲染（服务端 PDF / Markdown）
├── pdf_writer.py        # 新写：精简 PDF 写入器 + CJK 字体嵌入 + AcroForm 模板填充
└── templates/ecn.json   # 已有

channel/web/api/ecn.py   # 复制 collab.py 的管道层 + 15 个端点
channel/web/ecn.html     # 复制 collab.html 外壳
channel/web/static/js/pages/ecn.js    # 前端壳复制 + 审批中心重写
channel/web/static/css/ecn.css        # 复制基座 + 新组件
```

**依赖方向**（硬约束）：`api → engine/actions → store/files`；`engine` 不 import `api`；`store` 不 import `engine`。

---

## 5. 数据模型增补（在现有 11 张表上）

| 表 | 变更 | 原因 |
|---|---|---|
| `ecn_drafts`（新） | `id, owner, template_id, form_data, updated_at` | G1 草稿；不占编号、不建节点 |
| `ecn_field_changes`（新） | `id, instance_id, node_key, field_key, old_value, new_value, actor, created_at` | G9 字段 diff |
| `ecn_notices`（新） | `id, userid, instance_id, kind, title, body, read_at, created_at` | G6 站内通知中心（与 `ecn_notifications` 的"推送幂等"分工：一个负责站内、一个负责企微） |
| `ecn_pdf_templates`（新） | `id, name, file_id, field_map, is_default, enabled, uploaded_by, created_at` | 服务端 PDF 的用户模板（AcroForm 字段名=字段 key）；与 `ecn_files` 分工：文件存字节，本表存映射 |
| `ecn_instances` | 增 `due_at`（整单时限）、`priority`（普通/紧急）、`last_reminded_stage` | 超时与置顶 |
| `ecn_tasks` | 增 `due_at`、`remind_stage` | 三档提醒去重 |
| `ecn_files` | 增 `sha256`、`trashed_at`、`preview_kind` | 去重、回收站、预览 |
| `ecn_actions` | 增 `visibility`（all/approvers） | 内部意见（如费用磋商）不对全员可见 |

新增索引：`ecn_tasks(userid, status, created_at DESC)`、`ecn_instances(status, updated_at DESC)`、`ecn_notices(userid, read_at)`。

---

## 6. 分阶段计划（约 7 周 / 34 人日）

| 阶段 | 交付 | 人日 | 验收 |
|---|---|---|---|
| **S0 骨架与复用** | 目录落地；复制 errors/store 骨架/lock/bootstrap/files/notify/sweep/directory；`ecn_enabled` 配置；启动自检三态；`/ecn` 空页面可打开 | 3 | 控制台能进 `/ecn`；锁冲突时只关模块不崩；文件上传下载单测通过 |
| **S1 模板与表单** | 模板加载 + 静态校验（节点/连线/条件/审批人非空）；表单渲染 schema 下发；字段校验与条件必填；草稿 | 4 | 坏模板被跳过并告警；28 字段必填/条件必填全部有中文提示；草稿可存可取 |
| **S2 审批引擎** | 建单、编号、推进、会签/或签/依次、条件分支、跳过、退回、加签（只作知会）、转交、撤销、重新发起、并发 409 | 6 | 12 条引擎单测全绿（含 ap3 退回、会签拒绝、加签不参与计票、多人办理全部提交） |
| **S3 接口与权限** | 29 个端点；角色判定；403/404 口径；字段 diff；审计 | 4 | Postman 全链路；越权 404 不泄露存在性 |
| **S4 页面主链路** | 四列表 + 详情三视图 + 步骤条 + 六动作弹层 + 发起页 + 泳道图 | 8 | 与原型一致；保滚/保焦点；移动端可用 |
| **S5 附件/通知/超时** | 上传/预览/回收站；站内通知 + 企微 6 类；三档提醒；已阅 | 4 | 附件 50MB 流式上传；通知同事件同人只一次；逾期提醒命中 |
| **S6 PDF/导出 + 联调** | 服务端 PDF（内置版式 + PDF 模板上传/选择 + AcroForm 填充 + CJK 字体）；搜索筛选分页；真机联调；40 条回归 | 6 | 内置/上传模板各生成一次，内容与页面一致；缺字体时有告警且不崩；企微内真机走通 |

**里程碑**：M1 = S0+S1（可发起草稿）、M2 = S2+S3（curl 全流程）、M3 = S4（页面可用）、M4 = S5+S6（可上线试运行）。

---

## 7. 风险

| # | 风险 | 影响 | 应对 |
|---|---|---|---|
| R1 | 复制 collab 时把 `collab` 字样带进 ECN（表名/锁名/日志/配置） | 两套系统互相干扰 | S0 结束后跑一次 `grep -ri collab agent/ecn_approval channel/web/api/ecn.py`，必须为 0 |
| R2 | 审批人固定 userid，人员变动 | 单子卡死 | G2 兜底 + 模板加载校验 + 管理员改派 |
| R3 | 前端复制 1900 行后删不干净 | 包体大、调试难 | 只复制 §1.4 列出的函数，其余整段不引入 |
| R4 | 服务端 PDF / 用户自定义模板 | 新依赖；字体与模板结构兼容 | 一期**服务端生成 PDF**（用户可上传/选择 PDF 模板），不引入第三方库：内置精简 PDF 写入器 + 配置 `ecn_pdf_font` 嵌入 CJK TrueType，缺失时回退 `STSong-Light`；模板仅支持 AcroForm 文本域（字段名=字段 key），加密/扫描件上传即拒绝；打印样式保留为辅助 |
| R5 | collab 历史数据占空间/难交代 | 合规 | 见 Q1 |
| R6 | 复制来的 `notify` 队列与旧 collab 抢同一把锁/同一队列 | 互相阻塞 | 队列名、锁名、目录全部独立（`ecn_*`） |

---

## 8. 下一步（确认后执行顺序）

1. **改方案**：把 §3.1 的 P0 十项写进 `docs/ecn-approval-design.md`（新增 §4.6 草稿、§5.9 异常兜底、§6 三张新表、§8 五个新接口、§9.6 打印、§10 通知中心）。
2. **改原型**：补 §3.2 的 10 处（搜索过滤、草稿、通知中心、附件上传预览、打印、字段级错误、退回编辑态、异常态、全屏流程图、抄送已阅）。
3. **开工 S0**：按 §4 目录复制管道层，先跑通"上传 + 建单 + 推进"三条冒烟。
4. **每周一次**对照 §6 验收表，不达标不进下一阶段。

---

## 9. 待确认（4 个问题，影响方案怎么写）

| # | 问题 | 选项 |
|---|---|---|
| Q1 | collab 历史单据与文件怎么处置？ | A 只读归档页保留 1 年 / B 导出 zip 后清库 / C 直接停用不保留 |
| Q2 | 一期是否要 **PDF 打印**（客户/审计要纸质件）？ | **已确认 A（服务端 PDF，进 S6）**：用户可上传/选择 PDF 模板后直接生成；不新增第三方库 |
| Q3 | 附件根目录与配额？ | A 新根 `~/CowECNFiles/ecn`，单文件 50MB / 单据 500MB / B 沿用 collab 根 / C 走 NAS |
| Q4 | 审批人离职/停用，或发起人=审批人时怎么办？ | A 离职转管理员、自审跳过 / B 一律阻断等人工 / C 离职转直属上级 |
