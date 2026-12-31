"""Deterministic pre-dispatch controls; not an elapsed soak."""
import unittest
from recorded_soak_report import validate_bursts, validate_cycle
from recorded_soak_fixture import planned, schedule, stamp, trend, MIB, MINUTES, DURATION, REHEARSAL_MINUTES


class Contract(unittest.TestCase):
    def test_full_denominators(self):
        self.assertEqual(DURATION,14400)
        self.assertEqual(planned(range(MINUTES)),dict(unrelated=3280,pairs=41,common=2488,preview=622,active=205))
        before=planned(range(180))
        self.assertEqual(128000+before["unrelated"]+2*before["pairs"],130952)
        self.assertEqual(128000+3280+82-1,131361)
        self.assertNotEqual(planned(REHEARSAL_MINUTES),planned(range(MINUTES)))

    def test_fixed_delays_and_unique_source_timestamps(self):
        stamps=[]
        for m in range(MINUTES):
            n,pair,rounds,active=schedule(m)
            if pair: stamps.extend([stamp(128000,m),stamp(128000,m,1)])
            stamps.extend(stamp(128000,m,i+2) for i in range(n))
            if not active:
                self.assertEqual(n,0)
                self.assertFalse(pair)
            self.assertEqual(rounds,3 if active else int(m%5==0))
        self.assertEqual(len(stamps),3362)
        self.assertEqual(len(set(stamps)),3362)
        self.assertEqual(stamps,sorted(stamps))

    def test_burst_oracle_red_green(self):
        def point(n): return dict(nominal=n,deadline=n+5,start=n+.1,ended=n+.2)
        ranges=[(100.5,112),(119,127)]
        points=[point(n) for n in (105,110,120,125)]
        self.assertEqual(validate_bursts(100,30,ranges,points),4)
        for bad in (points[:-1], [points[0],points[0],*points[2:]], points+[point(115)],
                    [{**points[0],"ended":111},*points[1:]]):
            with self.assertRaises(AssertionError):
                validate_bursts(100,30,ranges,bad)

    def test_call_order_red_green(self):
        calls=[dict(tool=t) for t in ("search_context","get_evidence","get_evidence","get_timeline","get_event_evidence_preview")]
        validate_cycle(calls,"C",1);validate_cycle(calls[:-1],"B",1)
        for bad in (calls[:-1], [calls[0],calls[3],calls[2],calls[1],calls[4]], calls+[calls[0]]):
            with self.assertRaises(AssertionError):
                validate_cycle(bad,"C",1)

    def test_growth_and_generation_fences(self):
        def group(m,g,value):
            return dict(minute=m,generation=g,matched=True,complete=True,physical=value,rss=value)
        rows=[group(i,0,100*MIB) for i in range(10,60)]
        rows += [group(i,2,200*MIB) for i in range(155,180)]
        a,b=trend(rows,True)
        self.assertTrue(a["ok"] and b["ok"])
        self.assertEqual(a["slope_bytes_per_minute"],0)
        self.assertIsNone(b["slope_bytes_per_minute"])
        rows[0]["generation"]=1
        self.assertFalse(trend(rows,True)[0]["ok"])
        grow=[group(i,0,(100+3*(i-10))*MIB) for i in range(10,60)] + rows[50:]
        self.assertFalse(trend(grow,True)[0]["ok"])


if __name__ == "__main__":
    unittest.main()
