"""§8.9 交互规范与实现的逐条对照 + 导出函数返回结构。"""

import io
import re

js = io.open("channel/web/static/js/pages/collab.js", encoding="utf-8").read()
css = io.open("channel/web/static/css/collab.css", encoding="utf-8").read()
html = io.open("channel/web/collab.html", encoding="utf-8").read()

CHECKS = [
    ("#1 提示不重渲染整个主区（独立宿主）", "toastHtml" in js and "toast" in css),
    ("#2 讨论草稿跨渲染保留", "msgDraft" in js or "draft" in js.lower()),
    ("#3 输入法组合期不重渲染（isComposing）", "isComposing" in js),
    ("#4 Esc 关弹层/退出编辑", "Escape" in js),
    ("#5 弹层打开时锁背景滚动", "overflow" in js or "overflow" in css),
    ("#6 破坏性操作二次确认", "confirm(" in js),
    ("#7 渲染保滚（快照 scrollTop）", "scrollTop" in js),
    ("#8 发送后滚到底", "scrollTop" in js and ("scrollHeight" in js)),
    ("#9 移出成员关闭未完成任务（后端）", None),
    ("#10 搜索输入不丢光标（续焦 + 光标还原）", "setSelectionRange" in js),
    ("#11 状态写回 URL（history.replaceState）", "replaceState" in js),
    ("#12 data-tip 悬停/长按气泡", "data-tip" in js),
    ("#13 「❔ 提示」模式（点控件只解释）", "tip-mode" in js or "tipMode" in js),
    ("#14 只读提示条常驻", "只读" in js),
    ("#15 节点信息折叠块（ℹ）", "nodeInfo" in js or "节点信息" in js),
    ("#16 窄屏浮动「↑ 节点树」按钮", "节点树" in js and "lg-hidden" in (js + css)),
    ("#17 全部展开/全部收起", "expand-all" in js and "collapse-all" in js),
    ("#18 左栏 Tab（我发起的/我参与的）", "我发起" in js or "我参与" in js),
]

print("== §8.9 / §8 交互规范自检 ==")
hit = 0
for name, ok in CHECKS:
    if ok is None:
        print("  %-38s  （后端项，见其他测试）" % name)
        continue
    print("  %-38s  %s" % (name, "✔ 有" if ok else "✘ 缺"))
    hit += 1 if ok else 0
print("  命中 %d / %d" % (hit, len([c for c in CHECKS if c[1] is not None])))

print("\n== 交互规范里提到但实现没有的 data-act ==")
doc = io.open("docs/collab-workflow-design.md", encoding="utf-8").read()
want = {
    "expand-all": "全部展开", "collapse-all": "全部收起", "remove-member": "移出成员",
    "members": "成员面板", "export-zip": "打包下载",
    "toggle-filters": "文件筛选", "reset-filters": "筛选重置",
    "filter-sort": "文件排序",
    # 注意：键要写**实现里真实的 data-act**（`flow-menu` 是早期草案名，已改 flow-settings）
    "flow-settings": "流程设置",
}
impl_acts = set(re.findall(r'data-act="([a-z0-9-]+)"', js)) | set(
    re.findall(r"^\s{4}'([a-z0-9-]+)': function", js, re.M))
for key, label in want.items():
    print("  %-14s %-8s %s" % (key, label, "✔" if key in impl_acts else "✘ 缺"))

print("\n== 视图模型自检（§8.1 / §8.4 / §8.7）==")
print("   v0.53 新增：此前审计只逐条查 §8.9 交互规范与控件，**漏掉了视图结构本身** ——")
print("   结果 §8.9 报 17/17，而'关系图视图 / 流程多选 / 分组视图 / 文件详情'整个没做也没被发现。")
VIEW = [
    ("中栏四个视图 Tab（节点树/关系图/文件/操作记录）",
     all(s in js for s in ("'🌳 节点树'", "'🕸 关系图'", "'📁 文件'", "'📜 操作记录'"))),
    ("关系图视图存在（最小版：方框 + 连线 + 状态色）", "function graphPane" in js),
    ("中栏头固定两行（行1 Tab 最右 / 行2 统计+工具）", "mid-head" in js and "mid-tools" in js),
    ("行2 统计来自后端 flow_stats（不前端自数）", "function statsLine" in js),
    ("URL：tab 总是写 + todo/create 深链", "? 'todo' : S.tab" in js and "S.createOnBoot" in js),
    ("URL：node 只在节点树视图生效", "S.tab === 'tree' && S.node" in js),
    ("文件：流程 ▾ 多选筛选器（文件数 / 容量）", "function flowPicker" in js),
    ("文件：分组 / 平铺（view=group|flat）", "function fileRows" in js and "toggle-file-view" in js),
    ("文件：右栏文件详情（含 ↗ 来源）", "function filePane" in js and "file-source" in js),
    ("文件：节点筛选用 flow::node 复合键", "function nodeOptions" in js),
]
vh = 0
for name, ok in VIEW:
    print("  %-46s  %s" % (name, "✔ 有" if ok else "✘ 缺"))
    vh += 1 if ok else 0
print("  命中 %d / %d" % (vh, len(VIEW)))

print("\n== export_zip 的返回结构（截取） ==")
files_src = io.open("agent/collab/files.py", encoding="utf-8").read()
i = files_src.find("def export_zip")
print(files_src[i:i + 1400])
