"""Deterministic synthetic measurement protocol controls; no product I/O."""
import unittest
from unittest.mock import patch
from recorded_scale_fixture import MIB, observe_window, _measured_values, scheduled_window, _positive_identity_transition, classify_interval, boundary_values, sample_boundary, SAMPLE_WINDOW_SECONDS, sample_registered_boundary, verify_registered_exit, registered_identity, conservative_observed_sum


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
        return observe_window(1,SAMPLE_WINDOW_SECONDS,True,origin=0,sample_fn=sample,clock=lambda:clock[0])

    def test_transition_recovers_with_all_raw_attempts(self):
        result=self.observe([(.07,attempt(changed=True,complete=False)),(.07,attempt())])
        self.assertEqual(result['selected_attempt'],1)
        self.assertEqual(len(result['attempts']),2)
        self.assertIsNone(result['attempts'][0]['physical_total'])
        self.assertEqual(result['attempts'][0]['pids_after'],[1,2])
        self.assertEqual(result['attempts'][1]['end_elapsed'],.14)

    def test_unstable_and_late_windows_stay_unknown(self):
        result=self.observe([(.4,attempt(changed=True,complete=False)),(.7,attempt())])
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
        for nominal in (0,1):
            result=scheduled_window(1,nominal,0,True,exit_observed=2.4)
            self.assertIsNone(result['selected_attempt'])
            self.assertEqual(result['reason'],'worker_exit_observed_after_nominal')
        self.assertIsNone(scheduled_window(1,3,0,True,exit_observed=2.4))

    def test_partial_only_for_positive_exit_before_full_deadline(self):
        self.assertEqual(classify_interval(0,1,.4,False),'terminal_partial')
        self.assertEqual(classify_interval(0,1,1,False),'full')
        self.assertEqual(classify_interval(1,2,2.4,False),'full')
        self.assertEqual(classify_interval(2,3,2.4,False),'terminal_partial')
        self.assertEqual(classify_interval(2,3,2.4,True),'full')
        self.assertEqual(classify_interval(0,1,None,False),'full')

    def test_boundary_positive_and_unknown_are_separate(self):
        raw={"state":"ok","birth":"a","rss":40*MIB,"footprint":2050*MIB}
        gone={"state":"gone","birth":None,"rss":None,"footprint":None}
        self.assertEqual(boundary_values({"attributed":True,"reads":[raw,gone]}),[(40*MIB,2050*MIB)])
        self.assertEqual(boundary_values({"attributed":False,"reads":[raw]}),[])

    def test_boundary_exit_after_stable_read_retains_redline(self):
        from penpal.foundation.mcp_census import NativeSample
        positive=NativeSample("ok","123",2050*MIB,40*MIB)
        with patch("recorded_scale_fixture.os.getpgrp",return_value=1), patch(
            "recorded_scale_fixture.os.getpgid",side_effect=[1,ProcessLookupError()]), patch(
            "penpal.foundation.mcp_census.boot_token",return_value="boot"), patch(
            "penpal.foundation.mcp_census.native_sample",return_value=positive):
            result=sample_boundary(17)
        self.assertTrue(result["exit_observed_after_read"])
        self.assertTrue(result["attributed"])
        self.assertEqual(boundary_values(result),[(40*MIB,2050*MIB)]*3)
        self.assertEqual(result["lifetime_status"],"unknown")

    def test_boundary_mixed_birth_is_unknown(self):
        from penpal.foundation.mcp_census import NativeSample
        with patch("recorded_scale_fixture.os.getpgrp",return_value=1), patch(
            "recorded_scale_fixture.os.getpgid",return_value=1), patch(
            "penpal.foundation.mcp_census.boot_token",return_value="boot"), patch(
            "penpal.foundation.mcp_census.native_sample",side_effect=[
                NativeSample("ok","123",20*MIB,40*MIB),NativeSample("ok","456",20*MIB,40*MIB),
                NativeSample("ok","456",20*MIB,40*MIB)]):
            result=sample_boundary(17)
        self.assertFalse(result["attributed"])
        self.assertEqual(result["point_status"],"unknown")
        self.assertEqual(len(result["reads"]),3)
        self.assertEqual(boundary_values(result),[])

    def test_registered_detached_boundary_exact_birth_and_reap(self):
        from penpal.foundation.mcp_census import NativeSample
        identity=registered_identity("boot",17,"123")
        positive=NativeSample("ok","123",50*MIB,40*MIB)
        with patch("recorded_scale_fixture.os.getpgrp",return_value=1), patch(
            "recorded_scale_fixture.os.getpgid",return_value=2), patch(
            "penpal.foundation.mcp_census.boot_token",return_value="boot"), patch(
            "penpal.foundation.mcp_census.native_sample",return_value=positive):
            result=sample_registered_boundary({"pid":17,"identity":identity})
            self.assertEqual(result["point_status"],"measured")
            self.assertFalse(result["inside_worker_group"])
            self.assertEqual(boundary_values(result),[(40*MIB,50*MIB)]*3)
            def absent(*_):raise ProcessLookupError()
            gone=verify_registered_exit(result,probe=lambda _:NativeSample("gone"),signal_probe=absent,sleep=lambda _:None)
            self.assertEqual(gone["status"],"gone_or_replaced")
            zombie=verify_registered_exit(result,probe=lambda _:NativeSample("gone"),signal_probe=lambda *_:None,sleep=lambda _:None)
            self.assertEqual(zombie["status"],"unknown")
            unreadable=verify_registered_exit(result,probe=lambda _:NativeSample("unreadable"),sleep=lambda _:None)
            self.assertEqual(unreadable["status"],"unknown")
            reused=verify_registered_exit(result,probe=lambda _:NativeSample("ok","456"),sleep=lambda _:None)
            self.assertEqual(reused["status"],"gone_or_replaced")
            live=verify_registered_exit(result,probe=lambda _:positive,sleep=lambda _:None)
            self.assertEqual(live["status"],"unknown")
        with patch("penpal.foundation.mcp_census.boot_token",return_value="boot"), patch(
            "penpal.foundation.mcp_census.native_sample",return_value=NativeSample("ok","456",2050*MIB,40*MIB)):
            unknown=sample_registered_boundary({"pid":17,"identity":identity})
        self.assertEqual(unknown["point_status"],"unknown")
        self.assertEqual(boundary_values(unknown),[])

    def test_conservative_sum_preserves_partial_max_and_unknown(self):
        self.assertEqual(conservative_observed_sum(1000*MIB,1200*MIB,400*MIB),1600*MIB)
        self.assertIsNone(conservative_observed_sum(None,None,400*MIB))
        self.assertIsNone(conservative_observed_sum(1000*MIB,1200*MIB,None))

    def test_unreadable_only_is_not_positive_transition(self):
        okay={"state":"ok","birth":"a"};unreadable={"state":"unreadable","birth":None}
        self.assertFalse(_positive_identity_transition([okay,unreadable,okay]))
        self.assertTrue(_positive_identity_transition([okay,{"state":"gone"},unreadable]))
        self.assertTrue(_positive_identity_transition([okay,{"state":"ok","birth":"b"},okay]))
        result=self.observe([(.05,attempt(complete=False))])
        self.assertIsNone(result['selected_attempt']);self.assertEqual(len(result['attempts']),1)

if __name__=='__main__':unittest.main()
