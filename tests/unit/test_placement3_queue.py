import contextlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from hermes_compute.controller import compute
from hermes_compute.controller import compute_jobs as jobs
from hermes_compute.controller import dispatch
from hermes_compute.controller import model_task
from hermes_compute.projects import project_dispatch as pd


class Queue(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.o = 'a'*64
        dev = dict(id='test', user='qa', host='other', os='linux', owner='f' * 32,
                   root='/tmp/qa-worker', python='/usr/bin/python3', routes=[dict(name='lan', alias='test')])
        compute.save(self.root/'devices.json', dict(devices=[dev]))
        self.dev = dispatch.devices(dispatch.load(self.root/'devices.json'))['test']
        compute.save(self.root/'model-share.json',dict(device='test',revision=model_task.binding(self.dev),
                                                     model='demo',origins=[self.o,'b'*64]))
        self.ok = dict(answer='ok',sha256=compute.digest(b'ok'),device='test',status='done',model='demo')

    def test_fifo_across_chats_without_duplicate(self):
        first = jobs.submit(self.root,self.o,'one')['job']
        second = jobs.submit(self.root,'b'*64,'two')['job']
        rows = []
        def sleep(delay):
            self.assertEqual(jobs.read(self.root,second)[2]['status'],'queued')
            self.assertFalse(jobs.submit(self.root,'b'*64,'two')['launch'])
            jobs.run(self.root,first)
        with patch.object(model_task,'delegate',side_effect=lambda r,o,t: rows.append(t) or self.ok), patch.object(jobs.time,'sleep',sleep):
            jobs.run(self.root,second)
            jobs.run(self.root,second)
        self.assertEqual(rows,['one','two'])
        self.assertEqual(jobs.result(self.root,'b'*64,second)['status'],'done')

    def test_real_host_slot_released_before_retry(self):
        key = jobs.submit(self.root,self.o,'one')['job']
        with contextlib.ExitStack() as stack:
            dispatch._take_slots(stack,self.root,{('id','test')})
            sample=dict(attempts=[],reasons=[],connection=dict(route='lan',blocked=[]),resources={},
                        local_model=dict(name='demo',available=True))
            def release(delay):
                self.assertEqual(jobs.result(self.root,self.o,key)['status'],'queued')
                stack.close()
            with patch.object(jobs.time,'sleep',release),patch('hermes_compute.controller.compute.probe_workers',return_value=({'test':sample},{})), \
                    patch('hermes_compute.controller.compute.available_route',return_value='lan'),patch('hermes_compute.platform.meters.reasons',return_value=[]), \
                    patch('hermes_compute.common.profiles.reasons',return_value=[]),patch('hermes_compute.controller.model_task.ask',side_effect=lambda *a:a[-1]() or 'ok') as ask:
                jobs.run(self.root,key)
            self.assertEqual(jobs.result(self.root,self.o,key)['status'],'done')
            ask.assert_called_once()

    def test_busy_expiry_not_unknown(self):
        key = jobs.submit(self.root,self.o,'one')['job']
        with contextlib.ExitStack() as stack,patch.object(jobs,'WAIT_SECONDS',0,create=True):
            dispatch._take_slots(stack,self.root,{('id','test')})
            jobs.run(self.root,key)
        result=jobs.result(self.root,self.o,key)
        self.assertEqual((result['status'],result.get('reason')),('blocked','slot_timeout'))

    def test_arbitrary_os_error_after_handoff_not_retried(self):
        key=jobs.submit(self.root,self.o,'no replay')['job']
        with patch.object(model_task,'delegate',side_effect=BlockingIOError) as fn:
            jobs.run(self.root,key)
        fn.assert_called_once()
        self.assertEqual(jobs.result(self.root,self.o,key)['status'],'unknown')

    def test_revocation_while_waiting(self):
        key=jobs.submit(self.root,self.o,'queued')['job']
        with contextlib.ExitStack() as stack, patch.object(jobs.time,'sleep',side_effect=lambda _: (self.root/'model-share.json').unlink()), patch('hermes_compute.controller.model_task.ask') as send:
            dispatch._take_slots(stack,self.root,{('id','test')})
            jobs.run(self.root,key)
        send.assert_not_called()
        self.assertEqual(jobs.read(self.root,key)[2]['status'],'blocked')
