/* ECN 审批页 —— 无框架实现，状态只有一个 S，所有写操作成功后重新取数。
   与 /collab 同一套约定：401 走登录卡，404 走“无权查看”，错误文案直接来自接口。 */
(function () {
  'use strict';

  var S = {
    me: null, tpl: null, module: null,
    tab: 'todo', counts: {}, rows: [], total: 0,
    q: '', st: '', notices: [], names: {},
    no: '', detail: null, dtab: 'form', dir: [],
    page: 1, size: 20, src: '', from: '', to: ''
  };

  var TABS = [
    ['todo', '待我处理'], ['done', '已处理'], ['started', '我发起'],
    ['cc', '抄送'], ['all', '全部'], ['draft', '草稿']
  ];
  var STATUS = { doing: '审批中', approved: '已通过', rejected: '已拒绝', revoked: '已撤销' };
  var NODE_STATUS = {
    pending: '待开始', doing: '待处理', blocked: '待指派', done: '已完成',
    skipped: '已跳过', rejected: '已拒绝', returned: '已退回', closed: '已关闭'
  };

  function $(id) { return document.getElementById(id); }
  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function fmt(s) {
    if (!s) return '—';
    return String(s).replace('T', ' ').slice(5, 16);
  }
  function toast(message) {
    var el = $('toast');
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { el.hidden = true; }, 2400);
  }

  function api(url, options) {
    options = options || {};
    return fetch(url, {
      method: options.method || 'GET',
      headers: options.body ? { 'Content-Type': 'application/json' } : undefined,
      body: options.body ? JSON.stringify(options.body) : undefined,
      credentials: 'same-origin'
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (res.status === 401) { var e = new Error('未登录'); e.status = 401; throw e; }
        if (!res.ok || (data && data.status === 'error')) {
          var err = new Error((data && data.message) || ('请求失败 ' + res.status));
          err.status = res.status;
          err.field = data && data.field;
          throw err;
        }
        return data;
      });
    });
  }

  function fail(err) {
    if (err && err.status === 401) { showLogin(); return; }
    toast((err && err.message) || '操作失败');
  }

  // --- 登录 / 报错 -----------------------------------------------------------

  function showLogin() {
    $('boot').hidden = true;
    $('app').hidden = true;
    $('error').hidden = true;
    $('login').hidden = false;
    var card = $('login').querySelector('.login-card');
    if (card && window.COW_WECOM_CONFIGURED && !card.querySelector('.login-sso')) {
      var p = document.createElement('p');
      p.className = 'login-sso';
      // next 深链：企微授权回来后直接落回当前单据（方案 §10.3 白名单在服务端校验）
      var sso = window.COW_WECOM_SSO || '/auth/wecom/start?target=ecn';
      sso += (sso.indexOf('?') >= 0 ? '&' : '?') + 'next='
        + encodeURIComponent(location.pathname + location.search);
      p.innerHTML = '<a class="sso-link" href="' + sso
        + '">企微免密登录</a><span class="dim">在企微里打开可一键进入</span>';
      card.insertBefore(p, card.firstChild);
    }
    $('loginForm').onsubmit = function (event) {
      event.preventDefault();
      fetch('/auth/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: $('loginPassword').value })
      }).then(function (r) { return r.json(); }).then(function (data) {
        if (data && data.status === 'success') { location.reload(); return; }
        $('loginError').hidden = false;
        $('loginError').textContent = (data && data.message) || '密码不正确';
      }).catch(function () {
        $('loginError').hidden = false;
        $('loginError').textContent = '登录请求失败';
      });
    };
  }

  function showError(title, text) {
    $('boot').hidden = true;
    $('login').hidden = true;
    $('app').hidden = true;
    $('error').hidden = false;
    $('errorTitle').textContent = title;
    $('errorText').textContent = text || '';
  }

  // --- 列表 -------------------------------------------------------------------

  function tabLabel(key) {
    for (var i = 0; i < TABS.length; i++) if (TABS[i][0] === key) return TABS[i][1];
    return key;
  }

  function renderTabs() {
    var html = TABS.map(function (pair) {
      var key = pair[0], n = S.counts[key] || 0;
      if (key === 'all' && !(S.me && S.me.admin)) return '';
      return '<button class="tab' + (S.tab === key ? ' on' : '') + '" data-tab="' + key + '">'
        + esc(pair[1]) + '<em>' + n + '</em></button>';
    }).join('');
    $('tabs').innerHTML = html;
    Array.prototype.forEach.call($('tabs').querySelectorAll('.tab'), function (btn) {
      btn.onclick = function () { S.tab = btn.getAttribute('data-tab'); loadList(); };
    });
  }

  function statusChip(status) {
    return '<span class="chip chip-' + esc(status) + '">' + esc(STATUS[status] || status) + '</span>';
  }

  function renderRows() {
    var box = $('rows');
    if (!S.rows.length) {
      box.innerHTML = '';
      $('empty').hidden = false;
      $('empty').textContent = S.tab === 'cc' ? '还没有抄送给你的单据' :
        (S.tab === 'todo' ? '没有待你处理的单据' : '暂无数据');
      return;
    }
    $('empty').hidden = true;
    box.innerHTML = S.rows.map(function (r) {
      if (r.draft) {
        return '<div class="row row-draft" data-draft="' + esc(r.id) + '">'
          + '<div class="row-top"><span class="row-no">草稿</span>'
          + '<span class="chip chip-draft">未提交</span>'
          + '<span class="row-actions"><button class="btn btn-pri btn-sm" data-draft-go="'
          + esc(r.id) + '">继续填写</button></span></div>'
          + '<div class="row-title">' + esc(r.title || '未命名变更') + '</div>'
          + '<div class="row-meta"><span>保存于 ' + fmt(r.updated_at) + '</span></div></div>';
      }
      var chips = statusChip(r.status);
      if (r.todo) chips += '<span class="chip chip-todo">待我处理</span>';
      if (r.blocked) chips += '<span class="chip chip-blocked">待指派</span>';
      if (r.cc) chips += '<span class="chip chip-cc">' + (r.cc_read ? '抄送 · 已阅' : '抄送 · 未阅') + '</span>';
      if (r.rework) chips += '<span class="chip">退回 ' + r.rework + '</span>';
      if (r.overdue) chips += '<span class="chip chip-over">超时</span>';
      else if (r.sla_stage === 1) chips += '<span class="chip chip-warn">临期</span>';
      var pick = (S.tab === 'cc' && !r.cc_read)
        ? '<input type="checkbox" class="pick" data-pick="' + esc(r.no) + '">' : '';
      return '' +
        '<div class="row" data-no="' + esc(r.no) + '">' +
          '<div class="row-top">' + pick +
            '<span class="row-no">' + esc(r.no) + '</span>' + chips +
            '<span class="row-actions">' +
              (r.todo ? '<button class="btn btn-pri btn-sm" data-go="' + esc(r.no) + '">去处理</button>' : '') +
            '</span>' +
          '</div>' +
          '<div class="row-title">' + esc(r.title || '（未命名）') + '</div>' +
          '<div class="row-meta">' +
            '<span>料号 ' + esc(r.part_no || '—') + '</span>' +
            '<span>发起 ' + esc(r.starter_name || r.starter) + '</span>' +
            (r.current_title ? '<span>当前 ' + esc(r.current_title) + '</span>' : '') +
            '<span>更新 ' + fmt(r.updated_at) + '</span>' +
          '</div>' +
        '</div>';
    }).join('');
    Array.prototype.forEach.call(box.querySelectorAll('.row'), function (el) {
      var draftId = el.getAttribute('data-draft');
      if (draftId) {
        el.onclick = function () { openDraft(draftId); };
        return;
      }
      el.onclick = function (ev) {
        if (ev.target && ev.target.getAttribute && ev.target.getAttribute('data-pick')) return;
        openDetail(el.getAttribute('data-no'));
      };
    });
  }

  function renderPager(data) {
    var total = Number(data.total || 0), size = Number(data.size || 20);
    var pages = Math.max(1, Math.ceil(total / size));
    var box = $('pager');
    var ccBar = $('btnCcAll');
    if (ccBar) ccBar.hidden = S.tab !== 'cc';
    if (pages <= 1) { box.hidden = true; box.innerHTML = ''; return; }
    box.hidden = false;
    box.innerHTML = '<button class="btn btn-line btn-sm" data-page="' + (S.page - 1) + '"'
      + (S.page <= 1 ? ' disabled' : '') + '>上一页</button>'
      + '<span class="dim">第 ' + S.page + ' / ' + pages + ' 页 · 共 ' + total + ' 条</span>'
      + '<button class="btn btn-line btn-sm" data-page="' + (S.page + 1) + '"'
      + (S.page >= pages ? ' disabled' : '') + '>下一页</button>';
    Array.prototype.forEach.call(box.querySelectorAll('[data-page]'), function (btn) {
      btn.onclick = function () {
        var next = Number(btn.getAttribute('data-page'));
        if (next >= 1 && next <= pages) { S.page = next; loadList(); }
      };
    });
  }

  function loadList() {
    var url = '/api/ecn/instances?tab=' + encodeURIComponent(S.tab)
      + '&q=' + encodeURIComponent(S.q) + '&status=' + encodeURIComponent(S.st)
      + '&source=' + encodeURIComponent(S.src) + '&page=' + S.page + '&size=' + S.size
      + '&date_from=' + encodeURIComponent(S.from) + '&date_to=' + encodeURIComponent(S.to);
    return api(url).then(function (data) {
      S.rows = data.rows || [];
      S.counts = data.counts || {};
      S.total = data.total || 0;
      renderTabs();
      renderRows();
      renderPager(data);
      renderBell(data.notice_counts || { total: data.notices_unread || 0 });
      syncURL();
    }).catch(function (err) {
      if (err.status === 401) { showLogin(); return; }
      showError('列表加载失败', err.message);
    });
  }

  function renderBell(counts) {
    counts = counts || {};
    var total = Number(counts.total || 0), todo = Number(counts.todo || 0);
    $('bellCount').hidden = !total;
    $('bellCount').textContent = total > 99 ? '99+' : total;
    $('bellTodo').hidden = !todo;
    $('bellTodo').textContent = todo > 99 ? '99+' : todo;
    $('bell').title = '通知：待办 ' + todo + ' / 系统 ' + Number(counts.system || 0);
  }

  // --- 详情 -------------------------------------------------------------------

  function openDetail(no) {
    // 必须回传 promise：boot 里写的是 openDetail(no).then(loadList)，
    // 返回 undefined 会让 ?no= 深链直接撞上 "Cannot read properties of undefined"。
    if (!no) return Promise.resolve();
    $('boot').hidden = false;
    return api('/api/ecn/instance?no=' + encodeURIComponent(no)).then(function (data) {
      S.no = no;
      S.detail = data;
      S.dtab = S.dtab || 'form';
      $('boot').hidden = true;
      $('listView').hidden = true;
      $('createView').hidden = true;
      $('detailView').hidden = false;
      renderDetail();
      if (S.focusNodeKey) {
        var target = S.focusNodeKey;
        S.focusNodeKey = '';
        if (S.dtab === 'flow') setTimeout(function () { focusNode(target); }, 80);
      }
      if (typeof data.notices_unread === 'number') renderBell(data.notices_unread);
      syncURL();
      window.scrollTo(0, 0);
    }).catch(function (err) {
      $('boot').hidden = true;
      if (err.status === 401) { showLogin(); return; }
      if (err.status === 404) {
        $('listView').hidden = true;
        $('createView').hidden = true;
        $('detailView').hidden = false;
        $('detailView').innerHTML = '<div class="panel" style="text-align:center;padding:60px 20px">'
          + '<h2 style="margin:0 0 8px">单据不存在或你无权查看</h2>'
          + '<p class="dim">链接可能已失效，或你不是该单据的参与人。</p>'
          + '<button class="btn btn-line" onclick="Ecn.back()">返回列表</button></div>';
        return;
      }
      showError('单据加载失败', err.message);
    });
  }

  function back() {
    S.no = ''; S.detail = null; S.dtab = 'form';
    $('detailView').hidden = true;
    $('createView').hidden = true;
    $('tplView').hidden = true;
    $('listView').hidden = false;
    if (location.pathname === '/ecn/templates') {
      location.href = '/ecn';
      return;
    }
    syncURL();
    loadList();
  }

  function renderDetail() {
    var d = S.detail, inst = d.instance, me = d.me;
    var nodes = d.nodes || [];
    var cur = null;
    for (var i = 0; i < nodes.length; i++) if (nodes[i].node_key === inst.current_node) cur = nodes[i];
    var curNode = cur ? nodeTemplate(cur.node_key) : null;
    var blocked = cur && cur.status === 'blocked';
    var actions = [];

    if (me.can_act && cur) {
      actions.push('<button class="btn btn-pri" onclick="Ecn.sheetAgree()">同意</button>');
      actions.push('<button class="btn btn-line" onclick="Ecn.sheetReject()">'
        + (curNode && curNode.reject && curNode.reject.action === 'return_to' ? '退回' : '拒绝') + '</button>');
      if (curNode && curNode.optional) {
        actions.push('<button class="btn btn-line" onclick="Ecn.actSkip()">标记不需要</button>');
      }
    }
    if (me.can_assign) {
      actions.push('<button class="btn btn-line" onclick="Ecn.sheetAssign(\'' + esc(inst.current_node) + '\')">'
        + (blocked ? '指派审批人' : '改派') + '</button>');
    }
    if (me.can_cc_read) {
      actions.push('<button class="btn btn-line" onclick="Ecn.actCcRead()">标记已阅</button>');
    }
    if (me.can_revoke && !blocked) {
      actions.push('<button class="btn btn-line" onclick="Ecn.sheetRevoke()">撤销</button>');
    }
    if (me.can_add_sign) {
      actions.push('<button class="btn btn-line" onclick="Ecn.sheetAddSign()">加签</button>');
    }
    if (me.can_transfer) {
      actions.push('<button class="btn btn-line" onclick="Ecn.sheetTransfer()">转交</button>');
    }
    if (me.can_terminate) {
      actions.push('<button class="btn btn-danger" onclick="Ecn.sheetTerminate()">终止</button>');
    }
    if (me.can_restart) {
      actions.push('<button class="btn btn-pri" onclick="Ecn.actRestart()">重新发起</button>');
    }
    actions.push('<button class="btn btn-line" onclick="Ecn.exportDoc(\'pdf\')">导出 PDF</button>');
    actions.push('<button class="btn btn-line" onclick="Ecn.exportDoc(\'md\')">导出 MD</button>');
    actions.push('<button class="btn btn-line" onclick="Ecn.printDoc()">打印</button>');
    if (me.field_changes) {
      actions.push('<button class="btn btn-line" onclick="Ecn.changes()">字段改动 ' + me.field_changes + '</button>');
    }

    var chips = statusChip(inst.status);
    if (blocked) chips += '<span class="chip chip-blocked">暂无有效审批人 · 待指派</span>';
    if (me.is_cc) chips += '<span class="chip chip-cc">' + (me.cc_read ? '抄送 · 已阅' : '抄送 · 未阅') + '</span>';
    if (cur && cur.due && inst.status === 'doing') {
      chips += cur.remind_stage >= 2
        ? '<span class="chip chip-over">超时 ' + fmt(cur.due) + '</span>'
        : (cur.remind_stage === 1
          ? '<span class="chip chip-warn">临期 ' + fmt(cur.due) + '</span>'
          : '<span class="chip">截止 ' + fmt(cur.due) + '</span>');
    }

    var banner = blocked
      ? '<div class="banner" style="margin:0 0 12px">当前节点没有可用的审批人（成员已离职，'
        + '或模板岗位未匹配到通讯录成员），请发起人或管理员「指派审批人」后继续。'
        + '配置位置：模板库 → 流程岗位。</div>'
      : '';

    $('detailView').innerHTML = banner +
      '<div class="detail-head">' +
        '<h2>' + esc(inst.no) + ' ' + chips + '</h2>' +
        '<div style="margin-top:6px;font-size:15px">' + esc(inst.title) + '</div>' +
        '<div class="detail-meta">' +
          '<span>发起人 ' + esc(inst.starter_name) + '</span>' +
          '<span>创建 ' + fmt(inst.created_at) + '</span>' +
          '<span>当前节点 ' + esc(cur ? cur.title : '—') + '</span>' +
          '<span>模板 ' + esc(inst.template_version || '') + '</span>' +
          (inst.rework_count ? '<span>退回次数 ' + inst.rework_count + '</span>' : '') +
          (inst.restart_of ? '<span>重发原单 ' + esc(inst.restart_of) + '</span>' : '') +
        '</div>' +
        (actions.length ? '<div class="detail-actions">' + actions.join('') + '</div>' : '') +
        '<div class="ccbar">抄送 ' + ((d.cc || []).length
          ? d.cc.map(function (c) { return esc(c.name || c.userid) + (c.read_at ? ' ✓' : ' ·未阅'); }).join('、')
          : '无') + '<span class="dim">（抄送人只读，可评论与「标记已阅」）</span></div>' +
      '</div>' +
      '<div class="dtabs">' +
        '<button class="dtab' + (S.dtab === 'form' ? ' on' : '') + '" data-dtab="form">变更单</button>' +
        '<button class="dtab' + (S.dtab === 'flow' ? ' on' : '') + '" data-dtab="flow">流程图</button>' +
        '<button class="dtab' + (S.dtab === 'timeline' ? ' on' : '') + '" data-dtab="timeline">时间轴</button>' +
      '</div>' +
      '<div id="dpanel" class="panel"></div>';

    Array.prototype.forEach.call($('detailView').querySelectorAll('.dtab'), function (btn) {
      btn.onclick = function () {
        S.dtab = btn.getAttribute('data-dtab');
        renderDetail();
        syncURL();
      };
    });
    renderPanel();
  }

  function renderPanel() {
    var box = $('dpanel');
    if (!box) return;
    if (S.dtab === 'flow') {
      box.innerHTML = flowHtml();
      bindFlow(box);
      return;
    }
    if (S.dtab === 'timeline') {
      box.innerHTML = timelineHtml() + commentsCard();
      bindComments(box);
      return;
    }
    box.innerHTML = formHtml() + commentsCard();
    bindFiles(box);
    bindTables(box);
    bindComments(box);
  }

  function nodeTemplate(key) {
    var nodes = (S.detail.template.nodes || []);
    for (var i = 0; i < nodes.length; i++) if (nodes[i].key === key) return nodes[i];
    return null;
  }

  function formHtml() {
    var groups = (S.detail.template.groups || []);
    var form = S.detail.instance.form || {};
    var editable = (S.detail.me || {}).editable_fields || [];
    var body = groups.map(function (g) {
      var fields = (g.fields || []).map(function (f) {
        if (f.type === 'attachment') return attachmentField(f);
        var v = form[f.key];
        if (editable.indexOf(f.key) >= 0) {
          return '<div class="field"><label>' + esc(f.label || f.key)
            + '<em class="edit-mark">可编辑</em></label>' + editControl(f, v) + '</div>';
        }
        var text = valueText(f, v);
        return '<div class="field"><label>' + esc(f.label || f.key) + '</label>'
          + '<div class="val' + (text ? '' : ' blank') + '">' + esc(text || '—') + '</div></div>';
      }).join('');
      return '<div class="group-title">' + esc(g.title || g.key) + '</div><div class="fgrid">' + fields + '</div>';
    }).join('');
    return filesCard() + deliverablesCard() + body;
  }

  function editControl(f, value) {
    var attr = 'class="inp" data-f="' + esc(f.key) + '"';
    if (f.type === 'table') {
      return tableEditor(f, Array.isArray(value) ? value : []);
    }
    if (f.type === 'checklist' || f.type === 'multiselect' || f.type === 'checkbox') {
      var chosen = Array.isArray(value) ? value : (value ? [value] : []);
      return '<div class="checks" data-f="' + esc(f.key) + '" data-multi="1">'
        + (f.options || []).map(function (o) {
          var on = chosen.indexOf(o.value) >= 0;
          return '<label class="check"><input type="checkbox" data-opt="' + esc(o.value) + '"'
            + (on ? ' checked' : '') + '>' + esc(o.label || o.value) + '</label>';
        }).join('') + '</div>';
    }
    if (f.type === 'radio' || f.type === 'select') {
      return '<select ' + attr + '>' + (f.options || []).map(function (o) {
        return '<option value="' + esc(o.value) + '"'
          + (String(value) === String(o.value) ? ' selected' : '') + '>'
          + esc(o.label || o.value) + '</option>';
      }).join('') + '</select>';
    }
    if (f.type === 'textarea') {
      return '<textarea ' + attr + ' placeholder="' + esc(f.placeholder || '') + '">'
        + esc(value == null ? '' : value) + '</textarea>';
    }
    var t = f.type === 'date' ? 'date' : (f.type === 'number' ? 'number' : 'text');
    return '<input type="' + t + '" ' + attr + ' value="' + esc(value == null ? '' : value) + '">';
  }

  // --- 明细表：详情页与发起页共用的表格控件 ---------------------------------

  function tableRowHtml(f, row) {
    row = row || {};
    return (f.columns || []).map(function (c) {
      var val = row[c.key] == null ? '' : row[c.key];
      if (c.type === 'select') {
        return '<select data-col="' + esc(c.key) + '" class="inp" style="flex:1">'
          + '<option value="">' + esc(c.label || c.key) + '</option>'
          + (c.options || []).map(function (o) {
            return '<option value="' + esc(o) + '"'
              + (String(val) === String(o) ? ' selected' : '') + '>' + esc(o) + '</option>';
          }).join('') + '</select>';
      }
      var t = c.type === 'number' ? 'number' : (c.type === 'date' ? 'date' : 'text');
      return '<input type="' + t + '" data-col="' + esc(c.key) + '" class="inp"'
        + ' style="flex:1" placeholder="' + esc(c.label || c.key) + '"'
        + ' value="' + esc(val) + '">';
    }).join('') + '<button type="button" class="btn btn-line btn-sm" data-del>删除</button>';
  }

  function addTableRow(key, wrapId, row) {
    var f = fieldByKey(key);
    var wrap = $(wrapId || ('cf_' + key + '_wrap'));
    if (!f || !wrap) return;
    var box = wrap.querySelector('.tbl-rows') || wrap;
    var tr = document.createElement('div');
    tr.className = 'table-row';
    tr.innerHTML = tableRowHtml(f, row);
    tr.querySelector('[data-del]').onclick = function () { tr.remove(); };
    box.appendChild(tr);
  }

  function collectTableRows(key) {
    var wrap = document.querySelector('#dpanel [data-table="' + key + '"]')
      || $('cf_' + key + '_wrap');
    var out = [];
    if (!wrap) return out;
    Array.prototype.forEach.call(wrap.querySelectorAll('.table-row'), function (tr) {
      var item = {}, blank = true;
      Array.prototype.forEach.call(tr.querySelectorAll('[data-col]'), function (el) {
        var v = el.value;
        if (String(v).trim()) blank = false;
        item[el.getAttribute('data-col')] = el.type === 'number' && v !== '' ? Number(v) : v;
      });
      if (!blank) out.push(item);
    });
    return out;
  }

  function tableEditor(f, rows) {
    var id = 'ef_' + f.key + '_wrap';
    return '<div class="tbl-wrap" data-table="' + esc(f.key) + '" id="' + esc(id) + '">'
      + '<div class="tbl-rows"></div>'
      + '<button type="button" class="btn btn-line btn-sm" data-add-row="' + esc(f.key)
      + '" data-add-wrap="' + esc(id) + '">＋ 添加一行</button>'
      + '<div class="help">按列填写，行尾「删除」移除该行；空行不会保存。</div></div>';
  }

  function bindTables(scope) {
    Array.prototype.forEach.call(scope.querySelectorAll('[data-table]'), function (wrap) {
      var key = wrap.getAttribute('data-table');
      var rows = ((S.detail.instance || {}).form || {})[key];
      rows = Array.isArray(rows) ? rows : [];
      if (!rows.length) rows = [{}];
      rows.forEach(function (row) { addTableRow(key, wrap.id, row); });
    });
  }

  function collectFields() {
    var out = {};
    Array.prototype.forEach.call(document.querySelectorAll('#dpanel [data-f]'), function (el) {
      var key = el.getAttribute('data-f');
      if (el.getAttribute('data-multi')) {
        var picked = [];
        Array.prototype.forEach.call(el.querySelectorAll('input[data-opt]'), function (box) {
          if (box.checked) picked.push(box.getAttribute('data-opt'));
        });
        out[key] = picked;
        return;
      }
      var raw = el.value;
      if (el.type === 'number') { out[key] = raw === '' ? '' : Number(raw); return; }
      out[key] = raw;
    });
    Array.prototype.forEach.call(document.querySelectorAll('#dpanel [data-table]'), function (el) {
      out[el.getAttribute('data-table')] = collectTableRows(el.getAttribute('data-table'));
    });
    return out;
  }

  function deliverablesCard() {
    var items = (S.detail.me || {}).deliverables || [];
    if (!items.length) return '';
    return '<div class="files-card"><div class="files-head"><b>本节点交付物</b>'
      + '<span class="dim">同意时随节点一起保存，可在导出中体现</span></div>'
      + items.map(function (d) {
        return '<div class="field"><label>' + esc(d.label || d.key) + '</label>'
          + '<input class="inp" data-dlv="' + esc(d.key) + '" value="'
          + esc((curNodeData().deliverables || {})[d.key] || '') + '"></div>';
      }).join('') + '</div>';
  }

  function curNodeData() {
    var key = (S.detail.instance || {}).current_node;
    var nodes = S.detail.nodes || [];
    for (var i = 0; i < nodes.length; i++) if (nodes[i].node_key === key) return nodes[i].node_data || {};
    return {};
  }

  function collectDeliverables() {
    var out = {};
    Array.prototype.forEach.call(document.querySelectorAll('#dpanel [data-dlv]'), function (el) {
      out[el.getAttribute('data-dlv')] = el.value;
    });
    return out;
  }

  // --- 附件 -------------------------------------------------------------------

  function canWriteFiles() {
    return !!(S.detail && S.detail.me && S.detail.me.can_write_files);
  }

  function fmtSize(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + 'B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + 'KB';
    return (n / 1024 / 1024).toFixed(1) + 'MB';
  }

  function filesOf(fieldKey) {
    var all = (S.detail && S.detail.files) || [];
    return all.filter(function (f) { return (f.field_key || '') === (fieldKey || ''); });
  }

  function fileChip(f, withNode, label) {
    var inline = f.preview === 'image' || f.preview === 'pdf' || f.preview === 'text';
    var url = '/api/ecn/file?id=' + encodeURIComponent(f.id)
      + '&mode=' + (inline ? 'inline' : 'download');
    return '<div class="file-chip">'
      + '<a class="file-link" href="' + url + '" target="_blank" rel="noopener">'
      + esc(f.name) + '</a>'
      + '<span class="dim">' + fmtSize(f.size)
      + (f.uploader_name ? ' · ' + esc(f.uploader_name) : '')
      + ' · ' + fmt(f.created_at)
      + (withNode && f.node_title ? ' · ' + esc(f.node_title) : '')
      + (label ? ' · ' + esc(label) : '') + '</span>'
      + (canWriteFiles()
        ? '<button class="btn btn-line btn-sm" data-del-file="' + esc(f.id) + '">删除</button>'
        : '')
      + '</div>';
  }

  function uploadControl(fieldKey) {
    if (!canWriteFiles()) return '';
    return '<label class="btn btn-line btn-sm">＋ 上传'
      + '<input type="file" hidden data-upload-field="' + esc(fieldKey || '') + '"></label>';
  }

  function canEditField(f) {
    // 字段级 edit_at：无声明 = 发起人字段，有声明 = 只有列出的节点能补。
    if (!canWriteFiles()) return false;
    var at = f.edit_at || [];
    if (!at.length) return !!(S.detail.me && S.detail.me.is_starter);
    return at.indexOf(S.detail.instance.current_node) >= 0;
  }

  function attachmentField(f) {
    var chips = filesOf(f.key).map(function (x) { return fileChip(x, false); }).join('');
    return '<div class="field full"><label>' + esc(f.label || f.key) + '</label>'
      + '<div class="file-list">' + (chips || '<span class="dim">未上传</span>') + '</div>'
      + (canEditField(f) ? uploadControl(f.key) : '') + '</div>';
  }

  function filesCard() {
    var all = (S.detail && S.detail.files) || [];
    // 附件卡是"本单全部附件"的汇总：字段附件在字段不可编辑的节点上不会渲染
    // 输入控件，如果这里也按 field_key 过滤，文件就彻底看不见了。
    var live = all.filter(function (x) { return !x.trashed_at; });
    var used = Number(S.detail.files_usage || 0);
    var limit = Number(S.detail.files_limit || 0);
    var chips = live.map(function (x) {
      var field = x.field_key ? fieldByKey(x.field_key) : null;
      return fileChip(x, true, field ? (field.label || x.field_key) : '');
    }).join('');
    return '<div class="files-card">'
      + '<div class="files-head"><b>附件（' + all.length + '）</b>'
      + '<span class="dim">已用 ' + fmtSize(used) + ' / ' + fmtSize(limit) + '（含回收站）</span>'
      + '<span class="files-acts">'
      + (canWriteFiles()
        ? '<button class="btn btn-line btn-sm" onclick="Ecn.trash()">回收站</button>'
        : '')
      + uploadControl('') + '</span></div>'
      + '<div class="file-list">' + (chips
        || '<div class="dim">还没有上传附件。会议记录 / ECN / 检验记录等交付物请在此上传，'
          + '附件自动归属当前节点。</div>') + '</div></div>';
  }

  function bindFiles(scope) {
    Array.prototype.forEach.call(scope.querySelectorAll('[data-upload-field]'), function (input) {
      input.onchange = function () {
        var file = input.files && input.files[0];
        if (file) uploadAttachment(input.getAttribute('data-upload-field'), file);
        input.value = '';
      };
    });
    Array.prototype.forEach.call(scope.querySelectorAll('[data-del-file]'), function (btn) {
      btn.onclick = function () { deleteFile(btn.getAttribute('data-del-file')); };
    });
  }

  function sha256Of(file) {
    // 秒传只在浏览器算得出哈希时才启用；不支持就照常上传（不阻塞业务）。
    if (!(window.crypto && window.crypto.subtle && file.arrayBuffer)) {
      return Promise.resolve('');
    }
    return file.arrayBuffer().then(function (buffer) {
      return window.crypto.subtle.digest('SHA-256', buffer);
    }).then(function (digest) {
      return Array.prototype.map.call(new Uint8Array(digest), function (b) {
        return ('0' + b.toString(16)).slice(-2);
      }).join('');
    }).catch(function () { return ''; });
  }

  function sendUpload(fieldKey, file, hash) {
    var fd = new FormData();
    fd.append('no', S.no);
    fd.append('field', fieldKey || '');
    if (hash) {
      fd.append('sha256', hash);
      fd.append('size', String(file.size));   // 哈希与容量一起给，防伪造命中
    }
    fd.append('file', file);
    return fetch('/api/ecn/files', { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          if (!res.ok || (data && data.status === 'error')) {
            var err = new Error((data && data.message) || ('上传失败 ' + res.status));
            err.status = res.status;
            throw err;
          }
          return data;
        });
      })
      .then(function (data) {
        toast((data && data.file && data.file.instant) ? '秒传成功' : '已上传');
        // 必须回传：调用方（办理弹层）要等详情刷新完再重画附件清单。
        return refreshDetail();
      });
  }

  function uploadAttachment(fieldKey, file) {
    toast('正在检查 ' + file.name + ' …');
    return sha256Of(file).then(function (hash) {
      if (!hash) return sendUpload(fieldKey, file, '');
      return api('/api/ecn/file/hash?no=' + encodeURIComponent(S.no)
        + '&sha256=' + encodeURIComponent(hash)).then(function (data) {
        if (data && data.hit) {
          toast('秒传成功：本单已有相同文件「' + ((data.file || {}).name || '') + '」');
          return refreshDetail();
        }
        return sendUpload(fieldKey, file, hash);
      });
    }).catch(fail);
  }

  // 办理弹层里的附件：设计 §9.4「详情页附件卡与办理弹层都能传」。
  function nodeAttachHtml() {
    if (!canWriteFiles()) return '';
    var key = (S.detail.instance || {}).current_node || '';
    var items = ((S.detail.files) || []).filter(function (f) {
      return (f.node_key || '') === key && !f.trashed_at;
    });
    return '<div class="flabel">本节点附件（' + items.length + '）</div>'
      + '<div class="file-list" style="margin-bottom:8px">'
      + (items.map(function (f) {
          return '<div class="file-chip"><span>' + esc(f.name) + '</span>'
            + '<span class="dim">' + fmtSize(f.size) + '</span></div>';
        }).join('') || '<span class="dim">还没有附件</span>') + '</div>'
      + '<label class="btn btn-line btn-sm">＋ 上传附件'
      + '<input type="file" hidden onchange="Ecn.uploadInSheet(this)"></label>'
      + '<div class="help">上传后自动归属当前节点，提交时按模板要求校验</div>';
  }

  function uploadInSheet(input) {
    var file = input.files && input.files[0];
    var opinion = ($('op') || {}).value;
    if (!file) return;
    uploadAttachment('', file).then(function () {
      sheetAgree(opinion);        // 刷新附件计数，保留已填意见
    });
  }

  function deleteFile(id) {
    if (!window.confirm('删除后可在回收站恢复，确定删除这个附件？')) return;
    api('/api/ecn/file?id=' + encodeURIComponent(id), { method: 'DELETE' })
      .then(function () { toast('已移入回收站'); refreshDetail(); })
      .catch(fail);
  }

  function openTrash() {
    api('/api/ecn/files?no=' + encodeURIComponent(S.no) + '&trash=1').then(function (data) {
      var items = data.files || [];
      var html = items.length ? items.map(function (f) {
        return '<div class="file-chip"><b>' + esc(f.name) + '</b>'
          + '<span class="dim">' + fmtSize(f.size)
          + (f.node_title ? ' · ' + esc(f.node_title) : '')
          + ' · 剩余 ' + f.remain_days + ' 天</span>'
          + '<button class="btn btn-line btn-sm" data-restore="' + esc(f.id) + '">恢复</button></div>';
      }).join('') : '<div class="empty">回收站是空的</div>';
      sheet('附件回收站（保留 ' + (data.trash_days || 30) + ' 天）', html,
        [{ label: '关闭', cls: 'btn-pri', onClick: closeSheet }]);
      Array.prototype.forEach.call($('sheetBody').querySelectorAll('[data-restore]'), function (btn) {
        btn.onclick = function () { restoreFile(btn.getAttribute('data-restore')); };
      });
    }).catch(fail);
  }

  function restoreFile(id) {
    api('/api/ecn/file/restore', { method: 'POST', body: { id: id } })
      .then(function () { closeSheet(); toast('已恢复'); refreshDetail(); })
      .catch(fail);
  }

  function optionLabel(field, value) {
    var list = field.options || [];
    for (var i = 0; i < list.length; i++) {
      if (String(list[i].value) === String(value)) return list[i].label || String(value);
    }
    return String(value);
  }

  function valueText(field, value) {
    if (value == null || value === '' || (Array.isArray(value) && !value.length)) return '';
    if (field.type === 'table') {
      if (!Array.isArray(value)) return String(value);
      var cols = field.columns || [];
      return value.map(function (row) {
        return cols.map(function (c) {
          var cell = row[c.key];
          if (c.type === 'select' && cell != null) {
            cell = (c.options || []).filter(function (o) { return String(o) === String(cell); })[0] || cell;
          }
          return (c.label || c.key) + '：' + (cell == null ? '' : cell);
        }).join(' / ');
      }).join('\n');
    }
    if (field.type === 'checklist' || field.type === 'multiselect' || field.type === 'checkbox') {
      if (!Array.isArray(value)) return String(value);
      return value.map(function (v) { return optionLabel(field, v); }).join('、');
    }
    if (field.type === 'radio' || field.type === 'select') return optionLabel(field, value);
    return String(value);
  }

  function flowSvg() {
    var tpl = S.detail.template || {};
    var lanes = tpl.lanes || [];
    var nodes = S.detail.nodes || [];
    var byKey = {};
    nodes.forEach(function (n) { byKey[n.node_key] = n; });
    var laneIndex = {};
    lanes.forEach(function (l, i) { laneIndex[l.key] = i; });
    var rowByKey = {}, maxRow = 0;
    (tpl.nodes || []).forEach(function (n) {
      rowByKey[n.key] = Number(n.row || 0);
      maxRow = Math.max(maxRow, Number(n.row || 0));
    });
    var W = Math.max(760, lanes.length * 150), colW = W / Math.max(1, lanes.length);
    var rowH = 62, top = 34, H = top + (maxRow + 2) * rowH;
    var pos = function (key) {
      var t = (tpl.nodes || []).filter(function (n) { return n.key === key; })[0] || {};
      var lane = laneIndex[t.lane] == null ? 0 : laneIndex[t.lane];
      return { x: lane * colW + colW / 2, y: top + (rowByKey[key] || 0) * rowH + rowH / 2 };
    };
    var zoom = S.flowZoom || 1;
    // 缩放用 SVG 的显示宽度，不用 transform：这样命中区域与视觉始终一致，
    // 点节点不会因为 transform-origin 偏移而"点歪"。
    var svg = ['<svg class="flowsvg" viewBox="0 0 ' + W + ' ' + H + '"'
      + ' preserveAspectRatio="xMinYMin meet"'
      + ' style="width:' + Math.round(zoom * 100) + '%;min-width:'
      + (zoom < 1 ? '0' : '760') + 'px">'];
    lanes.forEach(function (l, i) {
      svg.push('<rect x="' + (i * colW) + '" y="0" width="' + colW + '" height="' + H
        + '" fill="' + (i % 2 ? '#F7F9FD' : '#FFFFFF') + '" stroke="#E6EBF5"/>');
      svg.push('<text x="' + (i * colW + 10) + '" y="20" class="lane-title">' + esc(l.title) + '</text>');
    });
    (tpl.edges || []).forEach(function (e) {
      if (!byKey[e.from] || !byKey[e.to]) return;
      var a = pos(e.from), b = pos(e.to);
      svg.push('<path d="M' + a.x + ',' + (a.y + 16) + ' C' + a.x + ',' + (a.y + 40) + ' '
        + b.x + ',' + (b.y - 40) + ' ' + b.x + ',' + (b.y - 16)
        + '" fill="none" stroke="#C4CEE0" stroke-width="1.2"/>');
    });
    nodes.forEach(function (n) {
      var p = pos(n.node_key);
      var st = n.status || 'pending';
      var who = (n.assignees || []).map(function (u) { return nameOf(u); }).join('、');
      var tip = n.title + ' · ' + (NODE_STATUS[st] || st)
        + (who ? ' · ' + who : '') + (n.opinion ? ' · ' + n.opinion : '')
        + '｜点击定位';
      svg.push('<g class="fnode ' + esc(st) + '" data-node="' + esc(n.node_key) + '"'
        + ' tabindex="0" role="button">'
        + '<rect x="' + (p.x - 62) + '" y="' + (p.y - 16) + '" width="124" height="32" rx="8"/>'
        + '<text x="' + p.x + '" y="' + (p.y + 4) + '">' + esc(n.title.slice(0, 8)) + '</text>'
        + '<title>' + esc(tip) + '</title></g>');
    });
    svg.push('</svg>');
    return '<div class="flow-scroll">' + svg.join('') + '</div>';
  }

  function rerenderFlow() {
    if (location.pathname === '/ecn/flow') { renderFlowPage(); return; }
    renderPanel();
  }

  function flowZoom(delta) {
    var next = Math.round(((S.flowZoom || 1) + delta) * 10) / 10;
    S.flowZoom = Math.min(2.4, Math.max(0.6, next));
    rerenderFlow();
  }

  function flowReset() {
    S.flowZoom = 1;
    rerenderFlow();
  }

  function flowHtml() {
    var nodes = S.detail.nodes || [];
    var me = S.detail.me || {};
    var tpl = S.detail.template || {};
    var zoom = Math.round((S.flowZoom || 1) * 100);
    return '<div class="flow-tools">'
      + '<span class="dim">' + (tpl.lanes || []).length + ' 泳道 · '
      + (tpl.edges || []).length + ' 条边 · 点节点定位步骤</span>'
      + '<span class="flow-zoom">'
      + '<button class="btn btn-line btn-sm" onclick="Ecn.flowZoom(-0.2)" title="缩小">－</button>'
      + '<span class="dim">' + zoom + '%</span>'
      + '<button class="btn btn-line btn-sm" onclick="Ecn.flowZoom(0.2)" title="放大">＋</button>'
      + '<button class="btn btn-line btn-sm" onclick="Ecn.flowReset()">还原</button>'
      + '<button class="btn btn-line btn-sm" onclick="window.open(\'/ecn/flow?no='
      + encodeURIComponent(S.no) + '\',\'_blank\')">全屏流程图</button>'
      + '</span></div>'
      + flowSvg() + '<div class="steps">' + nodes.map(function (n) {
      var assignees = (n.assignees || []).map(function (u) { return nameOf(u); }).join('、');
      var side = n.status === 'doing' && me.can_assign
        ? '<button class="btn btn-line btn-sm" onclick="Ecn.sheetAssign(\'' + esc(n.node_key) + '\')">改派</button>'
        : (NODE_STATUS[n.status] || n.status);
      return '<div class="node ' + esc(n.status) + '" data-step="' + esc(n.node_key) + '">'
        + '<span class="dot"></span>'
        + '<div><div class="n-title">' + esc(n.title) + '</div>'
        + '<div class="n-sub">' + esc(assignees || '—') + (n.opinion ? ' · ' + esc(n.opinion) : '') + '</div></div>'
        + '<div class="n-side">' + side + '</div></div>';
    }).join('') + '</div>';
  }

  function bindFlow(scope) {
    if (!scope) return;
    Array.prototype.forEach.call(scope.querySelectorAll('.fnode[data-node]'), function (g) {
      var key = g.getAttribute('data-node');
      var go = function () { focusNode(key); };
      g.addEventListener('click', go);
      g.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); }
      });
    });
    bindFlowPan(scope);
  }

  // 方案 E9 的"缩放 / 平移"：放大后用指针拖动画布（监听器只挂在本节点，
  // 重渲染时随旧 DOM 一起回收，不会在 window 上越积越多）。
  function bindFlowPan(scope) {
    var box = scope.querySelector('.flow-scroll');
    if (!box) return;
    var drag = null;
    box.addEventListener('pointerdown', function (e) {
      if (e.target.closest('.fnode')) return;      // 点在节点上 = 定位，不拖
      if (e.button !== 0) return;
      drag = {id: e.pointerId, x: e.clientX, y: e.clientY,
              left: box.scrollLeft, top: box.scrollTop};
      box.classList.add('panning');
    });
    box.addEventListener('pointermove', function (e) {
      if (!drag || e.pointerId !== drag.id) return;
      box.scrollLeft = drag.left - (e.clientX - drag.x);
      box.scrollTop = drag.top - (e.clientY - drag.y);
    });
    var stop = function (e) {
      if (!drag || (e && e.pointerId !== undefined && e.pointerId !== drag.id)) return;
      drag = null;
      box.classList.remove('panning');
    };
    box.addEventListener('pointerup', stop);
    box.addEventListener('pointercancel', stop);
    box.addEventListener('pointerleave', stop);
  }

  // 点泳道图节点：详情页滚到对应步骤；全屏页跳回详情并保留定位。
  function focusNode(key) {
    if (!key) return;
    if (location.pathname === '/ecn/flow') {
      location.href = '/ecn?no=' + encodeURIComponent(S.no) + '&view=flow&node='
        + encodeURIComponent(key);
      return;
    }
    var el = document.querySelector('#dpanel .steps [data-step="' + key + '"]');
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.classList.add('focus');
      setTimeout(function () { el.classList.remove('focus'); }, 1800);
    }
    var node = null;
    (S.detail.nodes || []).forEach(function (n) { if (n.node_key === key) node = n; });
    if (node) toast(node.title + ' · ' + (NODE_STATUS[node.status] || node.status));
  }

  function timelineHtml() {
    var events = (S.detail.events || []).slice().reverse();
    var actions = (S.detail.actions || []).slice().reverse();
    var rows = [];
    events.forEach(function (e) {
      rows.push({ at: e.created_at, text: labelEvent(e) + (e.actor ? ' · ' + nameOf(e.actor) : '') });
    });
    actions.forEach(function (a) {
      rows.push({ at: a.created_at, text: labelAction(a) + ' · ' + nameOf(a.actor) + (a.opinion ? '：' + a.opinion : '') });
    });
    rows.sort(function (a, b) { return String(a.at) < String(b.at) ? 1 : -1; });
    if (!rows.length) return '<div class="empty">还没有记录</div>';
    return '<div class="tl">' + rows.map(function (r) {
      return '<div class="tl-item"><b>' + esc(r.text) + '</b><span class="t">' + fmt(r.at) + '</span></div>';
    }).join('') + '</div>';
  }

  function labelAction(a) {
    return {
      agree: '同意', reject: '拒绝', return: '退回', submit: '提交', assign: '改派',
      revoke: '撤销', skip: '标记不需要', finish: '结案', comment: '评论'
    }[a.action] || a.action;
  }

  function labelEvent(e) {
    var map = {
      'instance.create': '提交申请', 'node.enter': '进入节点', 'node.done': '节点完成',
      'node.reject': '节点拒绝', 'node.returned': '退回重办', 'node.blocked': '节点阻断',
      'node.assign': '节点改派', 'instance.reject': '单据拒绝', 'instance.revoke': '单据撤销',
      'instance.done': '单据通过', 'node.vote': '审批意见',
      'file.upload': '上传附件', 'file.instant': '秒传附件',
      'file.delete': '删除附件', 'file.restore': '恢复附件'
    };
    return map[e.action] || e.action;
  }

  function nameOf(uid) {
    return S.names[uid] || uid;
  }

  // --- 动作 -------------------------------------------------------------------

  function refreshDetail() {
    return openDetail(S.no);
  }

  function actAgree() {
    var op = ($('op') || {}).value || '';
    var data;
    try { data = { fields: collectFields(), deliverables: collectDeliverables() }; }
    catch (err) { toast(err.message); return; }
    closeSheet();
    api('/api/ecn/action', { method: 'POST', body: {
      no: S.no, action: 'agree', opinion: op, data: data } })
      .then(function (res) { toast('已同意' + (res.advanced ? '，已推进' : '')); refreshDetail(); loadList(); })
      .catch(fail);
  }

  function actReject() {
    var op = ($('op') || {}).value || '';
    var target = ($('target') || {}).value || '';
    closeSheet();
    api('/api/ecn/action', { method: 'POST', body: { no: S.no, action: 'reject', opinion: op, target: target } })
      .then(function (data) {
        toast(data.returned_to ? '已退回，请目标节点重办' : '已拒绝，流程终止');
        refreshDetail(); loadList();
      }).catch(fail);
  }

  function actSkip() {
    api('/api/ecn/action', { method: 'POST', body: { no: S.no, action: 'skip', opinion: '本单不需要' } })
      .then(function () { toast('已标记不需要'); refreshDetail(); loadList(); }).catch(fail);
  }

  function actRevoke() {
    var op = ($('op') || {}).value || '';
    closeSheet();
    api('/api/ecn/action', { method: 'POST', body: { no: S.no, action: 'revoke', opinion: op } })
      .then(function () { toast('已撤销'); back(); }).catch(fail);
  }

  function actCcRead() {
    api('/api/ecn/action', { method: 'POST', body: { no: S.no, action: 'cc_read' } })
      .then(function () { toast('已标记已阅'); refreshDetail(); loadList(); }).catch(fail);
  }

  function actAssign() {
    var reason = ($('reason') || {}).value || '';
    var users = [];
    Array.prototype.forEach.call(document.querySelectorAll('input[name="pick"]:checked'), function (el) {
      users.push(el.value);
    });
    closeSheet();
    api('/api/ecn/assign', {
      method: 'POST', body: { no: S.no, node: sheetAssign._node, users: users, reason: reason }
    }).then(function (data) { toast(data.advanced ? '已改派，节点已推进' : '已改派'); refreshDetail(); loadList(); })
      .catch(fail);
  }

  // --- 弹层 -------------------------------------------------------------------

  function sheet(title, html, buttons) {
    $('sheetTitle').textContent = title;
    $('sheetBody').innerHTML = html;
    $('sheetFoot').innerHTML = '';
    (buttons || []).forEach(function (b) {
      var btn = document.createElement('button');
      btn.className = 'btn ' + (b.cls || 'btn-line');
      btn.textContent = b.label;
      btn.onclick = b.onClick;
      $('sheetFoot').appendChild(btn);
    });
    $('sheetWrap').hidden = false;
  }

  function closeSheet() { $('sheetWrap').hidden = true; }

  function sheetAgree(keepOpinion) {
    var hint = '同意后本节点完成' + (me_editable()
      ? '，页面上填写的字段与交付物会一并保存' : '') + '。';
    sheet('同意', '<div class="banner" style="margin:0 0 10px">' + hint + '</div>'
      + nodeAttachHtml()
      + '<div class="flabel">意见（选填）</div>'
      + '<textarea id="op" placeholder="同意">'
      + esc(keepOpinion == null ? '同意' : keepOpinion) + '</textarea>',
      [{ label: '取消', onClick: closeSheet }, { label: '确认同意', cls: 'btn-pri', onClick: actAgree }]);
  }

  function me_editable() {
    var me = (S.detail && S.detail.me) || {};
    return (me.editable_fields || []).length || (me.deliverables || []).length;
  }

  function sheetReject() {
    var node = nodeTemplate(S.detail.instance.current_node) || {};
    var rj = node.reject || {};
    var isReturn = rj.action === 'return_to' || (!rj.action && node.type !== 'approval');
    var targets = (rj.targets || [rj.target]).filter(Boolean);
    var html = '';
    if (isReturn && targets.length) {
      html += '<div class="flabel">退回到</div><select id="target">'
        + targets.map(function (k) { var t = nodeTemplate(k); return '<option value="' + esc(k) + '">' + esc(t ? t.title : k) + '</option>'; }).join('')
        + '</select>';
    } else if (isReturn) {
      html += '<div class="banner" style="margin:0 0 10px">退回后由上一节点重办，'
        + '已完成的记录保留。</div>';
    } else {
      html += '<div class="banner" style="margin:0 0 10px">拒绝后流程终止，不可恢复。</div>';
    }
    html += '<div class="flabel">' + (isReturn ? '退回原因' : '拒绝原因') + '（必填，至少 5 字）</div>'
      + '<textarea id="op" placeholder="请说明具体原因与下一步"></textarea>';
    sheet(isReturn ? '退回' : '拒绝', html,
      [{ label: '取消', onClick: closeSheet }, { label: isReturn ? '确认退回' : '确认拒绝', cls: 'btn-danger', onClick: actReject }]);
  }

  function sheetAssign(nodeKey) {
    sheetAssign._node = nodeKey;
    var node = null;
    (S.detail.nodes || []).forEach(function (n) { if (n.node_key === nodeKey) node = n; });
    var current = (node && node.assignees) || [];
    var candidates = S.dir.slice();
    if (!candidates.length) {
      candidates = Object.keys(S.names).map(function (u) { return { userid: u, name: S.names[u] }; });
    }
    var pick = candidates.map(function (u) {
      var checked = current.indexOf(u.userid) >= 0 ? ' checked' : '';
      return '<label><input type="checkbox" name="pick" value="' + esc(u.userid) + '"' + checked + '>'
        + esc(u.name || u.userid) + '<span class="dim">' + esc(u.dept || '') + '</span></label>';
    }).join('');
    sheet('改派 / 指派', '<div class="flabel">指派给（可多选，仅在职成员）</div>'
      + '<div class="pick">' + (pick || '<div class="empty">通讯录暂不可用</div>') + '</div>'
      + '<div class="flabel">指派原因（必填）</div>'
      + '<textarea id="reason" placeholder="例如：原审批人已离职，由…承接"></textarea>',
      [{ label: '取消', onClick: closeSheet }, { label: '确认改派', cls: 'btn-pri', onClick: actAssign }]);
  }

  function sheetRevoke() {
    sheet('撤销单据', '<div class="banner" style="margin:0 0 10px">撤销后流程终止；已有人办理时不可撤销。</div>'
      + '<div class="flabel">撤销原因</div><textarea id="op" placeholder="选填"></textarea>',
      [{ label: '取消', onClick: closeSheet }, { label: '确认撤销', cls: 'btn-danger', onClick: actRevoke }]);
  }

  function showNotices() {
    api('/api/ecn/notices?limit=40').then(function (data) {
      var items = data.items || [];
      var html = items.length ? items.map(function (n) {
        return '<div class="notice' + (n.read_at ? '' : ' unread') + '">'
          + '<b>' + esc(n.title) + '</b><span class="dim">' + fmt(n.created_at) + '</span>'
          + '<div class="dim">' + esc(n.body || '') + '</div>'
          + (n.instance_id ? '<button class="btn btn-line btn-sm" data-open="' + esc(n.detail_url.split('no=')[1] || '') + '">查看</button>' : '')
          + '</div>';
      }).join('') : '<div class="empty">没有新通知</div>';
      sheet('通知', html, [{ label: '全部已读', onClick: function () { markAllRead(); } },
        { label: '关闭', cls: 'btn-pri', onClick: closeSheet }]);
      Array.prototype.forEach.call($('sheetBody').querySelectorAll('[data-open]'), function (btn) {
        btn.onclick = function () { closeSheet(); openDetail(btn.getAttribute('data-open')); };
      });
    }).catch(fail);
  }

  function markAllRead() {
    api('/api/ecn/notices', { method: 'POST', body: { all: true } }).then(function () {
      closeSheet(); loadList(); toast('已全部标记已读');
    }).catch(fail);
  }

  // --- 新建 -------------------------------------------------------------------

  function renderCreate() {
    var groups = (S.tpl && S.tpl.groups) || [];
    var html = groups.map(function (g) {
      var fields = (g.fields || []).map(function (f) { return createField(f); }).join('');
      return '<div class="group-title">' + esc(g.title || g.key) + '</div>'
        + '<div class="create-grid">' + fields + '</div>';
    }).join('');
    $('createView').innerHTML = '<div class="panel"><h2 style="margin:0 0 14px">新建工程变更</h2>'
      + '<form id="createForm">' + html
      + '<div class="field full" style="margin-top:14px"><label>客户对接人</label>'
      + '<select id="contact" class="inp" style="width:100%">'
      + S.dir.map(function (u) { return '<option value="' + esc(u.userid) + '">' + esc(u.name) + '</option>'; }).join('')
      + '</select><div class="help">客户对接人同时作为 ap2 的判定人（客户验证节点）。</div></div>'
      + '<details class="participants"><summary>指定流程参与人（可选，默认按模板角色）</summary>'
      + [['n_apply_doc', '设计'], ['n_check', '品保'], ['n_wo', '生产'],
         ['n_sup_mat', '采购'], ['n_follow', '项目']].map(function (pair) {
        return '<div class="field"><label>' + pair[1] + '</label>'
          + '<select id="ov_' + pair[0] + '" class="inp" style="width:100%">'
          + '<option value="">按模板</option>'
          + S.dir.map(function (u) {
            return '<option value="' + esc(u.userid) + '">' + esc(u.name || u.userid) + '</option>';
          }).join('') + '</select></div>';
      }).join('') + '</details>'
      + '<div class="create-actions"><button type="button" class="btn btn-line" onclick="Ecn.back()">取消</button>'
      + '<button type="button" class="btn btn-line" onclick="Ecn.saveDraftNow()">存草稿</button>'
      + '<button type="submit" class="btn btn-pri">提交审批</button></div></form></div>';
    $('createForm').onsubmit = submitCreate;
    $('createForm').addEventListener('input', autosaveDraft);
    Array.prototype.forEach.call($('createForm').querySelectorAll('[data-create-file]'),
      function (el) { el.onchange = function () { pickCreateFiles(el); }; });
    var part = $('cf_part_no');
    if (part) {
      part.addEventListener('blur', function () {
        if (!this.value.trim()) return;
        api('/api/ecn/check-dup?part_no=' + encodeURIComponent(this.value.trim()))
          .then(function (data) {
            var matches = data.matches || [];
            if (matches.length) {
              toast('同料号在途单据：' + matches.map(function (m) { return m.no; }).join('、'));
            }
          }).catch(function () {});
      });
    }
  }

  function createField(f) {
    var req = f.required ? '<span class="req">*</span>' : '';
    var label = '<label>' + esc(f.label || f.key) + req + '</label>';
    var id = 'cf_' + f.key;
    var ph = f.placeholder ? ' placeholder="' + esc(f.placeholder) + '"' : '';
    var input;
    if (f.type === 'textarea') {
      input = '<textarea id="' + id + '" class="inp" style="width:100%;min-height:78px;padding:8px 10px"' + ph + '></textarea>';
    } else if (f.type === 'attachment') {
      // 附件挂在「实例 + 节点」上，发起前还没有实例：先在这里选文件，
      // 提交成功后立刻按字段上传（引擎对 starter 不限制 edit_at）。
      input = '<div class="create-file">'
        + '<label class="btn btn-line btn-sm">＋ 选择文件'
        + '<input type="file" multiple hidden data-create-file="' + esc(f.key) + '"></label>'
        + '<div class="help" data-create-file-list="' + esc(f.key) + '">'
        + '未选择文件；提交后自动上传到本单</div></div>';
    } else if (f.type === 'radio' || f.type === 'select') {
      input = '<select id="' + id + '" class="inp" style="width:100%"><option value="">请选择</option>'
        + (f.options || []).map(function (o) {
          return '<option value="' + esc(o.value) + '">' + esc(o.label) + '</option>';
        }).join('') + '</select>';
    } else if (f.type === 'multiselect' || f.type === 'checklist' || f.type === 'checkbox') {
      input = '<div class="pick" style="max-height:none">' + (f.options || []).map(function (o) {
        return '<label><input type="checkbox" name="' + id + '" value="' + esc(o.value) + '">' + esc(o.label) + '</label>';
      }).join('') + '</div>';
    } else if (f.type === 'table') {
      input = '<div class="tbl-wrap" id="' + id + '_wrap"><div class="tbl-rows"></div></div>'
        + '<button type="button" class="btn btn-line btn-sm" data-add-row="' + esc(f.key)
        + '" data-add-wrap="' + id + '_wrap">＋ 添加一行</button>';
    } else if (f.type === 'date') {
      input = '<input type="date" id="' + id + '" class="inp" style="width:100%">';
    } else if (f.type === 'number') {
      input = '<input type="number" step="any" id="' + id + '" class="inp" style="width:100%"' + ph + '>';
    } else {
      input = '<input type="text" id="' + id + '" class="inp" style="width:100%"' + ph + '>';
    }
    var help = f.help ? '<div class="help">' + esc(f.help) + '</div>' : '';
    var full = (f.type === 'table' || f.type === 'textarea') ? ' full' : '';
    return '<div class="field' + full + '">' + label + input + help + '</div>';
  }

  function fieldByKey(key) {
    var groups = (S.tpl && S.tpl.groups) || [];
    for (var i = 0; i < groups.length; i++) {
      var fields = groups[i].fields || [];
      for (var j = 0; j < fields.length; j++) if (fields[j].key === key) return fields[j];
    }
    return null;
  }

  function collectCreateForm() {
    var form = {};
    var groups = (S.tpl && S.tpl.groups) || [];
    groups.forEach(function (g) {
      (g.fields || []).forEach(function (f) {
        var id = 'cf_' + f.key;
        if (f.type === 'table') {
          var rows = [];
          var wrap = $(id + '_wrap');
          if (wrap) {
            Array.prototype.forEach.call(wrap.querySelectorAll('.table-row'), function (tr) {
              var item = {};
              Array.prototype.forEach.call(tr.querySelectorAll('[data-col]'), function (el) {
                item[el.getAttribute('data-col')] = el.value;
              });
              rows.push(item);
            });
          }
          form[f.key] = rows;
        } else if (f.type === 'multiselect' || f.type === 'checklist' || f.type === 'checkbox') {
          var picked = [];
          Array.prototype.forEach.call(document.querySelectorAll('input[name="' + id + '"]:checked'), function (el) {
            picked.push(el.value);
          });
          form[f.key] = picked;
        } else {
          var el = $(id);
          if (el) form[f.key] = el.value;
        }
      });
    });
    return form;
  }

  function collectOverrides() {
    var out = {};
    ['n_apply_doc', 'n_check', 'n_wo', 'n_sup_mat', 'n_follow'].forEach(function (key) {
      var el = $('ov_' + key);
      if (el && el.value) out[key] = [el.value];
    });
    return out;
  }

  function pickCreateFiles(input) {
    var key = input.getAttribute('data-create-file');
    S.createFiles = S.createFiles || {};
    var list = S.createFiles[key] || [];
    Array.prototype.forEach.call(input.files || [], function (f) { list.push(f); });
    S.createFiles[key] = list;
    input.value = '';                       // 允许再次选择同名文件
    var box = document.querySelector('[data-create-file-list="' + key + '"]');
    if (box) {
      box.textContent = list.length
        ? '已选 ' + list.length + ' 个：' + list.map(function (f) { return f.name; }).join('、')
        : '未选择文件；提交后自动上传到本单';
    }
  }

  // 给指定单号上传（发起页在提交前还不知道单号，所以不能复用 uploadAttachment）。
  function uploadFileTo(no, fieldKey, file) {
    var fd = new FormData();
    fd.append('no', no);
    if (fieldKey) fd.append('field', fieldKey);
    fd.append('file', file);
    return fetch('/api/ecn/files', { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          if (!res.ok || (data && data.status === 'error')) {
            var err = new Error((data && data.message) || ('上传失败 ' + res.status));
            err.status = res.status;
            throw err;
          }
          return data;
        });
      })
      .catch(function (err) {
        // 字段级 edit_at 不在当前节点时退回"不绑字段"，附件至少不会丢。
        if (fieldKey && (err.status === 403 || err.status === 400)) {
          return uploadFileTo(no, '', file);
        }
        throw err;
      });
  }

  function submitCreate(event) {
    event.preventDefault();
    var form = collectCreateForm();
    var btn = event.target.querySelector('button[type="submit"]');
    btn.disabled = true;
    api('/api/ecn/instances', {
      method: 'POST',
      body: { form: form, contact: ($('contact') || {}).value || '',
              overrides: collectOverrides(), cc: [] }
    }).then(function (data) {
      var queued = S.createFiles || {};
      S.createFiles = {};
      var jobs = [];
      Object.keys(queued).forEach(function (key) {
        queued[key].forEach(function (file) {
          jobs.push(uploadFileTo(data.no, key, file)
            .catch(function (err) { return { error: file.name + '：' + err.message }; }));
        });
      });
      if (S.draftId) api('/api/ecn/drafts?id=' + encodeURIComponent(S.draftId), { method: 'DELETE' }).catch(function () {});
      S.draftId = null;
      toast('已提交：' + data.no + (jobs.length ? '，正在上传 ' + jobs.length + ' 个附件…' : ''));
      return Promise.all(jobs).then(function (results) {
        var failed = results.filter(function (r) { return r && r.error; });
        if (failed.length) toast('部分附件未上传：' + failed[0].error, 'error');
        S.tab = 'todo';
        $('createView').hidden = true;
        $('listView').hidden = false;
        return openDetail(data.no);
      });
    }).catch(function (err) {
      btn.disabled = false;
      fail(err);
      if (err.field) {
        var el = $('cf_' + err.field);
        if (el && el.focus) el.focus();
      }
    });
  }

  function autosaveDraft() {
    if ($('createView').hidden) return;
    clearTimeout(autosaveDraft._t);
    autosaveDraft._t = setTimeout(function () { saveDraftNow(true); }, 4000);
  }

  // 方案 §4.2：点「存草稿」立即落库；编辑中每 4 秒静默暂存（quiet=true 不弹提示）。
  function saveDraftNow(quiet) {
    if ($('createView').hidden) return Promise.resolve();
    return api('/api/ecn/drafts', { method: 'POST', body: {
      form: collectCreateForm(), template_id: 'ecn' } })
      .then(function (data) {
        if (data && data.id) S.draftId = data.id;
        if (!quiet) toast('草稿已保存，可在「草稿」Tab 继续填写');
      })
      .catch(function (err) { if (!quiet) fail(err); });
  }

  function showCreate() {
    if (!S.tpl) { loadTemplate().then(showCreate).catch(fail); return; }
    S.createFiles = {};                 // 每次新建都从空开始，免得带上上一次的文件
    $('listView').hidden = true;
    $('detailView').hidden = true;
    $('createView').hidden = false;
    renderCreate();
    syncURL();
    window.scrollTo(0, 0);
  }

  // --- URL ---------------------------------------------------------------------

  function syncURL() {
    var p = new URLSearchParams();
    if (S.no) {
      p.set('no', S.no);
      p.set('view', S.dtab);
    } else if (!$('createView').hidden) {
      p.set('page', 'create');
    } else {
      if (S.tab !== 'todo') p.set('tab', S.tab);
      if (S.q) p.set('q', S.q);
      if (S.st) p.set('st', S.st);
      if (S.src) p.set('src', S.src);
      if (S.from) p.set('from', S.from);
      if (S.to) p.set('to', S.to);
      if (S.page > 1) p.set('page', String(S.page));
    }
    var qs = p.toString();
    try { history.replaceState(null, '', qs ? '?' + qs : location.pathname); } catch (e) { /* file:// */ }
  }

  function readURL() {
    var p = new URLSearchParams(location.search);
    if (['todo', 'done', 'started', 'cc', 'all', 'draft'].indexOf(p.get('tab')) >= 0) S.tab = p.get('tab');
    if (['form', 'flow', 'timeline'].indexOf(p.get('view')) >= 0) S.dtab = p.get('view');
    S.q = p.get('q') || '';
    S.st = p.get('st') || '';
    S.src = p.get('src') || '';
    S.from = p.get('from') || '';
    S.to = p.get('to') || '';
    S.page = Math.max(1, Number(p.get('page') || 1));
    return { no: p.get('no') || p.get('id') || '', page: p.get('page') || '',
             node: p.get('node') || '' };
  }

  // --- 启动 -------------------------------------------------------------------

  function loadTemplate() {
    return api('/api/ecn/template').then(function (data) {
      S.tpl = data.template;
      $('templateMeta').textContent = '模板 v' + (S.tpl.version || '') + ' · '
        + (S.tpl.stages || []).length + ' 阶段';
    });
  }

  function loadDirectory() {
    return api('/api/ecn/directory').then(function (data) {
      S.dir = data.users || [];
      S.names = {};
      S.dir.forEach(function (u) { S.names[u.userid] = u.name || u.userid; });
    }).catch(function () { /* 通讯录不可用不阻塞页面 */ });
  }

  function boot() {
    var url = readURL();
    // 全屏泳道图跳回来时带 ?node=，详情渲染完再定位（渲染前 DOM 还没出来）。
    S.focusNodeKey = url.node || '';
    api('/api/ecn/me').then(function (data) {
      S.me = data.user;
      S.module = data.module || {};
      $('meName').textContent = S.me.name || S.me.userid;
      if (S.module.warning) {
        $('banner').hidden = false;
        $('banner').textContent = S.module.warning;
      }
      if (S.module.disabled) {
        showError('ECN 未启用', S.module.warning || '另一个实例正在使用 ECN 数据。');
        return;
      }
      $('boot').hidden = true;
      $('app').hidden = false;
      $('q').value = S.q;
      $('st').value = S.st;
      if ($('src')) $('src').value = S.src;
      if ($('from')) $('from').value = S.from;
      if ($('to')) $('to').value = S.to;
      $('q').oninput = function () { S.q = this.value; S.page = 1; clearTimeout(boot._t); boot._t = setTimeout(loadList, 260); };
      $('st').onchange = function () { S.st = this.value; S.page = 1; loadList(); };
      if ($('src')) $('src').onchange = function () { S.src = this.value; S.page = 1; loadList(); };
      if ($('from')) $('from').onchange = function () { S.from = this.value; S.page = 1; loadList(); };
      if ($('to')) $('to').onchange = function () { S.to = this.value; S.page = 1; loadList(); };
      if ($('btnCcAll')) $('btnCcAll').onclick = markCcBatch;
      $('btnNew').onclick = showCreate;
      $('bell').onclick = showNotices;
      setInterval(function () { if (!document.hidden) loadList(); }, 60000);
      return Promise.all([loadTemplate(), loadDirectory()]).then(function () {
        if (S.module.template_error) {
          $('banner').hidden = false;
          $('banner').textContent = '模板校验失败：' + S.module.template_error;
        }
        if (location.pathname === '/ecn/flow') return openFlowPage(url.no);
        if (location.pathname === '/ecn/templates') return openTemplatePage();
        if (url.no) return openDetail(url.no).then(function () { return loadList(); });
        if (url.page === 'create') { return loadList().then(showCreate); }
        return loadList();
      });
    }).catch(function (err) {
      if (err.status === 401) { showLogin(); return; }
      showError('ECN 打不开', err.message);
    });
  }

  function renderFlowPage() {
    var box = $('detailView');
    box.innerHTML = '<div class="panel"><div class="flow-tools">'
      + '<b>' + esc(S.detail.instance.no) + ' · ' + esc(S.detail.instance.title) + '</b>'
      + '<span class="flow-zoom">'
      + '<button class="btn btn-line btn-sm" onclick="Ecn.flowZoom(-0.2)">－</button>'
      + '<span class="dim">' + Math.round((S.flowZoom || 1) * 100) + '%</span>'
      + '<button class="btn btn-line btn-sm" onclick="Ecn.flowZoom(0.2)">＋</button>'
      + '<button class="btn btn-line btn-sm" onclick="Ecn.flowReset()">还原</button>'
      + '<button class="btn btn-line btn-sm" onclick="location.href=\'/ecn?no='
      + encodeURIComponent(S.no) + '\'">返回单据</button></span></div>'
      + flowSvg() + '</div>';
    bindFlow(box);
  }

  function openFlowPage(no) {
    if (!no) { showError('缺少单号', '流程图需要 ?no= 参数。'); return; }
    return api('/api/ecn/instance?no=' + encodeURIComponent(no)).then(function (data) {
      S.no = no;
      S.detail = data;
      $('boot').hidden = true;
      $('app').hidden = false;
      $('listView').hidden = true;
      $('createView').hidden = true;
      $('detailView').hidden = false;
      renderFlowPage();
      $('bell').onclick = showNotices;
    }).catch(function (err) {
      if (err.status === 401) { showLogin(); return; }
      showError('流程图打不开', err.message);
    });
  }

  // --- 评论 / 更多动作 / 导出 / 草稿 ------------------------------------------

  function commentsCard() {
    var list = (S.detail && S.detail.comments) || [];
    var html = list.length ? list.map(function (c) {
      return '<div class="comment"><b>' + esc(c.author_name || c.author) + '</b>'
        + '<span class="dim">' + fmt(c.created_at) + ' · ' + esc(nodeTitle(c.node_key))
        + '</span><div>' + esc(c.body) + '</div></div>';
    }).join('') : '<div class="dim">还没有评论。@ 同事可把他加入抄送。</div>';
    return '<div class="files-card"><div class="files-head"><b>评论（' + list.length + '）</b>'
      + '<span class="dim">发起人、参与人与抄送人都可评论</span></div>'
      + '<div class="comment-list">' + html + '</div>'
      + '<textarea id="cmBody" class="inp" rows="2" placeholder="写评论，@姓名 可通知并加入抄送"></textarea>'
      + '<div style="margin-top:6px;text-align:right">'
      + '<button class="btn btn-line btn-sm" onclick="Ecn.sendComment()">发送评论</button></div></div>';
  }

  function bindComments(scope) {
    var box = scope.querySelector('#cmBody');
    if (!box) return;
  }

  function sendComment() {
    var body = ($('cmBody') || {}).value || '';
    if (!body.trim()) { toast('评论不能为空'); return; }
    var mentions = [];
    S.dir.forEach(function (u) {
      if (u.name && body.indexOf('@' + u.name) >= 0) mentions.push(u.userid);
    });
    api('/api/ecn/comments', { method: 'POST', body: {
      no: S.no, body: body, mentions: mentions } })
      .then(function () { toast('已评论'); refreshDetail(); })
      .catch(fail);
  }

  function nodeTitle(key) {
    var node = nodeTemplate(key);
    return node ? node.title : (key || '');
  }

  function peopleCheckboxes(id) {
    return '<div id="' + id + '" class="checks">' + S.dir.map(function (u) {
      return '<label class="check"><input type="checkbox" value="' + esc(u.userid) + '">'
        + esc(u.name || u.userid) + '</label>';
    }).join('') + '</div>';
  }

  function picked(id) {
    var out = [];
    Array.prototype.forEach.call(($(id) || { querySelectorAll: function () { return []; } })
      .querySelectorAll('input:checked'), function (el) { out.push(el.value); });
    return out;
  }

  function sheetAddSign() {
    sheet('加签知会', '<div class="flabel">选择知会人</div>' + peopleCheckboxes('signUsers')
      + '<div class="flabel" style="margin-top:10px">说明（选填）</div><textarea id="op"></textarea>',
      [{ label: '取消', onClick: closeSheet }, { label: '确认加签', cls: 'btn-pri', onClick: function () {
        var users = picked('signUsers');
        if (!users.length) { toast('请选择知会人'); return; }
        api('/api/ecn/add-sign', { method: 'POST', body: {
          no: S.no, users: users, opinion: ($('op') || {}).value || '' } })
          .then(function () { closeSheet(); toast('已加签知会'); refreshDetail(); })
          .catch(fail);
      } }]);
  }

  function sheetTransfer() {
    var options = S.dir.map(function (u) {
      return '<option value="' + esc(u.userid) + '">' + esc(u.name || u.userid) + '</option>';
    }).join('');
    sheet('转交', '<div class="flabel">转交给</div><select id="toUser">' + options + '</select>'
      + '<div class="flabel" style="margin-top:10px">说明（选填）</div><textarea id="op"></textarea>',
      [{ label: '取消', onClick: closeSheet }, { label: '确认转交', cls: 'btn-pri', onClick: function () {
        api('/api/ecn/transfer', { method: 'POST', body: {
          no: S.no, to: ($('toUser') || {}).value || '', opinion: ($('op') || {}).value || '' } })
          .then(function () { closeSheet(); toast('已转交'); refreshDetail(); })
          .catch(fail);
      } }]);
  }

  function sheetTerminate() {
    sheet('终止单据', '<div class="banner" style="margin:0 0 10px">'
      + '终止后所有待办关闭，单据不可恢复（可在时间轴追溯）。</div>'
      + '<div class="flabel">终止原因（必填，至少 5 字）</div><textarea id="op"></textarea>',
      [{ label: '取消', onClick: closeSheet }, { label: '确认终止', cls: 'btn-danger', onClick: function () {
        api('/api/ecn/terminate', { method: 'POST', body: {
          no: S.no, reason: ($('op') || {}).value || '' } })
          .then(function () { closeSheet(); toast('已终止'); refreshDetail(); loadList(); })
          .catch(fail);
      } }]);
  }

  function actRestart() {
    api('/api/ecn/restart', { method: 'POST', body: { no: S.no } }).then(function (data) {
      toast('已重新发起：' + data.no);
      openDetail(data.no);
    }).catch(fail);
  }

  function exportDoc(format, templateId) {
    var base = '/api/ecn/export?no=' + encodeURIComponent(S.no)
      + '&format=' + encodeURIComponent(format);
    if (format === 'md') { window.open(base, '_blank'); return; }
    // 方案 §4.4：详情页负责"选择模板 + 生成"，上传/停用在模板库。
    api('/api/ecn/pdf-templates').then(function (data) {
      var list = (data.templates || []).filter(function (t) { return t.enabled; });
      if (!list.length) { window.open(base, '_blank'); return; }
      var def = list.filter(function (t) { return t.is_default; })[0] || list[0];
      sheet('导出 PDF',
        '<div class="flabel">PDF 模板</div><select id="pdfTpl">'
        + '<option value="">内置 A4 版式</option>'
        + list.map(function (t) {
            return '<option value="' + esc(t.id) + '"'
              + (t.id === def.id ? ' selected' : '') + '>' + esc(t.name)
              + (t.is_default ? '（默认）' : '') + '</option>';
          }).join('') + '</select>'
        + '<div class="help">模板由管理员在「模板库」维护；字段名与 ECN 字段 key 对齐时自动填充</div>',
        [{ label: '取消', onClick: closeSheet },
         { label: '生成 PDF', cls: 'btn-pri', onClick: function () {
             var tid = ($('pdfTpl') || {}).value || '';
             closeSheet();
             window.open(base + (tid ? '&template=' + encodeURIComponent(tid) : ''), '_blank');
           } }]);
    }).catch(function () { window.open(base, '_blank'); });
  }

  function printDoc() {
    document.body.classList.add('printing');
    window.print();
    setTimeout(function () { document.body.classList.remove('printing'); }, 800);
  }

  function showChanges() {
    api('/api/ecn/changes?no=' + encodeURIComponent(S.no) + '&limit=100').then(function (data) {
      var rows = data.changes || [];
      var html = rows.length ? rows.map(function (c) {
        return '<div class="file-chip"><span class="dim">' + fmt(c.created_at) + '</span>'
          + '<b>' + esc(nodeTitle(c.node_key)) + '</b><span>' + esc(c.field_key) + '</span>'
          + '<span class="dim">' + esc(c.old_value || '空') + ' → ' + esc(c.new_value || '空') + '</span>'
          + '<span class="dim">' + esc(c.actor) + '</span></div>';
      }).join('') : '<div class="empty">还没有字段改动</div>';
      sheet('字段改动（' + (data.total || rows.length) + '）', html,
        [{ label: '关闭', cls: 'btn-pri', onClick: closeSheet }]);
    }).catch(fail);
  }

  function openDraft(draftId) {
    api('/api/ecn/drafts').then(function (data) {
      var draft = (data.drafts || []).filter(function (d) { return d.id === draftId; })[0];
      if (!draft) { toast('草稿不存在'); return; }
      S.draftId = draftId;
      S.pendingForm = draft.form || {};
      showCreate();
      Object.keys(S.pendingForm).forEach(function (key) {
        var el = $('cf_' + key);
        if (!el) return;
        if (el.tagName === 'SELECT' || el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
          el.value = Array.isArray(S.pendingForm[key])
            ? S.pendingForm[key].join ? S.pendingForm[key].join(',') : ''
            : (S.pendingForm[key] == null ? '' : S.pendingForm[key]);
        }
      });
      toast('已恢复草稿，请检查后提交');
    }).catch(fail);
  }

  function markCcBatch() {
    var ids = [];
    Array.prototype.forEach.call($('rows').querySelectorAll('[data-pick]:checked'), function (el) {
      ids.push(el.getAttribute('data-pick'));
    });
    if (!ids.length) { toast('请先勾选要标记的单据'); return; }
    api('/api/ecn/cc-read/batch', { method: 'POST', body: { ids: ids } })
      .then(function (data) { toast('已阅 ' + data.updated + ' 条'); loadList(); })
      .catch(fail);
  }

  // --- 模板库（E6 / E13）：只读预览 + PDF 模板管理 ----------------------------

  function openTemplatePage() {
    $('boot').hidden = true;
    $('app').hidden = false;
    $('listView').hidden = true;
    $('detailView').hidden = true;
    $('createView').hidden = true;
    $('tplView').hidden = false;
    $('tplView').innerHTML = '<div class="panel"><div class="spinner"></div>'
      + '<p class="dim" style="text-align:center">正在加载模板…</p></div>';
    return Promise.all([
      api('/api/ecn/templates').then(function (d) { S.tplDetail = d.template; }),
      api('/api/ecn/pdf-templates').then(function (d) { S.pdfTpl = d; })
        .catch(function (err) { S.pdfTpl = { templates: [], error: err.message }; })
    ]).then(function () {
      renderTemplatePage();
    }).catch(function (err) {
      if (err.status === 401) { showLogin(); return; }
      showError('模板库打不开', err.message);
    });
  }

  function renderTemplatePage() {
    var t = S.tplDetail || {};
    var groups = (t.form || {}).groups || [];
    var nodes = t.nodes || [];
    var lanes = t.lanes || [];
    var stages = t.stages || [];
    var fieldCount = 0;
    groups.forEach(function (g) { fieldCount += (g.fields || []).length; });
    var stats = [
      ['节点', nodes.length], ['连线', (t.edges || []).length],
      ['表单字段', fieldCount], ['泳道', lanes.length],
      ['阶段', stages.length],
      ['审批点', nodes.filter(function (n) { return n.type === 'approval'; }).length]
    ];
    var nodeRows = nodes.map(function (n) {
      return '<tr><td>' + esc(n.key) + '</td><td>' + esc(n.title) + '</td>'
        + '<td>' + esc(n.type || '') + '</td>'
        + '<td>' + esc(laneTitle(lanes, n.lane)) + '</td>'
        + '<td>' + esc((n.assignee || {}).users || (n.assignee || {}).type || '—') + '</td>'
        + '<td>' + esc(n.sla_hours == null ? '—' : n.sla_hours) + '</td></tr>';
    }).join('');
    var fieldRows = groups.map(function (g) {
      return '<div class="tpl-group"><h4>' + esc(g.title || g.key) + '</h4>'
        + (g.fields || []).map(function (f) {
            return '<div class="tpl-field"><b>' + esc(f.label || f.key) + '</b>'
              + '<code>' + esc(f.key) + '</code>'
              + '<span class="dim">' + esc(f.type || 'text')
              + (f.required ? ' · 必填' : '')
              + ((f.edit_at || []).length ? ' · 可编辑节点 ' + esc(f.edit_at.join('/')) : '')
              + '</span></div>';
          }).join('') + '</div>';
    }).join('');

    $('tplView').innerHTML = '<div class="panel tpl-page">'
      + '<div class="tpl-head"><div>'
      + '<h2 style="margin:0">模板库 · ' + esc(t.name || '') + '</h2>'
      + '<div class="dim">v' + esc(t.version || '') + ' · 只读预览；模板 JSON 由管理员维护</div></div>'
      + '<a class="btn btn-line" href="/ecn">返回单据列表</a></div>'
      + '<div class="tpl-stats">' + stats.map(function (p) {
          return '<div class="tpl-stat"><b>' + p[1] + '</b><span>' + p[0] + '</span></div>';
        }).join('') + '</div>'
      + '<div class="tpl-cols">'
      + '<div class="tpl-col"><h3>阶段</h3>'
      + (stages.map(function (s) {
          return '<div class="tpl-line"><b>' + esc(s.seq || '') + '</b>' + esc(s.title || s.key) + '</div>';
        }).join('') || '<div class="dim">未定义</div>') + '</div>'
      + '<div class="tpl-col"><h3>泳道</h3>'
      + (lanes.map(function (l) {
          return '<div class="tpl-line"><b>' + esc(l.seq || '') + '</b>' + esc(l.title || l.key) + '</div>';
        }).join('') || '<div class="dim">未定义</div>') + '</div>'
      + '</div>'
      + '<h3>节点（' + nodes.length + '）</h3>'
      + '<div class="tpl-table-wrap"><table class="tpl-table"><thead><tr>'
      + '<th>key</th><th>标题</th><th>类型</th><th>泳道</th><th>处理人</th><th>SLA(h)</th>'
      + '</tr></thead><tbody>' + nodeRows + '</tbody></table></div>'
      + '<h3>表单字段（' + fieldCount + '）</h3>'
      + fieldRows
      + membersSection(t)
      + pdfTemplateSection()
      + '</div>';
    bindPdfActions();
  }

  // 岗位 → 人：模板写的是岗位 key，实际 userid 必须能在通讯录里找到，
  // 否则建单当刻就会被判"审批人已离职"。这里把结果摊开，配错了看得见。
  function membersSection(t) {
    var members = (t && t.members) || {};
    var keys = Object.keys(members);
    if (!keys.length) return '';
    var roster = {};
    (S.dir || []).forEach(function (u) { roster[u.userid] = u.name || ''; });
    var missing = 0;
    var rows = keys.map(function (k) {
      var m = members[k] || {};
      var uid = m.userid || '';
      var ok = !!uid && roster[uid] !== undefined;
      if (!ok) missing += 1;
      return '<tr><td>' + esc(k) + '</td><td>' + esc(m.title || '') + '</td>'
        + '<td><code>' + esc(uid) + '</code></td>'
        + '<td>' + esc(ok ? roster[uid] : (m.name || '—')) + '</td>'
        + '<td>' + (ok ? '<span class="chip chip-approved">在职</span>'
                       : '<span class="chip chip-over">不在通讯录</span>') + '</td></tr>';
    }).join('');
    return '<h3>流程岗位（' + keys.length + '）'
      + (missing ? ' · <span style="color:var(--danger)">' + missing + ' 个未匹配</span>' : '')
      + '</h3>'
      + '<div class="help" style="margin-bottom:6px">模板按岗位派人。若显示「不在通讯录」，'
      + '请在 config.json 里加 <code>ecn_role_users</code> 把岗位映射到真实企微 userid，'
      + '例如 <code>{"biz_lead": "SunYf"}</code>；改配置后重启生效。</div>'
      + '<div class="tpl-table-wrap"><table class="tpl-table"><thead><tr>'
      + '<th>岗位 key</th><th>岗位名</th><th>当前 userid</th><th>通讯录姓名</th><th>状态</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table></div>';
  }

  function laneTitle(lanes, key) {
    for (var i = 0; i < lanes.length; i++) if (lanes[i].key === key) return lanes[i].title || key;
    return key || '—';
  }

  function pdfTemplateSection() {
    var box = S.pdfTpl || {};
    if (box.error) {
      return '<div class="files-card"><div class="files-head"><b>PDF 模板</b></div>'
        + '<div class="dim">' + esc(box.error) + '</div></div>';
    }
    var list = box.templates || [];
    var rows = list.length ? list.map(function (x) {
      return '<div class="file-chip"><b>' + esc(x.name) + '</b>'
        + (x.is_default ? '<span class="chip chip-doing">默认</span>' : '')
        + (x.enabled ? '<span class="chip chip-approved">启用</span>'
                     : '<span class="chip chip-revoked">已停用</span>')
        + '<span class="dim">' + esc(x.uploaded_by_name || x.uploaded_by || '')
        + ' · ' + fmt(x.created_at) + '</span>'
        + (box.admin
          ? '<span class="files-acts">'
            + (!x.is_default && x.enabled
              ? '<button class="btn btn-line btn-sm" data-pdf="' + esc(x.id)
                + '" data-pdf-act="default">设为默认</button>' : '')
            + (x.enabled
              ? '<button class="btn btn-line btn-sm" data-pdf="' + esc(x.id)
                + '" data-pdf-act="disable">停用</button>'
              : '<button class="btn btn-line btn-sm" data-pdf="' + esc(x.id)
                + '" data-pdf-act="enable">启用</button>')
            + '</span>'
          : '')
        + '</div>';
    }).join('') : '<div class="dim">还没有上传 PDF 模板；导出时使用内置 A4 版式。</div>';

    var uploader = box.admin
      ? '<div class="tpl-upload">'
        + '<div class="field"><label>模板名称</label>'
        + '<input id="pdfName" class="inp" style="width:100%" placeholder="如：客户版 A4"></div>'
        + '<div class="field"><label>字段映射（ECN key → PDF 域名，可选）</label>'
        + '<textarea id="pdfMap" class="inp" rows="2" style="width:100%"'
        + ' placeholder=\'{"ecn_no":"ecn_no","part_no":"part_no"}\'></textarea></div>'
        + '<div class="field"><label>PDF 文件</label>'
        + '<input id="pdfFile" type="file" accept="application/pdf"></div>'
        + '<label class="check" style="margin:6px 0"><input type="checkbox" id="pdfDefault">'
        + '设为默认模板</label>'
        + '<div><button class="btn btn-pri btn-sm" onclick="Ecn.uploadPdfTemplate()">上传模板</button></div>'
        + '</div>'
      : '<div class="dim">PDF 模板只读（仅管理员可上传 / 停用）。</div>';

    return '<div class="files-card tpl-pdf"><div class="files-head"><b>PDF 模板（'
      + list.length + '）</b><span class="dim">导出时按默认模板生成；停用可随时恢复</span></div>'
      + '<div class="file-list">' + rows + '</div>' + uploader + '</div>';
  }

  function bindPdfActions() {
    Array.prototype.forEach.call($('tplView').querySelectorAll('[data-pdf]'), function (btn) {
      btn.onclick = function () {
        pdfTemplateAction(btn.getAttribute('data-pdf'), btn.getAttribute('data-pdf-act'));
      };
    });
  }

  function reloadPdfTemplates() {
    return api('/api/ecn/pdf-templates').then(function (d) {
      S.pdfTpl = d;
      renderTemplatePage();
    });
  }

  function pdfTemplateAction(id, action) {
    api('/api/ecn/pdf-template', { method: 'POST', body: { id: id, action: action } })
      .then(function () {
        toast({ default: '已设为默认模板', disable: '已停用', enable: '已启用' }[action] || '已更新');
        return reloadPdfTemplates();
      }).catch(fail);
  }

  function uploadPdfTemplate() {
    var fileEl = $('pdfFile');
    var file = fileEl && fileEl.files && fileEl.files[0];
    if (!file) { toast('请选择 PDF 文件'); return; }
    var raw = (($('pdfMap') || {}).value || '').trim();
    if (raw) {
      try { JSON.parse(raw); } catch (e) { toast('字段映射不是合法 JSON'); return; }
    }
    var fd = new FormData();
    fd.append('name', ($('pdfName') || {}).value || '');
    fd.append('field_map', raw || '{}');
    fd.append('is_default', ($('pdfDefault') || {}).checked ? '1' : '0');
    fd.append('file', file);
    toast('正在上传 PDF 模板 …');
    fetch('/api/ecn/pdf-templates', { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          if (!res.ok || (data && data.status === 'error')) {
            var err = new Error((data && data.message) || ('上传失败 ' + res.status));
            err.status = res.status;
            throw err;
          }
          return data;
        });
      })
      .then(function () { toast('模板已上传'); return reloadPdfTemplates(); })
      .catch(fail);
  }

  window.Ecn = {
    back: back, openDetail: openDetail, closeSheet: closeSheet,
    flowZoom: flowZoom, flowReset: flowReset,
    sheetAgree: sheetAgree, sheetReject: sheetReject, sheetAssign: sheetAssign,
    sheetRevoke: sheetRevoke, actSkip: actSkip, actCcRead: actCcRead,
    upload: uploadAttachment, delFile: deleteFile, trash: openTrash,
    restoreFile: restoreFile, sheetAddSign: sheetAddSign, sheetTransfer: sheetTransfer,
    sheetTerminate: sheetTerminate, actRestart: actRestart,
    exportDoc: exportDoc, printDoc: printDoc, changes: showChanges,
    sendComment: sendComment, uploadPdfTemplate: uploadPdfTemplate,
    uploadInSheet: uploadInSheet, saveDraftNow: saveDraftNow
  };

  document.addEventListener('click', function (event) {
    var add = event.target.getAttribute && event.target.getAttribute('data-add-row');
    if (add) { addTableRow(add, event.target.getAttribute('data-add-wrap')); }
  });

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
