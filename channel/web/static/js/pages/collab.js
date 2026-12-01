/*
 * 线上协作流程（/collab）—— 独立页前端。
 *
 * 约定（见 §8.9 交互规范）：
 *  1. 事件委托：只有 document 上的一组监听，元素用 data-act / data-id 描述自己。
 *     不做内联 onclick —— 避免把用户数据拼进属性，也让"归档只读"表现为"不渲染入口"
 *     而不是"渲染后拦截"，与后端 403 的语义一致。
 *  2. 前端不做权限判断：只隐藏按钮，能不能写由 API 回答（403/404 的 message 直接展示）。
 *  3. 每次动作后重新取数，本地不留第二份状态 —— 协作是多人并发编辑，
 *     本地缓存只会造成"看到的和实际的不一致"。
 */
(function () {
  'use strict';

  var S = {
    me: null, flows: [], flow: null, node: null, files: [], events: [],
    inbox: null, tab: 'tree', nodeTab: 'discuss', trash: false,
    roleTab: '', archivedOpen: false,       // §8.1.3 左栏 Tab / 归档收纳
    query: '', replyTo: null, attach: [], uploads: {},
    scope: 'flow',        // files 视图：flow = 当前流程 / all = 跨流程
    mentions: [], sheet: null, sheetData: {}, handover: null, toast: null,
    directory: [], pickQuery: '',          // 选人器：企微通讯录候选 + 过滤词
    msgDraft: '', pendingScroll: null,     // 讨论草稿 / 渲染后要滚到哪（§8.9#2 #17）
    collapsed: {},                         // 节点折叠集合（§0.1#11 全部展开/收起）
    confirmRemove: null,                   // 待确认移出的成员（两段式，§8.9#6）
    nodeInfo: false,                       // 「ℹ 节点信息」折叠块（§0.16#2，默认收起）
    confirmDanger: null,                   // 待确认的危险操作（§8.2 两段式）
    tipMode: false,                        // 「❔ 提示」模式（§8.9#13：只解释不执行）
    createOnBoot: false,                   // ?tab=create 深链：加载完开「发起流程」
    fileFilters: { q: '', kind: '', uploader: '', node: '',     // §8.4 文件筛选
                   time: '', sort: 'time_desc' },
    fileFacets: null, filterOpen: false,   // 候选值（含流程 / 节点）+ 筛选面板开合
    fileView: 'group', file: null,         // §8.4 分组·平铺 / 右栏选中的文件
  };
  var $ = function (id) { return document.getElementById(id); };
  function esc(v) {
    return String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  var LABEL = {
    pending: '待处理', doing: '进行中', done: '已完成', closed: '已关闭',
    need_response: '待响应', response_overdue: '响应逾期', need_handle: '待设处理时间',
    doing_soon: '临期', handle_overdue: '逾期'
  };
  var PRESET = { '1h': '1 小时', '4h': '4 小时', '1d': '1 天', '2d': '2 天',
                 '3d': '3 天', '1w': '1 周', 'none': '不设' };

  // --- 与后端对话 -------------------------------------------------------------

  function request(path, options) {
    var opts = options || {};
    opts.credentials = 'same-origin';
    if (opts.body && typeof opts.body !== 'string' && !(opts.body instanceof FormData)) {
      opts.headers = { 'Content-Type': 'application/json' };
      opts.body = JSON.stringify(opts.body);
    }
    return fetch(path, opts).then(function (res) {
      return res.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (e) { data = null; }
        if (!res.ok) {
          var err = new Error((data && data.message) || ('请求失败（' + res.status + '）'));
          err.status = res.status;
          throw err;
        }
        return data || {};
      });
    });
  }
  var post = function (url, body) {
    return request(url, { method: 'POST', body: body || {} });
  };

  function toast(message, kind) {
    S.toast = { message: message, kind: kind || 'info' };
    render();
    var mine = message;
    setTimeout(function () {
      if (S.toast && S.toast.message === mine) { S.toast = null; render(); }
    }, kind === 'error' ? 4000 : 2200);
  }
  function fail(err) {
    if (err && err.status === 401) { showLogin(); return; }
    toast((err && err.message) || '操作失败', 'error');
  }
  // 动作成功后统一"重新取数再渲染"：多拉一次数据，换来永不展示过期状态。
  function run(url, body, after) {
    return post(url, body).then(function (data) {
      if (after) return after(data);
      return reload();
    }).catch(fail);
  }

  // --- 取数 -------------------------------------------------------------------

  function loadMe() {
    return request('/api/collab/me').then(function (d) {
      S.me = d;
      // E14：归档只读态由后端开关决定；横幅文案与 body class 同源，
      // 不做"按钮能点、点完 403"的分裂。
      if (d && d.readonly) {
        document.body.classList.add('collab-readonly');
        var title = document.getElementById('legacyBannerTitle');
        var text = document.getElementById('legacyBannerText');
        if (title) title.textContent = '历史协作流程（已归档，只读）';
        if (text) text.textContent = '旧单可查不可改；新的工程变更请走 ECN 审批。';
      }
    });
  }
  // 选人器的候选名单：企微通讯录（后端读姓名映射缓存）+ 当前流程成员 + 自己
  function loadDirectory() {
    var q = S.flow ? '?flow=' + encodeURIComponent(S.flow.flow.id) : '';
    return request('/api/collab/directory' + q)
      .then(function (d) { S.directory = d.users || []; });
  }
  function loadFlows() {
    // 归档流程一次取回（服务端 archived=1），由左栏决定展不展开 ——
    // 于是"展开/收起"是纯前端动作，不用再打一次请求（§8.1.3 归档收纳）
    var q = '?archived=1';
    if (S.query) q += '&q=' + encodeURIComponent(S.query);
    return request('/api/collab/flows' + q).then(function (d) { S.flows = d.flows || []; });
  }
  // 默认只展开前两层（§0.1#11）：树一深就一屏拉不到底，深层默认收起
  function defaultCollapsed(nodes) {
    var out = {};
    nodes.forEach(function (n) {
      var hasKids = nodes.some(function (c) { return c.parent_id === n.id; });
      if (hasKids && (n.depth || 0) >= 2) out[n.id] = true;
    });
    return out;
  }

  function loadFlow(id) {
    if (!id) { S.flow = null; return Promise.resolve(); }
    var switching = !S.flow || S.flow.flow.id !== id;
    return request('/api/collab/flow?flow=' + encodeURIComponent(id))
      .then(function (d) { S.flow = d; });
  }
  function loadNode(id) {
    if (!id || !S.flow) { S.node = null; return Promise.resolve(); }
    if (S.node && S.node.node && S.node.node.id !== id) {
      S.msgDraft = '';                         // 草稿跟着节点走，避免发错地方
      S.replyTo = null;
    }
    var flowId = S.flow.flow.id;
    return request('/api/collab/messages?flow=' + encodeURIComponent(flowId)
      + '&node=' + encodeURIComponent(id)).then(function (d) {
        S.node = d;
        var card = find(S.flows, function (f) { return f.id === flowId; });
        if (card) card.unread = 0;
        // 只有显式打开才标已读（§5.7）；失败不影响阅读
        return post('/api/collab/read', { flow: flowId, node: id }).catch(function () {});
      });
  }
  // §8.4 文件筛选：范围由入口决定（当前流程 / 全部流程），其余筛选同一组参数；
  // 回收站也走同一个端点（trash=1），这样筛选在两种视图下语义一致。
  function filesQuery() {
    var f = S.fileFilters;
    var parts = [];
    if (S.scope !== 'all' && S.flow) parts.push('flow=' + encodeURIComponent(S.flow.flow.id));
    if (S.trash) parts.push('trash=1');
    if (f.q) parts.push('q=' + encodeURIComponent(f.q));
    if (f.kind) parts.push('kind=' + encodeURIComponent(f.kind));
    if (f.uploader) parts.push('uploader=' + encodeURIComponent(f.uploader));
    if (f.node) parts.push('node=' + encodeURIComponent(f.node));
    // 范围偏离"全选"时才写 flows（缺省 = 全选，URL 保持干净）
    if ((f.flows || []).length) parts.push('flows=' + encodeURIComponent(f.flows.join(',')));
    if (f.time) parts.push('time=' + encodeURIComponent(f.time));
    // 默认排序不必进 URL（后端默认就是它），URL 只带"偏离默认"的部分
    if (f.sort && f.sort !== 'time_desc') parts.push('sort=' + encodeURIComponent(f.sort));
    return '/api/collab/files' + (parts.length ? '?' + parts.join('&') : '');
  }
  function loadFiles() {
    if (S.scope !== 'all' && !S.flow) { S.files = []; return Promise.resolve(); }
    return request(filesQuery()).then(function (d) {
      S.files = d.files || [];
      // 右栏选中的那份文件要跟着刷新（★标记 / 删除 / 恢复后会变）
      if (S.file) S.file = fileById(S.file.id);
    });
  }
  function loadFacets() {
    var parts = ['scope=' + (S.scope === 'all' ? 'all' : 'flow')];
    if (S.scope !== 'all' && S.flow) parts.push('flow=' + encodeURIComponent(S.flow.flow.id));
    if (S.fileFilters.uploader) {
      parts.push('uploader=' + encodeURIComponent(S.fileFilters.uploader));
    }
    return request('/api/collab/facets?' + parts.join('&'))
      .then(function (d) { S.fileFacets = d; });
  }
  // 全平台**唯一**的"显示名"入口：既吃 userid，也吃带 userid/name 的行。
  // 优先级：后端补的当前名（user_name）→ 通讯录（当前名）→ 行内快照 → userid。
  // 各处一律走它 —— 各自写 `x.name || x.userid` 就会出现"同一个人三处三个名字/裸工号"。
  function userName(who, snapshot) {
    var uid = typeof who === 'string' ? who : ((who && who.userid) || '');
    if (!uid) return snapshot || '';
    if (who && typeof who === 'object' && who.user_name) return who.user_name;
    var hit = find(S.directory || [], function (p) { return p.userid === uid; });
    if (hit && hit.name) return hit.name;
    return snapshot || (typeof who === 'object' && who && who.name) || uid;
  }
  function loadEvents() {
    if (!S.flow) { S.events = []; return Promise.resolve(); }
    return request('/api/collab/events?flow=' + encodeURIComponent(S.flow.flow.id))
      .then(function (d) { S.events = d.events || []; });
  }
  function loadInbox() { return request('/api/collab/inbox').then(function (d) { S.inbox = d; }); }
  function reload() {
    var flowId = S.flow ? S.flow.flow.id : null;
    var nodeId = S.node ? S.node.node.id : null;
    return loadFlows().then(function () { return loadFlow(flowId); }).then(function () {
      if (nodeId && hasNode(nodeId)) return loadNode(nodeId);
      S.node = null;
      return null;
    }).then(function () {
      if (S.tab === 'files') return loadFiles();
      if (S.tab === 'events') return loadEvents();
      return null;
    }).then(function () { return loadInbox(); }).then(render);
  }
  function hasNode(id) {
    return !!(S.flow && (S.flow.nodes || []).some(function (n) { return n.id === id; }));
  }
  function find(list, fn) {
    for (var i = 0; i < (list || []).length; i += 1) if (fn(list[i])) return list[i];
    return null;
  }

  // --- 小工具 -----------------------------------------------------------------

  function when(ms) {
    if (!ms) return '未设';
    var d = new Date(Number(ms));
    var hm = ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
    if (d.toDateString() === new Date().toDateString()) return '今天 ' + hm;
    return (d.getMonth() + 1) + '-' + d.getDate() + ' ' + hm;
  }
  function size(n) {
    n = Number(n || 0);
    if (n < 1024) return n + 'B';
    if (n < 1048576) return (n / 1024).toFixed(1) + 'KB';
    return (n / 1048576).toFixed(1) + 'MB';
  }
  // 头像取**首字**（原型 initial() 同款）；传入的必须是 userName() 的结果，
  // 否则头像字母与旁边的名字会对不上（原来取的是后两位："许松誉"→"松誉"）。
  var ava = function (name) {
    return '<i class="ava">' + esc(String(name || '?').trim().charAt(0)) + '</i>';
  };
  function myTask() {
    var tasks = (S.node && S.node.task && S.node.task.tasks) || [];
    return find(tasks, function (t) { return t.userid === S.me.userid; });
  }
  function writable() { return !!(S.flow && S.flow.writable); }

  // --- 渲染 -------------------------------------------------------------------

  // §8.9#16 渲染保滚：render() 整体替换舞台区，不还原的话点任何按钮都会跳回顶部。
  // 按 DOM 序快照"真正可滚动"的容器，渲染后同序回放；整页滚动位置一并保留。
  function scrollables() {
    var out = [], nodes = document.querySelectorAll('#app *');
    for (var i = 0; i < nodes.length; i += 1) {
      if (nodes[i].scrollHeight > nodes[i].clientHeight + 2) out.push(nodes[i]);
    }
    return out;
  }
  function snapshotScroll() {
    return {
      items: scrollables().map(function (el) { return el.scrollTop; }),
      page: window.scrollY || 0
    };
  }
  function restoreScroll(snap) {
    if (!snap) return;
    var nodes = scrollables();
    for (var i = 0; i < nodes.length && i < snap.items.length; i += 1) {
      nodes[i].scrollTop = snap.items[i];
    }
    if (snap.page) window.scrollTo(0, snap.page);
  }
  // §8.9#2/#3 焦点与光标：重渲染后把光标还给原来那个输入框（中文输入法组合期同样适用）
  function captureFocus() {
    var el = document.activeElement;
    if (!el || !el.id) return null;
    if (el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') return null;
    var start = null, end = null;
    try { start = el.selectionStart; end = el.selectionEnd; } catch (e) { start = null; }
    return { id: el.id, start: start, end: end };
  }
  function restoreFocus(snap) {
    if (!snap) return;
    var el = $(snap.id);
    if (!el) return;
    try { el.focus(); } catch (e) { return; }
    if (snap.start != null && typeof el.setSelectionRange === 'function') {
      try { el.setSelectionRange(snap.start, snap.end); } catch (e) { /* 只读元素 */ }
    }
  }
  // §8.9#17 发送讨论后滚到底：新内容在列表末尾
  function applyPendingScroll() {
    if (S.pendingScroll !== 'discuss') return;
    S.pendingScroll = null;
    var box = document.querySelector('.discuss');
    if (box) box.scrollTop = box.scrollHeight;
  }

  // §8.7 状态进 URL：刷新不丢、可整条分享，也与企微通知的深链共用同一套解析。
  // 放在 render() 末尾：状态一变就渲染，渲染即同步，不用在每个动作里各写一遍。
  function syncUrl() {
    var values = {
      flow: S.flow ? S.flow.flow.id : '',
      // §8.7：node 只在节点树视图有效（文件视图没有"选中节点"的概念）
      node: S.tab === 'tree' && S.node && S.node.node ? S.node.node.id : '',
      // tab 总是写：v0.17 要求企微通知链接显式带 &tab=tree，避免将来改默认值后落到别的视图
      tab: S.tab === 'inbox' ? 'todo' : S.tab,
      scope: S.scope === 'flow' ? '' : S.scope,
      trash: S.trash ? '1' : '',
      // §8.7 的 q 是"当前视图的搜索词"：文件视图＝文件名，其余＝流程搜索
      q: S.tab === 'files' ? (S.fileFilters.q || '') : (S.query || ''),
      role: S.roleTab || '',
      kind: S.tab === 'files' ? S.fileFilters.kind : '',
      user: S.tab === 'files' ? S.fileFilters.uploader : '',
      fnode: S.tab === 'files' ? S.fileFilters.node : '',
      time: S.tab === 'files' ? S.fileFilters.time : '',
      sort: S.tab === 'files' && S.fileFilters.sort !== 'time_desc' ? S.fileFilters.sort : '',
      // §8.7：默认值（group / 全选流程）不写 URL
      view: S.tab === 'files' && S.fileView !== 'group' ? S.fileView : '',
      flows: S.tab === 'files' && (S.fileFilters.flows || []).length
        ? S.fileFilters.flows.join(',') : ''
    };
    var parts = Object.keys(values).filter(function (k) { return values[k]; })
      .map(function (k) { return k + '=' + encodeURIComponent(values[k]); });
    var url = window.location.pathname + (parts.length ? '?' + parts.join('&') : '');
    try { window.history.replaceState(null, '', url); } catch (e) { /* 老内核 */ }
  }

  // §8.8 窄屏返回：三栏堆叠时中栏可能有上千像素高，需要一个"回到节点树"的出口。
  // 断点与 CSS 的堆叠断点一致（960），不是方案里的 1024 —— 见脚本头部说明。
  var NARROW = 1023;      // 与 CSS 的堆叠断点一致（原型是 min-width:1024 起并排）
  function isNarrow() { return window.innerWidth < NARROW; }
  function scrollToPanel(selector) {
    if (!isNarrow()) return;                 // 桌面三栏同屏，不做位移（否则页面会莫名跳动）
    var box = document.querySelector(selector);
    if (box && box.scrollIntoView) box.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  function fab() {
    if (!(S.node && S.tab === 'tree')) return '';
    return '<button class="btn lg-hidden fab" data-act="back-to-tree"'
      + ' title="回到节点树">↑</button>';
  }

  // §8.9#12 控件自解释：一个控件一句"点了会发生什么"。
  // 文案集中在这张表 —— 散在各渲染处必然出现"同一动作两种说法"，也无法静态查覆盖率。
  var TIPS = {
    // 顶栏 / 左栏
    'inbox': '我的待办：跨流程汇总 @我、待响应、待处理、逾期升级；点条目直接跳到对应节点',
    'all-files': '全部文件：跨所有流程检索文件，可按类型 / 上传人 / 时间 / 排序筛选',
    'new-flow': '发起流程：填名称、勾选参与人（可搜索企微通讯录）；发起后成员收到企微通知',
    'tip-mode': '提示模式：点任意控件只解释、不执行（再点一次退出）',
    'role-tab': '切换左栏范围：全部 / 我参与的 / 我发起的（管理员两个 Tab 都看到全部）',
    'toggle-archived': '展开或收起「已归档的流程」分组（归档流程默认折叠在这里）',
    'open-flow': '打开这个流程：中栏出节点树，右栏出所选节点详情',
    'search': '按流程名称搜索（与左栏 Tab 叠加生效）',
    // 中栏头 / 节点树
    'members': '流程成员：看名单；发起人 / 管理员可在这里移出成员（两段式确认）',
    'flow-settings': '流程设置：统计（节点 / 成员 / 完成度 / 未完成任务）+ 改名 + 归档 + 删除节点',
    'invite-selected': '把同事拉进当前选中的节点（先在中栏点一个节点）',
    'toggle-file-view': '在分组（流程 → 节点）与平铺之间切换文件列表',
    'flow-pick-all': '文件范围包含全部可见流程',
    'flow-pick-none': '一个流程都不选（列表清空）',
    'pick-flow': '把这个流程的文件纳入 / 移出检索范围',
    'select-file': '在右栏看这份文件的详情，并可跳回来源节点',
    'close-file': '关闭文件详情，回到节点详情',
    'file-current': '把这份阶段结果标为所属节点的「当前结论」',
    'file-source': '跳到这份文件的来源节点（中栏切回节点树并展开该节点）',
    'toggle-node': '折叠或展开这个节点的子树',
    'expand-all': '展开全部节点（深层默认收起）',
    'collapse-all': '收起全部节点，只留顶层',
    'add-child': '在这个节点下新建子节点',
    'invite': '拉人进这个节点：立即成为流程成员 + 节点成员，并派一条应答任务',
    'node-menu': '节点操作：改名、改描述、改状态、阶段结论说明（删除节点在流程设置里）',
    'open-node': '查看这个节点的详情：讨论 / 阶段结果 / 操作记录',
    'node-tab': '切换右侧内容：讨论 / 阶段结果 / 操作记录',
    'tab': '切换中栏视图：树形 / 文件 / 动态',
    'toggle-node-info': '展开或收起节点信息（描述 / 成员 / 子节点）',
    'rename-node': '给这个节点改名（会记入操作记录）',
    'desc-node': '编辑节点描述（会自动展开节点信息块）',
    'status': '改节点状态（四态可选）；改为已完成 / 已关闭会关闭未完成任务',
    'set-status': '设为该状态；改为已完成 / 已关闭会关闭未完成任务并通知本人',
    'edit-note': '编辑阶段结论说明（显示在节点信息里）',
    'rename-flow': '给整个流程改名（会记入操作记录）',
    // 文件
    'scope-flow': '只看当前流程的文件',
    'scope-all': '跨所有流程检索文件（范围 = 我可见的全部流程）',
    'toggle-trash': '查看回收站：已删文件可恢复，超期自动清理',
    'clear-trash': '清空本流程回收站（二次确认；物理删除，不可恢复）',
    'export-zip': '打包下载当前筛选出的文件（超大时分卷，逐卷下载）',
    'file-search': '按文件名搜索（与下方筛选叠加）',
    'toggle-filters': '展开类型 / 上传人 / 节点 / 时间 / 排序筛选',
    'reset-filters': '清空全部筛选条件',
    'filter-kind': '按文件类型筛选：阶段结果 / 讨论附件',
    'filter-uploader': '按上传人筛选（含「仅我上传」）',
    'filter-node': '只看某个节点的文件',
    'filter-time': '按上传时间筛选：近 7 / 30 / 90 天',
    'filter-sort': '排序：最新 / 最早 / 按名称 / 最大 / 最小',
    'upload-result': '上传阶段结果文件，成为该节点的结论附件',
    'mark-current': '把这份文件标为该节点的「当前结论」',
    'download': '下载这个文件',
    'open-file': '查看或下载这个附件',
    'delete-file': '删除文件：进入回收站，保留期内可恢复',
    'restore-file': '从回收站恢复这个文件',
    'purge-file': '彻底删除（二次确认）：物理删除，不可恢复',
    // 讨论 / 任务
    'send': '发送讨论（Enter 也可发送；发正文即视为已响应任务）',
    'reply': '对这条讨论写字批注（只发通知，不授予编辑权）',
    'cancel-reply': '取消批注，回到发正文',
    'delete-msg': '撤回或删除这条讨论（自己发的 2 分钟内可撤回）',
    'pick-attach': '添加附件：随本条讨论一起发出',
    'pick-mention': '提及流程成员：被 @ 的人立即收到企微通知',
    'drop-attach': '移除这个待发附件',
    'drop-mention': '移除这个 @ 提及',
    'respond': '响应任务：表示我已看到并开始处理',
    'set-handle': '设定处理时限：到点前需要给出结果，逾期会升级',
    'reschedule': '改期：需填原因，会记入操作记录并通知发起人',
    'handover': '完成并流转：把结果交给下一个节点 / 负责人',
    'close-task': '关闭任务：不再催办（可选填原因）',
    'nudge': '催办：给对方发一条企微提醒',
    'reassign': '改派：把这条任务转给流程内其他人',
    'load-node-events': '加载这个节点的操作记录',
    'inbox-more': '加载更多待办',
    'open-node-in-flow': '跳到这条待办所在的流程与节点',
    'back-to-tree': '回到节点树顶部（窄屏下详情栏很长时用）',
    // 选人器 / 弹层
    'pick-member': '勾选参与人（可搜索企微通讯录）',
    'pick-filter': '搜索候选人（姓名 / 部门 / userid 都能搜）',
    'sheet-confirm': '提交这个弹层的内容',
    'close-sheet': '关闭弹层（Esc 也可以）',
    'flow-danger': '展开这个危险操作的确认说明（再点「确认执行」才真的执行）',
    'flow-danger-go': '确认执行（不可撤销，先看清上方说明）',
    'flow-danger-cancel': '取消这次危险操作',
    'delete-node': '删除选中的节点及其子节点（文件进回收站；需先展开确认）',
    'remove-member': '移出这个成员（先展开确认，再点「确认移出」）',
    'remove-member-confirm': '确认移出：他立即失去本流程权限，未完成任务会被关闭',
    'remove-member-cancel': '取消移出'
  };
  // 「❔ 提示」开关本身不参与提示体系 —— 否则进了提示模式就点不回去
  var TIP_EXEMPT = { 'tip-mode': 1 };

  function tipHost() {
    var box = document.getElementById('tip');
    if (!box) {
      box = document.createElement('div');
      box.id = 'tip';
      box.className = 'tip-bubble';
      box.hidden = true;
      document.body.appendChild(box);
    }
    return box;
  }
  // 气泡是**独立宿主**（不参与 render 的整体替换），否则显示它会打断正在输入的内容
  function showTip(el) {
    var text = el && el.getAttribute ? el.getAttribute('data-tip') : '';
    if (!text) return;
    var box = tipHost();
    box.textContent = text;
    box.hidden = false;
    var r = el.getBoundingClientRect();
    var w = box.offsetWidth, h = box.offsetHeight;
    var left = Math.min(Math.max(8, r.left), Math.max(8, window.innerWidth - w - 8));
    var top = r.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    box.style.left = left + 'px';
    box.style.top = top + 'px';
  }
  function hideTip() {
    var box = document.getElementById('tip');
    if (box) box.hidden = true;
  }
  // data-tip 在 render() 之后统一挂：不必改 70 多处模板，也不会漏（漏了静态回归会红）
  function applyTips() {
    var nodes = document.querySelectorAll('[data-act]');
    for (var i = 0; i < nodes.length; i += 1) {
      var act = nodes[i].dataset.act;
      if (TIP_EXEMPT[act] || !TIPS[act]) continue;
      nodes[i].setAttribute('data-tip', TIPS[act]);
    }
  }

  function render() {
    if (!S.me) return;
    var scroll = snapshotScroll();
    var focus = captureFocus();
        // 三栏同属一张卡片（原型：顶栏一张卡、三栏一张卡）
    $('app').innerHTML = top() + '<div class="stage">' + list() + mid() + side()
      + '</div>' + fab() + sheet() + toastHtml();
    applyTips();
    document.body.classList.toggle('tip-mode', !!S.tipMode);
    restoreScroll(scroll);
    restoreFocus(focus);
    applyPendingScroll();
    syncUrl();
  }

  function top() {
    var badge = S.inbox ? S.inbox.badge : 0;
    return '<header class="top"><b>线上协作流程</b><span class="spacer"></span>'
      + '<button class="btn" data-act="inbox">＠ 我的待办'
      + (badge ? '<span class="pill red">' + badge + '</span>' : '') + '</button>'
      + '<button class="btn" data-act="all-files">📁 全部文件</button>'
      + '<button class="btn' + (S.tipMode ? ' pri' : '') + '" data-act="tip-mode">❔ 提示</button>'
      + '<button class="btn" data-act="new-flow">＋ 发起流程</button>'
      + (S.me.warning
          ? '<span class="pill warn" title="' + esc(S.me.warning) + '">⚠ '
            + esc(String(S.me.warning).slice(0, 26)) + '…</span>' : '')
      + '<span class="dim">' + esc(userName(S.me)) + '</span></header>';
  }

  // §8.1.3 Tab 语义：管理员两个 Tab 都返回全部（方案明写"管理员视图"）
  function matchRole(f, tab) {
    if (!tab || S.me.is_admin) return true;
    if (tab === 'mine') return f.my_role === 'creator';
    if (tab === 'joined') return f.my_role !== 'creator';
    return true;
  }
  function roleTab(key, label) {
    var n = S.flows.filter(function (f) { return matchRole(f, key); }).length;
    return '<button class="tab' + (S.roleTab === key ? ' on' : '') + '"'
      + ' data-act="role-tab" data-id="' + key + '">' + label
      + (n ? '<span class="pill">' + n + '</span>' : '') + '</button>';
  }
  function flowCard(f, dim) {
    var active = S.flow && S.flow.flow.id === f.id;
    return '<li class="card' + (active ? ' on' : '') + (dim ? ' dimmed' : '')
      + '" data-act="open-flow" data-id="' + esc(f.id) + '">'
      + '<div class="ttl">' + esc(f.title)
      + (f.status === 'archived' ? ' <span class="pill">已归档</span>' : '') + '</div>'
      + '<div class="meta">'
      + (f.task_badge ? '<span class="pill warn">⚑ ' + f.task_badge + ' 待我处理</span>' : '')
      + (f.unread ? '<span class="pill blue">未读 ' + f.unread + '</span>' : '')
      + '<span class="dim">' + when(f.updated_at) + '</span></div></li>';
  }
  // 三种空态分开说：停用 / 搜索无结果 / 该 Tab 下确实没有（§8.1.3）
  function emptyText() {
    if (S.me.disabled) return S.me.warning || '本实例未启用协作';
    if (S.query) return '没有匹配的流程';
    if (S.roleTab === 'mine') return '还没有我发起的流程，点右上「＋ 发起流程」';
    if (S.roleTab === 'joined') return '还没有我参与的流程';
    return S.flows.length ? '当前筛选下没有流程' : '发起第一个流程';
  }
  function list() {
    var shown = S.flows.filter(function (f) { return matchRole(f, S.roleTab); });
    var live = shown.filter(function (f) { return f.status !== 'archived'; });
    var gone = shown.filter(function (f) { return f.status === 'archived'; });
    var body = live.map(function (f) { return flowCard(f, false); }).join('');
    if (!body) body = '<li class="empty">' + esc(emptyText()) + '</li>';
    if (gone.length) {
      // 归档收纳：默认折叠，展开才渲染卡片（数据早就在手，展开不再打请求）
      body += '<li class="group-head" data-act="toggle-archived">'
        + (S.archivedOpen ? '▾' : '▸') + ' 已归档的流程（' + gone.length + '）'
        + '<span class="spacer"></span><span class="dim">'
        + (S.archivedOpen ? '收起' : '展开') + '</span></li>'
        + (S.archivedOpen ? gone.map(function (f) { return flowCard(f, true); }).join('') : '');
    }
    return '<aside class="pane flows"><div class="pane-head">'
      + '<input class="input" type="search" data-act="search" placeholder="搜索流程" value="' + esc(S.query) + '">'
      + (S.me.is_admin ? '<span class="pill">管理员视图</span>' : '')
      + '<div class="tabs role-tabs">'
      + roleTab('', '全部') + roleTab('joined', '我参与的') + roleTab('mine', '我发起的')
      + '</div></div>'
      + '<ul class="cards">' + body + '</ul></aside>';
  }

  function mid() {
    if (S.tab === 'inbox') return inboxPane();
    if (!S.flow) {
      if (S.tab === 'files' && S.scope === 'all') {
        return '<section class="pane mid"><div class="pane-head"><h2>📁 全部文件</h2>'
          + '<span class="spacer"></span>'
          + '<button class="btn" data-act="scope-flow">只看本流程</button></div>'
          + filesPane() + '</section>';
      }
      return '<section class="pane mid"><div class="empty">左侧选一个流程，或点右上「＠ 我的待办」</div></section>';
    }
    // §8.1 / v0.18：中栏头**固定两行** ——
    //   行1：流程名（左）+ 四个视图 Tab（**永远在最右**）
    //   行2：统计（成员 / 进度）+ ⊞⊟ / ＋拉人 / 👥成员 / ⋯更多
    var head = '<div class="pane-head mid-head">'
      + '<h2>' + esc(S.flow.flow.title) + '</h2>'
      + (writable() ? '' : '<span class="pill red">🔒 已归档（只读）</span>')
      + '<span class="spacer"></span>'
      + '<div class="tabs mid-tabs">'
      + tab('tree', '🌳 节点树') + tab('graph', '🕸 关系图')
      + tab('files', '📁 文件') + tab('events', '📜 操作记录') + '</div>'
      + '</div>'
      + '<div class="pane-head mid-tools">'
      + '<span class="dim">' + esc(statsLine()) + '</span>'
      + '<span class="spacer"></span>'
      + '<button class="btn" data-act="expand-all">⊞ 展开全部</button>'
      + '<button class="btn" data-act="collapse-all">⊟ 收起全部</button>'
      + (writable() ? '<button class="btn" data-act="invite-selected">＋ 拉人</button>' : '')
      + '<button class="btn" data-act="members">👥 成员</button>'
      // §8.2 v0.19：改名 / 归档 / 删除节点收进「⋯ 更多」——不可逆操作远离高频区
      + (S.flow.can_owner_act ? '<button class="btn" data-act="flow-settings">⋯ 更多</button>' : '')
      + '</div>';
    var body = S.tab === 'files' ? filesPane()
      : S.tab === 'events' ? '<div class="events">' + (S.events.length
          ? S.events.map(event).join('') : '<div class="empty">还没有操作记录</div>') + '</div>'
      : S.tab === 'graph' ? graphPane()
      : treePane();
    return '<section class="pane mid">' + head + body + '</section>';
  }
  function tab(key, label) {
    return '<button class="btn tab' + (S.tab === key ? ' on' : '') + '" data-act="tab" data-id="'
      + key + '">' + label + '</button>';
  }

  // 行2 左侧的"成员 / 进度"摘要（§8.1 示意里的"6节点·6人·33%"）——
  // 数字来自后端 flow_stats（同一口径），不是前端自己数的
  function statsLine() {
    var st = S.flow.stats || {};
    var parts = [(st.nodes || 0) + ' 节点', (st.members || 0) + ' 人',
                 (st.percent || 0) + '%'];
    if (st.open_tasks) parts.push('未完成 ' + st.open_tasks);
    return parts.join(' · ');
  }

  // 🕸 关系图（最小版，用户选定）：同一棵树画成方框 + 父子连线 + 状态色，一屏看全貌。
  // 分层排布：纵 = 树的深度，横 = 同层序号；**不做缩放 / 拖拽 / 自动布局**。
  var G_W = 150, G_H = 46, G_X = 22, G_Y = 34;
  function graphPane() {
    var nodes = S.flow.nodes || [];
    if (!nodes.length) return '<div class="tree"><div class="empty">还没有节点</div></div>';
    var kids = {}, box = {}, depth, col = {};
    nodes.forEach(function (n) {
      var key = n.parent_id || '';
      kids[key] = kids[key] || [];
      kids[key].push(n);
    });
    (function layout(parent, level) {
      (kids[parent] || []).forEach(function (n) {
        col[level] = col[level] || 0;
        box[n.id] = { level: level, col: col[level] };
        col[level] += 1;
        layout(n.id, level + 1);
      });
    })('', 0);
    var maxLevel = 0, maxCol = 0;
    nodes.forEach(function (n) {
      if (box[n.id]) {
        maxLevel = Math.max(maxLevel, box[n.id].level);
        maxCol = Math.max(maxCol, box[n.id].col);
      }
    });
    var xy = {};
    nodes.forEach(function (n) {
      if (box[n.id]) {
        xy[n.id] = { x: G_X + box[n.id].col * (G_W + G_X), y: G_Y + box[n.id].level * (G_H + G_Y) };
      }
    });
    var lines = nodes.filter(function (n) { return n.parent_id && xy[n.id] && xy[n.parent_id]; })
      .map(function (n) {
        var p = xy[n.parent_id], c = xy[n.id];
        return '<path d="M' + (p.x + G_W / 2) + ' ' + (p.y + G_H)
          + ' V' + (p.y + G_H + G_Y / 2) + ' H' + (c.x + G_W / 2)
          + ' V' + c.y + '"/>';
      }).join('');
    var boxes = nodes.filter(function (n) { return xy[n.id]; }).map(function (n) {
      var b = xy[n.id], title = String(n.title || '');
      var label = title.length > 10 ? title.slice(0, 10) + '…' : title;
      // 原型 drawGraph 的画法：白底方框 + 状态色描边 + 左侧状态条 + 状态圆点 + 标题/副标题
      return '<g class="g-node ' + esc(n.status || 'pending') + '" data-act="open-node"'
        + ' data-id="' + esc(n.id) + '">'
        + '<rect x="' + b.x + '" y="' + b.y + '" width="' + G_W + '" height="' + G_H + '" rx="9"/>'
        + '<rect class="g-bar" x="' + b.x + '" y="' + b.y + '" width="3.5" height="' + G_H + '" rx="2"/>'
        + '<circle class="g-dot" cx="' + (b.x + 16) + '" cy="' + (b.y + 18) + '" r="3.4"/>'
        + '<text class="gtext" x="' + (b.x + 25) + '" y="' + (b.y + 18) + '">' + esc(label) + '</text>'
        + '<text class="gsub" x="' + (b.x + 14) + '" y="' + (b.y + 34) + '">'
        + esc(LABEL[n.status] || n.status || '') + (n.can_edit ? ' ✎' : ' 👁') + '</text></g>';
    }).join('');
    var w = (maxCol + 1) * (G_W + G_X) + G_X, h = (maxLevel + 1) * (G_H + G_Y) + G_Y;
    // 图例（原型同款）：状态点 + 名称，让"颜色=什么"一眼可查
    var legend = ['pending', 'doing', 'done', 'closed'].map(function (s) {
      return '<span><i class="dot ' + s + '"></i>' + esc(LABEL[s] || s) + '</span>';
    }).join('');
    return '<div class="graph"><svg viewBox="0 0 ' + w + ' ' + h + '" width="' + w
      + '" height="' + h + '"><g class="g-lines">' + lines + '</g>' + boxes + '</svg>'
      + '<div class="g-legend">' + legend + '</div>'
      + '<div class="dim">点方框可打开该节点；缩放 / 拖拽见二期</div></div>';
  }

  function treePane() {
    var kids = {};
    (S.flow.nodes || []).forEach(function (n) {
      var k = n.parent_id || '';
      (kids[k] = kids[k] || []).push(n);
    });
    function walk(parent, depth) {
      return (kids[parent] || []).map(function (n) {
        var f = (S.flow.task_badges || {})[n.id] || {};
        var on = S.node && S.node.node.id === n.id;
        var hasKids = !!(kids[n.id] || []).length;
        var folded = !!S.collapsed[n.id];
        // 卡片式行（原型 node-card）：标题行 / 统计行 / 操作行，缩进用 margin + 虚线引导
        return '<li class="node-card' + (on ? ' on' : '') + '"'
          + ' style="margin-left:' + (depth * 14) + 'px">'
          + (depth > 0 ? '<span class="tree-line"></span>' : '')
          + '<div class="nc-main" data-act="open-node" data-id="' + esc(n.id) + '">'
          + '<button class="caret" data-act="toggle-node" data-id="' + esc(n.id) + '"'
          + ' title="' + (folded ? '展开' : '收起') + '">'
          + (hasKids ? (folded ? '▶' : '▼') : '·') + '</button>'
          + '<div class="nc-body"><div class="nc-title">'
          + '<i class="dot ' + esc(n.status) + '"></i>'
          + '<span class="ttl">' + esc(n.title) + '</span>'
          + '<span class="pill ' + esc(n.status) + '">' + esc(LABEL[n.status] || n.status) + '</span>'
          + (f.has_overdue ? '<span class="pill red">🔴 逾期 ' + f.overdue + '</span>' : '')
          + (f.has_soon ? '<span class="pill warn">🟡 临期</span>' : '')
          + (writable() ? '<span class="pill' + (n.can_edit ? ' blue' : '') + '">'
              + (n.can_edit ? '✎' : '👁') + '</span>' : '')
          + '</div><div class="nc-meta">'
          + '<span>👥 ' + ((n.members || []).length) + '</span>'
          + (kids[n.id] ? '<span>└ ' + kids[n.id].length + ' 子节点</span>' : '')
          + '</div></div><span class="nc-go">›</span></div>'
          + (writable() && n.can_edit
              ? '<div class="nc-acts">'
                + '<button class="btn mini" data-act="add-child" data-id="' + esc(n.id) + '">＋ 子节点</button>'
                + '<button class="btn mini" data-act="invite" data-id="' + esc(n.id) + '">＋ 拉人</button>'
                + '<button class="btn mini" data-act="node-menu" data-id="' + esc(n.id) + '">⋯</button>'
                + '</div>' : '')
          + '</li>' + (folded ? '' : walk(n.id, depth + 1));
      }).join('');
    }
    // ⊞⊟ 已按 v0.18 移到中栏行2（四个视图共用同一个头部），树内不再重复放
    return '<div class="tree"><ul>' + walk('', 0) + '</ul>'
      + (writable() ? '<button class="btn block" data-act="add-child" data-id="">＋ 添加顶层节点</button>' : '')
      + '</div>';
  }

  function side() {
    if (S.tab === 'inbox') return '<aside class="pane side"><div class="empty">左侧点一条待办</div></aside>';
    // §8.4/决策 ㊴：文件视图里点文件 → 右栏换成「文件详情」（不是弹窗）
    if (S.tab === 'files' && S.file) return filePane(S.file);
    if (!S.node) return '<aside class="pane side"><div class="empty">点中间任意节点查看详情</div></aside>';
    var n = S.node;
    var tabs = '<div class="tabs">' + nodeTab('discuss', '💬 讨论')
      + nodeTab('results', '📦 阶段结果') + nodeTab('events', '📜 操作记录') + '</div>';
    var body = S.nodeTab === 'results' ? resultsPane(n)
      : S.nodeTab === 'events' ? '<div class="events">' + ((n.events || []).length
          ? n.events.map(event).join('')
          : '<div class="empty">本节点暂无记录 <button class="btn mini" data-act="load-node-events">加载</button></div>')
        + '</div>'
      : discussPane(n);
    return '<aside class="pane side">'
      + '<div class="pane-head"><h3>' + esc(n.node.title) + '</h3>'
      + '<span class="pill">' + esc(LABEL[n.node.status] || n.node.status) + '</span>'
      // 可编辑标识常驻头部：权限感知信息不进折叠块（§0.16 注、§8.1.2）
      + (writable()
          ? '<span class="pill' + (n.can_edit ? ' blue' : '') + '">'
            + (n.can_edit ? '✎ 可编辑' : '👁 只读') + '</span>'
          : '<span class="pill">🔒 已归档</span>')
      + '<span class="spacer"></span>'
      + '<button class="btn mini" data-act="toggle-node-info">ℹ 节点信息'
      + (S.nodeInfo ? ' ▾' : ' ▸') + '</button>'
      + '</div>'
      + (S.nodeInfo ? nodeInfoBlock(n) : '')
      + taskBlock(n) + tabs + body + '</aside>';
  }

  // 「ℹ 节点信息」折叠块（§0.16#2）：描述 / 成员 / 子节点收进来，默认收起 ——
  // 右栏 520px 里讨论区要与节点头、任务条、我的任务条抢空间，头部只留一行。
  function nodeInfoBlock(n) {
    var kids = (S.flow.tree || []).filter(function (x) { return x.parent_id === n.node.id; });
    var people = ((n.task && n.task.tasks) || []).map(function (t) {
      return '<span class="pill">' + esc(userName(t)) + '</span>';
    }).join('');
    return '<div class="node-info">'
      + '<div class="sect">描述' + (writable() && n.can_edit
          ? '<button class="btn mini" data-act="desc-node">✏ 编辑</button>' : '')
      + '</div><div class="desc">' + esc(n.node.description || '（还没有描述）') + '</div>'
      + '<div class="sect">成员' + (people ? '' : ' <span class="dim">暂无</span>') + '</div>'
      + (people ? '<div class="chips">' + people + '</div>' : '')
      + (kids.length ? '<div class="sect">子节点</div><div class="chips">'
          + kids.map(function (k) {
              return '<button class="btn mini" data-act="open-node" data-id="' + esc(k.id) + '">'
                + esc(k.title) + '</button>'; }).join('') + '</div>' : '')
      + '</div>';
  }
  function nodeTab(key, label) {
    return '<button class="btn tab' + (S.nodeTab === key ? ' on' : '') + '" data-act="node-tab" data-id="'
      + key + '">' + label + '</button>';
  }

  function taskBlock(n) {
    var tasks = (n.task && n.task.tasks) || [];
    if (!tasks.length) return '';
    var rows = tasks.map(function (t) {
      return '<li class="row">' + ava(userName(t))
        + '<span>' + esc(userName(t)) + '</span>'
        + '<span class="pill">' + esc(LABEL[t.state] || t.state) + '</span>'
        + '<span class="dim">' + when(t.effective_deadline) + '</span>'
        + (t.change_count ? '<span class="dim">已改期 ' + t.change_count + ' 次</span>' : '')
        + '</li>';
    }).join('');
    var mine = myTask();
    var bar = '';
    if (writable() && mine) {
      bar = '<div class="acts wrap">'
        + (mine.responded_at ? '' : '<button class="btn pri" data-act="respond">✅ 我已响应</button>')
        + '<button class="btn" data-act="set-handle">🕒 设定处理时限</button>'
        + (mine.responded_at ? '<button class="btn" data-act="reschedule">🕒 改期</button>' : '')
        + '<button class="btn" data-act="handover">➡ 完成并流转</button>'
        + (mine.responded_at && !mine.handle_deadline ? '<span class="pill red">请设定处理时限</span>' : '')
        + '</div>';
    }
    return '<div class="block"><div class="sect">任务 <span class="dim">'
      + esc(n.task.summary || '') + '</span></div><ul>' + rows + '</ul>' + bar + '</div>';
  }

  function discussPane(n) {
    var msgs = n.messages || [];
    var html = msgs.filter(function (m) { return !m.parent_id; }).map(function (m) {
      return msg(m, false) + msgs.filter(function (r) { return r.parent_id === m.id; })
        .map(function (r) { return msg(r, true); }).join('');
    }).join('');
    var chips = S.attach.map(function (a, i) {
      return '<span class="pill">📎 ' + esc(a.name)
        + '<button class="x" data-act="drop-attach" data-id="' + i + '">✕</button></span>';
    }).join('') + S.mentions.map(function (u, i) {
      return '<span class="pill blue">@' + esc(userName(u))
        + '<button class="x" data-act="drop-mention" data-id="' + i + '">✕</button></span>';
    }).join('');
    var composer;
    if (writable() && n.can_edit) {
      composer = '<div class="composer">' + (chips ? '<div class="chips">' + chips + '</div>' : '')
        + (S.replyTo ? '<div class="dim">正在批注：' + esc(S.replyTo.text)
            + ' <button class="btn mini" data-act="cancel-reply">取消</button></div>' : '')
        + '<textarea id="msgInput" rows="2" data-tip="Enter 发送 · Shift+Enter 换行 ·'
        + ' @ 可提及同事；发正文即视为已响应任务" placeholder="'
        + (S.replyTo ? '写下批注（Enter 发送 · Shift+Enter 换行）'
                     : '说点什么（Enter 发送 · Shift+Enter 换行 · @ 提及同事）') + '">'
        + esc(S.msgDraft) + '</textarea>'
        + '<div class="acts"><button class="btn mini" data-act="pick-attach">📎</button>'
        + '<button class="btn mini" data-act="pick-mention">@</button>'
        + '<button class="btn pri" data-act="send">发送</button></div></div>';
    } else {
      composer = '<div class="empty">' + (writable()
        ? '👁 你对该节点只读，无法参与讨论'
        : '🔒 流程已归档（只读），无法参与讨论') + '</div>';
    }
    return '<div class="discuss">' + (html || '<div class="empty">还没有讨论</div>') + '</div>' + composer;
  }

  function msg(m, reply) {
    var files = (m.files || []).map(function (f) {
      return '<button class="btn mini" data-act="open-file" data-id="' + esc(f.id) + '">📎 '
        + esc(f.display_name || f.name || '') + '</button>';
    }).join('');
    var mentions = (m.mentions || []).length
      ? '<div class="chips">' + m.mentions.map(function (u) {
          return '<span class="pill blue">@' + esc(userName(u)) + '</span>'; }).join('') + '</div>' : '';
    var acts = '';
    if (!m.deleted_at && writable() && (S.node.can_edit || m.userid === S.me.userid)) {
      acts = '<span class="acts">'
        + '<button class="btn mini" data-act="reply" data-id="' + esc(m.id) + '">批注</button>'
        + '<button class="btn mini danger" data-act="delete-msg" data-id="' + esc(m.id) + '">'
        + (m.userid === S.me.userid ? '撤回' : '删除') + '</button></span>';
    }
    return '<div class="msg' + (reply ? ' reply' : '') + '">' + ava(userName(m))
      + '<div class="body"><div class="meta">' + esc(userName(m))
      + '<span class="dim">' + when(m.created_at) + '</span>' + acts + '</div>'
      + '<div>' + (m.deleted_at ? '<span class="dim">（已删除）</span>' : esc(m.content)) + '</div>'
      + (files ? '<div class="chips">' + files + '</div>' : '') + mentions + '</div></div>';
  }

  function resultsPane(n) {
    var rows = (n.results || []).map(function (f) {
      return '<li class="row"><span>' + esc(f.display_name) + '</span>'
        + (f.is_current ? '<span class="pill ok">当前结论</span>' : '')
        + '<span class="dim">' + size(f.size) + '</span>'
        + '<span class="acts"><button class="btn mini" data-act="download" data-id="' + esc(f.id) + '">下载</button>'
        + (writable() && n.can_edit && !f.is_current
            ? '<button class="btn mini" data-act="mark-current" data-id="' + esc(f.id) + '">标记当前</button>' : '')
        + (writable() && n.can_edit
            ? '<button class="btn mini danger" data-act="delete-file" data-id="' + esc(f.id) + '">删除</button>' : '')
        + '</span></li>';
    }).join('');
    return '<div class="block"><div class="sect">阶段结论说明'
      + (writable() && n.can_edit ? '<button class="btn mini" data-act="edit-note">✏ 编辑</button>' : '')
      + '</div><div class="dim">' + esc(n.node.result_note || '还没有说明') + '</div></div>'
      + '<ul class="rows">' + (rows || '<li class="empty">还没有阶段结果</li>') + '</ul>'
      + (writable() && n.can_edit ? '<button class="btn block" data-act="upload-result">＋ 上传阶段结果</button>' : '');
  }

  function flowTitleOf(id) {
    var hit = find(S.flows || [], function (f) { return f.id === id; });
    return (hit && hit.title) || '';
  }
  function fileById(id) {
    return find(S.files || [], function (f) { return f.id === id; }) || null;
  }
  function fileActions(f) {
    return f.deleted_at
      ? (writable()
          ? '<button class="btn mini" data-act="restore-file" data-id="' + esc(f.id) + '">↺ 恢复</button>'
            + (S.flow.can_owner_act
                ? '<button class="btn mini danger" data-act="purge-file" data-id="' + esc(f.id) + '">彻底删除</button>' : '')
          : '<span class="dim">🔒 归档流程回收站只读</span>')
      : '<button class="btn mini" data-act="download" data-id="' + esc(f.id) + '">下载</button>'
        + (writable() && f.userid === S.me.userid
            ? '<button class="btn mini danger" data-act="delete-file" data-id="' + esc(f.id) + '">删除</button>' : '');
  }
  // 列表行：整行可点 → 右栏切「文件详情」（决策 ㊴）；行内按钮照旧（closest 命中内层）
  function fileRow(f) {
    return '<li class="row file' + (S.file && S.file.id === f.id ? ' on' : '')
      + '" data-act="select-file" data-id="' + esc(f.id) + '">'
      + '<span>' + esc(f.display_name) + '</span>'
      + '<span class="pill">' + (f.kind === 'result' ? '阶段结果' : '讨论附件') + '</span>'
      + '<span class="dim">' + esc(f.node_title || '') + ' · ' + size(f.size)
      + (f.remain_days !== undefined ? ' · 剩余 ' + f.remain_days + ' 天' : '') + '</span>'
      + '<span class="acts">' + fileActions(f) + '</span></li>';
  }
  // 分组视图（决策 ㊴）：跨流程 = 流程 → 节点 → 文件；单流程 = 节点 → 文件
  function fileRows() {
    if (!S.files.length) return '<li class="empty">还没有文件</li>';
    if (S.fileView !== 'group') return S.files.map(fileRow).join('');
    var byFlow = {}, order = [];
    S.files.forEach(function (f) {
      var fk = S.scope === 'all' ? (flowTitleOf(f.flow_id) || f.flow_id || '') : '';
      if (!byFlow[fk]) { byFlow[fk] = {}; order.push(fk); }
      var nk = f.node_title || '（无节点）';
      (byFlow[fk][nk] = byFlow[fk][nk] || []).push(f);
    });
    return order.map(function (fk) {
      var html = fk ? '<li class="group-head">📁 ' + esc(fk) + '</li>' : '';
      Object.keys(byFlow[fk]).forEach(function (nk) {
        html += '<li class="group-head sub">' + esc(nk) + '</li>'
          + byFlow[fk][nk].map(fileRow).join('');
      });
      return html;
    }).join('');
  }
  // 右栏「文件详情」（决策 ㊴㊷：不是弹窗，与"点节点切右栏"同一套直觉）
  function filePane(f) {
    var trash = !!f.deleted_at;
    return '<aside class="pane side">'
      + '<div class="pane-head"><h3>' + esc(f.display_name) + '</h3>'
      + '<span class="pill">' + (f.kind === 'result' ? '阶段结果' : '讨论附件') + '</span>'
      + (f.is_current ? '<span class="pill ok">当前结论</span>' : '')
      + '<span class="spacer"></span>'
      + '<button class="btn mini" data-act="close-file">✕</button></div>'
      + '<ul class="rows">'
      + '<li class="row"><span class="dim">流程</span><span>'
      + esc(flowTitleOf(f.flow_id) || '—') + '</span></li>'
      + '<li class="row"><span class="dim">节点</span><span>' + esc(f.node_title || '—') + '</span></li>'
      + '<li class="row"><span class="dim">上传</span><span>'
      + esc(userName(f, f.name_of_user) || '—') + '<span class="dim"> · '
      + when(f.created_at) + '</span></span></li>'
      + '<li class="row"><span class="dim">大小</span><span>' + size(f.size)
      + (f.remain_days !== undefined ? ' · 剩余 ' + f.remain_days + ' 天' : '') + '</span></li>'
      + '</ul>'
      + '<div class="acts">'
      + '<button class="btn" data-act="open-file" data-id="' + esc(f.id) + '">👁 预览</button>'
      + '<button class="btn" data-act="download" data-id="' + esc(f.id) + '">⬇ 下载</button>'
      + (trash
          ? fileActions(f)
          : (writable() && f.kind === 'result' && !f.is_current
              ? '<button class="btn" data-act="file-current" data-id="' + esc(f.id)
                + '">★ 标记为当前结论</button>' : ''))
      + '</div>'
      + (f.node_id
          ? '<button class="btn block" data-act="file-source" data-id="' + esc(f.id)
            + '">↗ 来源 → 在节点中打开</button>' : '')
      + '</aside>';
  }

  function filesPane() {
    return '<div class="pane-head">'
      + (S.scope === 'all'
          ? '<button class="btn mini" data-act="scope-flow">只看本流程</button>'
          : '<button class="btn mini" data-act="scope-all">📁 全部文件</button>')
      + '<label class="mini"><input type="checkbox" data-act="toggle-trash"'
      + (S.trash ? ' checked' : '') + '> 回收站</label>'
      + '<button class="btn mini" data-act="export-zip"'
      + (S.trash ? ' hidden' : '') + '>📦 打包下载</button>'
      + (S.trash && writable() && S.flow.can_owner_act
          ? '<button class="btn mini danger" data-act="clear-trash">清空回收站</button>' : '')
      + '</div>'
      + '<div class="filter-row">'
      + '<input type="search" id="fileSearch" data-act="file-search"'
      + ' placeholder="🔍 搜索文件名" value="' + esc(S.fileFilters.q) + '">'
      + '<button class="btn mini" data-act="toggle-filters">筛选 ▾'
      + (activeFilters() && !S.filterOpen
          ? '<span class="pill blue">' + activeFilters() + '</span>' : '')
      + '</button>'
      // §8.4 分组 / 平铺（决策 74 的 view=group|flat，缺省 group）
      + '<button class="btn mini" data-act="toggle-file-view">'
      + (S.fileView === 'group' ? '⊞ 分组' : '☰ 平铺') + '</button>'
      + (S.filterOpen ? filterPanel() : '')
      + '</div><ul class="rows">' + fileRows() + '</ul>';
  }

  // 已启用的筛选项数（搜索框常驻，不计入 —— 否则它永远"已启用 1 项"）
  function activeFilters() {
    var f = S.fileFilters, n = 0;
    ['kind', 'uploader', 'node', 'time'].forEach(function (k) { if (f[k]) n += 1; });
    if (f.sort && f.sort !== 'time_desc') n += 1;      // 默认排序不算"已启用"
    return n;
  }
  // 与后端白名单一一对应：agent/collab/service.py 的 FILE_SORTS / FILE_TIME_RANGES。
  // 改一边必须改另一边 —— 静态回归 test_file_filter_options_match_backend 会拦。
  var SORTS = [['time_desc', '最新在前'], ['time_asc', '最早在前'],
               ['name', '按名称'], ['size_desc', '最大在前'], ['size_asc', '最小在前']];
  var TIMES = [['7d', '近 7 天'], ['30d', '近 30 天'], ['90d', '近 90 天']];

  // §8.4③「流程 ▾」多选：候选 = 全部可见流程（含归档），带文件数与容量。
  // 缺省（没点过）= 全选；「清空」= 一个都不选（用 `flows=-` 传给后端）。
  function flowPicker() {
    var list = (S.fileFacets && S.fileFacets.flows) || [];
    if (!list.length) return '';
    var picked = S.fileFilters.flows || [];
    function on(id) { return !picked.length || picked.indexOf(id) >= 0; }
    return '<div class="filters flow-pick"><div class="sect">流程'
      + '<button class="btn mini" data-act="flow-pick-all">全选</button>'
      + '<button class="btn mini" data-act="flow-pick-none">清空</button></div>'
      + list.map(function (f) {
          return '<label class="mini"><input type="checkbox" data-act="pick-flow"'
            + ' data-id="' + esc(f.id) + '"' + (on(f.id) ? ' checked' : '') + '> '
            + esc(f.title || f.id)
            + (f.status === 'archived' ? '（已归档）' : '')
            + '<span class="dim">' + f.count + ' 个 · ' + size(f.size) + '</span></label>';
        }).join('') + '</div>';
  }
  // 节点筛选：跨流程用 facets 的 `flow::node` 复合键（决策 72），单流程直接用树的节点
  function nodeOptions() {
    var cur = S.fileFilters.node, opts = [];
    if (S.scope === 'all') {
      ((S.fileFacets && S.fileFacets.nodes) || []).forEach(function (n) {
        opts.push('<option value="' + esc(n.key) + '"' + (n.key === cur ? ' selected' : '') + '>'
          + esc((n.flow_title ? n.flow_title + ' · ' : '') + n.title) + '</option>');
      });
    } else {
      ((S.flow && S.flow.nodes) || []).forEach(function (n) {
        opts.push('<option value="' + esc(n.id) + '"' + (n.id === cur ? ' selected' : '') + '>'
          + esc(n.title) + '</option>');
      });
    }
    return opts.join('');
  }

  function filterPanel() {
    var f = S.fileFilters, facets = S.fileFacets || {};
    var kinds = facets.by_kind || {}, users = facets.by_uploader || {};
    var KIND_LABEL = { result: '阶段结果', discussion: '讨论附件' };
    function options(map, label) {
      return Object.keys(map).sort().map(function (k) {
        return '<option value="' + esc(k) + '"' + (k === label.current ? ' selected' : '')
          + '>' + esc(label.text(k)) + '（' + map[k] + '）</option>';
      }).join('');
    }
    return '<div class="filters">'
      + '<label class="mini">类型<select data-act="filter-kind"><option value="">全部</option>'
      + options(kinds, { current: f.kind,
                         text: function (k) { return KIND_LABEL[k] || k; } })
      + '</select></label>'
      + '<label class="mini">上传人<select data-act="filter-uploader">'
      + '<option value="">全部</option>'
      + '<option value="' + esc(S.me.userid) + '"'
      + (f.uploader === S.me.userid ? ' selected' : '') + '>仅我上传</option>'
      + options(users, { current: f.uploader, text: nameOf })
      + '</select></label>'
      // §8.4③：跨流程才出现「流程 ▾」多选（与左栏 Tab/搜索解耦，决策 ㊶）
      + (S.scope === 'all' ? flowPicker() : '')
      // 节点筛选：跨流程用 `flow::node` 复合键（决策 72），单流程用裸节点 id
      + '<label class="mini">节点<select data-act="filter-node"><option value="">全部</option>'
      + nodeOptions() + '</select></label>'
      + '<label class="mini">时间<select data-act="filter-time">'
      + '<option value="">全部时间</option>'
      + TIMES.map(function (p) {
          return '<option value="' + p[0] + '"' + (f.time === p[0] ? ' selected' : '') + '>'
            + p[1] + '</option>'; }).join('') + '</select></label>'
      + '<label class="mini">排序<select data-act="filter-sort">'
      + SORTS.map(function (p) {
          return '<option value="' + p[0] + '"' + (f.sort === p[0] ? ' selected' : '') + '>'
            + p[1] + '</option>'; }).join('') + '</select></label>'
      + (activeFilters()
          ? '<button class="btn mini" data-act="reset-filters">重置</button>' : '')
      + '</div>';
  }

  function inboxPane() {
    var inbox = S.inbox || { groups: [] };
    var html = (inbox.groups || []).filter(function (g) { return g.count; }).map(function (g) {
      var items = g.items.map(function (it) {
        if (it.kind === 'mention') {
          return '<li class="row"><b>' + esc(userName(it)) + '</b>@了你：' + esc(it.content)
            + '<span class="acts"><button class="btn mini" data-act="open-node-in-flow" data-flow="'
            + esc(it.flow_id) + '" data-id="' + esc(it.node_id) + '">查看</button></span></li>';
        }
        if (it.kind === 'escalated') {
          return '<li class="row"><b>' + esc(it.flow_title || '') + '</b> · ' + esc(it.node_title || '')
            + ' 逾期 ' + Math.round((it.overdue_ms || 0) / 3600000) + ' 小时'
            + '<span class="acts"><button class="btn mini" data-act="nudge" data-id="' + esc(it.id) + '">催办</button>'
            + '<button class="btn mini" data-act="reassign" data-id="' + esc(it.id) + '">改派</button>'
            + '<button class="btn mini danger" data-act="close-task" data-id="' + esc(it.id) + '">关闭</button></span></li>';
        }
        return '<li class="row"><span class="pill">' + esc(LABEL[it.state] || it.state) + '</span>'
          + esc(it.flow_title || '') + ' · ' + esc(it.node_title || '')
          + '<span class="dim">截止 ' + when(it.deadline) + '</span>'
          + '<span class="acts"><button class="btn mini" data-act="open-node-in-flow" data-flow="'
          + esc(it.flow_id) + '" data-id="' + esc(it.node_id) + '">打开</button></span></li>';
      }).join('');
      return '<div class="block"><div class="sect">' + esc(g.label)
        + '<span class="pill">' + g.count + '</span></div><ul>' + items + '</ul></div>';
    }).join('');
    return '<section class="pane mid"><div class="pane-head"><h2>＠ 我的待办</h2>'
      + (inbox.badge ? '<span class="pill red">' + inbox.badge + '</span>' : '')
      + (inbox.has_more ? '<button class="btn" data-act="inbox-more">加载更多</button>' : '')
      + '</div>' + (html || '<div class="empty">没有待办</div>') + '</section>';
  }

  // 操作记录文案（§8.5）。键 = 后端 `events.action` 枚举（agent/collab/store.py 的
  // EVENT_ACTIONS）—— 静态回归会逐条比对，**漏一个就红**：这就是"操作记录里显示
  // 英文 node.create"那次事故留下的护栏。
  var ACTION_LABEL = {
    'node.create': '新建节点', 'node.rename': '节点改名', 'node.desc': '修改节点描述',
    'node.status': '改节点状态', 'node.delete': '删除节点',
    'node.handover': '完成并流转', 'node.complete': '标记节点完成',
    'member.add': '拉人进节点', 'member.remove': '移出流程成员',
    'flow.create': '发起流程', 'flow.rename': '流程改名',
    'flow.archive': '归档流程', 'flow.unarchive': '取消归档',
    'file.upload': '上传文件', 'file.delete': '删除文件（进回收站）',
    'file.restore': '恢复文件', 'file.purge': '彻底删除文件',
    'file.mark_current': '标记当前结论',
    'message.recall': '撤回讨论', 'message.delete': '删除讨论',
    'task.handle_deadline': '设定处理时限', 'task.owner_action': '发起人处置任务',
    'task.escalate': '逾期升级'
  };
  var OWNER_ACTION = { nudge: '催办', reassign: '改派', close: '关闭任务' };
  // 交接目标与当前节点的关系（后端 handover_targets 的 relation 枚举）
  var RELATION = { parent: '（返回上一级）', child: '（下延子节点）', sibling: '（同级节点）' };

  // 变更摘要（§8.2：操作记录含 actor_name / action / 变更摘要）——
  // 只认已知键：未知键**不显示**，绝不把英文键名或内部 id 漏到界面上。
  function eventSummary(e) {
    var d = e && e.detail;
    if (!d || typeof d !== 'object') return '';
    var bits = [];
    if (d.title) bits.push('「' + d.title + '」');
    if (d.file) bits.push('文件「' + d.file + '」');
    if (d.userids && d.userids.length) bits.push('涉及 ' + d.userids.length + ' 人');
    if (d.action && OWNER_ACTION[d.action]) bits.push(OWNER_ACTION[d.action]);
    if (d.to_node) {
      bits.push('流转到「' + d.to_node + '」'
        + (d.owner_name || d.owner ? '（负责人 ' + (d.owner_name || d.owner) + '）' : ''));
    }
    if (d.from !== undefined && d.to !== undefined && d.from !== d.to) {
      bits.push((LABEL[d.from] || d.from || '') + ' → ' + (LABEL[d.to] || d.to || ''));
    }
    if (d.reason) bits.push('理由：' + d.reason);
    return bits.length ? ' <span class="dim">· ' + esc(bits.join(' · ')) + '</span>' : '';
  }

  function event(e) {
    // 文案表兜不住时给「操作」而不是英文原文 —— 宁可模糊，也不要让用户看见 node.create
    return '<div class="ev"><span class="dim">' + when(e.created_at) + '</span> <b>'
      + esc(userName(e.actor_id, e.actor_name)) + '</b> '
      + esc(ACTION_LABEL[e.action] || '操作') + eventSummary(e) + '</div>';
  }

  // --- 弹层 -------------------------------------------------------------------

  // 危险操作的两段式（§8.9#6）：先展开文案，再点"确认执行"；文案按 §0.15#4 写
  function dangerRow(key, label, hint) {
    var on = S.confirmDanger === key;
    return '<div class="danger-row">'
      + '<button class="btn block danger" data-act="flow-danger" data-id="' + key + '">'
      + label + (on ? ' ▾' : '') + '</button>'
      + (on ? '<div class="warn-note">' + esc(hint) + '</div>'
              + '<button class="btn block danger" data-act="flow-danger-go" data-id="' + key
              + '">确认执行</button>'
              + '<button class="btn block" data-act="flow-danger-cancel">取消</button>' : '')
      + '</div>';
  }
  // 逐项操作的弹层不需要"确定"按钮（成员面板、流程设置）
  function listSheet() { return S.sheet === 'members' || S.sheet === 'settings'; }

  function sheet() {
    if (!S.sheet) return '';
    var body = '';
    if (S.sheet === 'new-flow') {
      body = fld('flowTitle', '流程名称', '') + fld('flowDesc', '说明（可选）', '', true)
        + '<div class="dim">选择参与人（可搜索；你自己已默认选中）</div>' + picker()
        + '<label class="mini"><input type="checkbox" id="flowNotify" checked> 发起后通知成员</label>';
    } else if (S.sheet === 'add-child') {
      body = fld('nodeTitle', '节点名称', '');
    } else if (S.sheet === 'rename-node') {
      body = fld('nodeTitle', '节点名称', S.node.node.title);
    } else if (S.sheet === 'desc-node') {
      body = '<textarea id="nodeDesc" rows="3">' + esc(S.node.node.description || '') + '</textarea>';
    } else if (S.sheet === 'rename-flow') {
      body = fld('flowTitle', '流程名称', S.flow.flow.title);
    } else if (S.sheet === 'status') {
      body = ['pending', 'doing', 'done', 'closed'].map(function (s) {
        return '<button class="btn block" data-act="set-status" data-id="' + s + '">' + LABEL[s]
          + ((s === 'done' || s === 'closed') ? '<span class="dim">（会关闭该节点未完成任务）</span>' : '')
          + '</button>';
      }).join('');
    } else if (S.sheet === 'node-menu') {
      // 「删除节点」**不在这里**（§8.2 v0.19）：不可逆操作收进流程「⋯ 更多」，
      // 避免在节点树这种高频点击处误触
      body = ['rename-node:改名', 'desc-node:改描述', 'status:改状态',
              'edit-note:阶段结论说明'].map(function (pair) {
        var parts = pair.split(':');
        return '<button class="btn block' + (parts[0] === 'delete-node' ? ' danger' : '')
          + '" data-act="' + parts[0] + '">' + parts[1] + '</button>';
      }).join('');
    } else if (S.sheet === 'invite') {
      body = '<div class="dim">拉进来立即成为流程成员 + 节点成员，并同时派一条任务</div>' + picker()
        + preset('inviteDeadline', ['1h', '4h', '1d', '3d', 'none'], '1d');
    } else if (S.sheet === 'mention') {
      body = '<div class="dim">提及只发通知，不授予编辑权（仅流程成员）</div>'
        + picker(true, 'flow');
    } else if (S.sheet === 'attach') {
      body = '<input type="file" id="attachInput" multiple>';
    } else if (S.sheet === 'set-handle' || S.sheet === 'reschedule') {
      body = preset('handleDeadline', ['1d', '2d', '3d', '1w'], '1d')
        + (S.sheet === 'reschedule'
            ? '<textarea id="reReason" rows="2" placeholder="改期理由（必填）"></textarea>' : '');
    } else if (S.sheet === 'handover') {
      var o = S.handover || { targets: [], owners: [], unfinished: [] };
      body = (o.unfinished.length ? '<div class="pill warn">⚠️ 还有 ' + o.unfinished.length
          + ' 位成员未完成：' + o.unfinished.map(function (u) { return esc(userName(u)); }).join('、')
          + '（不阻断，流转后他们的任务会被关闭）</div>' : '')
        + '<select id="handoverMode"><option value="existing">流转到已有节点</option>'
        + '<option value="new">＋ 新建下一个节点</option>'
        + '<option value="done">仅标记完成（不流转）</option></select>'
        + '<select id="handoverTarget">' + o.targets.map(function (t) {
            return '<option value="' + esc(t.id) + '">' + esc(t.title)
              + (RELATION[t.relation] || '') + '</option>'; }).join('') + '</select>'
        + fld('handoverTitle', '新节点名称（选"新建"时填）', '')
        + '<select id="handoverOwner">' + o.owners.map(function (m) {
            return '<option value="' + esc(m.userid) + '">' + esc(userName(m))
              + '</option>'; }).join('')
        + '</select>' + preset('handoverDeadline', ['1h', '4h', '1d', '3d', 'none'], '1d');
    } else if (S.sheet === 'settings') {
      var st = S.flow.stats || {};
      var arch = S.flow.flow.status === 'archived';
      var picked = S.node && S.node.node;
      body = '<div class="block"><div class="sect">流程统计</div><ul class="rows">'
        + '<li class="row"><span>节点</span><span class="dim">' + (st.nodes || 0) + ' 个</span></li>'
        + '<li class="row"><span>成员</span><span class="dim">' + (st.members || 0) + ' 人</span></li>'
        + '<li class="row"><span>完成度</span><span class="dim">' + (st.percent || 0)
        + '%（' + (st.done_nodes || 0) + ' / ' + (st.nodes || 0) + ' 节点）</span></li>'
        + '<li class="row"><span>未完成任务</span><span class="dim">' + (st.open_tasks || 0)
        + ' 个（其中你的 ' + (st.my_open_tasks || 0) + ' 个）</span></li></ul></div>'
        + '<button class="btn block" data-act="rename-flow">✏ 流程改名</button>'
        + dangerRow(arch ? 'unarchive' : 'archive',
            arch ? '⟳ 取消归档' : '📦 归档流程',
            arch ? '将恢复 ' + (st.archived_closed || 0) + ' 个因归档关闭的任务'
                 : '将关闭 ' + (st.open_tasks || 0) + ' 个未完成任务（其中你的 '
                   + (st.my_open_tasks || 0) + ' 个）')
        + dangerRow('delete-node', '🗑 删除当前节点',
            picked ? '将删除「' + picked.title + '」及其子节点，文件进回收站'
                   : '先在中栏选中一个节点再回来')
        + '<div class="dim">导出：见「📁 文件」页的「📦 打包下载」</div>';
    } else if (S.sheet === 'members') {
      var roster = S.flow.members || [];
      body = '<div class="dim">共 ' + roster.length + ' 人。移出后他将立即失去本流程的'
        + '查看与编辑权，其未完成任务会被关闭（文件与讨论保留）。</div>'
        + '<ul class="rows">' + roster.map(function (m) {
            var isCreator = m.userid === S.flow.flow.creator_id;
            var canRemove = S.flow.can_owner_act && writable() && !isCreator;
            var acts = '';
            if (canRemove && S.confirmRemove === m.userid) {
              // 两段式：先点「移出」，再点「确认移出」（§8.9#6：破坏性操作不得单击生效）
              acts = '<span class="acts">'
                + '<button class="btn mini danger" data-act="remove-member-confirm" data-id="'
                + esc(m.userid) + '">确认移出</button>'
                + '<button class="btn mini" data-act="remove-member-cancel">取消</button></span>';
            } else if (canRemove) {
              acts = '<span class="acts"><button class="btn mini" data-act="remove-member" data-id="'
                + esc(m.userid) + '">移出</button></span>';
            } else if (isCreator) {
              acts = '<span class="dim">发起人</span>';
            }
            return '<li class="row"><span>' + esc(userName(m))
              + (m.userid === S.me.userid ? '<span class="dim">（我）</span>' : '')
              + '</span>' + acts + '</li>';
          }).join('') + '</ul>';
    } else if (S.sheet === 'reassign') {
      body = picker(false, 'flow');          // 改派只能转给流程内的人
    } else if (S.sheet === 'close-task') {
      body = '<textarea id="closeReason" rows="2" placeholder="原因（可选）"></textarea>';
    }
    return '<div class="mask" data-act="close-sheet"></div><div class="sheet">'
      + '<div class="pane-head"><b>' + esc(sheetTitle()) + '</b><span class="spacer"></span>'
      + '<button class="btn mini" data-act="close-sheet">✕</button></div>'
      + '<div class="sheet-body">' + body + '</div>'
      + '<div class="pane-head"><button class="btn" data-act="close-sheet">'
      + (listSheet() ? '关闭' : '取消') + '</button>'
      + (listSheet() ? '' : '<button class="btn pri" data-act="sheet-confirm">确定</button>')
      + '</div></div>';
  }
  function sheetTitle() {
    return {
      'new-flow': '发起流程', 'add-child': '新建子节点', 'rename-node': '节点改名',
      'desc-node': '节点描述', 'rename-flow': '流程改名', 'status': '改节点状态',
      'node-menu': '节点操作', 'invite': '拉人进节点', 'mention': '@ 提及流程成员',
      'attach': '添加附件', 'set-handle': '设定处理时限', 'reschedule': '改期',
      'handover': '完成并流转', 'reassign': '改派任务', 'close-task': '关闭任务',
      'members': '流程成员', 'settings': '流程设置'
    }[S.sheet] || '';
  }
  function fld(id, label, value, area) {
    return '<label class="fld"><span class="mini">' + esc(label) + '</span>'
      + (area ? '<textarea id="' + id + '" rows="2">' + esc(value) + '</textarea>'
              : '<input id="' + id + '" value="' + esc(value) + '">') + '</label>';
  }
  function preset(id, keys, chosen) {
    return '<select id="' + id + '">' + keys.map(function (k) {
      return '<option value="' + k + '"' + (k === chosen ? ' selected' : '') + '>'
        + (PRESET[k] || k) + '</option>'; }).join('') + '</select>';
  }
  // 候选名单来自 S.directory（企微通讯录 ∪ 流程成员 ∪ 自己），**不是**
  // S.flow.members —— 那是"已在本流程的人"：发起流程时还不存在，拉人时又不含新人。
  // source='flow' 只列流程成员（@提及 / 改派任务：这两件事的对象必须在流程里，
  // 给流程外的人发通知等于让他点开一个自己看不到的流程）；默认列企微通讯录
  // （发起流程 / 拉人：对象正是"还没进流程的人"）。
  function picker(single, source) {
    var fromFlow = source === 'flow';
    var people = fromFlow ? ((S.flow && S.flow.members) || []) : (S.directory || []);
    var inFlow = {};
    ((S.flow && S.flow.members) || []).forEach(function (m) { inFlow[m.userid] = true; });
    var boxes = people.map(function (u) {
      return '<label><input type="checkbox" data-act="pick-member" value="' + esc(u.userid)
        + '"' + (u.userid === S.me.userid ? ' checked' : '') + '> '
        + esc(userName(u))
        // 部门来自 wecom_user_details.json（权限页同步的那份）；没有就不显示。
        // 过滤是拿整行文本做匹配的，所以"按部门搜人"不需要额外逻辑。
        + (u.department ? '<span class="dim">（' + esc(u.department) + '）</span>' : '')
        + (inFlow[u.userid] ? '<span class="dim">（已在流程）</span>' : '') + '</label>';
    }).join('');
    return '<div class="picker"' + (single ? ' data-single="1"' : '') + '>'
      + '<input type="search" data-act="pick-filter" placeholder="搜索姓名 / 部门 / userid" value="'
      + esc(S.pickQuery || '') + '">'
      + (boxes || '<div class="dim">'
          + (fromFlow ? '流程里还没有其他人'
             : (S.directory && S.directory.length ? '没有可选的人' : '名单加载中…')) + '</div>')
      + '</div>';
  }
  // 打包下载（§8.4）：先取第 1 卷，从响应头读到总卷数，再逐卷取其余分卷。
  // 逐卷而不是一次要全部：单卷有上限，浏览器/企微不会因为一个超大响应卡住。
  function saveBlob(blob, name) {
    var link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = name;
    document.body.appendChild(link);
    link.click();
    setTimeout(function () { URL.revokeObjectURL(link.href); link.remove(); }, 1000);
  }
  function downloadVolumes(url, index) {
    var i = index || 0;
    fetch(url.replace(/volume=\d+/, 'volume=' + i), { credentials: 'same-origin' })
      .then(function (res) {
        if (!res.ok) {
          return res.text().then(function (text) {
            var data = null;
            try { data = JSON.parse(text); } catch (e) { data = null; }
            throw new Error((data && data.message) || ('打包下载失败（' + res.status + '）'));
          });
        }
        var total = parseInt(res.headers.get('X-Collab-Volumes') || '1', 10);
        var name = 'collab.zip';
        var matched = /filename\*=UTF-8''([^;]+)/.exec(res.headers.get('Content-Disposition') || '');
        if (matched) { try { name = decodeURIComponent(matched[1]); } catch (e) {} }
        return res.blob().then(function (blob) {
          saveBlob(blob, name);
          return total - 1 - i;                      // 还剩几卷
        });
      })
      .then(function (rest) {
        if (rest > 0) {
          toast('已下载第 ' + (i + 1) + ' 卷，正在继续…');
          setTimeout(function () { downloadVolumes(url, i + 1); }, 800);
        } else if (i > 0) {
          toast('打包下载完成（共 ' + (i + 1) + ' 卷）');
        }
      })
      .catch(function (err) { toast((err && err.message) || '打包下载失败', 'error'); });
  }
  function toastHtml() {
    return S.toast ? '<div class="toast ' + esc(S.toast.kind) + '">' + esc(S.toast.message) + '</div>' : '';
  }

  // --- 动作 -------------------------------------------------------------------

  function picked() {
    var out = [];
    document.querySelectorAll('.picker input[data-act="pick-member"]:checked').forEach(function (box) {
      var name = '';
      (S.flow.members || []).forEach(function (m) { if (m.userid === box.value) name = m.name; });
      out.push({ userid: box.value, name: name });
    });
    return out;
  }
  function pickUpload(nodeId, kind) {
    var input = document.createElement('input');
    input.type = 'file';
    input.onchange = function () {
      if (!input.files || !input.files.length) return;
      var form = new FormData();
      form.append('flow', S.flow.flow.id);
      form.append('node', nodeId);
      form.append('kind', kind);
      form.append('file', input.files[0], input.files[0].name);
      request('/api/collab/files', { method: 'POST', body: form })
        .then(reload).catch(fail);
    };
    input.click();
  }

  function confirm() {
    var sheet = S.sheet;
    var i;
    if (sheet === 'new-flow') {
      var title = ($('flowTitle') || {}).value || '';
      if (!title.trim()) { toast('请填写流程名称', 'error'); return; }
      var chosen = picked();
      var names = {};
      for (i = 0; i < chosen.length; i += 1) names[chosen[i].userid] = chosen[i].name;
      run('/api/collab/flows', { title: title.trim(),
        description: ($('flowDesc') || {}).value || '',
        members: chosen.map(function (c) { return c.userid; }), names: names,
        notify: ($('flowNotify') || {}).checked !== false }, function (data) {
          closeSheet();
          return loadFlows().then(function () { return openFlow(data.flow_id); });
        });
      return;
    }
    if (sheet === 'add-child') {
      run('/api/collab/nodes', { flow: S.flow.flow.id, parent: S.sheetData.parent || '',
        title: ($('nodeTitle') || {}).value || '' }, function () { closeSheet(); return reload(); });
      return;
    }
    if (sheet === 'rename-node') {
      run('/api/collab/node', { flow: S.flow.flow.id, node: S.node.node.id, action: 'rename',
        title: ($('nodeTitle') || {}).value || '' }, function () { closeSheet(); return reload(); });
      return;
    }
    if (sheet === 'desc-node') {
      run('/api/collab/node', { flow: S.flow.flow.id, node: S.node.node.id, action: 'describe',
        description: ($('nodeDesc') || {}).value || '' }, function () { closeSheet(); return reload(); });
      return;
    }
    if (sheet === 'rename-flow') {
      run('/api/collab/flow', { flow: S.flow.flow.id, action: 'rename',
        title: ($('flowTitle') || {}).value || '' }, function () { closeSheet(); return reload(); });
      return;
    }
    if (sheet === 'invite') {
      var chosen = picked();
      if (!chosen.length) { toast('请选择要拉进来的人', 'error'); return; }
      var names = {};
      for (i = 0; i < chosen.length; i += 1) names[chosen[i].userid] = chosen[i].name;
      run('/api/collab/invite', { flow: S.flow.flow.id, node: S.sheetData.node,
        userids: chosen.map(function (c) { return c.userid; }), names: names,
        respond_deadline: ($('inviteDeadline') || {}).value || 'none' },
        function () { closeSheet(); return reload(); });
      return;
    }
    if (sheet === 'mention') { S.mentions = picked(); closeSheet(); return; }
    if (sheet === 'attach') {
      var files = ($('attachInput') || {}).files || [];
      for (i = 0; i < files.length; i += 1) {
        S.uploads[files[i].name] = files[i];
        S.attach.push({ name: files[i].name });
      }
      closeSheet();
      return;
    }
    if (sheet === 'set-handle' || sheet === 'reschedule') {
      run('/api/collab/task', { flow: S.flow.flow.id, node: S.node.node.id,
        action: sheet === 'set-handle' ? 'handle_deadline' : 'reschedule',
        deadline: ($('handleDeadline') || {}).value || '1d',
        reason: ($('reReason') || {}).value || '' }, function () { closeSheet(); return reload(); });
      return;
    }
    if (sheet === 'handover') {
      run('/api/collab/task', { flow: S.flow.flow.id, node: S.node.node.id, action: 'handover',
        mode: ($('handoverMode') || {}).value || 'existing',
        target_node: ($('handoverTarget') || {}).value || '',
        new_title: ($('handoverTitle') || {}).value || '',
        owner: ($('handoverOwner') || {}).value || '',
        respond_deadline: ($('handoverDeadline') || {}).value || '1d' },
        function () { closeSheet(); return reload(); });
      return;
    }
    if (sheet === 'reassign') {
      var one = picked()[0];
      if (!one) { toast('请选择改派对象', 'error'); return; }
      run('/api/collab/task', { task: S.sheetData.task, action: 'reassign', userid: one.userid },
        function () { closeSheet(); return loadInbox().then(render); });
      return;
    }
    if (sheet === 'close-task') {
      run('/api/collab/task', { task: S.sheetData.task, action: 'close',
        reason: ($('closeReason') || {}).value || '' },
        function () { closeSheet(); return loadInbox().then(render); });
    }
  }

  function openSheet(kind, data) {
    S.sheet = kind; S.sheetData = data || {}; S.pickQuery = ''; render();
    // 首个弹层打开时补一次通讯录加载（失败也不阻断，选人器会提示名单加载中）
    if (!S.directory.length) loadDirectory().then(render).catch(function () {});
  }
  function closeSheet() {
    S.sheet = null; S.sheetData = {}; S.confirmRemove = null; S.confirmDanger = null;
    render();
  }

  function openFlow(id, nodeId) {
    if (S.tab !== 'files' && S.tab !== 'events') S.tab = 'tree';   // 保留当前 Tab（§8）
    S.node = null;
    return loadFlow(id).then(function () {
      var want = nodeId || S.flow.default_node;
      return want ? loadNode(want) : null;
    }).then(function () { return loadFlows(); })
      .then(function () { return loadInbox(); }).then(render);
  }

  var ACTIONS = {
    'inbox': function () { S.tab = 'inbox'; loadInbox().then(render); },
    'inbox-more': function () { loadInbox().then(render); },
    'new-flow': function () { openSheet('new-flow'); },
    'all-files': function () {
      S.tab = 'files'; S.scope = 'all'; S.trash = false;
      loadFacets().then(loadFiles).then(render);
    },
    'scope-all': function () { S.scope = 'all'; loadFiles().then(render); },
    'toggle-filters': function () { S.filterOpen = !S.filterOpen; render(); },
    'toggle-file-view': function () {
      S.fileView = S.fileView === 'group' ? 'flat' : 'group'; render();
    },
    // 多选流程：缺省 = 全选；全选回去时把参数清掉（URL 干净）
    'flow-pick-all': function () {
      S.fileFilters.flows = []; loadFacets().then(loadFiles).then(render);
    },
    'flow-pick-none': function () {
      S.fileFilters.flows = ['-']; loadFacets().then(loadFiles).then(render);
    },
    'select-file': function (id) { S.file = fileById(id); render(); },
    'close-file': function () { S.file = null; render(); },
    // ★ 标记当前结论：用文件自己的节点，不依赖右栏当前选中的节点
    'file-current': function (id) {
      var f = fileById(id);
      if (!f) { toast('文件已不在当前列表', 'error'); return; }
      run('/api/collab/file', { flow: f.flow_id, node: f.node_id, file: id, action: 'current' },
        function () { return loadFiles(); });
    },
    'file-source': function (id) {
      var f = fileById(id);
      if (!f) { toast('文件已不在当前列表', 'error'); return; }
      S.file = null;
      S.tab = 'tree';
      openFlow(f.flow_id, f.node_id).then(render).catch(fail);
    },
    'filter-kind': function (id, ev) {
      S.fileFilters.kind = ev.target.value; loadFiles().then(render);
    },
    'filter-uploader': function (id, ev) {
      S.fileFilters.uploader = ev.target.value;
      // 上传人变了要重取候选（facets 按上传人收窄），否则下拉里的计数会对不上
      loadFacets().then(loadFiles).then(render);
    },
    'filter-node': function (id, ev) {
      S.fileFilters.node = ev.target.value; loadFiles().then(render);
    },
    'filter-time': function (id, ev) {
      S.fileFilters.time = ev.target.value; loadFiles().then(render);
    },
    'filter-sort': function (id, ev) {
      S.fileFilters.sort = ev.target.value; loadFiles().then(render);
    },
    'reset-filters': function () {
      S.fileFilters = { q: '', kind: '', uploader: '', node: '', time: '', sort: 'time_desc' };
      loadFacets().then(loadFiles).then(render);
    },
    'members': function () { S.confirmRemove = null; openSheet('members'); },
    'remove-member': function (id) { S.confirmRemove = id; render(); },
    'remove-member-cancel': function () { S.confirmRemove = null; render(); },
    'remove-member-confirm': function (id) {
      var who = find(S.flow.members || [], function (m) { return m.userid === id; });
      run('/api/collab/flow',
        { flow: S.flow.flow.id, action: 'remove_member', userid: id },
        function (data) {
          S.confirmRemove = null;
          closeSheet();
          toast('已移出 ' + ((who && (who.name || who.userid)) || id)
            + (data && data.closed ? '，并关闭其 ' + data.closed + ' 项未完成任务' : ''));
          return loadFlows().then(reload);
        });
    },
    'toggle-node': function (id) { S.collapsed[id] = !S.collapsed[id]; render(); },
    'expand-all': function () { S.collapsed = {}; render(); },
    'collapse-all': function () {
      var nodes = (S.flow && S.flow.nodes) || [];
      var out = {};
      nodes.forEach(function (n) {
        if (nodes.some(function (c) { return c.parent_id === n.id; })) out[n.id] = true;
      });
      S.collapsed = out;
      render();
    },
    'scope-flow': function () { S.scope = 'flow'; loadFiles().then(render); },
    'export-zip': function () {
      // 打包「当前筛选看到的那批文件」：直接复用列表的查询条件（去掉分页那两项），
      // 于是范围 / 类型 / 上传人 / 时间 / 排序与列表完全一致 —— 导出的就是屏幕上那份。
      // 顺带修掉一个崩溃：原先是固定读"当前选中流程"的 id，在「📁 全部文件」入口
      // （可能没有选中流程）会直接 TypeError。
      var query = filesQuery().replace(/^[^?]*/, '');
      downloadVolumes('/api/collab/export' + query + (query ? '&' : '?') + 'volume=0');
    },
    'open-flow': function (id) { openFlow(id).catch(fail); },
    'open-node': function (id) {
      loadNode(id).then(function () { render(); scrollToPanel('.pane.side'); }).catch(fail);
    },
    'back-to-tree': function () { scrollToPanel('.pane.mid'); },
    'tab': function (key) {
      S.tab = key;
      if (key !== 'files') S.file = null;      // 文件选中只属于文件视图
      if (key === 'files') loadFacets().then(loadFiles).then(render);
      else if (key === 'events') loadEvents().then(render);
      else render();
    },
    'node-tab': function (key) {
      S.nodeTab = key;
      if (key === 'events') {
        request('/api/collab/events?flow=' + encodeURIComponent(S.flow.flow.id)
          + '&node=' + encodeURIComponent(S.node.node.id))
          .then(function (d) { S.node.events = d.events || []; render(); }).catch(fail);
      } else render();
    },
    'load-node-events': function () { ACTIONS['node-tab']('events'); },
    'toggle-archived': function () { S.archivedOpen = !S.archivedOpen; render(); },
    'role-tab': function (id) { S.roleTab = id || ''; render(); },
    'toggle-trash': function (el, ev) { S.trash = ev.target.checked; loadFiles().then(render); },
    'add-child': function (id) { openSheet('add-child', { parent: id }); },
    'invite': function (id) { openSheet('invite', { node: id }); },
    'node-menu': function () { openSheet('node-menu'); },
    'rename-node': function () { openSheet('rename-node'); },
    'toggle-node-info': function () { S.nodeInfo = !S.nodeInfo; render(); },
    // 改描述入口要把折叠块展开，否则用户在收起状态下点「编辑」看不到编辑对象
    'desc-node': function () { S.nodeInfo = true; openSheet('desc-node'); },
    'status': function () { openSheet('status'); },
    'set-status': function (s) {
      run('/api/collab/node', { flow: S.flow.flow.id, node: S.node.node.id, action: 'status', status: s },
        function () { closeSheet(); return reload(); });
    },
    'edit-note': function () {
      var note = window.prompt('阶段结论说明', S.node.node.result_note || '');
      if (note === null) return;
      run('/api/collab/node', { flow: S.flow.flow.id, node: S.node.node.id,
        action: 'result_note', note: note }, function () { closeSheet(); return reload(); });
    },
    'rename-flow': function () { openSheet('rename-flow'); },
    'flow-settings': function () { S.confirmDanger = null; openSheet('settings'); },
    'tip-mode': function () { S.tipMode = !S.tipMode; hideTip(); render(); },
    'invite-selected': function () {
      if (!S.node || !S.node.node) { toast('先选中一个节点再拉人', 'error'); return; }
      openSheet('invite', { node: S.node.node.id });
    },
    // 两段式危险操作：不再用原生 confirm —— 归档文案要带上后端统计里的两个 N
    // （"其中你的 N 个"），原生对话框写不出这种来自数据的句子。
    'flow-danger': function (key) {
      S.confirmDanger = S.confirmDanger === key ? null : key; render();
    },
    'flow-danger-cancel': function () { S.confirmDanger = null; render(); },
    'flow-danger-go': function (key) {
      var flow = S.flow.flow.id;
      S.confirmDanger = null;
      if (key === 'archive' || key === 'unarchive') {
        run('/api/collab/flow', { flow: flow, action: key });
        return;
      }
      if (key === 'delete-node') {
        // 没选节点时这里会 TypeError —— 弹层里按钮仍然可点（只是提示"先选中节点"），
        // 所以执行前必须再挡一次，而不是相信按钮的提示文案。
        if (!S.node || !S.node.node) { toast('先在中栏选中一个节点', 'error'); return; }
        run('/api/collab/node', { flow: flow, node: S.node.node.id, action: 'delete' },
          function () { S.node = null; closeSheet(); return reload(); });
      }
    },
    'respond': function () {
      run('/api/collab/task', { flow: S.flow.flow.id, node: S.node.node.id, action: 'respond' });
    },
    'set-handle': function () { openSheet('set-handle'); },
    'reschedule': function () { openSheet('reschedule'); },
    'handover': function () {
      request('/api/collab/task?flow=' + encodeURIComponent(S.flow.flow.id)
        + '&node=' + encodeURIComponent(S.node.node.id) + '&mode=handover')
        .then(function (d) { S.handover = d; openSheet('handover'); }).catch(fail);
    },
    'pick-attach': function () { openSheet('attach'); },
    'pick-mention': function () { openSheet('mention'); },
    'drop-attach': function (i) { S.attach.splice(Number(i), 1); render(); },
    'drop-mention': function (i) { S.mentions.splice(Number(i), 1); render(); },
    'reply': function (id) {
      var m = find(S.node.messages || [], function (x) { return x.id === id; });
      S.replyTo = m ? { id: id, text: String(m.content || '').slice(0, 20) } : null;
      render();
      if ($('msgInput')) $('msgInput').focus();
    },
    'cancel-reply': function () { S.replyTo = null; render(); },
    'send': function () {
      var box = $('msgInput');
      var text = box ? box.value.trim() : '';
      if (!text && !S.attach.length) { toast('内容不能为空', 'error'); return; }
      var payload = {
        flow: S.flow.flow.id, node: S.node.node.id, text: text,
        parent: S.replyTo ? S.replyTo.id : '',
        mentions: S.mentions.map(function (m) { return m.userid; })
      };
      var chain = Promise.resolve();
      if (S.attach.length) {
        // 附件作为 discussion 类型先落库，再发讨论 —— 真实现里两步同属一个交互，
        // 但文件必须先有 id，讨论才能引用它。
        var form = new FormData();
        form.append('flow', S.flow.flow.id);
        form.append('node', S.node.node.id);
        form.append('kind', 'discussion');
        Object.keys(S.uploads).forEach(function (k) { form.append('file', S.uploads[k], k); });
        chain = request('/api/collab/files', { method: 'POST', body: form });
      }
      chain.then(function () {
        return post('/api/collab/messages', payload);
      }).then(function () {
        S.replyTo = null; S.attach = []; S.uploads = {}; S.mentions = [];
        S.msgDraft = '';
        S.pendingScroll = 'discuss';           // §8.9#17：发送后能看到刚发的那条
        return reload();
      }).catch(fail);
    },
    'delete-msg': function (id) {
      request('/api/collab/messages?flow=' + encodeURIComponent(S.flow.flow.id)
        + '&node=' + encodeURIComponent(S.node.node.id) + '&message=' + encodeURIComponent(id),
        { method: 'DELETE' }).then(reload).catch(fail);
    },
    'upload-result': function () { pickUpload(S.node.node.id, 'result'); },
    'download': function (id) { window.open(fileUrl(id, false), '_blank'); },
    'open-file': function (id) { window.open(fileUrl(id, true), '_blank'); },
    'mark-current': function (id) {
      run('/api/collab/file', { flow: S.flow.flow.id, node: S.node.node.id, file: id, action: 'current' });
    },
    'delete-file': function (id) {
      if (!window.confirm('删除后进入回收站，30 天内可恢复。')) return;
      run('/api/collab/file', { flow: S.flow.flow.id, file: id, action: 'delete' });
    },
    'restore-file': function (id) {
      run('/api/collab/file', { flow: S.flow.flow.id, file: id, action: 'restore' });
    },
    'purge-file': function (id) {
      if (!window.confirm('彻底删除后无法恢复，确认？')) return;
      run('/api/collab/file', { flow: S.flow.flow.id, file: id, action: 'purge' });
    },
    'clear-trash': function () {
      if (!window.confirm('清空回收站会彻底删除其中所有文件，确认？')) return;
      run('/api/collab/file', { flow: S.flow.flow.id, action: 'clear_trash' });
    },
    'nudge': function (id) {
      run('/api/collab/task', { task: id, action: 'nudge' }, function () { return loadInbox().then(render); });
    },
    'reassign': function (id) { openSheet('reassign', { task: id }); },
    'close-task': function (id) { openSheet('close-task', { task: id }); },
    'open-node-in-flow': function (id, el) {
      var flowId = el.getAttribute('data-flow');
      S.tab = 'tree';
      loadFlow(flowId).then(function () { return loadNode(id); }).then(function () {
        render();
        scrollToPanel('.pane.side');
      }).catch(fail);
    },
    'close-sheet': function () { closeSheet(); },
    'sheet-confirm': function () { confirm(); }
  };

  function fileUrl(id, inline) {
    return '/api/collab/file?flow=' + encodeURIComponent(S.flow.flow.id)
      + '&file=' + encodeURIComponent(id) + (inline ? '&inline=1' : '');
  }

  function bind() {
    document.addEventListener('click', function (event) {
      var el = event.target.closest ? event.target.closest('[data-act]') : null;
      if (!el) return;
      var act = el.dataset.act;
      // 只有**由 change / input 事件处理**的控件才跳过点击（§8.9）。
      // 别把点击动作写进这里：写进来就是"点了没反应"，而且守卫看不见
      // —— toggle-archived 从复选框改成归档分组头后就踩过这个坑。
      if (act === 'search' || act === 'toggle-trash'
          || act === 'pick-member' || act === 'pick-filter') return;
      if (!ACTIONS[act]) return;
      event.preventDefault();
      // §8.9#13 提示模式：点任意控件只解释、不执行；开关自己除外（否则退不出去）
      if (S.tipMode && act !== 'tip-mode') { showTip(el); return; }
      ACTIONS[act](el.dataset.id, el);
    });
    document.addEventListener('change', function (event) {
      var el = event.target;
      if (el && el.dataset && el.dataset.act === 'pick-member') {
        var box = el.closest ? el.closest('.picker') : null;
        if (box && box.dataset.single === '1' && el.checked) {
          box.querySelectorAll('input[data-act="pick-member"]').forEach(function (other) {
            if (other !== el) other.checked = false;
          });
        }
        return;                                      // 勾选态在确认时统一读取
      }
      if (el && el.dataset && el.dataset.act === 'pick-flow') {
        var all = ((S.fileFacets || {}).flows || []).map(function (f) { return f.id; });
        var cur = (S.fileFilters.flows || []).filter(function (x) { return x !== '-'; });
        if (!cur.length) cur = all.slice();          // 缺省 = 全选，先物化再增删
        var at = cur.indexOf(el.dataset.id);
        if (el.checked && at < 0) cur.push(el.dataset.id);
        if (!el.checked && at >= 0) cur.splice(at, 1);
        S.fileFilters.flows = cur.length === all.length ? [] : (cur.length ? cur : ['-']);
        loadFacets().then(loadFiles).then(render);
        return;
      }
      if (el && el.dataset && ACTIONS[el.dataset.act]) {
        if (S.tipMode && el.dataset.act !== 'tip-mode') {   // 提示模式：下拉也只解释
          showTip(el);
          return;
        }
        ACTIONS[el.dataset.act](null, event);
      }
    });
    document.addEventListener('input', function (event) {
      var el = event.target;
      if (!el) return;
      // 讨论草稿：只记录，绝不重渲染（重渲染会丢字、丢光标，§8.9#2）
      if (el.id === 'msgInput') { S.msgDraft = el.value; return; }
      if (!el.dataset) return;
      if (el.dataset.act === 'file-search') {
        S.fileFilters.q = el.value;
        if (event.isComposing) return;             // 组合期只记状态（§8.9#3）
        clearTimeout(S.fileTimer);
        S.fileTimer = setTimeout(function () { loadFiles().then(render); }, 250);
        return;
      }
      if (el.dataset.act === 'pick-filter') {
        // 就地隐藏不匹配项：不重渲染，输入光标与已勾选状态都不受影响
        var q = (el.value || '').toLowerCase();
        var box = el.closest ? el.closest('.picker') : null;
        if (box) {
          box.querySelectorAll('label').forEach(function (label) {
            var text = (label.textContent || '').toLowerCase();
            label.style.display = (!q || text.indexOf(q) >= 0) ? '' : 'none';
          });
        }
        S.pickQuery = el.value || '';
        return;
      }
      if (el.dataset.act !== 'search') return;
      S.query = el.value;
      // 中文输入法组合期只记状态、不重渲染，否则拼音会被打断（§8.9#3）
      if (event.isComposing) return;
      clearTimeout(S.searchTimer);
      S.searchTimer = setTimeout(function () {
        loadFlows().then(render);              // 焦点与光标由 render() 统一还原（§8.9#2）
      }, 250);
    });
    // §8.9#12 悬停（PC）/ 长按 350ms（手机）出同一个气泡
    var tipTimer = null;
    function hitTip(event) {
      return event.target && event.target.closest ? event.target.closest('[data-tip]') : null;
    }
    document.addEventListener('mouseover', function (event) {
      var el = hitTip(event);
      if (!el) return;
      clearTimeout(tipTimer);
      tipTimer = setTimeout(function () { showTip(el); }, 300);
    });
    document.addEventListener('mouseout', function (event) {
      if (!hitTip(event)) return;
      clearTimeout(tipTimer);
      hideTip();
    });
    document.addEventListener('touchstart', function (event) {
      var el = hitTip(event);
      if (!el) return;
      clearTimeout(tipTimer);
      tipTimer = setTimeout(function () { showTip(el); }, 350);   // 长按 350ms
    }, { passive: true });
    ['touchend', 'touchmove', 'touchcancel'].forEach(function (name) {
      document.addEventListener(name, function () {
        clearTimeout(tipTimer);
        hideTip();
      }, { passive: true });
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && S.sheet) closeSheet();
      // Enter 发送 / Shift+Enter 换行（§0.16#3）。组合期不抢键（§8.9#3）：
      // 中文输入法用 Enter 上屏，抢了就会把没上屏的拼音发出去。
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing
          && event.target && event.target.id === 'msgInput') {
        event.preventDefault();
        ACTIONS.send();
      }
    });
  }

  // --- 启动 -------------------------------------------------------------------

  function showLogin() {
    $('boot').hidden = true;
    $('login').hidden = false;
    // 企微用户把「免密登录」作为主入口放在最上面：企微客户端**不跟随**服务端/脚本
    // 发起的自动跳转（方案缺陷 #19 有实测），但**用户点击**的链接会正常打开。
    // 浏览器直连（非企微）只给密码登录。
    var card = $('login').querySelector('.login-card');
    if (card && window.COW_WECOM_CONFIGURED && !card.querySelector('.login-sso')) {
      var sso = document.createElement('p');
      sso.className = 'login-sso' + (window.COW_WECOM_BROWSER ? ' primary' : '');
      // 优先后端注入的绝对地址（带端口 = 会话 cookie 所在的那一侧）
      var ssoUrl = window.COW_WECOM_SSO || '/auth/wecom/start?target=collab';
      sso.innerHTML = '<a class="sso-link" href="' + ssoUrl + '">企微免密登录</a>'
        + '<span class="dim">' + (window.COW_WECOM_BROWSER
            ? '点一下即免密进入（也可用控制台密码）'
            : '在企微里打开可免密（也可用控制台密码）') + '</span>';
      card.insertBefore(sso, card.firstChild);
    }
    $('loginForm').onsubmit = function (event) {
      event.preventDefault();
      fetch('/auth/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: $('loginPassword').value })
      }).then(function (r) { return r.json(); }).then(function (data) {
        if (data && data.status === 'success') { window.location.reload(); return; }
        $('loginError').hidden = false;
        $('loginError').textContent = (data && data.message) || '密码不正确';
      }).catch(function () {
        $('loginError').hidden = false;
        $('loginError').textContent = '登录请求失败';
      });
    };
  }
  function showError(err) {
    $('app').hidden = true;
    $('boot').hidden = false;
    $('bootSub').textContent = '加载失败';
    $('bootError').hidden = false;
    $('bootError').textContent = (err && err.message) || '未知错误';
  }

  function start() {
    bind();
    var params = new URLSearchParams(window.location.search);
    var wanted = params.get('flow') || '';
    var wantedNode = params.get('node') || '';
    // §8.7：入口与筛选也都从 URL 恢复（企微通知链接 = ?flow=..&node=..）
    if (params.get('tab')) {
      // §8.7 的取值里 todo = 我的待办（内部叫 inbox）；create = 发起流程
      var tab = params.get('tab');
      if (tab === 'todo') S.tab = 'inbox';
      else if (tab === 'create') S.createOnBoot = true;   // 用弹层承载，读完不写回 URL
      else S.tab = tab;
    }
    if (params.get('scope')) S.scope = params.get('scope');
    if (params.get('trash') === '1') S.trash = true;
    if (params.get('q')) {
      if (S.tab === 'files') S.fileFilters.q = params.get('q');
      else S.query = params.get('q');
    }
    if (params.get('role')) S.roleTab = params.get('role');
    if (params.get('kind')) S.fileFilters.kind = params.get('kind');
    if (params.get('user')) S.fileFilters.uploader = params.get('user');
    if (params.get('fnode')) S.fileFilters.node = params.get('fnode');
    if (params.get('time')) S.fileFilters.time = params.get('time');
    if (params.get('sort')) S.fileFilters.sort = params.get('sort');
    if (params.get('view')) S.fileView = params.get('view');
    if (params.get('flows')) S.fileFilters.flows = params.get('flows').split(',');
    loadMe()
      .then(function () {
        $('boot').hidden = true;
        $('app').hidden = false;
        // 停用 / 只读时不再拉流程（后端会 503），只渲染横幅与说明
        if (S.me.disabled || S.me.read_only) { render(); return null; }
        return loadDirectory().then(loadFacets).then(loadFlows).then(loadInbox).then(function () {
          if (S.createOnBoot) { S.createOnBoot = false; openSheet('new-flow'); return render(); }
          return wanted ? openFlow(wanted, wantedNode) : render();
        });
      })
      .catch(function (err) {
        if (err && err.status === 401) showLogin();
        else showError(err);
      });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
