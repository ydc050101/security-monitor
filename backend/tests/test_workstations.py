import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import DetectionConfig
from detector import CameraAI, SeatState


class WorkstationTests(unittest.TestCase):
    def test_candidate_post_starts_monitoring_only_after_confirmed_presence(self):
        cfg = DetectionConfig(interval=0.5, leave_seconds=1, presence_confirm_seconds=1,
                              workstations=[[0, 0, 0.4, 1], [0.6, 0, 1, 1]],
                              workstations_require_presence=True)
        camera = type("Camera", (), {"id": "test", "name": "test"})()
        detector = type("Detector", (), {"ready": True, "error": ""})()
        ai = CameraAI(camera, cfg, detector, lambda *args: None)
        first = {"box": [5, 10, 35, 90], "kp": []}
        second = {"box": [65, 10, 95, 90], "kp": []}
        for tick in range(8):
            out = ai._apply_seats(tick * 0.5, 0.5, {}, [first], 100, 100)
        self.assertEqual([seat["state"] for seat in out["seats"]], ["present", "empty"])
        for tick in range(8, 11):
            ai._apply_seats(tick * 0.5, 0.5, {}, [first, second], 100, 100)
        outputs = [ai._apply_seats(tick * 0.5, 0.5, {}, [first], 100, 100)
                   for tick in range(11, 17)]
        self.assertEqual([out["seat"] for out in outputs if out["alert"]], [2])
        self.assertEqual(outputs[-1]["state_seat"], 2)

    def test_empty_seat_alarms_while_another_seat_is_occupied(self):
        cfg = DetectionConfig(
            interval=0.5, leave_seconds=1, absence_confirm_seconds=0.5,
            workstations=[[0, 0, 0.45, 1], [0.55, 0, 1, 1]],
        )
        camera = type('Camera', (), {'id': 'test', 'name': 'test'})()
        detector = type('Detector', (), {'ready': True, 'error': ''})()
        ai = CameraAI(camera, cfg, detector, lambda *args: None)
        person = {'box': [5, 10, 40, 90], 'kp': [], 'score': 0.9}
        for i in range(5):
            output = ai._apply_seats(i * 0.5, 0.5, {'people': 1}, [person], 100, 100)
        self.assertEqual(output['seats'][0]['state'], 'present')
        self.assertEqual(output['seats'][1]['state'], 'absent')

    def test_sleep_requires_sustained_posture(self):
        cfg = DetectionConfig(interval=0.5, sleep_seconds=1, still_seconds=0)
        seat = SeatState(cfg, 1)
        person = {'box': [10, 10, 40, 90], 'kp': []}
        with patch('detector.analyze_posture', return_value={'sleeping': True}):
            for i in range(6):
                seat.update(i * 0.5, 0.5, person, 100, 100)
        self.assertEqual(seat.state, 'sleeping')

    def test_live_apply_observes_each_post_before_alert_and_flags_gaps(self):
        cfg = DetectionConfig(interval=0.5, leave_seconds=0.5,
            absence_confirm_seconds=0.5, workstations=[[0, 0, 1, 1]])
        calls = []
        camera = type('Camera', (), {'id':'test', 'name':'test', 'broadcast_json':lambda self,p:None})()
        detector = type('Detector', (), {'ready':True, 'error':''})()
        ai = CameraAI(camera, cfg, detector, lambda *args: calls.append(('alert', args[-1])))
        ai.on_observation = lambda *args: calls.append(('observe', args))
        result = {'persons':[], 'people':0, 'width':100, 'height':100}
        for stamp in (1000, 1000.5, 1001, 1001.5):
            with patch('detector.time.time', return_value=stamp):
                ai._apply(b'fixture', dict(result), stamp)
        alert_index = next(i for i, item in enumerate(calls) if item[0] == 'alert')
        self.assertEqual(calls[alert_index-1][0], 'observe')
        self.assertEqual(calls[alert_index][1]['workstation_id'], 1)
        with patch('detector.time.time', return_value=1010):
            ai._apply(b'fixture', dict(result), 1010)
        observation = [args for kind, args in calls if kind == 'observe'][-1]
        self.assertTrue(observation[-1])
        self.assertEqual(observation[1][0]['id'], 1)

    def test_simultaneous_absences_are_not_lost(self):
        cfg = DetectionConfig(
            interval=0.5, leave_seconds=0.5, absence_confirm_seconds=0.5,
            workstations=[[0, 0, 0.45, 1], [0.55, 0, 1, 1]],
        )
        camera = type('Camera', (), {'id': 'test', 'name': 'test'})()
        detector = type('Detector', (), {'ready': True, 'error': ''})()
        ai = CameraAI(camera, cfg, detector, lambda *args: None)
        emitted = []
        for i in range(5):
            output = ai._apply_seats(i * 0.5, 0.5, {'people': 0}, [], 100, 100)
            if output['alert']:
                emitted.append(output['seat'])
        self.assertEqual(emitted, [1, 2])


class ConfiguredCameraTests(unittest.TestCase):
    def test_every_configured_fixed_post_monitors_initial_absence(self):
        from config import load_settings
        cameras, _ = load_settings()
        for cfg in cameras:
            if not cfg.detection.workstations:
                continue
            with self.subTest(camera=cfg.name):
                self.assertFalse(cfg.detection.workstations_require_presence)
                camera = type("Camera", (), {"id": cfg.id, "name": cfg.name})()
                detector = type("Detector", (), {"ready": True, "error": ""})()
                ai = CameraAI(camera, cfg.detection, detector, lambda *args: None)
                for tick in range(80):
                    out = ai._apply_seats(tick * 0.5, 0.5, {}, [], 100, 100)
                self.assertEqual(len(out["seats"]), len(cfg.detection.workstations))
                self.assertTrue(all(s["active"] and s["state"] == "absent" for s in out["seats"]))


if __name__ == "__main__":
    unittest.main()
