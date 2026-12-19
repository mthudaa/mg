"""Normalization preserves physical pin geometry and declarative user intent."""
from copy import deepcopy
import pytest
from gdsfactory import Component
from mg.design_context import BoundingBox, DesignContext, Obstacle, PinAccessPoint
from mg.macro_transform import normalize_macro


def test_normalize_retained_references_and_live_ports():
    child=Component()
    child.add_polygon([(0,0),(2,0),(2,2),(0,2)],layer=(42,0))
    child.add_port('p',center=(1,1),width=.5,orientation=0,layer=(42,0))
    top=Component();ref=top.add_ref(child)
    ctx=DesignContext()
    ctx.macro_bbox=BoundingBox(-10,-20,10,20)
    ctx.references['dut']=ref
    port=ref.ports['p']
    ctx.add_access_point(PinAccessPoint('dut','p','x','met3',1,1,0,port=port))
    final=normalize_macro(ctx,top)
    assert ctx.terminal_to_ports[('dut','p')][0].center.tolist()==[11,21]
    assert ctx.net_to_access['x'][0].port.center.tolist()==[11,21]
    assert ctx.references['dut'].ports['p'].center.tolist()==[11,21]
    assert final.bbox.tolist()==[[10,20],[12,22]]


def test_normalize_geometry_access_points_and_contract_once():
    ctx = DesignContext(name='normalize')
    ctx.macro_bbox = BoundingBox(-10, -20, 30, 40)
    shared_box = BoundingBox(-5, -15, -1, -11)
    ctx.device_bboxes['D'] = shared_box
    ctx.obstacles.append(Obstacle('met3', shared_box, 'D', 'device', 'a'))
    ap = PinAccessPoint('PIN_a', 'pin', 'a', 'met3', -3, -13, 0, width=1)
    ctx.net_to_access['a'] = [ap, ap]
    ctx.macro_interface = {'bounds': [-10, -20, 30, 40], 'pins': [
        {'name': 'a', 'rect': [-5, -15, -1, -11], 'access': [-3, -13]}]}
    top = Component()
    top.add_polygon([(-5, -15), (-1, -15), (-1, -11), (-5, -11)], layer=(34, 0))
    top.add_label('a', position=(-3, -13), layer=(34, 10))
    normalized = normalize_macro(ctx, top)
    assert ctx.macro_interface['bounds'] == [0, 0, 40, 60]
    assert ctx.macro_interface['pins'][0]['rect'] == [5, 5, 9, 9]
    assert ctx.macro_interface['pins'][0]['access'] == [7, 7]
    assert shared_box.xmin == 5 and shared_box.ymin == 5
    assert (ap.x, ap.y) == (7, 7)
    assert normalized.labels[0].origin == pytest.approx((7, 7))


def test_normalize_does_not_rewrite_relative_user_constraints():
    ctx = DesignContext(name='normalize')
    ctx.macro_bbox = BoundingBox(-10, -20, 30, 40)
    config = {'outline': [40, 60], 'pins': {'a': {'rect': [0, 0, 3, 3]}}}
    ctx.macro_interface = {'config': deepcopy(config), 'dut': {'config': deepcopy(config)},
                           'bounds': [-10, -20, 30, 40], 'pins': []}
    normalize_macro(ctx, Component())
    assert ctx.macro_interface['config'] == config
    assert ctx.macro_interface['dut']['config'] == config


def test_normalize_guardring_rectangle_arrays():
    ctx = DesignContext(name='normalize')
    ctx.macro_bbox = BoundingBox(-10, -20, 30, 40)
    ctx.macro_interface = {'guardrings': {'rings': [{'rects': [[-5, -15, -1, -11]]}]}}
    normalize_macro(ctx, Component())
    assert ctx.macro_interface['guardrings']['rings'][0]['rects'] == [[5, 5, 9, 9]]
