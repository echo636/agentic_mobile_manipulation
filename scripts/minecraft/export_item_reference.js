// Export versioned, public game mechanics. This program never connects to a world.
const fs = require('node:fs')
const [version, output] = process.argv.slice(2)
if (!version || !output) throw new Error('Supply a Minecraft version and output JSON path')
const data = require('minecraft-data')(version)
if (!data || data.version.minecraftVersion !== version) throw new Error('Exact game version required')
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
fs.writeFileSync(output, JSON.stringify(catalog))
