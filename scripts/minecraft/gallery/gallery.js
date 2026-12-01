'use strict';
const $ = id => document.getElementById(id);
const query = new URL(location.href).searchParams;
const video = $('player');
const taskOrder = ['single_delivery', 'corridor', 'stone_long', 'glass_long', 'workshop_delivery', 'depot_shift_west', 'depot_shift_east', 'mcu_simple_smelt_beef'];
const groupNames = {brain:'大脑', motor:'小脑', goal:'目标', judge:'裁判', receipt:'回执'};
const tierRank = {'Minimal': 0, 'A': 1, 'A+B': 2};
const cameras = {
  front: ['玩家第一视角 · 连续', '按玩家实际朝向、俯仰、移动和打开的窗口重绘，20 帧/秒。'],
  around: ['玩家四向视角 · 连续', '按同一份玩家记录重绘前、后、左、右四向。场景镜头固定俯角，容器打开时显示窗口，20 帧/秒。'],
  observations: ['四向观测与窗口 · 关键帧', '按采集时刻播放大小脑运行期间保存的观测，两次采集之间保持上一帧。']
};
let rows, ep, record, selectedEvent = -1, visibleEvents = [], pendingTime = null, beyondMedia = false, activeCamera, panel, traceReady = false, activeSource = 0;

function elem(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
function stamp(s) {
  s = Math.floor(Math.max(0,s) || 0);
  return Math.floor(s/60) + ':' + String(s%60).padStart(2,'0');
}
function clock() { return beyondMedia ? ep.duration : pendingTime ?? video.currentTime; }
function urlFor(id, t, camera, section) {
  if (t === undefined) return new URL('runs/'+encodeURIComponent(id)+'/agent_steps.html',location.href).href;
  const u = new URL('./', location.href);
  u.searchParams.set('run', id);
  if (Number.isFinite(t) && t === 0) u.searchParams.set('mode','video');
  if (Number.isFinite(t) && t > 0) u.searchParams.set('t', Number(t.toFixed(2)));
  if (camera && camera !== (rows.find(r => r.id === id)?.video ? 'front' : 'observations')) u.searchParams.set('view', camera);
  if (section === 'trace') u.searchParams.set('panel', section);
  return u.href;
}
function updateLink(write=false) {
  if (!ep) return;
  const url = urlFor(ep.id, clock(), activeCamera, panel);
  $('permalink').href = url;
  if (record?.agent_steps?.length) {
    const at=record.agent_steps.filter(s=>s.t<=clock()+.005).pop();
    const step=new URL(urlFor(ep.id));
    if (beyondMedia) step.searchParams.set('at','final'); else step.hash=at?'agent-step-'+at.number:'start';
    $('stepMode').href=step.href;
  }
  if (write) history.replaceState(null, '', url);
}
async function json(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(url + ' · HTTP ' + res.status);
  return res.json();
}
function numberOf(task) { return '#' + String(taskOrder.indexOf(task)+1).padStart(3,'0'); }
function runsOf(task) { return rows.filter(r => r.case === task).sort((a,b) => tierRank[a.tier]-tierRank[b.tier] || Number(!!b.video)-Number(!!a.video)); }
function overview() {
  $('overview').hidden = false;
  $('overviewLink').setAttribute('aria-current','page');
  const cases = taskOrder.filter(k => rows.some(r => r.case === k));
  const continuous = rows.filter(r => r.video).length;
  $('coverage').textContent = cases.length + ' 项任务（含校准） · ' + rows.length + ' 个已归档通过回合 · ' + continuous + ' 个连续录像回合';
  for (const k of cases) {
    const runs = runsOf(k), tr = elem('tr'), id = elem('td');
    id.append(elem('strong',numberOf(k)+' '+runs[0].title),elem('small',runs[0].goal));
    tr.append(id);
    for (const tier of ['Minimal','A','A+B']) {
      const td = elem('td'), list = runs.filter(r => r.tier === tier);
      if (!list.length) td.textContent = '—';
      for (const r of list) {
        const a = elem('a', r.id+' · '+stamp(r.judge_seconds)+(r.video?' · 连续':''));
        a.href = urlFor(r.id);
        a.title = r.kind+' · 独立裁判通过 · '+r.result;
        td.append(a);
      }
      tr.append(td);
    }
    $('taskTable').append(tr);
  }
}
function library() {
  const group = $('group').value;
  let count = 0;
  $('library').replaceChildren();
  for (const k of taskOrder) {
    const runs = runsOf(k).filter(r => group === 'all' || (group==='continuous' && r.video) ||
      (group==='public' && r.kind==='公开任务移植') || (group==='calibration' && r.case==='single_delivery'));
    if (!runs.length) continue;
    count += runs.length;
    const d = elem('details'), heading = elem('summary', numberOf(k)+' '+runs[0].title);
    heading.append(elem('small',runs.length+' 局'));
    d.open = k === ep.case || group !== 'all';
    d.append(heading);
    for (const r of runs) {
      const a = elem('a',null,'runlink');
      a.href = urlFor(r.id);
      a.append(elem('span',r.tier+' · '+r.id),elem('span',(r.video?'连续':'关键帧')+' · '+stamp(r.judge_seconds)));
      if (r.id === ep.id) a.setAttribute('aria-current','page');
      d.append(a);
    }
    $('library').append(d);
  }
  $('libCount').textContent = count+' 个已归档回合 · 时长取自独立裁判';
}
function setPanel(value, write=true) {
  panel = value;
  const isTrace = value==='trace';
  $('eventsTab').setAttribute('aria-pressed',!isTrace);
  $('traceTab').setAttribute('aria-pressed',isTrace);
  $('eventPanel').hidden = isTrace;
  $('tracePanel').hidden = !isTrace;
  if (isTrace && record && !traceReady) {
    new ReplayToolTrace($('tool-trace-feed'), record, {onReplay: index => {
      const step = record.steps.find(s => s.index === index);
      if (!step) return;
      setPanel('events',false);
      $('filter').value='all'; buildEvents();
      const event = ep.events.findIndex(e => e.group==='brain' && e.t===step.t);
      seek(step.t, event);
      video.scrollIntoView({block:'nearest'});
    }});
    traceReady = true;
    $('traceStatus').textContent = (record.tool_trace.length/2)+' 次大脑工具调用 · 可展开参数、回执和原图。选点标在该次调用引用的观测上。';
  }
  if (isTrace && traceReady) {
    const feed=$('tool-trace-feed');
    const step=record.steps.filter(s => s.t <= clock()+.005).pop();
    const card=step && feed.querySelector('[data-step="'+step.index+'"]');
    feed.querySelector('[aria-current=step]')?.removeAttribute('aria-current');
    if (card) {
      card.setAttribute('aria-current','step');
      feed.scrollTop += card.getBoundingClientRect().top-feed.getBoundingClientRect().top-8;
    }
  }
  updateLink(write);
}
function evidence(index) {
  const data = record?.motor[index];
  $('motorImage').hidden = !data;
  const canvas = $('motorCanvas');
  canvas.replaceChildren();
  if (!data) return;
  const img = elem('img');
  img.src = 'runs/'+ep.id+'/'+data.image;
  img.alt = data.session+' 输入画面';
  canvas.append(img);
  for (const [i, click] of (data.command.clicks || []).entries()) {
    const tag = elem('i',i+1);
    tag.title = click.button;
    tag.style.left = (click.point[0]*100)+'%';
    tag.style.top = (click.point[1]*100)+'%';
    canvas.append(tag);
  }
}
function highlight(index, center=false) {
  if (index < 0) return;
  const previous = $('ev-'+selectedEvent);
  previous?.removeAttribute('aria-current');
  selectedEvent = index;
  const e = ep.events[index], item = $('ev-'+index);
  item?.setAttribute('aria-current','step');
  if (center && item) $('eventList').scrollTop += item.getBoundingClientRect().top - $('eventList').getBoundingClientRect().top - 20;
  $('eventTime').textContent = stamp(e.t)+' · '+groupNames[e.group];
  $('eventName').textContent=e.title; $('eventText').textContent=e.body;
  $('eventMore').textContent=e.detail;
  if (e.group==='judge') $('eventMore').textContent='裁判用时 '+stamp(ep.judge_seconds)+' · '+ep.result;
  evidence(index);
}
function buildEvents() {
  $('eventList').replaceChildren();
  visibleEvents=[];
  for (const [i,e] of ep.events.entries()) {
    if ($('filter').value!=='all' && e.group!==$('filter').value) continue;
    visibleEvents.push(i);
    const b=elem('button',null,'event');
    b.id='ev-'+i;
    b.append(elem('time',stamp(e.t)), elem('span',e.title));
    b.onclick=()=>seek(e.t,i);
    $('eventList').append(b);
  }
  if (selectedEvent>=0) highlight(selectedEvent);
}
function seek(t, index=-1) {
  t = Math.max(0,Math.min(ep.duration,Number(t)||0));
  beyondMedia = Number.isFinite(video.duration) && t > video.duration+.01;
  if (video.readyState >= 1) { pendingTime=null; video.currentTime=Math.min(t,video.duration); }
  else pendingTime=t;
  if (index>=0) highlight(index,true); else sync();
  updateLink(true);
}
function sync() {
  if (!ep) return;
  const t=clock(); let i=0;
  while (i+1<ep.events.length && ep.events[i+1].t<=t+.005) i++;
  if (i!==selectedEvent) highlight(i,!video.paused);
  updateLink();
}
function step(dir) {
  const next = dir>0 ? visibleEvents.find(i=>i>selectedEvent) : visibleEvents.slice().reverse().find(i=>i<selectedEvent);
  if (next!=null) seek(ep.events[next].t,next);
}
function captions() {
  for (const track of video.textTracks) track.mode=$('captions').checked?'showing':'disabled';
}
function source(camera, t=0, resume=false) {
  const version = ++activeSource;
  activeCamera=camera;
  $('camera').value=camera;
  const file = camera==='front' ? ep.video : 'media/'+ep.id+'-'+camera+'.mp4';
  pendingTime=t; beyondMedia=false;
  const rate=Number($('speed').value);
  video.pause(); video.replaceChildren(); video.poster='runs/'+ep.id+'/'+ep.frames[0].file;
  $('captionLabel').hidden=!ep.video;
  video.onloadedmetadata = () => {
    if (version!==activeSource) return;
    const time=pendingTime ?? t;
    pendingTime=null; beyondMedia = time>video.duration+.01;
    video.currentTime=Math.min(time,video.duration);
    video.playbackRate=rate;
    captions(); sync();
    if(resume && !beyondMedia) video.play().catch(()=>{});
  };
  video.src=file;
  if (ep.video) {
    const track=elem('track');
    track.kind='subtitles';track.label='大脑指令';track.srclang='en';track.src='video/'+ep.id+'.vtt';
    video.append(track);
    captions();
  }
  $('mp4').href=file;
  $('viewinfo').textContent=cameras[camera][1] + (camera==='observations'?' 本局 '+ep.frames.length+' 张原始观测。':'');
  video.load(); updateLink();
}
async function main() {
  rows=await json('index.json');
  if (query.get('page')==='overview') {overview();return;}
  const pick=rows.find(r=>r.id===query.get('run')) || rows.find(r=>r.video) || rows[0];
  ep=await json('runs/'+pick.id+'/episode.json');
  if (query.has('step') || !(query.get('mode')==='video' || ['t','panel','view'].some(k=>query.has(k)))) {
    const target=new URL(urlFor(ep.id)), value=query.get('step');
    if (value==='final') target.searchParams.set('at','final');
    else if (value==='0') target.hash='start';
    else if (/^[1-9]\d*$/.test(value||'')) target.hash='agent-step-'+value;
    else if (location.hash) target.hash=location.hash;
    location.replace(target.href);
    return;
  }
  $('watch').hidden=false; $('watchLink').setAttribute('aria-current','page');
  $('name').textContent=numberOf(ep.case)+' '+ep.title;
  $('goal').textContent=ep.goal;
  $('verdict').textContent='独立裁判通过 · '+ep.tier+' · '+ep.id;
  document.title=ep.title+' · '+ep.id+' | Minecraft 回放';
  const tierInfo = {Minimal:'基础视觉执行', A:'视觉执行＋目标树与记忆', 'A+B':'目标树与记忆＋任务图调度'};
  $('tierInfo').textContent=ep.tier+' · '+tierInfo[ep.tier];
  $('group').onchange=library; library();
  $('stepMode').href=urlFor(ep.id);
  $('videoMode').href=urlFor(ep.id,0);
  $('videoMode').setAttribute('aria-current','page');
  const views=ep.video?['front','around','observations']:['observations'];
  for (const key of views) $('camera').add(new Option(cameras[key][0],key));
  buildEvents();
  const start=Number(query.get('t'))||0;
  source(views.includes(query.get('view'))? query.get('view'):views[0],Math.max(0,Math.min(start,ep.duration)));
  $('camera').onchange=()=>{const t=clock(), play=!video.paused;source($('camera').value,t,play);updateLink(true);};
  $('speed').onchange=()=>{video.playbackRate=Number($('speed').value);};
  $('captions').onchange=captions;
  $('eventsTab').onclick=()=>setPanel('events');$('traceTab').onclick=()=>setPanel('trace');
  $('filter').onchange=()=>{buildEvents();if(visibleEvents.length&&!visibleEvents.includes(selectedEvent)){const target=visibleEvents.find(i=>i>=selectedEvent)??visibleEvents[0];seek(ep.events[target].t,target);}};
  $('prev').onclick=()=>step(-1);$('next').onclick=()=>step(1);
  video.ontimeupdate=sync;
  video.onended=()=>{beyondMedia=true;sync();updateLink(true);};
  video.onplay=()=>{beyondMedia=false;};
  video.onseeked=()=>{if(video.currentTime < video.duration-.1)beyondMedia=false;sync();updateLink(true);};
  video.onpause=()=>updateLink(true);
  setPanel(query.get('panel')==='trace'?'trace':'events',false);
  record=await json('runs/'+pick.id+'/trace.json');
  if(selectedEvent>=0)evidence(selectedEvent);
  setPanel(panel,false);
}
main().catch(e=>{$('error').hidden=false;$('error').textContent='回放读取失败 · '+e.message;});
