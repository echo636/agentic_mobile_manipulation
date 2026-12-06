from manipulation_agent.clients.claude_images import expose_robot_images


def test_preserves_tool_ids_text_and_current_camera_order():
    def result(index):
        return {'type': 'tool_result', 'tool_use_id': str(index), 'content': [
            {'type': 'text', 'text': 'observation'}, {'type': 'text', 'text': f'front image_ref={index}'},
            {'type': 'image', 'source': {'data': f'pixels-{index}'}}]}
    calls = [result(i) for i in range(3)]
    messages = [{'role': 'user', 'content': [calls[0]]}, {'role': 'user', 'content': calls[1:]}]
    assert expose_robot_images(messages, 2) == (3, 1)
    assert [b['tool_use_id'] for b in calls] == ['0', '1', '2']
    assert all(b['content'] == [{'type': 'text', 'text': 'observation'}] for b in calls)
    assert messages[-1]['content'][2:] == [
        {'type': 'text', 'text': 'front image_ref=1'}, {'type': 'image', 'source': {'data': 'pixels-1'}},
        {'type': 'text', 'text': 'front image_ref=2'}, {'type': 'image', 'source': {'data': 'pixels-2'}}]
    assert expose_robot_images(messages, 2) == (0, 0)
