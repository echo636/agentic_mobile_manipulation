// Observer-only private capture for replay. Nothing from this file enters the model channel.
const fs = require('node:fs')

module.exports = function recordPlayer(bot, snapshot, file) {
  const fd = fs.openSync(file, 'wx')
  let dirty = true
  let previousView, previousCell
  const emit = value => fs.writeSync(fd, JSON.stringify(value) + '\n')
  const invalidate = () => { dirty = true }
  bot.on('blockUpdate', invalidate)
  bot.on('chunkColumnLoad', invalidate)
  function sample() {
    const t = Date.now() / 1000
    const state = snapshot(false)
    const cell = state.eye.map(Math.floor).join(',')
    let world
    if (!state.window && (dirty || cell !== previousCell)) {
      const {origin, shape, voxels, palette} = snapshot()
      world = {origin, shape, voxels, palette}
      previousCell = cell
      dirty = false
    }
    const view = {eye: state.eye, yaw: state.yaw, pitch: state.pitch, window: state.window}
    const key = JSON.stringify(view)
    if (world || key !== previousView) emit({t, world, view})
    else emit({t})
    previousView = key
  }
  sample()
  const timer = setInterval(sample, 50)
  return () => {
    clearInterval(timer)
    bot.removeListener('blockUpdate', invalidate)
    bot.removeListener('chunkColumnLoad', invalidate)
    sample()
    fs.closeSync(fd)
  }
}
