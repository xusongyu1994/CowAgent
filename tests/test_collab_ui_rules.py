"""§8.9 前端交互规范的静态回归.

这些规范的效果需要浏览器里人眼看（滚动位置、光标、拼音），但"实现还在不在"
可以静态钉住 —— 它们恰好是最容易被后续重构悄悄改坏的几处，所以留一组断言。
行为层面的验证见 `scripts/audit_ui.py` 与真机联调记录。
"""

from __future__ import annotations

import io
import os
import re

import pytest

from channel.web.api import collab as api

JS_PATH = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'js',
                       'pages', 'collab.js')
CSS_PATH = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'css',
                        'collab.css')


@pytest.fixture(scope='module')
def js():
    return io.open(JS_PATH, encoding='utf-8').read()


def render_body(js):
    """取整个 render() 函数体。

    原先按"起始位置 + 400 字符"切片，样式/注释改动一多就会把它顶破 ——
    这类断言应该锚在**函数边界**上，而不是字符数。
    """
    start = js.index('function render()')
    return js[start:js.index('\n  }', start)]


def js_map(js, name):
    """从 JS 里取出一个 `键: '值'` 文案表（形如 `var NAME = { ... };`）。

    两个坑都踩过：① 键可能是裸名（`doing:`）或带点号（`'node.create':`）—— 只认带引号且
    不含点号的写法时，表会被解析成空集，测试反而"全绿"地放过问题；② 结束标记必须找
    **第一个** `};`，按 `\\n  };` 找会把后面的代码整段吞进来（曾把 fetch 的
    `credentials: 'same-origin'` 当成 RELATION 的一个键）。
    """
    start = js.index('var %s = {' % name)
    block = js[start:js.index('};', start)]
    return dict(re.findall(r"['\"]?([\w.-]+)['\"]?\s*:\s*'([^']*)'", block))


def test_event_actions_all_have_chinese_labels(js):
    """缺陷 #27：操作记录曾直接渲染 `events.action` 英文枚举。现在逐条中文化 + 有护栏."""
    from agent.collab import store

    labels = js_map(js, 'ACTION_LABEL')
    missing = [a for a in store.EVENT_ACTIONS if a not in labels]
    assert not missing, '这些 action 没有中文文案，界面上会显示英文：%s' % missing
    # 渲染处不得再出现英文原文；兜底也必须中文（宁可写"操作"）
    assert 'esc(e.action)' not in js
    assert "ACTION_LABEL[e.action] || '操作'" in js
    assert 'function eventSummary' in js        # §8.2 要求操作记录"含变更摘要"


def test_enum_label_maps_are_chinese(js):
    """所有"枚举 → 文案"表都不得含英文：任务状态 / 交接关系 / 发起人处置 / 时间预设."""
    from agent.collab import reads

    states = {getattr(reads, n) for n in (
        'DOING', 'DOING_SOON', 'HANDLE_OVERDUE', 'NEED_HANDLE',
        'NEED_RESPONSE', 'RESPONSE_OVERDUE', 'DONE', 'CLOSED')}
    label = js_map(js, 'LABEL')
    assert not (states - set(label)), '任务状态缺中文：%s' % sorted(states - set(label))

    for name in ('LABEL', 'ACTION_LABEL', 'RELATION', 'OWNER_ACTION', 'PRESET'):
        for key, value in js_map(js, name).items():
            assert not re.search(r'[A-Za-z]', value), '%s[%s] = %r 里含英文' % (name, key, value)


def test_layout_matches_the_prototype():
    """版式对齐原型：外层 1400 卡片 + 顶栏独立卡片 + 三栏同卡 + 原型主色 + 树卡片."""
    css = io.open(CSS_PATH, encoding='utf-8').read()

    assert 'max-width: 1400px' in css                     # 原型 max-w-[1400px]
    assert 'grid-template-columns: 280px minmax(0, 1fr) 44%' in css
    assert 'background: #f8fafc' in css                   # 右栏浅灰底（原型 colDetail）
    assert '--brand: #35A85B' in css                      # 原型 primary-500
    assert '.tree .node-card' in css and 'tree-line' in css   # 树卡片 + 层级虚线
    assert '.g-legend' in css                             # 关系图图例
    # 窄屏断点与原型 .col-stack 的 1024 一致
    assert '@media (max-width: 1023px)' in css


def test_right_column_is_the_widest():
    """用户明确要求：右栏（讨论）要是三栏里最宽最明显的 —— 用算术把它钉住."""
    frame = 1400 - 44                  # 1400 卡内宽（左右各 22px 内边距）
    right = frame * 0.44
    mid = frame - 280 - right
    assert right > mid, '右栏(%d) 必须比中栏(%d) 宽' % (right, mid)
    assert right > 280, '右栏也必须比左栏宽'


def test_render_preserves_scroll(js):
    """#16：render() 必须快照/回放可滚动容器，否则点任何按钮都会跳回顶部."""
    assert 'function snapshotScroll' in js and 'function restoreScroll' in js
    body = render_body(js)
    assert 'snapshotScroll()' in body and 'restoreScroll(scroll)' in body


def test_render_restores_focus_and_caret(js):
    """#2/#10：重渲染后把焦点与光标还给原来那个输入框（否则打字、拼音都被打断）."""
    body = render_body(js)
    assert 'captureFocus()' in body and 'restoreFocus(focus)' in body


def test_discussion_draft_survives_a_render(js):
    """#2：讨论草稿记进状态、回填进 composer、发送后清空."""
    assert "msgDraft: ''" in js
    assert "+ esc(S.msgDraft) + '</textarea>'" in js
    assert "if (el.id === 'msgInput') { S.msgDraft = el.value; return; }" in js
    assert "S.msgDraft = '';" in js


def test_composition_does_not_rerender(js):
    """#3：中文输入法组合期只记状态、不重渲染."""
    assert 'event.isComposing' in js


def test_send_scrolls_to_the_new_message(js):
    """#17：发送讨论后滚到底（新内容在末尾）."""
    assert "S.pendingScroll = 'discuss'" in js and 'applyPendingScroll' in js


def test_the_old_caret_hack_is_gone(js):
    """旧的"渲染后手工补光标"已被统一焦点还原取代，别又长回来."""
    assert 'var caret = el.value.length' not in js


def test_tree_folds_and_expands(js):
    """§0.1#11：折叠开关 + 全部展开/收起 + 默认只展开前两层."""
    assert "'toggle-node'" in js and "'expand-all'" in js and "'collapse-all'" in js
    assert 'function defaultCollapsed' in js
    assert "(folded ? '' : walk(n.id, depth + 1))" in js     # 折叠后不渲染子节点


def test_url_carries_the_state(js):
    """§8.7：状态写回 URL（刷新不丢、可分享，企微通知深链复用同一套解析）."""
    assert 'function syncUrl' in js and 'replaceState' in js
    assert "params.get('node')" in js                        # 深链能直接定位到节点
    for key in ("'flow'", "'node'", "'tab'", "'scope'", "'trash'", "'q'"):
        assert key in js


def test_click_skip_list_is_exactly_the_change_input_controls():
    """bind() 的"交给 change / 输入事件"跳过名单必须是快照。

    `toggle-archived` 从复选框改成「归档收纳」分组头（点击动作）后，忘了从这份
    名单里删掉 —— 点击事件在名单处直接 return，分组头点了没反应。死入口守卫查的是
    `data-act ↔ ACTIONS`，看不到这种"两处都对、组合起来是死的"，所以单独钉一条。
    """
    source = io.open(JS_PATH, encoding='utf-8').read()
    block = re.search(r"if \(act === 'search'.*?\) return;", source, re.S)
    assert block, '点击跳过名单没找到'
    skipped = set(re.findall(r"'([a-z-]+)'", block.group(0)))
    assert skipped == {'search', 'toggle-trash', 'pick-member', 'pick-filter'}


def test_tabs_and_terms_match_the_prototype(js):
    """§8.1/v0.18：中栏固定四个视图 Tab；术语为 节点树 / 关系图 / 文件 / 操作记录."""
    for label in ("'🌳 节点树'", "'🕸 关系图'", "'📁 文件'", "'📜 操作记录'"):
        assert label in js
    assert '🌳 树形' not in js and '📜 动态' not in js        # 旧术语不得残留
    # 行2：统计 + ⊞⊟ / ＋拉人 / 👥成员 / ⋯更多
    assert 'function statsLine' in js and 'data-act="invite-selected"' in js
    assert 'data-act="expand-all"' in js and 'data-act="collapse-all"' in js
    # URL：tab 总是写、todo 映射 inbox、node 只在节点树、create 深链开弹层
    assert "tab: S.tab === 'inbox' ? 'todo' : S.tab" in js
    assert 'node: S.tab === \'tree\' && S.node' in js
    assert 'S.createOnBoot' in js


def test_graph_view_is_a_static_overview(js):
    """关系图（用户选定最小版）：方框 + 父子连线 + 状态色，不做缩放/拖拽."""
    assert 'function graphPane' in js
    assert '<rect' in js and 'g-node' in js                  # 节点方框 + 状态色 class
    assert '<g class="g-lines">' in js and '<path d="M' in js   # 父子连线
    assert 'data-act="open-node"' in js and 'viewBox' in js
    assert '缩放 / 拖拽见二期' in js


def test_file_view_flow_picker_group_and_detail(js):
    """§8.4：①「流程 ▾」多选 ②分组/平铺 ③点文件 → 右栏文件详情（含 ↗ 来源）."""
    assert 'function flowPicker' in js and 'data-act="pick-flow"' in js
    assert 'data-act="flow-pick-all"' in js and 'data-act="flow-pick-none"' in js
    assert 'function nodeOptions' in js and 'n.key' in js            # flow::node 复合键
    assert 'function fileRows' in js and "S.fileView !== 'group'" in js
    assert 'data-act="toggle-file-view"' in js
    assert 'function filePane' in js and '↗ 来源' in js
    assert 'data-act="file-source"' in js and 'data-act="file-current"' in js
    assert 'data-act="select-file"' in js and 'data-act="close-file"' in js
    assert "view: S.tab === 'files' && S.fileView !== 'group'" in js


def test_one_name_resolver_for_the_whole_page(js):
    """统一显示名：全页**只有一个**取名入口，且不再出现裸 userid 回退.

    用户报"显示企微用户名称时，要统一显示"——根因是各处各写 `x.name || x.userid`：
    那些 name 是入库快照，同事改了昵称就三处三个名字，快照为空时更是直接显示工号。
    """
    assert 'function userName' in js
    assert 'function nameOf' not in js          # 旧的第二个入口已删
    for bad in ('.name || t.userid', '.name || m.userid', '.name || u.userid',
                '.name || it.userid', 'actor_name || e.actor_id',
                'name_of_user || f.userid'):
        assert bad not in js, '还有裸回退写法：%s' % bad
    assert "esc(u) + '</span>'" not in js        # 消息正文里的 @提及不再是 userid
    assert 'charAt(0)' in js                     # 头像取首字（与原型 initial() 一致）


def test_picker_shows_department(js):
    """B：选人器显示部门（来自权限页同步的 details 缓存），并且能按部门搜.

    过滤实现是拿整行文本做匹配，所以"按部门搜"不需要额外逻辑 —— 但部门必须真的渲染出来，
    否则那句话就是假的。
    """
    assert 'u.department' in js
    assert '搜索姓名 / 部门 / userid' in js
    assert '姓名 / 部门 / userid 都能搜' in js          # 提示文案同步


def test_export_button_uses_the_current_filters(js):
    """打包下载要用列表那套查询条件 —— 否则"打包当前筛选"是假的，且「全部文件」下会崩."""
    assert 'var query = filesQuery().replace' in js
    action = js[js.index("'export-zip': function"):]
    action = action[:action.index('\n    },')]
    assert 'S.flow.flow.id' not in action        # 原先固定读选中流程 → 无流程时 TypeError


def test_control_tips_cover_every_action(js):
    """§8.9#12：每个可交互控件都要有一句"点了会发生什么"（「❔ 提示」开关除外）."""
    block = js[js.index('var TIPS = {'):]
    tips = set(re.findall(r"'([a-z-]+)':", block[:block.index('\n  };')]))
    rendered = set(re.findall(r'data-act="([a-z-]+)"', js))
    assert rendered - tips - {'tip-mode'} == set(), \
        '这些控件没有提示文案：%s' % sorted(rendered - tips - {'tip-mode'})
    assert len(tips) >= 60          # 文案就是这张表的内容，掉一大半说明被误删


def test_tip_mode_explains_instead_of_executing(js):
    """§8.9#13：提示模式点控件只解释、不执行；开关自己不参与（否则退不出去）."""
    assert 'function applyTips' in js and 'function showTip' in js and 'function hideTip' in js
    assert 'setTimeout(function () { showTip(el); }, 350)' in js     # 长按 350ms
    assert 'TIP_EXEMPT' in js and "'tip-mode': 1" in js

    # 点击处理必须**先拦、后执行** —— 顺序反了就成了"点一下真执行了"。
    # 比的是实际调用 `ACTIONS[act](...)`，不是 `if (!ACTIONS[act]) return;` 那句守卫。
    click = js[js.index("document.addEventListener('click'"):]
    click = click[:click.index('});')]
    assert click.index('S.tipMode') < click.index('ACTIONS[act](el.dataset.id')
    # change 事件（下拉 / 勾选）同样要挡
    change = js[js.index("document.addEventListener('change'"):]
    change = change[:change.index("document.addEventListener('input'")]
    assert 'S.tipMode' in change
    # 气泡必须是独立宿主：不能参与 render() 的整体替换（否则会打断输入，同 §8.9#1）
    assert "box.id = 'tip'" in js
    inner = js[js.index("$('app').innerHTML"):js.index("$('app').innerHTML") + 120]
    assert 'tip' not in inner


def test_narrow_screen_back_to_tree(js):
    """§8.8：窄屏点节点自动滚到详情栏 + 浮动「↑ 节点树」返回；断点必须与 CSS 同一个数."""
    css = io.open(CSS_PATH, encoding='utf-8').read()

    assert 'lg-hidden fab' in js and 'data-act="back-to-tree"' in js
    assert 'function scrollToPanel' in js and 'function isNarrow' in js
    assert "scrollToPanel('.pane.side')" in js     # 点节点后滚到详情栏
    assert "scrollToPanel('.pane.mid')" in js      # 浮动按钮滚回节点树
    # 只是锚点返回，不做移动端专属布局（§8.8 与 §8.1.1「唯一三栏」口径一致）
    assert 'window.innerWidth' in js

    assert '.lg-hidden { display: none; }' in css
    media = re.search(r'@media \(max-width: (\d+)px\) \{\s*\.lg-hidden', css)
    narrow = re.search(r'var NARROW = (\d+);', js)
    assert media and narrow, '窄屏断点没找到'
    # 两个数字必须一致：否则 960~1024 之间会三栏并排却飘着一个返回按钮
    assert media.group(1) == narrow.group(1)
    assert 'position: fixed' in css and 'bottom: 72px' in css   # §8.8 指定位置


def test_flow_settings_sheet_two_step_danger(js):
    """§8.2：⋯ 更多 → 流程设置（统计 + 改名 + 两个危险操作各自二次确认）."""
    assert 'data-act="flow-settings"' in js and "'settings': '流程设置'" in js
    assert '流程统计' in js and '完成度' in js
    assert 'data-act="flow-danger"' in js and 'data-act="flow-danger-go"' in js
    assert 'data-act="flow-danger-cancel"' in js and 'S.confirmDanger' in js
    assert '其中你的' in js and '将恢复 ' in js        # §0.15#4 指定的归档文案
    assert 'data-act="rename-flow"' in js             # v0.29：改名必须有入口
    # 删除节点不得留在节点 ⋯ 菜单（不可逆操作远离高频区），但仍可从设置弹层执行
    menu = re.search(r'body = \[(.*?)\]\.map', js, re.S)
    assert menu and 'delete-node' not in menu.group(1)
    assert "'delete-node'" in js
    # 没选节点时点确认不能崩：弹层里按钮仍可点，执行前必须再挡一次
    assert 'if (!S.node || !S.node.node)' in js


def test_node_info_block_and_composer(js):
    """§0.16：节点头收纳（ℹ 折叠块，默认收起）+ 输入框强化."""
    assert 'data-act="toggle-node-info"' in js and 'ℹ 节点信息' in js
    assert 'function nodeInfoBlock' in js and 'S.nodeInfo' in js
    assert "'✎ 可编辑'" in js and "'👁 只读'" in js        # 权限感知信息常驻头部
    assert 'desc-node' in js and 'S.nodeInfo = true' in js   # 改描述自动展开折叠块
    # 输入框：占位符写了 Enter 发送，就必须真有 Enter 处理（否则文案是假的）
    assert 'Enter 发送' in js and "event.key === 'Enter'" in js
    assert 'event.isComposing' in js and 'ACTIONS.send()' in js


def test_left_column_tabs_and_archive_group(js):
    """§8.1.3：Tab 筛选（含管理员视图语义）+ 归档默认折叠分组 + 分开的空态."""
    assert 'data-act="role-tab"' in js
    assert "'joined'" in js and "'mine'" in js
    assert 'S.me.is_admin' in js and '管理员视图' in js      # 管理员两个 Tab 都返回全部
    assert "function emptyText" in js
    assert '没有匹配的流程' in js and '发起第一个流程' in js
    assert 'group-head' in js and '已归档的流程（' in js      # 归档收纳分组
    assert 'S.archivedOpen' in js
    assert "'?archived=1'" in js        # 一次取回，展开/收起不再打请求
    assert 'showArchived' not in js     # 旧的「含已归档」复选框已清干净


def test_file_filters_use_only_supported_params(js):
    """§8.4：筛选行只用后端认的参数；后端还没有 sort/time 前不渲染这两个控件."""
    assert 'function filesQuery' in js and 'function loadFacets' in js
    for param in ("'q='", "'kind='", "'uploader='", "'node='", "'trash=1'"):
        assert param in js
    assert 'data-act="file-search"' in js and 'data-act="toggle-filters"' in js
    assert 'data-act="reset-filters"' in js and 'function activeFilters' in js
    assert 'data-act="filter-kind"' in js and 'data-act="filter-uploader"' in js
    assert 'data-act="filter-node"' in js


def test_file_filter_options_match_backend(js):
    """下拉的选项值必须与后端白名单**逐字一致** —— 只改一边就是假控件."""
    from agent.collab import service

    sorts = re.search(r"var SORTS = \[(.*?)\];", js, re.S)
    times = re.search(r"var TIMES = \[(.*?)\];", js, re.S)
    assert sorts and times, "SORTS / TIMES 常量没找到"
    assert set(re.findall(r"\['([a-z_]+)'", sorts.group(1))) == set(service.FILE_SORTS)
    assert set(re.findall(r"\['([0-9a-z]+)'", times.group(1))) == set(service.FILE_TIME_RANGES)
    assert 'data-act="filter-sort"' in js and 'data-act="filter-time"' in js


def test_members_panel_removes_in_two_steps(js):
    """§0.1#12 + §8.9#6：成员面板入口 + 两段式移出（破坏性操作不得单击生效）."""
    assert 'data-act="members"' in js                  # 中栏头的「👥 成员」
    assert "'members': '流程成员'" in js
    assert 'data-act="remove-member"' in js            # 第一段：移出
    assert 'data-act="remove-member-confirm"' in js    # 第二段：确认移出
    assert 'data-act="remove-member-cancel"' in js     # 可退
    assert 'confirmRemove' in js                       # 待确认态，关弹层即清
    assert '并关闭其 ' in js                            # 提示里报关闭的任务数（#9）


def test_switching_flow_keeps_the_tab(js):
    """§8：在文件/动态里切流程不该被踢回树形."""
    assert "if (S.tab !== 'files' && S.tab !== 'events') S.tab = 'tree';" in js
