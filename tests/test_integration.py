import json
from pathlib import Path
import tempfile
import unittest
from dawn.demo import run_demo

class Integration(unittest.TestCase):
    def test_full_local_simulation(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'new-run'
            r=run_demo(p)
            self.assertEqual(r['counts'], {'verified':2,'blocked':2,'failed':0,'unverified':1})
            self.assertEqual(r['mode'],'demo')
            self.assertEqual(r['cost']['status'],'unknown')
            self.assertTrue((p/'morning.html').is_file())
            self.assertFalse(json.loads((p/'telegram-preview.json').read_text())['sent'])
            self.assertEqual((p/'fixture'/'notes.txt').read_text(),'fixture seed\n')
            self.assertFalse((p/'fixture'/'copy.txt').exists())
            with self.assertRaises(FileExistsError): run_demo(p)
