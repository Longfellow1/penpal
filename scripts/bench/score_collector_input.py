"""Independently recompute actual C/D paired boundary and checkpoint outcomes."""
import json
from pathlib import Path
import sys


def norm(x):
    if isinstance(x, dict):
        return {k: norm(v) for k, v in x.items() if k not in ('inode', 'mtime')}
    if isinstance(x, list):
        return [norm(v) for v in x]
    return x


def verify(folder):
    folder = Path(folder)
    cases = {p.stem: json.loads(p.read_text()) for p in folder.glob('*.json')}
    ordinary = 0
    for case in ('clean', 'dedup', 'fault', 'cursor_fault', 'conflict', 'disabled', 'cap', 'stale'):
        c, d = (cases[case][m] for m in 'CD')
        assert len(c['phases']) == len(d['phases'])
        for x,y in zip(c['phases'],d['phases']):
            assert x['name'] == y['name'] and x['extra'] == y['extra']
            assert norm(x['snapshot']) == norm(y['snapshot']), case
            ordinary += len(x['snapshot'])
        if case == 'stale':
            assert d['sessions'][0]['outcome'] == 'held_input_changed'
            s=d['phases'][0]['snapshot']
            assert s['source_cursors'][0][2]['files']['project/session.jsonl']['line']==3
            assert s['source_cursors'][1][2] is None and s['window'] is None
    for case, n in [('growth',5),('replace',3),('glob',5),('tail',3)]:
        c,d=(cases[case][m] for m in 'CD')
        x,y=(z['phases'][0]['snapshot'] for z in (c,d))
        assert len(x['raw']) == n and x['window'] is not None
        assert y['raw'] == y['evidence'] == y['source_cursors'] == []
        assert all(not v for v in y['fts'].values()) and y['window'] is None
        assert d['sessions'][0]['refusal']
        assert x['schema_hash']==y['schema_hash']
    for case, n in [('late',4),('midread',5)]:
        c,d=(cases[case][m] for m in 'CD')
        x,y=(z['phases'][0]['snapshot'] for z in (c,d))
        assert len(x['raw'])==n and x['window'] is not None
        assert len(y['raw'])==4 and y['window'] is None
        assert all(r[2] is None for r in y['source_cursors'])
        assert d['sessions'][0]['outcome']=='held_input_changed'
        assert d['sessions'][1]['outcome']=='published_cursor_group'
        assert len(d['phases'][1]['snapshot']['raw'])==5
        a,b=(z['phases'][1]['snapshot'] for z in (c,d))
        if case=='midread':
            assert {k for k in a if norm(a[k])!=norm(b[k])}=={'source_cursors'}
            ca=a['source_cursors'][0][2]['files']['project/session.jsonl']
            cb=b['source_cursors'][0][2]['files']['project/session.jsonl']
            assert ca['offset']==cb['offset']==615 and ca['size']==416 and cb['size']==615
        else:
            assert norm(a)==norm(b),case
    print(f"C/D unchanged logical fields {ordinary}/{ordinary}; four pre-read refusal pairs; two late holds/recovery pairs")
    assert ordinary == 84


if __name__=='__main__':
    verify(sys.argv[1])
