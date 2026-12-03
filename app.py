import json, logging, os, random, threading, time
from collections import deque
from flask import Flask, jsonify, request

try:
    from pymodbus.client import ModbusTcpClient
    MB_AVAILABLE = True
except Exception:  # pymodbus not installed: app still runs without Modbus
    MB_AVAILABLE = False
logging.getLogger("pymodbus").setLevel(logging.CRITICAL)

app = Flask(__name__)
LOCK = threading.Lock()
HIST = deque(maxlen=300)
SAMPLE = 2  # seconds between readings
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NP_FILE = os.path.join(BASE_DIR, "nameplate.json")
MB_FILE = os.path.join(BASE_DIR, "modbus.json")
STATE = {"fault": False, "n": 0, "temp": 72.0, "live": False}
NAMES = ["OK", "WARN", "ALARM"]

# ---- Nameplate (editable from the web UI, saved to nameplate.json) ----------
NP = {"kw": 30.0, "fla": 55.0, "sf": 1.0, "ins": "F", "support": "rigid"}

AMBIENT = 40.0  # IEC 60034-1 reference ambient, deg C
# Thermal class -> (permissible winding temp rise K at 40 C ambient, max winding temp C)
# Source: IEC 60034-1 / IEC 60085 (class B 80 K / 130 C, F 105 K / 155 C, H 125 K / 180 C)
INS = {"B": (80, 130), "F": (105, 155), "H": (125, 180)}
# ISO 20816-3 RMS velocity zone boundaries, mm/s: (A/B, B/C, C/D)
# Group 1 = above 300 kW, Group 2 = 15 to 300 kW
ISO = {("1", "rigid"): (2.3, 4.5, 7.1), ("1", "flexible"): (3.5, 7.1, 11.0),
       ("2", "rigid"): (1.4, 2.8, 4.5), ("2", "flexible"): (2.3, 4.5, 7.1)}
CURRENT_ALARM_FACTOR = 1.10  # engineering choice, NOT from a standard

LIM = {}    # {"current": [warn, alarm], "temp": [...], "vib": [...]}
BASIS = {}  # human-readable source of each limit

# ---- Modbus TCP input (editable from the web UI, saved to modbus.json) ------
# Holding registers, unsigned 16-bit. Value = raw register x scale.
MB = {"enabled": False, "host": "127.0.0.1", "port": 5020, "unit": 1,
      "regs": {"current": {"addr": 0, "scale": 0.01},
               "temp": {"addr": 1, "scale": 0.1},
               "vib": {"addr": 2, "scale": 0.01}}}
MB_STATE = {"ok": False, "err": ""}


def compute_limits(np):
    rise, tmax = INS[np["ins"]]
    grp = "1" if np["kw"] > 300 else "2"
    ab, bc, cd = ISO[(grp, np["support"])]
    ilim = np["fla"] * np["sf"]
    lim = {"current": [round(ilim, 1), round(ilim * CURRENT_ALARM_FACTOR, 1)],
           "temp": [AMBIENT + rise, tmax],
           "vib": [bc, cd]}
    pct = round((CURRENT_ALARM_FACTOR - 1) * 100)
    basis = {
        "current": "Current: warn at FLA x service factor (%.1f x %.2f = %.1f A, continuous limit); "
                   "alarm at +%d%% (%.1f A). The +%d%% is an engineering choice, not from a standard."
                   % (np["fla"], np["sf"], ilim, pct, ilim * CURRENT_ALARM_FACTOR, pct),
        "temp": "Temperature: class %s insulation. Warn at %d C ambient + %d K rise = %d C; "
                "alarm at the %d C thermal-class limit (IEC 60034-1 / IEC 60085). "
                "Assumes a winding sensor (RTD/PTC)."
                % (np["ins"], AMBIENT, rise, AMBIENT + rise, tmax),
        "vib": "Vibration: ISO 20816-3 Group %s, %s support. Warn at Zone B/C boundary (%.1f mm/s RMS), "
               "alarm at Zone C/D boundary (%.1f mm/s RMS)." % (grp, np["support"], bc, cd),
    }
    if np["kw"] < 15:
        basis["vib"] += " Note: under 15 kW is outside the scope of ISO 20816-3; Group 2 values used as a reference."
    return lim, basis


def apply_nameplate(np):
    global LIM, BASIS
    NP.update(np)
    LIM, BASIS = compute_limits(NP)


def load_nameplate():
    if os.path.exists(NP_FILE):
        try:
            with open(NP_FILE) as f:
                saved = json.load(f)
            if (saved.get("ins") in INS and saved.get("support") in ("rigid", "flexible")
                    and all(float(saved.get(k, 0)) > 0 for k in ("kw", "fla", "sf"))):
                apply_nameplate({"kw": float(saved["kw"]), "fla": float(saved["fla"]),
                                 "sf": float(saved["sf"]), "ins": saved["ins"],
                                 "support": saved["support"]})
                return
        except Exception:
            pass
    apply_nameplate(dict(NP))


def parse_modbus(j):
    """Validate a modbus config dict. Returns (config, error)."""
    try:
        cfg = {"enabled": bool(j.get("enabled", False)),
               "host": str(j["host"]).strip(),
               "port": int(j["port"]), "unit": int(j["unit"]), "regs": {}}
        for k in ("current", "temp", "vib"):
            cfg["regs"][k] = {"addr": int(j["regs"][k]["addr"]),
                              "scale": float(j["regs"][k]["scale"])}
    except (KeyError, ValueError, TypeError):
        return None, "Fill in all Modbus fields with numbers"
    if not cfg["host"]:
        return None, "Host is empty"
    if not 1 <= cfg["port"] <= 65535:
        return None, "Port must be 1 to 65535"
    if not 0 <= cfg["unit"] <= 247:
        return None, "Unit ID must be 0 to 247"
    for k, r in cfg["regs"].items():
        if not 0 <= r["addr"] <= 65535:
            return None, "Register address for %s must be 0 to 65535" % k
        if r["scale"] <= 0:
            return None, "Scale for %s must be above 0" % k
    return cfg, None


def load_modbus():
    if os.path.exists(MB_FILE):
        try:
            with open(MB_FILE) as f:
                cfg, err = parse_modbus(json.load(f))
            if cfg:
                MB.update(cfg)
        except Exception:
            pass


def level(v, warn, alarm):
    return 2 if v >= alarm else 1 if v >= warn else 0


def add(c, t, v):
    HIST.append({"ts": time.strftime("%H:%M:%S"),
                 "current": round(c, 2), "temp": round(t, 1), "vib": round(v, 2)})


def source_text():
    if MB["enabled"]:
        if not MB_AVAILABLE:
            return "Simulator (pymodbus not installed)"
        if MB_STATE["ok"]:
            return "Modbus %s:%d (connected)" % (MB["host"], MB["port"])
        return "Modbus %s:%d LOST, simulator running%s" % (
            MB["host"], MB["port"], " - " + MB_STATE["err"] if MB_STATE["err"] else "")
    return "HTTP API" if STATE["live"] else "Simulator"


def analyze():
    if not HIST:
        return {}
    last = HIST[-1]
    lv = {k: level(last[k], *LIM[k]) for k in ("current", "temp", "vib")}
    eta = None
    pts = [h["temp"] for h in list(HIST)[-30:]]
    if len(pts) >= 10:
        n = len(pts)
        mx, my = (n - 1) / 2, sum(pts) / n
        slope = sum((x - mx) * (y - my) for x, y in enumerate(pts)) / sum((x - mx) ** 2 for x in range(n))
        if slope > 0.05:
            eta = round(max(0, (LIM["temp"][1] - last["temp"]) / slope * SAMPLE / 60), 1)
    return {"latest": last,
            "levels": {k: NAMES[v] for k, v in lv.items()},
            "status": NAMES[max(lv.values())],
            "eta_min": eta,
            "limits": LIM,
            "source": source_text(),
            "series": list(HIST)[-60:]}


def simulate():
    while True:
        time.sleep(SAMPLE)
        with LOCK:
            if STATE["live"] or (MB["enabled"] and MB_AVAILABLE and MB_STATE["ok"]):
                continue
            f = STATE["fault"]
            STATE["n"] = STATE["n"] + 1 if f else 0
            n = STATE["n"]
            if f:
                STATE["temp"] += 0.8 + random.uniform(-0.2, 0.2)
            else:
                STATE["temp"] += (72 - STATE["temp"]) * 0.05 + random.uniform(-0.3, 0.3)
            add(NP["fla"] * 0.8 + 0.005 * NP["fla"] * n + random.uniform(-0.4, 0.4) * NP["fla"] / 20,
                STATE["temp"],
                2.0 + 0.05 * n + random.uniform(-0.2, 0.2))


def modbus_poll():
    """Read the three holding registers every SAMPLE seconds while enabled."""
    client, key = None, None
    while True:
        time.sleep(SAMPLE)
        with LOCK:
            cfg = json.loads(json.dumps(MB))
        if not cfg["enabled"] or not MB_AVAILABLE:
            if client:
                client.close()
                client, key = None, None
            with LOCK:
                MB_STATE["ok"], MB_STATE["err"] = False, ""
            continue
        try:
            if client is None or key != (cfg["host"], cfg["port"]):
                if client:
                    client.close()
                client = ModbusTcpClient(cfg["host"], port=cfg["port"], timeout=2, retries=1)
                key = (cfg["host"], cfg["port"])
            if not client.connected and not client.connect():
                raise IOError("cannot connect")
            vals = {}
            for name, r in cfg["regs"].items():
                rr = client.read_holding_registers(r["addr"], count=1, device_id=cfg["unit"])
                if rr.isError():
                    raise IOError("read error at register %d" % r["addr"])
                vals[name] = rr.registers[0] * r["scale"]
            with LOCK:
                add(vals["current"], vals["temp"], vals["vib"])
                MB_STATE["ok"], MB_STATE["err"] = True, ""
        except Exception as e:
            with LOCK:
                MB_STATE["ok"], MB_STATE["err"] = False, (str(e) or e.__class__.__name__)[:60]
            if client:
                client.close()


@app.route("/api/data")
def data():
    with LOCK:
        return jsonify(analyze())


@app.route("/api/config", methods=["GET", "POST"])
def config():
    if request.method == "POST":
        j = request.get_json(force=True)
        try:
            np = {"kw": float(j["kw"]), "fla": float(j["fla"]), "sf": float(j["sf"]),
                  "ins": str(j["ins"]).upper(), "support": str(j["support"]).lower()}
        except (KeyError, ValueError, TypeError):
            return jsonify(error="Fill in all fields with numbers"), 400
        if np["kw"] <= 0 or np["fla"] <= 0:
            return jsonify(error="kW and FLA must be above 0"), 400
        if not 1.0 <= np["sf"] <= 1.5:
            return jsonify(error="Service factor must be between 1.0 and 1.5"), 400
        if np["ins"] not in INS:
            return jsonify(error="Insulation class must be B, F or H"), 400
        if np["support"] not in ("rigid", "flexible"):
            return jsonify(error="Support must be rigid or flexible"), 400
        with LOCK:
            apply_nameplate(np)
            HIST.clear()
            STATE["temp"] = 72.0
            STATE["n"] = 0
            with open(NP_FILE, "w") as f:
                json.dump(NP, f, indent=2)
    with LOCK:
        return jsonify(nameplate=NP, limits=LIM, basis=BASIS)


@app.route("/api/modbus", methods=["GET", "POST"])
def modbus_cfg():
    if request.method == "POST":
        cfg, err = parse_modbus(request.get_json(force=True))
        if err:
            return jsonify(error=err), 400
        with LOCK:
            MB.update(cfg)
            MB_STATE["ok"], MB_STATE["err"] = False, ""
            HIST.clear()
            with open(MB_FILE, "w") as f:
                json.dump(MB, f, indent=2)
    with LOCK:
        return jsonify(modbus=MB, available=MB_AVAILABLE, source=source_text())


@app.route("/api/reading", methods=["POST"])
def reading():
    j = request.get_json(force=True)
    with LOCK:
        STATE["live"] = True
        add(float(j["current"]), float(j["temp"]), float(j["vib"]))
    return jsonify(ok=True)


@app.route("/api/fault", methods=["POST"])
def fault():
    with LOCK:
        STATE["fault"] = not STATE["fault"]
        STATE["live"] = False
        return jsonify(fault=STATE["fault"])


PAGE = """<!doctype html><html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Motor Monitor</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1"></script>
<style>
body{font-family:sans-serif;background:#111;color:#eee;margin:0;padding:12px}
.wrap{max-width:1300px;margin:0 auto}
h3{margin:4px 0 10px}
.row{display:flex;gap:8px;flex-wrap:wrap}
.card{flex:1;min-width:100px;background:#1e1e1e;border-radius:8px;padding:10px;text-align:center}
.v{font-size:1.6em;font-weight:bold}
.OK{color:#4caf50}.WARN{color:#ffb300}.ALARM{color:#f44336}
.bar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin:6px 0}
.bar p{margin:0}
.src{font-size:.8em;font-weight:normal;color:#999;margin-left:10px}
button{padding:10px 14px;border:0;border-radius:6px;background:#333;color:#eee;cursor:pointer}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:10px}
.box{position:relative;height:220px;background:#161616;border-radius:8px;padding:6px}
details{margin-top:12px;background:#1a1a1a;border-radius:8px;padding:10px}
summary{cursor:pointer;font-weight:bold}
.form{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:12px 0}
.form label{font-size:.8em;color:#aaa;display:block;margin-bottom:4px}
.form input,.form select{width:100%;box-sizing:border-box;padding:8px;border-radius:6px;border:1px solid #333;background:#222;color:#eee;font-size:1em}
.chk{display:flex;align-items:center;gap:8px}
.chk input{width:auto}
#basis{font-size:.85em;color:#bbb;padding-left:18px}
#basis li{margin-bottom:6px}
.msg{margin-left:10px;color:#aaa}
.note{font-size:.85em;color:#aaa}
</style></head><body><div class="wrap">
<h3>Motor Monitor <span id="st"></span><span class="src" id="src"></span></h3>
<div class="row">
<div class="card">Current (A)<div class="v" id="c"></div><small id="cs"></small></div>
<div class="card">Temp (C)<div class="v" id="t"></div><small id="ts"></small></div>
<div class="card">Vib (mm/s)<div class="v" id="v"></div><small id="vs"></small></div>
</div>
<div class="bar">
<p id="eta"></p>
<button onclick="fetch('/api/fault',{method:'POST'}).then(r=>r.json()).then(j=>this.textContent=j.fault?'Clear fault':'Inject fault')">Inject fault</button>
</div>
<div class="charts">
<div class="box"><canvas id="g1"></canvas></div>
<div class="box"><canvas id="g2"></canvas></div>
<div class="box"><canvas id="g3"></canvas></div>
</div>
<details>
<summary>Motor nameplate and alarm limits</summary>
<div class="form">
<div><label>Rated power (kW)</label><input id="np_kw" type="number" step="any"></div>
<div><label>Full-load current, FLA (A)</label><input id="np_fla" type="number" step="any"></div>
<div><label>Service factor (1.0 to 1.5)</label><input id="np_sf" type="number" step="0.05"></div>
<div><label>Insulation class</label><select id="np_ins"><option>B</option><option>F</option><option>H</option></select></div>
<div><label>Foundation</label><select id="np_sup"><option value="rigid">Rigid</option><option value="flexible">Flexible</option></select></div>
</div>
<button onclick="applyCfg()">Apply nameplate</button><span class="msg" id="cfgmsg"></span>
<p class="note">Applying clears the chart history so old readings are not judged against new limits.</p>
<ul id="basis"></ul>
</details>
<details>
<summary>Modbus TCP input</summary>
<p class="note">Reads holding registers (function 03, unsigned 16-bit). Value = register x scale. If the connection drops, the built-in simulator takes over until it returns.</p>
<div class="form">
<div class="chk"><input id="mb_en" type="checkbox"><label for="mb_en" style="margin:0">Enable Modbus</label></div>
<div><label>Host / IP</label><input id="mb_host" type="text"></div>
<div><label>Port</label><input id="mb_port" type="number"></div>
<div><label>Unit ID</label><input id="mb_unit" type="number"></div>
</div>
<div class="form">
<div><label>Current: register</label><input id="mb_ca" type="number"></div>
<div><label>Current: scale</label><input id="mb_cs" type="number" step="any"></div>
<div><label>Temp: register</label><input id="mb_ta" type="number"></div>
<div><label>Temp: scale</label><input id="mb_ts" type="number" step="any"></div>
<div><label>Vibration: register</label><input id="mb_va" type="number"></div>
<div><label>Vibration: scale</label><input id="mb_vs" type="number" step="any"></div>
</div>
<button onclick="applyMb()">Apply Modbus</button><span class="msg" id="mbmsg"></span>
</details>
</div>
<script>
Chart.defaults.color='#aaa';
Chart.defaults.borderColor='#2a2a2a';
function mk(id,label,color){
 const th=(n,c)=>({label:n,data:[],borderColor:c,borderDash:[6,4],borderWidth:1,pointRadius:0});
 return new Chart(document.getElementById(id),{type:'line',
  data:{labels:[],datasets:[
   {label:label,data:[],borderColor:color,borderWidth:2,pointRadius:0,tension:.3},
   th('Warn','#ffb300'),th('Alarm','#f44336')]},
  options:{animation:false,responsive:true,maintainAspectRatio:false,
   scales:{y:{beginAtZero:true},x:{ticks:{maxTicksLimit:6,maxRotation:0}}},
   plugins:{legend:{labels:{boxWidth:12}}}}})}
const ch={current:mk('g1','Current (A)','#42a5f5'),temp:mk('g2','Temp (C)','#ef5350'),vib:mk('g3','Vibration (mm/s)','#ab47bc')};
const $=id=>document.getElementById(id);
const g=id=>$(id).value;
function setv(k,id,sid,d){const e=$(id);e.textContent=d.latest[k];e.className='v '+d.levels[k];$(sid).textContent=d.levels[k]}
async function tick(){
 const d=await (await fetch('/api/data')).json(); if(!d.latest)return;
 setv('current','c','cs',d);setv('temp','t','ts',d);setv('vib','v','vs',d);
 const s=$('st');s.textContent=d.status;s.className=d.status;
 $('src').textContent='Source: '+d.source;
 $('eta').textContent=d.eta_min===null?'Trend: stable':'Temp rising: alarm in about '+d.eta_min+' min';
 const n=d.series.length, th=d.limits;
 for(const k in ch){
  const c=ch[k], ds=c.data.datasets;
  c.data.labels=d.series.map(x=>x.ts);
  ds[0].data=d.series.map(x=>x[k]);
  ds[1].data=Array(n).fill(th[k][0]);
  ds[2].data=Array(n).fill(th[k][1]);
  c.options.scales.y.suggestedMax=th[k][1]*1.1;
  c.update();
 }
}
function showBasis(j){$('basis').innerHTML=['current','temp','vib'].map(k=>'<li>'+j.basis[k]+'</li>').join('')}
async function loadCfg(){
 const j=await (await fetch('/api/config')).json(), p=j.nameplate;
 $('np_kw').value=p.kw;$('np_fla').value=p.fla;$('np_sf').value=p.sf;
 $('np_ins').value=p.ins;$('np_sup').value=p.support;
 showBasis(j);
}
async function applyCfg(){
 const body={kw:g('np_kw'),fla:g('np_fla'),sf:g('np_sf'),ins:g('np_ins'),support:g('np_sup')};
 const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const j=await r.json();
 if(!r.ok){$('cfgmsg').textContent='Error: '+j.error;return}
 $('cfgmsg').textContent='Applied';showBasis(j);
}
async function loadMb(){
 const j=await (await fetch('/api/modbus')).json(), m=j.modbus;
 $('mb_en').checked=m.enabled;$('mb_host').value=m.host;$('mb_port').value=m.port;$('mb_unit').value=m.unit;
 $('mb_ca').value=m.regs.current.addr;$('mb_cs').value=m.regs.current.scale;
 $('mb_ta').value=m.regs.temp.addr;$('mb_ts').value=m.regs.temp.scale;
 $('mb_va').value=m.regs.vib.addr;$('mb_vs').value=m.regs.vib.scale;
 if(!j.available)$('mbmsg').textContent='pymodbus is not installed: run pip install pymodbus';
}
async function applyMb(){
 const body={enabled:$('mb_en').checked,host:g('mb_host'),port:g('mb_port'),unit:g('mb_unit'),
  regs:{current:{addr:g('mb_ca'),scale:g('mb_cs')},temp:{addr:g('mb_ta'),scale:g('mb_ts')},vib:{addr:g('mb_va'),scale:g('mb_vs')}}};
 const r=await fetch('/api/modbus',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const j=await r.json();
 $('mbmsg').textContent=r.ok?'Applied. Watch the Source label at the top.':'Error: '+j.error;
}
setInterval(tick,2000);tick();loadCfg();loadMb();
</script></body></html>"""


@app.route("/")
def index():
    return PAGE


load_nameplate()
load_modbus()

if __name__ == "__main__":
    threading.Thread(target=simulate, daemon=True).start()
    threading.Thread(target=modbus_poll, daemon=True).start()
    app.run(host="0.0.0.0", port=5070)
