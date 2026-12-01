"""Replay-only presentation for the paired experiment pages."""
from manipulation_agent.replay_shell import render_replay_shell as base_shell

DISPLAY_READER = "/* Build the viewer's attachment list from the archived tool response. */\nfunction readReplayDisplayData(element) {\n  const data = JSON.parse(element.textContent);\n  for (const entry of [...(data.model_transcript || []), ...(data.tool_trace || [])]) {\n    if (!entry.images?.length) continue;\n    let panel = entry.structured_content?.visual_evidence?.sha256;\n    for (const block of entry.text_blocks || []) {\n      if (panel) break;\n      if (typeof block !== 'string' || !block.includes('\"visual_evidence\"')) continue;\n      try { panel = JSON.parse(block)?.visual_evidence?.sha256; } catch { continue; }\n    }\n    if (!panel) continue;\n    const images = entry.images.filter(image => image.sha256 !== panel);\n    const hidden = entry.images.length - images.length;\n    if (!hidden) continue;\n    entry.images = images;\n    if (Number.isFinite(entry.image_count)) entry.image_count -= hidden;\n    if (Number.isFinite(entry.image_delivery?.attachment_count)) entry.image_delivery.attachment_count -= hidden;\n  }\n  return data;\n}\n"
ARCHIVE_READ = "JSON.parse($('replay-data').textContent)"
DISPLAY_READ = "readReplayDisplayData($('replay-data'))"


def camera_display(page):
    # Only edit the scripts after the archive. Recorded text and image digests stay byte-identical.
    archive_end = page.index('</script>', page.index('id="replay-data"')) + len('</script>')
    scripts = page[archive_end:]
    if ARCHIVE_READ not in scripts:
        return page
    scripts = scripts.replace(ARCHIVE_READ, DISPLAY_READ)
    scripts = scripts.replace('<script>', '<script>\n' + DISPLAY_READER, 1)
    return page[:archive_end] + scripts


def render_replay_shell(embedded, **kwargs):
    return camera_display(base_shell(embedded, **kwargs))
