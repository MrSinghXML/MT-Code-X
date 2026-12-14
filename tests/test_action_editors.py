import importlib.util, pathlib, unittest
path=pathlib.Path(__file__).resolve().parents[1]/'mtquant_server.py'
spec=importlib.util.spec_from_file_location('mtquant_server',path)
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
class ActionEditorTests(unittest.TestCase):
 def setUp(self):
  self.legs=[{'leg_sno':1,'on_sl':[{'scope':'Leg','action':'re_entry','max_count':1},{'scope':'current_portfolio','action':'sq_off'}], 'on_target':[{'scope':'leg','action':'keep_running'}], 'sl_trail':{'trail_every':{'value':5,'is_percent':False}}}]
 def test_enable_preserves_other_actions_and_sets_count(self):
  e={'enabled':True,'actions':[{'scope':'leg','action':'re_entry','max_count':3}]}
  got=m.build_leg_changes(self.legs,{'on_sl_action':e})[0]
  self.assertEqual(got['on_sl'],[{'scope':'current_portfolio','action':'sq_off'},{'scope':'leg','action':'re_entry','max_count':3}])
  self.assertNotIn('sl_trail',got)
 def test_disable_preserves_unrelated_and_trail(self):
  e={'enabled':False,'actions':[{'scope':'leg','action':'re_entry'}]}
  got=m.build_leg_changes(self.legs,{'on_sl_action':e})[0]
  self.assertEqual(got['on_sl'],[{'scope':'current_portfolio','action':'sq_off'}])
  self.assertNotIn('sl_trail',got)
 def test_optional_clear_and_target(self):
  e={'enabled':False,'actions':[{'scope':'leg','action':'re_entry'}],'clear_sl_trail':True}
  got=m.build_leg_changes(self.legs,{'on_sl_action':e,'on_target_action':{'enabled':True,'actions':[{'scope':'leg','action':'re_execute','max_count':2}]}})[0]
  self.assertIsNone(got['sl_trail'])
  self.assertEqual(got['on_target'][0]['action'],'keep_running')
  self.assertEqual(got['on_target'][1]['max_count'],2)
 def test_invalid_scope_count_target(self):
  for action in ({'scope':'leg','action':'start'},{'scope':'leg','action':'keep_running','max_count':2},{'scope':'leg','action':'sq_off','leg_id':4}):
   with self.assertRaises(ValueError):m.build_leg_changes(self.legs,{'on_sl_action':{'enabled':True,'actions':[action]}})
 def test_variants(self):
  v=m.build_variant_list({'on_sl_action':{'enabled':True,'change':True,'actions':[{'scope':'leg','action':'re_entry','max_count':2}]}})
  self.assertEqual([x['on_sl_action']['enabled'] for x in v],[True])
 def test_count_range_zero_to_three(self):
  editor={'enabled':True,'actions':[{'scope':'leg','action':'re_entry'}],'counts':{'start':0,'end':3,'step':1},'clear_sl_trail':False}
  variants=m.build_variant_list({'on_sl_action':editor})
  self.assertEqual(len(variants),4)
  self.assertEqual([v['on_sl_action']['actions'][0].get('max_count',0) for v in variants],[0,1,2,3])
  self.assertEqual([v['on_sl_action']['enabled'] for v in variants],[False,True,True,True])
  changes=[m.build_leg_changes(self.legs,v)[0] for v in variants]
  self.assertEqual(changes[0]['on_sl'],[{'scope':'current_portfolio','action':'sq_off'}])
  self.assertEqual(changes[3]['on_sl'][-1]['max_count'],3)
  self.assertTrue(all('sl_trail' not in c for c in changes))
 def test_count_range_increment_and_optional_clear(self):
  editor={'enabled':True,'actions':[{'scope':'leg','action':'re_execute'}],'counts':{'start':0,'end':4,'step':2},'clear_sl_trail':True}
  variants=m.build_variant_list({'on_sl_action':editor})
  self.assertEqual([v['on_sl_action']['actions'][0].get('max_count',0) for v in variants],[0,2,4])
  self.assertIsNone(m.build_leg_changes(self.legs,variants[0])[0]['sl_trail'])
  self.assertNotIn('sl_trail',m.build_leg_changes(self.legs,variants[1])[0])
 def test_independent_target_range(self):
  editor={'enabled':True,'actions':[{'scope':'leg','action':'re_execute'}],'counts':{'start':1,'end':3,'step':1},'clear_sl_trail':False}
  variants=m.build_variant_list({'on_target_action':editor})
  self.assertEqual([v['on_target_action']['actions'][0]['max_count'] for v in variants],[1,2,3])
  self.assertEqual(m.build_leg_changes(self.legs,variants[1])[0]['on_target'][1]['max_count'],2)
 def test_reject_invalid_count_range(self):
  editor={'enabled':True,'actions':[{'scope':'leg','action':'re_entry'}],'counts':{'start':3,'end':0,'step':1}}
  with self.assertRaises(ValueError):m.build_variant_list({'on_sl_action':editor})
 def test_full_action_fields_and_order(self):
  actions=[{'scope':'leg','action':'re_execute_after_fill_sq_off','max_count':2,'quantity':{'value':200,'is_percent':True},'opposite_position':True,'risk_on':-1,'delay_seconds':5},
           {'scope':'other_portfolio','action':'start','other_portfolio_id':'NEXT-PORTFOLIO'}]
  got=m.build_leg_changes(self.legs,{'on_target_action':{'enabled':True,'actions':actions}})[0]
  self.assertEqual(got['on_target'][1:],actions)
 def test_reject_fields_on_wrong_action(self):
  for action in ({'scope':'leg','action':'keep_running','quantity':{'value':2,'is_percent':False}},
                 {'scope':'leg','action':'re_entry','risk_on':2},
                 {'scope':'current_portfolio','action':'sq_off','delay_seconds':-1}):
   with self.assertRaises(ValueError):m.validate_action_editor({'enabled':True,'actions':[action]})
if __name__=='__main__': unittest.main()


