"""原型 ↔ 实现 的交互入口对照（B8 DoD ⑥ / §11.4 要求）。

从原型 HTML 抽出"用户能点的东西"（data-act / onclick / 视图切换），
与 channel/web/static/js/pages/collab.js 的实现对照，列出：
  - 原型有、实现没有        → 功能缺失
  - 实现有、原型没有        → 新增（通常是有意为之）
不做判断，只出清单，便于人工过。
"""

import io
import re

PROTO = "prototype/collab-workflow-prototype.html"
IMPL = "channel/web/static/js/pages/collab.js"

proto = io.open(PROTO, encoding="utf-8").read()
impl = io.open(IMPL, encoding="utf-8").read()


def acts(text):
    return set(re.findall(r"data-act=[\"']([a-zA-Z0-9_-]+)", text))


def onclick_fns(text):
    names = re.findall(r"onclick=[\"']([a-zA-Z_$][\w$]*)\s*\(", text)
    return {n for n in names}


def defined_fns(text):
    return set(re.findall(r"function\s+([a-zA-Z_$][\w$]*)\s*\(", text))


def views(text):
    out = set(re.findall(r"data-view=[\"']([a-zA-Z0-9_-]+)", text))
    out |= set(re.findall(r"data-tab=[\"']([a-zA-Z0-9_-]+)", text))
    return out


p_acts, i_acts = acts(proto), acts(impl)
p_click, i_click = onclick_fns(proto), onclick_fns(impl)
p_fns, i_fns = defined_fns(proto), defined_fns(impl)
p_views, i_views = views(proto), views(impl)

print("== 规模 ==")
print("原型: data-act %d 种 | onclick 函数 %d | 函数定义 %d | 视图/页签 %d"
      % (len(p_acts), len(p_click), len(p_fns), len(p_views)))
print("实现: data-act %d 种 | onclick 函数 %d | 函数定义 %d | 视图/页签 %d"
      % (len(i_acts), len(i_click), len(i_fns), len(i_views)))

print("\n== 原型用 data-act，实现没有的 ==")
print(sorted(p_acts - i_acts) or "无")

print("\n== 实现有、原型没有的 data-act（新增/改名） ==")
print(sorted(i_acts - p_acts) or "无")

print("\n== 视图/页签差异 ==")
print("原型:", sorted(p_views))
print("实现:", sorted(i_views))
print("原型有实现没有:", sorted(p_views - i_views) or "无")

# 原型里"长得像交互入口"的其它写法（onclick 直接调用）
print("\n== 原型 onclick 调用的函数，实现里完全没有同名函数 ==")
missing = sorted(n for n in (p_click - i_click) if n not in i_fns)
print("%d 个（前 40）:" % len(missing))
print(missing[:40])
