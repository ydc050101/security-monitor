import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from detector import CameraAI

class TrackingTests(unittest.TestCase):
    def setUp(self):
        self.ai = CameraAI.__new__(CameraAI)
        self.ai._tracks = {}
        self.ai._next_tid = 1

    def track(self, boxes, now):
        result = {'persons': [{'box':box} for box in boxes]}
        self.ai._assign_tracks(result, now)
        return [p['track'] for p in result['persons']]

    def test_short_missed_detections_keep_stationary_track(self):
        first = self.track([[10,10,50,100]], 1)
        self.track([], 2)
        self.assertEqual(self.track([[12,10,52,100]], 3.5), first)

    def test_expired_track_cannot_be_resurrected_by_position(self):
        first = self.track([[10,10,50,100]], 1)
        self.assertNotEqual(self.track([[10,10,50,100]], 6), first)

    def test_detection_order_changes_keep_one_to_one_ids(self):
        a,b = self.track([[10,10,50,100], [70,10,110,100]], 1)
        self.assertEqual(self.track([[72,10,112,100], [12,10,52,100]], 1.2), [b,a])

    def test_global_assignment_avoids_greedy_competition(self):
        # Both detections overlap track A; track B only has one good option.
        a,b = self.track([[0,0,100,100], [80,0,180,100]], 1)
        result = self.track([[45,0,145,100], [0,0,95,100]], 1.2)
        self.assertEqual(result, [b,a])

if __name__=='__main__':unittest.main()
