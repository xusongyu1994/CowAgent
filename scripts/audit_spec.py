"""从方案 §8（页面设计）抽出"必须存在的界面控件"，用于与实现对照。"""

import io
import re

DOC = "docs/collab-workflow-design.md"
js = io.open("channel/web/static/js/pages/collab.js", encoding="utf-8").read()

text = io.open(DOC, encoding="utf-8").read()
start = text.find("## 8.")
end = text.find("## 9.")
section = text[start:end] if start > 0 and end > start else ""

print("§8 长度:", len(section) // 1024, "KB")
print("\n== §8 各级标题 ==")
for line in section.split("\n"):
    if re.match(r"^#{3,4} ", line):
        print(" ", line.strip())

print("\n== §8 里出现的「按钮 / 入口 / 控件」句 ==")
seen = set()
for line in section.split("\n"):
    if re.search(r"按钮|入口|控件|下拉|开关|勾选|Tab|面板", line):
        clean = re.sub(r"\s+", " ", line.strip())
        if len(clean) > 12 and clean not in seen:
            seen.add(clean)
n = 0
for line in sorted(seen):
    print(" ", line[:150])
    n += 1
    if n > 45:
        print("  ...（还有 %d 条）" % (len(seen) - n))
        break

print("\n== 实现侧：collab.js 的 ACTIONS 键 ==")
keys = sorted(set(re.findall(r"^\s{4}'([a-z0-9-]+)': function", js, re.M)))
print(len(keys), keys)
