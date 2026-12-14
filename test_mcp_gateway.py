"""Offline transport regression tests; no portfolio writes or real MCP calls."""
import unittest
from unittest.mock import Mock
import mtquant_server as m


class GatewayTests(unittest.TestCase):
    def client(self, gateway=True):
        mt = m.MTQuant('unused')
        mt.process = Mock()
        mt.process.poll.return_value = None
        names = ['list_toolsets', 'describe_tool', 'call_tool', 'describe_config_fields'] if gateway else ['list_strategy_tags']
        schema = {'type': 'object', 'properties': {'includeUnused': {'type': 'boolean'}}}
        def send(method, params):
            if method == 'tools/list':
                return {'result': {'tools': [{'name': n, 'inputSchema': {}} for n in names]}}
            name = params['name']
            if name == 'list_toolsets':
                result = {'toolsets': [{'tools': ['list_strategy_tags']}]}
            elif name == 'describe_tool':
                result = {'tools': [{'name': 'list_strategy_tags', 'input_schema': schema}]}
            else:
                result = [{'tag': 'EXISTING', 'portfolio_count': 0}]
            return {'result': {'structuredContent': result}}
        mt.send = Mock(side_effect=send)
        return mt

    def test_gateway_discovers_describes_and_routes_exact_arguments(self):
        mt = self.client()
        self.assertEqual(mt.list_strategy_tags()[0]['tag'], 'EXISTING')
        calls = mt.send.call_args_list
        self.assertEqual([c.args[1].get('name') for c in calls], [None, 'list_toolsets', 'describe_tool', 'call_tool'])
        self.assertEqual(calls[-1].args[1], {'name': 'call_tool', 'arguments': {'name': 'list_strategy_tags', 'arguments': {'includeUnused': True}}})
        mt.list_strategy_tags()
        self.assertEqual(sum(c.args[1].get('name') == 'describe_tool' for c in mt.send.call_args_list), 1)

    def test_legacy_direct_tool(self):
        mt = self.client(False)
        mt.list_strategy_tags()
        self.assertEqual(mt.send.call_args.args[1], {'name': 'list_strategy_tags', 'arguments': {'includeUnused': True}})

    def test_gateway_errors_are_not_success_or_retried(self):
        mt = self.client()
        mt.list_tools()
        mt.send = Mock(return_value={'result': {'structuredContent': {'error': 'still running', 'code': 'timeout', 'ref': 'abc'}}})
        with self.assertRaisesRegex(RuntimeError, 'timeout'):
            mt.list_strategy_tags()
        self.assertEqual(mt.send.call_count, 1)

    def test_is_error_text_is_not_success(self):
        mt = self.client(False)
        mt.list_tools()
        mt.send = Mock(return_value={'result': {'isError': True, 'content': [{'type': 'text', 'text': 'failed'}]}})
        with self.assertRaisesRegex(RuntimeError, 'failed'):
            mt.list_strategy_tags()

    def test_missing_schema_blocks_dispatch(self):
        mt = self.client()
        original = mt.send.side_effect
        mt.send.side_effect = lambda method, args: {'result': {'structuredContent': {'tools': []}}} if args.get('name') == 'describe_tool' else original(method, args)
        with self.assertRaisesRegex(RuntimeError, 'available'):
            mt.list_strategy_tags()
        self.assertFalse(any(c.args[1].get('name') == 'call_tool' for c in mt.send.call_args_list))

    def test_refresh_and_reconnect_rediscover(self):
        mt = self.client()
        mt.list_tools()
        mt.list_tools(refresh=True)
        def restart():
            mt._tools_cache = []
            mt._direct_tools = set()
            mt.process.poll.return_value = None
        mt.restart = Mock(side_effect=restart)
        mt.process.poll.return_value = 1
        mt.list_strategy_tags()
        mt.restart.assert_called_once()
        self.assertEqual(sum(c.args[1].get('name') == 'describe_tool' for c in mt.send.call_args_list), 3)

    def test_health_uses_described_schema(self):
        mt = self.client()
        snapshot = m._schema_snapshot(mt.list_tools())
        self.assertIn('list_strategy_tags', snapshot['required_tools'])
        self.assertNotIn('list_strategy_tags', [t['name'] for t in mt._raw_tools])
        self.assertIn('includeUnused', snapshot['required_tools']['list_strategy_tags']['inputSchema']['properties'])


if __name__ == '__main__':
    unittest.main()
