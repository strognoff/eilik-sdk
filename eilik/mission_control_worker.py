"""A one-shot consumer of the explicitly paired Quinn tailnet status feed.
No model, no bot RPC, no publication claim. The default dry-run never writes or controls the robot.
"""
from __future__ import annotations
import argparse,datetime as dt,ipaddress,json,os,pathlib,sqlite3,stat,time,urllib.parse,urllib.request
from zoneinfo import ZoneInfo
from eilik.mission_control import MissionControlClient,_valid_snapshot
HOME=pathlib.Path.home()
STATE=HOME/'.openclaw/state/eilik-mission-control/state.json'
WATCH=HOME/'.openclaw/workspace/state/eilik_watchdog.json'
DB=HOME/'.openclaw/state/openclaw.sqlite'
MAX_BYTES=16384
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None
def opener():return urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
def validate_url(url):
    p=urllib.parse.urlsplit(url)
    if p.scheme!='http' or p.username or p.password or p.port!=8795 or p.path!='/eilik-status' or p.query or p.fragment:raise ValueError('invalid private feed')
    addr=ipaddress.ip_address(p.hostname)
    if addr.version!=4 or addr not in ipaddress.ip_network('100.64.0.0/10') or str(addr)!=p.hostname:raise ValueError('invalid tailnet address')
    return url
def read_json(url,method='GET',data=None,timeout=3):
    req=urllib.request.Request(url,method=method,data=data,headers={'Content-Type':'application/json','Accept':'application/json'})
    with opener().open(req,timeout=timeout) as resp:
        if resp.status!=200 or resp.headers.get_content_type()!='application/json':raise ValueError('bad response')
        value=resp.read(MAX_BYTES+1)
        if len(value)>MAX_BYTES:raise ValueError('oversize')
        return json.loads(value)
def verified_ready(d,cron,now):
    try:
        v=dt.datetime.fromisoformat(d['last_device_verified_at'].replace('Z','+00:00')).timestamp()
        check=dt.datetime.fromisoformat(d['last_check_at'].replace('Z','+00:00')).timestamp()
        return d['last_action']=='device_verified' and d['consecutive_skips']==0 and 0<=now-v<=125 and 0<=v-check<=300 and not cron.get('runningAtMs') and cron.get('nextRunAtMs',0)>int(now*1000)+30000
    except (KeyError,TypeError,ValueError):return False
def local_ready(now):
    try:
        if WATCH.is_symlink() or not WATCH.is_file() or WATCH.stat().st_size>4096:return False
        d=json.loads(WATCH.read_text())
        c=sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True,timeout=.25)
        try:
            rows=c.execute("SELECT state_json FROM cron_jobs WHERE name='Eilik service watchdog' AND enabled=1").fetchall()
            return len(rows)==1 and verified_ready(d,json.loads(rows[0][0]),now)
        finally:c.close()
    except (OSError,sqlite3.Error,ValueError,TypeError):return False
class LocalTransport:
    def display_text(self,payload):
        # Never accept arbitrary action or remote endpoints. No motion.
        text=payload.get('text')
        labels=('Nova','Quinn','Rod','Jarvis')
        allowed={f'{b}: {s}' for b in labels for s in ('Needs attention','Recovered')}
        if text not in allowed or payload.get('hold_seconds')!=5 or payload.get('auto_idle') is not True:return False
        if not local_ready(time.time()):return False
        r=read_json('http://127.0.0.1:8765/display/text','POST',json.dumps(dict(payload,font_size=16)).encode(),timeout=20)
        return isinstance(r,dict) and r.get('status')=='ok' and r.get('acked')=='true' and r.get('text')==text
def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--url',required=True);p.add_argument('--apply',action='store_true');args=p.parse_args(argv)
    try:
        url=validate_url(args.url)
        snap=read_json(url)
        now=time.time(); hour=dt.datetime.now(ZoneInfo('Europe/London')).hour
        if not _valid_snapshot(snap,now):print('invalid_snapshot');return 2
        if not args.apply:
            print(json.dumps({'status':'dry_run','bots':len(snap['bots']),'events':len(snap['events']),'device_ready_recent':local_ready(now)}));return 0
        if not local_ready(now):print('device_unavailable');return 0
        result=MissionControlClient(LocalTransport(),STATE).process(snap,london_hour=hour)
        print(result);return 0
    except (OSError,ValueError,TypeError,sqlite3.Error):print('unavailable');return 0
if __name__=='__main__':raise SystemExit(main())
