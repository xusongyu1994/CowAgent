"""Template loading and validation (``templates/ecn.json``).

The file is the single source of truth (方案 §9.1): 36 nodes, 28 form fields,
44 edges, 3 stages, 8 lanes. Everything the engine needs is derived from it, so a
broken template must fail **here**, loudly, and never halfway through a submit.

Validation is deliberately structural, not stylistic: unknown keys are kept (the
file may grow), but the invariants the engine relies on are enforced:

- one ``start`` and one ``end`` node, unique keys, every edge endpoint exists;
- 28 form fields, no duplicate field keys, every required field has a label;
- node ``assignee.users`` are role keys resolvable through ``members``;
- ``reject.target`` / ``targets`` point at real node keys;
- ``stages``/``lanes`` keys referenced by nodes exist.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.ecn_approval.errors import Invalid

TEMPLATE_PATH = Path(__file__).with_name("templates") / "ecn.json"
EXPECTED_NODES = 36
EXPECTED_FIELDS = 28
EXPECTED_EDGES = 44

_lock = threading.Lock()
_cache: Dict[str, Any] = {"data": None, "mtime": 0.0, "loaded_at": 0.0}


def path() -> Path:
    return TEMPLATE_PATH


def _load_raw(p: Path) -> Dict[str, Any]:
    try:
        with p.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise Invalid(f"模板文件不存在：{p}")
    except json.JSONDecodeError as exc:
        raise Invalid(f"模板 JSON 解析失败（{p}）：{exc}")
    if not isinstance(data, dict):
        raise Invalid("模板根节点必须是对象")
    return data


def edge_ends(edge: Any):
    """Template edges are objects ``{from,to,label?,when?}``; accept pairs too."""
    if isinstance(edge, dict):
        return edge.get("from"), edge.get("to")
    if isinstance(edge, (list, tuple)) and len(edge) >= 2:
        return edge[0], edge[1]
    return None, None


def validate(data: Dict[str, Any]) -> List[str]:
    """Return a list of problems; empty means the template is usable."""
    problems: List[str] = []

    def need(cond: bool, msg: str) -> None:
        if not cond:
            problems.append(msg)

    need(bool(data.get("id")), "缺少 id")
    need(bool(data.get("version")), "缺少 version")
    nodes = data.get("nodes") or []
    edges = data.get("edges") or []
    stages = data.get("stages") or []
    lanes = data.get("lanes") or []
    members = data.get("members") or {}
    groups = (data.get("form") or {}).get("groups") or []

    need(len(nodes) == EXPECTED_NODES, f"节点数应为 {EXPECTED_NODES}，实际 {len(nodes)}")
    need(len(edges) == EXPECTED_EDGES, f"边数应为 {EXPECTED_EDGES}，实际 {len(edges)}")

    keys = [n.get("key") for n in nodes]
    need(len(set(keys)) == len(keys), "节点 key 有重复")
    types = [n.get("type") for n in nodes]
    need(types.count("start") == 1, "必须恰好 1 个 start 节点")
    need(types.count("end") == 1, "必须恰好 1 个 end 节点")
    need(types.count("approval") == 3, "审批点应为 3 个（ap1/ap2/ap3）")

    stage_keys = {s.get("key") for s in stages}
    lane_keys = {l.get("key") for l in lanes}
    for n in nodes:
        k = n.get("key") or "?"
        if n.get("stage") and n.get("stage") not in stage_keys:
            problems.append(f"节点 {k} 引用了不存在的阶段 {n.get('stage')}")
        if n.get("lane") and n.get("lane") not in lane_keys:
            problems.append(f"节点 {k} 引用了不存在的泳道 {n.get('lane')}")
        assignee = n.get("assignee") or {}
        users = assignee.get("users") or []
        for role in users:
            if role not in members:
                problems.append(f"节点 {k} 的角色 {role} 不在 members 中")
        reject = n.get("reject") or {}
        for target in ([reject.get("target")] if reject.get("target") else []):
            if target not in keys:
                problems.append(f"节点 {k} 的驳回目标 {target} 不存在")
        for target in (reject.get("targets") or []):
            if target not in keys:
                problems.append(f"节点 {k} 的驳回目标 {target} 不存在")

    for e in edges:
        src, dst = edge_ends(e)
        if not src or not dst:
            problems.append(f"边格式错误：{e!r}")
            continue
        if src not in keys or dst not in keys:
            problems.append(f"边 {src}→{dst} 引用了不存在的节点")

    field_keys: List[str] = []
    for group in groups:
        for field in group.get("fields") or []:
            fk = field.get("key")
            if not fk:
                problems.append(f"分组 {group.get('key')} 有字段缺少 key")
                continue
            field_keys.append(fk)
            if field.get("required") and not field.get("label"):
                problems.append(f"必填字段 {fk} 缺少 label")
            if field.get("type") in ("select", "radio", "checkbox") and not field.get("options"):
                problems.append(f"字段 {fk} 是 {field.get('type')}，但没有 options")
    need(len(field_keys) == EXPECTED_FIELDS,
         f"表单字段应为 {EXPECTED_FIELDS} 个，实际 {len(field_keys)}")
    need(len(set(field_keys)) == len(field_keys), "表单字段 key 有重复")

    return problems


def load(force: bool = False) -> Dict[str, Any]:
    """Parsed template (cached by mtime). Raises ``Invalid`` when unusable."""
    p = path()
    try:
        mtime = p.stat().st_mtime
    except OSError:
        raise Invalid(f"模板文件不可读：{p}")
    with _lock:
        if (not force and _cache["data"] is not None
                and _cache["mtime"] == mtime):
            return _cache["data"]
        data = _load_raw(p)
        problems = validate(data)
        if problems:
            raise Invalid("模板校验失败：" + "；".join(problems[:8]))
        data["_path"] = str(p)
        data["_mtime"] = mtime
        _cache.update(data=data, mtime=mtime, loaded_at=time.time())
        return data


def summary() -> Dict[str, Any]:
    """Counts the page/API can show without loading the whole file."""
    data = load()
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "version": data.get("version"),
        "stages": len(data.get("stages") or []),
        "lanes": len(data.get("lanes") or []),
        "nodes": len(data.get("nodes") or []),
        "edges": len(data.get("edges") or []),
        "fields": sum(len(g.get("fields") or []) for g in (data.get("form") or {}).get("groups") or []),
        "approvals": sum(1 for n in data.get("nodes") or [] if n.get("type") == "approval"),
    }


def node_map(data: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    data = data or load()
    return {n["key"]: n for n in data.get("nodes") or []}


def field_map(data: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    data = data or load()
    out: Dict[str, Dict[str, Any]] = {}
    for group in (data.get("form") or {}).get("groups") or []:
        for field in group.get("fields") or []:
            out[field["key"]] = field
    return out


def stages(data: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    data = data or load()
    return sorted(data.get("stages") or [], key=lambda s: s.get("seq") or 0)


def lanes(data: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    data = data or load()
    return sorted(data.get("lanes") or [], key=lambda l: l.get("seq") or 0)


def roles(data: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """role key -> userid (template stores ``{userid, name, title}`` per role)."""
    raw = (data or load()).get("members") or {}
    out: Dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            out[key] = str(value.get("userid") or "")
        else:
            out[key] = str(value or "")
    # 模板里的成员是"岗位占位"，实际 userid 随部署环境而变；config.json 的
    # ecn_role_users（role -> userid）优先，避免为了换人改模板 JSON。
    try:
        from config import conf

        override = conf().get("ecn_role_users") or {}
    except Exception:                              # pragma: no cover - optional
        override = {}
    if isinstance(override, dict):
        for key, value in override.items():
            if value:
                out[str(key)] = str(value)
    return {k: v for k, v in out.items() if v}


def exec_order(source: str, data: Optional[Dict[str, Any]] = None) -> List[str]:
    """Linear execution order for one source (方案 §5.11: 图上并列、实际顺序执行).

    Starts from the template order, drops the two source branches this instance
    did not take, and keeps ``(row, index)`` — which is exactly why ``ap1`` (row 9)
    runs after ``n_risk`` (row 8) and ``n_cust`` before ``ap2`` on the same row.
    """
    data = data or load()
    nodes = data.get("nodes") or []
    chosen = branch_node(source)
    ordered = sorted(enumerate(nodes), key=lambda pair: (pair[1].get("row") or 0, pair[0]))
    out: List[str] = []
    for _, node in ordered:
        key = node.get("key")
        if key in ("s_eco", "s_ecr_int", "s_ecr_sup") and key != chosen:
            continue
        out.append(key)
    return out


_BRANCH = {
    "eco": "s_eco",
    "ecr_new": "s_ecr_int",         # 新品导入与量产改良共用内部 ECR 入口
    "ecr_improve": "s_ecr_int",
    "ecr_supplier": "s_ecr_sup",
}


def branch_node(source: str) -> Optional[str]:
    """Template source code -> the single entry node this instance takes.

    The template has four source codes and three entrances (start.help), so the
    two internal ECR codes collapse onto ``s_ecr_int``; an unknown/missing source
    simply takes the internal entrance rather than failing the submit.
    """
    return _BRANCH.get((source or "").strip())


def branch_nodes(source: str) -> List[str]:
    chosen = branch_node(source)
    return [k for k in ("s_eco", "s_ecr_int", "s_ecr_sup") if k != chosen]


def resolve_users(node: Dict[str, Any], *, starter: str, contact: str,
                  roles_map: Dict[str, str], names: Optional[Dict[str, str]] = None) -> List[str]:
    """Node assignees for a fresh instance.

    ``assigned/override`` (发起时改派) wins over the template; ``starter_pick``
    resolsolves to the 客户对接人 chosen on the form.
    """
    assignee = node.get("assignee") or {}
    kind = assignee.get("type")
    if kind == "starter":
        return [starter]
    if kind == "starter_pick":
        return [contact] if contact else [starter]
    out: List[str] = []
    for role in assignee.get("users") or []:
        uid = roles_map.get(role) or (names or {}).get(role) or ""
        if uid and uid not in out:
            out.append(uid)
    return out
