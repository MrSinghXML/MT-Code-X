import copy
import unittest
from unittest.mock import patch
import mtquant_server as m
from test_strike_selection import FakeMT


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.legs = [{'instrument_type':'ce', 'strike_selection':{'method':'value_based','value_target':100}},
                     {'instrument_type':'pe', 'strike_selection':{'method':'relative','atm_offset':0}}]
        self.mt = FakeMT(self.legs)
        self.mt.saved['SOURCE']['straddle_width_multiplier'] = {'value':.2}
        self.cfg = {'strike_selection':{'mode':'relative','values':[0]}}

    def approved(self):
        return dict(self.cfg, disable_straddle_width_for=['SOURCE'])

    def test_exact_copy_names(self):
        for mode, val, expected in [('premium',100,'BASE_100p'),('premium',125.5,'BASE_125.5p'),('relative',0,'BASE_atm(0)'),('relative',-2,'BASE_atm(-2)'),('relative',3,'BASE_atm(3)')]:
            v=m.build_variant_list({'strike_selection':{'mode':mode,'values':[val]}})[0]
            self.assertEqual(m.build_copy_name('BASE',v),expected)

    def test_preflight_read_only_and_scoped(self):
        before=copy.deepcopy(self.mt.saved)
        with patch.object(m,'get_mt',return_value=self.mt):
            plan=m.strike_preflight(['SOURCE'],self.cfg)
            self.assertTrue(plan['requires_confirmation'])
            self.assertEqual(plan['affected_portfolios'][0]['portfolio_id'],'SOURCE')
            self.assertFalse(m.strike_preflight(['SOURCE'],self.approved())['requires_confirmation'])
            self.assertTrue(m.strike_preflight(['SOURCE'],dict(self.cfg,disable_straddle_width_for=['OTHER']))['requires_confirmation'])
        self.assertEqual(before,self.mt.saved)

    def test_all_mutation_routes_require_confirmation_before_job(self):
        client=m.app.test_client()
        for endpoint,key in [('/api/create','source_ids'),('/api/apply_changes','portfolio_ids'),('/api/loop_create','portfolio_ids')]:
            with self.subTest(endpoint=endpoint), patch.object(m,'get_mt',return_value=self.mt), patch.object(m,'start_job') as start, patch.object(m,'supersede_active_job') as stop:
                response=client.post(endpoint,json={key:['SOURCE'],'config':self.cfg})
                self.assertEqual(response.status_code,409,response.json)
                start.assert_not_called()
                stop.assert_not_called()

    def test_disabled_and_premium_need_no_confirmation(self):
        with patch.object(m,'get_mt',return_value=self.mt):
            self.assertFalse(m.strike_preflight(['SOURCE'],{'strike_selection':{'mode':'premium','values':[100]}})['requires_confirmation'])
            self.mt.saved['SOURCE']['straddle_width_multiplier']={'value':0}
            self.assertFalse(m.strike_preflight(['SOURCE'],self.cfg)['requires_confirmation'])

    def test_nonzero_width_and_atm_cannot_be_requested_together(self):
        cfg=dict(self.approved(),straddle_width={'values':[.2]})
        with self.assertRaisesRegex(ValueError,'nonzero'):
            m.strike_preflight(['SOURCE'],cfg)

    def test_explicit_zero_still_requires_consent_for_active_source(self):
        cfg=dict(self.cfg,straddle_width={'values':[0]})
        with patch.object(m,'get_mt',return_value=self.mt):
            self.assertTrue(m.strike_preflight(['SOURCE'],cfg)['requires_confirmation'])

    def test_worker_checks_changed_source_again(self):
        # A portfolio newly enabled after the prompt cannot inherit consent for another ID.
        variant=m.build_variant_list(dict(self.cfg,disable_straddle_width_for=['OTHER']))[0]
        with self.assertRaisesRegex(ValueError,'Confirm'):
            m.build_overrides(self.legs,variant,self.mt.saved['SOURCE'],'SOURCE')

    def test_approved_apply_create_loop_disable_and_verify(self):
        for worker in ('apply','create','loop'):
            with self.subTest(worker=worker):
                fake=FakeMT(self.legs)
                fake.saved['SOURCE']['straddle_width_multiplier']={'value':.2}
                variant=m.build_variant_list(self.approved())[0]
                job='approved_'+worker
                m.start_job(job,{'status':'running','cancel':False,'progress':0,'results':[]})
                with patch.object(m,'get_mt',return_value=fake):
                    if worker=='apply': m.run_apply_job(job,['SOURCE'],variant)
                    elif worker=='create': m.run_job(job,['SOURCE'],[variant],{'SOURCE':self.legs})
                    else: m.run_loop_create_job(job,['SOURCE'],[variant])
                result=m._jobs[job]['results'][0]
                self.assertEqual(result['status'],'done',result)
                saved=fake.saved[result['actual_id']]
                self.assertEqual(saved['straddle_width_multiplier']['value'],0)
                self.assertEqual(saved['legs'][0]['strike_selection']['method'],'relative')
                if worker!='apply': self.assertEqual(fake.saved['SOURCE']['straddle_width_multiplier']['value'],.2)

    def test_readback_rejects_width_retained(self):
        variant=m.build_variant_list(self.approved())[0]
        changes=m.build_overrides(self.legs,variant,self.mt.saved['SOURCE'],'SOURCE')
        self.mt.update('SOURCE',{'legs':changes['legs']})
        with self.assertRaisesRegex(RuntimeError,'still enabled'):
            m.verify_strike_selection(self.mt,'SOURCE',changes)

    def test_read_failure_stops_confirmation(self):
        with patch.object(m,'get_mt',side_effect=RuntimeError('Connection lost')):
            response=m.app.test_client().post('/api/strike_preflight',json={'portfolio_ids':['SOURCE'],'config':self.cfg})
        self.assertEqual(response.status_code,400)


if __name__=='__main__': unittest.main()
