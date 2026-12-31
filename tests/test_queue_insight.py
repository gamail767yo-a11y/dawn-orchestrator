from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dawn.core import Task
from dawn.decisions import DecisionStore, Question
from dawn.queue_insight import inspect_queue, _MAX_TASKS, _MAX_QUESTIONS


class QueueInsightTests(unittest.TestCase):
    def test_diamond_blockers_rank_by_unique_tasks_without_mutating_queue(self):
        with TemporaryDirectory() as d, DecisionStore(Path(d)/"q.db") as store:
            for tid,deps in (("a",()),("b",("a",)),("c",("a",)),("d",("b","c")),
                             ("e",()),("f",("e",)),("g",())):
                store.add_task(tid,task_id=tid,deps=deps)
            store.claim("r-a","claim-a")
            store.park("a","r-a","qa1","requirements","card-a1","park-a1")
            store.park("a","r-a","qa2","ambiguous_scope","card-a2","park-a2")
            self.assertEqual(store.claim("r-e","claim-e").task.id,"e")
            store.park("e","r-e","qe","provider_approval","card-e","park-e")
            tasks, questions = store.list_tasks(), store.blocked_questions()
            events = store.decision_events()
            view = inspect_queue(tasks,questions,review_preview_limit=2,review_capacity=3)
            self.assertEqual(view.ready_task_ids,("g",))
            self.assertEqual(view.queue_state,"ready")
            self.assertEqual(view.open_questions,3)
            self.assertEqual(view.hidden_questions,1)
            self.assertTrue(view.review_capacity_reached)
            self.assertEqual([q.question_id for q in view.review_preview],["qa1","qa2"])
            self.assertEqual([q.pending_tasks_also_waiting for q in view.review_preview],[3,3])
            drow=next(t for t in view.tasks if t.task_id=="d")
            self.assertEqual(drow.explanation,"dependency_blocked")
            self.assertEqual([(r.task_id,r.state) for r in drow.frontier],[("a","blocked")])
            self.assertEqual(store.list_tasks(),tasks)
            self.assertEqual(store.decision_events(),events)

    def test_42_waiting_tasks_remain_visible_and_independent_ready_continues(self):
        with TemporaryDirectory() as d, DecisionStore(Path(d)/"q.db") as store:
            store.add_task("S",task_id="stop")
            last="stop"
            for n in range(42):
                tid=f"t{n}"
                store.add_task(tid,task_id=tid,deps=[last])
                last=tid
            store.add_task("Independent",task_id="independent")
            store.claim("run","claim")
            store.park("stop","run","q","provider_approval","native-review","park")
            view=inspect_queue(store.list_tasks(),store.blocked_questions())
            self.assertEqual(view.pending_dependency_count,42)
            self.assertEqual(view.pending_waiting_on_blocked_count,42)
            self.assertEqual(len(view.tasks),44)
            self.assertEqual(view.review_preview[0].pending_tasks_also_waiting,42)
            self.assertEqual(view.ready_task_ids,("independent",))

    def test_closed_question_does_not_release_parked_worker(self):
        with TemporaryDirectory() as d, DecisionStore(Path(d)/"q.db") as store:
            store.add_task("A",task_id="a")
            store.add_task("B",task_id="b",deps=["a"])
            store.claim("r","claim")
            store.park("a","r","q","provider_approval","card","park")
            store.resolve("q","skip","skip","discard")
            v=inspect_queue(store.list_tasks(),store.blocked_questions(include_resolved=True))
            self.assertEqual(v.open_questions,0)
            self.assertEqual(v.blocked_without_open_question_count,1)
            self.assertEqual(v.tasks[0].explanation,"blocked_requires_reconciliation")
            self.assertEqual(v.tasks[1].explanation,"dependency_blocked")
            self.assertEqual(v.ready_task_ids,())
            self.assertEqual(v.queue_state,"attention")

    def test_mixed_failed_running_and_ready_frontiers(self):
        rows=[Task("f","F","failed",(),None),Task("r","R","running",(),None),
              Task("x","X","pending",(),None),
              Task("wait","W","pending",("f","r","x"),None)]
        v=inspect_queue(rows,[])
        self.assertEqual(v.ready_task_ids,("x",))
        self.assertEqual(v.tasks[-1].explanation,"dependency_failed")
        self.assertEqual([(r.task_id,r.state) for r in v.tasks[-1].frontier],
                         [("f","failed"),("r","running"),("x","ready")])

    def test_invalid_snapshot_is_rejected_not_interpreted_as_ready(self):
        cases=[
            [Task("a","A","pending",("missing",),None)],
            [Task("a","A","pending",("b",),None),Task("b","B","pending",("a",),None)],
            [Task("a","A","running",("b",),None),Task("b","B","pending",(),None)],
            [Task("a","A","pending",(),None),Task("a","A","pending",(),None)]
        ]
        for rows in cases:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                inspect_queue(rows,[])
        with self.assertRaises(ValueError):
            inspect_queue([Task("a","A","pending",(),None)],
                    [Question("q","a","r","requirements","card","open",None,None)])

    def test_materialization_reads_only_limit_plus_one(self):
        count = [0]
        def unlimited(limit, item):
            while True:
                count[0] += 1
                if count[0] > limit + 1:
                    self.fail("diagnostics consumed an unbounded iterable")
                yield item
        with self.assertRaisesRegex(ValueError,"snapshot exceeds"):
            inspect_queue(unlimited(_MAX_TASKS, Task("x","X","pending",(),None)), [])
        self.assertEqual(count[0], _MAX_TASKS+1)
        count[0]=0
        with self.assertRaisesRegex(ValueError,"snapshot exceeds"):
            inspect_queue([],unlimited(_MAX_QUESTIONS,
                        Question("q","a","r","requirements","card","open",None,None)))
        self.assertEqual(count[0], _MAX_QUESTIONS+1)

    def test_dense_graph_edge_budget_rejects_before_expanding_frontier(self):
        rows=[Task(f"t{i}","T","pending",tuple(f"t{j}" for j in range(i)),None)
              for i in range(200)]
        with self.assertRaisesRegex(ValueError,"edge budget"):
            inspect_queue(rows,[])

    def test_frontier_entry_and_overlapping_merge_work_budgets(self):
        roots=[Task(f"r{i}","R","blocked",(),None) for i in range(100)]
        root_ids=tuple(t.id for t in roots)
        middle=Task("middle","M","pending",root_ids,None)
        leaves=[Task(f"leaf{i}","L","pending",("middle",),None) for i in range(120)]
        with self.assertRaisesRegex(ValueError,"entry budget"):
            inspect_queue([*roots,middle,*leaves],[])
        roots=[Task(f"r{i}","R","blocked",(),None) for i in range(120)]
        root_ids=tuple(t.id for t in roots)
        middles=[Task(f"m{i}","M","pending",root_ids,None) for i in range(20)]
        mid_ids=tuple(t.id for t in middles)
        leaves=[Task(f"leaf{i}","L","pending",mid_ids,None) for i in range(25)]
        with self.assertRaisesRegex(ValueError,"work budget"):
            inspect_queue([*roots,*middles,*leaves],[])

    def test_legacy_blocked_task_preserves_its_upstream_blocker(self):
        rows=[Task("a","A","blocked",(),None),
              Task("b","B","blocked",("a",),None),
              Task("c","C","pending",("b",),None)]
        questions=[Question("qa","a","ra","requirements","card-a","open",None,None),
                   Question("qb","b","rb","requirements","card-b","open",None,None)]
        view=inspect_queue(rows,questions)
        self.assertEqual([(r.task_id,r.state) for r in view.tasks[2].frontier],
                         [("a","blocked"),("b","blocked")])
        self.assertEqual([(r.task_id,r.state) for r in view.tasks[1].frontier],
                         [("a","blocked"),("b","blocked")])
        self.assertEqual([r.pending_tasks_also_waiting for r in view.review_preview],[1,1])
        self.assertEqual(view.pending_waiting_on_blocked_count,1)

    def test_canonical_metadata_identifiers_only(self):
        for bad in ("", "raw password text", "a/"+"b", "x"*97, "🙂"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                inspect_queue([Task(bad,"unsafe title","pending",(),None)],[])
            with self.subTest(question=bad), self.assertRaises(ValueError):
                inspect_queue([Task("a","A","blocked",(),None)],
                    [Question(bad,"a","r","requirements","card","open",None,None)])
        with self.assertRaises(ValueError):
            inspect_queue([Task("a","A","blocked",(),None)],
                [Question("q","a","raw run text","requirements","card","open",None,None)])

    def test_question_state_and_choice_must_match_scheduler_semantics(self):
        task=Task("a","A","blocked",(),None)
        invalid=[
            ("requirements","open","answered","answer"),
            ("requirements","open",None,"answer"),
            ("requirements","resolved",None,None),
            ("requirements","resolved","answered",None),
            ("requirements","resolved","defer","answer"),
            ("provider_approval","resolved","answered","answer"),
            ("recovery","resolved","skip","answer"),
        ]
        for kind,state,choice,answer in invalid:
            with self.subTest(kind=kind,state=state,choice=choice,answer=answer), self.assertRaises(ValueError):
                inspect_queue([task],[Question("q","a","run",kind,"card",state,choice,answer)])
        for kind,choice in (("requirements","answered"),("provider_approval","skip"),("recovery","reconciled")):
            view=inspect_queue([task],[Question("q","a","run",kind,"card","resolved",choice,"answer")])
            self.assertEqual(view.open_questions,0)
            self.assertEqual(view.tasks[0].explanation,"blocked_requires_reconciliation")

    def test_empty_and_all_terminal_queue(self):
        self.assertEqual(inspect_queue([],[]).queue_state,"empty")
        v=inspect_queue([Task("a","A","succeeded",(),None)],[])
        self.assertEqual(v.queue_state,"settled")
        self.assertEqual(v.tasks[0].explanation,"historical_success")


if __name__=="__main__":
    unittest.main()
