import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import timedelta
from flask import Flask, request, jsonify, render_template, session

app = Flask(__name__)

MC_CONTAINER = os.environ.get("MC_CONTAINER", "minecraft")
API_TOKEN = os.environ.get("API_TOKEN", "")
PLACES_FILE = os.environ.get("PLACES_FILE", "/app/data/places.json")
# Port of the squaremap web map on the same host; empty hides the map links.
MAP_PORT = os.environ.get("MAP_PORT", "")

PLAYERS = [p.strip() for p in os.environ.get("PLAYERS", "").split(",") if p.strip()]
# Who places can belong to. These are people, not accounts, since kids may share one.
# Empty hides place owners entirely.
PEOPLE = [p.strip() for p in os.environ.get("PEOPLE", "").split(",") if p.strip()]
# Characters a parent can chat as from /backstage (e.g. an in-game shopkeeper). Empty hides it.
VOICES = [v.strip() for v in os.environ.get("VOICES", "").split(",") if v.strip()]
# Private event scripts and their events.json live here, next to places.json, so they
# stay out of this repo. See README "Backstage".
EVENTS_DIR = os.path.join(os.path.dirname(PLACES_FILE), "events")

DIMENSIONS = ["minecraft:overworld", "minecraft:the_nether", "minecraft:the_end"]
NUM = re.compile(r"^-?\d+(?:\.\d+)?$")
ITEM_ID = re.compile(r"^[a-z0-9_]{1,64}$")
MAX_GIVE = 640  # ten stacks; anything that doesn't fit drops at their feet
places_lock = threading.Lock()

ARMOR = "[enchantments={protection:4,unbreaking:3,mending:1}]"
WEAPON = "[enchantments={sharpness:5,unbreaking:3,mending:1}]"
TOOL = "[enchantments={efficiency:5,unbreaking:3,mending:1}]"

# Kits are fixed here so item components (enchantments) never come from the browser.
# Gear shows as a grid on the page: a row per tier, a button per kind (e.g. "diamond_sword").
GEAR_TIERS = [("iron", "Iron"), ("diamond", "Diamond"), ("netherite", "Netherite")]
GEAR_KINDS = [("armor", "Armor"), ("sword", "Sword"), ("tools", "Tools")]
PICKAXE = "[enchantments={efficiency:5,unbreaking:3,fortune:3,mending:1}]"
KITS = {}
for tier, label in GEAR_TIERS:
    # Iron stays plain; diamond and netherite come fully enchanted.
    a, w, t, p = ("", "", "", "") if tier == "iron" else (ARMOR, WEAPON, TOOL, PICKAXE)
    KITS[f"{tier}_armor"] = (f"{label} armor", [
        (f"{tier}_{piece}{a}", 1) for piece in ("helmet", "chestplate", "leggings", "boots")]
        + [("shield", 1)])
    KITS[f"{tier}_sword"] = (f"{label} sword", [(f"{tier}_sword{w}", 1)])
    KITS[f"{tier}_tools"] = (f"{label} tools", [
        (f"{tier}_pickaxe{p}", 1), (f"{tier}_axe{t}", 1), (f"{tier}_shovel{t}", 1)])
# One-off kits, shown as buttons under the grid in this order.
SPECIALS = {
    "mace": ("Mace", [
        ("mace[enchantments={wind_burst:3,density:5,breach:4,unbreaking:3,mending:1}]", 1)]),
    "bow": ("Bow & arrows", [
        ("bow[enchantments={power:5,unbreaking:3,infinity:1}]", 1), ("arrow", 64)]),
    "elytra": ("Elytra & rockets", [
        ("elytra[enchantments={unbreaking:3,mending:1}]", 1), ("firework_rocket", 64)]),
    "food": ("Food", [("cooked_beef", 64), ("golden_carrot", 32), ("golden_apple", 4)]),
    "explorer": ("Explorer kit", [
        ("torch", 64), ("white_bed", 1), ("oak_boat", 1), ("compass", 1), ("ender_pearl", 16)]),
}
KITS.update(SPECIALS)
KIT_ICONS = {"mace": "🔨", "bow": "🏹", "elytra": "🪽", "food": "🍖", "explorer": "🔦"}
# "Most asked for": plain items as one-tap buttons. (item ID, amount, label)
FAVOURITES = [
    ("golden_apple", 16, "Golden apples"), ("totem_of_undying", 1, "Totem"),
    ("firework_rocket", 64, "Fireworks"), ("ender_pearl", 16, "Ender pearls"),
    ("experience_bottle", 64, "XP bottles"), ("cooked_beef", 64, "Steak"),
    ("torch", 64, "Torches"), ("arrow", 64, "Arrows"), ("shield", 1, "Shield"),
]

def run_mc(args):
    cmd = ["docker", "exec", "-i", MC_CONTAINER, "rcon-cli", "--"] + args
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:
        return 1, str(e)

def run_docker(args, timeout=10):
    try:
        p = subprocess.run(["docker"] + args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:
        return 1, str(e)

def server_state():
    """'running', 'starting', 'stopped' or 'unknown'."""
    rc, out = run_docker(["inspect", "-f",
                          "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                          MC_CONTAINER])
    if rc != 0:
        return "unknown"
    status, _, health = out.partition(" ")
    if status != "running":
        return "stopped"
    return "starting" if health.strip() == "starting" else "running"

def online_names():
    _, out = run_mc(["list"])
    names = out.split(":", 1)[1] if ":" in out else ""
    return [n.strip() for n in names.split(",") if n.strip()]

# Paper can take a while to save a big world; Docker's default 10s would kill it mid-save.
STOP_GRACE = "90"
WARN_SECONDS = 30
# At most one stop/restart in flight: {"op", "phase", "cancel"}, where phase is
# "waiting" (for everyone to leave), "warning" (countdown in chat) or "working" (docker is on it).
pending = None
pending_lock = threading.Lock()

def pending_info():
    with pending_lock:
        return {"op": pending["op"], "phase": pending["phase"]} if pending else None

def power_worker(job):
    """Runs a stop/restart in the background so requests return straight away."""
    global pending
    op, cancel = job["op"], job["cancel"]
    if job["phase"] == "warning":
        verb = "stopping" if op == "stop" else "restarting"
        run_mc(["say", f"The server is {verb} in {WARN_SECONDS} seconds."])
        cancel.wait(WARN_SECONDS)
    elif job["phase"] == "waiting":
        # Check every 15 seconds; stop waiting if the server goes down some other way.
        while not cancel.wait(15):
            if server_state() != "running" or not online_names():
                break
    with pending_lock:
        if pending is not job:
            return  # cancelled
        if job["phase"] == "waiting" and server_state() != "running":
            pending = None
            return
        job["phase"] = "working"
    run_docker([op, "-t", STOP_GRACE, MC_CONTAINER], timeout=150)
    with pending_lock:
        pending = None

def authorized():
    if not API_TOKEN:
        return True
    return hmac.compare_digest(request.headers.get("X-API-Token", ""), API_TOKEN)

def load_places():
    try:
        with open(PLACES_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return []

def save_places(places):
    os.makedirs(os.path.dirname(PLACES_FILE), exist_ok=True)
    tmp = PLACES_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(places, f, indent=2)
    os.replace(tmp, PLACES_FILE)

def player_position(player):
    """Returns (x, y, z, dimension) for an online player, or None."""
    _, pos = run_mc(["data", "get", "entity", player, "Pos"])
    m = re.search(r"\[(-?[\d.]+)d, (-?[\d.]+)d, (-?[\d.]+)d\]", pos)
    if not m:
        return None
    _, dim = run_mc(["data", "get", "entity", player, "Dimension"])
    d = re.search(r'"(minecraft:[a-z_]+)"', dim)
    x, y, z = (round(float(v)) for v in m.groups())
    return x, y, z, d.group(1) if d else DIMENSIONS[0]

@app.get("/")
def index():
    return render_template("index.html", players=PLAYERS, people=PEOPLE, map_port=MAP_PORT,
                           tiers=GEAR_TIERS, kinds=GEAR_KINDS, specials=SPECIALS,
                           kit_icons=KIT_ICONS, favourites=FAVOURITES)

@app.post("/api/action")
def action():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    data = request.get_json(force=True)
    player = data.get("player", "")
    action = data.get("action", "")

    if player not in PLAYERS:
        return jsonify(ok=False, error="Player not allowed"), 400

    if action == "creative":
        args = ["gamemode", "creative", player]
    elif action == "survival":
        args = ["gamemode", "survival", player]
    elif action == "day":
        args = ["time", "set", "day"]
    elif action == "night":
        args = ["time", "set", "night"]
    elif action == "clear":
        args = ["weather", "clear"]
    elif action == "rain":
        args = ["weather", "rain"]
    elif action == "list":
        args = ["list"]
    elif action == "peaceful":
        args = ["difficulty", "peaceful"]
    elif action == "normal":
        args = ["difficulty", "normal"]
    elif action == "nightvision":
        # 10 minutes, no particles so it doesn't cloud their view.
        args = ["effect", "give", player, "minecraft:night_vision", "600", "0", "true"]
    elif action == "heal":
        ok, msg = heal(player)
        return jsonify(ok=True, output=msg) if ok else jsonify(ok=False, error=msg)
    else:
        return jsonify(ok=False, error="Unknown action"), 400

    rc, output = run_mc(args)
    return jsonify(ok=(rc == 0), output=output)

def heal(player):
    """Instant health maxes out hearts; one tick of high saturation fills hunger."""
    rc, out1 = run_mc(["effect", "give", player, "minecraft:instant_health", "1", "10", "true"])
    _, out2 = run_mc(["effect", "give", player, "minecraft:saturation", "1", "20", "true"])
    if rc == 0 and "Applied" in out1:
        return True, f"Healed and fed {player}"
    if "No entity was found" in out1:
        return False, f"{player} isn't playing"
    return False, out1 or out2 or "Heal failed"

def give_error(player, out):
    if "No player was found" in out:
        return f"{player} isn't online"
    return out.splitlines()[0] if out else "Give failed"

@app.post("/api/give")
def give():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    data = request.get_json(force=True)
    player = data.get("player", "")
    if player not in PLAYERS:
        return jsonify(ok=False, error="Player not allowed"), 400

    kit = data.get("kit")
    if kit:
        if kit not in KITS:
            return jsonify(ok=False, error="Unknown kit"), 400
        name, items = KITS[kit]
        for item, count in items:
            rc, out = run_mc(["give", player, "minecraft:" + item, str(count)])
            if rc != 0 or not out.startswith("Gave"):
                return jsonify(ok=False, error=give_error(player, out))
        return jsonify(ok=True, output=f"Gave {name} to {player}")

    # Accept "Golden Apple", "golden_apple" or "minecraft:golden_apple".
    item = str(data.get("item", "")).strip().lower().removeprefix("minecraft:").replace(" ", "_")
    if not ITEM_ID.match(item):
        return jsonify(ok=False, error="Type an item name, e.g. golden apple"), 400
    try:
        count = int(data.get("count", 1))
    except (TypeError, ValueError):
        count = 0
    if not 1 <= count <= MAX_GIVE:
        return jsonify(ok=False, error=f"Amount must be 1 to {MAX_GIVE}"), 400

    rc, out = run_mc(["give", player, "minecraft:" + item, str(count)])
    if rc != 0 or not out.startswith("Gave"):
        return jsonify(ok=False, error=give_error(player, out))
    return jsonify(ok=True, output=out)

@app.post("/api/server")
def server_power():
    global pending
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    data = request.get_json(force=True)
    op = data.get("op", "")
    state = server_state()

    if op == "cancel":
        with pending_lock:
            if not pending or pending["phase"] == "working":
                return jsonify(ok=False, error="Nothing to cancel")
            pending["cancel"].set()
            pending = None
        if state == "running":
            run_mc(["say", "Never mind, the server is staying on."])
        return jsonify(ok=True, output="Cancelled")

    if op == "start":
        if state != "stopped":
            return jsonify(ok=False, error="The server is already on")
        rc, out = run_docker(["start", MC_CONTAINER], timeout=30)
        if rc != 0:
            return jsonify(ok=False, error=out or "Start failed")
        return jsonify(ok=True, output="Starting… it takes a minute or two")

    mode = data.get("mode", "empty")
    if op not in ("stop", "restart") or mode not in ("empty", "now"):
        return jsonify(ok=False, error="Unknown option"), 400
    if state == "stopped":
        return jsonify(ok=False, error="The server is already off")

    # Nobody on: no reason to wait or warn.
    anyone = state == "running" and bool(online_names())
    phase = ("waiting" if mode == "empty" else "warning") if anyone else "working"
    with pending_lock:
        if pending:
            return jsonify(ok=False, error="Already busy. Cancel that first.")
        pending = {"op": op, "phase": phase, "cancel": threading.Event()}
        threading.Thread(target=power_worker, args=(pending,), daemon=True).start()

    if phase == "waiting":
        return jsonify(ok=True, output=f"Will {op} once everyone has left")
    if phase == "warning":
        return jsonify(ok=True, output=f"Warned players: {op} in {WARN_SECONDS} seconds")
    return jsonify(ok=True, output="Stopping…" if op == "stop" else "Restarting… back in a minute or two")

@app.get("/api/online")
def online():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    state = server_state()
    scheduled = pending_info()
    if state != "running":
        return jsonify(ok=True, players=[], difficulty=None, server=state, pending=scheduled)
    players = []
    for name in online_names():
        pos = player_position(name)
        players.append({"name": name, "x": pos[0], "y": pos[1], "z": pos[2], "dimension": pos[3]}
                       if pos else {"name": name})
    _, diff = run_mc(["difficulty"])
    m = re.search(r"difficulty is (\w+)", diff)
    return jsonify(ok=True, players=players, difficulty=m.group(1).lower() if m else None,
                   server=state, pending=scheduled)

@app.post("/api/tp")
def teleport():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    data = request.get_json(force=True)
    player = data.get("player", "")
    x, y, z = str(data.get("x", "")).strip(), str(data.get("y", "")).strip(), str(data.get("z", "")).strip()
    dim = data.get("dimension") or ""
    target = data.get("target")

    if player not in PLAYERS:
        return jsonify(ok=False, error="Player not allowed"), 400

    if target:
        if target not in PLAYERS:
            return jsonify(ok=False, error="Player not allowed"), 400
        if target == player:
            return jsonify(ok=False, error="Pick two different players"), 400
        rc, output = run_mc(["tp", player, target])
        return jsonify(ok=(rc == 0), output=output)
    if dim and dim not in DIMENSIONS:
        return jsonify(ok=False, error="Unknown dimension"), 400

    # Coordinates intentionally restricted to Minecraft numeric/relative syntax.
    coord = re.compile(r"^[~]?(?:-?\d+(?:\.\d+)?)?$")
    if not all(coord.match(v) for v in (x, y, z)) or not all((x,y,z)):
        return jsonify(ok=False, error="Invalid coordinates"), 400

    # "execute in" would make ~ relative to the console, not the player.
    if any(v.startswith("~") for v in (x, y, z)):
        dim = ""

    tp = ["tp", player, x, y, z]
    rc, output = run_mc((["execute", "in", dim, "run"] if dim else []) + tp)
    return jsonify(ok=(rc == 0), output=output)

@app.post("/api/spawn")
def set_spawn():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    data = request.get_json(force=True)
    player = data.get("player", "")
    if player not in PLAYERS:
        return jsonify(ok=False, error="Player not allowed"), 400

    place = next((p for p in load_places() if p["name"] == data.get("place")), None)
    if not place:
        return jsonify(ok=False, error="Unknown place"), 400

    rc, output = run_mc(["execute", "in", place["dimension"], "run", "spawnpoint", player,
                         str(place["x"]), str(place["y"]), str(place["z"])])
    return jsonify(ok=(rc == 0), output=output)

@app.get("/api/places")
def list_places():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    return jsonify(ok=True, places=load_places(), dimensions=DIMENSIONS)

@app.post("/api/places")
def add_place():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    data = request.get_json(force=True)
    name = str(data.get("name", "")).strip()[:40]
    if not name:
        return jsonify(ok=False, error="Give the place a name"), 400
    owner = data.get("for") or ""
    if owner and owner not in PEOPLE:
        return jsonify(ok=False, error="Unknown person"), 400

    if data.get("from_player"):
        player = data.get("from_player")
        if player not in PLAYERS:
            return jsonify(ok=False, error="Player not allowed"), 400
        pos = player_position(player)
        if not pos:
            return jsonify(ok=False, error=f"{player} isn't online"), 400
        x, y, z, dim = pos
    else:
        x, y, z = (str(data.get(k, "")).strip() for k in ("x", "y", "z"))
        dim = data.get("dimension") or DIMENSIONS[0]
        if not all(NUM.match(v) for v in (x, y, z)):
            return jsonify(ok=False, error="Saved places need plain numbers (no ~)"), 400
        if dim not in DIMENSIONS:
            return jsonify(ok=False, error="Unknown dimension"), 400
        x, y, z = (round(float(v)) for v in (x, y, z))

    with places_lock:
        places = [p for p in load_places() if p["name"].lower() != name.lower()]
        place = {"name": name, "x": x, "y": y, "z": z, "dimension": dim}
        if owner:
            place["for"] = owner
        places.append(place)
        places.sort(key=lambda p: p["name"].lower())
        save_places(places)

    return jsonify(ok=True, output=f"Saved {name} ({x} {y} {z})", places=places)

@app.post("/api/places/owner")
def set_place_owner():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    data = request.get_json(force=True)
    name = str(data.get("name", ""))
    owner = data.get("for") or ""
    if owner and owner not in PEOPLE:
        return jsonify(ok=False, error="Unknown person"), 400
    with places_lock:
        places = load_places()
        place = next((p for p in places if p["name"] == name), None)
        if not place:
            return jsonify(ok=False, error="Unknown place"), 400
        place.pop("for", None)
        if owner:
            place["for"] = owner
        save_places(places)
    whose = f"{owner}'s" if owner else "for everyone"
    return jsonify(ok=True, output=f"{name} is now {whose}", places=places)

@app.post("/api/places/delete")
def delete_place():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401

    name = str(request.get_json(force=True).get("name", ""))
    with places_lock:
        places = [p for p in load_places() if p["name"] != name]
        save_places(places)
    return jsonify(ok=True, output=f"Removed {name}", places=places)


# ---------- Parents page (/parents) ----------
# For other families on the server: each family signs in with its own password and can only see
# and act on its own children. Families live in data/families.json (outside the repo), added with
#   docker exec -it minecraft-control python app.py family add <family> <kid,kid>
# Passwords are stored as salted PBKDF2 hashes. The main panel and /backstage are unaffected.
DATA_DIR = os.path.dirname(PLACES_FILE)
FAMILIES_FILE = os.path.join(DATA_DIR, "families.json")
PLAYER_NAME = re.compile(r"^[A-Za-z0-9_]{1,16}$")
PBKDF2_ROUNDS = 200_000

def load_secret_key():
    """A random key, made once and kept in data/, that signs the parents' sign-in cookie."""
    path = os.path.join(DATA_DIR, "secret_key")
    try:
        with open(path) as f:
            return f.read().strip()
    except FileNotFoundError:
        os.makedirs(DATA_DIR, exist_ok=True)
        key = secrets.token_hex(32)
        with open(path, "w") as f:
            f.write(key)
        os.chmod(path, 0o600)
        return key

app.secret_key = load_secret_key()
app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True,
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))

def load_families():
    try:
        with open(FAMILIES_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return []

def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${salt}${digest.hex()}"

def check_password(password, stored):
    try:
        _, rounds, salt, digest = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(got.hex(), digest)
    except (ValueError, AttributeError):
        return False

# Wrong passwords: at most LOGIN_TRIES per address in LOGIN_WINDOW seconds.
LOGIN_TRIES, LOGIN_WINDOW = 5, 300
login_failures = {}
login_lock = threading.Lock()

def password_tag(fam):
    """Changes when the family's password does, so a new password signs out old phones."""
    return hashlib.sha256(fam["password"].encode()).hexdigest()[:16]

def current_family():
    name = session.get("family")
    fam = next((f for f in load_families() if f["name"] == name), None) if name else None
    return fam if fam and session.get("pw") == password_tag(fam) else None

def family_kid(data):
    """The family signed in and the child this request is about, or (None, error response)."""
    fam = current_family()
    if not fam:
        return None, (jsonify(ok=False, error="Please sign in again", signin=True), 401)
    kid = data.get("kid", "")
    if kid not in fam["kids"]:
        return None, (jsonify(ok=False, error="That isn't one of your children"), 403)
    return kid, None

@app.get("/parents")
def parents_page():
    return render_template("parents.html")

@app.post("/api/parent/signin")
def parent_signin():
    ip = request.remote_addr or "?"
    now = time.time()
    with login_lock:
        recent = [t for t in login_failures.get(ip, []) if now - t < LOGIN_WINDOW]
        login_failures[ip] = recent
        if len(recent) >= LOGIN_TRIES:
            return jsonify(ok=False, error="Too many tries. Wait five minutes and try again."), 429
    password = str(request.get_json(force=True).get("password", ""))
    fam = next((f for f in load_families() if password and check_password(password, f["password"])), None)
    if not fam:
        with login_lock:
            login_failures.setdefault(ip, []).append(now)
        return jsonify(ok=False, error="That password isn't right"), 401
    session.clear()
    session.permanent = True
    session["family"] = fam["name"]
    session["pw"] = password_tag(fam)
    return jsonify(ok=True, output=f"Signed in as the {fam['name']} family")

@app.post("/api/parent/signout")
def parent_signout():
    session.clear()
    return jsonify(ok=True, output="Signed out")

@app.get("/api/parent/state")
def parent_state():
    fam = current_family()
    if not fam:
        return jsonify(ok=False, signin=True)
    state = server_state()
    online = online_names() if state == "running" else []
    limits, reset = playtime_config() if PLAYTIME_DIR else ({}, None)
    places = load_places()
    kids = []
    for kid in fam["kids"]:
        k = {"name": kid, "online": kid in online,
             "places": [p["name"] for p in places if p.get("for") == kid]}
        if kid in limits:
            used, extra = playtime_seconds("used", kid), playtime_seconds("extra", kid)
            k.update(limit=limits[kid], used=used, extra=extra,
                     left=max(0, limits[kid] * 60 + extra - used))
        kids.append(k)
    return jsonify(ok=True, family=fam["name"], kids=kids, server=state, playtime=bool(PLAYTIME_DIR),
                   reset=reset, min_limit=MIN_LIMIT, max_limit=MAX_LIMIT)

@app.post("/api/parent/time")
def parent_time():
    data = request.get_json(force=True)
    kid, err = family_kid(data)
    if err:
        return err
    if not PLAYTIME_DIR:
        return jsonify(ok=False, error="Time limits aren't set up"), 400
    ok, msg = add_playtime(kid, data.get("minutes", 0))
    return jsonify(ok=ok, output=msg) if ok else jsonify(ok=False, error=msg)

@app.post("/api/parent/limit")
def parent_limit():
    data = request.get_json(force=True)
    kid, err = family_kid(data)
    if err:
        return err
    if not PLAYTIME_DIR:
        return jsonify(ok=False, error="Time limits aren't set up"), 400
    ok, msg = set_limit(kid, data.get("minutes"))
    return jsonify(ok=ok, output=msg) if ok else jsonify(ok=False, error=msg)

@app.post("/api/parent/do")
def parent_do():
    """{kid, action}: heal, survival or creative, for one of the family's own children."""
    data = request.get_json(force=True)
    kid, err = family_kid(data)
    if err:
        return err
    if kid not in online_names():
        return jsonify(ok=False, error=f"{kid} isn't playing right now")
    action = data.get("action")
    if action == "heal":
        ok, msg = heal(kid)
    elif action in ("survival", "creative"):
        rc, out = run_mc(["gamemode", action, kid])
        ok, msg = rc == 0, (f"{kid} is in {action.title()} mode" if rc == 0 else out)
    else:
        return jsonify(ok=False, error="Unknown action"), 400
    return jsonify(ok=ok, output=msg) if ok else jsonify(ok=False, error=msg)

@app.post("/api/parent/tp")
def parent_tp():
    """{kid, place}: teleport one of the family's children to one of their own saved places."""
    data = request.get_json(force=True)
    kid, err = family_kid(data)
    if err:
        return err
    place = next((p for p in load_places() if p["name"] == data.get("place") and p.get("for") == kid), None)
    if not place:
        return jsonify(ok=False, error="Unknown place"), 400
    if kid not in online_names():
        return jsonify(ok=False, error=f"{kid} isn't playing right now")
    rc, out = run_mc(["execute", "in", place["dimension"], "run", "tp", kid,
                      str(place["x"]), str(place["y"]), str(place["z"])])
    return jsonify(ok=(rc == 0), output=f"{kid} is at {place['name']}" if rc == 0 else out)

def family_cli(args):
    """python app.py family add <family> <kid,kid> | password <family> | remove <family> | list"""
    families = load_families()
    def save():
        os.makedirs(DATA_DIR, exist_ok=True)
        write_atomic(FAMILIES_FILE, json.dumps(families, indent=2) + "\n")
        os.chmod(FAMILIES_FILE, 0o600)
    def ask_password():
        p1 = getpass.getpass("Password for this family: ")
        if len(p1) < 8:
            sys.exit("Use at least 8 characters.")
        if getpass.getpass("Same again: ") != p1:
            sys.exit("Those didn't match.")
        if any(check_password(p1, f["password"]) for f in families):
            sys.exit("Another family already uses that password. Pick a different one.")
        return hash_password(p1)
    cmd = args[0] if args else "list"
    if cmd == "list":
        for f in families:
            print(f"{f['name']}: {', '.join(f['kids'])}")
        if not families:
            print("No families yet. Add one: python app.py family add <family> <kid,kid>")
    elif cmd == "add" and len(args) == 3:
        name, kids = args[1], [k.strip() for k in args[2].split(",") if k.strip()]
        if any(f["name"].lower() == name.lower() for f in families):
            sys.exit(f"{name} already exists.")
        bad = [k for k in kids if not PLAYER_NAME.match(k)]
        if not kids or bad:
            sys.exit(f"Kids are Minecraft names (letters, numbers, _): {bad or 'none given'}")
        families.append({"name": name, "kids": kids, "password": ask_password()})
        save()
        print(f"Added {name}: {', '.join(kids)}. They sign in at /parents with that password.")
    elif cmd == "password" and len(args) == 2:
        fam = next((f for f in families if f["name"] == args[1]), None) or sys.exit("No such family.")
        fam["password"] = ask_password()
        save()
        print(f"New password set for {fam['name']}. Phones signed in with the old one are signed out.")
    elif cmd == "remove" and len(args) == 2:
        families = [f for f in families if f["name"] != args[1]]
        save()
        print(f"Removed {args[1]}.")
    else:
        sys.exit(family_cli.__doc__)

# Backstage: parent-only tools on a page the main panel never links to, so kids
# using the panel don't stumble on them.
@app.get("/backstage")
def backstage():
    return render_template("backstage.html", voices=VOICES, playtime=bool(PLAYTIME_DIR))

# Playtime (optional, on /backstage): daily Minecraft allowances kept by a separate timer script on
# the host. PLAYTIME_DIR is that script's folder,
# mounted into this container: config (LIMITS="Name=minutes ...", DAILY_RESET=06:00), used/<name>
# and extra/<name> (seconds today). The panel only reads them and writes extra/<name>; the timer
# script does the counting, the kicking, and letting someone back in once they have time again.
PLAYTIME_DIR = os.environ.get("PLAYTIME_DIR", "")
MAX_EXTRA_MIN = 240
playtime_lock = threading.Lock()

def playtime_config():
    """({name: minutes a day}, "06:00") from the timer's config, or ({}, None) without one."""
    try:
        with open(os.path.join(PLAYTIME_DIR, "config")) as f:
            text = f.read()
    except OSError:
        return {}, None
    m = re.search(r'^LIMITS="([^"]*)"', text, re.M)
    limits = {}
    for kv in (m.group(1).split() if m else []):
        name, _, mins = kv.partition("=")
        if mins.isdigit():
            limits[name] = int(mins)
    r = re.search(r"^DAILY_RESET=(\d{1,2}:\d{2})", text, re.M)
    return limits, r.group(1) if r else "06:00"

def playtime_seconds(kind, name):
    try:
        with open(os.path.join(PLAYTIME_DIR, kind, name)) as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0

def playtime_status():
    limits, reset = playtime_config()
    kids = []
    for name, mins in limits.items():
        used, extra = playtime_seconds("used", name), playtime_seconds("extra", name)
        kids.append({"name": name, "limit": mins, "used": used, "extra": extra,
                     "left": max(0, mins * 60 + extra - used)})
    return {"enabled": bool(limits), "off": os.path.exists(os.path.join(PLAYTIME_DIR, "off")),
            "reset": reset, "kids": kids}

@app.get("/api/playtime")
def playtime_get():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    if not PLAYTIME_DIR:
        return jsonify(ok=True, enabled=False)
    return jsonify(ok=True, **playtime_status())

def add_playtime(player, minutes):
    """Add (or take away) minutes of today's time for a limited player. Returns (ok, message)."""
    limits, _ = playtime_config()
    if player not in limits:
        return False, f"{player} has no time limit"
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        minutes = 0
    if not minutes or abs(minutes) > 60:
        return False, "Minutes must be -60 to 60"
    with playtime_lock:
        extra = playtime_seconds("extra", player) + minutes * 60
        # Never more than MAX_EXTRA_MIN extra, never less than no time at all.
        extra = max(-limits[player] * 60, min(MAX_EXTRA_MIN * 60, extra))
        write_atomic(os.path.join(PLAYTIME_DIR, "extra", player), f"{extra}\n")
    left = limits[player] * 60 + extra - playtime_seconds("used", player)
    # Show the new time straight away if they're playing; the timer script catches up within a
    # minute either way (and ends their time then, if there's none left).
    if left > 0 and player in online_names():
        run_mc(["scoreboard", "players", "set", player, "ptl", str(left)])
    return True, (f"{player} has {left // 60} min left today" if left > 0 else f"{player} has no time left today")

MIN_LIMIT, MAX_LIMIT = 5, 240

def set_limit(player, minutes):
    """Set a player's daily minutes in the timer's config (LIMITS="Name=minutes ...")."""
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return False, "Minutes must be a number"
    if not MIN_LIMIT <= minutes <= MAX_LIMIT:
        return False, f"A daily limit is {MIN_LIMIT} to {MAX_LIMIT} minutes"
    path = os.path.join(PLAYTIME_DIR, "config")
    with playtime_lock:
        try:
            with open(path) as f:
                text = f.read()
        except OSError:
            return False, "Playtime isn't set up"
        limits, _ = playtime_config()
        limits[player] = minutes
        line = 'LIMITS="%s"' % " ".join(f"{k}={v}" for k, v in limits.items())
        if re.search(r'^LIMITS="[^"]*"', text, re.M):
            text = re.sub(r'^LIMITS="[^"]*"', line, text, count=1, flags=re.M)  # keeps the comment
        else:
            text = text.rstrip("\n") + "\n" + line + "\n"
        write_atomic(path, text)
    return True, f"{player} now has {minutes} min a day"

def write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)

@app.post("/api/playtime")
def playtime_change():
    """{player, minutes}: add (or with a negative number, take away) minutes for today."""
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    if not PLAYTIME_DIR:
        return jsonify(ok=False, error="Playtime isn't set up"), 400
    data = request.get_json(force=True)
    ok, msg = add_playtime(data.get("player", ""), data.get("minutes", 0))
    if not ok:
        return jsonify(ok=False, error=msg), 400
    return jsonify(ok=True, output=msg, **playtime_status())

MAX_SAY = 200

@app.post("/api/say")
def say():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    data = request.get_json(force=True)
    voice = data.get("voice", "")
    # One line only: newlines and control characters would break the command.
    text = " ".join(str(data.get("text", "")).split())
    if voice not in VOICES:
        return jsonify(ok=False, error="Unknown voice"), 400
    if not 1 <= len(text) <= MAX_SAY:
        return jsonify(ok=False, error=f"Type a message (up to {MAX_SAY} characters)"), 400
    # The same translation key as real chat, so it looks like <Name> text.
    component = '{translate:"chat.type.text",with:[%s,%s]}' % (
        json.dumps(voice, ensure_ascii=False), json.dumps(text, ensure_ascii=False))
    rc, out = run_mc(["tellraw", "@a", component])
    if "No player was found" in out:
        return jsonify(ok=False, error="Nobody is online to hear it")
    if rc != 0 or out:
        return jsonify(ok=False, error=out or "Say failed")
    return jsonify(ok=True, output=f"{voice}: {text}")

# At most one event runs at a time: {"id", "label", "proc", "log", "controls"}.
event = None
event_lock = threading.Lock()
EVENT_LOG_LINES = 40

def load_events():
    try:
        with open(os.path.join(EVENTS_DIR, "events.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return []

def control_file():
    return os.path.join(EVENTS_DIR, ".control")

def event_reader(job):
    for line in job["proc"].stdout:
        job["log"].append(line.rstrip())
        del job["log"][:-EVENT_LOG_LINES]
    job["proc"].wait()

def event_info():
    with event_lock:
        if not event:
            return None
        rc = event["proc"].poll()
        return {"id": event["id"], "label": event["label"], "running": rc is None,
                "exit": rc, "log": list(event["log"]), "controls": event["controls"]}

@app.get("/api/event")
def event_status():
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    events = [{"id": e["id"], "label": e["label"]} for e in load_events()]
    return jsonify(ok=True, events=events, current=event_info())

@app.post("/api/event")
def event_op():
    """op "start" runs an event's script; any other op is passed to the running script
    through EVENT_CONTROL, a file it polls (e.g. "next", "end")."""
    global event
    if not authorized():
        return jsonify(ok=False, error="Unauthorized"), 401
    data = request.get_json(force=True)
    op = data.get("op", "")
    with event_lock:
        running = event is not None and event["proc"].poll() is None
        if op == "start":
            if running:
                return jsonify(ok=False, error=f"{event['label']} is already running"), 409
            ev = next((e for e in load_events() if e["id"] == data.get("id")), None)
            if not ev:
                return jsonify(ok=False, error="Unknown event"), 400
            try:
                os.remove(control_file())
            except FileNotFoundError:
                pass
            env = dict(os.environ, EVENT_CONTROL=control_file())
            proc = subprocess.Popen(ev["run"], cwd=EVENTS_DIR, env=env, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            event = {"id": ev["id"], "label": ev["label"], "proc": proc, "log": [],
                     "controls": ev.get("controls", [])}
            threading.Thread(target=event_reader, args=(event,), daemon=True).start()
            return jsonify(ok=True, output=f"Started {ev['label']}")
        if not running:
            return jsonify(ok=False, error="No event is running"), 400
        if op not in [c["op"] for c in event["controls"]]:
            return jsonify(ok=False, error="Unknown control"), 400
        with open(control_file(), "w") as f:
            f.write(op)
        return jsonify(ok=True, output="Sent")

@app.get("/health")
def health():
    return "ok"

if __name__ == "__main__":
    if sys.argv[1:2] == ["family"]:
        family_cli(sys.argv[2:])
    else:
        app.run(host="0.0.0.0", port=8080)
