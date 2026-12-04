// Export versioned, public game mechanics. This program never connects to a world.
const fs = require('node:fs')
const [version, output, option] = process.argv.slice(2)
if (option && option !== '--mining-times') throw new Error('Unknown export option')
if (!version || !output) throw new Error('Supply a Minecraft version and output JSON path')
const data = require('minecraft-data')(version)
if (!data || data.version.minecraftVersion !== version) throw new Error('Exact game version required')
const Block = option === '--mining-times' ? require('prismarine-block')(version) : null
const itemName = id => id === null ? null : data.items[id].name
const entries = {}
for (const item of Object.values(data.items)) {
  const entry = {}
  const block = data.blocksByName[item.name]
  if (block) {
    entry.harvest_tools = block.harvestTools
      ? Object.keys(block.harvestTools).filter(id => block.harvestTools[id]).map(itemName)
      : null
    entry.hardness = block.hardness
    if (Block && block.diggable && Number.isFinite(block.hardness) && block.hardness >= 0) {
      const sample = Block.fromStateId(block.defaultState, 0)
      const multipliers = data.materials[block.material] || {}
      const tools = new Set([...Object.keys(multipliers), ...Object.keys(block.harvestTools || {})])
      const ticks = id => sample.digTime(id, false, false, false) / 50
      const byTool = { empty_hand: ticks(null) }
      for (const id of tools) {
        if (data.items[id] && ticks(Number(id)) !== byTool.empty_hand) byTool[itemName(id)] = ticks(Number(id))
      }
      if (Object.keys(byTool).length > 1) entry.break_ticks = byTool
    }
  }
  const recipes = data.recipes[item.id] || []
  if (recipes.length) entry.crafting = recipes.map(recipe => ({
    count: recipe.result.count, ...(recipe.inShape
      ? { grid: recipe.inShape.map(row => row.map(itemName)) }
      : { ingredients: recipe.ingredients.map(itemName) })
  }))
  entries[item.name] = entry
}
const catalog = { game_version: version, source: 'PrismarineJS/minecraft-data',
  package_version: require('minecraft-data/package.json').version, entries }
if (Block) catalog.break_time_source = {
  source: 'PrismarineJS/prismarine-block', package_version: require('prismarine-block/package.json').version,
  conditions: 'Estimated native ticks for one uninterrupted block, grounded dry survival, no effects or enchantments. Travel, aiming, and acquiring a tool cost extra.'
}
fs.writeFileSync(output, JSON.stringify(catalog))
