"""Execute a finite model-selected plan with server-bound arguments."""
import time

from .interfaces import call_monitor_tool
from .vision import perceive

ALLOWED = {'get_camera_frame', 'get_camera_status', 'list_reid_tracks', 'save_feedback'}


async def execute_plan(event, actions, emit):
    results, seen = [], set()
    for action in actions[:3]:
        tool = action.get('tool')
        if tool not in ALLOWED or tool in seen:
            continue
        seen.add(tool)
        arguments = ({'event_id': event['id']} if tool == 'save_feedback'
                     else {'camera_id': event['camera_id']})
        if tool == 'list_reid_tracks':
            arguments['limit'] = 5
        started = time.monotonic()
        record = {'tool': tool, 'reason': str(action.get('reason', ''))[:240], 'arguments': arguments}
        await emit('communication', 'running', f"工具执行：{tool} · {record['reason']}", f'tool:{tool}:start')
        try:
            output = await call_monitor_tool(tool, arguments)
            if tool == 'get_camera_frame':
                # Do not persist raw image data in the graph or execution feed.
                output = await perceive(output)
                record['status'] = 'completed' if output.get('successful_samples') else 'unavailable'
            else:
                record['status'] = 'completed'
            record['result'] = output
        except Exception:
            # URLs/tokens from protocol exceptions must not enter public logs.
            record.update(status='unavailable', error='tool_unavailable')
        record['latency_ms'] = round((time.monotonic() - started) * 1000)
        await emit('communication', record['status'],
                   f"工具结果：{tool} · {'执行完成' if record['status'] == 'completed' else '未取得可用结果'}", f'tool:{tool}:done')
        results.append(record)
    return results
