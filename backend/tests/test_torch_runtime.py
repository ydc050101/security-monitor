import importlib.util
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch


@unittest.skipUnless(hasattr(os, 'sched_getaffinity'), 'Linux affinity')
class TorchRuntimeTests(unittest.TestCase):
    def module(self):
        spec = importlib.util.spec_from_file_location('isolated_torch_runtime', Path(__file__).resolve().parents[1] / 'torch_runtime.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_only_initial_import_is_pinned_and_child_masks_are_restored(self):
        runtime = self.module()
        original = os.sched_getaffinity(0)
        release = threading.Event()
        child_ready = threading.Event()
        child_ids = []
        marker = object()

        def child():
            child_ids.append(threading.get_native_id())
            child_ready.set()
            release.wait(5)

        worker = threading.Thread(target=child)

        def importing(name):
            self.assertEqual(os.sched_getaffinity(0), {min(original)})
            worker.start()
            self.assertTrue(child_ready.wait(3))
            return marker

        try:
            with patch.object(runtime.importlib, 'import_module', side_effect=importing) as loader:
                self.assertIs(runtime.load_torch(), marker)
                self.assertEqual(os.sched_getaffinity(0), original)
                self.assertEqual(os.sched_getaffinity(child_ids[0]), original)
                self.assertIs(runtime.load_torch(), marker)
                loader.assert_called_once_with('torch')
        finally:
            release.set()
            if worker.ident is not None:
                worker.join(5)

    def test_failed_import_restores_affinity_and_can_retry(self):
        runtime = self.module()
        original = os.sched_getaffinity(0)
        with patch.object(runtime.importlib, 'import_module', side_effect=ImportError('missing')):
            with self.assertRaises(ImportError):
                runtime.load_torch()
        self.assertEqual(os.sched_getaffinity(0), original)
        with patch.object(runtime.importlib, 'import_module', return_value='recovered'):
            self.assertEqual(runtime.load_torch(), 'recovered')


if __name__ == '__main__':
    unittest.main()
