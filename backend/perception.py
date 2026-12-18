"""Bounded visual evidence from existing buffers and recorded event media."""
import base64
import re
from pathlib import Path


def encode_frame(pixels, *, source, captured_at, **metadata):
    import cv2
    if pixels is None or not pixels.size:
        return None
    height, width = pixels.shape[:2]
    scale = min(1, 640 / max(width, height))
    if scale < 1:
        pixels = cv2.resize(pixels, (round(width * scale), round(height * scale)))
    ok, jpeg = cv2.imencode('.jpg', pixels, [cv2.IMWRITE_JPEG_QUALITY, 75])
    if not ok:
        return None
    return {"mime_type": "image/jpeg", "data": base64.b64encode(jpeg).decode(),
            "source": source, "captured_at": captured_at,
            "width": pixels.shape[1], "height": pixels.shape[0], **metadata}


def current_frame(jpeg, captured_at):
    import cv2
    import numpy as np
    if not jpeg or len(jpeg) > 16_000_000:
        return None
    return encode_frame(cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR),
                        source="current_camera", captured_at=captured_at)


def event_frames(event, directory):
    """Never follow a path supplied by a model or event payload."""
    import cv2
    event_id = event['id']
    if not re.fullmatch(r'[0-9a-f]{12}', event_id):
        raise ValueError('Invalid event id')
    root = Path(directory).resolve()
    frames = []
    snapshot = root / f'{event_id}.jpg'
    if event.get('snapshot') and snapshot.is_file() and not snapshot.is_symlink():
        image = encode_frame(cv2.imread(str(snapshot)), source="event_snapshot",
                             captured_at=None, event_timestamp=event['ts'])
        if image:
            frames.append(image)
    video = root / f'{event_id}.mp4'
    if event.get('video_status') == 'ready' and event.get('video') and video.is_file() and not video.is_symlink():
        capture = cv2.VideoCapture(str(video))
        try:
            count, fps = capture.get(cv2.CAP_PROP_FRAME_COUNT), capture.get(cv2.CAP_PROP_FPS)
            if fps > 0 and count > 1:
                for fraction in (.25, .75):
                    index = int((count - 1) * fraction)
                    capture.set(cv2.CAP_PROP_POS_FRAMES, index)
                    ok, pixels = capture.read()
                    if ok:
                        image = encode_frame(pixels, source="event_video_keyframe", captured_at=None,
                                             offset_seconds=round(index / fps, 2))
                        if image:
                            frames.append(image)
        finally:
            capture.release()
    return {"event_id": event_id, "camera_id": event['camera_id'], "frames": frames,
            "scope": "event", "video_understanding": "sampled_keyframes_only",
            "reason": (None if frames else "evidence_expired" if event.get('video_status') == 'expired'
                       else "recording_pending" if event.get('video_status') == 'pending'
                       else "storage_blocked" if event.get('snapshot_status') == 'storage_blocked'
                       else "event_media_missing")}
