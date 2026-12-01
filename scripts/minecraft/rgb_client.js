// Survival controls. This process receives neither the fixture nor the order.
const readline = require('node:readline')
const { once } = require('node:events')
const { createBot } = require('mineflayer')
const { pathfinder, Movements, goals } = require('mineflayer-pathfinder')
const { Vec3 } = require('vec3')
const bot = createBot({host:'127.0.0.1', port:Number(process.argv[2]), username:'Workshop',version:'1.12.2',auth:'offline'})
bot.loadPlugin(pathfinder)
const lines = readline.createInterface({ input:process.stdin })[Symbol.asyncIterator]()
const emit = obj => console.log('VIS '+JSON.stringify(obj))
bot.on('kicked', e => {console.error(JSON.stringify(e)); process.exit(1)})
bot.on('error', e => {console.error(e.message); process.exit(1)})
let measuredPosition, walkingTicks = 0
bot.on('physicsTick', () => {
  const p = bot.entity.position
  if (measuredPosition && Math.hypot(p.x-measuredPosition.x,p.z-measuredPosition.z)>0.001) walkingTicks++
  measuredPosition = p.clone()
})
let last, distance = 0, actionId = 0, cursor = null
bot.on('move', () => {
  const p = bot.entity.position
  if (last) distance += Math.hypot(p.x-last.x,p.z-last.z)
  last = p.clone()
})
// Cuberite can address the same carried slot through window 0 or the open
// container. Mineflayer copies the container's inventory back on close.
function trackWindowPackets() {
  const Item = require('prismarine-item')(bot.registry)
  function mirrorCarriedSlot(slot, item) {
    const w = bot.currentWindow
    const offset = slot - bot.inventory.inventoryStart
    if (w && offset >= 0 && offset < w.inventoryEnd - w.inventoryStart) {
      w.updateSlot(w.inventoryStart + offset, Item.fromNotch(item))
    }
  }
  bot._client.on('set_slot', packet => {
    if (packet.windowId === 0) mirrorCarriedSlot(packet.slot, packet.item)
    if (packet.windowId === -1 || packet.windowId === 255) {
      const stack = Item.fromNotch(packet.item)
      cursor = stack ? {name:stack.name, count:stack.count} : null
    }
  })
  bot._client.on('window_items', packet => {
    if (packet.windowId === 0) packet.items.forEach((item, slot) => mirrorCarriedSlot(slot, item))
  })
  bot._client.on('craft_progress_bar', packet => {
    const w = bot.currentWindow
    if (w && w.id === packet.windowId && w.inventoryStart === 3) {
      if (!w.furnaceBars) w.furnaceBars = {}
      w.furnaceBars[packet.property] = packet.value
    }
  })
}
function snapshot(includeVolume = true) {
  const p=bot.entity.position
  const w=bot.currentWindow
  const carried = w ? w.slots.slice(w.inventoryStart, w.inventoryEnd).filter(Boolean) : bot.inventory.items()
  const out={eye:[p.x,p.y+1.62,p.z], yaw:bot.entity.yaw, pitch:bot.entity.pitch,
    walked:distance, walkingTicks, worldAge:bot.time.age, inventory:carried.map(s=>({name:s.name,count:s.count})),window:null}
  if (w) {
    out.window={type:w.type, start:w.inventoryStart, id:w.id,cursor,bars:w.furnaceBars,
      slots:w.slots.map(s=>s ? {name:s.name,count:s.count} : null)}
    return out
  }
  if (!includeVolume) return out
  // Only the renderer consumes these client-loaded voxels. Neither policy sees this buffer.
  const origin=[Math.floor(p.x)-20,Math.floor(p.y)-4,Math.floor(p.z)-20]
  const shape=[41,12,41]
  const data=Buffer.alloc(shape[0]*shape[1]*shape[2])
  let i=0
  const palette=['air']
  const ids=new Map([['air',0]])
  for(let x=0;x<shape[0];x++) for(let y=0;y<shape[1];y++) for(let z=0;z<shape[2];z++) {
    const b=bot.blockAt(new Vec3(origin[0]+x,origin[1]+y,origin[2]+z),false)
    const name=b?.name || 'air'
    if(!ids.has(name)){ids.set(name,palette.length);palette.push(name)}
    data[i++]=ids.get(name)
  }
  return {...out, origin,shape,palette,voxels:data.toString('base64')}
}
async function interact(action) {
  if(action.kind==='approach' || action.kind==='use') {
    if(bot.currentWindow) throw Error('Close the open window before moving or using a block')
    const p=new Vec3(...action.xyz)
    const center=p.offset(.5,.5,.5)
    const eye=()=>bot.entity.position.offset(0,1.62,0)
    const visible=()=>{
      const delta=center.minus(eye())
      const hit=bot.world.raycast(eye(),delta.normalize(),4.5)
      return hit && hit.position.equals(p)
    }
    if(!visible()) await bot.pathfinder.goto(new goals.GoalNear(p.x,p.y,p.z,2))
    await bot.lookAt(center,true)
    if(action.kind==='use'){
      if(!visible()) throw Error('Selected surface is outside reach or occluded')
      const b=bot.blockAt(p)
      if(!['chest','trapped_chest','furnace','lit_furnace'].includes(b.name)) throw Error('Selected surface has no container window')
      await bot.openBlock(b)
    }
  } else if(action.kind==='click'){
    const w=bot.currentWindow
    if(!w || w.id!==action.windowId) throw Error('Window has changed')
    const stack=w.slots[action.slot]
    actionId=actionId%32767+1
    bot._client.write('window_click',{windowId:w.id,slot:action.slot,mouseButton:action.button==='right'?1:0,
      mode:action.button==='shift'?1:0,action:actionId,item:stack?stack.constructor.toNotch(stack):{blockId:-1}})
    await bot.waitForTicks(4)
  } else if(action.kind==='close'){
    if(bot.currentWindow) bot.closeWindow(bot.currentWindow)
    cursor=null
  } else if(action.kind==='wait'){
    await bot.waitForTicks(action.ticks)
  } else if(action.kind==='look'){
    await bot.look(bot.entity.yaw + action.radians, bot.entity.pitch, false)
  } else if(action.kind==='walk'){
    await bot.look(action.yaw,0,true)
    bot.setControlState('forward',true)
    try {await bot.waitForTicks(action.ticks)} finally {bot.clearControlStates()}
  } else if(action.kind!=='observe'){ throw Error('Unknown control') }
  await bot.waitForTicks(2)
}
async function main(){
  await once(bot,'spawn')
  trackWindowPackets()
  await bot.waitForChunksToLoad();emit({spawn:true})
  if((await lines.next()).value!=='ready') throw Error('Missing fixture barrier')
  await bot.waitForTicks(14)
  const m=new Movements(bot)
  m.canDig=m.allowParkour=m.allowSprinting=false;m.scafoldingBlocks=[]
  bot.pathfinder.setMovements(m)
  last=bot.entity.position.clone();distance=0;walkingTicks=0;measuredPosition=last.clone()
  const recorder = process.argv[3] ? require('./record_player')(bot, snapshot, process.argv[3]) : null
  emit(snapshot())
  for await(const line of { [Symbol.asyncIterator]:()=>lines }){
    const action=JSON.parse(line)
    if(action.kind==='quit'){if (recorder) recorder(); bot.quit();return}
    let error
    try {await interact(action)} catch(e){error=e.message}
    emit({...snapshot(),error})
  }
}
main().then(()=>process.exit(0)).catch(e=>{console.error(e.stack);process.exit(1)})
