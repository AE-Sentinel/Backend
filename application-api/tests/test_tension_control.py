import json
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest

from common.errors import AppError
from handlers import rest_api
from services import tension_control as t


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.now = 1796028000000
        stamp = datetime.fromtimestamp(self.now / 1000, timezone.utc).isoformat()
        self.lines = {name: SimpleNamespace(tension=dict(channel=i, deviceId=t.DEVICE_ID,
            transport='USB', link='OK', observedAt=stamp, onCount=5000, offCount=1000,
            change=100, state=3, deviceState=3, armed=True, relay=False))
            for i, name in enumerate(t.LINE_IDS, 1)}
        self.repo = SimpleNamespace(get_line=lambda name: self.lines.get(name))
        self.calls = []
        self.client = SimpleNamespace(publish=lambda **kw: self.calls.append(kw))
        self.body = {'values': [{'on':10000,'off':3000},{'on':20000,'off':5000}],
                     'expected': [{'on':5000,'off':1000}]*2}

    def test_publish_exact_topic_nonretained_and_expiring(self):
        out = t.request_change(self.repo,self.body,now_ms=self.now,client=self.client)
        self.assertEqual(out['status'],'REQUESTED')
        call=self.calls[0]
        self.assertEqual(call['topic'],t.TOPIC)
        self.assertFalse(call['retain'])
        c=json.loads(call['payload'])
        self.assertEqual(c['values'],self.body['values'])
        self.assertEqual(c['expiresAtMs']-c['issuedAtMs'],15000)
        self.assertNotIn('TARE',str(c))

    def test_ranges_and_types_are_validated_before_publish(self):
        for pair in ({'on':True,'off':0},{'on':100.0,'off':0},{'on':99,'off':0},
                     {'on':5000,'off':5000},{'on':5000,'off':-1}, {'on':1000001,'off':0},
                     {'on':5000,'off':1000,'command':'TARE'}):
            with self.assertRaises(AppError):
                t.request_change(self.repo,{**self.body,'values':[pair,pair]},now_ms=self.now,client=self.client)
        self.assertEqual(self.calls,[])

    def test_offline_stale_wrong_device_or_bluetooth_cannot_receive(self):
        for change in ({'link':'LOST'},{'deviceId':'another'}, {'transport':'HC06'},
                       {'observedAt':'bad'}, {'observedAt':'2020-01-01T00:00:00Z'}, {'channel':1}):
            old=self.lines[t.LINE_IDS[1]].tension.copy()
            self.lines[t.LINE_IDS[1]].tension.update(change)
            with self.assertRaises(AppError) as ctx:
                t.request_change(self.repo,self.body,now_ms=self.now,client=self.client)
            self.assertEqual(ctx.exception.status_code,409)
            self.lines[t.LINE_IDS[1]].tension=old
        self.assertEqual(self.calls,[])

    def test_concurrent_change_does_not_overwrite(self):
        self.lines[t.LINE_IDS[0]].tension['onCount']=6000
        with self.assertRaises(AppError) as ctx:
            t.request_change(self.repo,self.body,now_ms=self.now,client=self.client)
        self.assertEqual(ctx.exception.code,'THRESHOLDS_CHANGED')
        self.assertEqual(self.calls,[])

    def test_same_values_do_not_send_command(self):
        out=t.request_change(self.repo,{'values':self.body['expected'],'expected':self.body['expected']},now_ms=self.now,client=self.client)
        self.assertEqual(out['status'],'ALREADY_APPLIED')
        self.assertEqual(self.calls,[])

    def test_authenticated_route_and_no_automatic_fault_recovery(self):
        for method in ('GET','PUT'):
            with self.assertRaises(AppError) as ctx:
                rest_api._route({'httpMethod':method,'path':'/v1/settings/tension-thresholds'},self.repo)
            self.assertEqual(ctx.exception.status_code,401)
        self.lines[t.LINE_IDS[1]].tension.update(state=5,deviceState=5,armed=False,change=None)
        t.request_change(self.repo,self.body,now_ms=self.now,client=self.client)
        self.assertFalse(self.lines[t.LINE_IDS[1]].tension['armed'])


if __name__=='__main__':unittest.main()
