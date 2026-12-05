import importlib.util
import errno
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('supervisor', Path(__file__).with_name('supervisor.py'))
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

class FakeChild:
    pid = 123456
    stdin = None
    def __init__(self, codes): self.codes = iter(codes); self.last = None
    def poll(self):
        self.last = next(self.codes, self.last)
        return self.last

class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
    def make(self):
        return s.Supervisor(self.path, {'interval_seconds': 180, 'timeout_seconds': 1}, tick=0.001)
    @unittest.skipUnless(s.os.name == 'nt', 'Windows sharing semantics required')
    def test_actual_transient_windows_sharing_violation_retries(self):
        target=self.path/'state.json'; target.write_text('{"old":true}',encoding='utf-8')
        holder=target.open('rb'); self.addCleanup(holder.close)
        replace=s.os.replace; failures=[]
        def release_after_real_failure(source,destination):
            try: return replace(source,destination)
            except PermissionError as exc:
                failures.append(exc.winerror); holder.close(); raise
        with patch.object(s.os,'replace',side_effect=release_after_real_failure), patch.object(s.time,'sleep') as sleep:
            s.atomic_json(target,{'new':True})
        self.assertTrue(failures)
        self.assertEqual(json.loads(target.read_text()),{'new':True})
        sleep.assert_called_once_with(0.05)
        self.assertEqual(list(self.path.glob('*.tmp')),[])
    @unittest.skipUnless(s.os.name == 'nt', 'Windows sharing semantics required')
    def test_persistent_windows_sharing_violation_is_bounded(self):
        target=self.path/'state.json'; target.write_text('{"old":true}',encoding='utf-8')
        replace=s.os.replace
        with target.open('rb'), patch.object(s.os,'replace',wraps=replace) as attempts, patch.object(s.time,'sleep') as sleep:
            with self.assertRaises(PermissionError): s.atomic_json(target,{'new':True})
        self.assertEqual(attempts.call_count,4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list],[0.05,0.1,0.2])
        self.assertEqual(json.loads(target.read_text()),{'old':True})
        self.assertEqual(list(self.path.glob('*.tmp')),[])
    def test_atomic_writes_use_unique_temporary_files(self):
        target=self.path/'state.json'; replace=s.os.replace
        with patch.object(s.os,'replace',wraps=replace) as attempts:
            s.atomic_json(target,{'n':1}); s.atomic_json(target,{'n':2})
        sources=[str(call.args[0]) for call in attempts.call_args_list]
        self.assertEqual(len(set(sources)),2)
        self.assertTrue(all(Path(source).parent==self.path for source in sources))
    def test_non_permission_write_error_is_not_retried(self):
        target=self.path/'state.json'; target.write_text('{"old":true}',encoding='utf-8')
        with patch.object(s.os,'replace',side_effect=OSError(errno.ENOSPC,'private disk error')) as attempts, patch.object(s.time,'sleep') as sleep:
            with self.assertRaises(OSError): s.atomic_json(target,{'new':True})
        self.assertEqual(attempts.call_count,1); sleep.assert_not_called()
        self.assertEqual(json.loads(target.read_text()),{'old':True})
        self.assertEqual(list(self.path.glob('*.tmp')),[])
    def test_sharing_winerror_without_permission_subclass_is_retried(self):
        error=OSError(errno.EIO,'private error'); error.winerror=32
        replace=s.os.replace; seen=[]
        def share_then_replace(source,destination):
            seen.append(source)
            if len(seen)==1: raise error
            return replace(source,destination)
        with patch.object(s.os,'replace',side_effect=share_then_replace) as attempts, patch.object(s.time,'sleep'):
            s.atomic_json(self.path/'state.json',{'new':True})
        self.assertEqual(attempts.call_count,2)
        self.assertEqual(json.loads((self.path/'state.json').read_text()),{'new':True})
        self.assertEqual(list(self.path.glob('*.tmp')),[])
    def test_persistent_state_failure_never_launches_second_child(self):
        obj=self.make(); child=FakeChild([None,None,0])
        with patch.object(obj,'launch',return_value=child) as launch, patch.object(s.os,'replace',side_effect=PermissionError('private error')), patch.object(s.time,'sleep'):
            with self.assertRaises(PermissionError): obj.run(once=True)
        launch.assert_called_once()
        self.assertFalse(hasattr(child,'kill'))
    def test_exception_diagnostic_contains_no_message_or_sensitive_filename(self):
        try: raise PermissionError(errno.EACCES,'SECRET_MESSAGE','SECRET_FILENAME')
        except PermissionError as exc: s.record_exception(self.path,exc)
        raw=(self.path/'supervisor-errors.jsonl').read_text(encoding='utf-8'); data=json.loads(raw)
        self.assertNotIn('SECRET',raw)
        self.assertEqual(set(data),{'type','errno','winerror','frames'})
        self.assertEqual(data['type'],'PermissionError'); self.assertEqual(data['errno'],errno.EACCES)
        self.assertTrue(data['frames'])
        self.assertTrue(all(set(frame)=={'file','line'} and frame['file']==Path(frame['file']).name and type(frame['line']) is int for frame in data['frames']))
    def test_entrypoint_records_but_preserves_original_exception(self):
        error=PermissionError(errno.EACCES,'SECRET_MESSAGE')
        with patch.object(s,'main',side_effect=error), patch.object(s,'record_exception') as record:
            with self.assertRaises(PermissionError) as raised: s.entrypoint()
        self.assertIs(raised.exception,error); self.assertIs(record.call_args.args[1],error)
    def test_diagnostic_io_failure_does_not_mask_original_exception(self):
        error=PermissionError(errno.EACCES,'SECRET_MESSAGE')
        with patch.object(s,'main',side_effect=error), patch.object(Path,'open',side_effect=OSError('diagnostic disk failure')):
            with self.assertRaises(PermissionError) as raised: s.entrypoint()
        self.assertIs(raised.exception,error)
    def test_log_disk_failure_still_consumes_worker_stdout(self):
        stream=io.BytesIO(b'x'*16000)
        class TrackedStream(io.BytesIO):
            consumed=0
            def read(self,n=-1):
                data=super().read(n); self.consumed+=len(data); return data
        stream=TrackedStream(b'x'*16000)
        with patch.object(Path,'open',side_effect=OSError('disk full')):
            self.make().drain(stream)
        self.assertEqual(stream.consumed,16000)
        self.assertTrue(stream.closed)
    def test_os_lock_excludes_other_supervisor(self):
        with s.ProcessLock(self.path / 'lock'):
            with self.assertRaises(s.AlreadyRunning):
                with s.ProcessLock(self.path / 'lock'): pass
    def test_stop_does_not_launch(self):
        (self.path / 'STOP').touch()
        with patch.object(s.Supervisor, 'launch') as launch:
            self.make().run(once=True)
        launch.assert_not_called()
    def test_launch_failure_is_recorded(self):
        with patch.object(s.Supervisor, 'launch', side_effect=OSError('private detail')):
            self.make().run(once=True)
        data=json.loads((self.path/'state.json').read_text())
        self.assertEqual(data['phase'], 'launch_failed')
        self.assertNotIn('private detail', json.dumps(data))
    def test_timeout_never_kills_child(self):
        child=FakeChild([None,None,0])
        obj=self.make()
        with patch.object(s.time, 'monotonic', side_effect=[0,2,3,4,5,6]), patch.object(obj,'save') as save:
            obj.watch(child)
        self.assertTrue(any(c.args[0] == 'stalled' for c in save.call_args_list))
        self.assertFalse(hasattr(child, 'kill'))
    def test_stop_waits_for_active_child(self):
        child=FakeChild([None,0]); (self.path/'STOP').touch()
        obj=self.make()
        self.assertEqual(obj.watch(child),0)
    def test_previous_worker_unknown_refuses_new_launch(self):
        s.atomic_json(self.path/'state.json', {'phase':'running','child_pid':42})
        with patch.object(s,'pid_alive',return_value=True), patch.object(s.Supervisor,'launch') as launch:
            self.make().run(once=True)
        launch.assert_not_called()
    def test_orphan_review_remains_blocked_after_second_restart(self):
        s.atomic_json(self.path/'state.json', {'phase':'launching','child_pid':None})
        for _ in range(2):
            with patch.object(s.Supervisor,'launch') as launch:
                self.assertEqual(self.make().run(once=True),3)
                launch.assert_not_called()
    def test_structured_blocked_is_not_operation_success(self):
        s.atomic_json(self.path/'last-result.json', {'status':'blocked','registered':0,'hidden':0,
                      'badges':0,'pending_submissions_checked':0,'problems':['no_device']})
        obj=self.make()
        self.assertTrue(obj.finish(0))
        result=json.loads((self.path/'state.json').read_text())['result']
        self.assertEqual(result['status'],'blocked')
        self.assertEqual(result['registered'],0)
    def test_nonzero_exit_is_worker_failure(self):
        obj=self.make()
        self.assertFalse(obj.finish(1))
        self.assertEqual(json.loads((self.path/'state.json').read_text())['phase'],'worker_failed')

    def test_bumps_and_conversions_have_separate_confirmed_counts(self):
        s.atomic_json(self.path/'last-result.json', {'status':'partial','registered':0,'hidden':0,
                      'badges':0,'pending_submissions_checked':0,'bumped':2,'converted':1,'problems':[]})
        obj=self.make()
        self.assertTrue(obj.finish(0))
        result=json.loads((self.path/'state.json').read_text())['result']
        self.assertEqual((result['registered'],result['bumped'],result['converted']),(0,2,1))
    def test_zero_exit_without_json_is_not_success(self):
        obj=self.make()
        obj.finish(0)
        self.assertEqual(json.loads((self.path/'state.json').read_text())['phase'],'invalid_result')

if __name__ == '__main__': unittest.main()
