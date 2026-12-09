from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3

from .common import sha256


def inspect_graph(path,pair=None):
    db = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as con:
        con.execute('PRAGMA query_only=ON')
        con.execute('BEGIN')
        node_columns = {r[1] for r in con.execute('PRAGMA table_info(Node)')}
        link_columns = {r[1] for r in con.execute('PRAGMA table_info(Link)')}
        if not {'id','map_id'}<=node_columns or not {'from_id','to_id','type'}<=link_columns:
            raise ValueError('The RTAB-Map database must have Node(id,map_id) and Link(from_id,to_id,type)')
        sessions = dict(con.execute('SELECT map_id,COUNT(*) FROM Node GROUP BY map_id'))
        nodes = {r[0] for r in con.execute('SELECT id FROM Node')}
        positives = {n:n for n in nodes if n>0}
        def find(k):
            while positives[k]!=k:
                positives[k]=positives[positives[k]]
                k=positives[k]
            return k
        types,pair_links = Counter(),[]
        missing = 0
        for a,b,code in con.execute('SELECT from_id,to_id,type FROM Link'):
            types[str(code)] += 1
            # Non-positive IDs may encode landmarks. Ignore those and self-constraints in connectivity.
            if (a>0 and a not in nodes) or (b>0 and b not in nodes):
                missing += 1
            if a in positives and b in positives and a!=b:
                positives[find(a)] = find(b)
            if pair and ((a,b)==tuple(pair) or (b,a)==tuple(pair)):
                pair_links.append({'from':a,'to':b,'type':code})
        components = Counter(find(n) for n in positives)
        report = {'nodes':len(nodes),'sessions':{str(k):v for k,v in sessions.items()},
                  'link_type_counts':dict(types), 'links_to_missing_nodes':missing,
                  'positive_node_components':len(components),
                  'largest_component_sizes':sorted(components.values(),reverse=True)[:12]}
        if 'version' in {r[1] for r in con.execute('PRAGMA table_info(Admin)')}:
            version=con.execute('SELECT version FROM Admin LIMIT 1').fetchone()
            report['database_version']=version[0] if version else None
        if pair:
            report['pair']={'ids':list(pair),'present':[node in nodes for node in pair],'links':pair_links}
    wal=Path(str(db)+'-wal')
    report['database_sha256']=sha256(db)
    if wal.exists() and wal.stat().st_size:
        report['wal_sha256']=sha256(wal)
    return report
