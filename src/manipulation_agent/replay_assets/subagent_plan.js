/* Visualize recorded planner replies and actor edits; never infer completion. */
(() => {
  'use strict';
  const source = document.getElementById('replay-data');
  const feed = document.getElementById('tool-trace-feed');
  if (!source || !feed) return;
  const data = JSON.parse(source.textContent);
  const entries = data.tool_trace || data.model_transcript || [];
  const calls = new Map(entries.filter(e => e.kind === 'tool_call').map(e => [e.call_id, e]));
  const cards = [...feed.querySelectorAll('.tt-entry')];
  const plans = [];
  const consultations = [];
  const node = (tag, text, cls) => {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  };
  const svg = (tag, attrs = {}) => {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    return el;
  };

  function drawPlan(panel, plan, number) {
    const byId = new Map(plan.nodes.map(n => [n.id, n]));
    const levels = new Map();
    let remaining = [...plan.nodes];
    while (remaining.length) {
      const ready = remaining.filter(n => Array.isArray(n.after) && n.after.every(id => levels.has(id)));
      if (!ready.length || byId.size !== plan.nodes.length) {
        panel.append(node('p', '依赖关系无法绘图，请查看下方规划原文。', 'sp-caption'));
        return;
      }
      for (const n of ready) levels.set(n.id, Math.max(-1, ...n.after.map(id => levels.get(id))) + 1);
      remaining = remaining.filter(n => !levels.has(n.id));
    }
    const origin = plan.localUpdate ? '主 agent 更新' : '规划者建议';
    panel.append(node('h3', `DAG ${number} · ${origin}${plan.version ? ` · v${plan.version}` : ''} · ${plan.nodes.length} 项剩余工作`, 'sp-title'));
    panel.append(node('p', plan.localUpdate
      ? '箭头表示当前前置关系；蓝色节点是主 agent 已选择执行的工作。完成声明来自主 agent，不是独立评估。'
      : '箭头表示必要前置；蓝色节点是建议的下一段工作，编号表示建议顺序。此图记录计划，不表示已经执行。', 'sp-caption'));
    if (plan.progress) panel.append(node('p', plan.progress, 'sp-caption'));
    if (plan.reportedCompleted?.length) panel.append(node('p', `本次报告完成：${plan.reportedCompleted.map(n => n.id).join(', ')}`, 'sp-caption'));
    if (!plan.nodes.length) {
      panel.append(node('p', '当前 DAG 没有列出剩余工作。', 'sp-caption'));
      return;
    }
    const next = Array.isArray(plan.next) ? plan.next : [];
    const viewport = node('div', null, 'sp-viewport');
    viewport.tabIndex = 0;
    viewport.setAttribute('aria-label', `规划 ${number} 的操作依赖图，可滚动查看`);
    const graph = node('div', null, 'sp-graph');
    const nodes = new Map();
    const edges = plan.nodes.flatMap(n => n.after.map(id => ({from: id, to: n.id})));
    const skips = edges.filter(e => levels.get(e.to) - levels.get(e.from) > 1);
    if (skips.length) graph.style.paddingRight = `${36 + skips.length * 12}px`;
    const lines = svg('svg', {class: 'sp-edges', 'aria-hidden': 'true'});
    const defs = svg('defs');
    const markerId = `sp-arrow-${number}`;
    const marker = svg('marker', {id: markerId, viewBox: '0 0 10 10', refX: 9, refY: 5,
      markerWidth: 7, markerHeight: 7, orient: 'auto-start-reverse'});
    marker.append(svg('path', {d: 'M 0 0 L 10 5 L 0 10 z', fill: '#64748b'}));
    defs.append(marker);
    lines.append(defs);
    graph.append(lines);
    for (let level = 0; level <= Math.max(...levels.values()); level++) {
      const row = node('div', null, 'sp-row');
      for (const n of plan.nodes.filter(n => levels.get(n.id) === level)) {
        const order = next.indexOf(n.id);
        const box = node('div', null, `sp-node${order >= 0 ? ' sp-next' : ''}`);
        box.dataset.nodeId = n.id;
        if (order >= 0) box.append(node('span', plan.localUpdate ? '当前选择执行' : `下一段 · ${order + 1}`, 'sp-next-label'));
        box.append(node('p', n.work, 'sp-work'), node('span', n.id, 'sp-node-id'));
        if (n.after.length) box.title = `前置：${n.after.join(', ')}`;
        nodes.set(n.id, box);
        row.append(box);
      }
      graph.append(row);
    }
    viewport.append(graph);
    panel.append(viewport);
    const paths = edges.map(e => {
      const path = svg('path', {'data-from': e.from, 'data-to': e.to,
        fill: 'none', stroke: '#64748b', 'stroke-width': 1.5, 'marker-end': `url(#${markerId})`});
      lines.append(path);
      return path;
    });
    function layout() {
      if (!graph.clientWidth) return;
      const origin = graph.getBoundingClientRect();
      lines.setAttribute('width', graph.scrollWidth);
      lines.setAttribute('height', graph.scrollHeight);
      const boxes = new Map([...nodes].map(([id, el]) => [id, el.getBoundingClientRect()]));
      const right = Math.max(...[...boxes.values()].map(r => r.right - origin.left));
      edges.forEach((e, i) => {
        const a = boxes.get(e.from), b = boxes.get(e.to);
        const x = a.left + a.width / 2 - origin.left, y = a.bottom - origin.top;
        const tx = b.left + b.width / 2 - origin.left, ty = b.top - origin.top;
        const skip = skips.indexOf(e);
        const lane = right + 20 + skip * 12;
        paths[i].setAttribute('d', skip < 0
          ? `M ${x} ${y} C ${x} ${(y + ty) / 2}, ${tx} ${(y + ty) / 2}, ${tx} ${ty - 2}`
          : `M ${x} ${y} V ${y + 18} H ${lane} V ${ty - 18} H ${tx} V ${ty - 2}`);
      });
    }
    new ResizeObserver(layout).observe(graph);
    requestAnimationFrame(layout);
    if (Array.isArray(plan.memory) && plan.memory.length) {
      const details = node('details', null, 'sp-memory');
      details.append(node('summary', `规划记忆 · ${plan.memory.length} 条`));
      const list = node('ul');
      for (const text of plan.memory) list.append(node('li', text));
      details.append(list);
      panel.append(details);
    }
  }

  const shownProposals = new Set();
  for (const entry of entries) {
    const call = calls.get(entry.call_id);
    const tool = entry.tool || call?.tool;
    if (entry.kind !== 'tool_result') continue;
    const planningTool = tool === 'plan_task' || tool === 'update_plan';
    let plan = planningTool ? entry.structured_content : null;
    let background = null;
    for (const text of entry.text_blocks || []) {
      if (!planningTool && !text.includes('"background_advice"')) continue;
      try {
        const value = JSON.parse(text);
        const ticket = value?.background_advice || (tool === 'plan_task' ? value : null);
        if (ticket?.status === 'ready' && Array.isArray(ticket.proposal?.nodes)) {
          background = ticket;
          plan = {...ticket.proposal, progress: '顾问基于观测 '+ticket.source_revision+' 提议，执行大脑在观测 '+ticket.current_revision+' 收到。'};
          break;
        }
        if (planningTool && (Array.isArray(value?.nodes) || Array.isArray(value?.remaining))) { plan = value; break; }
      } catch {}
    }
    if (background && shownProposals.has(background.id)) continue;
    if (tool === 'update_plan' && Array.isArray(plan?.remaining)) {
      let args = call?.arguments || {};
      if (typeof args === 'string') { try { args = JSON.parse(args); } catch { args = {}; } }
      plan = {...plan, nodes: plan.remaining, next: plan.active ? [plan.active] : [], localUpdate: true,
        progress: args.progress, reportedCompleted: args.completed};
    }
    if (plan?.ok === false || !Array.isArray(plan?.nodes)) continue;
    const card = cards.find(c => c.dataset.callId === entry.call_id &&
      (c.dataset.resultSequence === String(entry.sequence) || c.dataset.sequence === String(entry.sequence)))
      || cards.find(c => c.dataset.callId === entry.call_id);
    if (!card || card.querySelector('.sp-panel')) continue;
    const panel = node('section', null, 'sp-panel');
    const number = plans.length + 1;
    panel.id = `planner-call-${number}`;
    const original = [...card.querySelectorAll(':scope > details')].find(d => d.querySelector('summary')?.textContent === '工具返回 · 完整原文');
    card.insertBefore(panel, original || null);
    drawPlan(panel, plan, number);
    plans.push(panel);
    if (background) shownProposals.add(background.id);
    if (background || tool === 'plan_task') consultations.push(panel);
  }
  if (!plans.length) return;
  const jump = node('select', null, 'sp-jump');
  jump.setAttribute('aria-label', '跳转到 DAG 建议或主 agent 更新');
  jump.append(new Option(`DAG · ${plans.length} 次记录`, ''));
  plans.forEach((panel, i) => jump.append(new Option(panel.querySelector('h3')?.textContent || `DAG ${i + 1}`, String(i + 1))));
  document.querySelector('.replay-viewbar').append(jump);
  function navigate(value) {
    const panel = plans[Number(value) - 1];
    if (!panel) return;
    document.getElementById('view-trace').click();
    requestAnimationFrame(() => panel.scrollIntoView({block: 'start'}));
    const url = new URL(location.href);
    url.hash = '';
    url.searchParams.delete('plan');
    url.searchParams.set('dag', value);
    history.replaceState(null, '', url);
    jump.value = value;
  }
  jump.onchange = () => navigate(jump.value);
  const params = new URLSearchParams(location.search);
  const oldPlan = consultations[Number(params.get('plan')) - 1];
  const requested = params.get('dag') || (oldPlan ? String(plans.indexOf(oldPlan) + 1) : null);
  if (requested) navigate(requested);
})();
