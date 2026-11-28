// The player receives only the posted order, loaded blocks, inventory and window slots.
const fs = require('node:fs')
const readline = require('node:readline')
const { createBot } = require('mineflayer')
const { pathfinder, Movements, goals } = require('mineflayer-pathfinder')
const { Vec3 } = require('vec3')
const { once } = require('node:events')

const order = JSON.parse(fs.readFileSync(process.argv[2]))
const bot = createBot({ host: '127.0.0.1', port: Number(process.argv[3]), username: 'Workshop',
  version: process.argv[4], auth: 'offline', hideErrors: false })
bot.loadPlugin(pathfinder)
const emit = row => console.log(JSON.stringify(row))
const inputs = readline.createInterface({ input: process.stdin })[Symbol.asyncIterator]()
let walking = 0
let last
let measured = false
bot.on('move', () => {
  const p = bot.entity.position
  if (measured && last) walking += Math.hypot(p.x-last.x, p.z-last.z)
  last = p.clone()
})
bot.on('error', e => { console.error(e.message); process.exit(1) })
bot.on('kicked', reason => { console.error(JSON.stringify(reason)); process.exit(1) })
bot.on('end', () => process.exitCode === undefined && process.exit(1))

function inventory() {
  return Object.fromEntries([...new Set(bot.inventory.items().map(i => i.name))]
    .map(n => [n, bot.inventory.items().filter(i => i.name === n).reduce((s, i) => s+i.count, 0)]))
}

// Cuberite 1.12 sends authoritative slots instead of vanilla transaction confirmations.
let actionNumber = 0
function click(window, slot, button = 0, mode = 0) {
  const stack = window.slots[slot]
  const item = stack ? {blockId:stack.type, itemCount:stack.count, itemDamage:stack.metadata, nbtData:stack.nbt} : {blockId:-1}
  actionNumber = actionNumber % 32767 + 1
  bot._client.write('window_click', {windowId:window.id, slot, mouseButton:button, mode, action:actionNumber, item})
}

function carried(window, name) {
  return window.slots.slice(window.inventoryStart).reduce((n,s) => n+(s?.name===name ? s.count : 0),0)
}

async function transfer(block, open, window, name, count, fromPlayer, furnaceSlot) {
  const a = fromPlayer ? window.inventoryStart : 0
  const b = fromPlayer ? window.inventoryEnd : window.inventoryStart
  const source = window.slots.findIndex((s,i) => i>=a && i<b && s?.name===name && s.count>=count)
  if (source<0) throw Error('Missing stack of '+name+' x'+count)
  const held = carried(window,name)
  const amount = window.slots[source].count
  if (furnaceSlot === undefined && amount === count) {
    click(window,source,0,1) // normal shift-left-click
  } else {
    const dest = furnaceSlot ?? window.slots.findIndex((s,i) => !s && (fromPlayer ? i<window.inventoryStart : i>=window.inventoryStart))
    if (dest<0 || window.slots[dest]) throw Error('No empty destination for '+name)
    click(window,source)
    await bot.waitForTicks(2)
    if (amount === count) click(window,dest)
    else {
      for (let i=0;i<count;i++) { click(window,dest,1); await bot.waitForTicks(2) }
      click(window,source)
    }
  }
  await bot.waitForTicks(3)
  window.close()
  await bot.waitForTicks(2)
  const verified = await open(block)
  const expected = held + (fromPlayer ? -count : count)
  if (carried(verified,name)!==expected) {
    throw Error('Reopened window shows wrong carried count of '+name+': '+carried(verified,name)+' vs '+expected)
  }
  return verified
}

async function execute(step) {
  const [kind, label] = step.split('_')
  const job = order.jobs.find(j => j.station === label)
  if (!job || !['start','collect','deliver'].includes(kind)) throw Error('Unknown order operation: ' + step)
  const x = kind === 'deliver' ? order.home : job.x
  await bot.pathfinder.goto(new goals.GoalBlock(x, 80, 8))
  const block = bot.blockAt(new Vec3(x, 80, 9))
  if (!block) throw Error('Station is outside the loaded world')
  if (kind === 'deliver' || job.skill === 'fetch') {
    if (block.name !== 'chest') throw Error('Expected a chest at the posted station')
    const chest = await bot.openContainer(block)
    const verified = await transfer(block,bot.openContainer,chest,job.output,job.count,kind==='deliver')
    verified.close()
  } else {
    if (!['furnace','lit_furnace'].includes(block.name)) throw Error('Expected a furnace')
    let furnace = await bot.openFurnace(block)
    if (kind === 'start') {
      furnace = await transfer(block,bot.openFurnace,furnace,job.input,job.count,true,0)
      furnace = await transfer(block,bot.openFurnace,furnace,'coal',1,true,1)
    } else {
      while ((furnace.outputItem()?.count || 0) < job.count) {
        if (furnace.inputItem()?.name !== job.input) throw Error('Furnace has no remaining order input')
        await bot.waitForTicks(2)
      }
      if (furnace.outputItem().name !== job.output) throw Error('Unexpected furnace output')
      furnace = await transfer(block,bot.openFurnace,furnace,job.output,job.count,false)
    }
    furnace.close()
  }
  await bot.waitForTicks(2)
}

async function main() {
  await once(bot, 'spawn')
  await bot.waitForChunksToLoad()
  emit({event:'spawn'})
  // The referee prepares a fresh world and releases the trial through stdin.
  const ready = await inputs.next()
  if (ready.done || ready.value !== 'ready') throw Error('Missing trial start')
  await bot.waitForTicks(12)
  const movements = new Movements(bot)
  movements.canDig = movements.allowParkour = movements.allowSprinting = false
  movements.scafoldingBlocks = []
  bot.pathfinder.setMovements(movements)
  const pos = bot.entity.position
  emit({event:'start_location', position:pos, feetColumn:[77,78,79,80,81].map(y=>bot.blockAt(new Vec3(order.home,y,8))?.name), station:bot.blockAt(new Vec3(order.home,80,9))?.name})
  if (Math.abs(pos.x-order.home-0.5)>1 || Math.abs(pos.y-80)>1 || Math.abs(pos.z-8.5)>1) throw Error('Player not at starting station')
  emit({event:'observation', inventory:inventory(), position:pos, order})
  const command = await inputs.next()
  if (command.done) throw Error('Missing policy response')
  const { steps } = JSON.parse(command.value)
  measured = true
  for (const step of steps) {
    emit({event:'begin',step})
    await execute(step)
    emit({event:'receipt',step, inventory:inventory(), walked_m:walking})
  }
  emit({event:'finished', walked_m:walking})
  // Keep the scene loaded until the independent referee inspects the chest.
  await inputs.next()
  process.exitCode = 0
  bot.quit()
  process.exit(0)
}
main().catch(e => { console.error(e.stack); process.exit(1) })
