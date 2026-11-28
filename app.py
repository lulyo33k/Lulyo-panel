#!/usr/bin/env python3
"""
Panneau maison pour gérer des apps Python / bots Discord.
Lancer :  pip install flask psutil  &&  python app.py   ->  http://localhost:8080
Premier lancement : crée ton compte administrateur sur la page de connexion.
"""
import codecs, getpass, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, threading, time
from pathlib import Path
import collections, platform, secrets
from flask import Flask, Response, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

ROOT = Path(__file__).parent.resolve()
APPS = ROOT / "apps"
APPS.mkdir(exist_ok=True)
IS_WIN = os.name == "nt"
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
ENTRY_GUESS = ["main.py", "bot.py", "app.py", "index.py", "run.py"]

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024
procs = {}  # name -> {"state","proc","stop","thread"}


# ---------- sécurité / utilitaires ----------


def app_dir(name):
    if not NAME_RE.match(name or ""):
        raise ValueError("Nom invalide")
    d = APPS / name
    if not d.is_dir():
        raise FileNotFoundError("App introuvable")
    return d


def safe(name, rel=""):
    base = app_dir(name).resolve()
    p = (base / (rel or "").lstrip("/\\")).resolve()
    if p != base and base not in p.parents:
        raise ValueError("Chemin interdit")
    if p != base and p.relative_to(base).parts[0] == "venv":
        raise ValueError("Dossier venv protégé")
    return p


def venv_py(d):
    return d / "venv" / ("Scripts/python.exe" if IS_WIN else "bin/python")


def cfg(d):
    f = d / ".panel.json"
    return json.loads(f.read_text()) if f.exists() else {"entry": "main.py"}


def save_cfg(d, **changes):
    c = cfg(d)
    c.update(changes)
    (d / ".panel.json").write_text(json.dumps(c))


URL_RE = re.compile(r"^https?://[^\s<>\"']{1,200}$")


def status(name):
    return procs.get(name, {}).get("state", "stopped")


@app.errorhandler(Exception)
def err(e):
    code = 404 if isinstance(e, FileNotFoundError) else 400
    return jsonify(error=str(e)), code


# ---------- process ----------
def kill_tree(proc):
    if not proc or proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass


def run_app(name, info):
    d = app_dir(name)
    log = open(d / "app.log", "wb", buffering=0)
    say = lambda t: log.write(f"[panel] {t}\n".encode())
    popen = dict(cwd=d, stdout=log, stderr=subprocess.STDOUT)
    if not IS_WIN:
        popen["start_new_session"] = True
    try:
        py = venv_py(d)
        if not py.exists():
            say("Création de l'environnement virtuel…")
            subprocess.run([sys.executable, "-m", "venv", str(d / "venv")], check=True, stdout=log, stderr=log)
        req = d / "requirements.txt"
        if req.exists():
            h = hashlib.md5(req.read_bytes()).hexdigest()
            marker = d / ".reqhash"
            if not marker.exists() or marker.read_text() != h:
                info["state"] = "installing"
                say("Installation des dépendances…")
                p = subprocess.Popen([str(py), "-m", "pip", "install", "-r", "requirements.txt"], **popen)
                info["proc"] = p
                if p.wait() != 0:
                    say("Échec de l'installation." if not info["stop"] else "Arrêté.")
                    return
                marker.write_text(h)
        if info["stop"]:
            return
        entry = cfg(d).get("entry", "main.py")
        if not (d / entry).exists():
            entry = next((e for e in ENTRY_GUESS if (d / e).exists()), None)
            if not entry:
                say("Aucun fichier de démarrage trouvé (main.py, bot.py…). Ajoute tes fichiers.")
                return
        say(f"Lancement de {entry}")
        p = subprocess.Popen([str(py), "-u", entry], stdin=subprocess.PIPE, **popen)
        info["proc"], info["state"] = p, "running"
        code = p.wait()
        say(f"Processus terminé (code {code})")
    except Exception as e:
        say(f"Erreur : {e}")
    finally:
        info["state"], info["proc"] = "stopped", None
        log.close()


def start(name):
    if status(name) != "stopped":
        return
    info = {"state": "starting", "proc": None, "stop": False}
    t = threading.Thread(target=run_app, args=(name, info), daemon=True)
    info["thread"] = t
    procs[name] = info
    t.start()


def stop(name):
    info = procs.get(name)
    if not info or info["state"] == "stopped":
        return
    info["stop"] = True
    kill_tree(info.get("proc"))
    info["thread"].join(15)


# ---------- API apps ----------
@app.get("/api/apps")
def list_apps():
    out = []
    u = cur_user()
    for d in sorted(p for p in APPS.iterdir() if p.is_dir() and (u["role"] == "admin" or p.name in u["apps"])):
        c = cfg(d)
        out.append({"name": d.name, "status": status(d.name), "entry": c.get("entry", "main.py"),
                    "url": c.get("url", ""), "autostart": bool(c.get("autostart"))})
    return jsonify(out)


@app.post("/api/apps")
def create_app():
    name = (request.json or {}).get("name", "").strip()
    if not NAME_RE.match(name):
        raise ValueError("Nom invalide (lettres, chiffres, - et _ seulement)")
    d = APPS / name
    if d.exists():
        raise ValueError("Cette app existe déjà")
    d.mkdir()
    subprocess.run([sys.executable, "-m", "venv", str(d / "venv")], check=True)
    grant_owner(name)
    return jsonify(ok=True)


@app.delete("/api/apps/<name>")
def delete_app(name):
    d = app_dir(name)
    stop(name)
    procs.pop(name, None)
    for k in [k for k in terms if k[0] == name]:
        t = terms.pop(k)
        if t.proc:
            kill_tree(t.proc)
    purge_app(name)
    shutil.rmtree(d, ignore_errors=True)
    return jsonify(ok=True)


@app.post("/api/apps/<name>/<action>")
def control(name, action):
    app_dir(name)
    if action == "start":
        start(name)
    elif action == "stop":
        stop(name)
    elif action == "restart":
        stop(name)
        start(name)
    else:
        raise ValueError("Action inconnue")
    return jsonify(ok=True, status=status(name))


@app.get("/api/apps/<name>/info")
def info(name):
    d = app_dir(name)
    c = cfg(d)
    return jsonify(name=name, status=status(name), entry=c.get("entry", "main.py"),
                   url=c.get("url", ""), autostart=bool(c.get("autostart")))


@app.put("/api/apps/<name>/config")
def set_cfg(name):
    d = app_dir(name)
    j = request.json or {}
    ch = {}
    if "entry" in j:
        ch["entry"] = str(j["entry"]).strip() or "main.py"
    if "url" in j:
        u = str(j["url"]).strip()
        if u and not URL_RE.match(u):
            raise ValueError("URL invalide (ex : http://192.168.1.1:8080)")
        ch["url"] = u
    if "autostart" in j:
        ch["autostart"] = bool(j["autostart"])
    save_cfg(d, **ch)
    return jsonify(ok=True, **ch)


@app.get("/api/apps/<name>/logs")
def logs(name):
    f = app_dir(name) / "app.log"
    off = int(request.args.get("offset", 0))
    if not f.exists():
        return jsonify(text="", offset=0, reset=off > 0, status=status(name), stat=app_stats.get(name))
    size = f.stat().st_size
    reset = off > size
    if reset:
        off = 0
    with open(f, "rb") as fh:
        fh.seek(off)
        data = fh.read(200_000)
    return jsonify(text=data.decode("utf-8", "replace"), offset=off + len(data), reset=reset, status=status(name), stat=app_stats.get(name))


@app.post("/api/apps/<name>/stdin")
def stdin(name):
    p = procs.get(name, {}).get("proc")
    if not p or p.poll() is not None or not p.stdin or status(name) != "running":
        raise ValueError("L'app ne tourne pas")
    p.stdin.write(((request.json or {}).get("text", "") + "\n").encode())
    p.stdin.flush()
    return jsonify(ok=True)


# ---------- API fichiers ----------
@app.get("/api/apps/<name>/files")
def files(name):
    p = safe(name, request.args.get("path", ""))
    items = []
    for c in sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name.lower())):
        if c.name in ("venv", "__pycache__", "app.log", ".panel.json", ".reqhash") and p == app_dir(name):
            continue
        if c.name == "__pycache__":
            continue
        items.append({"name": c.name, "dir": c.is_dir(), "size": c.stat().st_size if c.is_file() else 0})
    return jsonify(items)


@app.post("/api/apps/<name>/upload")
def upload(name):
    base = safe(name, request.form.get("path", ""))
    paths = request.form.getlist("paths")
    for f, rel in zip(request.files.getlist("files"), paths):
        dest = safe(name, str(base.relative_to(app_dir(name).resolve()) / rel))
        dest.parent.mkdir(parents=True, exist_ok=True)
        f.save(dest)
    return jsonify(ok=True)


@app.get("/api/apps/<name>/file")
def read_file(name):
    p = safe(name, request.args.get("path", ""))
    if p.stat().st_size > 2_000_000:
        raise ValueError("Fichier trop gros pour l'éditeur")
    return jsonify(content=p.read_text("utf-8", "replace"))


@app.put("/api/apps/<name>/file")
def write_file(name):
    j = request.json
    safe(name, j["path"]).write_text(j["content"], "utf-8")
    return jsonify(ok=True)


@app.delete("/api/apps/<name>/file")
def del_file(name):
    p = safe(name, request.args.get("path", ""))
    if p == app_dir(name).resolve():
        raise ValueError("Interdit")
    shutil.rmtree(p) if p.is_dir() else p.unlink()
    return jsonify(ok=True)


@app.post("/api/apps/<name>/mkdir")
def mkdir(name):
    safe(name, request.json["path"]).mkdir(parents=True, exist_ok=True)
    return jsonify(ok=True)


# ---------- Comptes, sessions, monitoring ----------
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB, EV, KEY = DATA / "users.json", DATA / "events.jsonl", DATA / "secret.key"
lock = threading.RLock()
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
fails = {}
if not KEY.exists():
    KEY.write_text(secrets.token_hex(32))
app.secret_key = KEY.read_text().strip()
app.config.update(SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=7 * 86400)


def load():
    return json.loads(DB.read_text("utf-8")) if DB.exists() else {"open_signup": False, "users": {}}


def save(d):
    DB.write_text(json.dumps(d, indent=1), "utf-8")


def log(t, user="", detail=""):
    e = {"t": round(time.time(), 1), "type": t, "user": user, "ip": request.remote_addr or "",
         "ua": (request.headers.get("User-Agent") or "")[:200], "detail": detail}
    with lock, open(EV, "a", encoding="utf-8") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")


def cur_user():
    n = session.get("u")
    if not n:
        return None
    u = load()["users"].get(n)
    if not u:
        session.clear()
        return None
    return {"name": n, "role": u["role"], "apps": [a for a in u["apps"] if (APPS / a).is_dir()], "owned": u.get("owned", [])}


def purge_app(name):
    with lock:
        d = load()
        for u in d["users"].values():
            if name in u["apps"]:
                u["apps"].remove(name)
            if name in u.get("owned", []):
                u["owned"].remove(name)
        save(d)


def check_new(name, pw, d):
    if not USER_RE.match(name):
        raise ValueError("Nom invalide (3-32 caractères : lettres, chiffres, . _ -)")
    if name in d["users"]:
        raise ValueError("Ce nom est déjà pris")
    if len(pw) < 6:
        raise ValueError("Mot de passe trop court (6 caractères minimum)")


def grant_owner(name):
    """Un sous-utilisateur qui crée une app y a accès et en est propriétaire."""
    u = cur_user()
    if u and u["role"] != "admin":
        with lock:
            d = load()
            rec = d["users"][u["name"]]
            rec["apps"].append(name)
            rec.setdefault("owned", []).append(name)
            save(d)


PUBLIC = {"/api/me", "/api/login", "/api/register", "/api/logout"}


@app.before_request
def guard():
    p = request.path
    if not p.startswith("/api/") or p in PUBLIC:
        return
    u = cur_user()
    if not u:
        return jsonify(error="Non connecté"), 401
    if u["role"] == "admin":
        return
    m = re.match(r"^/api/apps/([^/]+)", p)
    if m:
        if request.method == "DELETE" and p == f"/api/apps/{m.group(1)}" and m.group(1) not in u["owned"]:
            return jsonify(error="Tu ne peux supprimer que tes propres apps"), 403
        if m.group(1) not in u["apps"]:
            return jsonify(error="Accès refusé à cette app"), 403
    elif p != "/api/apps":
        return jsonify(error="Réservé à l'administrateur"), 403


@app.get("/api/me")
def me():
    u, d = cur_user(), load()
    return jsonify(user=u and u["name"], role=u and u["role"], apps=u["apps"] if u else [], owned=u["owned"] if u else [],
                   setup=not d["users"], open_signup=d["open_signup"])


@app.post("/api/login")
def login():
    j = request.json or {}
    name, ip, now = str(j.get("username", "")).strip()[:32], request.remote_addr, time.time()
    fails[ip] = [t for t in fails.get(ip, []) if now - t < 600]
    if len(fails[ip]) >= 5:
        log("blocked", name, "Trop d'échecs, bloqué 10 min")
        return jsonify(error="Trop de tentatives, réessaie dans quelques minutes"), 429
    u = load()["users"].get(name)
    if not u or not check_password_hash(u["hash"], str(j.get("password", ""))):
        fails[ip].append(now)
        log("login_fail", name, "Identifiants incorrects")
        return jsonify(error="Identifiants incorrects"), 401
    fails.pop(ip, None)
    session.permanent = True
    session["u"] = name
    with lock:
        d = load()
        d["users"][name]["last_login"] = now
        save(d)
    log("login", name)
    return jsonify(ok=True)


@app.post("/api/register")
def register():
    j = request.json or {}
    name, pw = str(j.get("username", "")).strip(), str(j.get("password", ""))
    with lock:
        d = load()
        first = not d["users"]
        if not first and not d["open_signup"]:
            return jsonify(error="Les inscriptions sont fermées"), 403
        check_new(name, pw, d)
        d["users"][name] = {"hash": generate_password_hash(pw), "role": "admin" if first else "sub",
                            "apps": [], "created": time.time(), "last_login": time.time()}
        save(d)
    log("signup", name, "Premier compte (admin)" if first else "Inscription publique")
    session.permanent = True
    session["u"] = name
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    u = cur_user()
    if u:
        log("logout", u["name"])
    session.clear()
    return jsonify(ok=True)


def pub(n, u):
    return {"name": n, "role": u["role"], "apps": u["apps"], "last_login": u.get("last_login")}


@app.get("/api/users")
def users():
    d = load()
    return jsonify(users=[pub(n, u) for n, u in d["users"].items()], open_signup=d["open_signup"])


@app.post("/api/users")
def add_user():
    j = request.json or {}
    name = str(j.get("username", "")).strip()
    with lock:
        d = load()
        check_new(name, str(j.get("password", "")), d)
        apps = [a for a in j.get("apps", []) if NAME_RE.match(a) and (APPS / a).is_dir()]
        d["users"][name] = {"hash": generate_password_hash(j["password"]), "role": "sub", "apps": apps, "created": time.time()}
        save(d)
    log("user_create", cur_user()["name"], f"{name} → {', '.join(apps) or 'aucune app'}")
    return jsonify(ok=True)


@app.put("/api/users/<name>")
def edit_user(name):
    j = request.json or {}
    with lock:
        d = load()
        u = d["users"].get(name)
        if not u:
            raise FileNotFoundError("Utilisateur introuvable")
        if u["role"] == "admin":
            raise ValueError("Le compte admin ne se modifie pas ici")
        if "apps" in j:
            u["apps"] = [a for a in j["apps"] if NAME_RE.match(a) and (APPS / a).is_dir()]
        if j.get("password"):
            if len(j["password"]) < 6:
                raise ValueError("Mot de passe trop court (6 caractères minimum)")
            u["hash"] = generate_password_hash(j["password"])
        save(d)
    return jsonify(ok=True)


@app.delete("/api/users/<name>")
def del_user(name):
    with lock:
        d = load()
        if name not in d["users"] or d["users"][name]["role"] == "admin":
            raise ValueError("Suppression impossible")
        del d["users"][name]
        save(d)
    log("user_delete", cur_user()["name"], name)
    return jsonify(ok=True)


@app.put("/api/settings")
def settings():
    with lock:
        d = load()
        d["open_signup"] = bool((request.json or {}).get("open_signup"))
        save(d)
    return jsonify(ok=True)


@app.get("/api/events")
def events():
    ev = []
    if EV.exists():
        for line in EV.read_text("utf-8").splitlines():
            try:
                ev.append(json.loads(line))
            except ValueError:
                pass
    now = time.time()
    day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t))
    days = [day(now - i * 86400) for i in range(6, -1, -1)]
    agg = {d: {"d": d, "login": 0, "fail": 0, "signup": 0} for d in days}
    cnt = {"login": 0, "fail": 0, "signup": 0}
    for e in ev:
        k = {"login": "login", "login_fail": "fail", "signup": "signup"}.get(e["type"])
        if not k:
            continue
        if day(e["t"]) in agg:
            agg[day(e["t"])][k] += 1
        if now - e["t"] < 86400:
            cnt[k] += 1
    cnt["users"] = len(load()["users"])
    types = [t for t in request.args.get("type", "").split(",") if t]
    if types:
        ev = [e for e in ev if e["type"] in types]
    return jsonify(events=ev[::-1][:300], stats=cnt, days=[agg[d] for d in days])


@app.post("/api/apps/<name>/newfile")
def newfile(name):
    p = safe(name, (request.json or {}).get("path", ""))
    if p.exists():
        raise ValueError("Ce fichier existe déjà")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    return jsonify(ok=True)


# ---------- Monitoring du serveur (psutil) ----------
try:
    import psutil
except ImportError:
    psutil = None
hist = collections.deque(maxlen=150)  # ~5 min, 1 point / 2 s
app_stats, _pc = {}, {}


def _proc(pid):
    if pid not in _pc:
        _pc[pid] = psutil.Process(pid)
    return _pc[pid]


def sampler():
    global app_stats
    ncpu = psutil.cpu_count() or 1
    psutil.cpu_percent(None)
    psutil.cpu_percent(None, percpu=True)
    last, lt = psutil.net_io_counters(), time.time()
    while True:
        time.sleep(2)
        try:
            now, n = time.time(), psutil.net_io_counters()
            dt = max(now - lt, 0.1)
            hist.append({"cpu": psutil.cpu_percent(None), "ram": psutil.virtual_memory().percent,
                         "rx": (n.bytes_recv - last.bytes_recv) / dt, "tx": (n.bytes_sent - last.bytes_sent) / dt})
            last, lt = n, now
            stats, seen = {}, set()
            for name, info in list(procs.items()):
                p = info.get("proc")
                if not p or p.poll() is not None or info["state"] != "running":
                    continue
                try:
                    root = _proc(p.pid)
                    cpu = rss = 0
                    for q in [root] + root.children(recursive=True):
                        q = _proc(q.pid)
                        seen.add(q.pid)
                        cpu += q.cpu_percent(None)
                        rss += q.memory_info().rss
                    stats[name] = {"pid": p.pid, "cpu": round(cpu / ncpu, 1), "rss": rss, "age": now - root.create_time()}
                except psutil.Error:
                    pass
            for pid in [k for k in _pc if k not in seen]:
                del _pc[pid]
            app_stats = stats
        except Exception:
            pass


def cpu_temp():
    try:
        for v in (psutil.sensors_temperatures() or {}).values():
            if v:
                return max(x.current for x in v)
    except Exception:
        pass


@app.get("/api/system")
def system():
    if not psutil:
        raise ValueError("Module psutil manquant : pip install psutil")
    vm, du, h = psutil.virtual_memory(), psutil.disk_usage(str(ROOT)), list(hist)
    return jsonify(
        cpu=h[-1]["cpu"] if h else 0, cores=psutil.cpu_count(), cores_pct=psutil.cpu_percent(None, percpu=True),
        ram={"percent": vm.percent, "used": vm.total - vm.available, "total": vm.total},
        disk={"percent": du.percent, "used": du.used, "total": du.total}, temp=cpu_temp(),
        load=list(os.getloadavg()) if hasattr(os, "getloadavg") else None,
        uptime=time.time() - psutil.boot_time(), node=platform.node(), os=f"{platform.system()} {platform.release()}",
        hist={k: [round(x[k], 1) for x in h] for k in ("cpu", "ram", "rx", "tx")},
        apps=[{"name": n, **s} for n, s in app_stats.items()])


if psutil:
    threading.Thread(target=sampler, daemon=True).start()


# ---------- Démarrage automatique (systemd) ----------
# Le panneau est installé comme service systemd ; au boot il relance
# lui-même les apps dont l'option « Démarrer au boot » est activée.
SERVICE = "lulyo-panel.service"
UNIT = Path("/etc/systemd/system") / SERVICE


def have_systemd():
    return not IS_WIN and shutil.which("systemctl") is not None and Path("/run/systemd/system").exists()


def root_cmd(args, **kw):
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        args = ["sudo", "-n"] + args
    return subprocess.run(args, capture_output=True, text=True, **kw)


def unit_text():
    return f"""[Unit]
Description=Lulyo Panel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={getpass.getuser()}
WorkingDirectory={ROOT}
ExecStart={sys.executable} {ROOT / "app.py"}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def systemd_state():
    if not have_systemd():
        return {"supported": False, "installed": False, "enabled": False}
    en = subprocess.run(["systemctl", "is-enabled", SERVICE], capture_output=True, text=True).stdout.strip()
    return {"supported": True, "installed": UNIT.exists(), "enabled": en == "enabled",
            "manual": f"sudo {sys.executable} {ROOT / 'app.py'}"}


@app.get("/api/systemd")
def systemd_get():
    return jsonify(systemd_state())


@app.post("/api/systemd/<action>")
def systemd_set(action):
    if not have_systemd():
        raise ValueError("systemd n'est pas disponible sur cette machine")
    if action == "install":
        tmp = DATA / "lulyo-panel.service"
        tmp.write_text(unit_text())
        steps = [["cp", str(tmp), str(UNIT)], ["systemctl", "daemon-reload"], ["systemctl", "enable", SERVICE]]
    elif action == "uninstall":
        steps = [["systemctl", "disable", SERVICE], ["rm", "-f", str(UNIT)], ["systemctl", "daemon-reload"]]
    else:
        raise ValueError("Action inconnue")
    for a in steps:
        r = root_cmd(a)
        if r.returncode != 0:
            raise ValueError((r.stderr or r.stdout or "Échec").strip()[:300] +
                             " — lance le panneau en root ou autorise sudo sans mot de passe.")
    log("systemd_" + action, cur_user()["name"])
    return jsonify(ok=True, **systemd_state())


def autostart_apps():
    for d in sorted(p for p in APPS.iterdir() if p.is_dir()):
        try:
            if cfg(d).get("autostart"):
                start(d.name)
        except Exception:
            pass


# ---------- Terminal par projet ----------
# Un shell par app, enfermé dans le dossier du projet.
#  - Si « bubblewrap » (bwrap) est installé : vrai shell (sh -c) dans un bac à sable ;
#    le projet est le seul dossier visible en écriture, le reste du disque (dont data/) n'existe pas.
#  - Sinon : mode restreint, sans shell : liste de commandes autorisées + chemins vérifiés.
# `cd` est géré par le panneau : impossible de sortir de la racine du projet.
TERM_TIMEOUT, TERM_MAX = 600, 400_000
TERM_ALLOWED = ["ls", "cat", "head", "tail", "wc", "grep", "mkdir", "rm", "mv", "cp", "touch", "echo",
                "git", "python", "python3", "pip", "pip3"]
TERM_DENY = {"python": {"-c"}, "git": {"-c", "--upload-pack", "--receive-pack", "--exec-path"}}
BW = None  # chemin de bwrap si utilisable
terms = {}  # (app, utilisateur) -> TermSess


class TermSess:
    def __init__(self):
        self.cwd, self.text, self.base = "", "", 0
        self.proc, self.running = None, False
        self.lock, self.m = threading.Lock(), threading.Lock()

    def add(self, t):
        with self.m:
            self.text += t
            if len(self.text) > TERM_MAX:
                cut = len(self.text) - TERM_MAX // 2
                self.text, self.base = self.text[cut:], self.base + cut

    def clear(self):
        with self.m:
            self.base += len(self.text)
            self.text = ""

    def prompt(self):
        return "~" + ("/" + self.cwd if self.cwd else "") + " $"


def term_sess(name):
    key = (name, session.get("u"))
    with lock:
        if key not in terms:
            terms[key] = TermSess()
        return terms[key]


def inside(base, p):
    p = Path(p).resolve()
    return p == base or base in p.parents


def bw_argv(exe, d, cwd, inner):
    ro, seen = [], set()
    for p in ["/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/etc/resolv.conf", "/etc/hosts",
              "/etc/nsswitch.conf", "/etc/ssl", "/etc/ca-certificates", "/etc/passwd", "/etc/group",
              "/etc/alternatives", "/etc/ld.so.cache", "/etc/localtime", "/etc/gitconfig",
              sys.base_prefix, sys.base_exec_prefix]:
        if p not in seen:
            seen.add(p)
            ro += ["--ro-bind-try", p, p]
    return ([exe, "--die-with-parent", "--new-session", "--unshare-all", "--share-net",
             "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"] + ro +
            ["--bind", str(d), str(d), "--chdir", str(cwd)] + inner)


def probe_bwrap():
    global BW
    exe = None if IS_WIN else shutil.which("bwrap")
    if not exe:
        return
    try:
        r = subprocess.run(bw_argv(exe, DATA, DATA, ["/bin/sh", "-c", "exit 0"]), capture_output=True, timeout=10)
        BW = exe if r.returncode == 0 else None
    except Exception:
        BW = None


def term_env(d):
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONHOME")}
    env.update(PATH=str(venv_py(d).parent) + os.pathsep + env.get("PATH", ""), VIRTUAL_ENV=str(d / "venv"),
               HOME=str(d), TERM="dumb", PYTHONUNBUFFERED="1")
    return env


def term_path_ok(d, cwd, a):
    if a.startswith("~") or re.match(r"^[A-Za-z]:[\\/]", a):
        raise ValueError(f"Chemin interdit : {a}")
    if not inside(d, cwd / a):
        raise ValueError(f"Chemin hors du projet : {a}")


def term_restricted(d, cwd, argv, env):
    if not argv:
        raise ValueError("Commande vide")
    c = {"python3": "python", "pip3": "pip"}.get(argv[0], argv[0])
    if c not in TERM_ALLOWED:
        raise ValueError(f"{argv[0]} : commande non autorisée (mode restreint, pas de && | > ; ni de shell).\n"
                         f"Autorisées : {', '.join(TERM_ALLOWED)}, cd, pwd, clear")
    rest = argv[1:]
    for a in rest:
        if a in TERM_DENY.get(c, ()):
            raise ValueError(f"Option interdite : {a}")
        vals = [a] if not a.startswith("-") else ([a.split("=", 1)[1]] if "=" in a else [])
        for v in vals:
            if v:
                term_path_ok(d, cwd, v)
                if c in ("rm", "mv") and (cwd / v).resolve() == d:
                    raise ValueError("Impossible de supprimer ou déplacer la racine du projet")
    py = venv_py(d)
    if c in ("python", "pip"):
        if not py.exists():
            raise ValueError("Environnement virtuel absent : démarre l'app une fois pour le créer")
        return [str(py)] + (["-m", "pip"] if c == "pip" else []) + rest
    w = shutil.which(c, path=env["PATH"])
    if not w:
        raise ValueError(f"{c} : introuvable sur cette machine")
    return [w] + rest


def term_pump(s, proc):
    dec = codecs.getincrementaldecoder("utf-8")("replace")
    timer = threading.Timer(TERM_TIMEOUT, lambda: (s.add(f"\n[délai de {TERM_TIMEOUT // 60} min dépassé, arrêt]\n"), kill_tree(proc)))
    timer.start()
    try:
        while True:
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break
            s.add(dec.decode(chunk))
        s.add(dec.decode(b"", True))
    except Exception:
        pass
    finally:
        code = proc.wait()
        timer.cancel()
        if code not in (0, None) and code > 0:
            s.add(f"[code {code}]\n")
        s.proc, s.running = None, False


def term_dispatch(d, cwd, s, cmd):
    try:
        argv = shlex.split(cmd)
    except ValueError:
        raise ValueError("Guillemets non fermés")
    c = argv[0] if argv else ""
    if c == "cd" and len(argv) <= 2:
        a = argv[1] if len(argv) > 1 else "~"
        t = (d / a[1:].lstrip("/\\") if a.startswith("~") else cwd / a).resolve()
        if not inside(d, t):
            raise ValueError("cd : impossible de sortir de la racine du projet")
        if not t.is_dir():
            raise ValueError(f"cd : {a} : dossier introuvable")
        s.cwd = "" if t == d else t.relative_to(d).as_posix()
        return
    if c == "pwd" and len(argv) == 1:
        s.add(s.prompt()[:-2] + "\n")
        return
    if c == "clear" and len(argv) == 1:
        s.clear()
        return
    if c == "help" and len(argv) == 1:
        s.add("Terminal du projet : tu ne peux pas sortir de sa racine.\n"
              f"Mode : {'bac à sable (bwrap), shell complet' if BW else 'restreint, commandes autorisées : ' + ', '.join(TERM_ALLOWED)}\n"
              "Pas de programme interactif (nano, REPL…). Ctrl+C ou bouton Stop pour interrompre.\n")
        return
    env = term_env(d)
    run = bw_argv(BW, d, cwd, ["/bin/sh", "-c", cmd]) if BW else term_restricted(d, cwd, argv, env)
    kw = dict(cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if not IS_WIN:
        kw["start_new_session"] = True
    s.proc = subprocess.Popen(run, **kw)
    s.running = True
    threading.Thread(target=term_pump, args=(s, s.proc), daemon=True).start()


@app.post("/api/apps/<name>/term/run")
def term_run(name):
    d = app_dir(name).resolve()
    cmd = str((request.json or {}).get("cmd", "")).strip()
    if not cmd:
        return jsonify(ok=True)
    if len(cmd) > 2000:
        raise ValueError("Commande trop longue")
    s = term_sess(name)
    with s.lock:
        if s.running:
            raise ValueError("Une commande est déjà en cours (Ctrl+C pour l'arrêter)")
        cwd = (d / s.cwd).resolve()
        if not (inside(d, cwd) and cwd.is_dir()):
            s.cwd, cwd = "", d
        s.add(f"{s.prompt()} {cmd}\n")
        log("term", cur_user()["name"], f"{name}: {cmd[:300]}")
        try:
            term_dispatch(d, cwd, s, cmd)
        except (ValueError, OSError) as e:
            s.add(f"{e}\n")
    return jsonify(ok=True)


@app.get("/api/apps/<name>/term/out")
def term_out(name):
    app_dir(name)
    s = term_sess(name)
    off = int(request.args.get("offset", 0))
    with s.m:
        total = s.base + len(s.text)
        reset = off > total
        if reset or off < s.base:
            off = s.base
        text = s.text[off - s.base:]
    return jsonify(text=text, offset=total, reset=reset, running=s.running, prompt=s.prompt(),
                   mode="bwrap" if BW else "restreint")


@app.post("/api/apps/<name>/term/kill")
def term_kill(name):
    app_dir(name)
    s = term_sess(name)
    p = s.proc
    if p and p.poll() is None:
        s.add("^C\n")
        kill_tree(p)
        try:
            p.kill()
        except Exception:
            pass
    return jsonify(ok=True)


# ---------- Interface ----------
@app.get("/")
def index():
    return Response((ROOT / "index.html").read_text("utf-8"), mimetype="text/html")



if __name__ == "__main__":
    probe_bwrap()
    autostart_apps()
    app.run(host="0.0.0.0", port=8080, threaded=True)
