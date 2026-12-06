"""Present MCP camera attachments as native user images for Messages relays."""

def expose_robot_images(messages, keep_latest=0):
    """Move existing image blocks and labels together, keeping every tool receipt and ID."""
    groups = []
    for message in messages:
        content = message.get('content')
        if message.get('role') != 'user' or not isinstance(content, list):
            continue
        for block in content:
            items = block.get('content')
            if block.get('type') == 'tool_result' and isinstance(items, list):
                if any(item.get('type') == 'image' for item in items):
                    groups.append((content, block))

    dropped = 0
    for index, (content, block) in enumerate(groups):
        retain = not keep_latest or index >= len(groups) - keep_latest
        result = []
        for item in block['content']:
            if item.get('type') != 'image':
                result.append(item)
                continue
            label = result[-1].get('text', '') if result else ''
            if 'image_ref=' in label or label.startswith('RGB'):
                caption = result.pop()
                if retain:
                    content.append(caption)
            if retain:
                content.append(item)
            else:
                dropped += 1
        block['content'] = result
    return len(groups), dropped
