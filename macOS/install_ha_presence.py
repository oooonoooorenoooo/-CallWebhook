#!/usr/bin/env python3
"""Install the Mac call presence lease and extend the existing Kino automation. No media or phone action is invoked."""
import argparse, contextlib, copy, datetime, io, json, os, re, shlex, stat, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError

HOST = "192.168.178.26"
KEY = Path.home()/".ssh/haos_ed25519"
ROOT = "/homeassistant/"
AUTO = ROOT + "automations.yaml"
PACKAGE = ROOT + "packages/mac_call_presence.yaml"
PHONE_HELPER = "input_boolean.iphone_call_active"
MAC = "input_boolean.mac_call_active"
FRITZ = "sensor.fritz_box_5690_pro_anrufmonitor_telefonbuch"
DUCK = "input_boolean.marantz_telefon_ducking_aktiv"
TIMER = "timer.mac_call_presence_watchdog"
SCRIPT = "script.mac_call_status_aktualisieren"
KINO_ID = "kino_telefon_lautstaerke_20261218"
WATCHDOG_ID = "mac_call_presence_watchdog_20261219"

def require(cond, msg):
    if not cond:
        raise RuntimeError(msg)

def walk(x):
    yield x
    if isinstance(x, dict):
        for v in x.values():
            yield from walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from walk(v)

def yaml_tag(x):
    t = getattr(x, "tag", None)
    return str(t) if t is not None and getattr(t, "suffix", None) is not None else None

def semantic(x):
    if isinstance(x, dict):
        return ("map", yaml_tag(x), [(semantic(k), semantic(v)) for k, v in x.items()])
    if isinstance(x, list):
        return ("seq", yaml_tag(x), [semantic(v) for v in x])
    if type(x).__name__ == "TaggedScalar":
        return ("tagged", str(x.tag), semantic(x.value))
    if isinstance(x, str):
        return ("str", str(x))
    if isinstance(x, bool):
        return ("bool", x)
    if isinstance(x, int):
        return ("int", int(x))
    if isinstance(x, float):
        return ("float", float(x))
    return x

@contextlib.contextmanager
def ssh_connection():
    with tempfile.TemporaryDirectory(prefix="ha-grundriss-", dir="/tmp") as tmp:
        sock = str(Path(tmp)/"agent.sock")
        env = os.environ.copy()
        env["SSH_AUTH_SOCK"] = sock
        env.pop("SSH_AGENT_PID", None)
        agent = subprocess.Popen(["/usr/bin/ssh-agent","-D","-a",sock],
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            until = time.monotonic() + 8
            ready = False
            while time.monotonic() < until and agent.poll() is None:
                try:
                    ready = stat.S_ISSOCK(os.stat(sock).st_mode)
                except FileNotFoundError:
                    ready = False
                if ready:
                    break
                time.sleep(.1)
            require(ready,"SSH-Agent konnte nicht gestartet werden.")
            subprocess.run(["/usr/bin/ssh-add",str(KEY)],env=env,check=True)
            print("SSH-Schlüssel entsperrt.")
            base = ["/usr/bin/ssh","-i",str(KEY),"-o","IdentitiesOnly=yes",
                    "-o","IdentityAgent="+sock,"-o","BatchMode=yes",
                    "-o","ControlMaster=no","-o","ControlPath=none",
                    "-o","ConnectTimeout=12","root@"+HOST]
            def remote(command, data=None):
                out = subprocess.run(base+[command],env=env,input=data,
                                     stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=240)
                if out.returncode:
                    raise RuntimeError("SSH: "+out.stderr.decode("utf-8","replace")[-1400:])
                return out.stdout
            yield remote
        finally:
            if agent.poll() is None:
                agent.terminate()
                try:
                    agent.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    agent.kill()
                    agent.wait()

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

class HA:
    def __init__(self):
        self.token = subprocess.check_output(["/usr/bin/security", "find-generic-password",
            "-s", "HomeAssistant-192.168.178.26", "-w"], text=True).strip()
        require(bool(self.token), "HA-Token im Mac-Schlüsselbund fehlt.")
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.api("/api/")
    def api(self, path, body=None):
        require(path.startswith("/api/"), "Unerwarteter API-Pfad.")
        req = Request("http://"+HOST+":8123"+path,
            headers={"Authorization":"Bearer "+self.token, "Content-Type":"application/json"},
            data=None if body is None else json.dumps(body).encode())
        try:
            with self.opener.open(req, timeout=90) as r:
                return json.load(r)
        except HTTPError as exc:
            raise RuntimeError("HA API: HTTP "+str(exc.code)+" (keine Zugangsdaten ausgegeben)") from None
    def states(self):
        return {s["entity_id"]:s for s in self.api("/api/states")}
    def action(self, domain, service, data=None):
        # Deliberately allow only configuration reloads and the one legacy phone automation.
        require((domain,service) in {("automation","reload"),("script","reload"),
                ("input_boolean","reload"),("timer","reload")}, "Aktion nicht zulässig.")
        return self.api("/api/services/"+domain+"/"+service, data or {})

def by_id(doc, id):
    found=[a for a in doc if isinstance(a,dict) and str(a.get("id"))==id]
    require(len(found)==1, "Automation nicht eindeutig: "+id)
    return found[0]

def read_optional(remote,path):
    q=shlex.quote(path)
    if remote("if [ -f "+q+" ]; then printf yes; else printf no; fi").strip()==b"yes":
        return remote("cat "+q)
    return None

def write_remote(remote,path,data):
    q=shlex.quote(path)
    if data is None:
        remote("rm -f "+q)
        return
    # Stage in the same directory and preserve prior file permissions.
    remote("set -eu; umask 077; p="+q+"; t=$(mktemp \"$p.tmp.XXXXXX\"); "
           "trap 'rm -f \"$t\"' EXIT HUP INT TERM; "
           "if [ -e \"$p\" ]; then cp -p \"$p\" \"$t\"; fi; "
           "cat > \"$t\"; mv -f \"$t\" \"$p\"",data)

def yaml_out(YAML,doc):
    y=YAML(); y.preserve_quotes=True; y.width=140; y.indent(mapping=2,sequence=4,offset=2)
    s=io.StringIO(); y.dump(doc,s)
    data=s.getvalue().encode()
    verify=YAML(); verify.preserve_quotes=True
    require(semantic(verify.load(data.decode()))==semantic(doc),"YAML-Rücklesetest fehlgeschlagen.")
    return data


def package_doc():
    return {
        'input_boolean': {'mac_call_active': {'name':'Mac Gespräch aktiv','icon':'mdi:phone-in-talk','initial':False}},
        'timer': {'mac_call_presence_watchdog': {'name':'Mac Gesprächsstatus Ablauf','duration':'00:01:30','restore':False}},
        'script': {'mac_call_status_aktualisieren': {
            'alias':'Mac Anrufstatus aktualisieren (authentifiziert)', 'mode':'queued','max':10,
            'sequence':[{'choose':[
                {'conditions':[{'condition':'template','value_template':'{{ expired | default(false) | bool }}'}],
                 'sequence':[{'if':[{'condition':'state','entity_id':TIMER,'state':'idle'}],
                              'then':[{'action':'input_boolean.turn_off','target':{'entity_id':MAC}}]}]},
                {'conditions':[{'condition':'template','value_template':'{{ active is defined and active is boolean and active }}'}],
                 'sequence':[{'action':'timer.start','target':{'entity_id':TIMER}},
                             {'action':'input_boolean.turn_on','target':{'entity_id':MAC}}]},
                {'conditions':[{'condition':'template','value_template':'{{ active is defined and active is boolean and not active }}'}],
                 'sequence':[{'action':'input_boolean.turn_off','target':{'entity_id':MAC}},
                             {'action':'timer.cancel','target':{'entity_id':TIMER}}]}
            ], 'default':[{'stop':'Nur boolescher Mac-Gesprächsstatus zulässig','error':True}]}]}},
        'automation':[{'id':WATCHDOG_ID,'alias':'Mac Anrufstatus – Ablaufwache','initial_state':True,'mode':'queued',
            'triggers':[{'trigger':'event','event_type':'timer.finished','event_data':{'entity_id':TIMER}}],
            'actions':[{'action':SCRIPT,'data':{'expired':True}}]}]
    }

def patch_automation(doc):
    a=by_id(doc,KINO_ID)
    require(a.get('alias')=='Kino Telefon Lautstaerke' and a.get('mode')=='queued','Kino-Automation weicht vom geprüften Stand ab.')
    t=a.get('triggers',[])
    choose=a.get('actions',[{}])[0].get('choose',[])
    require(len(choose)==3 and len(a.get('actions',[]))==1,'Unerwartete Kino-Zweige.')
    start,end,avr=(c['conditions'] for c in choose)
    def trigger_ids(c):
        require(c[0].get('condition')=='trigger' and isinstance(c[0].get('id'),list),'Triggerbedingungen weichen ab.')
        return c[0]['id']
    sids,eids=trigger_ids(start),trigger_ids(end)
    ors=[v for v in start if v.get('condition')=='or']
    require(len(ors)==1,'Bisheriger iPhone-Anwesenheitsfilter fehlt.')
    other=ors[0]['conditions']
    require({'condition':'trigger','id':'telefon_start'} in other and any(v.get('condition')=='and' and {'condition':'state','entity_id':'person.reno','state':'home'} in v.get('conditions',[]) for v in other),'Bestehende Anwesenheitsbedingung nicht eindeutig.')
    require(all({'condition':'state','entity_id':entity,'state':state} in end for entity,state in [(PHONE_HELPER,'off'),(FRITZ,'idle'),(DUCK,'on')]),'Bisherige Schutzbedingungen fehlen.')
    new_t=[{'trigger':'state','entity_id':MAC,'to':'on','id':'mac_telefon_start'}, {'trigger':'state','entity_id':MAC,'to':'off','id':'mac_telefon_ende'}]
    old_ids={v.get('id') for v in t}
    require({'telefon_start','telefon_ende','iphone_telefon_start','iphone_telefon_ende','avr_aus'}<=old_ids,'Bisherige Trigger fehlen.')
    require({'telefon_start','iphone_telefon_start'}<=set(sids) and {'telefon_ende','iphone_telefon_ende'}<=set(eids),'Trigger-Zweige weichen ab.')
    for trig in new_t:
        if trig['id'] not in old_ids:t.append(trig)
        else: require(trig in t,'Mac-Trigger bereits anders definiert.')
    if 'mac_telefon_start' not in sids:sids.append('mac_telefon_start')
    if 'mac_telefon_ende' not in eids:eids.append('mac_telefon_ende')
    cond={'condition':'trigger','id':'mac_telefon_start'}
    if cond not in other:other.append(cond)
    cond={'condition':'state','entity_id':MAC,'state':'off'}
    if cond not in end:end.append(cond)
    return doc


def idle(ha,seconds=120):
    deadline=time.monotonic()+seconds
    last=0
    while True:
        s=ha.states()
        require(s.get(PHONE_HELPER,{}).get('state')=='off' and s.get(FRITZ,{}).get('state')=='idle' and s.get(DUCK,{}).get('state')=='off' and s.get(MAC,{'state':'off'}).get('state')=='off','Telefon aktiv oder Status unklar. Keine Änderungen durchgeführt bzw. Rückladen später prüfen.')
        busy=[k for k,v in s.items() if k.startswith(('automation.','script.')) and int(v.get('attributes',{}).get('current',0) or 0)>0]
        if not busy:return s
        require(time.monotonic()<deadline,'Kein freies Neulade-Zeitfenster. Später erneut ausführen.')
        if time.monotonic()-last>10:
            print('Warte auf reguläres Ende:', ', '.join(busy[:6]),flush=True);last=time.monotonic()
        time.sleep(1)


def main():
    from ruamel.yaml import YAML
    ha=HA();print('Home Assistant erreichbar; Schlüsselbundtoken geladen.')
    with ssh_connection() as remote:
        old_auto=read_optional(remote,AUTO);old_pkg=read_optional(remote,PACKAGE)
        require(old_auto is not None,'automations.yaml fehlt.')
        y=YAML();y.preserve_quotes=True
        cfg=y.load(remote('cat /homeassistant/configuration.yaml').decode())
        pkg=cfg.get('homeassistant',{}).get('packages')
        require(str(getattr(pkg,'tag',''))=='!include_dir_named' and str(getattr(pkg,'value',pkg))=='packages','Package-Import nicht eindeutig bestätigt.')
        doc=y.load(old_auto.decode()); new_auto=yaml_out(YAML,patch_automation(doc)); new_pkg=yaml_out(YAML,package_doc())
        if old_pkg is not None:require(yaml_out(YAML,y.load(old_pkg.decode()))==new_pkg,'Vorhandenes Mac-Package weicht ab.')
        states=idle(ha)
        if old_pkg is None:require(not any(k in states for k in (MAC,TIMER,SCRIPT)),'Eine Mac-Helfer-ID ist bereits belegt.')
        require(any(k.startswith('timer.') for k in states),'Timer-Integration nicht bereits geladen; kein ungeplanter HA-Neustart.')
        existing=by_id(y.load(old_auto.decode()),KINO_ID)
        kino_entities=[k for k,v in states.items() if k.startswith('automation.') and str(v.get('attributes',{}).get('id'))==KINO_ID]
        require(len(kino_entities)==1 and states[kino_entities[0]]['state']=='on','Kino-Telefon-Automation nicht aktiv/eindeutig.')
        if old_pkg is not None and semantic(existing)==semantic(by_id(doc,KINO_ID)) and all(k in states for k in (MAC,TIMER,SCRIPT)):
            print('Bereits eingerichtet. Keine Änderungen.');return
        backup=Path.home()/'.ha-backups'/('mac-call-presence-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
        backup.mkdir(mode=0o700,parents=True,exist_ok=False)
        originals={AUTO:old_auto,PACKAGE:old_pkg};updated={AUTO:new_auto,PACKAGE:new_pkg}
        for path, data in originals.items():
            if data is not None:
                f=backup/Path(path).name;f.write_bytes(data);f.chmod(0o600)
        print('Sicherung:',backup)
        print('Nur Mac-Helfer, 90-s-Timer, authentifiziertes Statusskript und Kino-Telefon-Trigger werden ergänzt.')
        require(input('Einrichten? (j/N) ').strip().lower()=='j','Nicht bestätigt.')
        remote('ha core check');idle(ha)
        for p,data in originals.items():require(read_optional(remote,p)==data,'Zwischenzeitliche Dateiänderung: '+p)
        done=[];reloads=[]
        try:
            for p,data in updated.items():
                write_remote(remote,p,data);done.append(p)
                require(read_optional(remote,p)==data,'Rücklesefehler: '+p)
            remote('ha core check')
            for domain in ('input_boolean','timer','script','automation'):
                idle(ha);reloads.append(domain);ha.action(domain,'reload')
            until=time.monotonic()+25
            while time.monotonic()<until:
                states=ha.states()
                watchdog=[v for k,v in states.items() if k.startswith('automation.') and str(v.get('attributes',{}).get('id'))==WATCHDOG_ID and v.get('state')=='on']
                if states.get(MAC,{}).get('state')=='off' and states.get(TIMER,{}).get('state')=='idle' and states.get(SCRIPT,{}).get('state')=='off' and states.get(kino_entities[0],{}).get('state')=='on' and watchdog:break
                time.sleep(1)
            else:raise RuntimeError('Abschlussprüfung nicht bestanden.')
        except Exception:
            print('Fehler – sichere Originaldateien zurück. Kein Neustart.')
            for p in reversed(done):
                if read_optional(remote,p)==updated[p]:write_remote(remote,p,originals[p])
                else:print('Extern geänderte Datei unverändert, Sicherung beachten:',p)
            try:
                remote('ha core check')
                for domain in reloads:idle(ha);ha.action(domain,'reload')
            except Exception:print('Rückladen nicht bestätigt, Sicherung prüfen:',backup)
            raise
        print(MAC,'= off');print(TIMER,'= idle');print(SCRIPT,'= bereit')
        print('Kino-Telefon-Automation: aktiv. iPhone und FRITZ unverändert.')
        print('Keine Lautstärke geändert, kein Anruf ausgelöst, kein HA-Neustart.')

if __name__=='__main__':
    try:main()
    except Exception as exc:raise SystemExit('ABBRUCH: '+str(exc))
