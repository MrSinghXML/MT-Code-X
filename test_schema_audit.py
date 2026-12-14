import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import schema_audit as a


class AuditTests(unittest.TestCase):
    def startup_case(self, old_version, new_version, complete=True, fail_zip=False):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            baseline = folder / 'baseline.json'
            before = self.sample()
            before['server'] = {'name': 'mtQuantMCPServer', 'version': old_version}
            if old_version is not None:
                a.write_json(baseline, before)
            latest = self.sample()
            latest['server'] = {'name': 'mtQuantMCPServer', 'version': new_version}
            latest['complete'] = complete
            mt = Mock()
            mt.initialize.return_value = latest['server']
            with patch.object(a, 'AUDIT', folder), patch.object(a, 'BASELINE', baseline), patch.object(a, 'capture', return_value=latest) as capture, patch.object(a.backend, 'MTQuant', return_value=mt), patch('sys.argv', ['audit', '--startup']), patch.object(a.zipfile.ZipFile, 'testzip', return_value='broken' if fail_zip else None):
                if fail_zip:
                    with self.assertRaisesRegex(RuntimeError, 'ZIP verification failed'):
                        a.main()
                else:
                    self.assertEqual(a.main(), 0 if complete else 1)
                if old_version == new_version:
                    capture.assert_not_called()
                else:
                    capture.assert_called_once()
            saved = json.loads(baseline.read_text())
            self.assertEqual(saved['server']['version'], new_version if complete and not fail_zip else old_version)
            if old_version is not None and old_version != new_version and complete and not fail_zip:
                with a.zipfile.ZipFile(next(folder.glob('*.zip'))) as archive:
                    self.assertEqual(json.loads(archive.read('BASELINE_SCHEMA.json'))['server']['version'], old_version)
                    self.assertEqual(json.loads(archive.read('LATEST_SCHEMA.json'))['server']['version'], new_version)

    def test_startup_first_launch(self):
        self.startup_case(None, '1.0.0.20')

    def test_startup_unchanged_skips_capture(self):
        self.startup_case('1.0.0.20', '1.0.0.20')

    def test_startup_upgrade_preserves_both_versions_in_zip(self):
        self.startup_case('1.0.0.20', '1.0.0.21')

    def test_startup_incomplete_preserves_baseline(self):
        self.startup_case('1.0.0.20', '1.0.0.21', complete=False)

    def test_zip_failure_preserves_baseline(self):
        self.startup_case('1.0.0.20', '1.0.0.21', fail_zip=True)

    def sample(self):
        return {'complete': True, 'errors': [], 'tools': {'update_portfolio': {'inputSchema': {'properties': {'changesJson': {'type': 'string'}}}}},
                'config_sections': {'leg': {'sl_type': {'values': ['none']}}},
                'code_contract': {'required_tool_groups': {'update_portfolio': ['update_portfolio']}, 'source_sha256': {}}}

    def test_nested_parameters_and_config_changes(self):
        before = self.sample()
        after = copy.deepcopy(before)
        after['tools']['update_portfolio']['inputSchema']['properties']['changesJson']['type'] = 'object'
        after['config_sections']['leg']['sl_type']['values'].append('points')
        result = a.compare(before, after)
        self.assertTrue(result['comparison_valid'])
        self.assertEqual(len(result['changes']), 2)
        self.assertTrue(next(c for c in result['changes'] if c['path'].startswith('/tools'))['used_tool'])

    def test_missing_tool_and_partial_capture(self):
        after = self.sample()
        after['tools'] = {}
        after['complete'] = False
        result = a.compare(self.sample(), after)
        self.assertFalse(result['comparison_valid'])
        self.assertIn('update_portfolio', result['missing_required_tools'])

    def test_identical_schema_has_no_changes(self):
        self.assertEqual(a.compare(self.sample(), self.sample())['changes'], [])

    def test_incomplete_capture_never_replaces_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            baseline = folder / 'baseline.json'
            a.write_json(baseline, self.sample())
            original = baseline.read_bytes()
            latest = self.sample()
            latest['complete'] = False
            latest['errors'] = [{'error': 'connection failed'}]
            with patch.object(a, 'AUDIT', folder), patch.object(a, 'BASELINE', baseline), patch.object(a, 'capture', return_value=latest), patch('sys.argv', ['audit', '--set-baseline']):
                self.assertEqual(a.main(), 1)
            self.assertEqual(baseline.read_bytes(), original)
            self.assertEqual(len(list(folder.glob('*.zip'))), 1)

    def test_download_preserves_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            baseline = folder / 'baseline.json'
            a.write_json(baseline, self.sample())
            original = baseline.read_bytes()
            with patch.object(a, 'AUDIT', folder), patch.object(a, 'BASELINE', baseline), patch.object(a, 'capture', return_value=self.sample()), patch('sys.argv', ['audit']):
                self.assertEqual(a.main(), 0)
            self.assertEqual(baseline.read_bytes(), original)

    def test_explicit_accept_archives_previous_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            baseline = folder / 'baseline.json'
            before = self.sample()
            a.write_json(baseline, before)
            after = self.sample()
            after['server'] = {'version': 'new'}
            with patch.object(a, 'AUDIT', folder), patch.object(a, 'BASELINE', baseline), patch.object(a, 'capture', return_value=after), patch('sys.argv', ['audit', '--set-baseline']):
                self.assertEqual(a.main(), 0)
            self.assertEqual(json.loads(baseline.read_text()), after)
            self.assertEqual(json.loads(next((folder / 'baseline_history').glob('*.json')).read_text()), before)


if __name__ == '__main__':
    unittest.main()
