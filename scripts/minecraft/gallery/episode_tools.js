/* Minecraft episode navigation and supporting records for the shared BEHAVIOR player. */
(() => {
  const data=JSON.parse(document.getElementById('replay-data').textContent);
  const feed=document.getElementById('tool-trace-feed');
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=text;if(cls)n.className=cls;return n;};
  const style=el('style');
  style.textContent='.run-tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:8px 0}.run-tools label{display:inline-flex;align-items:center;gap:5px;color:#426568}.run-tools select{max-width:min(360px,81vw)}.mc-detail{margin:6px 0;border:1px solid #cfdfd9;border-left:3px solid #267c68;border-radius:4px;background:#f5faf8;padding:7px 11px}.mc-detail summary{cursor:pointer;color:#205b50}.mc-detail .plan-scroll{overflow:auto;max-height:340px;margin:8px 0}.plan-scroll svg{display:block}.plan-scroll svg text{font:12px system-ui,sans-serif}.plan-scroll [tabindex]{cursor:pointer}.mc-detail table{border-collapse:collapse}.mc-detail td,.mc-detail th{padding:3px 8px;text-align:left;font-size:12px}.mc-detail p{margin:6px 0}.mc-shot{position:relative;max-width:560px;line-height:0}.mc-shot img{width:100%}.mc-shot i{position:absolute;transform:translate(-50%,-50%);background:#9a4118;border:2px solid white;border-radius:50%;width:19px;height:19px;text-align:center;color:white;font:700 11px/16px system-ui}';
  document.head.append(style);
  const nav=el('div',null,'run-tools');
  function select(label){
    const wrapper=el('label',label), select=el('select');wrapper.append(select);nav.append(wrapper);return select;
  }
  const runs=select('实验回合'),jump=select('跳至 Agent Step');
  runs.add(new Option(data.config.task,data.run_id));
  const url=id=>new URL('../'+encodeURIComponent(id)+'/agent_steps.html',location.href).href;
  fetch('../../index.json').then(r=>r.json()).then(all=>{
    runs.replaceChildren(...all.map(r=>new Option(r.title+' · '+r.tier+' · '+r.id,r.id)));
    runs.value=data.run_id;
  }).catch(()=>{});
  runs.onchange=()=>location.assign(url(runs.value));
  jump.add(new Option('选择步骤',''));
  for(const s of data.steps)jump.add(new Option(s.index+' · '+(s.arguments?.primitive||s.tool),s.index));
  const movie=el('a','整局录像 ↗');movie.href=data.minecraft_video || '../../?run='+encodeURIComponent(data.run_id)+'&mode=video';
  nav.append(movie);document.querySelector('.app-header').append(nav);

  const inspect=id=>{
    if(document.body.classList.contains('trace-mode')===false)document.getElementById('view-trace').click();
    const n=document.getElementById(id);
    if(n){location.hash=id;requestAnimationFrame(()=>n.scrollIntoView({block:'start'}));}
  };
  const judgement=el('article',null,'tt-entry tt-tool');
  judgement.id='evaluation';
  judgement.append(el('strong','独立裁判 · '+(data.evaluation_offline_only.task_success?'通过':'未通过')),el('p',data.evaluation_offline_only.result));
  feed.append(judgement);
  jump.add(new Option('终局裁判','final'));
  jump.onchange=()=>{if(jump.value)inspect(jump.value==='final'?'evaluation':'agent-step-'+jump.value);};
  function synced(){
    const id=location.hash.slice(1);
    jump.value=id==='evaluation'?'final':id.match(/^agent-step-(\d+)$/)?.[1]||'';
    if(id==='evaluation')judgement.scrollIntoView({block:'start'});
  }
  window.addEventListener('hashchange',synced);
  function detail(card,title){
    const d=el('details',null,'mc-detail'), summary=el('summary',title);
    d.append(summary);card.querySelector('.tt-head').after(d);return d;
  }
  const names={use:'打开容器',approach:'接近目标',walk:'行走',click:'点击窗口',wait:'等待',close:'关闭窗口',done:'完成',blocked:'受阻'};
  function motorPanel(card,turns){
    if(!turns.length)return;
    const panel=detail(card,'小脑执行 · '+turns.length+' 条指令');
    panel.addEventListener('toggle',()=>{
      if(!panel.open||panel.dataset.ready)return; panel.dataset.ready='1';
      const picker=el('select');picker.setAttribute('aria-label','小脑指令');
      turns.forEach((t,i)=>picker.add(new Option((i+1)+' · '+names[t.command.kind],i)));
      const scene=el('div',null,'mc-shot'),text=el('pre',null,'tt-json');
      function show(){const t=turns[Number(picker.value)],im=el('img');im.src=t.image;im.alt=t.session+' · '+names[t.command.kind];scene.replaceChildren(im);
        (t.command.clicks||[]).forEach((p,i)=>{const dot=el('i',i+1);dot.style.left=p.point[0]*100+'%';dot.style.top=p.point[1]*100+'%';scene.append(dot);});
        text.textContent=JSON.stringify(t.command,null,2);}
      panel.append(picker,scene,text);picker.onchange=show;show();
    });
  }
  const pretty = s=>(s||'未选工序').replace(/[_-]/g,' ');
  const svgNS='http://www.w3.org/2000/svg';
  const svg=(tag,attrs={})=>{const n=document.createElementNS(svgNS,tag);for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);return n};
  function paint(holder,g,work){
    const ns=g.nodes||[];if(!ns.length)return;
    const byId=new Map(ns.map(n=>[n.id,n])),rank=new Map();
    function level(id,seen=new Set()){
      if(rank.has(id))return rank.get(id);if(seen.has(id))return 0;
      const next=new Set(seen);next.add(id);
      const deps=byId.get(id).after.filter(n=>byId.has(n));
      const r=deps.length?1+Math.max(...deps.map(n=>level(n,next))):0;rank.set(id,r);return r;
    }
    const cols=[],pos=new Map();
    for(const n of ns){const r=level(n.id);(cols[r]??=[]).push(n)}
    cols.forEach((col,x)=>col.forEach((n,y)=>pos.set(n.id,[4+180*x,5+40*y])));
    const canvas=svg('svg',{width:cols.length*180+4,height:Math.max(...cols.map(c=>c.length))*40+10,role:'img','aria-label':'当前 DAG 工序和依赖箭头'});
    for(const n of ns){const [x,y]=pos.get(n.id);for(const parent of n.after){if(!pos.has(parent))continue;
      const [a,b]=pos.get(parent),source=a+148,target=x-2;
      canvas.append(svg('path',{d:'M '+source+' '+(b+15)+' C '+(source+16)+' '+(b+15)+' '+(target-16)+' '+(y+15)+' '+target+' '+(y+15),stroke:'#738f88',fill:'none'}));
      canvas.append(svg('path',{d:'M '+(target-5)+' '+(y+12)+' L '+target+' '+(y+15)+' L '+(target-5)+' '+(y+18),stroke:'#738f88',fill:'none'}));}}
    const description=el('p',byId.get(work)?.work||'点击工序查看内容。');
    for(const n of ns){
      const [x,y]=pos.get(n.id),active=n.id===work,advice=g.recommended.includes(n.id);
      const group=svg('g',{tabindex:0,role:'button','aria-label':n.work});
      if(active)group.dataset.active='true';
      const rect=svg('rect',{x,y,width:148,height:30,rx:4,fill:active?'#ffe6b5':'#fff',stroke:advice?'#148579':active?'#ad7723':'#99b0a9','stroke-width':advice||active?2:1});
      const text=svg('text',{x:x+5,y:y+19,fill:'#243934'});const name=pretty(n.id);text.textContent=name.length>22?name.slice(0,21)+'…':name;
      const title=svg('title');title.textContent=n.work;group.append(rect,text,title);
      group.onclick=()=>{description.textContent=n.work+(n.after.length?'　依赖 '+n.after.map(pretty).join('、'):'')};
      group.onkeydown=e=>{if(e.key==='Enter')group.onclick()};canvas.append(group);
    }
    const scroller=el('div',null,'plan-scroll');scroller.append(canvas);holder.append(scroller,description);
  }
  function diagram(panel,plan) {
    const labels=new Map(plan.ordered_steps.map(s=>[s.step_index,s.step_index+' · '+(s.op_id||s.kind)]));
    const nodes=plan.ordered_steps.map(s=>({id:labels.get(s.step_index),work:(s.op_id||s.kind)+' · '+(s.location||''),
      after:s.causal_predecessors.map(id=>labels.get(id)).filter(Boolean)}));
    paint(panel,{nodes,recommended:nodes.length?[nodes[0].id]:[]},null);
  }
  function planPanel(card,entry,plan,number) {
    const panel=detail(card,'查看本步 DAG · 第 '+number+' 次调度 · '+(plan.ordered_steps[0]?.op_id||plan.status));
    panel.addEventListener('toggle',()=>{
      if(!panel.open||panel.dataset.ready)return;panel.dataset.ready='1';
      const table=el('table'),head=el('tr');
      for (const t of ['求解顺序','地点','主动时长（秒）','后台时长（秒）'])head.append(el('th',t));table.append(head);
      for (const s of plan.ordered_steps){
        const row=el('tr');
        for(const v of [s.op_id||s.kind,s.location,s.active_duration_s,s.passive_duration_s])row.append(el('td',v??'—'));table.append(row);
      }
      const link=el('button','查看这次规划调用的原文');
      link.onclick=()=>{const c=feed.querySelector('[data-call-id="'+entry.call_id+'"]');if(c){c.querySelector('details')?.setAttribute('open','');c.scrollIntoView({block:'start'});}};
      diagram(panel,plan);panel.append(table,link);
    });
  }
  const actions=new Map(data.steps.map(s=>[s.request_id,s]));
  let latest=null;
  const plans=[];
  for(const e of data.model_transcript){
    if(e.tool==='plan_task_graph' && e.kind==='tool_result'){
      for(const t of e.text_blocks||[]){
        try{const d=JSON.parse(t);if(d.ok && Array.isArray(d.plan?.ordered_steps)){plans.push(e);
          latest=[e,d.plan,plans.length];
          const card=feed.querySelector('[data-call-id="'+e.call_id+'"]');
          if(card){card.id='schedule-'+plans.length;const box=detail(card,'DAG '+plans.length+' · 求解器返回的工序依赖');
            box.addEventListener('toggle',()=>{if(box.open&&!box.dataset.ready){box.dataset.ready='1';diagram(box,d.plan);}});}
          break;}}catch{}
      }
    }
    const s=e.kind==='tool_call'&&actions.get(e.call_id);
    if(!s)continue;
    const card=document.getElementById('agent-step-'+s.index);
    if(!card)continue;
    motorPanel(card,s.minecraft_motor);
    if(latest)planPanel(card,...latest);
  }
  if(plans.length) {
    const dag=el('select',null,'sp-jump');dag.setAttribute('aria-label','跳转到调度 DAG');
    dag.add(new Option('DAG · '+plans.length+' 次记录',''));
    plans.forEach((e,i)=>dag.add(new Option('DAG '+(i+1),i+1)));
    document.querySelector('.replay-viewbar').append(dag);
    const showPlan=n=>{const card=document.getElementById('schedule-'+n);if(!card)return;
      document.getElementById('view-trace').click();card.querySelector('.mc-detail').open=true;
      const here=new URL(location.href);here.searchParams.set('dag',n);here.hash='';history.replaceState(null,'',here);
      dag.value=String(n);card.scrollIntoView({block:'start'});};
    dag.onchange=()=>showPlan(Number(dag.value));
    const initial=new URLSearchParams(location.search).get('dag');if(initial)showPlan(Number(initial));
  }
  // The native player advances its clock independently of the public trace's anchors.
  const current=document.getElementById('current-step');
  new MutationObserver(()=>{
    if(document.body.classList.contains('trace-mode'))return;
    const index=Number(document.getElementById('step-select').value);
    jump.value=data.steps[index]?.agent_step??'';
  }).observe(current,{childList:true,characterData:true,subtree:true});
  if(new URLSearchParams(location.search).get('at')==='final')inspect('evaluation');
  else if(location.hash.startsWith('#agent-step-'))requestAnimationFrame(()=>document.getElementById(location.hash.slice(1))?.scrollIntoView({block:'start'}));
  synced();
})();
