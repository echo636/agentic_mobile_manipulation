'use strict';

function showAgentSteps(episode, data, linkStep) {
  const actions = data.agent_steps;
  const terminal = actions.length + 1;
  const entries = data.tool_trace;
  const inputs = new Map(entries.filter(e=>e.kind==='tool_call').map(e=>[e.call_id,e]));
  const viewNames = {front:'前', back:'后', left:'左', right:'右'};
  const verbs = {use:'打开容器',approach:'接近目标',walk:'行走',click:'点击窗口',wait:'等待',close:'关闭窗口',done:'完成',blocked:'受阻'};
  const content = $('stepContent');
  let current = 1, timer;
  const stepTitle = a => a.tool==='look'?'转向观察':inputs.get(a.request_id).arguments.primitive==='navigate_to'?'导航':'操作';
  const link = n => {
    const u = new URL('./',location.href);
    u.searchParams.set('run',episode.id);
    u.searchParams.set('step',n===terminal?'final':n);
    return u.href;
  };
  function stop() {
    clearInterval(timer); timer=null;
    $('stepPlay').textContent='▶ 自动逐步';
  }
  function photo(file, title, markers=[]) {
    const f=elem('figure',null,'obsFig'), wrap=elem('a',null,'obsWrap'), img=elem('img');
    wrap.href=file; wrap.target='_blank'; wrap.rel='noopener'; img.src=file; img.alt=title;
    wrap.append(img);
    for (const m of markers) {
      const dot=elem('span',m.label,'obsDot');
      dot.style.left=m.point[0]*100+'%'; dot.style.top=m.point[1]*100+'%';
      dot.setAttribute('aria-label',title+' · '+m.point.join(', ')); wrap.append(dot);
    }
    f.append(wrap,elem('figcaption',title));
    return f;
  }
  function views(images,target) {
    const grid=elem('div',null,'obsGrid');
    for (const im of images) {
      const match=target?.image_ref===im.image_ref;
      const label=viewNames[im.view]+'视'+(match?' · 大脑选点 ('+target.point.join(', ')+')':'');
      const f=photo(im.file,label,match?[{point:target.point,label:''}]:[]);
      if(match) f.classList.add('selectedView');
      grid.append(f);
    }
    return grid;
  }
  function row(label,value) {
    const box=elem('div',null,'stepRow');
    box.append(elem('strong',label),elem('span',value));return box;
  }
  function inventory(items) { return items==null?'未记录':items.map(i=>i.name+' ×'+i.count).join('，')||'空'; }
  function related(from,to) {
    const slice=entries.slice(from,to);
    const calls=slice.filter(e=>e.kind==='tool_call');
    if(!calls.length)return;
    const d=elem('details',null,'stepNotes');
    d.append(elem('summary','这段决策中的其他工具调用（'+calls.length+'）'));
    new ReplayToolTrace(d.appendChild(elem('div')), {tool_trace:slice,steps:data.steps});
    content.append(d);
  }
  function motors(action) {
    const indices=action.motor_events;
    if(!indices.length) {
      content.append(row('小脑',action.tool==='look'?'由玩家转向接口执行。':'本步没有记录到小脑指令。'));
      return;
    }
    const box=elem('section',null,'motorBox'), bar=elem('div',null,'motorBar'), stage=elem('div');
    const menu=elem('select'), prev=elem('button','←'), next=elem('button','→');
    prev.setAttribute('aria-label','上一个小脑动作');next.setAttribute('aria-label','下一个小脑动作');
    menu.setAttribute('aria-label','本步的小脑动作');bar.append(elem('strong','小脑执行'),prev,menu,next);
    for(const [i,k] of indices.entries())menu.add(new Option((i+1)+' / '+indices.length+' · '+verbs[data.motor[k].command.kind],i));
    function turn(n) {
      menu.value=String(n);prev.disabled=n===0;next.disabled=n===indices.length-1;
      const k=indices[n], m=data.motor[k], event=episode.events[k], cmd=m.command;
      const marks=(cmd.clicks||[]).map((click,i)=>({point:click.point,label:i+1}));
      stage.replaceChildren(photo('runs/'+episode.id+'/'+m.image,m.session+' · '+verbs[cmd.kind],marks),
        elem('p',event.body||event.detail||event.title));
    }
    prev.onclick=()=>turn(Number(menu.value)-1);next.onclick=()=>turn(Number(menu.value)+1);
    menu.onchange=()=>turn(Number(menu.value));
    box.append(bar,stage);content.append(box);turn(0);
  }
  function draw(n, manual=false) {
    if(manual)stop();
    current=n; $('stepSelect').value=String(n); $('stepPrev').disabled=n===0; $('stepNext').disabled=n===terminal;
    $('stepPlay').disabled=n===terminal;
    if(n===terminal)stop();
    const u=link(n); $('stepLink').href=u; history.replaceState(null,'',u);
    content.replaceChildren(); const a=actions[n-1];
    $('videoMode').href=urlFor(episode.id,a?.t??(n===0?0:episode.duration));
    if(n===0) {
      content.append(elem('h2','初始观测'),elem('p',episode.raw_instruction),
        views(actions[0].before), row('初始背包',inventory(actions[0].before_inventory)));
      return;
    }
    if(n===terminal) {
      content.append(elem('h2','终局 · 独立裁判通过'),elem('p',episode.goal),
        row('裁判记录',episode.result),row('实际用时',stamp(episode.judge_seconds)));
      const last=entries.findIndex(e=>e.kind==='tool_result' && e.call_id===actions.at(-1).request_id);
      related(last+1,entries.length);
      return;
    }
    const call=inputs.get(a.request_id), args=call.arguments;
    const head=elem('div',null,'stepHeading');
    head.append(elem('h2','Agent Step '+n+' / '+actions.length+' · '+stepTitle(a)),
      elem('span',a.ok?'调用成功':'调用失败',a.ok?'stepOk':'stepFail'));
    content.append(head);
    if(args.intent)content.append(row('大脑意图',args.intent));
    if(args.instruction)content.append(row('委派指令',args.instruction));
    if(a.tool==='look')content.append(row('转向',String(args.yaw_degrees)+'°'));
    const tabs=elem('div',null,'frameTabs'), gallery=elem('div');
    const pre=elem('button','动作前 · 观察与选点'), post=elem('button','动作后 · 返回观测');
    function switchFrame(after) {
      pre.setAttribute('aria-pressed',String(!after));post.setAttribute('aria-pressed',String(after));
      gallery.replaceChildren(views(after?a.after:a.before,after?null:args.target));
    }
    pre.onclick=()=>switchFrame(false); post.onclick=()=>switchFrame(true);
    tabs.append(pre,post);content.append(tabs,gallery);switchFrame(false);
    if(a.error)content.append(row('错误回执',a.error.code+' · '+a.error.message));
    if(a.receipt)content.append(row('小脑回执',a.receipt.report));
    content.append(row('背包变化',inventory(a.before_inventory)+' → '+inventory(a.after_inventory)));
    motors(a);
    const previous=n===1?-1:entries.findIndex(e=>e.kind==='tool_result' && e.call_id===actions[n-2].request_id);
    related(previous+1,entries.indexOf(call));
  }
  for(const [n,label] of [[0,'初始观测'],...actions.map(a=>[a.number,'Step '+a.number+' · '+stepTitle(a)]),[terminal,'终局裁判']]) {
    $('stepSelect').add(new Option(label,n));
  }
  $('stepPrev').onclick=()=>draw(Math.max(0,current-1),true);
  $('stepNext').onclick=()=>draw(Math.min(terminal,current+1),true);
  $('stepSelect').onchange=()=>draw(Number($('stepSelect').value),true);
  $('stepPlay').onclick=()=>{
    if(timer){stop();return;}
    timer=setInterval(()=>draw(Math.min(terminal,current+1)),3000);
    $('stepPlay').textContent='暂停逐步播放';
  };
  document.addEventListener('keydown',e=>{
    if(e.altKey||e.ctrlKey||e.metaKey||e.shiftKey||e.target.closest('input,textarea,select,[contenteditable=true]'))return;
    if(e.key==='ArrowLeft'||e.key==='ArrowRight'){e.preventDefault();draw(Math.max(0,Math.min(terminal,current+(e.key==='ArrowLeft'?-1:1))),true);}
  });
  const wanted=linkStep==='final'?terminal:linkStep===null?1:Number(linkStep);
  draw(Number.isInteger(wanted)&&wanted>=0&&wanted<=terminal?wanted:1);
}
