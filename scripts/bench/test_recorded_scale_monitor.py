"""Deterministic synthetic measurement protocol controls; no product I/O."""
import unittest
from recorded_scale_fixture import MIB, observe_window, _measured_values, scheduled_window, _positive_identity_transition


def attempt(*,changed=False,foot=30*MIB,complete=True):
    read={"state":"ok","birth":"invented-birth","rss":40*MIB,"footprint":foot}
    return {"boot":"invented-boot","pids_before":[1],"pids_after":[1,2] if changed else [1],
            "transition":changed,"processes":[{"pid":1,"birth":read["birth"],"state":"ok",
                "rss":read["rss"],"physical":foot,"native_reads":[read,read,read]}],
            "rss_complete":complete,"physical_complete":complete,"rss_total":read["rss"] if complete else None,
            "physical_total":foot if complete else None,"reason":"transition" if changed else None}


class WindowTest(unittest.TestCase):
    def observe(self, specs):
        clock=[0.0]
        def sample(_):
            duration, result=specs.pop(0)
            clock[0]+=duration
            return result
        return observe_window(1,.25,True,origin=0,sample_fn=sample,clock=lambda:clock[0])

    def test_transition_recovers_with_all_raw_attempts(self):
        result=self.observe([(.07,attempt(changed=True,complete=False)),(.07,attempt())])
        self.assertEqual(result['selected_attempt'],1)
        self.assertEqual(len(result['attempts']),2)
        self.assertIsNone(result['attempts'][0]['physical_total'])
        self.assertEqual(result['attempts'][0]['pids_after'],[1,2])
        self.assertEqual(result['attempts'][1]['end_elapsed'],.14)

    def test_unstable_and_late_windows_stay_unknown(self):
        result=self.observe([(.10,attempt(changed=True,complete=False)),(.17,attempt())])
        self.assertIsNone(result['selected_attempt'])
        self.assertEqual(len(result['attempts']),2)
        result=self.observe([(.05,attempt(changed=True,complete=False)) for _ in range(3)])
        self.assertIsNone(result['selected_attempt'])
        self.assertEqual(len(result['attempts']),3)

    def test_complete_first_never_replaced_and_nontransition_never_retried(self):
        for sample,selected in ((attempt(),0),(attempt(complete=False),None)):
            result=self.observe([(.05,sample)])
            self.assertEqual(result['selected_attempt'],selected)
            self.assertEqual(len(result['attempts']),1)

    def test_positive_partial_hard_redline_terminates_attempts(self):
        result=self.observe([(.05,attempt(changed=True,foot=2050*MIB,complete=False))])
        self.assertIsNone(result['selected_attempt'])
        values,partial=_measured_values(result['attempts'][0])
        self.assertEqual(partial['physical'],2050*MIB)
        self.assertEqual(max(v[1] for v in values),2050*MIB)

    def test_overdue_window_preserved_after_exit_observed(self):
        # Supervisor was late after a complete previous sample, worker exit
        # only independently observed at .6; both .25/.5 due windows fail.
        for nominal in (.25,.5):
            result=scheduled_window(1,nominal,0,True,exit_observed=.6)
            self.assertIsNone(result['selected_attempt'])
            self.assertEqual(result['reason'],'worker_exit_observed_after_nominal')
        self.assertIsNone(scheduled_window(1,.75,0,True,exit_observed=.6))

    def test_unreadable_only_is_not_positive_transition(self):
        okay={"state":"ok","birth":"a"};unreadable={"state":"unreadable","birth":None}
        self.assertFalse(_positive_identity_transition([okay,unreadable,okay]))
        self.assertTrue(_positive_identity_transition([okay,{"state":"gone"},unreadable]))
        self.assertTrue(_positive_identity_transition([okay,{"state":"ok","birth":"b"},okay]))
        result=self.observe([(.05,attempt(complete=False))])
        self.assertIsNone(result['selected_attempt']);self.assertEqual(len(result['attempts']),1)

if __name__=='__main__':unittest.main()
