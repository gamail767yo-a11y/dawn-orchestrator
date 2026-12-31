"""Integrated, offline simulation against a newly created disposable Git fixture.

Never accepts commands from a model, uses only our fixed fixture actions, and
never executes any provider approval, external message, merge, or rollback.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid

from .core import Store
from .dashboard import render_dashboard
from .evidence import ActionRegistry, build_report, format_digest, telegram_preview
from .policy import evaluate
from .watchdog import Limits, Observation, Watchdog, state_fingerprint
from .workspace import FakeAdapter, create_worktree, inspect_worktree, rollback_preview


def clock():
    return datetime.now(timezone.utc).isoformat()


def _git(path, *args):
    exe = shutil.which('git', path=os.defpath)
    if not exe:
        raise RuntimeError('system Git required')
    return subprocess.run([exe, '-C', str(path), '-c', 'core.hooksPath='+os.devnull,
        '-c','user.name=Dawn Fixture','-c','user.email=fixture@example.invalid',*args],
        env={'PATH':os.defpath,'LC_ALL':'C','GIT_CONFIG_NOSYSTEM':'1',
             'GIT_CONFIG_GLOBAL':os.devnull,'GIT_ALLOW_PROTOCOL':'','GIT_TERMINAL_PROMPT':'0'},
        stdin=subprocess.DEVNULL,capture_output=True,check=True,timeout=20).stdout


def run_demo(out: Path) -> dict:
    started = clock()
    out = out.resolve()
    out.mkdir(mode=0o700, exist_ok=False)
    root = out / 'fixture'; root.mkdir()
    evidence = out / 'evidence'; evidence.mkdir(mode=0o700)
    _git(root,'init','--initial-branch=main')
    (root/'notes.txt').write_text('fixture seed\n')
    _git(root,'add','--','notes.txt'); _git(root,'commit','-m','Fixture seed')
    base = _git(root,'rev-parse','HEAD').decode().strip()
    run_id = 'demo-'+uuid.uuid4().hex[:12]
    tasks = [('billing','Payment integration needs review',()),
             ('copy','Improve welcome copy',()),
             ('loop','Repeated unchanged tool output',()),
             ('test','Add fixture test note',()),
             ('deploy','Deploy blocked dependency',('billing',))]
    handles, manifests, raw_events = {}, [], []
    title_by_id = {x[0]:x[1] for x in tasks}
    with Store(out/'queue.sqlite3') as store:
        for tid,title,deps in tasks:
            store.add_task(title,deps=deps,task_id=tid)
        while task := store.claim_next():
            tid=task.id
            handle=create_worktree(root,out/'worktrees',tid,base)
            handles[tid]=handle
            cwd=handle.path
            # Fixed examples, not commands interpreted from agent output.
            if tid=='billing':
                decision=evaluate(('npm','install'),cwd,cwd)
                assert decision.verdict=='deny'
                assert FakeAdapter.run('blocked')[-1].kind=='blocked'
                store.record_event(tid,'policy','denied')
                store.transition(tid,'blocked','awaiting_approval')
                continue
            if tid=='loop':
                wd=Watchdog(Limits(repeat_limit=2,min_stagnant_s=0))
                h=state_fingerprint(b'no changes',b'no check')
                assert FakeAdapter.run('repeat')[-1].kind=='progress'
                for i in range(2):
                    d=wd.observe(Observation(str(i),('pwd',),h,exit_code=0))
                assert d.action=='pause'
                store.record_event(tid,'loop','loop_detected')
                store.transition(tid,'blocked','loop_detected')
                continue
            # A trusted fixture writer does a known local edit; no agent writes.
            v=evaluate(('pwd',),cwd,cwd)
            assert v.verdict=='allow'
            store.record_event(tid,'policy','allowed')
            file=f'{tid}.txt'; payload=f'{tid}: demo acceptance fixture\n'
            (cwd/file).write_text(payload)
            _git(cwd,'add','--',file); _git(cwd,'commit','-m','Fixture task '+tid)
            observed=inspect_worktree(handle)
            assert not observed.untracked_paths and file in observed.tracked_paths
            # Acceptance verifies file in the exact committed object, not model claims.
            passed=_git(cwd,'show',observed.head+':'+file).decode()==payload
            ident=dict(run_id=run_id,task_id=tid,worktree_id=handle.branch,commit=observed.head)
            rec={**ident,'name':'fixture.content','outcome':'passed' if passed else 'failed','exit_code':0 if passed else 1}
            data=json.dumps(rec,sort_keys=True).encode()
            fname=tid+'-check.json';(evidence/fname).write_bytes(data)
            manifests.append({**ident,'changed_files':list(observed.tracked_paths),
                               'checks':[{'name':rec['name'],'outcome':rec['outcome'],'exit_code':rec['exit_code'],'path':fname,'sha256':hashlib.sha256(data).hexdigest()}]})
            store.record_event(tid,'check','tests_passed' if passed else 'test_failed')
            store.transition(tid,'succeeded' if passed else 'failed')
            assert rollback_preview(handle).requires_confirmation
        rows=[]
        for t in store.list_tasks():
            h=handles.get(t.id); observed=inspect_worktree(h) if h else None
            rows.append({'task_id':t.id,'worktree_id':h.branch if h else 'not-started','commit':observed.head if observed else None,
                         'state':'completed' if t.status=='succeeded' else t.status,'required_checks':['fixture.content']})
        raw_events=store.events()
    assert _git(root,'rev-parse','HEAD').decode().strip()==base
    assert _git(root,'status','--porcelain')==b''
    report=build_report(run_id,rows,manifests,started_at=started,ended_at=clock(),evidence_root=evidence)
    report['mode']='demo'; report['events']=raw_events
    for row in report['tasks']:
        row['title']=title_by_id[row['task_id']]
    (out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    (out/'morning.html').write_text(render_dashboard(report))
    (out/'digest.txt').write_text('SIMULATION — no live model calls or Telegram send\n'+format_digest(report)+'\n')
    (out/'telegram-preview.json').write_text(json.dumps({'sent':False,'simulated':True,'payload':telegram_preview(report,ActionRegistry(),'copy',owner_id='offline-demo')},ensure_ascii=False,indent=2))
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',required=True,type=Path,help='new directory; never overwrite existing files')
    a=p.parse_args(); report=run_demo(a.output)
    print(format_digest(report)); print('Local synthetic demo only; no Telegram message or Git integration operation executed.')

if __name__=='__main__': main()
