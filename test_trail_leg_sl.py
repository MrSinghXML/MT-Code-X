import copy
import unittest
from unittest.mock import patch
import mtquant_server as m
from test_strike_selection import FakeMT


class TrailLegSLTests(unittest.TestCase):
    def setUp(self):
        self.legs = [{'leg_sno':1,'instrument_type':'ce','sl_type':'premium','sl_value':{'value':30}},
                     {'leg_sno':3,'instrument_type':'pe','sl_type':'premium','sl_value':{'value':30}}]
        self.cfg = {'trail_leg_sl':{'trail_every':{'value':10,'is_percent':False},
                                    'trail_by':{'value':5,'is_percent':False},'leg_numbers':None}}

    def test_all_legs_have_paired_values_without_other_changes(self):
        original=copy.deepcopy(self.legs)
        v=m.build_variant_list(self.cfg)[0]
        changes=m.build_overrides(self.legs,v)
        for change in changes['legs']:
            self.assertEqual(set(change),{'sl_trail'})
            self.assertEqual(change['sl_trail']['trail_every'],{'value':10,'is_percent':False})
        self.assertEqual(original,self.legs)

    def test_specific_legs_use_stable_serial_not_position(self):
        self.cfg['trail_leg_sl']['leg_numbers']=[3]
        self.cfg['trail_leg_sl']['trail_by']['is_percent']=True
        changes=m.build_overrides(self.legs,m.build_variant_list(self.cfg)[0])['legs']
        self.assertEqual(changes[0],{})
        self.assertTrue(changes[1]['sl_trail']['trail_by']['is_percent'])
        self.cfg['trail_leg_sl']['leg_numbers']=[2]
        with self.assertRaisesRegex(ValueError,'do not exist'):
            m.build_overrides(self.legs,m.build_variant_list(self.cfg)[0])

    def test_change_mode_generates_dependent_basket(self):
        cfg = {'trail_leg_sl': {
            'mode':'change', 'is_percent':True,
            'profit_start':20, 'profit_end':50, 'profit_step':5,
            'trail_base_pct':50, 'trail_max_pct':100, 'trail_step':5,
            'leg_numbers':None,
        }}
        variants = m.build_variant_list(cfg)
        pairs = [(v['trail_leg_sl_change']['sl_trail']['trail_every']['value'],
                  v['trail_leg_sl_change']['sl_trail']['trail_by']['value']) for v in variants]
        self.assertEqual(len(pairs), 30)
        self.assertEqual(pairs[:3], [(20.0,10.0),(20.0,15.0),(20.0,20.0)])
        self.assertEqual([p for p in pairs if p[0] == 25.0], [(25.0,15.0),(25.0,20.0),(25.0,25.0)])
        self.assertEqual(pairs[-6:], [(50.0,25.0),(50.0,30.0),(50.0,35.0),(50.0,40.0),(50.0,45.0),(50.0,50.0)])
        self.assertTrue(all(v['trail_leg_sl_change']['sl_trail']['trail_every']['is_percent'] for v in variants))
        self.assertTrue(all(v['trail_leg_sl_change']['sl_trail']['trail_by']['is_percent'] for v in variants))

    def test_change_mode_rounds_min_up_and_max_down_to_step_multiple(self):
        cfg = {'trail_leg_sl': {
            'mode':'change', 'is_percent':True,
            'profit_start':25, 'profit_end':25, 'profit_step':5,
            'trail_base_pct':25, 'trail_max_pct':150, 'trail_step':5,
            'leg_numbers':None,
        }}
        variants = m.build_variant_list(cfg)
        pairs = [(v['trail_leg_sl_change']['sl_trail']['trail_every']['value'],
                  v['trail_leg_sl_change']['sl_trail']['trail_by']['value']) for v in variants]
        self.assertEqual(pairs, [(25.0,10.0),(25.0,15.0),(25.0,20.0),(25.0,25.0),(25.0,30.0),(25.0,35.0)])

    def test_invalid_or_partial_values_rejected(self):
        for value in (0,-1,float('nan'),float('inf'),True,None,'5'):
            with self.subTest(value=value):
                cfg=copy.deepcopy(self.cfg)
                cfg['trail_leg_sl']['trail_every']['value']=value
                with self.assertRaises(ValueError): m.build_variant_list(cfg)
        for numbers in ([],[0],[1.5],[True],'1,3'):
            cfg=copy.deepcopy(self.cfg)
            cfg['trail_leg_sl']['leg_numbers']=numbers
            with self.assertRaises(ValueError): m.build_variant_list(cfg)
        del self.cfg['trail_leg_sl']['trail_by']
        with self.assertRaises(ValueError): m.build_variant_list(self.cfg)

    def test_omitted_is_unchanged_and_combines_with_other_parameters(self):
        self.assertEqual(m.build_overrides(self.legs,{'entry_time':'09:30:00'}),{'start_time':'09:30:00'})
        cfg=dict(self.cfg,entry_times=['09:30:00','09:40:00'],sl={'type':'premium','values':[30,40]})
        variants=m.build_variant_list(cfg)
        self.assertEqual(len(variants),4)
        change=m.build_overrides(self.legs,variants[0])['legs'][0]
        self.assertIn('sl_trail',change)
        self.assertEqual(change['sl_value']['value'],30)
        self.assertIn('Trail Leg SL',m.format_variant(variants[0]))
        self.assertEqual(len({m.build_copy_name('SOURCE',v) for v in variants}),4)

    def test_noop_and_default_false_unit_readback(self):
        overrides=m.build_overrides(self.legs,m.build_variant_list(self.cfg)[0])
        self.assertFalse(m.overrides_is_noop(self.legs,{},overrides))
        fake=FakeMT(self.legs)
        fake.update('SOURCE',overrides)
        for leg in fake.saved['SOURCE']['legs']:
            for value in leg['sl_trail'].values(): value.pop('is_percent')
        self.assertTrue(m.overrides_is_noop(fake.saved['SOURCE']['legs'],{},overrides))
        m.verify_trail_leg_sl(fake,'SOURCE',overrides)
        fake.saved['SOURCE']['legs'][0]['sl_trail']['trail_by']['is_percent']=True
        with self.assertRaisesRegex(RuntimeError,'not verified'):
            m.verify_trail_leg_sl(fake,'SOURCE',overrides)

    def test_apply_copy_loop_verify_saved_trailing(self):
        for worker in ('apply','copy','loop'):
            for ignored in (False,True):
                with self.subTest(worker=worker,ignored=ignored):
                    fake=FakeMT(self.legs,ignore=ignored)
                    v=m.build_variant_list(self.cfg)[0]
                    job='trail_'+worker+str(ignored)
                    m.start_job(job,{'status':'running','cancel':False,'progress':0,'results':[]})
                    with patch.object(m,'get_mt',return_value=fake):
                        if worker=='apply': m.run_apply_job(job,['SOURCE'],v)
                        elif worker=='copy': m.run_job(job,['SOURCE'],[v],{'SOURCE':self.legs})
                        else: m.run_loop_create_job(job,['SOURCE'],[v])
                    entry=m._jobs[job]['results'][0]
                    self.assertEqual(entry['status'],'error' if ignored else 'done',entry)

    def test_live_validation_rejection_blocks_write(self):
        fake=FakeMT(self.legs)
        fake.validate=lambda *args:{'valid':False,'errors':['Bad trial values']}
        before=copy.deepcopy(fake.saved)
        m.start_job('trail_reject',{'status':'running','cancel':False,'progress':0,'results':[]})
        with patch.object(m,'get_mt',return_value=fake):
            m.run_apply_job('trail_reject',['SOURCE'],m.build_variant_list(self.cfg)[0])
        self.assertEqual(fake.saved,before)
        self.assertEqual(m._jobs['trail_reject']['results'][0]['status'],'error')

    def test_preview_rejects_zero_and_describes_scope(self):
        client=m.app.test_client()
        response=client.post('/api/preview',json=self.cfg)
        self.assertEqual(response.status_code,200)
        self.assertIn('every 10 points, trail by 5 points',response.json['sample'][0])
        self.cfg['trail_leg_sl']['trail_by']['value']=0
        self.assertEqual(client.post('/api/preview',json=self.cfg).status_code,400)


if __name__=='__main__': unittest.main()
