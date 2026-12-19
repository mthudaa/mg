from copy import deepcopy
import random
import pytest
from mg.placement_opt.planning import build_model, pack_plan, validate_plan, oriented_size, rotate_group


def model():
    p={n:dict(x=x,y=0.,orientation='R0',row=0,instance=n) for n,x in [('R1',0.),('R2',3.),('M1',8.)]}
    m=build_model(p, {n:(2.,6.) for n in p}, groups=[['R1','R2']], roles={'R1':'res','R2':'res','M1':'nmos'},objective='rc_first')
    m['rotatable_groups']=[['R1','R2']]
    m['rotate_resistors']=True
    return m


def test_group_rotation_preserves_geometry_and_dimensions():
    m=model(); p=deepcopy(m['placements']); rotate_group(m,p,['R1','R2'],90)
    validate_plan(m,p)
    assert oriented_size(m,'R1',p)==(6.,2.)
    assert p['R1']['x']==p['R2']['x']
    assert abs(p['R1']['y']-p['R2']['y'])==3.


def test_mos_rotation_and_split_matching_rejected():
    m=model(); p=deepcopy(m['placements']); p['M1']['orientation']='R90'
    with pytest.raises(ValueError): validate_plan(m,p)
    p=deepcopy(m['placements']); p['R1']['orientation']='R90'
    with pytest.raises(ValueError): validate_plan(m,p)


def test_all_rotations_and_seeded_pack():
    m=model()
    for angle in (0,90,180,270):
        p=deepcopy(m['placements']); rotate_group(m,p,['R1','R2'],angle); validate_plan(m,p)
    assert pack_plan(m,random.Random(4))==pack_plan(m,random.Random(4))


def test_native_resistor_rotates_ports_and_box_before_harvest():
    from glayout import gf180
    from mg.pipeline import parse_netlist_with_pdk
    from mg.spice_parser import build_design_context
    from mg.placement_engine import place, PlacementConfig
    from dataclasses import asdict
    text='.subckt resistor a b vss\nXR1 a b vss ppolyf_u r_width=1u r_length=8u\n.ends resistor'
    def context():
        return build_design_context(parse_netlist_with_pdk(text,mode='analog'),gf180)
    baseline=context(); cfg=PlacementConfig(verbosity=0)
    cfg.optimization_capture=True; cfg.optimization_objective='rc_first'
    place(baseline,gf180,cfg)
    m=baseline.metrics['optimization_model']; n=next(iter(m['placements']))
    source={k:(tuple(v.center),v.orientation) for k,v in baseline.references[n].ports.items()}
    for angle in (90,180,270):
        plan=deepcopy(m['placements']); rotate_group(m,plan,[n],angle)
        ctx=context(); rcfg=PlacementConfig(verbosity=0)
        rcfg.optimization_plan=plan; rcfg.optimization_model=m
        place(ctx,gf180,rcfg)
        old=baseline.device_bboxes[n]; box=ctx.device_bboxes[n]
        if angle%180:
            assert box.width==pytest.approx(old.height)
            assert box.height==pytest.approx(old.width)
        assert set(ctx.references[n].ports)==set(source)
        for key,port in ctx.references[n].ports.items():
            assert port.orientation==pytest.approx((source[key][1]+angle)%360)
        assert ctx.placements[n].orientation==f'R{angle}'


def test_centroid_pattern_rigid_rotation_and_fixed_rejection():
    names=['A1','B1','B2','A2']
    placements={n:dict(x=float(3*i),y=0.,orientation='R0',row=0) for i,n in enumerate(names)}
    m=build_model(placements,{n:(2.,6.) for n in names},groups=[names],roles={n:'res' for n in names},objective='rc_first')
    g=m['groups'][0]; m['rotatable_groups']=[g]
    for angle in (90,180,270):
        plan=deepcopy(placements); rotate_group(m,plan,g,angle); validate_plan(m,plan)
        def centroid(prefix):
            members=[n for n in names if n.startswith(prefix)]
            return tuple(sum(plan[n][axis]+oriented_size(m,n,plan)[i]/2 for n in members)/len(members) for i,axis in enumerate(('x','y')))
        assert centroid('A')==pytest.approx(centroid('B'))
    m['fixed']=['A1']
    with pytest.raises(ValueError,match='fixed'):
        validate_plan(m,plan)


def test_rotated_slot_overlap_is_rejected():
    m=model(); p=deepcopy(m['placements']); rotate_group(m,p,['R1','R2'],90)
    p['M1']['x']=p['R1']['x']; p['M1']['y']=p['R1']['y']
    with pytest.raises(ValueError,match='overlap'):
        validate_plan(m,p)


def test_ratioed_resistors_share_one_orientation():
    """Separate resistor units of one model/width rotate together (ratio matching)."""
    names=['RA','RB','RC','M1']
    p={n:dict(x=float(12*i),y=0.,orientation='R0',row=0,instance=n) for i,n in enumerate(names)}
    m=build_model(p,{n:(2.,9.) for n in names},roles={'RA':'res','RB':'res','RC':'res','M1':'nmos'},objective='rc_first')
    m['rotate_resistors']=True; m['rotatable_groups']=[['RA'],['RB'],['RC']]
    m['orientation_classes']=[['RA','RB','RC']]
    seen=set()
    for seed in range(12):
        plan=pack_plan(m,random.Random(seed))
        assert plan is not None
        turns={plan[n]['orientation'] for n in ('RA','RB','RC')}
        assert len(turns)==1 and plan['M1']['orientation']=='R0'
        seen|=turns
    assert len(seen)>1
    bad=deepcopy(p); rotate_group(m,bad,['RA'],90); bad['RA']['x']=100.
    with pytest.raises(ValueError,match='share an orientation'):
        validate_plan(m,bad)


# ---------------------------------------------------------------- cluster_mode
from mg.placement_opt.planning import block_rect


def family_model(mode=None):
    """Many single-device units of four families on a loose grid."""
    layout = [('nmos', 4), ('pmos', 4), ('res', 3), ('cap', 2)]
    sizes, roles, placements = {}, {}, {}
    k = 0
    for fam, count in layout:
        for j in range(count):
            n = f'{fam[0].upper()}{j}'
            w, h = 2. + .7 * ((k * 3) % 4), 3. + .9 * ((k * 5) % 3)
            roles[n] = fam
            sizes[n] = (w, h)
            placements[n] = dict(x=(k % 4) * 9., y=(k // 4) * 9., orientation='R0', row=0, instance=n)
            k += 1
    m = build_model(placements, sizes, roles=roles, objective='rc_first')
    m['device_clustering'] = True
    m['rotate_resistors'] = False
    if mode is not None:
        m['cluster_mode'] = mode
    return m


def family_boxes(m, plan):
    boxes = {}
    for fam in sorted(set(m['roles'].values())):
        units = [g for g in m['groups'] if {m['roles'][n] for n in g} == {fam}]
        rects = [block_rect(m, g, plan) for g in units]
        boxes[fam] = (min(r[0] for r in rects), min(r[1] for r in rects),
                      max(r[2] for r in rects), max(r[3] for r in rects))
    return boxes


def boxes_overlap(a, b):
    return a[0] < b[2] - 1e-8 and a[2] > b[0] + 1e-8 and a[1] < b[3] - 1e-8 and a[3] > b[1] + 1e-8


def test_strict_packs_keep_family_boxes_disjoint_for_many_seeds():
    m = family_model('strict')
    produced = 0
    for seed in range(40):
        rng = random.Random(seed)
        order = list(range(len(m['groups'])))
        rng.shuffle(order)
        for given in (None, order):
            plan = pack_plan(m, random.Random(seed), aspect=(.5, 1., 2.)[seed % 3], order=given)
            if plan is None:
                continue
            produced += 1
            validate_plan(m, plan)
            boxes = list(family_boxes(m, plan).values())
            assert not any(boxes_overlap(a, b) for i, a in enumerate(boxes) for b in boxes[i + 1:])
    assert produced >= 40


def interleaved_plan(m):
    """Two nmos units flank one pmos unit on one row: the boxes overlap."""
    plan = deepcopy(m['placements'])
    x = 0.
    for n in ['N0', 'P0', 'N1']:
        plan[n]['x'], plan[n]['y'] = x, 0.
        x += m['sizes'][n][0] + 2.
    for k, n in enumerate(sorted(set(plan) - {'N0', 'P0', 'N1'})):
        plan[n]['x'], plan[n]['y'] = 100. + k * 20., 50.
    return plan


def test_strict_rejects_interleaved_plan_but_soft_accepts_it():
    soft, strict = family_model('soft'), family_model('strict')
    plan = interleaved_plan(soft)
    validate_plan(soft, plan)
    validate_plan(family_model(), plan)
    with pytest.raises(ValueError, match='cluster'):
        validate_plan(strict, plan)


def test_strict_is_ignored_without_rc_first_clustering():
    m = family_model('strict')
    m['device_clustering'] = False
    validate_plan(m, interleaved_plan(m))
    m = family_model('strict')
    m['objective'] = 'area'
    validate_plan(m, interleaved_plan(m))


def test_soft_cluster_mode_is_unchanged_for_a_fixed_seed():
    plain, soft = family_model(), family_model('soft')
    for seed in range(8):
        order = list(range(len(plain['groups'])))
        random.Random(seed).shuffle(order)
        for given in (None, order):
            assert (pack_plan(plain, random.Random(seed), order=given)
                    == pack_plan(soft, random.Random(seed), order=given))


def test_soft_output_matches_recorded_pre_change_behaviour():
    """Digest recorded from pack_plan before cluster_mode existed."""
    import hashlib, json
    m = family_model()
    got = {}
    for seed in range(8):
        order = list(range(len(m['groups'])))
        random.Random(seed).shuffle(order)
        for tag, given in (('none', None), ('order', order)):
            got[f'{seed}-{tag}'] = pack_plan(m, random.Random(seed), order=given)
    digest = hashlib.sha256(json.dumps(got, sort_keys=True).encode()).hexdigest()
    assert digest == 'bf2bbf5bc5d29f36baeb2543a0723ce2844aad57bbfaac42dabb309dac3f61e9'


# ------------------------------------------------------------------- wrap hint
def test_wrap_hint_treats_every_device_as_row_locked():
    p = {n: dict(x=x, y=0., orientation='R0', row=0, instance=n) for n, x in (('M1', 0.), ('M2', 5.))}
    m = build_model(p, {n: (2., 3.) for n in p}, roles={n: 'nmos' for n in p},
                    objective='rc_first', hints={'wrap': {'0': 2}})
    moved = deepcopy(p)
    moved['M2']['y'] = 10.
    with pytest.raises(ValueError, match='row'):
        validate_plan(m, moved)
    free = build_model(p, {n: (2., 3.) for n in p}, roles={n: 'nmos' for n in p}, objective='rc_first')
    validate_plan(free, moved)
