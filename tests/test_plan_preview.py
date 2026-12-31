import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from hashlib import sha256
from dawn.plan_preview import example, forecast, read_plan, render_html, validate_plan


class PlanPreviewTests(unittest.TestCase):
    def test_pending_does_not_stall_independent_branch(self):
        r = forecast(example())
        self.assertEqual(r['counts'], dict(projected=2, review_pending=1, waiting_dependency=1, budget_hold=1))
        self.assertEqual(r['projected_units'], 6)
        self.assertEqual(r['tasks'][2]['waiting_on'], ['approval'])
        self.assertEqual(r['tasks'][1]['projected_sequence'], 1)
        self.assertEqual(r['tasks'][3]['projected_sequence'], 2)
        self.assertEqual(r['provider_calls'], 0)
        self.assertEqual(r['actual_approvals'], 0)
        self.assertEqual(r['actual_tasks_executed'], 0)
        self.assertTrue(all(x['real_execution'] == 'not_run' for x in r['tasks']))

    def test_cleared_scenario_is_only_hypothetical(self):
        r = forecast(example(), 'hypothetical-review-cleared')
        self.assertEqual(r['counts'], dict(projected=3, review_pending=0, waiting_dependency=0, budget_hold=2))
        self.assertEqual(r['projected_units'], 7)
        self.assertEqual(r['actual_approvals'], 0)
        self.assertIn('Hypothetical forecast only', render_html(r))
        self.assertIn('No tasks executed', render_html(r))

    def test_reversed_dependencies_are_sorted(self):
        p = example(); p['tasks'].reverse()
        _, order = validate_plan(p)
        pos = {t['id']: i for i,t in enumerate(order)}
        for t in order:
            for d in t['depends_on']:
                self.assertLess(pos[d], pos[t['id']])

    def test_reject_cycle_missing_and_duplicates(self):
        for change in (['integration'], ['missing'], ['approval'], ['docs','docs']):
            with self.subTest(change=change):
                p = example(); p['tasks'][0]['depends_on'] = change
                with self.assertRaises(ValueError): validate_plan(p)
        p = example(); p['tasks'].append(copy.deepcopy(p['tasks'][0]))
        with self.assertRaises(ValueError): validate_plan(p)

    def test_budget_and_bool_types(self):
        for bad in (0,-1,True,1.1,'5',1_000_000_001):
            p = example(); p['budget_units'] = bad
            with self.assertRaises(ValueError): validate_plan(p)
        p = example(); p['tasks'][0]['review_required'] = 1
        with self.assertRaises(ValueError): validate_plan(p)

    def test_no_extra_command_or_credentials_fields(self):
        p = example(); p['tasks'][0]['command'] = 'do not execute'
        with self.assertRaises(ValueError): validate_plan(p)
        p = example(); p['token'] = 'not a supported field'
        with self.assertRaises(ValueError): validate_plan(p)

    def test_html_escapes_selected_title(self):
        p = example(); p['tasks'][0]['title'] = '<script>alert(1)</script>'
        h = render_html(forecast(p))
        self.assertNotIn('<script>', h)
        self.assertIn('&lt;script&gt;', h)
        self.assertNotIn('http://',h); self.assertNotIn('https://',h)

    def test_duplicate_fields_and_symlink_fail(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'plan.json';path.write_text('{"budget_units":7,"budget_units":8,"tasks":[]}')
            with self.assertRaises(ValueError): read_plan(path)
            link = Path(d)/'link.json'; link.symlink_to(path)
            with self.assertRaises((OSError,ValueError)): read_plan(link)

    def test_file_bound_and_cli_exit_no_content_leak(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'plan.json';path.write_bytes(b'a'*(256*1024+1))
            with self.assertRaises(ValueError): read_plan(path)
            path.write_text('{"secret":"PRIVATE-NOT-ECHOED"}')
            p=subprocess.run([sys.executable,'-m','dawn.plan_preview','inspect',str(path)],capture_output=True,text=True)
            self.assertEqual(p.returncode,2)
            self.assertNotIn('PRIVATE-NOT-ECHOED',p.stdout+p.stderr)

    def test_cli_exact_bytes_and_no_changes(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'plan.json'; original=json.dumps(example()).encode();path.write_bytes(original)
            p=subprocess.run([sys.executable,'-m','dawn.plan_preview','inspect',str(path)],capture_output=True,text=True,check=True)
            r=json.loads(p.stdout)
            self.assertEqual(r['input_sha256'],sha256(original).hexdigest())
            self.assertEqual(path.read_bytes(),original)
            self.assertEqual(list(Path(d).iterdir()),[path])
            h=subprocess.run([sys.executable,'-m','dawn.plan_preview','inspect',str(path),'--format','html'],capture_output=True,text=True,check=True).stdout
            self.assertIn('No tasks executed',h)

    def test_fifo_rejected_before_open(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            fifo=Path(d)/'not-json'; os.mkfifo(fifo)
            with patch('dawn.plan_preview.os.open') as opener:
                with self.assertRaises(ValueError): read_plan(fifo)
                opener.assert_not_called()

    def test_changed_selected_file_rejects(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'plan.json';path.write_text(json.dumps(example()))
            actual=os.lstat(path)
            class Altered:
                def __getattr__(self,k):
                    if k=='st_mtime_ns': return actual.st_mtime_ns+1
                    return getattr(actual,k)
            with patch('dawn.plan_preview.os.lstat',side_effect=[actual,Altered()]):
                with self.assertRaises(ValueError): read_plan(path)

    def test_budget_dependency_propagates(self):
        p=example();p['budget_units']=1
        result=forecast(p)
        self.assertEqual(result['counts']['projected'],0)
        self.assertEqual(result['counts']['waiting_dependency'],2)
        self.assertEqual(result['counts']['budget_hold'],2)

    def test_100_tasks_stable(self):
        p={'budget_units':100,'tasks':[dict(id=f't{i}',title=f'Task {i}',depends_on=[f't{i-1}'] if i else [],estimated_units=1,review_required=False) for i in reversed(range(100))]}
        r=forecast(p);self.assertEqual(r['counts']['projected'],100)
        self.assertEqual(r['tasks'][99]['projected_sequence'],100)

if __name__ == '__main__': unittest.main()
