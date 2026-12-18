import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reid import DEFAULTS, Gallery, unit


class ReIDTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)/'reid.sqlite3'
        self.gallery = Gallery(self.path, dict(DEFAULTS))
        self.start = time.time()
        self.box = [10, 10, 70, 150]

    def see(self, camera, track, feature, offset):
        return self.gallery.observe(camera, track, feature, self.box, b'test-thumbnail', self.start+offset)

    def establish(self, camera, track, feature, offset=0):
        self.assertIsNone(self.see(camera, track, feature, offset))
        self.assertIsNone(self.see(camera, track, feature, offset+1))
        return self.see(camera, track, feature, offset+2)

    def test_cross_camera_handoff_and_restart_persistence(self):
        first = self.establish('cam-a', 1, [1, 0, 0])
        second = self.establish('cam-b', 7, [.99, .02, 0], 6)
        self.assertEqual(first['global_id'], second['global_id'])
        self.assertEqual(second['reid_association'], 'cross_camera_candidate')
        reopened = Gallery(self.path, dict(DEFAULTS))
        records = reopened.list()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['camera_count'], 2)
        self.assertEqual([visit['camera_id'] for visit in records[0]['visits']], ['cam-a', 'cam-b'])
        self.assertNotIn('feature', records[0])
        self.assertEqual(reopened.thumbnail(int(first['global_id'][2:])), b'test-thumbnail')
        self.assertIn(int(first['global_id'][2:]), reopened.identities)

    def test_same_camera_simultaneous_people_do_not_share_id(self):
        first = self.establish('cam-a', 1, [1, 0, 0])
        result = None
        for tick in (3, 4, 5):
            self.see('cam-a', 1, [1, 0, 0], tick)
            result = self.see('cam-a', 2, [1, 0, 0], tick)
        self.assertNotEqual(first['global_id'], result['global_id'])

    def test_unknown_overlap_requires_transition_gap(self):
        first = self.establish('cam-a', 1, [1, 0, 0])
        result = None
        for tick in (3, 4, 5):
            self.see('cam-a', 1, [1, 0, 0], tick)
            result = self.see('cam-b', 2, [1, 0, 0], tick)
        self.assertNotEqual(first['global_id'], result['global_id'])

    def test_explicit_overlap_allows_simultaneous_camera_match(self):
        self.gallery.settings['overlap_pairs'] = [['cam-a', 'cam-b']]
        first = self.establish('cam-a', 1, [1, 0, 0])
        result = None
        for tick in (3, 4, 5):
            self.see('cam-a', 1, [1, 0, 0], tick)
            result = self.see('cam-b', 2, [1, 0, 0], tick)
        self.assertEqual(first['global_id'], result['global_id'])

    def test_ambiguous_best_match_is_not_forced(self):
        first = self.establish('cam-a', 1, [1, 0, 0])
        second = None
        for tick in (3, 4, 5):
            self.see('cam-a', 1, [1, 0, 0], tick)
            second = self.see('cam-a', 2, [1, .1, 0], tick)
        self.assertNotEqual(first['global_id'], second['global_id'])
        candidate = self.establish('cam-c', 1, [1, .05, 0], 20)
        self.assertIsNone(candidate)
        self.assertEqual(len(self.gallery.list()), 2)

    def test_expired_gallery_is_not_reused(self):
        first = self.establish('cam-a', 1, [1, 0, 0])
        second = self.establish('cam-b', 1, [1, 0, 0], DEFAULTS['gallery_seconds']+10)
        self.assertNotEqual(first['global_id'], second['global_id'])

    def test_visible_track_is_reserved_between_sparse_feature_samples(self):
        first = self.establish('cam-a', 1, [1, 0, 0])
        self.gallery.local[('cam-a', 1)]['present_at'] = self.start+12
        second = self.establish('cam-a', 2, [1, 0, 0], 10)
        self.assertNotEqual(first['global_id'], second['global_id'])

    def test_unstable_track_and_invalid_features(self):
        self.see('cam-a', 1, [1, 0, 0], 0)
        self.see('cam-a', 1, [0, 1, 0], 1)
        self.assertIsNone(self.see('cam-a', 1, [0, 0, 1], 2))
        self.assertEqual(self.gallery.list(), [])
        for feature in ([0, 0, 0], [np.nan, 1, 2], [np.inf, 1, 2]):
            with self.assertRaises(ValueError):unit(feature)

    def test_appearance_change_releases_local_binding(self):
        first = self.establish('cam-a', 1, [1, 0, 0])
        result = self.establish('cam-a', 1, [0, 1, 0], 3)
        self.assertNotEqual(first['global_id'], result['global_id'])


if __name__ == '__main__':
    unittest.main()
