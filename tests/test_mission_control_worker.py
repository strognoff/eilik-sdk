import datetime as dt,json,pytest
from eilik.mission_control_worker import validate_url,verified_ready,LocalTransport,main
NOW=1798644000
def state(t=NOW):
 return {'last_device_verified_at':dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat(),'last_check_at':dt.datetime.fromtimestamp(t-4,dt.timezone.utc).isoformat(),'last_action':'device_verified','consecutive_skips':0}
@pytest.mark.parametrize('url',['https://100.64.0.2:8795/eilik-status','http://127.0.0.1:8795/eilik-status','http://100.64.0.2:8795/eilik-status?token=x','http://user@100.64.0.2:8795/eilik-status','http://100.64.0.2:8795/other','http://100.64.0.2:80/eilik-status'])
def test_reject_bad_feed(url):
 with pytest.raises(ValueError):validate_url(url)
def test_exact_feed():assert validate_url('http://100.64.0.2:8795/eilik-status')=='http://100.64.0.2:8795/eilik-status'
def test_actual_fresh_gate():
 c={'runningAtMs':None,'nextRunAtMs':int((NOW+60)*1000)}
 assert verified_ready(state(),c,NOW)
 assert not verified_ready(state(NOW-126),c,NOW)
 assert not verified_ready({**state(),'last_action':'bridge_failed'},c,NOW)
 assert not verified_ready(state(),{**c,'runningAtMs':1000},NOW)
 assert not verified_ready(state(),{**c,'nextRunAtMs':int((NOW+10)*1000)},NOW)
def test_transport_fixed_phrase_and_no_action_when_unavailable(monkeypatch):
 import eilik.mission_control_worker as m
 monkeypatch.setattr(m,'local_ready',lambda now:False)
 monkeypatch.setattr(m,'read_json',lambda *a,**k:pytest.fail('no real transport'))
 assert not LocalTransport().display_text({'text':'Nova: Needs attention','hold_seconds':5,'auto_idle':True})
 assert not LocalTransport().display_text({'text':'raw private title','hold_seconds':5,'auto_idle':True})
def test_native_ack_exact(monkeypatch):
 import eilik.mission_control_worker as m
 monkeypatch.setattr(m,'local_ready',lambda now:True)
 calls=[]
 def fake(url,method,data,timeout):
  calls.append((url,method,json.loads(data)))
  return {'status':'ok','acked':'true','text':'Rod: Recovered'}
 monkeypatch.setattr(m,'read_json',fake)
 assert LocalTransport().display_text({'text':'Rod: Recovered','hold_seconds':5,'auto_idle':True})
 assert calls[0][0]=='http://127.0.0.1:8765/display/text'
