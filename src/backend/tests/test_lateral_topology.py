from app.adapters.graph_paths import Vertex, Edge, PathIndex
from app.services.lateral_topology import explore


def graph(*edges):
    nodes = [Vertex(i, 'same' if i in (3,4) else str(i), 'class',
                    {'level': 0 if i<3 else 1}, 1, i) for i in range(1,8)]
    return PathIndex(nodes,[Edge(a,'link',b,1,status=s[0] if s else 'auto') for a,b,*s in edges],{1:'source'})


def test_exact_bridge_and_direction():
    g = graph((1,3),(2,4),(3,5),(4,5),(5,6),(6,3))
    data = explore(g,1,2)['topology']
    assert data['routes'][0]['nodes']==(1,3,5,4,2)
    assert (4,5) in {(e['src'], e['dst']) for e in data['edges']}
    assert not explore(g,1,2,hops=3)['pairs']


def test_no_label_or_pending_merge():
    assert not explore(graph((1,3),(2,4),(3,4,'pending_review')))['pairs']


def test_stop_at_other_system_and_retain_direct():
    g=graph((1,2),(2,4))
    assert explore(g)['pairs'][0]['direct']
    assert not explore(g,1,4)['pairs']


def test_common_parent():
    data=explore(graph((1,3),(1,4)),3,4)['topology']
    assert data['routes'][0]['kind']=='upstream'
