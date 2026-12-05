import importlib.util
from pathlib import Path
import unittest
import contextlib
import io
from unittest.mock import patch
from types import SimpleNamespace

spec=importlib.util.spec_from_file_location('phone_state',Path(__file__).with_name('phone_state.py'))
p=importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)

SAMSUNG='''WINDOW MANAGER POLICY STATE (dumpsys window policy)
  mScreenOnEarly=true mScreenOnFully=true
  KeyguardServiceDelegate
    showing=false
    inputRestricted=false
    occluded=false
    KeyguardStateMonitor
      mIsShowing=false
      mInputRestricted=false
      mSimSecure=false
'''

class UnlockTests(unittest.TestCase):
    def test_observed_samsung_without_deviceLocked(self):
        self.assertTrue(p.parse_unlock_state(SAMSUNG))
    def test_locked(self):
        self.assertFalse(p.parse_unlock_state(SAMSUNG.replace('showing=false','showing=true')))
    def test_monitor_locked(self):
        self.assertFalse(p.parse_unlock_state(SAMSUNG.replace('mInputRestricted=false','mInputRestricted=true')))
    def test_missing_is_closed(self):
        self.assertFalse(p.parse_unlock_state('mScreenOnFully=true\nshowing=false\ninputRestricted=false'))
    def test_partial_is_closed(self):
        self.assertFalse(p.parse_unlock_state('KeyguardServiceDelegate\n  showing=false\n'))
    def test_contradictory_duplicate_is_closed(self):
        self.assertFalse(p.parse_unlock_state(SAMSUNG+'      mIsShowing=true\n'))
    def test_unrelated_fields_do_not_unlock(self):
        self.assertFalse(p.parse_unlock_state('Unrelated\n  showing=false\n  inputRestricted=false\nKeyguardServiceDelegate\n  occluded=false'))
    def test_unrelated_fields_do_not_lock(self):
        self.assertTrue(p.parse_unlock_state(SAMSUNG+'  OtherService\n    showing=true\n    inputRestricted=true\n'))
    def test_cli_reads_only_policy_and_omits_transport(self):
        output=io.StringIO()
        fake=SimpleNamespace(returncode=0,stdout=SAMSUNG.encode())
        with patch.object(p.subprocess,'run',return_value=fake) as run, contextlib.redirect_stdout(output):
            self.assertEqual(p.main(['--transport','private-serial','--adb','fake-adb']),0)
        self.assertEqual(run.call_args.args[0],['fake-adb','-s','private-serial','shell','dumpsys','window','policy'])
        self.assertEqual(output.getvalue().strip(),'{"unlocked": true}')
    def test_cli_command_failure_is_closed_without_raw_error(self):
        output=io.StringIO()
        with patch.object(p.subprocess,'run',side_effect=OSError('private error')), contextlib.redirect_stdout(output):
            self.assertEqual(p.main(['--transport','private-serial','--adb','fake-adb']),1)
        self.assertEqual(output.getvalue().strip(),'{"unlocked": false}')
    def test_inline_delegate_fields(self):
        self.assertTrue(p.parse_unlock_state('KeyguardServiceDelegate:\n  showing=false inputRestricted=false\n'))

if __name__=='__main__': unittest.main()
