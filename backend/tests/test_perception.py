import tempfile
import unittest
from pathlib import Path
import cv2
import numpy as np
from backend.perception import event_frames, current_frame

class PerceptionTests(unittest.TestCase):
    def test_image_bounds_event_video_sampling_and_no_payload_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = np.full((720, 1280, 3), 160, dtype=np.uint8)
            cv2.imwrite(str(root/'abcdef123456.jpg'), image)
            out = cv2.VideoWriter(str(root/'abcdef123456.mp4'), cv2.VideoWriter_fourcc(*'mp4v'), 10, (1280,720))
            for _ in range(20):out.write(image)
            out.release()
            event = {'id': 'abcdef123456', 'ts': 123, 'camera_id': 'test', 'snapshot': '/etc/passwd', 'video': 'http://untrusted', 'video_status': 'ready'}
            result = event_frames(event, root)
            self.assertEqual(len(result['frames']), 3)
            self.assertEqual(result['frames'][0]['event_timestamp'], 123)
            self.assertIsNone(result['frames'][0]['captured_at'])
            self.assertTrue(all(max(f['width'],f['height'])<=640 for f in result['frames']))
            self.assertIsNone(result['frames'][1]['captured_at'])
            self.assertLess(result['frames'][1]['offset_seconds'], result['frames'][2]['offset_seconds'])
            (root/'abcdef123456.jpg').unlink()
            (root/'abcdef123456.jpg').symlink_to('/etc/passwd')
            event['video_status']='unavailable'
            self.assertFalse(event_frames(event,root)['frames'])
            with self.assertRaises(ValueError):event_frames({**event,'id':'../../etc/passwd'},root)

    def test_missing_history_has_explicit_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            event={'id':'abcdef123456','ts':123,'camera_id':'test','snapshot':'','video':'','video_status':'expired'}
            self.assertEqual(event_frames(event,directory)['reason'],'evidence_expired')
            self.assertEqual(event_frames({**event,'video_status':'pending'},directory)['reason'],'recording_pending')
            self.assertEqual(event_frames({**event,'video_status':'unavailable'},directory)['reason'],'event_media_missing')

    def test_invalid_camera_frame_is_unavailable(self):
        self.assertIsNone(current_frame(b'not an image',100))
        self.assertIsNone(current_frame(None,100))
