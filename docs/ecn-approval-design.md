# 工程变更（ECN）线上审批系统 · 设计方案 v1.3

> 版本：**v1.3（v1.2 + 节点改派定稿 + 一致性勘误）** ｜ 2026-11-19
> 变更：承接《ECN 开发规划 v1.0》（`docs/ecn-development-plan.md`），补齐草稿、附件、通知中心、打印 PDF、审批人异常指派、字段留痕、分页筛选等 10 处 P0 缺口；`/collab` 已确认放弃，其**管道层可复制复用**，历史单据**永久只读**。
> v1.2 定稿三件事：① 表单**就是 28 个字段**（模板为准，交付物不建字段，走节点附件自由上传）；② 审批点 `ap1` 移到「可行性与风险评估」**之后**（与 Excel 一致）；③ 并行节点一期**线性串行执行**（图上并列、实际按 `row` 顺序逐个办理）。
> v1.3 定稿：**节点人员可调整**（§5.9.1，发起人 / 节点参与人 / 管理员；已投票者可移除但需二次确认清票）；本版同时修正 4 处不一致：§4.3 流程图示意顺序、§1.2/§4.4/§11.1「审批动作」口径、§5.9 与 §10.1 阻断通知对象、§13 T2/T35 与 28 字段模型的冲突。
> 定位：**独立于 `/collab` 的新系统**，一期只承接「工程变更（ECN）」，在自有 Web 控制台内**模仿钉钉 OA 审批**的成熟模型（表单 + 流程 + 待办 + 抄送 + 步骤条）。
> 旧方案（`docs/collab-workflow-design.md` v0.61）与旧原型（`prototype/collab-workflow-prototype.html`）**原样保留**，作为历史存档，不再演进。
> 首个模板：`agent/ecn_approval/templates/ecn.json`（36 节点 / 3 个审批点 / **28 个表单字段** / 5 组）。

---

## 0. 结论摘要（先看这 15 条）

| # | 结论 |
|---|---|
| 1 | **推倒重做的是"协作模型"，不是"业务"**：旧系统把流程当成"节点树 + 讨论区"，新系统把流程当成**审批单（表单 + 流程 + 记录）** —— 对业务来说，这一单现在到谁、该谁点、点完去哪，一眼可见 |
| 2 | **完整对标钉钉 OA 审批**：审批中心五列表（待处理 / 已处理 / 我发起的 / 抄送我的 / 草稿，管理员另有全部）、发起、审批详情（表单 + 流程 + 记录 + 评论）、同意 / 拒绝 / 转交 / 退回 / 加签（知会）/ 撤销 |
| 3 | **一期能力全开**（用户已确认）：顺序审批 + 条件分支 + 退回；会签 / 或签 / 依次审批；加签 / 转交 / 撤销 / 重新发起；抄送 + 超时提醒 |
| 4 | **审批人 = 模板里的固定成员**：节点写**角色键**（`proj_lead` / `design_lead` / `quality_lead`…），由模板 `members` 映射到 userid；**取人结果可预测、无组织架构依赖**，换人只改 `members` 一行、不动流程。接口按钉钉语义预留 `dept_leader / starter_pick`，二期再加不改表 |
| 5 | **`/collab` 已放弃，但代码不浪费**：管道层（连接/事务/文件/锁/通知队列/企微目录/HTTP 管道）**复制进 ECN**（≈2600 行），业务语义层重写；旧单**永久只读**保留在 `/collab`，不设到期、不迁移、不删库 |
| 6 | **3 个审批点、2 种驳回语义**：`可行且风险可控？`（在风险评估**之后**）驳回 **终止**；`客户是否同意？` 驳回 **退回「客户沟通」补充意见**（不终止，客户还会再谈）；`量试是否合格？` 驳回 **退回说明会重做**（不终止） |
| 7 | **不做**：BPMN 引擎、拖拽流程设计器（一期模板是 JSON + 只读预览）、钉钉 OpenAPI 对接、AI 自动审批；**也不引入任何第三方工作流库**（只借鉴开源模型） |
| 8 | **零新增前端依赖**：单页 + 原生 JS + 手写 SVG 泳道图，沿用旧系统已验证的形态 |
| 9 | **表单是流程的输入**：**28 个字段分 5 组**（模板 JSON 为准），字段级 `edit_at` 控制"谁在哪个节点能改"，与钉钉字段权限同构；Excel 要求的《会议记录》《ECN》《检验记录》等**交付物不建字段**，由处理人在节点上作为**附件**上传（见 §9.4） |
| 10 | **数据可追溯**：每次操作写 `ecn_actions`（谁 / 何时 / 什么动作 / 意见），**字段改动另写 `ecn_field_changes`（前后值）**，审批意见不可删改 |
| 11 | **草稿落库**：`ecn_drafts` 表 + 草稿 Tab，草稿不占编号、不建节点；发起页「存草稿」不再只存 localStorage（v1.1 修订） |
| 12 | **附件独立可运维**：根目录 `~/CowECNFiles/ecn`，单文件 50MB / 单据 500MB，图片与 PDF 在线预览，删除进回收站 30 天（复用 collab 的流式落盘与回收站） |
| 13 | **站内通知中心**：顶栏铃铛 + 未读角标 + 三组（待办 / 抄送 / 结果），抄送人可「已阅」；企微推送仍是加速器，**页面兜底才是必达通道** |
| 14 | **审批人异常由发起人指派**（用户已确认）：审批人离职 / 停用时，**发起人另行指派**（记录留痕），不自动转管理员、不自动通过；**发起人本人可以审批自己的单**，在流程里标注「发起人本人」即可 |
| 15 | **一期要服务端 PDF**（用户已确认）：详情页可选择/上传 PDF 模板后**直接生成 PDF**（表单 + 流程 + 意见 + 附件清单 + 编号页脚），供客户与审计归档；**允许引入第三方 PDF 库**（v1.2 定稿：`reportlab`，CJK 字体与分页直接用库能力），打印样式同期做辅助 |

---

## 1. 为什么推倒重做

### 1.1 旧系统（/collab）的真实问题

| 问题 | 旧方案的做法 | 业务感受 |
|---|---|---|
| **没有"待办"这个中心概念** | 待办藏在「＠ 我的待办」五组里，入口在顶栏 | "我该处理什么"要翻三个地方 |
| **流程靠"节点树"理解** | 树 + 流程图双视图，节点状态 `pending/doing/done` | 36 个节点铺开，不知道现在卡在哪一步 |
| **审批语义是硬造的** | 菱形判断 + YES/NO，后来改成"钉钉式审批"补丁 | 打补丁后仍然没有"审批记录 / 意见 / 抄送"的骨架 |
| **没有表单** | 节点描述 + 附件，字段散落在讨论里 | "这一单改了什么、要花多少钱"要靠翻聊天记录 |
| **没有流程版本** | 模板 `version` 只是快照字符串 | 模板改版后老单怎么办说不清 |

### 1.2 新系统借钉钉解决的 6 件事

1. **以单据为中心**：一单一号（`ECN-20261026-001`），所有信息挂在这张单上。
2. **待办即首页**：登录先看到「待我处理 N」，点进去就是一张单。
3. **流程可视化**：详情页顶部**阶段步骤条**，下面是**竖向流程**（谁审的、什么时候、什么意见）。
4. **操作标准化**：同意 / 拒绝 / 转交 / 退回 / 加签 —— **五个审批动作**，外加**评论**，覆盖 95% 场景；撤销 / 重新发起 / 终止是**单据级动作**（发起人、管理员），单独归类，不混在审批动作里。
5. **表单字段权限**：发起人填申请、项目填评估、品质填量试结论 —— 谁在哪个节点能改哪些字段，模板里写死。
6. **留痕**：审批记录、评论、附件、抄送，全部按时间轴沉淀，可导出。

### 1.3 边界（一期明确不做）

- 不做**可视化流程设计器**（模板 JSON 由我们维护；页面只做只读预览 + 泳道图）；
- 不做**钉钉 / 企微审批 API 双向同步**（一期自研；模型按钉钉语义设计，二期可替换引擎）；
- 不做**会签中的"加签后重新会签"**（**加签一律只作知会**：追加到节点 `watchers`，不进 `assignees`、不产生待办、不参与计票、不阻塞推进 —— 与 §5.2 / T21 / T7 统一口径）；
- 不做**表单公式计算 / 明细汇总**（费用明细只存值，不做合计列）。

---

## 2. 钉钉对标

### 2.1 概念映射

| 钉钉 OA 审批 | 本系统 | 说明 |
|---|---|---|
| 审批表单（模板） | `ecn_templates` + JSON 文件 | 一期只有「工程变更申请（ECN）」 |
| 表单控件 | `form.groups[].fields[]` | text / textarea / number / money / date / radio / checkbox / multiselect / select / user / attachment / table |
| 流程设计（发起人 / 审批人 / 抄送人 / 办理人 / 条件分支） | `nodes[].type = start / approval / handle / cc（节点级 cc 字段）/ condition` | 一期 cc 用节点属性，不单独建节点 |
| 审批实例 | `ecn_instances` | 一单一号，不可变 `no` |
| 审批编号 | `ECN-{YYYYMMDD}-{seq:03d}` | 详情页可一键复制 |
| 待处理 / 已处理 / 我发起的 / 抄送我的 | 审批中心**五列表**（+ 草稿；管理员另有「全部」） | 与钉钉同名同序，v1.1 加草稿 |
| 同意 / 拒绝 / 转交 / 退回 / 加签 / 评论 | 同样的六个动作 | 拒绝 = 终止；退回 = 回退到指定节点 |
| 会签 / 或签 / 依次审批 | `policy = all / any / seq` | 节点级配置 |
| 审批意见 | `ecn_actions.opinion` | 拒绝 / 退回**必填**；同意选填 |
| 审批记录 | `ecn_actions` 时间轴 | 不可编辑、不可删除 |
| 抄送 | 节点 `cc[]` + `ecn_cc` 表 | 只读可评论 |
| 撤销 | `POST .../revoke` | 仅发起人、仅"当前节点尚未处理" |
| 重新发起 | `POST .../restart` | 复制表单生成新单，原单保持终态 |
| 超时提醒 | `sla_hours` + 调度器 | **三档**（临期 / 逾期 / 严重逾期，见 §5.6），不自动通过 |

### 2.2 刻意简化的地方（并在文档里说清）

| 钉钉有 | 我们一期 | 原因 |
|---|---|---|
| 审批人可选"部门主管 / 连续多级主管 / 角色 / 表单内成员" | 只做**模板固定成员** | 用户确认；取人可预测，不依赖组织架构数据质量 |
| 条件分支支持复杂表达式与多条件组合 | **白名单 DSL**（字段 + 比较 + `and/or`，见 §5.3） | 避免引入表达式引擎与注入风险 |
| 自动通过 / 自动拒绝 | **不做** | 工程变更没有可信的自动判定规则 |
| 手写签名 | **不做** | 一期无纸化诉求不涉及；**打印/PDF 已提前到一期**，见 §4.8（v1.1 变更） |
| 审批单转交后可再转交 | 允许（链式转交记两条 `transfer` 记录） | 与钉钉一致，成本极低 |
| 加签区分"前加签 / 后加签" | 加签**只作知会**：追加到节点 `watchers`，不改 `users`、不参与计票（见 §5.2） | 前加签对 ECN 无实际场景；后加签也不该改审批成员 |

---

## 3. 信息架构

### 3.1 导航（PC 左侧栏，手机底部 Tab）

```
🔄 ECN 变更                       [🔔 N]  ← 顶栏通知中心（站内）
├── 📥 待我处理 (N)          ← 默认落地页
├── ✅ 已处理
├── 📤 我发起的
├── 📨 抄送我的
├── 📝 草稿 (N)              ← v1.1：落库草稿
├── ＋ 发起变更
├── 🗂 模板库
└── 🗺 流程图（只读预览当前模板）
```

> 角标口径：`待我处理` = 我名下 `open` 且未投同意票的任务；`草稿` = 我的草稿；`🔔` = 站内未读通知（与待办分开计数，避免"看到红点却找不到东西"）。

### 3.2 URL 模型（状态进 URL，可分享、可刷新保持）

| 参数 | 取值 | 说明 |
|---|---|---|
| `tab` | `todo` / `done` / `mine` / `cc` / `draft` / `all` | 五列表（v1.1 加草稿），默认 `todo`；`all` 仅管理员可见 |
| `tpl` | `ecn` | 模板库 / 流程图页 |
| `id` / `no` | 实例编号或 id | 打开详情，如 `/ecn?id=ECN-20261026-001`；`no` 是同义别名，**通知落库与企微链接统一用 `/ecn?no=…`**（见 §10.3）；`?no=` / `?id=` **单独出现就必须能直达详情**，不得再要求额外的 `route=detail` |
| `view` | `form` / `flow` / `graph` | 详情内三视图，默认 `form` |
| `q` | 关键字 | 搜索单号 / 料号 / 标题 / 客户 |
| `st` | `doing` / `approved` / `rejected` / `revoked` | 状态筛选 |
| `from` | userid | 发起人筛选（v1.1） |
| `range` | `7d` / `30d` / `90d` / `all` | 时间范围（v1.1，默认 `30d`） |

> 详情页返回时保留原列表的 `tab/q/st/from/range`（用 `history.back()`，不重置筛选）；筛选条件全量进 URL，保证"发链接给别人看到同一屏"。

### 3.3 与旧系统的关系

| 项 | 旧 `/collab` | 新 `/ecn` |
|---|---|---|
| 数据表 | `collab_*` | `ecn_*`（同库不同前缀，互不引用） |
| 页面 | `collab.html` + `pages/collab.js` | `ecn.html` + `pages/ecn.js` |
| 权限 | 流程成员 / 节点成员 | 单据角色（发起人 / 审批人 / 办理人 / 抄送人 / 管理员） |
| 通知 | 4 类（一期） | **7 类事件 / 6 个企微模板**（阻断、逾期复用待办卡片，见 §10.1）+ 站内通知中心（见 §10.2） |
| 复用 | — | **复制管道层**（≈2600 行），不改 collab 代码（见 §15） |
| 迁移 | — | **不迁移**：旧单**永久只读**保留在 `/collab`（不设到期、不删库、不导出后清理），新单只在新系统 |

---

## 4. 页面设计

### 4.1 审批中心（列表）

| 元素 | 规则 |
|---|---|
| 顶部 | 五个 Tab（待我处理 / 已处理 / 我发起的 / 抄送我的 / 草稿）+ 搜索框（单号 / 料号 / 标题 / 客户）+ 高级筛选（**发起人、来源、时间范围、状态**，与 §11.1 同口径）+ 「＋ 发起变更」主按钮；管理员额外有「全部」Tab |
| 卡片（单行） | 左：模板图标 + 标题（`ECN变更 · <料号>`）；中：变更来源标签 + 当前节点（如「待 王建国 审批」）；右：状态胶囊 + 时间（相对：3 分钟前） |
| 状态胶囊（实例级，仅 4 种） | 审批中（蓝）/ 已通过（绿）/ 已拒绝（红）/ 已撤销（灰） |
| 节点级标记（不占实例胶囊） | 已退回（橙，显示为「已退回 N 次」）、待指派（橙，节点 `blocked`）、已关闭（灰，撤销后未走完的节点） |
| 「已处理」口径 | 我投过票 / 填写过（`ecn_actions` 有我）的单，**含仍在途的单**；当前轮到我处理的单仍进「待我处理」 |
| 空态 | 「暂无待处理，去看看 <我发起的>」 |
| 批量 | 一期不做批量审批（ECN 需要逐单看表单，批量是风险）；仅「抄送我的」支持勾选 + 「已阅选中（N）」+「全选本页」 |
| 分页 | 默认 20 条/页；底部「共 N 条 · 每页 20 条 · 第 x/y 页」，上一页 / 下一页，越界自动收敛 |

### 4.2 发起页

1. 选模板（一期只有 1 张卡）→ 右侧显示模板摘要（阶段数 / 节点数 / 审批点数 / 预计时长）。
2. 填表单：5 组字段（申请信息 / 变更内容 / 可行性评估 / 验证结论 / 执行与结案），**只显示发起人可编辑的字段**（`edit_at` 为空的字段），其余折叠为「后续节点填写」。**另有两个"发起参数"（不算字段）**：`客户对接人`（`starter_pick`，必选，决定 `n_cust` / `ap2` 的处理人）和折叠的「时限设置」（统一倍率 + 逐节点覆盖，见 §5.6）。
2.1 **流程参与人（v1.3，折叠区）**：按 3 个阶段列出可调整的 `handle` / `approval` 节点（**排除** 3 个来源入口 `s_eco` / `s_ecr_int` / `s_ecr_sup`，以及由「客户对接人」统一控制的 `n_cust` / `ap2`；共 28 个），每行显示节点名与默认处理人，可逐节点改人。改过的节点在建单时写入 `ecn_nodes.assignees` 快照，**不改模板**；不展开则全部用模板成员。
3. 底部：`提交` / `存草稿` —— **草稿落库**（`ecn_drafts`，v1.1 修订），30 秒自动暂存；草稿**不占编号、不建节点、不通知任何人**，可在「📝 草稿」里续填或删除。
4. 必填校验：前端**逐字段红字提示并滚动定位到第一个错误**，**后端二次校验**（不信任前端）。
5. 提交前**重复发起检查**：同料号 **或** 同 `ecn_no` 存在**在途单**（`status=doing`，不设时间窗）→ 黄色提醒条（"已有 ECN-2026xxxx-002 在途，确认要再发起一单？"），**不阻断**，用户可「仍然发起」。

### 4.3 审批详情页（核心）

```
┌──────────────────────────────────────────────────────────────┐
│ ← 返回    ECN变更 · 伺服电机端盖改型       [审批中]  ⧉ 复制编号 │
│ 发起人 孙一帆 · 商务业务部 · 2026-10-26 10:12 · 模板 v1.0.0    │
├──────────────────────────────────────────────────────────────┤
│ ① 变更可行性评估  ▶ ② 变更有效性验证  ○ ③ 变更执行   （步骤条）│
├──────────────────────────────────────────────────────────────┤
│ 表单信息 │ 审批流程 │ 流程图        ← 三个视图 Tab            │
├──────────────────────────────────────────────────────────────┤
│ 申请信息（只读）                                              │
│   变更来源：客户要求变更（ECO）    变更单号：ECO-2026-0831    │
│   ...                                                         │
│ 可行性评估（王建国 于 10-26 15:03 填写）                       │
│   评估结论：可行   风险等级：中                                │
│ 附件：变更前后对比.pdf · 286KB                                 │
├──────────────────────────────────────────────────────────────┤
│ 流程                                                          │
│  ● 提交申请        孙一帆  10-26 10:12                        │
│  │                                                            │
│  ● 接收客户 ECO    孙一帆  10-26 10:20  「已核对 ECO 原件」    │
│  │                                                            │
│  ● 变更可行性与风险评估  刘旭东  10-26 14:40                  │
│  │                                                            │
│  ◉ 变更是否可行？  会签 · 3 人            审批中              │
│  │   王建国 ✓ 同意  10-26 15:03                                │
│  │   刘旭东 ⏳ 待审批（已 6h，限 24h）                          │
│  │   陈建平 ⏳ 待审批                                          │
│  ...                                                          │
├──────────────────────────────────────────────────────────────┤
│ 评论（3）  [@ 提及] [📎 附件]                                  │
│  ...                                                          │
├──────────────────────────────────────────────────────────────┤
│ [同意] [拒绝] [退回] [加签] [转交] [更多 ▾]   ← 吸底，仅当前处理人│
└──────────────────────────────────────────────────────────────┘
```

| 区域 | 规则 |
|---|---|
| 头部 | 编号可复制；状态胶囊；发起人 + 部门；提交时间；模板版本；右上「⋯ 更多」收纳**生成 PDF / 打印 / 导出 MD / 撤销 / 重新发起**（按状态与角色显隐，不占操作条） |
| 步骤条 | 3 段（阶段）→ 当前阶段高亮；每段显示 `已完成/应完成`；点击切到「流程」并滚动到该阶段首个节点 |
| 表单区 | **按组折叠**；字段右下角标「谁在何时填的」（钉钉同款小灰字）；不可见字段整行不渲染 |
| 审批流程 | 竖向时间轴：节点名 + 处理人 + 状态 + 时间 + 意见 + 附件；当前节点展开，已完节点可折叠；**同 `row` 的评估/更新节点在图上并列，一期按 `row` 顺序逐个办理（见 §5.11）**，时间轴上标「并行组 2/3」以免误以为三人同时收到待办；**未完成节点右侧显示「改派」**（发起人/节点参与人/管理员，§5.9.1） |
| 流程图 | 泳道图（只读、可缩放、可点节点定位到流程里的同一节点） |
| 评论 | 所有参与者可见；支持 **@ 提及（v1.2 一期必做）**、附件；**不可删除**。@ 的范围 = **全部在职企微成员**（通讯录搜索）：本单成员直接 @；**非本单成员被 @ 时自动拉入本单**——写 `ecn_cc(source='mention')`，获得“抄送人”权限（只读 + 评论 + 标记已阅），并写一条 `invite` 动作留痕（谁拉的、什么时候）。被 @ 人收**站内通知（`group_key=cc, kind=mention`）+ 企微**（受 22:00-08:00 免打扰），**不产生待办、不进审批链**。抄送人可移除：**发起人 / 管理员**在详情页「抄送人」卡片点「×」即可（写 `remove_cc` 留痕；已产生的评论与通知保留）。移除后**不再收本单抄送通知**；若他曾办理或评论过，仍按“历史处理人只读”可查看（v1.2 定稿） |
| 字段改动 | 表单底部折叠「字段改动记录（N）」：字段 / 旧值 → 新值 / 谁 / 何时（v1.1）；只读，打印与导出附在审批流程之后 |
| 附件 | 上传 / 删除仅**发起人与当前处理人**；抄送人、历史处理人只读；删除进回收站保留 30 天，可「恢复」并显示剩余天数 |
| 抄送 | 抄送人在头部看到「标记已阅」；已阅后进「抄送我的-已阅」（v1.1） |
| 打印 / PDF | 头部「⋯ 更多 → 生成 PDF / 打印」；PDF 由**服务端**生成（可选 PDF 模板），打印样式隐藏列表栏、按钮、评论输入框；两种输出都必须含「表单 + 审批流程（处理人/时间/意见）+ 附件清单」（v1.1） |
| 操作条 | 只有当前处理人看到；已终态 / 只读角色不渲染（不是置灰） |

### 4.4 操作弹层（五个审批动作 + 撤销 / 改派）

> 口径：**审批动作 5 个**（同意 / 拒绝 / 退回 / 加签 / 转交）+ **评论**；**单据动作 3 个**（撤销 / 重新发起 / 终止）；**人员动作 1 个**（改派，v1.3）。本节列同意 / 拒绝 / 退回 / 加签 / 转交 + 撤销 + 改派共 7 个弹层。

| 动作 | 弹层内容 | 校验 |
|---|---|---|
| **同意** | 意见（选填，默认「同意」）+ 「将推进到：<下一节点>」 | — |
| **拒绝** | 必须填意见（≥5 字）+ 红字提示「拒绝后流程终止，不可恢复」；**抄送对象由模板 `reject.cc` 自动带出，弹层不提供选人** | 意见必填 |
| **退回** | 选择退回目标（发起人 / 上一节点 / 模板白名单内的指定节点）+ 必须填原因 | 目标必须在当前节点**之前**且不是条件节点 |
| **加签** | 选人（通讯录搜索）+ 说明；**只追加为当前节点的知会人**，不改变审批成员、不参与计票、不阻塞推进 | 至少 1 人 |
| **转交** | 选人 + 说明；把**当前待办**转给他人，本人退出该节点 | 不能转给发起人 |
| **撤销**（发起人） | 二次确认；仅当当前节点无人处理过（无票、无办理记录）；不满足时按钮置灰并显示原因 | 已有审批记录则不可撤销（403） |
| **改派**（v1.3，发起人/节点参与人/管理员） | 选人（多选，可加可换）+ 原因必填；列出当前人员与已投票人（已投票者**可勾选，提交时二次确认清票**） | 至少 1 人；原因必填；仅未完成节点（含 `returned`）；`done`/`skipped`/`rejected` 不显示入口；节点参与人不能清他人票 |

### 4.5 移动端

- 顶部：返回 + 单号 + 状态；底部固定 `同意 / 拒绝`（其余收进「更多」）；
- 表单区单列；流程时间轴全宽；步骤条横向可滑；
- 列表卡片改为两行（标题 / 状态 + 当前节点），点击进详情；
- 底部操作抽屉：`同意 / 拒绝` 常驻，`退回 / 加签 / 转交 / 打印` 收进「更多」；发起人视角的 `改派 / 撤销 / 重新发起` 也收在「更多」，不占首屏；
- 附件图片点击全屏预览（双指缩放交给浏览器原生）。

### 4.6 草稿（v1.1）

| 项 | 规则 |
|---|---|
| 存储 | `ecn_drafts`：`owner + template_id` 唯一，只能有 1 份"正在填"的草稿；再次进入发起页自动带出 |
| 触发 | 点「存草稿」立即落库；编辑中每 30 秒静默暂存；离开页面时 `navigator.sendBeacon` best-effort |
| 不产生 | 编号、节点、待办、通知、统计 —— 只有提交时才建单 |
| 列表 | 「📝 草稿」Tab：标题（料号或"未命名草稿"）+ 最后编辑时间 + `继续填写` / `删除` |
| 冲突 | 同一人两端同时填 → 后保存覆盖，`updated_at` 较新者胜；不提示（草稿不是协同场景） |

### 4.7 通知中心（v1.1）

| 项 | 规则 |
|---|---|
| 入口 | 顶栏 🔔 + 未读数；点开右侧抽屉，不整页跳转 |
| 分组 | `待我处理` / `抄送我的` / `结果`（通过、拒绝、退回）三组，按时间倒序 |
| 已读 | 打开详情即已读；抽屉底部「全部已读」；抄送人另有「标记已阅」动作（与已读分开：已阅 = 业务确认，已读 = 看过） |
| 落库 | `ecn_notices`（站内）+ `ecn_notifications`（企微推送幂等），两边独立计数 |
| 跳转 | 每条带 `detail_url`（`/ecn?no=…`）：点条目直接打开该单详情并批量已读，**与企微卡片同一个落地页**（见 §10.3），不另做站内路由 |
| 聚合 | 同日同单同类型合并为一条：「ECN-…001 有 3 条新动态」，条目标题后带「N 条」计数；未读数按合并后的条目算 |
| 不打扰 | 22:00–08:00 只落库不推企微（可配 `ecn_quiet_hours`） |

### 4.8 打印 / PDF（v1.1）

| 项 | 规则 |
|---|---|
| 入口 | 详情页「⋯ 更多」→ `生成 PDF`（弹层内选择模板后生成，返回 `application/pdf` 直接下载）；`打印` 保留为浏览器打印样式，仅作辅助 |
| 模板 | **上传 / 停用在「模板库 → PDF 模板」由管理员统一维护**（v1.2：详情页只负责“选择模板 + 生成”，不再放上传入口，避免同一件事两个入口）。一期支持带 AcroForm 文本域的 PDF，**字段名 = ECN 字段 key**（如 `ecn_no` / `part_no` / `risk_level`），服务端按 key 填充；无表单域的模板按「页眉/底图」处理，数据用内置版式叠加；加密、损坏、扫描件模板在上传时校验并拒绝 |
| 版式（内置） | A4 纵向：页头（公司名 / 审批单标题 / 编号 / 状态）→ 表单分组表 → 审批流程（节点 / 处理人 / 时间 / 意见 / 票 / **改派记录**）→ 附件清单 → 页脚（生成时间 / "本页由系统生成"）；超长自动分页，表头重复；**一期不含「应产出」栏**（`outputs` 只落数据，见 §12） |
| 内容 | 只输出当前可见字段（`hidden_for` 字段不输出）；审批意见全文；附件清单含文件名 / 大小 / 上传人 / 时间 |
| 实现 | **服务端生成，一期必做**；**v1.2 定稿：允许引入 `reportlab`**（纯 Python、wheel 自带 `reportlab.pdfbase.cidfonts` 的 `STSong-Light`，无需手工嵌字体），用它做 A4 版式、自动分页与表格；CJK 字体优先用配置项 `ecn_pdf_font` 指定的 TrueType（`TTFont` 嵌入），未配置则用内置 `UnicodeCIDFont('STSong-Light')`。`requirements.txt` 新增 `reportlab==4.2.5`；不引入 weasyprint（依赖 cairo/gtk，容器里易出问题） |
| 水印 | 已拒绝 / 已撤销的单据在页头打灰色水印「已拒绝」「已撤销」，防止被当有效文件流转 |
| 失败口径 | 模板字段缺失 → 该字段留空并在 PDF 末尾附「未填充字段」清单；生成失败返回中文错误，不返回半截文件 |

---

## 5. 审批引擎

### 5.1 节点类型

| 类型 | 语义 | 待办 | 可执行动作 |
|---|---|---|---|
| `start` | 发起人节点，表单入口 | 无（发起人自己） | 提交 / 存草稿 |
| `approval` | 人工审批，有 `policy` | 有 | 同意 / 拒绝 / 退回 / 加签 / 转交 / 评论 |
| `handle` | 办理（填数据、传附件，提交后推进）；**多人办理时全部提交才推进**（与会签同构，任一未提交则节点仍 `doing`） | 有 | 提交 / 退回 / 转交 / 加签 / 评论 |
| `condition` | 自动分支（读表单字段） | 无 | 引擎自动求值 |
| `end` | 结束 | 无 | — |
| 节点级 `cc[]` | 抄送（不建节点） | 无（进"抄送我的"） | 查看 / 评论 |

### 5.2 多人审批策略

| `policy` | 语义 | 决议规则 | 用于 |
|---|---|---|---|
| `any`（或签） | 任一同意即通过；任一拒绝即拒绝 | 先到先决 | `ap2`、`ap3`（单人判定） |
| `all`（会签） | 全部同意才通过；任一拒绝即拒绝 | 计票 | `ap1`（项目 + 设计 + 品质三方会签） |
| `seq`（依次） | 按 `users` 顺序逐个审批，前一个同意才轮到下一个 | 串行 | 预留（一期模板未用） |

> 加签（v1.1 口径更正）：**一律只作知会**——追加到节点的 `watchers`，不改 `users` / 不建待办 / 不参与计票 / 不阻塞推进；节点时间轴显示「已加签知会：XXX」。
>
> **自审允许**（用户已确认）：发起人本人就是审批人时，**照常给他派待办**，流程里该票标注「发起人本人」；不做自动跳过，也不禁止。会签节点里发起人那一票与其他人一样计票。

### 5.3 条件分支（白名单 DSL）

```
表达式 ::= 条件 (("and" | "or") 条件)*
条件   ::= 字段 op 值
字段   ::= form 里的 key（仅 text / number / money / radio / select / checkbox / multiselect）
op     ::= == | != | > | >= | < | <= | in | not_in | contains
值     ::= 字符串（单引号）| 数字 | true | false
```

- 校验时机：模板加载时**静态校验**（字段存在、类型匹配、运算符合法），不通过 → 跳过该模板并告警；
- 求值时机：进入 `condition` 节点时，对 `branches` 顺序求值，**命中第一个即走**；
- 无命中 → 走 `default_to`；未配置 → 报模板错误并终止（不静默）；
- **不做**：跨字段运算、函数调用、正则、脚本（安全边界）。

ECN 模板里只有 1 个条件节点：`sw_source`（按 `source` 三选一），外加节点的 `skip_when`（如「影响范围不含模具 → 模具评估标记不适用」）。

### 5.4 拒绝与退回

| 场景 | 行为 |
|---|---|
| `ap1` 拒绝（`terminate`） | 实例 `status=rejected`；后续节点全部 `skipped`（灰显「已终止」）；关闭所有待办；抄送发起人与商务 / 采购；发起人可**重新发起** |
| `ap2` 拒绝（`return_to`） | **不终止**（v1.2 定稿）：客户不同意时语义是“再去谈”，不是“这单废了”。节点记 `returned`（不写同意票）；目标节点 `n_cust` 重新 `doing` 并派待办，处理人在弹层里填「补充客户意见」并再提交；`cust_result` 自动写 `disagree`、`rework_count +1`；回到 `ap2` 再判定。**客户对接人由 `n_cust` 的 assignee 决定，不写死商务岗**（见 §5.9） |
| `ap3` 拒绝（NG） | **不终止**：节点状态记 `returned`（**不写同意票**，只写拒绝意见）；`ecn_actions` 保留完整历史；处理人需选处置方式：**① 退回 `n_brief` 说明会重做（默认）**；**② 退回 `n_risk` 可行性与风险评估再评审**（对应流程图"再评审后重新量试"）。目标节点重新 `doing` 并派待办，中间节点重置 `pending`（保留 actions 历史）；`rework_count +1`；流程继续 |
| 办理节点退回 | 允许退回上一节点或发起人（模板 `reject` 未配时默认上一节点） |
| 退回至发起人后重提 | 目标节点为 `apply` 时，**前序已完成节点保持 `done`**（不重置），实例在 `apply` 上记 `return_from = 被退回节点`；发起人补充资料并「保存并重新提交」后，**直接回到 `return_from` 节点重新处理**（`doing`，清空该节点票与意见），不从头重跑、不重批已通过的 `ap1`；重提写一条 `submit`（`detail.target = return_from`） |
| 退回次数 | 不限制，但每次记 `rework_count`，列表显示「已退回 2 次」 |

> **不提供"重开审批"**：要改结论就重新发起一单，原单永久保留（与 v0.61 的结论一致，也符合审计要求）。

### 5.5 转交 / 撤销 / 重新发起

- **转交**：`ecn_tasks.assignee` 改人，写 `transfer` 记录（原处理人 → 新处理人 + 说明），审批记录里显示「孙一帆 将审批转交给 赵磊」。
- **改派（v1.3）与转交的区别**：转交是**处理人自己退出**；改派由**发起人 / 节点参与人 / 管理员**调整节点成员（可加人、可换人、可留原人），不受“不能转给发起人”的限制，见 §5.9.1。
- **撤销**：仅发起人、仅 `status=doing`、**且当前节点无人处理过**（无票、无办理记录）；不满足时接口返回 403「已有审批记录，不能撤销」，前端按钮置灰并显示原因。撤销后 `status=revoked`，所有未完成节点与待办关闭（节点在 UI 上显示「已关闭」，不改写成「不适用」）。
- **管理员终止**：仅管理员，仅 `status=doing`；必须填终止原因（≥5 字）；结果 `status=revoked` + `terminated=1`（终态），当前与后续节点全部作废、待办关闭，通知发起人与当前处理人；与「撤销」共用终态但列表与打印显示「已终止」。
- **重新发起**：复制原单 `form_data` → 新单（新编号）；**新单 `restart_of` 指向原单**，原单记 `restarted_as` 指向新单（双向追溯），原单保持 `rejected/revoked`。

### 5.6 超时提醒

| 档 | 触发 | 动作（v1.2：逐级加人，不替换） |
|---|---|---|
| 临期 | `sla_hours × 0.75` | 企微提醒当前处理人（一次） |
| 逾期 | `sla_hours` | 提醒处理人 + **发起人**（一次） |
| 严重逾期 | `sla_hours × 2` | 提醒处理人 + 发起人 + **管理员**（一次） |

**时限由发起人定（v1.2 定稿）**：模板里的 `sla_hours` 只是**默认值**，发起页有「时限设置」区（默认折叠）：

| 项 | 规则 |
|---|---|
| 统一调整 | 一个倍率 / 基准值（如"按 1.5 倍"或"统一 48h"），一键套到全部未完成节点 |
| 逐节点 | 展开后按 3 个阶段列出节点与默认时限，可单独改（`0.5h ~ 720h`，留空=用模板值） |
| 落库 | 写入 `ecn_nodes.sla_hours`（一单一份快照），**之后改模板不影响在途单** |
| 显示 | 详情页每个节点显示「已用 / 限时」；发起页显示"预计总时长"，让发起人自己权衡 |
| 权限 | 仅发起人可设；提交后不可改（要改就退回重提或重新发起） |

调度器复用现有 `agent/tools/scheduler/`（`interval`，每 5 分钟扫一次）；去重靠 `ecn_notifications` 唯一键（`instance_id + node_key + kind`），**同事件同人只推一次**。

前端同时把档位落成可见标记：列表卡片「临期/逾期/严重逾期 + 已用/限时」、详情时间轴当前节点显示时限；每一档升级各落一条站内通知（同节点同档不重复）。

### 5.7 状态机

**实例**：`draft → doing → approved | rejected | revoked`

**节点**：`pending → doing → done | skipped`，另有 `rejected`（被拒绝的当前节点）、`returned`（被退回）、`blocked`（审批人全部失效，等发起人指派，v1.1）。

**任务**：`open → done | closed`（`closed` 带原因：`instance_terminated / revoked / skipped / transferred`）。

所有状态流转用**单条带条件的 UPDATE**：

```sql
UPDATE ecn_nodes SET status='done', decided_at=?, opinion=?
 WHERE id=? AND status='doing' AND version=?
```

受影响行数 0 → `409 该节点已被处理`，前端 toast + 刷新。

### 5.8 节点跳过

- `skip_when` 命中（如「影响范围不含模具」）→ 节点 `skipped`，卡片灰显「不适用」，**不计入完成度**；
- `optional: true`（送样客户确认）→ 当前处理人可点「标记不需要」，**必须填意见**后节点 `skipped`，并写 `ecn_actions(kind=skip)` 留痕；跳过后直接推进到 `n_ecn`；
- `condition` 未走到的分支 → 分支首节点起整条链路 `skipped`（需要模板显式声明链路，否则只跳过首节点）。

### 5.9 审批人异常与节点改派（v1.1 异常指派 / v1.3 通用改派）

| 场景 | 行为 |
|---|---|
| 模板里的固定成员已离职 / 停用 | **模板仍可加载**（不因一个人废掉整个模板），但进入该节点时校验：`userid` 在通讯录中不存在或 `status≠1` → 视为无效审批人 |
| 节点全部审批人无效 | 节点进 `blocked`（新状态），实例仍 `doing`；给**发起人 + 管理员**发"待指派"通知（与 §10.1 同口径）；详情页顶部黄条「该节点审批人已离职，请指派」+「指派审批人」按钮 |
| 指派动作 | 由**发起人**（或管理员）选 1~N 名在职成员 → 替换该节点 `assignees` + 重建待办 + 写 `assign` 记录（原审批人 → 新审批人 + 原因）；`blocked → doing` |
| 部分无效 | 把无效的那几个剔掉，其余照常计票；若剔除后为空 → 走上一条 |
| **不做** | 不自动转管理员、不自动通过、不自动转直属上级（无组织架构依赖） |
| 发起人 = 审批人 | **允许**，正常派待办，流程标注「发起人本人」；不跳过、不阻断 |
| **客户对接人不写死岗位**（v1.2） | `n_cust`（客户沟通）与 `ap2`（客户是否同意）的处理人用 `assignee.type = "starter_pick"`：**发起时由发起人从通讯录选“客户对接人”**（可以是商务、项目、品质或任何人），写进该节点的 `assignees`；同一人默认同时作为 `ap2` 的判定人。发起页不给默认值，必选；未选不允许提交。若该人离职，按上面的“无效审批人”流程由发起人重指派 |
| **提交后可改派客户对接人**（v1.2） | 发起人 / 管理员在详情页「客户对接人 → 改派」直接换人：只改**未完成**的 `n_cust` / `ap2` 的 `assignees`（已完成的节点不动），写 `assign` 动作留痕（含原因），若该节点正在 `doing` 立刻派待办 + 通知新人。用于对接窗口临时变化，不必退回重提 |

#### 5.9.1 节点人员调整（v1.3，用户已确认）

ECN 是项目制，节点责任人经常不是模板里那个部门的固定成员（如品质代设计做模具评估、项目经理兼办采购）。因此**所有节点**（含 `ap1`/`ap2`/`ap3`）都允许调整人员，但要留痕、可控。

| 项 | 规则 |
|---|---|
| 谁能改 | **发起人**：本单全部未完成节点；**节点参与人**（该节点当前 `assignees`、`watchers`、曾办理过该节点的人）：仅本节点；**管理员**：任意单任意未完成节点 |
| 什么时候 | ① 发起页「流程参与人」折叠区可预改，建单即写入 `ecn_nodes.assignees` 快照；② 提交后在详情页节点上「改派」，可增人 / 换人 / 移除 |
| 已完成节点 | `done` / `skipped` / `rejected` **不可改**；**`returned`（退回待重提）可以改**，改后仍为 `returned`，重提时按新成员派待办 |
| 已投票（v1.3 定稿） | **发起人 / 管理员**可在改派时勾选已投票者，**二次确认后移除并清票**（删除其 `votes` 记录），节点按剩余成员重新计票；**节点参与人（普通处理人）不能清他人票**；清票写 `assign.detail.cleared_votes` 并在时间轴显示「清空 X 的同意票」；或签节点一旦有人同意即已完成，天然不可改 |
| 人数 | 至少 1 人；移除后不能为空，否则提示先补人 |
| 留痕 | **双写**：`ecn_assignments`（`old_users/new_users/reason/actor`，结构化审计）+ `ecn_actions(action='assign', detail={from,to,source,reason})`（时间轴展示「发起人 将 ap1 审批人 王建国 改为 赵磊（原因：…）」） |
| 发起时预改的留痕 | 建单时若 `assignees` 与模板不同，写一条 `ecn_assignments(actor=发起人, reason='发起时指定')`；不写 `ecn_actions`（流程尚未开始），避免时间轴出现「提交前的改派」 |
| 待办 | 被移除者 `ecn_tasks.status='closed'`、`closed_reason='reassigned'`；新加入者 `open`；保留者待办不动 |
| 重新求值 | 改派后按新成员重算：会签看票数、或签看是否有人同意、依次看下一人；**满足推进条件立即推进**（改派本身不制造同意票，但已有票够了必须走）；`blocked` 节点改派后回 `doing` |
| 通知 | 新加入者收待办通知；被移除者收「已从该节点移除」；操作者不是发起人时，发起人收一条知会 |
| 审批独立性 | 审批节点也允许发起人改人（用户已确认），但每次改派都会进时间轴与 PDF，供审计；不做“改派后自动同意” |
| 与「转交」区别 | 转交 = 当前处理人自己把待办交出去、**本人退出**；改派 = 发起人/参与人调整**节点成员**，原处理人可留可去 |

> 与钉钉的差异：钉钉"审批人为空"可配自动通过/转管理员；我们**只做发起人指派**，因为 ECN 的审批人语义是"这个人必须看"，自动通过等于漏审。
>
> 为什么客户对接人不能写死：Excel 只写"业务部基于变更信息与客户沟通"，实际项目里对接客户的可能是项目、品质或老板本人；写死商务岗会让非商务对接的变更卡住。

### 5.10 字段变更留痕（v1.1）

- 每次 `handle` / `approval` 提交时，把 `node_data` 与 `form_data` 做 diff，逐字段写 `ecn_field_changes`（`field_key / old_value / new_value / actor / node_key / created_at`）；
- 附件类字段不写 diff（走 `ecn_files` 的增删事件）；
- 详情页表单底部折叠「字段改动记录（N）」，按时间倒序：`风险等级：低 → 中 · 王建国 · 10-26 15:03`；
- 审计导出（PDF / Markdown）把该表附在审批流程之后，**只读不可删**。

### 5.11 并行组 → 线性执行（v1.2 定稿）

Excel 有 3 处“多条线同时推进”：① 3 个来源入口汇合到「组建评估小组」；② 模具 / 夹治具 / 检具 3 个评估汇合到「受影响文件评估」；③ 模具 / 夹治具 / 检具 / 供应商 4 个更新汇合到「跟进更改事项完成」。

**一期不做真并行**（用户已确认），统一按下面的规则执行：

| 规则 | 说明 |
|---|---|
| 单一当前节点 | 实例任一时刻只有 1 个 `doing` 节点，`ecn_instances.current_node` 保持单值，不需要“多 doing + join 汇聚”语义 |
| 执行顺序 = `row` 升序 | 模板每个节点有 `row`（Excel 行号）；同 `row` 的节点按**节点在 `nodes` 数组中的先后**依次办理 |
| `edges` 只用于画图 | `edges` 决定泳道图连线与分支标签，**不决定执行顺序**；分支只认 `condition` 节点的 `branches` 与节点的 `reject` 配置 |
| 完成度分母 | 阶段完成度按“未 `skipped` 的节点数”算，并行组内未开始的节点算“待开始”，不算超时 |
| 提醒 | 未轮到办理的同组节点**不派待办、不发通知、不计 SLA**，避免三人同时被催 |
| 界面表达 | 时间轴同组节点缩进并列并标「并行组 k/N」；泳道图同组节点同 `row` 横排，用虚线与下一节点相连 |
| 同泳道同 `row` | 横排放不下（如 `n_cust`/`ap2` 都在 biz 且同 row 15，`n_check`/`ap3` 都在 qa 且同 row 21）→ **图上纵向错开半格**，执行顺序仍按 `nodes` 数组顺序。原型用人工偏移行号（16/22）实现，**生产改为布局算法按同 row 分组错位，不要把偏移写进模板 JSON** |

> 真并行留到二期：届时给模板加 `join: "all"`、引擎支持多 `doing`，`edges` 直接作为执行图。现在的表结构（`ecn_nodes` 一节点一行）不需要改。

---

## 6. 数据模型

> **独立库 + 独立根**（v1.3 实现口径，2026-11-19 定）：`~/CowECNFiles/ecn/ecn.db`，与 `/collab` 完全隔离（各自的单实例锁 `ecn.lock`、各自的备份与配额）。表名统一 `ecn_` 前缀，**不引用 `collab_*` 或主库任何表**。SQLite，全部 `TEXT` 存 ISO8601 时间。

```sql
-- 模板（文件为准，库里存解析结果与校验状态，便于列表与版本）
CREATE TABLE ecn_templates (
    id            TEXT PRIMARY KEY,          -- ecn
    name          TEXT NOT NULL,
    version       TEXT NOT NULL,             -- 1.0.0
    category      TEXT DEFAULT '',
    summary       TEXT DEFAULT '',
    stage_count   INTEGER DEFAULT 0,
    lane_count    INTEGER DEFAULT 0,
    node_count    INTEGER DEFAULT 0,
    approval_count INTEGER DEFAULT 0,
    field_count   INTEGER DEFAULT 0,
    schema_json   TEXT NOT NULL,             -- 模板原文（快照）
    file_mtime    REAL DEFAULT 0,
    enabled       INTEGER DEFAULT 1,
    updated_at    TEXT NOT NULL
);

-- PDF 模板（v1.1：管理员上传、发起/审批人选择；字段名 = ECN 字段 key）
CREATE TABLE ecn_pdf_templates (
    id            TEXT PRIMARY KEY,          -- uuid
    name          TEXT NOT NULL,             -- 显示名，如「A4 竖版 · 客户版」
    file_id       TEXT NOT NULL,             -- 指向 ecn_files（模板原件，只读）
    field_map     TEXT NOT NULL DEFAULT '{}',-- JSON：{ecn_field_key: pdf_field_name}
    is_default    INTEGER DEFAULT 0,
    enabled       INTEGER DEFAULT 1,
    uploaded_by   TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- 实例（一张单）
CREATE TABLE ecn_instances (
    id            TEXT PRIMARY KEY,          -- uuid
    no            TEXT UNIQUE NOT NULL,      -- ECN-20261026-001
    template_id   TEXT NOT NULL,
    template_version TEXT NOT NULL,          -- 发起时的版本快照
    title         TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'doing', -- draft|doing|approved|rejected|revoked
    form_data     TEXT NOT NULL DEFAULT '{}',-- JSON：{field_key: value}
    starter       TEXT NOT NULL,             -- userid
    starter_dept  TEXT DEFAULT '',
    source        TEXT DEFAULT '',           -- eco|ecr_internal|ecr_supplier
    current_node  TEXT DEFAULT '',           -- 当前节点 key（多分支时取第一个 doing）
    stage_seq     INTEGER DEFAULT 1,
    rework_count  INTEGER DEFAULT 0,
    restart_of    TEXT DEFAULT '',           -- 重新发起时指向原单 no
    restarted_as  TEXT DEFAULT '',           -- 被重新发起后指向新单 no（双向追溯）
    terminated    INTEGER DEFAULT 0,         -- 管理员终止标记（status=revoked 且 terminated=1 显示「已终止」）
    finished_at   TEXT DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    version       INTEGER DEFAULT 1
);
CREATE INDEX idx_ecn_inst_status ON ecn_instances(status, updated_at DESC);
CREATE INDEX idx_ecn_inst_starter ON ecn_instances(starter, created_at DESC);

-- 节点实例（模板节点 × 本单）
CREATE TABLE ecn_nodes (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    node_key      TEXT NOT NULL,
    type          TEXT NOT NULL,             -- start|approval|handle|condition|end
    title         TEXT NOT NULL,
    stage_key     TEXT DEFAULT '',
    lane          TEXT DEFAULT '',
    row_index     INTEGER DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'pending', -- pending|doing|blocked|done|skipped|rejected|returned
    policy        TEXT DEFAULT '',           -- all|any|seq
    assignees     TEXT DEFAULT '[]',         -- JSON 数组：本节点审批/办理人（不含加签）
    watchers      TEXT DEFAULT '[]',         -- JSON 数组：加签知会人（不计票、不派待办）
    decided_by    TEXT DEFAULT '',
    opinion       TEXT DEFAULT '',
    node_data     TEXT DEFAULT '{}',         -- 本节点填的字段（覆盖到 form_data）
    started_at    TEXT DEFAULT '',
    decided_at    TEXT DEFAULT '',
    sla_hours     INTEGER DEFAULT 0,
    remind_stage  INTEGER DEFAULT 0,
    rework_count  INTEGER DEFAULT 0,
    UNIQUE(instance_id, node_key)
);
CREATE INDEX idx_ecn_nodes_inst ON ecn_nodes(instance_id, row_index);

-- 待办（一人一节点一条；会签时多人多条）
CREATE TABLE ecn_tasks (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    node_id       TEXT NOT NULL,
    userid        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open', -- open|done|closed
    closed_reason TEXT DEFAULT '',             -- reject|return|revoke|terminate|reassigned（改派移除）
    created_at    TEXT NOT NULL,
    handled_at    TEXT DEFAULT '',
    UNIQUE(node_id, userid)
);
CREATE INDEX idx_ecn_tasks_user ON ecn_tasks(userid, status, created_at DESC);

-- 审批动作流水（同意/拒绝/退回/加签/转交/撤销/评论…，不可删改）
CREATE TABLE ecn_actions (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    node_key      TEXT NOT NULL,
    action        TEXT NOT NULL,             -- agree|reject|return|add_sign|transfer|revoke|submit|restart|comment|invite|remove_cc|assign|skip|terminate|finish
    actor         TEXT NOT NULL,
    target        TEXT DEFAULT '',           -- 转交/加签对象、退回目标
    opinion       TEXT DEFAULT '',
    detail        TEXT DEFAULT '{}',
    created_at    TEXT NOT NULL
);
CREATE INDEX idx_ecn_actions_inst ON ecn_actions(instance_id, created_at);

-- 抄送（source 区分：模板/发起时加的抄送 vs 评论 @ 拉进来的人）
CREATE TABLE ecn_cc (
    instance_id   TEXT NOT NULL,
    userid        TEXT NOT NULL,
    node_key      TEXT DEFAULT '',
    source        TEXT DEFAULT 'cc',         -- cc|node|mention（v1.2）
    read_at       TEXT DEFAULT '',
    created_at    TEXT NOT NULL,
    PRIMARY KEY(instance_id, userid)
);

-- 评论（与审批动作分开：评论不推进流程）
CREATE TABLE ecn_comments (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    node_key      TEXT DEFAULT '',
    author        TEXT NOT NULL,
    body          TEXT NOT NULL,
    mentions      TEXT DEFAULT '[]',
    files         TEXT DEFAULT '[]',
    created_at    TEXT NOT NULL
);

-- 附件（挂在实例或节点上）
CREATE TABLE ecn_files (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    node_key      TEXT DEFAULT '',
    field_key     TEXT DEFAULT '',
    name          TEXT NOT NULL,
    path          TEXT NOT NULL,
    size          INTEGER DEFAULT 0,
    mime          TEXT DEFAULT '',
    uploader      TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- 事件（列表页 / 详情页时间轴用；与 actions 区别：含系统事件）
CREATE TABLE ecn_events (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    action        TEXT NOT NULL,             -- instance.create|node.enter|node.done|node.reject|...
    node_key      TEXT DEFAULT '',
    actor         TEXT DEFAULT '',
    detail        TEXT DEFAULT '{}',
    created_at    TEXT NOT NULL
);

-- 通知幂等
CREATE TABLE ecn_notifications (
    instance_id   TEXT NOT NULL,
    node_key      TEXT DEFAULT '',
    kind          TEXT NOT NULL,             -- 7 类事件：todo|cc|approved|rejected|returned|overdue|mention；blocked 归 todo（复用待办模板）
    userid        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY(instance_id, node_key, kind, userid)
);

-- 编号序列
CREATE TABLE ecn_seq (
    day           TEXT PRIMARY KEY,          -- 20261026
    seq           INTEGER NOT NULL DEFAULT 0
);

-- 草稿（v1.1）：不占编号、不建节点
CREATE TABLE ecn_drafts (
    id            TEXT PRIMARY KEY,
    owner         TEXT NOT NULL,
    template_id   TEXT NOT NULL,
    form_data     TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE(owner, template_id)
);

-- 字段变更留痕（v1.1）
CREATE TABLE ecn_field_changes (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    node_key      TEXT DEFAULT '',
    field_key     TEXT NOT NULL,
    old_value     TEXT DEFAULT '',
    new_value     TEXT DEFAULT '',
    actor         TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE INDEX idx_ecn_fc_inst ON ecn_field_changes(instance_id, created_at);

-- 站内通知中心（v1.1；与 ecn_notifications 的"企微推送幂等"分工）
CREATE TABLE ecn_notices (
    id            TEXT PRIMARY KEY,
    userid        TEXT NOT NULL,
    instance_id   TEXT DEFAULT '',
    group_key     TEXT NOT NULL,             -- todo|cc|result
    kind          TEXT NOT NULL,             -- assigned|cc|approved|rejected|returned|blocked|comment|mention
    title         TEXT NOT NULL,
    body          TEXT DEFAULT '',
    detail_url    TEXT DEFAULT '',           -- v1.2：站内/企微共用同一落地页（/ecn?no=…）
    read_at       TEXT DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX idx_ecn_notices_user ON ecn_notices(userid, read_at, created_at DESC);

-- 改派记录（v1.1 审批人离职指派；v1.3 扩展为任意未完成节点改派）
CREATE TABLE ecn_assignments (
    id            TEXT PRIMARY KEY,
    instance_id   TEXT NOT NULL,
    node_key      TEXT NOT NULL,
    old_users     TEXT DEFAULT '[]',
    new_users     TEXT NOT NULL,
    reason        TEXT DEFAULT '',
    actor         TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
```

**v1.1 字段增补**（ALTER，不重建表）：

```sql
ALTER TABLE ecn_instances ADD COLUMN due_at TEXT DEFAULT '';            -- 整单时限＝未完成节点最晚截止，推进时重算
ALTER TABLE ecn_instances ADD COLUMN priority TEXT DEFAULT 'normal';    -- normal|urgent（预留，一期不写不读）
ALTER TABLE ecn_instances ADD COLUMN last_reminded_stage INTEGER DEFAULT 0;  -- 预留，一期用 nodes.remind_stage
ALTER TABLE ecn_tasks     ADD COLUMN due_at TEXT DEFAULT '';            -- 当前节点截止时间快照，待办排序用
ALTER TABLE ecn_tasks     ADD COLUMN remind_stage INTEGER DEFAULT 0;    -- 预留，一期用 nodes.remind_stage
ALTER TABLE ecn_files     ADD COLUMN sha256 TEXT DEFAULT '';            -- 同单内秒传
ALTER TABLE ecn_files     ADD COLUMN trashed_at TEXT DEFAULT '';        -- 回收站 30 天
ALTER TABLE ecn_files     ADD COLUMN preview_kind TEXT DEFAULT '';      -- image|pdf|text|''
ALTER TABLE ecn_actions   ADD COLUMN visibility TEXT DEFAULT 'all';     -- all|approvers（预留，一期不做内部意见）
```
>
> **读写口径**：`due_at`（实例/任务）、`remind_stage`（节点）、`sha256/trashed_at/preview_kind` 一期**实际使用**；`priority`、`last_reminded_stage`、`tasks.remind_stage`、`visibility` 仅**预留字段**（建表即加，避免上线后 ALTER），一期代码不写不读，接口也不暴露。

**编号生成**（同事务）：

```sql
INSERT INTO ecn_seq(day, seq) VALUES(?, 1)
ON CONFLICT(day) DO UPDATE SET seq = seq + 1
RETURNING seq;
```

---

## 7. 权限模型

| 角色 | 判定 | 可见 | 可写 |
|---|---|---|---|
| 管理员 | `session_` 前缀（复用 `_is_admin_user()`） | 全部单据 | 终止 / **改派（任意单任意未完成节点）** / 看全部字段 |
| 发起人 | `instances.starter` | 自己的单 | 撤销（未处理时）、重新发起、评论、**改派本单全部未完成节点**（v1.3） |
| 当前处理人 | `ecn_tasks.userid = 我 AND status='open'` | 该单 | 同意 / 拒绝 / 退回 / 加签 / 转交 + 本节点字段 + **改派本节点**（v1.3） |
| 历史处理人 | 有 `ecn_actions` 记录 | 该单（只读） | 评论 |
| 抄送人 | `ecn_cc` | 该单（按 `edit_at` 只读） | 评论 / **标记已阅** |
| 被 @ 拉入的人（v1.2） | `ecn_cc.source='mention'` | 该单（只读） | 评论 / **标记已阅**（与抄送人同权；由评论 @ 自动产生，可被移除） |
| 发起人（正常 + 异常） | 我是发起人，且节点未完成 | 该单 | **改派 / 指派**（v1.3：本单全部未完成节点，含审批节点；已投票者默认保留，移除需二次确认清票；见 §5.9.1） |
| 其他人 | — | **404**（不暴露存在性） | — |

**字段级可见性**：字段默认全可见；模板可给字段加 `hidden_for: ["starter"]`（如客户回执金额对发起人隐藏）。一期 ECN 模板未用，接口预留。

**两条硬规则**（v1.1）：

1. **能看见 ≠ 能审批**：抄送人、历史处理人、其他审批人都看不到操作条；按钮由后端 `actions[]` 下发，前端不自行推断。
2. **发起人的额外权限仅限「改派」**（v1.3）：可调整本单**未完成节点**的人员（含审批节点），但不能替审、不能撤回别人的待办、不能让任何人自动通过；每次改派写 `assign` 留痕并进时间轴与 PDF。

---

## 8. API 设计

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/ecn/templates` | 模板列表（摘要 + 计数），一期恰 1 项 |
| GET | `/api/ecn/templates/<id>` | 模板全量（含 form / nodes / edges），前端预览与发起用 |
| POST | `/api/ecn/instances` | 发起：`{template_id, form_data}` → 返回 `{id, no}`；同事务建实例、节点、首个待办、事件 |
| GET | `/api/ecn/instances?tab=todo&q=&st=&from=&range=&page=&size=` | 五列表统一查询（`tab` 决定 where 条件；v1.1 增 `from/range/size`，默认 20/页） |
| GET | `/api/ecn/instances/<id>` | 详情：实例 + 节点 + 动作 + 评论 + 附件 + 抄送 + 字段改动 + 我的可执行动作 |
| GET | `/api/ecn/instances/<id>/changes` | 字段改动记录（分页；详情页折叠区懒加载） |
| GET | `/api/ecn/instances/<id>/check-dup?part_no=&ecn_no=` | 重复发起检查（返回在途单摘要，供发起页黄条） |
| POST | `/api/ecn/drafts` | 存草稿：`{template_id, form_data}` → 覆盖本人同模板草稿 |
| GET | `/api/ecn/drafts` | 我的草稿列表 |
| DELETE | `/api/ecn/drafts/<id>` | 删除草稿 |
| POST | `/api/ecn/instances/<id>/agree` | `{opinion}`；会签按 `policy` 计票，全票通过才推进 |
| POST | `/api/ecn/instances/<id>/reject` | `{opinion}` 必填；按模板 `reject` 终止或退回 |
| POST | `/api/ecn/instances/<id>/return` | `{target_node, opinion}` 必填 |
| POST | `/api/ecn/instances/<id>/add-sign` | `{users[], opinion}` |
| POST | `/api/ecn/instances/<id>/transfer` | `{to, opinion}` |
| POST | `/api/ecn/instances/<id>/revoke` | 发起人撤销（当前节点无人处理过） |
| POST | `/api/ecn/instances/<id>/restart` | 复制表单生成新单（新单 `restart_of=原单`，原单 `restarted_as=新单`） |
| POST | `/api/ecn/instances/<id>/terminate` | **管理员**终止 `{reason}` 必填；`status=revoked` + `terminated=1`，关闭待办并通知 |
| POST | `/api/ecn/instances/<id>/assign` | **v1.1**：审批人失效时由发起人指派 `{node_key, users[], reason}`；**v1.3 扩展为通用改派**：任意未完成节点，发起人 / 该节点参与人 / 管理员可调；已投票者默认保留，移除需二次确认清票（仅发起人/管理员）（§5.9.1） |
| POST | `/api/ecn/instances/<id>/cc-read` | **v1.1**：抄送人「标记已阅」；打开详情时由后端按 `instance_id` 批量自动已读，也走本接口 |
| POST | `/api/ecn/cc-read/batch` | **v1.1**：「抄送我的」勾选批量已阅 `{instance_ids[]}`（≤200 条），只处理本人 `ecn_cc`，返回 `{updated, skipped}`；**仅抄送已阅可批量，审批动作不提供批量接口** |
| GET | `/api/ecn/instances/<id>/export?format=pdf\|md&template_id=` | **v1.1 起一期支持 PDF**：服务端生成审批单，`template_id` 选择 PDF 模板（缺省用内置 A4 版式）；`format=md` 为纯文本兜底 |
| GET | `/api/ecn/pdf-templates` | PDF 模板列表（含默认模板标记） |
| POST | `/api/ecn/pdf-templates` | **管理员**上传 PDF 模板（multipart：`file` + `name` + `field_map`）；校验 PDF 结构与字段映射 |
| DELETE | `/api/ecn/pdf-templates/<id>` | 停用 / 删除模板（已生成的 PDF 不受影响） |
| POST | `/api/ecn/instances/<id>/comments` | 评论（可带 `mentions` / `files`） |
| GET | `/api/ecn/notices?group=&unread=` | **v1.1**：站内通知列表（分页）；每条返回 `{id, group_key, kind, title, body, detail_url, instance_id, read_at, created_at}`，前端按 `detail_url` 跳转（与企微卡片同一落地页） |
| POST | `/api/ecn/notices/read` | **v1.1**：`{ids[]}` 或 `{all:true}` 标记已读 |
| POST | `/api/ecn/files` | 上传附件（multipart：`no` + `file` + 可选 `field`）；≤50MB / 单文件、单量 500MB（含回收站）；**节点由服务端按当前节点决定** |
| GET | `/api/ecn/files?no=&trash=0\|1` | 附件列表；`trash=1` 为回收站（附 `trashed_at` + 剩余天数，仅发起人与当前处理人可见），顺带惰性清理过期项 |
| GET | `/api/ecn/file?id=&mode=inline\|download` | 预览（图片 / PDF / 文本内联）或下载，均校验单据可见性；已删除 → 404 |
| DELETE | `/api/ecn/file?id=` | 删除附件（进回收站 30 天，字节保留并仍计入配额） |
| POST | `/api/ecn/file/restore` | `{id}` 从回收站恢复（校验未过期、单据权限、单量 500MB 上限） |

约定：
- **实现说明（2026-11-19）**：全部端点统一用**扁平路径 + 查询参数**（如 `/api/ecn/add-sign`、`/api/ecn/transfer`、`/api/ecn/restart`、`/api/ecn/terminate`、`/api/ecn/cc-read/batch`、`/api/ecn/drafts`、`/api/ecn/comments`、`/api/ecn/changes`、`/api/ecn/check-dup`、`/api/ecn/export?format=md\|pdf`、`/api/ecn/pdf-templates`），不采用 RESTful 子路径；
- 所有写接口**必须带** `version`（实例或节点当前版本），冲突返回 `409`；
- 错误统一 `{code, message}`，中文文案，**不暴露英文枚举**；
- 列表接口返回 `actions: ["agree","reject",...]`，前端按此渲染按钮，**不自己推断权限**；
- 节点 `requires: ["attachment"]` 校验「该节点未删除附件 ≥1」，`form:<key>` 校验合并后的表单值（字段编辑已上线）；
- **已知限制**：模板 `skip_when` 目前是中文散文，引擎**不求值**（11 个条件节点一律执行）；改为结构化 DSL 后才会生效，见开发计划 §0.0。

---

## 9. 第一个模板：ECN 变更

> 文件：`agent/ecn_approval/templates/ecn.json`（`schema_version=2`）
> 来源：`C:\Users\揽盛\Desktop\ECN\工程变更流程图-详细版本.xlsx`（sheet `ECN`）

### 9.1 从 Excel 读到的事实

| 维度 | Excel | 模板落地 |
|---|---|---|
| 阶段 | 3 段（可行性评估 / 有效性验证 / 执行） | 一致，标题简化为 8 字内 |
| 泳道 | 8 列（商务业务 / 研发设计 / 项目 / 质量 / 商务采购 / 制造 / 工模 / PMC） | **8 列全保留**，含未使用的「工模」列 |
| 节点 | 48 个图形 = 33 个作业 + 3 个菱形 + 4 个 YES/NO + 3 个条件标签 + 4 个注记 | **36 个引擎节点**（33 作业 − 3 个驳回沟通 + 3 审批 + 发起/条件/结束） |
| 判断 | 3 处（可行且风险可控 / 客户是否同意 / 量试是否合格） | 3 个 `approval` 节点 |
| 责任单位 | K 列（含"商务 PMC""制造+项目+品质"多单位） | 节点 `lane` = 主责单位；多单位写在 `assignee.users` |
| 输出 | M 列（《工程变更评估表》《PCN》、检验记录…） | 节点 `outputs`：**只落数据，一期前端不展示**（「应产出」checklist 二期再做，见 §12） |
| 跟进人员 | N 列（稽查/跟进人员，22 行有值） | **不建模**：视为线下稽查，模板/原型/打印均不体现（v1.2 定稿，见 §9.5 #10） |
| 输入/作业 | J 列长文本 | 节点 `instr`（精简为 1~2 句，原文保留在 Excel） |

### 9.2 36 个节点

| # | key | 类型 | 节点 | 阶段 | 泳道 | 处理人 | SLA |
|---|---|---|---|---|---|---|---|
| 1 | `apply` | start | 发起工程变更申请 | 1 | 项目 | 发起人 | — |
| 2 | `sw_source` | condition | 按变更来源分流 | 1 | 项目 | 系统 | — |
| 3 | `s_eco` | handle | 接收客户变更指令 ECO | 1 | 商务业务 | 商务主管 | 8h |
| 4 | `s_ecr_int` | handle | 接收内部变更需求 ECR（新品导入 / 量产改良） | 1 | 项目 | 项目经理 | 8h |
| 5 | `s_ecr_sup` | handle | 接收供应商变更请求 ECR | 1 | 商务采购 | 采购主管 | 8h |
| 6 | `n_group` | handle | 组建评估小组 · 编制 ECN 编号 | 1 | 项目 | 项目经理 | 8h |
| 7 | `n_apply_doc` | handle | 书面提出变更评估需求 | 1 | 项目 | 项目经理 | 8h |
| 8 | `n_risk` | handle | 变更可行性与风险评估（PFMEA 由工艺牵头，适宜时） | 1 | 研发设计 | 设计主管 | 24h |
| 9 | `ap1` | **approval** | 变更是否可行且风险可控？ | 1 | 项目 | 项目+设计+品质 **会签** | 24h |
| 10 | `n_mat` | handle | 受影响物料统计与处置检讨 | 1 | PMC | PMC 主管 | 24h |
| 11 | `n_mold` | handle | 受影响模具评估 | 1 | 研发设计 | 设计主管 | 16h |
| 12 | `n_fix` | handle | 受影响夹治具评估 | 1 | 项目 | 项目经理 | 16h |
| 13 | `n_gauge` | handle | 受影响检具评估 | 1 | 质量 | 品质主管 | 16h |
| 14 | `n_doc` | handle | 受影响文件评估 | 1 | 项目 | 项目+品质 | 16h |
| 15 | `n_cost` | handle | 费用评估 | 1 | 项目 | 项目经理 | 16h |
| 16 | `n_level` | handle | 确定变更等级 | 1 | 项目 | 项目经理 | 8h |
| 17 | `n_cust` | handle | 客户沟通（内容 / 费用 / 等级） | 2 | 商务业务 | **客户对接人**（发起时指定） | 48h |
| 18 | `ap2` | **approval** | 客户是否同意变更？ | 2 | 商务业务 | **客户对接人** 或签 | 24h |
| 19 | `n_brief` | handle | 召开变更说明会 · 量试需求说明 | 2 | 项目 | 项目经理 | 24h |
| 20 | `n_upd_mold` | handle | 受影响模具更新 | 2 | 研发设计 | 设计+工模 | 72h |
| 21 | `n_upd_fix` | handle | 夹治具与作业指导文件更新 | 2 | 项目 | 项目经理 | 72h |
| 22 | `n_upd_gauge` | handle | 检具与检验指导文件更新 | 2 | 质量 | 品质主管 | 72h |
| 23 | `n_upd_sup` | handle | 供应商变更跟踪与量试物料采购 | 2 | 商务采购 | 采购主管 | 72h |
| 24 | `n_follow` | handle | 跟进更改事项完成 | 2 | 项目 | 项目经理 | 16h |
| 25 | `n_wo` | handle | 排配量试生产工令 | 2 | PMC | PMC 主管 | 8h |
| 26 | `n_trial` | handle | 执行量试生产 | 2 | 制造 | 制造主管 | 48h |
| 27 | `n_check` | handle | 变更实施检查 · 量试品质追踪 | 2 | 质量 | 品质主管 | 24h |
| 28 | `ap3` | **approval** | 量试是否合格？ | 2 | 质量 | 品质主管 **或签** | 24h |
| 29 | `n_sample` | handle | 送样客户确认（可选） | 2 | 商务业务 | 商务主管 | 72h |
| 30 | `n_ecn` | handle | 发布正式工程变更通知 ECN | 3 | 项目 | 项目经理 | 8h |
| 31 | `n_sup_mat` | handle | 供应商处物料处理与新料采购 | 3 | 商务采购 | 采购主管 | 48h |
| 32 | `n_pmc_mat` | handle | 物料处理与切换时间确定 | 3 | PMC | PMC 主管 | 24h |
| 33 | `n_switch` | handle | 在线执行切换 | 3 | 制造 | 制造主管 | 24h |
| 34 | `n_qc` | handle | 切换品质管理与追溯记录 | 3 | 质量 | 品质主管 | 24h |
| 35 | `n_close` | handle | 变更执行追踪至结案 | 3 | 项目 | 项目经理 | 72h |
| 36 | `end` | end | 流程结束 | 3 | 项目 | — | — |

### 9.3 三个审批点（与 Excel 的菱形一一对应）

| 审批点 | Excel 判断 | 审批人 | 策略 | 同意 | 驳回 |
|---|---|---|---|---|---|
| `ap1` | 可行且风险可控？ | 项目 + 设计 + 品质 | **会签**（全同意） | 物料统计 → 评估四件套 | **终止**（`terminate`），表单保留，可重新发起 |
| `ap2` | 客户是否同意？ | 客户对接人（发起时指定） | 或签 | 召开说明会 | **退回**「客户沟通」补充意见（`return_to: n_cust`），不终止；`cust_result` 记 `disagree`，`rework_count+1` |
| `ap3` | 量试是否合格？ | 品质主管 | 或签 | 送样客户确认 → 发布 ECN | **退回**「变更说明会」重做（模板 `reject.target = n_brief`，默认）；处理人也可选「退至风险评估再评审」（`n_risk`，见 §5.4），不终止 |

> 三个审批点的共同点：**必须填结论**（同意也可填意见）；驳回**必须填原因**；审批人由模板固定成员指定，发起人不可改。

### 9.4 表单字段（28 个，5 组，**以模板 JSON 为准**）

> v1.2 定稿：一期就是 **28 个字段**。Excel 里要求的《工程变更评估表》《会议记录》《ECN》《检验记录》等**交付物不建字段**，由处理人在节点上作为**附件**上传（每节点可多附件，走 §4.3 的附件权限与回收站），打印/导出时进「附件清单」。

| 组 | 数 | 字段 key | 必填 | 谁可编辑（`edit_at`） |
|---|---|---|---|---|
| 申请信息 `g_base` | 7 | `source` / `ecn_no` / `partner` / `part_no` / `part_name` / `change_kind` / `expect_date` | 来源、单号、料号、类别、日期 | 发起人 |
| 变更内容 `g_content` | 5 | `before` / `after` / `reason` / `impact` / `attach_before` | 前 3 项 + 影响范围 | 发起人 |
| 可行性评估 `g_eval` | 7 | `feasible` / `risk_level` / `risk_action` / `fmea` / `mat_table` / `cost_table` / `level` | `feasible`、`risk_level`、`level`、`mat_table`、`cost_table`；`risk_action` 条件必填 | `ap1` / `n_mat` / `n_cost` / `n_level` |
| 验证结论 `g_verify` | 5 | `trial_qty` / `trial_result` / `trial_report` / `cust_result` / `cust_reply` | `trial_qty`、`trial_result`、`cust_result` | `n_trial` / `ap2` / `ap3` |
| 执行与结案 `g_exec` | 4 | `switch_date` / `first_wo` / `trace_info` / `close_note` | `switch_date`、`first_wo`、`trace_info`、`close_note` | `n_pmc_mat` / `n_qc` / `n_close` |

**变更来源 4 个值（v1.2 按 Excel J4）**：

| 值 | 含义 | 承接方（Excel K4） | 入口节点 |
|---|---|---|---|
| `eco` | 客户要求的变更，承接客户 ECO 指令 | 商务业务 | `s_eco` |
| `ecr_supplier` | 供应商主动提出的变更请求 | 商务采购 | `s_ecr_sup` |
| `ecr_new` | 新产品（料）导入阶段提出 | 项目 | `s_ecr_int` |
| `ecr_improve` | 量产段及内部改进需求提出 | 责任部门提出、**项目承接** | `s_ecr_int` |

> 4 类来源**只影响列表标签、统计与通知对象**，流程仍 3 个入口（与 Excel 图一致）；`ecr_new` / `ecr_improve` 共用 `s_ecr_int`，处理人固定项目经理（v1.2 定稿）。

**节点必填（`requires`）与表单字段的关系**：模板每个节点声明 `requires`，引擎只校验“本节点这次要交的东西”——`form:<key>` 指表单字段，`attachment` 指“至少 1 个附件”。一期 ECN 的对应关系：`n_risk`/`n_apply_doc`/`n_follow`/`n_check`/`n_ecn` 要求附件；`n_mat`/`n_cost`/`n_level`/`n_trial`/`n_pmc_mat`/`n_qc`/`n_close` 要求对应字段。

> 附件与节点的关系：**附件挂在「实例 + 节点」上**（`ecn_files.node_key`）。上传自动归到**上传时所在的当前节点**，详情页附件卡与办理弹层都能传（v1.2 定稿：不强制在弹层里传，详情页随时传也算本节点）。提交时按 `requires: ["attachment"]` 校验「该节点下未删除的附件 ≥1」；详情页附件区同时可查/删/从回收站恢复。
>
> **节点交付物区**：原型弹层里那些「交付物 ·」开头的输入（会议记录、ECN 文件、工令号、检验记录、旧料处置结果等）**不是表单字段**，不计入 28 个，落 `ecn_nodes.node_data`（附件落 `ecn_files`）；打印/导出时进「附件清单」与「交付物」两栏（**交付物 = 实际填/传的内容；`outputs` 是“应产出”清单，一期不打印**，见 §12）。

**影响范围 → 自动跳过**（与模板 `skip_when` 一致，引擎只认这一份）：

| 影响范围未勾选 | 跳过节点 | 不跳过的原因 |
|---|---|---|
| 模具 `mold` | `n_mold`、`n_upd_mold` | — |
| 夹治具 `fixture` | `n_fix`；`n_upd_fix` 仅当**同时**未勾「作业/检验文件」才跳 | 夹治具更新与作业指导文件更新合并在 `n_upd_fix` 一个节点 |
| 检具 `gauge` | `n_gauge`；`n_upd_gauge` 仅当**同时**未勾「作业/检验文件」才跳 | 同上，检验指导文件合并在此节点 |
| 物料 `material` | `n_upd_sup`、`n_sup_mat` | `n_mat`（统计）与 `n_pmc_mat`（切换时间 / 首批工令）**始终执行**；v1.2 已确认：**即使没有旧料，也要由 PMC 确认一次**（旧料处置填「无」，仍要给切换时间与首批工令） |
| 作业/检验文件 `doc` | **不跳过 `n_doc`** | Excel 要求“项目与品质应评审文件是否受影响”，这是一次判断动作；确实不影响时填「不适用」意见后提交即可 |

**字段校验规则（前后端同源，后端为准）**：

| 字段 | 规则 | 触发点 |
|---|---|---|
| `ecn_no` | 必填，长度 3~40，允许字母数字与 `-_/` | 提交 |
| `part_no` | 必填，长度 2~40 | 提交 |
| `expect_date` | 必填，**不得早于今天** | 提交 |
| `before` / `after` / `reason` | 必填，各 ≥5 字 | 提交 |
| `change_kind` / `impact` | 至少选 1 项 | 提交 |
| `risk_action` | **条件必填**：`risk_level == 'high'` 时必填 | `ap1` 提交 |
| `feasible == 'no'` | 必须填拒绝原因（走 `ap1` 驳回，不单独设字段） | `ap1` |
| `cost_table.amount` | 每行 > 0，最多 20 行 | `n_cost` 提交 |
| `mat_table.qty` | 每行 > 0，最多 20 行，`stock+wip+transit` 可小于 qty（允许缺口，不强制）；类别/料号/处置方式非空 | `n_mat` 提交 |
| `trial_qty` | > 0 且 ≤ 10000 | `n_trial` 提交 |
| `cust_result` | `ap2` 同意时必须非空（驳回时后端自动写 `disagree`） | `ap2` |
| 附件 | 单文件 ≤ 50MB，单量 ≤ 500MB（含回收站，30 天后清理），扩展名白名单（含 `.dwg` / `.step`）；附件盘余量低于 10% 拒绝上传 | 上传 |

> 校验失败统一返回 `400 {code:'FIELD_INVALID', field:'risk_action', message:'风险等级为高时必须填写风险控制对策'}`，前端按 `field` 定位并红字提示。

### 9.5 与 Excel 的 9 处有意差异

| # | Excel | 模板 | 理由 |
|---|---|---|---|
| 1 | 4 类来源（客户 / 供应商 / 新品导入 / 量产内部改进）+ 3 个入口节点并列 | 来源拆成 4 个值（`eco` / `ecr_supplier` / `ecr_new` / `ecr_improve`），用 1 个 `condition` 分流到 3 个入口：新品导入与量产改良**共用 `s_ecr_int`**（承接人固定项目经理），未走的 2 个入口 `skipped` | 与 Excel 画的 3 个入口一致；4 类来源只影响统计、列表标签与通知对象，不多建节点（v1.2 定稿） |
| 2 | 不可行时走「暂停变更 → 沟通客户 / 回复供应商」3 个节点 | **不建这 3 个节点**，`ap1` 驳回即终止；回馈动作走评论区 + `reject.cc` 抄送 | 3 个节点是"线下动作"，建成流程节点会让人以为"驳回后还有活要干"（v1.2 已确认保持）。注意：`ap2` 不同，客户不同意是**退回沟通**而不是终止 |
| 3 | 「（必要时）送样客户确认」是注记 | `n_sample` 为 `optional: true`，处理人可点「跳过」 | 保留可能性，又不强制 |
| 4 | 仅文件类变更 / 对品质生产无影响时**可不量试** | **不设免量试分支**，一律走说明会 → 更新 → 工令 → 量试 → 判定 | v1.2 已确认：是否免量试由项目线下判断，系统不做自动跳过，避免误跳 |
| 5 | 不可行时按来源回馈客户 / 供应商 / 申请部门 | 不建回馈节点；终止后按来源抄送对应角色，回馈记录留在意见与评论区 | v1.2 已确认：不新增节点，保留线下回馈 |
| 6 | 模具/夹治具/检具并行评估与 4 个更新并行 | **线性串行**：同 `row` 按 `nodes` 顺序逐个办理，`edges` 只画图 | v1.2 已确认：真并行留二期，见 §5.11 |
| 7 | 无「审批」概念，只有 3 个菱形判断 | 菱形升级为 `approval` 节点，且**所有节点**都能退回 / 转交 / 加签 | 线上审批的必要动作；Excel 只是没画 |
| 8 | 责任单位写「项目**或**品质」（文件评估） | `n_doc` 配 2 人（项目 + 品质），按 **`handle` 多人 = 全部提交**才推进 | v1.2 定稿：多人办理一律“全部提交”，不区分或签；要“或”就只配 1 人 |
| 9 | 没有线上评论 | 评论 + **@ 提及**（可 @ 任意在职成员，非本单成员自动拉入为只读抄送） | Excel 是线下沟通；线上需要留痕与拉人协同（v1.2 已确认） |
| 10 | N 列逐行指定「跟进人员/稽查人员」 | **不建模**，系统内不出现跟进人 | 22 行有值，其中 5 处是「变更内部提出单位」，无法映射 userid；且跟进是线下动作，不参与审批与计票。一期靠抄送 + 评论区覆盖（v1.2 定稿） |
| 11 | J6 分发评审单位、J9 内部回馈、J20 量试到场通知、J25 知会品质 | 模板**现有** `cc` 生效（`n_group`/`n_apply_doc`/`n_level`/`n_brief`/`n_ecn`/`n_close`、`ap1.reject.cc`），这 4 处**不新增** | 一期通知对象维持现状，其余线下沟通；不按 `source` 做动态抄送（v1.2 定稿，见 §12） |

---

## 10. 通知（企微 + 站内）

### 10.1 事件与文案

| 事件 | 收件人 | 文案示例 |
|---|---|---|
| 待办产生（**含节点阻断**） | 当前节点处理人；**审批人全部失效时改发发起人 + 管理员** | 正常：「【ECN 待审批】ECN-20261026-001 · 伺服电机端盖改型 · 变更是否可行？请处理」；阻断：「… 的「变更是否可行？」审批人已离职，请指派」 |
| 抄送 | `cc[]` | 「【ECN 抄送】…（无需处理）」 |
| 审批通过 | 发起人 + 抄送人 | 「ECN-20261026-001 已通过，耗时 2 天 3 小时」 |
| 被拒绝 | 发起人 + 抄送人 + 相关单位 | 「ECN-20261026-001 被拒绝：<意见前 50 字>」 |
| 被退回 | 发起人 + 目标节点处理人 | 「ECN-20261026-001 被退回至「变更说明会」：<原因>」 |
| **被 @ 提及**（v1.2） | 被提及人（去重，不含自己）；非本单成员同时在正文里说明「已把你加入本单（只读）」 | 「【ECN 提到你】王建国 在 ECN-20261026-001 的评论里提到了你：<前 30 字>」 |
| 逾期 | 处理人 / 上一节点 / 管理员 | 「ECN-20261026-001 在「量试是否合格？」已逾期 6 小时」 |

> **口径（v1.3 定稿）**：共 **7 类事件** —— 待办（含阻断）/ 抄送 / 通过 / 拒绝 / 退回 / @提及 / 逾期；企微侧复用 **6 个模板**（阻断、逾期都复用待办卡片，只换文案）。**改派通知不单列**：新加入者走 `todo`（`kind=assigned`），被移除者与清票走 `result`（`kind=reassigned` / `vote_cleared`）。

### 10.2 站内通知中心（v1.1）

| 项 | 规则 |
|---|---|
| 落库 | `ecn_notices`：`group_key ∈ {todo, cc, result}`，`kind` 细分；带 `detail_url`（与企微卡片同一个落地页，见 §10.3）；与企微推送的 `ecn_notifications` **分表**，互不影响 |
| 角标 | 未读数 = `read_at=''` 的条数；顶栏轮询 60s（或随页面操作刷新） |
| 已读 | 打开详情按 `instance_id` 批量已读；抽屉「全部已读」 |
| 已阅 vs 已读 | 抄送人「标记已阅」写 `ecn_cc.read_at`（业务确认），与通知已读（看过）分开 |
| 聚合 | 同日同单同 `kind` 合并；展开看到明细 |
| 免打扰 | `ecn_quiet_hours = "22:00-08:00"`：只落库，不推企微 |

原则：**页面兜底（待办角标 + 通知中心 + 审批中心）才是必达通道，企微通知是加速器**；同事件同人只推一次（`ecn_notifications` 唯一键），站内只落一条（`ecn_notices` 聚合键）。

### 10.3 企微消息带链接 + 点击直达单据（v1.2）

**能推链接，但不是普通网页链接**：企微用户点开的是“带身份的落地页”。做法沿用已跑通的 `/collab` 免登链路，不要自创一套。

| 项 | 规则 |
|---|---|
| 消息形态 | 用**文本卡片**（textcard）而不是纯 text：`title` + `description`（≤512 字，超长截断）+ `url` + `btntxt=查看详情`。站内通知同时存同一条 `detail_url` |
| 链接地址 | `https://<公网域名>/ecn?no=<ECN-20261026-001>&from=wecom`（**相对路径落地**，域名取配置 `wecom_public_base`；不要写死端口，客户端的 origin 可能不带端口） |
| 免登链路 | 落地页 `/ecn` 若未认证 → 渲染「企微免密登录」**按钮**（不是自动跳转）→ `/auth/wecom/start?target=ecn&next=%2Fecn%3Fno%3D…` → 企微静默授权 `snsapi_base` → `/auth/wecom/callback` → 换 `userid` 建会话 → 回落地页 |
| **复用 collab 已验证的链路（v1.2 核实，照抄不重造）** | `channel/web/api/kingdee.py` 已有：① `_STANDALONE_TARGETS = {"analysis": "/analysis", "collab": "/collab"}`（target → 落地路径）；② `_KINGDEE_FREE_TARGETS = {"collab"}`（不看金蝶权限）；③ `_WECOM_OAUTH_STATES`（state → `{target, created}`，5 分钟过期、一次性消费）；④ `snsapi_base` 静默授权 + `code` 换 `userid` + `_create_wecom_session` 写 `cow_wecom_auth`（HttpOnly/SameSite=Lax，24h）；⑤ 登录页按钮由 `collab.js` 的 `showLogin()` 注入 `.login-sso`，地址优先取后端注入的 `window.COW_WECOM_SSO`（`wecom_public_base` 绝对地址），否则回落 `/auth/wecom/start?target=…` |
| 跳转方式（关键） | **两个分支不要混**：① `/auth/wecom/start` 命中已有会话 → `web.seeother('/ecn')`（**相对路径**，由 `web.seeother` 按请求 Host 补全）；② `/auth/wecom/callback` 换到 userid 后 → `_js_redirect_page(next or '/ecn')`（**返回一段 `location.replace` 的 HTML**，不是 302）。`/collab` 真机结论：企微 PC 客户端对**跨 origin/跨端口**的服务端 302 会退回原 URL 反复重试；JS 跳转 + 相对路径才稳 |
| `next` 深链（v1.2 新增，ECN 必需） | 现有 `state` 只存 target，ECN 要落回具体单据，因此：① `_generate_wecom_state(target, next='')` 把 `next` **存进 state**（不放 `redirect_uri`）；② 回调 `_validate_wecom_state` 返回 `{target, next}`；③ `next` 白名单：必须 `/ecn` 开头、不含 `//` `\\` `@`、长度 ≤ 300，不满足则丢弃并回落 `/ecn`；④ 登录页按钮拼 `&next=` + `encodeURIComponent(location.pathname + location.search)` |
| 后端改动点（共 5 处） | ① `config.py` 的 `wecom_open_pages` 增加 `"ecn": "工程变更审批"`；② `_STANDALONE_TARGETS` 增加 `"ecn": "/ecn"`；③ `_KINGDEE_FREE_TARGETS` 增加 `"ecn"`（**ECN 不看金蝶权限**，只认企微身份 + 本单可见性）；④ `_generate_wecom_state / _validate_wecom_state` 支持 `next`（含白名单）；⑤ `ecn.html` 注入 `COW_WECOM_CONFIGURED / COW_WECOM_BROWSER / COW_WECOM_SSO` 三个常量（照 `collab.html` 的 `{{WECOM_SSO}}` 替换点），`ecn.js` 的 `showLogin()` 复制 `.login-sso` 那 10 行 |
| 打开后的权限 | 按 `userid` 判本单可见性：发起人 / 当前与历史处理人 / 抄送 / 管理员；否则渲染 404 提示页（**不暴露“这单存在但你看不到”**），并给「回到审批中心」 |
| URL 状态 | `/ecn?no=…&tab=todo` 之类的参数要能在刷新后还原（与企微链接共用同一套解析）；`from=wecom` 仅用于埋点与“返回企微”按钮 |
| 不能做的 | ① 链接里**不带 token / userid 明文**（会话由 OAuth 现换，链接不会过期失效）；② 不在企微里直接渲染 PDF（走 `/files/<id>?mode=inline` 校验权限后返回）；③ 非 https 的公网地址在部分客户端会被拦，生产必须 https |
| 环境前提（要找 IT 确认） | **手机企微必须能访问到这个域名**：内网 IP / `192.168.x.x:9898` 在 4G 下打不开，需要反向代理 + 可信域名（企微应用后台「网页授权及 JS-SDK 可信域名」要配置一致） |

---

## 11. 一期范围与开发计划

### 11.1 一期范围

| # | 能力 | 是否一期 |
|---|---|---|
| 1 | 模板加载 / 校验 / 列表 / 只读预览 + 泳道图 | ✅ |
| 2 | 发起（表单 28 字段 + 校验 + 编号）+ **草稿** | ✅（草稿 v1.1 新增） |
| 3 | 审批中心**五列表**（含草稿）+ 详情三视图 + 步骤条 | ✅ |
| 4 | 五个审批动作（同意 / 拒绝 / 退回 / 加签 / 转交）+ 评论 + 单据动作（撤销 / 重新发起 / 终止）+ **发起人指派 / 节点改派**（v1.3） | ✅ |
| 5 | 会签 / 或签 / 依次 + 条件分支 + 跳过 + **自审允许** | ✅ |
| 6 | 评论 / @ / **附件上传预览回收站** / 抄送 + **已阅** | ✅ |
| 7 | 超时提醒（三档）+ **站内通知中心** | ✅ |
| 8 | **服务端 PDF 审批单（一期，支持上传/选择 PDF 模板）+ 打印样式** | ✅（v1.1 由"二期"提前） |
| 9 | 字段改动留痕 + 审计导出 | ✅（v1.1 新增） |
| 10 | 分页 / 高级筛选（发起人、来源、时间范围、状态） | ✅（v1.1 新增） |
| 11 | 可视化流程设计器 | ❌ 二期 |
| 12 | 钉钉 / 企微审批 API 对接 | ❌ 二期 |

### 11.2 任务拆分

| 编号 | 内容 | 文件 | 依赖 | 来源 |
|---|---|---|---|---|
| E0 | **管道层落地**：复制 collab 的 store 骨架 / files / lock / bootstrap / notify / sweep / errors / wecom_cache / directory / HTTP 基类，全部改名 `ecn_*` | `agent/ecn_approval/*`、`channel/web/api/ecn.py` | — | 复制 collab（见 §15） |
| E1 | 模板加载与静态校验（JSON → 内存模型，坏文件跳过告警；审批人有效性标记） | `templates.py` | E0 | 新写 |
| E2 | 引擎核心：建单 / 推进 / 分支求值 / 计票 / 退回 / 跳过 / **blocked 与指派** | `engine.py` | E1 | 新写 |
| E3 | 存储层（**16 张表** + 编号序列 + 事务 + 字段 diff） | `store.py` | E0 | 复制 + 新增 |
| E4 | 六动作 + 指派/**改派（含已投票保护）** + 权限判定（`actions` 白名单） | `actions.py` | E2,E3 | 新写 |
| E5 | HTTP 接口（§8 全部 **33** 个端点） | `channel/web/api/ecn.py` | E2,E3,E4 | 复制管道 + 新端点 |
| E6 | 页面骨架 + **五列表** + 筛选分页 + **模板库/只读预览** + **登录页（企微免密）/404** | `ecn.html` / `static/js/pages/ecn.js` / `static/css/ecn.css` | E5 | 复制壳 + 新写 |
| E7 | 详情页：表单 / 流程时间轴 / 步骤条 / 六个动作弹层 + **指派/终止/改派/标记不需要** / **字段改动区**（不含「应产出」checklist，二期） | 同上 | E6 | 新写 |
| E8 | 发起页 + 表单渲染器（**模板实际 10 种控件**，schema 预留 12 种 + **字段级校验**）+ **草稿** + **流程参与人预改** | 同上 | E6 | 新写 |
| E9 | 泳道图（手写 SVG，36 节点，缩放/平移 + **全屏**） | 同上 | E7 | 新写 |
| E10 | 附件上传 / 预览 / 回收站（复用 collab files） | `files.py` + 前端 | E0,E6 | 复制 + 新写 |
| E11 | 通知 7 类事件（企微 6 模板）+ 幂等 + **站内通知中心** | `notify.py` + 前端 | E3,E0 | 复制 + 新写 |
| E12 | 超时扫描（三档，调度器注册） | `sweep.py` | E3,E11 | 复制 |
| E13 | **服务端 PDF**（`reportlab`）：A4 版式 + CJK 字体（TTF 或内置 `STSong-Light`）+ PDF 模板上传/**管理员停用 UI**/AcroForm 填充 + 打印样式 + Markdown 导出 | `export.py` + CSS + 前端；`requirements.txt` 加 `reportlab==4.2.5` | E7 | 新写 |
| E14 | 历史 collab 只读入口（不删库、不迁数据，仅菜单/提示） | 菜单 + `collab.html` 顶部提示 | — | 小改 |
| E15 | 回归测试（§13，**35 条**） | `tests/test_ecn_*.py` | 全部 | 新写 |
| E16 | 上线与试运行：部署/配置、菜单与企微菜单切换、用户手册、试运行支持、回滚预案 | 部署脚本 + 手册 | E5~E15 | 小改 |

### 11.3 里程碑

| 阶段 | 交付 | 验收 |
|---|---|---|
| M1（后端骨架） | E0~E4 + 单测 | 能用 curl 建单、推进 3 个审批点、退回、终止 |
| M2（接口贯通） | E5 | Postman 全流程跑通，409/403/404 正确 |
| M3（页面可用） | E6~E8 | 发起 → 待办 → 同意 → 详情状态同步 |
| M4（可视化） | E9 + 原型对齐 | 泳道图 36 节点正确、缩放不漂移 |
| M5（通知与超时） | E10~E12 | **7 类事件全部命中**（企微 6 个模板），去重生效；三档提醒命中且不重复 |
| M6（导出与收尾） | E13~E15 | PDF 内置版式与上传模板各生成一次；旧 `/collab` 顶部只读提示；**35 条回归全绿** |
| M7（上线试运行） | E16 | 正式环境跑通 2 周，问题清单收敛；旧入口切换完成；回滚演练一次 |

---

## 12. 风险与待确认

| # | 风险 | 影响 | 应对 |
|---|---|---|---|
| 1 | 审批人写死 userid，人员变动后单子卡住 | 流程停摆 | **发起人指派**（§5.9）+ 模板加载时标记失效审批人 + 节点 `blocked` 黄条；不自动通过、不自动转管理员 |
| 2 | 会签三人全同意 → 实际最长等待 | 时效差 | 24h 提醒 + 逾期升级到发起人；**不做**"代 XX 确认"（审计风险） |
| 3 | 36 个节点仍显多 | 业务看不懂 | 详情页默认收起非当前阶段；步骤条只显示 3 个阶段，不铺 36 个节点 |
| 4 | 与旧 `/collab` 并存造成入口混淆 | 用户不知道进哪个 | 旧页面顶部挂「已归档（只读），新流程请走 /ecn」条；菜单只保留新入口；旧单**永久只读** |
| 5 | 模板 JSON 手写易错 | 上线即崩 | 加载时静态校验（节点引用 / 条件字段 / 审批人格式）+ 单测覆盖 |
| 6 | 附件与旧系统文件根混用 | 数据难分离 | 独立根 `~/CowECNFiles/ecn`；**不复用 collab 目录**；旧文件只读 |
| 7 | 复制 collab 代码时把 `collab` 标识带进来（表名/锁名/日志/配置键） | 两套系统互相干扰 | S0 结束跑 `grep -ri collab agent/ecn_approval channel/web/api/ecn.py`，必须为 0；锁/队列/目录全部独立 |
| 8 | PDF 依赖 `reportlab` 的版本 / 字体兼容 | 生成失败或中文乱码 | v1.2 已确认**允许引入**：锁 `reportlab==4.2.5`；优先 `ecn_pdf_font` 指定 TTF，缺省内置 `STSong-Light`；生成失败返回中文错误 + 不落半截文件；单测覆盖中英混排与超长分页 |
| 9 | 复制来的 `notify` 队列与 collab 抢锁 | 互相阻塞 | 队列名 `ecn_notify`、锁名 `ecn.lock`、守护线程独立 |

**已确认（v1.1 / v1.2，不再讨论）**：

- 一期**要服务端 PDF**：用户可上传 / 选择 PDF 模板后直接生成；打印样式仅作辅助。**v1.2：允许引入 `reportlab`**（不引入 weasyprint）。
- 附件根 **`~/CowECNFiles/ecn`**，单文件 50MB / 单据 500MB。
- **发起人 = 审批人允许**（正常派活，标注"发起人本人"）。
- 审批人离职 / 停用 → **发起人另行指派**，不自动转、不自动通过。
- collab 历史单据 **永久只读**，不设到期、不导出后清库。
- **v1.2：表单就是 28 个字段**；Excel 的交付物走节点附件，不建字段。
- **v1.2：`ap1` 在 `n_risk` 之后**（先评估、再会签判定），与 Excel 顺序一致。
- **v1.2：并行节点线性串行**（`row` 升序），真并行留二期。
- **v1.2：来源 4 类共用 3 个入口**（新品导入 / 量产改良都走 `s_ecr_int`，项目经理承接），只影响统计、标签与通知对象。
- **v1.2：SLA 由发起人定**，统一倍率 + 逐节点覆盖，提交后写快照、不可再改。
- **v1.2：评论可 @ 任意在职成员**；非本单成员被 @ 后自动加入为只读抄送（`ecn_cc.source='mention'` + `invite` 留痕），通知走站内 + 企微。
- **v1.2：费用只看 `cost_table` 明细行**，不设「费用合计」字段、不做自动汇总（原型里的 `cost_total` 删除）。
- **v1.2：企微免登一期必做**，复用 `/collab` 已跑通的链路（`target=ecn` + `next` 深链 + JS 落地），M6 验收含真机点击直达本单。
- **v1.2：Excel N 列跟进人员不建模**（线下稽查，见 §9.5 #10）；M 列 `outputs` 只落数据，**一期前端与打印不展示**。
- **v1.2：通知对象维持现状**：Excel J6/J9/J20/J25 的额外对象不补，只保留模板现有 `cc`，其余线下沟通（§9.5 #11）。
- **v1.2：同泳道同 `row` 的节点**由前端布局错位显示，**不把偏移写进模板 `row`**（§5.11）。
- **v1.3：节点人员可调整**——所有未完成节点（含 `ap1`/`ap2`/`ap3`）允许改派；发起人改本单、节点参与人改本节点、管理员任意单；**已投票者可移除但需二次确认清票（仅发起人/管理员）**；`returned` 节点可改派；发起页可预改（§5.9.1）。

**仍待确认（可后置）**：

- 是否需要"代他人提交"（钉钉有）？涉及审计口径。
- 是否需要"超时自动通过"？（当前：不自动，只提醒；ECN 不建议）

---

## 13. 测试用例（35 条）

| # | 用例 | 期望 |
|---|---|---|
| T1 | 从模板发起（`source=eco`） | 生成 36 节点；`s_eco` 进入 `doing`；`s_ecr_int` / `s_ecr_sup` 为 `skipped`；编号 `ECN-{日期}-001` |
| T2 | 表单必填 / 类型校验缺失 | 400 `FIELD_INVALID` + `field` 定位，中文提示；`attach_before` **是 28 字段之一**（`attachment` 类型、选填）：不计入「文本必填」，超 50MB 返回 413，单独落 `ecn_files.field_key='attach_before'` |
| T3 | 会签 `ap1`：2 人同意 1 人未审 | 节点仍 `doing`，实例 `doing`；第 3 人同意后推进 |
| T4 | 会签 `ap1`：1 人拒绝 | 实例 `rejected`；其余节点 `skipped`；待办全关；发起人收到通知；按模板 `reject.cc` 抄送 `biz_lead` / `purchase_lead`（不弹窗选人） |
| T5 | `ap2` 拒绝（客户不同意） | **实例仍 `doing`**；`n_cust` 回到 `doing` 并派待办（处理人仍是发起时指定的客户对接人）；`cust_result=disagree`；`rework_count=1`；重新提交后回到 `ap2`；不产生 `rejected` 终态 |
| T6 | `ap3` 拒绝 | 实例仍 `doing`；`n_brief` 回到 `doing` 并派待办；`rework_count=1` |
| T7 | 加签 1 人后 | **只作知会**：该节点 `assignees` 不变、不产生待办、不参与计票、不阻塞推进；`watchers` +1；时间轴显示「知会：XXX」 |
| T8 | 转交 | 原处理人待办 `closed(transferred)`；新处理人 `open`；审批记录两条 |
| T9 | 撤销（有人已同意） | 403；提示「已有审批记录，不能撤销」 |
| T10 | 重新发起 | 新单 `restart_of=原单号`；表单值一致；原单仍 `rejected` |
| T11 | 并发同意 | 第二个请求 409「该节点已被处理」 |
| T12 | 影响范围不含「模具」 | `n_mold` / `n_upd_mold` 为 `skipped`；完成度分母不含它们 |
| T13 | 存草稿 → 列表 → 续填 → 提交 | 草稿不占编号；提交后草稿删除；编号从 001 起；草稿期间无待办/通知 |
| T14 | 审批人离职（模板里 userid 已停用） | 进入该节点 → `blocked`；发起人收到「请指派」；他人打开详情只读 |
| T15 | 发起人指派 / 节点改派 | `blocked → doing`；`ecn_assignments` 一条；新处理人收待办；**非 blocked 的未完成节点也可改派（含 `ap1`）**；被移除者待办 `closed(reassigned)`、新加入者 `open`；写 `assign` 留痕并通知；**发起页预改**进快照并写 `ecn_assignments(reason='发起时指定')`；`blocked` 改派后回 `doing` 并重新求值；`returned` 节点可改派且仍为 `returned`；移除已投票者需二次确认并清票，节点重新计票 |
| T16 | 发起人 = 审批人 | 正常派待办，可正常同意；流程标注「发起人本人」；不触发自审拦截 |
| T17 | 风险等级=高但未填对策 | 400，`field=risk_action`，中文提示；补齐后可提交 |
| T18 | 附件超限 / 类型不允许 | 413 / 415，中文提示；不产生半截文件（`.part` 被清理） |
| T19 | 附件删除 → 回收站 → 恢复 / 30 天后清理 | 删除后列表不可见、`files/trash` 可见并显示剩余天数；`files/<id>/restore` 恢复后回到列表且不重复计费；过期任务清理行与字节；越权恢复 403 |
| T20 | PDF 导出（含模板）+ 通知中心 | 默认模板与上传模板各生成一次：PDF 含表单/流程/意见/附件清单；模板字段缺失附「未填充字段」清单；拒绝/撤销带水印；通知未读数正确；打开详情后该单通知全部已读；**站内条目 `detail_url` 与企微卡片 `url` 一致（都是 `/ecn?no=…`），点击落到同一单**；抄送「标记已阅」写 `ecn_cc.read_at`；**企微 textcard 点击 → 未登录先出「企微免密登录」按钮 → `next` 白名单校验 → 免登后落回 `/ecn?no=…&from=wecom`（真机联调项）** |
| T21 | 加签后推进 | 加签只作知会：`users` 不变、不产生待办、不阻塞；时间轴出现「已加签知会」 |
| T22 | `n_sample` 标记不需要 | 当前处理人填意见后 `skipped`，直接推进 `n_ecn`，`actions` 留痕，完成度分母不含该节点 |
| T23 | 撤销（无人处理） | 成功；未完成节点显示「已关闭」，待办全关；有人处理过则 403 |
| T24 | 「已处理」口径 | 我投过票的在途单出现在「已处理」，当前轮到我处理的仍只在「待我处理」 |
| T25 | 退回至发起人 → 补充资料 → 重新提交 | `apply` 重开、前序节点仍 `done`；重提后回到 `return_from` 节点（`doing`），不重跑入口与 `ap1`；写 `submit` 留痕 |
| T26 | 多人办理节点（`handle` 多成员） | 一人提交后节点仍 `doing` 且提示待谁提交；全部提交后才 `done` 并推进；各人提交留 `submit` 记录 |
| T27 | 审批人部分失效 | 进入节点时自动剔除失效成员、其余照常派待办并计票；全部失效才 `blocked` 并通知发起人指派 |
| T28 | 抄送人已阅 | 「标记已阅」写 `ecn_cc.read_at`；列表「抄送我的」可按未阅 / 已阅分组；已阅仍保留在列表；勾选「已阅选中（N）」/「全选本页」走 `cc-read/batch`，只更新本人记录，非抄送单 `skipped` 不报错；全选只作用当前页 |
| T29 | 字段改动留痕 | 节点提交后逐字段写 `ecn_field_changes`（字段 / 旧值 / 新值 / 人 / 时间）；详情折叠区可展开；打印与 Markdown 导出附在审批流程之后 |
| T30 | 超时三档 | 75% 临期、100% 逾期、200% 严重逾期；列表卡与时间轴显示档位与「已用 / 限时」；同节点同档只提醒一次 |
| T31 | 重复发起检查 | 同料号或同变更单号存在在途单 → 发起时弹提醒（列出在途单号与当前节点），可「仍然发起」；不静默阻断 |
| T32 | 明细行校验 | 物料 / 费用至少 1 行、最多 20 行；数字列必须 > 0；提交后写入 `form_data` 并进字段留痕 |
| T33 | 管理员终止 | 原因必填（≥5 字）；`status=revoked` + `terminated=1`；列表 / 打印显示「已终止」；待办关闭并通知发起人与处理人 |
| T34 | NG 处置方式 | 默认退回 `n_brief` 说明会重做；选「再评审」则退回 `n_risk`，中间节点重置 `pending`，`rework_count+1`；重走后可再次走到通过 |
| T35 | 节点交付物留痕（**不是表单字段**） | 全流程走完后，各节点 `node_data` 的交付物（`fmea / pcn_file / cust_reply / brief_file / trial_wo / trial_report / ecn_file / ecn_date / old_mat_result / first_wo / sup_old_result / switch_result`）与 `ecn_files` 节点附件均有值；打印与 Markdown 导出出现「交付物」「附件清单」两栏；`outputs`（应产出）一期不展示 |

---

## 14. 附录：与旧方案的关键差异

| 维度 | 旧（/collab v0.61） | 新（/ecn v1.3） |
|---|---|---|
| 核心对象 | 流程（节点树） | **单据**（表单 + 流程 + 记录） |
| 首页 | 左栏流程列表 | **待我处理** |
| 流程表达 | 树 + 泳道图 | **竖向审批流程**（主）+ 泳道图（辅） |
| 推进方式 | 节点标记完成 | 审批动作（同意 / 拒绝 / 退回 / 加签 / 转交） |
| 判断 | 菱形 + 同意/驳回 | **审批节点**（会签 / 或签）+ 条件网关 |
| 表单 | 无（描述 + 附件） | **28 字段 / 5 组 / 字段权限** |
| 多人 | 无 | 会签 / 或签 / 依次 / 加签 |
| 抄送 | 无 | 有 |
| 通知 | 4 类 | **7 类事件**（待办含阻断 / 抄送 / 通过 / 拒绝 / 退回 / @提及 / 逾期；企微 6 模板）+ 站内通知中心 |
| 权限 | 流程成员 / 节点成员 | 单据角色 + 字段级 |
| 数据 | `collab_*` | `ecn_*`（互不引用，旧单永久只读） |
| 代码 | 全自研 | **复制 collab 管道层**（≈2600 行）+ 新写审批语义 |
| 定位 | 通用协作 | **只做工程变更，做深** |

---

## 15. 与 collab 的复用边界（v1.1）

> 详细清单（含 collab 侧行号与"不要搬"清单）见 `docs/ecn-development-plan.md` §1。这里是**硬约束**，开发时按此执行。

| 模块 | 来源 | 处置 | 必改项 |
|---|---|---|---|
| `errors.py` | `agent/collab/errors.py` | **整体复制** | 类名前缀 `Collab* → Ecn*` |
| `store.py` 骨架 | `agent/collab/store.py:127-273`（连接/事务/行映射/迁移） | **复制** | `_db_key → ecn_db`；日志前缀 |
| `store.py` Schema | `store.py:280-465` | 改造 | 表名/枚举/索引全换；保留两个 `uq_files_*` 部分唯一索引 |
| `files.py` | `agent/collab/files.py`（658 行） | **复制** | 根目录 `~/CowECNFiles/ecn`；白名单加 `.dwg/.step`；配额 50MB/500MB |
| `lock.py` | `agent/collab/lock.py` | **复制** | `LOCK_FILENAME → ecn.lock`；root 换 |
| `bootstrap.py` | `agent/collab/bootstrap.py` | **复制** | `collab_enabled → ecn_enabled`；中文文案 |
| `notify.py` | `agent/collab/notify.py` | **复制** | 队列名/事件 kind；新增站内落库（`ecn_notices`，`detail_url` 与企微卡片 `url` 同源） |
| `sweep.py` | `agent/collab/sweep.py` | **复制** | `JOB_NAME`；下游换超时三档 |
| `wecom_cache.py` | `agent/collab/wecom_cache.py:56-181` | **只用读** | 不调用 `save_*`（避免与 collab 抢写缓存） |
| `directory.py` | `agent/collab/directory.py:144` | **复制** `attach_names` | 无 |
| `api/collab.py` 管道 | `channel/web/api/collab.py:125-167,94-122` | **复制** | URL 前缀 `/api/ecn`；`_fail` 的中文闸门保留 |
| `collab.py` 页面渲染 | `api/collab.py:232-258` | **复制** | 文件名 `ecn.html`；`target=ecn`；三个 `{{WECOM_*}}` 注入点 |
| 企微 OAuth 免登 | `api/kingdee.py:54-106,263-398` + `collab.js:1899-1916` | **复制 + 加 `next`** | `_STANDALONE_TARGETS` / `_KINGDEE_FREE_TARGETS` 加 `ecn`；state 存 `next` + 白名单；登录页 `.login-sso` |
| 前端壳 | `pages/collab.js` 的 `esc/request/post/toast/sheet/picker/upload/scrollUrl` | **复制 ≈700 行** | 数据源换 `/api/ecn/*`；`S` 结构重写 |
| CSS 基座 | `static/css/collab.css:14-26,89-130,196-215` | **复制** | 前缀冲突检查，不与控制台 `base.css` 混引 |
| 业务渲染 | 流程树 / 讨论区 / 文件台账 / 待办卡 / SLA | **不搬** | 按审批语义重写 |

**六条不变式**（复制时逐条核对）：

1. 所有新表以 `ecn_` 开头，**不出现** `collab_`；
2. 锁文件 `ecn.lock`、队列 `ecn_notify`、日志前缀 `[ecn]`；
3. 文件根 `~/CowECNFiles/ecn`，**不读不写** `~/CowCollabFiles`；
4. 配置键全部 `ecn_*`（`ecn_enabled / ecn_root / ecn_trash_days / ecn_quiet_hours / ecn_max_file_mb / ecn_quota_mb`）；
5. 复制来的函数**不放宽**原有守卫（越界、鉴权、中文闸门、单实例）；
6. S0 结束跑一次 `grep -ri collab agent/ecn_approval channel/web/api/ecn.py`，结果必须为空（注释里引用来源除外，需显式标注）。
