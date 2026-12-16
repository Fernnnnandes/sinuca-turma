# -*- coding: utf-8 -*-
"""
Sinuca 8 Ball - jogo de sinuca para a turma, sem propaganda.
Ranking, níveis, medalhas, temporada do mês e lojinha.

No PC:      python sinuca_servidor.py          (os dados ficam no arquivo sinuca_dados.json)
Na nuvem:   defina a variável DATABASE_URL com o endereço do banco Neon (Postgres)
            para o ranking não se perder quando o servidor dormir.
"""
import hashlib, json, os, secrets, socket, ssl, sys, threading, time, webbrowser
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

NUVEM = bool(os.environ.get("PORT"))
PORT = int(os.environ.get("PORT") or (sys.argv[1] if len(sys.argv) > 1 else 8080))
DB_URL = os.environ.get("DATABASE_URL", "").strip()
TURN = 40
ONLINE = 16
FORGET = 600
BR = timezone(timedelta(hours=-3))
MESES = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]

lock = threading.Lock()
cond = threading.Condition(lock)
LV = [1]
users = {}     # token -> {pid, seen, room, seat}
rooms = {}
invites = {}
notes = {}
profiles = {}  # pid -> perfil
meta = {"season": "", "feed": [], "champs": []}
dirty = set()
fails = {}     # nome -> [tentativas, desde]

# ---------------- catálogo da loja ----------------
SHOP = [
    {"id": "cue_classico", "t": "cue", "name": "Taco Clássico", "price": 0, "lvl": 1},
    {"id": "cue_carbono", "t": "cue", "name": "Taco Carbono", "price": 150, "lvl": 2},
    {"id": "cue_rubi", "t": "cue", "name": "Taco Rubi", "price": 350, "lvl": 3},
    {"id": "cue_neon", "t": "cue", "name": "Taco Neon", "price": 500, "lvl": 4},
    {"id": "cue_dourado", "t": "cue", "name": "Taco Dourado", "price": 800, "lvl": 6},
    {"id": "cue_galaxia", "t": "cue", "name": "Taco Galáxia", "price": 1200, "lvl": 8},
    {"id": "mesa_azul", "t": "mesa", "name": "Mesa Azul", "price": 0, "lvl": 1},
    {"id": "mesa_verde", "t": "mesa", "name": "Mesa Verde Clássica", "price": 120, "lvl": 1},
    {"id": "mesa_vinho", "t": "mesa", "name": "Mesa Vinho", "price": 300, "lvl": 3},
    {"id": "mesa_roxa", "t": "mesa", "name": "Mesa Roxa", "price": 300, "lvl": 3},
    {"id": "mesa_grafite", "t": "mesa", "name": "Mesa Grafite", "price": 450, "lvl": 5},
    {"id": "mesa_por_do_sol", "t": "mesa", "name": "Mesa Pôr do Sol", "price": 700, "lvl": 7},
]
SHOPMAP = {i["id"]: i for i in SHOP}
BOTS = {1: ("Robô Fácil", "cue_classico"), 2: ("Robô Médio", "cue_carbono"), 3: ("Robô Difícil", "cue_rubi"), 4: ("Robô Mestre", "cue_dourado")}

MEDALS = {
    "primeira": ("Primeira vitória", "Ganhou a primeira partida"),
    "mesa_limpa": ("Mesa limpa", "Venceu sem o adversário encaçapar nenhuma bola dele"),
    "duas": ("Duas de uma vez", "Encaçapou 2 bolas suas numa tacada só"),
    "embalado": ("Embalado", "3 vitórias seguidas"),
    "imparavel": ("Imparável", "5 vitórias seguidas"),
    "virada": ("Virada", "Venceu estando 4 ou mais bolas atrás"),
    "abertura": ("Abertura de ouro", "Encaçapou na tacada de saída"),
    "na_mesa": ("Dono da mesa", "4 bolas seguidas na mesma vez"),
    "matador": ("Matador", "10 vitórias"),
    "veterano": ("Veterano", "50 partidas jogadas"),
    "colecionador": ("Colecionador", "Comprou 3 itens na loja"),
    "campeao": ("Campeão do mês", "Terminou um mês em 1º no ranking"),
}


def now():
    return time.time()


def season_now():
    d = datetime.now(BR)
    return "%d-%02d" % (d.year, d.month)


def season_label(s):
    y, m = s.split("-")
    return "%s/%s" % (MESES[int(m) - 1], y[2:])


def level_of(xp):
    lvl, need = 1, 100
    while xp >= need:
        xp -= need
        lvl += 1
        need = 100 + (lvl - 1) * 50
    return lvl, xp, need


def hpin(pid, pin):
    return hashlib.sha256(("sinuca:" + pid + ":" + pin).encode()).hexdigest()


def new_profile(name, pin):
    pid = secrets.token_hex(5)
    return {"id": pid, "name": name, "pin": hpin(pid, pin), "tokens": [], "created": now(),
            "elo": 1000, "xp": 0, "coins": 150, "games": 0, "wins": 0, "losses": 0,
            "streak": 0, "best_streak": 0, "pots": 0, "shots": 0, "fouls": 0, "vs": {},
            "medals": {}, "titles": [], "inv": ["cue_classico", "mesa_azul"],
            "eq": {"cue": "cue_classico", "mesa": "mesa_azul"}, "buys": 0,
            "season": {"id": season_now(), "elo": 1000, "wins": 0, "losses": 0, "games": 0}}


def touch(p):
    dirty.add("p:" + p["id"])


def feed(txt):
    meta["feed"].insert(0, {"t": now(), "txt": txt})
    del meta["feed"][25:]
    dirty.add("meta")


def give_medal(p, key, got):
    if key in p["medals"]:
        return
    p["medals"][key] = now()
    p["coins"] += 100
    got.append(key)
    feed("%s ganhou a medalha %s" % (p["name"], MEDALS[key][0]))
    touch(p)


# ---------------- armazenamento ----------------
class Store:
    def __init__(self):
        self.conn = None
        self.file = None
        if DB_URL:
            self.connect()
        else:
            self.file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sinuca_dados.json")

    def connect(self):
        import pg8000.native
        u = urlparse(DB_URL)
        q = parse_qs(u.query)
        use_ssl = q.get("sslmode", ["require"])[0] != "disable" and u.hostname not in ("localhost", "127.0.0.1")
        self.conn = pg8000.native.Connection(
            user=unquote(u.username or ""), password=unquote(u.password or ""), host=u.hostname,
            port=u.port or 5432, database=(u.path or "/postgres")[1:] or "postgres",
            ssl_context=ssl.create_default_context() if use_ssl else None, timeout=20)
        self.conn.run("CREATE TABLE IF NOT EXISTS sinuca_kv (k text PRIMARY KEY, v text NOT NULL)")

    def run(self, sql, **kw):
        for tentativa in (1, 2):
            try:
                if self.conn is None:
                    self.connect()
                return self.conn.run(sql, **kw)
            except Exception as e:
                try:
                    self.conn.close()
                except Exception:
                    pass
                self.conn = None
                if tentativa == 2:
                    raise e

    def load(self):
        if self.file:
            if os.path.exists(self.file):
                with open(self.file, encoding="utf-8") as f:
                    return json.load(f)
            return {}
        return {k: json.loads(v) for k, v in self.run("SELECT k, v FROM sinuca_kv")}

    def save(self, items, everything):
        if self.file:
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(everything, f, ensure_ascii=False)
            os.replace(tmp, self.file)
            return
        for k, v in items.items():
            self.run("INSERT INTO sinuca_kv (k, v) VALUES (:k, :v) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
                     k=k, v=json.dumps(v, ensure_ascii=False))


store = None


def load_all():
    data = store.load()
    for k, v in data.items():
        if k.startswith("p:"):
            profiles[v["id"]] = v
        elif k == "meta":
            meta.update(v)
    if not meta["season"]:
        meta["season"] = season_now()
        dirty.add("meta")


def snapshot_dirty():
    items = {}
    for k in list(dirty):
        if k == "meta":
            items[k] = json.loads(json.dumps(meta))
        elif k.startswith("p:") and k[2:] in profiles:
            items[k] = json.loads(json.dumps(profiles[k[2:]]))
    everything = None
    if store.file:
        everything = {"meta": meta, **{"p:" + p: v for p, v in profiles.items()}}
        everything = json.loads(json.dumps(everything))
    dirty.clear()
    return items, everything


def saver():
    while True:
        time.sleep(2)
        with lock:
            if not dirty:
                continue
            items, everything = snapshot_dirty()
        try:
            store.save(items, everything)
        except Exception as e:
            print("Erro ao salvar no banco:", e, flush=True)
            with lock:
                dirty.update(items.keys())


# ---------------- temporada ----------------
def check_season():
    cur = season_now()
    if meta["season"] == cur:
        return
    old = meta["season"]
    cands = [p for p in profiles.values() if p["season"]["id"] == old and p["season"]["games"] >= 3]
    if cands:
        champ = max(cands, key=lambda p: (p["season"]["elo"], p["season"]["wins"]))
        champ["titles"].append("Campeão " + season_label(old))
        give_medal(champ, "campeao", [])
        feed("%s foi o campeão de %s!" % (champ["name"], season_label(old)))
        meta["champs"].insert(0, {"season": old, "name": champ["name"], "pid": champ["id"]})
        touch(champ)
    for p in profiles.values():
        p["season"] = {"id": cur, "elo": 1000, "wins": 0, "losses": 0, "games": 0}
        touch(p)
    meta["season"] = cur
    dirty.add("meta")


def ensure_season(p):
    if p["season"]["id"] != meta["season"]:
        p["season"] = {"id": meta["season"], "elo": 1000, "wins": 0, "losses": 0, "games": 0}


# ---------------- visões públicas ----------------
def pub_profile(p, full=False):
    lvl, cur, need = level_of(p["xp"])
    ensure_season(p)
    o = {"id": p["id"], "name": p["name"], "lvl": lvl, "xp": cur, "need": need, "elo": p["elo"],
         "selo": p["season"]["elo"], "sw": p["season"]["wins"], "sl": p["season"]["losses"],
         "games": p["games"], "wins": p["wins"], "losses": p["losses"], "best": p["best_streak"],
         "streak": p["streak"], "pots": p["pots"], "shots": p["shots"], "fouls": p["fouls"],
         "medals": sorted(p["medals"], key=lambda k: p["medals"][k]), "titles": p["titles"], "eq": p["eq"],
         "botw": p.get("botw", {}), "pk": pk_ensure(p)}
    if p["vs"]:
        fid, rec = max(p["vs"].items(), key=lambda kv: kv[1][0] - kv[1][1])
        if fid in profiles and rec[0] > rec[1]:
            o["freg"] = {"name": profiles[fid]["name"], "w": rec[0], "l": rec[1]}
    if full:
        o["prefs"] = p.get("prefs", {"dicas": True})
        o["coins"] = p["coins"]
        o["inv"] = p["inv"]
    return o


def ranking():
    ps = list(profiles.values())
    for p in ps:
        ensure_season(p)
    mes = sorted([p for p in ps if p["season"]["games"] > 0], key=lambda p: (-p["season"]["elo"], -p["season"]["wins"]))
    geral = sorted([p for p in ps if p["games"] > 0], key=lambda p: (-p["elo"], -p["wins"]))
    row = lambda p, m: {"id": p["id"], "name": p["name"], "lvl": level_of(p["xp"])[0],
                        "pts": p["season"]["elo"] if m else p["elo"],
                        "w": p["season"]["wins"] if m else p["wins"], "l": p["season"]["losses"] if m else p["losses"]}
    for p in ps:
        pk_ensure(p)
    pmes = sorted([p for p in ps if p["pk"]["season"]["games"] > 0], key=lambda p: (-p["pk"]["season"]["elo"], -p["pk"]["season"]["wins"]))
    pger = sorted([p for p in ps if p["pk"]["games"] > 0], key=lambda p: (-p["pk"]["elo"], -p["pk"]["wins"]))
    prow = lambda p, m: {"id": p["id"], "name": p["name"], "lvl": level_of(p["xp"])[0],
                         "pts": p["pk"]["season"]["elo"] if m else p["pk"]["elo"],
                         "w": p["pk"]["season"]["wins"] if m else p["pk"]["wins"],
                         "l": (p["pk"]["season"]["games"] - p["pk"]["season"]["wins"]) if m else (p["pk"]["games"] - p["pk"]["wins"])}
    return {"mes": [row(p, 1) for p in mes[:30]], "geral": [row(p, 0) for p in geral[:30]],
            "pk_mes": [prow(p, 1) for p in pmes[:30]], "pk_geral": [prow(p, 0) for p in pger[:30]],
            "season": season_label(meta["season"]), "champs": meta["champs"][:6]}


def prof_of(tok):
    u = users.get(tok)
    return profiles.get(u["pid"]) if u else None


def uname(tok):
    p = prof_of(tok)
    return p["name"] if p else "?"


def is_on(tok):
    u = users.get(tok)
    return bool(u) and now() - u["seen"] < ONLINE


def pubroom(r):
    seats = []
    for i, t in enumerate(r["seats"]):
        b = r.get("bot")
        if b and b["seat"] == i:
            seats.append({"name": BOTS[b["lvl"]][0], "on": True, "lvl": b["lvl"], "cue": BOTS[b["lvl"]][1], "pid": "", "bot": b["lvl"]})
            continue
        p = prof_of(t) if t else None
        seats.append({"name": p["name"], "on": is_on(t), "lvl": level_of(p["xp"])[0], "cue": p["eq"]["cue"],
                      "pid": p["id"]} if p else None)
    return {"v": r["v"], "seats": seats, "game": r["game"], "last": r.get("last")}


def lobby():
    t0 = now()
    us = []
    for tok, u in users.items():
        p = profiles.get(u["pid"])
        if p and t0 - u["seen"] < ONLINE and not any(x["id"] == p["id"] for x in us):
            st = "livre" if not u["room"] else ("jogando" if u["seat"] >= 0 else "assistindo")
            us.append({"id": p["id"], "name": p["name"], "st": st, "lvl": level_of(p["xp"])[0]})
    us.sort(key=lambda x: x["name"].lower())
    rs = []
    for rid, r in rooms.items():
        w = sum(1 for u in users.values() if u["room"] == rid and u["seat"] < 0)
        if r.get("kind") == "poker":
            rs.append({"id": rid, "poker": True, "names": [p["name"] for p in r["ps"] if p], "phase": r["phase"], "watch": w})
        else:
            rs.append({"id": rid, "names": [BOTS[r["bot"]["lvl"]][0] if r.get("bot") and r["bot"]["seat"] == i else (uname(t) if t else "(vago)") for i, t in enumerate(r["seats"])], "watch": w})
    return {"users": us, "rooms": rs, "feed": meta["feed"][:12], "rank": ranking()}


def leave(tok):
    u = users.get(tok)
    if not u or not u["room"]:
        return
    rid = u["room"]
    r = rooms.get(rid)
    u["room"] = None
    u["seat"] = -1
    if not r:
        return
    if r.get("kind") == "poker":
        pk_leave(r, tok)
        if not any(r["seats"]):
            for x in users.values():
                if x["room"] == rid:
                    x["room"] = None
                    x["seat"] = -1
            rooms.pop(rid, None)
        return
    for i, t in enumerate(r["seats"]):
        if t == tok:
            r["seats"][i] = None
            g = r["game"]
            if g and g.get("phase") != "over":
                g["msg"] = "%s saiu da mesa." % uname(tok)
            r["v"] += 1
    if not any(r["seats"]):
        for x in users.values():
            if x["room"] == rid:
                x["room"] = None
                x["seat"] = -1
        rooms.pop(rid, None)


def prune():
    t0 = now()
    for tok in [t for t, u in users.items() if t0 - u["seen"] > FORGET]:
        leave(tok)
        users.pop(tok, None)
        LV[0] += 1
    for tok in [t for t, i in invites.items() if t0 - i["at"] > 30 or not is_on(i["from"])]:
        invites.pop(tok, None)


def session(tok):
    """Reconhece o aparelho pelo token salvo, mesmo depois do servidor reiniciar."""
    if not tok:
        return None
    u = users.get(tok)
    if u:
        return u
    for p in profiles.values():
        if tok in p["tokens"]:
            u = users[tok] = {"pid": p["id"], "seen": now(), "room": None, "seat": -1}
            LV[0] += 1
            return u
    return None


# ---------------- resultado das jogadas ----------------
def grp_balls(g):
    return [1, 2, 3, 4, 5, 6, 7] if g == "s" else [9, 10, 11, 12, 13, 14, 15]


def on_result(r, old, new):
    tr = r.get("track")
    if not tr:
        tr = r["track"] = {"pots": [0, 0], "shots": [0, 0], "fouls": [0, 0], "maxdef": [0, 0], "run": [0, 0], "medals": [[], []]}
    s = old.get("turn", 0)
    ps = [prof_of(t) if t else None for t in r["seats"]]
    newly = (new.get("potted") or [])[len(old.get("potted") or []):]
    gr = (new.get("groups") or [None, None])[s]
    own = [n for n in newly if n != 8 and (gr is None or (n < 8) == (gr == "s"))]
    if 8 in newly and new.get("phase") == "over" and (new.get("over") or {}).get("w") == s:
        own.append(8)
    tr["shots"][s] += 1
    tr["pots"][s] += len(own)
    foul = str(new.get("msg", "")).startswith("Falta")
    if foul:
        tr["fouls"][s] += 1
    p = ps[s] if not r.get("bot") else None
    if p:
        if old.get("isBreak") and own:
            give_medal(p, "abertura", tr["medals"][s])
        if len(own) >= 2:
            give_medal(p, "duas", tr["medals"][s])
    if own and not foul and new.get("turn") == s:
        tr["run"][s] += len(own)
        if tr["run"][s] >= 4 and p and not r.get("bot"):
            give_medal(p, "na_mesa", tr["medals"][s])
    else:
        tr["run"][s] = 0
    gs = new.get("groups") or [None, None]
    if gs[0] and gs[1]:
        pot = set(new.get("potted") or [])
        rem = [sum(1 for n in grp_balls(gs[i]) if n not in pot) for i in (0, 1)]
        for i in (0, 1):
            tr["maxdef"][i] = max(tr["maxdef"][i], rem[i] - rem[1 - i])
    if new.get("phase") == "over" and new.get("over"):
        finish(r, new, ps, tr)


def finish(r, g, ps, tr):
    w = g["over"]["w"]
    l = 1 - w
    pw, pl = ps[w], ps[l]
    r["track"] = None
    if r.get("bot"):
        bs = r["bot"]["seat"]
        hs = 1 - bs
        h = ps[hs]
        if not h:
            r["last"] = None
            return
        lvl = r["bot"]["lvl"]
        won = w == hs
        lvl0 = level_of(h["xp"])[0]
        xp = 10 + tr["pots"][hs] * 3 + (12 * lvl if won else 0)
        coins = 5 + tr["pots"][hs] + (10 * lvl if won else 0)
        h["xp"] += xp
        h["coins"] += coins
        bw = h.setdefault("botw", {})
        if won:
            bw[str(lvl)] = bw.get(str(lvl), 0) + 1
            if lvl >= 3:
                feed("%s venceu o %s" % (h["name"], BOTS[lvl][0]))
        lvl1 = level_of(h["xp"])[0]
        if lvl1 > lvl0:
            feed("%s subiu para o nível %d" % (h["name"], lvl1))
        touch(h)
        c = [None, None]
        c[hs] = {"xp": xp, "coins": coins, "medals": [], "lvl": lvl1, "up": lvl1 > lvl0, "pts": 0, "total": h["season"]["elo"], "treino": True}
        r["last"] = {"id": secrets.token_hex(3), "w": w, "c": c}
        return
    if not pw or not pl or pw["id"] == pl["id"]:
        r["last"] = None
        return
    for p in (pw, pl):
        ensure_season(p)
    pos_antes = [x["id"] for x in ranking()["mes"]]
    ch = {}
    for key, get in (("elo", lambda p: p["elo"]), ("selo", lambda p: p["season"]["elo"])):
        ew = 1 / (1 + 10 ** ((get(pl) - get(pw)) / 400))
        d = max(4, round(32 * (1 - ew)))
        if key == "elo":
            pw["elo"] += d
            pl["elo"] = max(100, pl["elo"] - d)
        else:
            pw["season"]["elo"] += d
            pl["season"]["elo"] = max(100, pl["season"]["elo"] - d)
            ch["d"] = d
    for i, p, won in ((w, pw, True), (l, pl, False)):
        lvl0 = level_of(p["xp"])[0]
        xp = 20 + tr["pots"][i] * 5 + (30 if won else 0)
        coins = 15 + tr["pots"][i] * 2 + (50 if won else 0)
        p["xp"] += xp
        p["coins"] += coins
        p["games"] += 1
        p["season"]["games"] += 1
        p["pots"] += tr["pots"][i]
        p["shots"] += tr["shots"][i]
        p["fouls"] += tr["fouls"][i]
        opp = pl if won else pw
        rec = p["vs"].setdefault(opp["id"], [0, 0])
        if won:
            p["wins"] += 1
            p["season"]["wins"] += 1
            p["streak"] += 1
            p["best_streak"] = max(p["best_streak"], p["streak"])
            rec[0] += 1
        else:
            p["losses"] += 1
            p["season"]["losses"] += 1
            p["streak"] = 0
            rec[1] += 1
        got = tr["medals"][i]
        if won:
            give_medal(p, "primeira", got)
            if tr["pots"][l] == 0 and (g.get("groups") or [None, None])[l]:
                give_medal(p, "mesa_limpa", got)
            if p["streak"] >= 3:
                give_medal(p, "embalado", got)
            if p["streak"] >= 5:
                give_medal(p, "imparavel", got)
            if tr["maxdef"][i] >= 4:
                give_medal(p, "virada", got)
            if p["wins"] >= 10:
                give_medal(p, "matador", got)
        if p["games"] >= 50:
            give_medal(p, "veterano", got)
        lvl1 = level_of(p["xp"])[0]
        ch[i] = {"xp": xp, "coins": coins, "medals": list(got), "lvl": lvl1, "up": lvl1 > lvl0,
                 "pts": (ch["d"] if won else -ch["d"]), "total": p["season"]["elo"]}
        if lvl1 > lvl0:
            feed("%s subiu para o nível %d" % (p["name"], lvl1))
        touch(p)
    feed("%s venceu %s (+%d pts)" % (pw["name"], pl["name"], ch["d"]))
    pos_depois = [x["id"] for x in ranking()["mes"]]
    if pw["id"] in pos_depois:
        nova = pos_depois.index(pw["id"]) + 1
        antiga = pos_antes.index(pw["id"]) + 1 if pw["id"] in pos_antes else 999
        if nova < antiga and nova <= 3:
            feed("%s subiu para %dº no ranking do mês" % (pw["name"], nova))
    r["last"] = {"id": secrets.token_hex(3), "w": w, "c": [ch.get(0), ch.get(1)]}


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def out(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            return self.out(200, PAGE.encode("utf-8"), "text/html")
        if u.path == "/healthz":
            return self.out(200, {"ok": 1})
        if u.path == "/profile":
            pid = parse_qs(u.query).get("id", [""])[0]
            with lock:
                p = profiles.get(pid)
                return self.out(200, pub_profile(p) if p else {"err": "Perfil não encontrado"})
        if u.path == "/s":
            q = parse_qs(u.query)

            def num(k):
                try:
                    return int(q.get(k, ["0"])[0])
                except ValueError:
                    return 0
            v, a, lv = num("v"), num("a"), num("lv")
            em_saguao = q.get("l") == ["1"]
            espera = q.get("w") == ["1"]
            tok = self.headers.get("X-T", "")
            limite = now() + (5 if em_saguao else 8)
            with lock:
                check_season()
                session(tok)

                def pronto():
                    me = users.get(tok)
                    if not me:
                        return LV[0] != lv
                    if tok in notes:
                        return True
                    if em_saguao:
                        return me["room"] is not None or LV[0] != lv
                    r = rooms.get(me["room"])
                    return (not r) or r["v"] != v or r["aseq"] != a
                prune()
                if espera:
                    while not pronto() and now() < limite:
                        if tok in users:
                            users[tok]["seen"] = now()
                        cond.wait(max(0.05, limite - now()))
                o = {"now": now(), "lv": LV[0]}
                me = users.get(tok)
                p = prof_of(tok)
                if me and p:
                    me["seen"] = now()
                    o["me"] = {"id": p["id"], "room": me["room"], "seat": me["seat"], "name": p["name"]}
                    if em_saguao:
                        o["prof"] = pub_profile(p, True)
                    r = rooms.get(me["room"])
                    if r:
                        if v != r["v"]:
                            o["room"] = view(r, tok)
                        o["aim"] = r["aim"]
                        o["as"] = r["aseq"]
                    inv = invites.get(tok)
                    if inv:
                        o["invite"] = {"name": uname(inv["from"]), "left": max(0, int(30 - (now() - inv["at"]))), "game": inv.get("game", "pool")}
                    if tok in notes:
                        o["note"] = notes.pop(tok)
                if em_saguao or q.get("u") == ["1"]:
                    o["lobby"] = lobby()
            return self.out(200, o)
        self.out(404, {"err": "não encontrado"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > 1_000_000:
            return self.out(413, {"err": "grande demais"})
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.out(400, {"err": "json inválido"})
        p_ = urlparse(self.path).path
        tok = str(d.get("token") or "")
        with lock:
            cond.notify_all()
            if p_ != "/aim":
                LV[0] += 1
            if p_ == "/login":
                nome = " ".join(str(d.get("name") or "").split())[:16]
                pin = str(d.get("pin") or "")
                if not tok or not nome:
                    return self.out(400, {"err": "Digite seu nome"})
                if not (pin.isdigit() and len(pin) == 4):
                    return self.out(400, {"err": "O PIN tem que ter 4 números"})
                f = fails.get(nome.lower())
                if f and f[0] >= 5 and now() - f[1] < 300:
                    return self.out(429, {"err": "Muitas tentativas. Espere 5 minutos."})
                p = next((x for x in profiles.values() if x["name"].lower() == nome.lower()), None)
                novo = False
                if p:
                    if p["pin"] != hpin(p["id"], pin):
                        f = fails.setdefault(nome.lower(), [0, now()])
                        if now() - f[1] > 300:
                            f[0], f[1] = 0, now()
                        f[0] += 1
                        return self.out(403, {"err": "PIN errado para esse nome. Se não é você, escolha outro nome."})
                    fails.pop(nome.lower(), None)
                else:
                    p = new_profile(nome, pin)
                    profiles[p["id"]] = p
                    novo = True
                    feed("%s entrou na turma" % nome)
                old = users.get(tok)
                if old and old["pid"] != p["id"]:
                    leave(tok)
                    users.pop(tok, None)
                if tok not in p["tokens"]:
                    p["tokens"] = (p["tokens"] + [tok])[-6:]
                users.setdefault(tok, {"pid": p["id"], "seen": now(), "room": None, "seat": -1})
                touch(p)
                return self.out(200, {"ok": 1, "novo": novo})
            if p_ == "/logout":
                u = users.get(tok)
                if u:
                    leave(tok)
                    p = profiles.get(u["pid"])
                    if p and tok in p["tokens"]:
                        p["tokens"].remove(tok)
                        touch(p)
                    users.pop(tok, None)
                return self.out(200, {"ok": 1})
            me = session(tok)
            p = prof_of(tok)
            if not me or not p:
                return self.out(403, {"err": "Entre com seu nome e PIN primeiro"})
            me["seen"] = now()

            # ---- loja ----
            if p_ == "/buy":
                it = SHOPMAP.get(d.get("item"))
                if not it:
                    return self.out(404, {"err": "Item não existe"})
                if it["id"] in p["inv"]:
                    return self.out(409, {"err": "Você já tem esse item"})
                if level_of(p["xp"])[0] < it["lvl"]:
                    return self.out(409, {"err": "Precisa do nível %d" % it["lvl"]})
                if p["coins"] < it["price"]:
                    return self.out(409, {"err": "Moedas insuficientes"})
                p["coins"] -= it["price"]
                p["inv"].append(it["id"])
                p["eq"][it["t"]] = it["id"]
                p["buys"] = p.get("buys", 0) + 1
                got = []
                if p["buys"] >= 3:
                    give_medal(p, "colecionador", got)
                feed("%s comprou %s" % (p["name"], it["name"]))
                touch(p)
                return self.out(200, {"ok": 1, "prof": pub_profile(p, True), "medals": got})
            if p_ == "/pref":
                pr = p.setdefault("prefs", {})
                if "dicas" in d:
                    pr["dicas"] = bool(d.get("dicas"))
                touch(p)
                return self.out(200, {"ok": 1, "prof": pub_profile(p, True)})
            if p_ == "/equip":
                it = SHOPMAP.get(d.get("item"))
                if not it or it["id"] not in p["inv"]:
                    return self.out(409, {"err": "Você não tem esse item"})
                p["eq"][it["t"]] = it["id"]
                touch(p)
                r = rooms.get(me["room"])
                if r:
                    r["v"] += 1
                return self.out(200, {"ok": 1, "prof": pub_profile(p, True)})

            # ---- saguão ----
            if p_ == "/invite":
                alvo = next((t for t, u in users.items() if u["pid"] == d.get("to") and is_on(t)), None)
                if not alvo or users[alvo]["pid"] == p["id"]:
                    return self.out(409, {"err": "Essa pessoa não está disponível"})
                if users[alvo]["room"]:
                    return self.out(409, {"err": "Essa pessoa já está numa mesa"})
                minha = rooms.get(me["room"])
                if minha and minha.get("kind") == "poker":
                    if minha["phase"] != "wait":
                        return self.out(409, {"err": "A partida já começou"})
                    if all(minha["ps"]):
                        return self.out(409, {"err": "A mesa está cheia. Tire um robô para abrir lugar."})
                    invites[alvo] = {"from": tok, "at": now(), "room": me["room"], "game": "poker"}
                    return self.out(200, {"ok": 1})
                invites[alvo] = {"from": tok, "at": now()}
                return self.out(200, {"ok": 1})
            if p_ == "/answer":
                inv = invites.pop(tok, None)
                if not inv:
                    return self.out(409, {"err": "O convite expirou"})
                de = inv["from"]
                if not d.get("ok"):
                    notes[de] = "%s recusou o convite." % p["name"]
                    return self.out(200, {"ok": 1})
                if inv.get("room"):
                    r = rooms.get(inv["room"])
                    if not r or r["phase"] != "wait":
                        return self.out(409, {"err": "Essa mesa já começou ou acabou"})
                    free = [k for k in range(PK_SEATS) if not r["ps"][k]]
                    if not free:
                        return self.out(409, {"err": "A mesa encheu"})
                    leave(tok)
                    pk_seat_player(r, free[0], tok=tok)
                    me.update(room=inv["room"], seat=free[0])
                    r["v"] += 1
                    notes[de] = "%s entrou na mesa de poker!" % p["name"]
                    return self.out(200, {"ok": 1})
                if not is_on(de) or users[de]["room"]:
                    return self.out(409, {"err": "Quem chamou não está mais disponível"})
                leave(tok)
                rid = secrets.token_hex(3)
                rooms[rid] = {"v": 1, "seats": [de, tok], "game": None, "aim": None, "aseq": 0}
                users[de].update(room=rid, seat=0)
                me.update(room=rid, seat=1)
                notes[de] = "%s aceitou! Boa partida." % p["name"]
                return self.out(200, {"ok": 1})
            if p_ == "/bot":
                try:
                    lvl = int(d.get("lvl"))
                except (TypeError, ValueError):
                    lvl = 0
                if lvl not in BOTS:
                    return self.out(400, {"err": "Nível de robô inválido"})
                leave(tok)
                invites.pop(tok, None)
                rid = secrets.token_hex(3)
                rooms[rid] = {"v": 1, "seats": [tok, None], "game": None, "aim": None, "aseq": 0, "bot": {"seat": 1, "lvl": lvl}}
                me.update(room=rid, seat=0)
                return self.out(200, {"ok": 1})
            if p_ == "/watch":
                if d.get("room") not in rooms:
                    return self.out(409, {"err": "Essa mesa acabou"})
                leave(tok)
                me.update(room=d.get("room"), seat=-1)
                return self.out(200, {"ok": 1})
            if p_ == "/leave":
                leave(tok)
                return self.out(200, {"ok": 1})

            if p_.startswith("/pk/"):
                resp = pk_route(self, p_, d, tok, me, p)
                if resp is not None:
                    return resp
                return self.out(404, {"err": "não encontrado"})

            # ---- mesa ----
            r = rooms.get(me["room"])
            if not r:
                return self.out(409, {"err": "Você não está numa mesa"})
            seat = r["seats"].index(tok) if tok in r["seats"] else -1
            g = r["game"]
            age = seat  # quem está agindo (o humano pode agir pelo robô)
            if r.get("bot") and seat >= 0 and g and g.get("turn") == r["bot"]["seat"]:
                age = r["bot"]["seat"]
            if p_ == "/aim":
                if g and g.get("phase") == "aim" and age == g.get("turn"):
                    r["aim"] = d.get("aim")
                    r["aseq"] += 1
                return self.out(200, {"ok": 1})
            if p_ == "/timeout":
                if not g or g.get("phase") != "aim" or now() < g.get("deadline", 1e18):
                    return self.out(409, {"err": "ainda não"})
                o_ = 1 - g["turn"]
                g["turn"] = o_
                g["hand"] = True
                g["msg"] = "Tempo esgotado! Bola na mão para %s." % (uname(r["seats"][o_]) if r["seats"][o_] else "Jogador %d" % (o_ + 1))
                r["aim"] = None
                if r.get("track"):
                    r["track"]["run"][1 - o_] = 0
            elif p_ == "/new":
                if seat < 0:
                    return self.out(403, {"err": "Só quem está jogando pode iniciar"})
                if g and g.get("phase") == "moving":
                    return self.out(409, {"err": "Espere as bolas pararem"})
                r["game"] = d.get("game")
                r["aim"] = None
                r["last"] = None
                r["track"] = None
            elif p_ == "/shot":
                if not g or g.get("phase") != "aim" or age != g.get("turn"):
                    return self.out(409, {"err": "Não é sua vez"})
                g["phase"] = "moving"
                g["shot"] = d.get("shot")
                r["aim"] = None
            elif p_ == "/result":
                if not g or g.get("phase") != "moving" or seat < 0 or (g.get("shot") or {}).get("id") != d.get("id"):
                    return self.out(409, {"err": "ignorado"})
                new = d.get("game") or {}
                try:
                    on_result(r, g, new)
                except Exception as e:
                    print("Erro ao contar pontos:", e, flush=True)
                r["game"] = new
            else:
                return self.out(404, {"err": "não encontrado"})
            g = r["game"]
            if g and g.get("phase") == "aim":
                g["deadline"] = now() + TURN
            r["v"] += 1
            o = {"room": view(r, tok), "now": now()}
        self.out(200, o)


class Servidor(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def meu_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()




# =====================================================================
#                              POKER
# =====================================================================
import random as _random

RNG = _random.SystemRandom()
PK_SEATS = 6
PK_START = 1000
PK_TURN = 30
BLINDS = [(10, 20), (15, 30), (25, 50), (40, 80), (60, 120), (100, 200), (150, 300), (250, 500), (400, 800), (600, 1200)]
HANDS_PER_LEVEL = 5
PK_BOTS = {1: "Fácil", 2: "Médio", 3: "Difícil", 4: "Mestre"}
BOT_NAMES = ["Robô Ás", "Robô Valete", "Robô Coringa", "Robô Dama", "Robô Rei", "Robô Blefe", "Robô Ficha"]
HAND_NAMES = ["Carta alta", "Um par", "Dois pares", "Trinca", "Sequência", "Flush", "Full house", "Quadra", "Straight flush"]
RANK_NAME = {2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "10", 11: "Valete", 12: "Dama", 13: "Rei", 14: "Ás"}
PK_MEDALS = {
    "pk_mesa": ("Dono da mesa", "Venceu uma mesa de poker"),
    "pk_blefe": ("Blefe vencedor", "Levou o pote com carta alta, todo mundo correu"),
    "pk_allin": ("All-in salvador", "Ganhou um all-in no showdown"),
    "pk_quadra": ("Quadra", "Ganhou uma mão com quadra ou melhor"),
    "pk_sf": ("Sequência de ouro", "Ganhou com straight flush"),
}
MEDALS.update(PK_MEDALS)


def rank_of(c):
    return c // 4 + 2


def suit_of(c):
    return c % 4


def _straight_top(rs):
    s = set(rs)
    if 14 in s:
        s.add(1)
    for top in range(14, 4, -1):
        if all((top - k) in s for k in range(5)):
            return top
    return 0


def evaluate(cards):
    """Avalia de 5 a 7 cartas. Retorna tupla comparável (categoria, desempates...)."""
    ranks = sorted((rank_of(c) for c in cards), reverse=True)
    cnt = {}
    for r in ranks:
        cnt[r] = cnt.get(r, 0) + 1
    suits = {}
    for c in cards:
        suits.setdefault(suit_of(c), []).append(rank_of(c))
    flush = None
    for s, rs in suits.items():
        if len(rs) >= 5:
            flush = sorted(rs, reverse=True)
    if flush:
        sf = _straight_top(flush)
        if sf:
            return (8, sf)
    groups = sorted(cnt.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    if groups[0][1] == 4:
        q = groups[0][0]
        return (7, q, max(r for r in ranks if r != q))
    trips = sorted([r for r, n in cnt.items() if n == 3], reverse=True)
    pairs = sorted([r for r, n in cnt.items() if n == 2], reverse=True)
    if trips and (len(trips) > 1 or pairs):
        t = trips[0]
        p = max([x for x in trips[1:]] + pairs)
        return (6, t, p)
    if flush:
        return (5,) + tuple(flush[:5])
    st = _straight_top(ranks)
    if st:
        return (4, st)
    if trips:
        t = trips[0]
        k = [r for r in ranks if r != t][:2]
        return (3, t) + tuple(k)
    if len(pairs) >= 2:
        a, b = pairs[0], pairs[1]
        k = [r for r in ranks if r != a and r != b][:1]
        return (2, a, b) + tuple(k)
    if pairs:
        p = pairs[0]
        k = [r for r in ranks if r != p][:3]
        return (1, p) + tuple(k)
    return (0,) + tuple(ranks[:5])


def hand_name(ev):
    c = ev[0]
    if c == 8:
        return "Royal flush" if ev[1] == 14 else "Straight flush"
    if c == 7:
        return "Quadra de " + RANK_NAME[ev[1]]
    if c == 6:
        return "Full house (%s e %s)" % (RANK_NAME[ev[1]], RANK_NAME[ev[2]])
    if c == 5:
        return "Flush"
    if c == 4:
        return "Sequência até o " + RANK_NAME[ev[1]]
    if c == 3:
        return "Trinca de " + RANK_NAME[ev[1]]
    if c == 2:
        return "Dois pares (%s e %s)" % (RANK_NAME[ev[1]], RANK_NAME[ev[2]])
    if c == 1:
        return "Par de " + RANK_NAME[ev[1]]
    return "Carta alta " + RANK_NAME[ev[1]]


def equity(hole, board, n_opp, iters):
    """Chance de vencer por simulação (Monte Carlo)."""
    if n_opp <= 0:
        return 1.0
    known = set(hole) | set(board)
    rest = [c for c in range(52) if c not in known]
    need = 5 - len(board)
    win = 0.0
    for _ in range(iters):
        draw = RNG.sample(rest, need + 2 * n_opp)
        b = list(board) + draw[:need]
        mine = evaluate(list(hole) + b)
        best_opp = None
        tie = 0
        lost = False
        for k in range(n_opp):
            o = evaluate(draw[need + 2 * k: need + 2 * k + 2] + b)
            if o > mine:
                lost = True
                break
            if o == mine:
                tie += 1
        if not lost:
            win += 1.0 / (1 + tie)
    return win / iters


# ---------------- mesa ----------------
def pk_new_room(host_tok):
    rid = secrets.token_hex(3)
    r = {"v": 1, "kind": "poker", "seats": [None] * PK_SEATS, "host": host_tok, "ps": [None] * PK_SEATS,
         "phase": "wait", "hand": 0, "dealer": -1, "board": [], "deck": [], "turn": None, "deadline": 0,
         "cur_bet": 0, "min_raise": 0, "blind_lvl": 0, "blinds": BLINDS[0], "result": None, "next_at": 0,
         "bot_at": 0, "ranked": False, "last": None, "aim": None, "aseq": 0, "places": [], "game": None, "msg": "",
         "stats": {}}
    rooms[rid] = r
    return rid, r


def pk_seat_player(r, i, tok=None, bot=None):
    if bot:
        used = {p["name"].split(" (")[0] for p in r["ps"] if p}
        nm = next((n for n in BOT_NAMES if n not in used), "Robô")
        name = "%s (%s)" % (nm, PK_BOTS[bot])
        pid = ""
    else:
        p = prof_of(tok)
        name = p["name"] if p else "?"
        pid = p["id"] if p else ""
    r["ps"][i] = {"tok": tok, "bot": bot, "name": name, "pid": pid, "chips": PK_START, "cards": [], "folded": False,
                  "allin": False, "bet": 0, "total": 0, "acted": False, "out": False, "place": 0, "away": False,
                  "last": "", "show": False}
    r["seats"][i] = tok


def pk_humans(r):
    return [p for p in r["ps"] if p and not p["bot"]]


def pk_alive(r):
    return [i for i, p in enumerate(r["ps"]) if p and not p["out"]]


def pk_next(r, i, cond):
    n = PK_SEATS
    for k in range(1, n + 1):
        j = (i + k) % n
        p = r["ps"][j]
        if p and cond(p):
            return j
    return None


def pk_can_act(p):
    return not p["out"] and not p["folded"] and not p["allin"]


def pk_in_hand(p):
    return not p["out"] and not p["folded"]


def pk_put(r, i, amt):
    p = r["ps"][i]
    amt = max(0, min(amt, p["chips"]))
    p["chips"] -= amt
    p["bet"] += amt
    p["total"] += amt
    if p["chips"] == 0:
        p["allin"] = True
    return amt


def pk_start_game(r):
    for i, p in enumerate(r["ps"]):
        if p:
            p.update(chips=PK_START, out=False, place=0, folded=False, allin=False, bet=0, total=0, cards=[], last="", show=False)
    r["ranked"] = len(pk_humans(r)) >= 2
    r["hand"] = 0
    r["blind_lvl"] = 0
    r["places"] = []
    r["last"] = None
    r["stats"] = {i: {"won": 0, "best": -1} for i in range(PK_SEATS)}
    r["dealer"] = RNG.choice(pk_alive(r))
    r["phase"] = "play"
    pk_start_hand(r, first=True)


def pk_start_hand(r, first=False):
    alive = pk_alive(r)
    if len(alive) < 2:
        return pk_game_over(r)
    r["hand"] += 1
    lvl = min(len(BLINDS) - 1, (r["hand"] - 1) // HANDS_PER_LEVEL)
    if lvl != r["blind_lvl"]:
        r["blind_lvl"] = lvl
        r["msg"] = "Blinds subiram para %d/%d" % BLINDS[lvl]
    else:
        r["msg"] = ""
    r["blinds"] = BLINDS[lvl]
    if not first:
        r["dealer"] = pk_next(r, r["dealer"], lambda p: not p["out"])
    for p in r["ps"]:
        if p:
            p.update(cards=[], folded=p["out"], allin=False, bet=0, total=0, acted=False, last="", show=False)
    deck = list(range(52))
    RNG.shuffle(deck)
    r["deck"] = deck
    r["board"] = []
    r["result"] = None
    sb_amt, bb_amt = r["blinds"]
    if len(alive) == 2:
        sb = r["dealer"]
        bb = pk_next(r, sb, lambda p: not p["out"])
    else:
        sb = pk_next(r, r["dealer"], lambda p: not p["out"])
        bb = pk_next(r, sb, lambda p: not p["out"])
    r["sb"], r["bb"] = sb, bb
    pk_put(r, sb, sb_amt)
    r["ps"][sb]["last"] = "SB %d" % sb_amt
    pk_put(r, bb, bb_amt)
    r["ps"][bb]["last"] = "BB %d" % bb_amt
    for k in range(2):
        for i in alive:
            r["ps"][i]["cards"].append(r["deck"].pop())
    r["cur_bet"] = bb_amt
    r["min_raise"] = bb_amt
    r["phase"] = "play"
    r["turn"] = bb
    pk_after_change(r)


def pk_set_turn(r, i):
    r["turn"] = i
    if i is None:
        return
    p = r["ps"][i]
    r["deadline"] = now() + PK_TURN
    if p["bot"] or p["away"]:
        r["bot_at"] = now() + (0.4 if p["away"] else RNG.uniform(1.1, 2.4))


def pk_round_done(r):
    act = [p for p in r["ps"] if p and pk_can_act(p)]
    if any(not p["acted"] or p["bet"] < r["cur_bet"] for p in act):
        return False
    return True


def pk_after_change(r):
    """Depois de cada ação: decide se a mão acabou, se muda a rodada ou de quem é a vez."""
    inh = [i for i, p in enumerate(r["ps"]) if p and pk_in_hand(p)]
    if len(inh) == 1:
        return pk_finish_hand(r, showdown=False)
    can = [i for i in inh if pk_can_act(r["ps"][i])]
    if pk_round_done(r) or (len(can) <= 1 and all(r["ps"][i]["bet"] >= r["cur_bet"] for i in can)):
        return pk_next_street(r)
    cur = r["turn"] if r["turn"] is not None else r["bb"]
    nxt = pk_next(r, cur, lambda p: pk_can_act(p) and (not p["acted"] or p["bet"] < r["cur_bet"]))
    pk_set_turn(r, nxt)


def pk_next_street(r):
    for p in r["ps"]:
        if p:
            p["bet"] = 0
            p["acted"] = False
    r["cur_bet"] = 0
    r["min_raise"] = r["blinds"][1]
    nb = len(r["board"])
    if nb >= 5:
        return pk_finish_hand(r, showdown=True)
    r["deck"].pop()  # queima uma carta
    take = 3 if nb == 0 else 1
    for _ in range(take):
        r["board"].append(r["deck"].pop())
    inh = [i for i, p in enumerate(r["ps"]) if p and pk_in_hand(p)]
    can = [i for i in inh if pk_can_act(r["ps"][i])]
    if len(can) <= 1:
        # todo mundo all-in: abre as cartas com uma pausa entre as rodadas
        for i in inh:
            r["ps"][i]["show"] = True
        r["turn"] = None
        r["phase"] = "runout"
        r["next_at"] = now() + 1.6
        return
    r["phase"] = "play"
    for p in r["ps"]:
        if p and not p["folded"] and not p["out"] and not p["allin"]:
            p["last"] = ""
    pk_set_turn(r, pk_next(r, r["dealer"], pk_can_act))


def pk_pots(r):
    contrib = [(i, p["total"]) for i, p in enumerate(r["ps"]) if p and p["total"] > 0]
    levels = sorted({t for _, t in contrib})
    pots, prev = [], 0
    for lv in levels:
        amt = sum(min(t, lv) - min(t, prev) for _, t in contrib)
        elig = [i for i, t in contrib if t >= lv and pk_in_hand(r["ps"][i])]
        if amt > 0:
            if pots and pots[-1]["elig"] == elig:
                pots[-1]["amt"] += amt
            else:
                pots.append({"amt": amt, "elig": elig})
        prev = lv
    return pots


def pk_finish_hand(r, showdown):
    inh = [i for i, p in enumerate(r["ps"]) if p and pk_in_hand(p)]
    res = {"pots": [], "show": showdown, "hands": {}}
    total_pot = sum(p["total"] for p in r["ps"] if p)
    if not showdown:
        w = inh[0]
        r["ps"][w]["chips"] += total_pot
        res["pots"].append({"amt": total_pot, "win": [w], "hand": ""})
        p = r["ps"][w]
        st = r["stats"].setdefault(w, {"won": 0, "best": -1})
        st["won"] += 1
        # blefe: levou com carta alta depois de apostar/aumentar
        if len(r["board"]) >= 3 and p["cards"] and evaluate(p["cards"] + r["board"])[0] == 0 and p["last"].startswith(("Aumentou", "All-in", "Apostou")):
            pk_medal(r, w, "pk_blefe")
    else:
        evs = {i: evaluate(r["ps"][i]["cards"] + r["board"]) for i in inh}
        for i in inh:
            r["ps"][i]["show"] = True
            res["hands"][i] = hand_name(evs[i])
        for pot in pk_pots(r):
            best = max(evs[i] for i in pot["elig"])
            ws = [i for i in pot["elig"] if evs[i] == best]
            share, rem = divmod(pot["amt"], len(ws))
            for k, i in enumerate(sorted(ws, key=lambda j: (j - r["dealer"] - 1) % PK_SEATS)):
                r["ps"][i]["chips"] += share + (1 if k < rem else 0)
            res["pots"].append({"amt": pot["amt"], "win": ws, "hand": hand_name(best)})
            for i in ws:
                st = r["stats"].setdefault(i, {"won": 0, "best": -1})
                st["won"] += 1
                st["best"] = max(st["best"], best[0])
                if best[0] >= 7:
                    pk_medal(r, i, "pk_quadra")
                if best[0] == 8:
                    pk_medal(r, i, "pk_sf")
                if r["ps"][i]["allin"] and len(inh) >= 2:
                    pk_medal(r, i, "pk_allin")
    r["result"] = res
    r["turn"] = None
    r["phase"] = "show"
    for pt in res["pots"]:
        for w in pt["win"]:
            q = r["ps"][w]
            if q and q["bot"] and RNG.random() < (0.45 if pt["amt"] >= 8 * r["blinds"][1] else 0.15):
                q["say"] = {"k": RNG.choice([0, 3, 6, 9]), "t": now() + 0.8}
    r["next_at"] = now() + (5.5 if showdown else 3.0)
    # eliminados nesta mão
    busted = [i for i, p in enumerate(r["ps"]) if p and not p["out"] and p["chips"] == 0]
    busted.sort(key=lambda i: r["ps"][i]["total"])
    left_n = len(pk_alive(r))
    for i in busted:
        r["ps"][i]["out"] = True
        r["ps"][i]["place"] = left_n
        r["places"].append(i)
        left_n -= 1


def pk_medal(r, i, key):
    p = r["ps"][i]
    if not r["ranked"] or not p or p["bot"]:
        return
    prof = profiles.get(p["pid"])
    if prof:
        got = r.setdefault("medals_now", {}).setdefault(str(i), [])
        give_medal(prof, key, got)


def pk_game_over(r):
    alive = pk_alive(r)
    if alive:
        w = alive[0]
        r["ps"][w]["place"] = 1
        r["places"].append(w)
    r["phase"] = "over"
    r["turn"] = None
    r["last"] = pk_rewards(r)


def pk_rewards(r):
    seats = [(i, p) for i, p in enumerate(r["ps"]) if p]
    n = len(seats)
    out = {"id": secrets.token_hex(3), "order": sorted([i for i, _ in seats], key=lambda i: r["ps"][i]["place"] or 99),
           "c": {}}
    humans = [(i, p) for i, p in seats if not p["bot"] and profiles.get(p["pid"])]
    medals_now = r.pop("medals_now", {})
    if r["ranked"]:
        # pontos por colocação, comparando cada par de pessoas (robôs não contam)
        delta = {i: 0 for i, _ in humans}
        for a in range(len(humans)):
            for b in range(a + 1, len(humans)):
                ia, pa = humans[a]
                ib, pb = humans[b]
                A, B = profiles[pa["pid"]], profiles[pb["pid"]]
                for X in (A, B):
                    pk_ensure(X)
                ea = 1 / (1 + 10 ** ((B["pk"]["season"]["elo"] - A["pk"]["season"]["elo"]) / 400))
                sa = 1.0 if pa["place"] < pb["place"] else 0.0
                k = 32 / max(1, len(humans) - 1)
                d = round(k * (sa - ea))
                delta[ia] += d
                delta[ib] -= d
    for i, p in humans:
        prof = profiles[p["pid"]]
        pk_ensure(prof)
        pk = prof["pk"]
        won = p["place"] == 1
        beaten = sum(1 for _, q in seats if q["place"] > p["place"])
        lvl0 = level_of(prof["xp"])[0]
        hands_won = r["stats"].get(i, {}).get("won", 0)
        if r["ranked"]:
            xp = 20 + 10 * beaten + (40 if won else 0) + 2 * hands_won
            coins = 15 + 8 * beaten + (50 if won else 0) + hands_won
            d = delta[i]
            pk["elo"] = max(100, pk["elo"] + d)
            pk["season"]["elo"] = max(100, pk["season"]["elo"] + d)
            pk["games"] += 1
            pk["season"]["games"] += 1
            if won:
                pk["wins"] += 1
                pk["season"]["wins"] += 1
                if n >= 3:
                    give_medal(prof, "pk_mesa", medals_now.setdefault(str(i), []))
        else:
            botlvl = max([q["bot"] for _, q in seats if q["bot"]] or [1])
            xp = 10 + 4 * beaten + (8 * botlvl if won else 0)
            coins = 5 + 3 * beaten + (8 * botlvl if won else 0)
            d = 0
            if won:
                bw = pk.setdefault("botw", {})
                bw[str(botlvl)] = bw.get(str(botlvl), 0) + 1
        pk["hands"] += hands_won
        pk["best"] = max(pk["best"], r["stats"].get(i, {}).get("best", -1))
        prof["xp"] += xp
        prof["coins"] += coins
        lvl1 = level_of(prof["xp"])[0]
        if lvl1 > lvl0:
            feed("%s subiu para o nível %d" % (prof["name"], lvl1))
        touch(prof)
        out["c"][str(i)] = {"xp": xp, "coins": coins, "pts": d, "total": pk["season"]["elo"], "place": p["place"],
                            "medals": medals_now.get(str(i), []), "lvl": lvl1, "up": lvl1 > lvl0, "treino": not r["ranked"]}
    wi = out["order"][0] if out["order"] else None
    if wi is not None:
        wname = r["ps"][wi]["name"]
        if r["ranked"]:
            feed("%s venceu a mesa de poker (%d jogadores)" % (wname, n))
        elif not r["ps"][wi]["bot"]:
            feed("%s venceu os robôs no poker" % wname)
    return out


def pk_ensure(prof):
    pk = prof.setdefault("pk", {"elo": 1000, "games": 0, "wins": 0, "hands": 0, "best": -1, "botw": {},
                                 "season": {"id": meta["season"], "elo": 1000, "wins": 0, "games": 0}})
    if pk["season"]["id"] != meta["season"]:
        pk["season"] = {"id": meta["season"], "elo": 1000, "wins": 0, "games": 0}
    return pk


# ---------------- ações ----------------
def pk_act(r, i, action, amount=0):
    p = r["ps"][i]
    if r["phase"] != "play" or r["turn"] != i or not p or not pk_can_act(p):
        return "Não é sua vez"
    to_call = r["cur_bet"] - p["bet"]
    if action == "fold":
        if to_call <= 0:
            action = "check"
        else:
            p["folded"] = True
            p["last"] = "Correu"
    if action == "check":
        if to_call > 0:
            return "Tem aposta para cobrir"
        p["last"] = "Mesa"
    elif action == "call":
        if to_call <= 0:
            p["last"] = "Mesa"
        else:
            put = pk_put(r, i, to_call)
            p["last"] = "All-in %d" % p["total"] if p["allin"] else "Cobriu %d" % put
    elif action in ("raise", "allin"):
        max_to = p["bet"] + p["chips"]
        target = max_to if action == "allin" else int(amount or 0)
        min_to = r["cur_bet"] + r["min_raise"]
        if target >= max_to:
            target = max_to
        elif target < min_to:
            return "O aumento mínimo é para %d" % min_to
        if target <= r["cur_bet"]:
            put = pk_put(r, i, target - p["bet"])
            p["last"] = "All-in %d" % p["total"] if p["allin"] else "Cobriu %d" % put
        else:
            inc = target - r["cur_bet"]
            was_bet = r["cur_bet"] == 0
            pk_put(r, i, target - p["bet"])
            if inc >= r["min_raise"]:
                r["min_raise"] = inc
            r["cur_bet"] = target
            for q in r["ps"]:
                if q and q is not p and pk_can_act(q):
                    q["acted"] = False
            p["last"] = "All-in %d" % p["total"] if p["allin"] else ("Apostou %d" if was_bet else "Aumentou %d") % target
    elif action != "fold":
        return "Ação inválida"
    p["acted"] = True
    pk_after_change(r)
    return None


def bot_decide(r, i):
    """Robô de poker. Fácil paga quase tudo; Mestre lê as apostas e aposta forte com mão boa."""
    p = r["ps"][i]
    lvl = p["bot"] or 2
    board = r["board"]
    opp = sum(1 for j, q in enumerate(r["ps"]) if q and j != i and pk_in_hand(q))
    eq = equity(p["cards"], board, opp, {1: 100, 2: 200, 3: 320, 4: 450}[lvl])
    to_call = r["cur_bet"] - p["bet"]
    pot = sum(q["total"] for q in r["ps"] if q)
    stack = p["chips"]
    odds = to_call / (pot + to_call) if to_call > 0 else 0
    e = eq + RNG.gauss(0, {1: .16, 2: .08, 3: .04, 4: .02}[lvl])
    # leitura: quem aposta alto costuma ter mão melhor que uma aleatória
    read = {1: 0.0, 2: .25, 3: .55, 4: .7}[lvl]
    facing = min(1.5, to_call / max(1, pot - to_call))
    e -= read * .22 * facing
    fair = 1.0 / (opp + 1)
    rel = (e - fair) / (1 - fair)
    river_or_turn = len(board) >= 4
    bb = r["blinds"][1]

    def bet(frac):
        tgt = r["cur_bet"] + max(r["min_raise"], int(pot * frac))
        tgt = max(bb, int(round(tgt / (bb / 2)) * (bb / 2)))
        if tgt - p["bet"] >= stack * .7:
            return ("allin", 0)
        return ("raise", tgt)

    if to_call == 0:
        vb = {1: .6, 2: .35, 3: .22, 4: .2}[lvl]
        size = {1: .4, 2: .55, 3: .65, 4: .7}[lvl] + (.3 if rel > .65 and lvl >= 3 else 0)
        if rel > vb and RNG.random() < {1: .5, 2: .8, 3: .9, 4: .92}[lvl]:
            return bet(size)
        if river_or_turn and opp <= 2 and RNG.random() < {1: 0, 2: .03, 3: .06, 4: .07}[lvl]:
            return bet(.6)
        return ("check", 0)
    margin = {1: -.12, 2: 0.0, 3: .02, 4: .03}[lvl]
    if lvl == 1 and to_call > stack * .25 and RNG.random() < .12:
        return ("fold", 0)
    if rel > {1: .8, 2: .6, 3: .48, 4: .45}[lvl]:
        if to_call >= stack * .45 or (rel > .75 and lvl >= 3 and RNG.random() < .3):
            return ("allin", 0)
        if RNG.random() < {1: .3, 2: .6, 3: .75, 4: .8}[lvl]:
            return bet({1: .6, 2: .7, 3: .85, 4: .9}[lvl])
        return ("call", 0)
    if e >= odds + margin:
        if to_call >= stack * .85 and rel < .3 and lvl >= 2:
            return ("fold", 0)
        return ("call", 0)
    return ("fold", 0)


def pk_tick():
    """Roda sozinho a cada fração de segundo: vez dos robôs, tempo esgotado e próxima mão."""
    changed = False
    t = now()
    for rid, r in list(rooms.items()):
        if r.get("kind") != "poker":
            continue
        try:
            if r["phase"] == "play" and r["turn"] is not None:
                i = r["turn"]
                p = r["ps"][i]
                offline = p and not p["bot"] and not p["away"] and not is_on(p["tok"]) and t >= r["deadline"] - PK_TURN + 4
                if p and ((p["bot"] or p["away"]) and t >= r["bot_at"] or offline):
                    if p["away"] or offline:
                        a = ("check", 0) if r["cur_bet"] - p["bet"] <= 0 else ("fold", 0)
                    else:
                        a = bot_decide(r, i)
                    err = pk_act(r, i, a[0], a[1])
                    if err:
                        pk_act(r, i, "call" if r["cur_bet"] - p["bet"] > 0 else "check")
                    changed = True
                    r["v"] += 1
                elif p and not p["bot"] and t >= r["deadline"]:
                    pk_act(r, i, "check" if r["cur_bet"] - p["bet"] <= 0 else "fold")
                    p["last"] += " (tempo)"
                    changed = True
                    r["v"] += 1
            elif r["phase"] == "runout" and t >= r["next_at"]:
                pk_next_street(r)
                if r["phase"] == "runout":
                    r["next_at"] = t + 1.6
                changed = True
                r["v"] += 1
            elif r["phase"] == "show" and t >= r["next_at"]:
                pk_start_hand(r)
                changed = True
                r["v"] += 1
        except Exception as e:
            print("Erro no poker:", e, flush=True)
    if changed:
        LV[0] += 1
        cond.notify_all()


def pk_loop():
    while True:
        time.sleep(0.2)
        with lock:
            pk_tick()


def pk_view(r, tok):
    me_i = r["seats"].index(tok) if tok in r["seats"] else -1
    seats = []
    for i, p in enumerate(r["ps"]):
        if not p:
            seats.append(None)
            continue
        mine = i == me_i
        reveal = mine or (p["show"] and not p["folded"])
        seats.append({"name": p["name"], "bot": p["bot"], "chips": p["chips"], "bet": p["bet"], "folded": p["folded"],
                      "allin": p["allin"], "out": p["out"], "place": p["place"], "last": p["last"], "away": p["away"],
                      "cards": p["cards"] if reveal else ([-1, -1] if p["cards"] and not p["out"] and not p["folded"] else []),
                      "on": True if p["bot"] else is_on(p["tok"]),
                      "lvl": p["bot"] if p["bot"] else (level_of(profiles[p["pid"]]["xp"])[0] if p["pid"] in profiles else 1),
                      "pid": p["pid"],
                      "say": p["say"] if p.get("say") and now() - p["say"]["t"] < 4 else None})
    o = {"v": r["v"], "kind": "poker", "phase": r["phase"], "seats": seats, "me": me_i, "host": r["seats"].index(r["host"]) if r["host"] in r["seats"] else -1,
         "board": r["board"], "turn": r["turn"], "deadline": r["deadline"], "cur_bet": r["cur_bet"], "min_raise": r["min_raise"],
         "dealer": r["dealer"], "sb": r.get("sb"), "bb": r.get("bb"), "blinds": r["blinds"], "hand": r["hand"],
         "pot": sum(p["total"] for p in r["ps"] if p), "result": r["result"], "ranked": r["ranked"], "msg": r["msg"],
         "last": r["last"], "turn_secs": PK_TURN}
    return o


def view(r, tok):
    return pk_view(r, tok) if r.get("kind") == "poker" else pubroom(r)


def pk_leave(r, tok):
    """Alguém saiu da mesa de poker."""
    if tok not in r["seats"]:
        return
    i = r["seats"].index(tok)
    p = r["ps"][i]
    if r["phase"] == "wait" or r["phase"] == "over":
        r["ps"][i] = None
        r["seats"][i] = None
    else:
        p["away"] = True
        r["seats"][i] = None
        r["msg"] = "%s saiu da mesa" % p["name"]
        if r["turn"] == i:
            r["bot_at"] = now() + 0.3
    if r["host"] == tok:
        r["host"] = next((t for t in r["seats"] if t), None)
    r["v"] += 1


def pk_route(self, p_, d, tok, me, prof):
    """Rotas /pk/... (já dentro do lock). Retorna resposta ou None."""
    if p_ == "/pk/create":
        leave(tok)
        invites.pop(tok, None)
        rid, r = pk_new_room(tok)
        pk_seat_player(r, 0, tok=tok)
        me.update(room=rid, seat=0)
        return self.out(200, {"ok": 1})
    r = rooms.get(me["room"])
    if not r or r.get("kind") != "poker":
        return self.out(409, {"err": "Você não está numa mesa de poker"})
    i = r["seats"].index(tok) if tok in r["seats"] else -1
    is_host = r["host"] == tok
    if p_ == "/pk/bot":
        if not is_host or r["phase"] != "wait":
            return self.out(403, {"err": "Só quem criou a mesa adiciona robôs"})
        try:
            lvl = int(d.get("lvl"))
        except (TypeError, ValueError):
            lvl = 2
        if lvl not in PK_BOTS:
            lvl = 2
        free = [k for k in range(PK_SEATS) if not r["ps"][k]]
        if not free:
            return self.out(409, {"err": "A mesa está cheia"})
        pk_seat_player(r, free[0], bot=lvl)
    elif p_ == "/pk/kick":
        k = d.get("seat")
        if not is_host or r["phase"] != "wait" or not isinstance(k, int) or not (0 <= k < PK_SEATS) or not r["ps"][k] or not r["ps"][k]["bot"]:
            return self.out(403, {"err": "Não dá para tirar esse lugar"})
        r["ps"][k] = None
    elif p_ == "/pk/start":
        if not is_host or r["phase"] not in ("wait", "over"):
            return self.out(403, {"err": "Só quem criou a mesa pode começar"})
        for k, q in enumerate(r["ps"]):
            if q and not q["bot"] and not r["seats"][k]:
                r["ps"][k] = None
        if sum(1 for q in r["ps"] if q) < 2:
            return self.out(409, {"err": "Precisa de pelo menos 2 jogadores (chame alguém ou adicione um robô)"})
        pk_start_game(r)
        LV[0] += 1
    elif p_ == "/pk/again":
        if not is_host or r["phase"] != "over":
            return self.out(403, {"err": "Só quem criou a mesa pode recomeçar"})
        for k, q in enumerate(r["ps"]):
            if q and not q["bot"] and not r["seats"][k]:
                r["ps"][k] = None
        r["phase"] = "wait"
        r["last"] = None
        r["result"] = None
        r["board"] = []
        for q in r["ps"]:
            if q:
                q.update(chips=PK_START, cards=[], out=False, place=0, folded=False, allin=False, bet=0, total=0, last="", show=False)
    elif p_ == "/pk/say":
        if i < 0:
            return self.out(403, {"err": "Só quem está na mesa"})
        q = r["ps"][i]
        k = d.get("k")
        if not isinstance(k, int) or not (0 <= k < 12):
            return self.out(400, {"err": "inválido"})
        if q.get("say") and now() - q["say"]["t"] < 1.5:
            return self.out(200, {"err": "Calma! Espere um pouquinho"})
        q["say"] = {"k": k, "t": now()}
    elif p_ == "/pk/show":
        res = r.get("result")
        if i < 0 or r["phase"] != "show" or not res or res.get("show") or not any(i in pt["win"] for pt in res["pots"]):
            return self.out(409, {"err": "Agora não dá para mostrar"})
        r["ps"][i]["show"] = True
        res.setdefault("shown", []).append(i)
        r["next_at"] = max(r["next_at"], now() + 2.5)
    elif p_ == "/pk/act":
        if i < 0:
            return self.out(403, {"err": "Você está só assistindo"})
        err = pk_act(r, i, str(d.get("action") or ""), d.get("amount") or 0)
        if err:
            return self.out(409, {"err": err})
    else:
        return None
    r["v"] += 1
    return self.out(200, {"room": view(r, tok), "now": now()})


PAGE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="theme-color" content="#07090d">
<title>Jogos da Turma</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Outfit:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{color-scheme:dark;--bg:#07090d;--glass:rgba(22,26,34,.72);--line:rgba(255,255,255,.08);--ink:#f3f5f9;--mute:#8d96a8;--acc:#ff8a1f;--acc2:#ffb648;--grn:#2fd36b;--blue:#3aa8ff}
*{box-sizing:border-box;min-width:0;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;background:var(--bg);color:var(--ink);font:500 15px/1.35 Outfit,system-ui,sans-serif;overflow:hidden;user-select:none;-webkit-user-select:none}
body{background:radial-gradient(900px 500px at 50% -10%,rgba(58,168,255,.16),transparent 70%),radial-gradient(700px 400px at 100% 100%,rgba(255,138,31,.08),transparent 70%),var(--bg)}
button{font:inherit;font-weight:700;cursor:pointer;border:0;border-radius:14px;min-height:44px;padding:0 18px;color:#fff;background:rgba(255,255,255,.07);border:1px solid var(--line);transition:transform .12s,filter .12s,background .2s}
button:hover{filter:brightness(1.12)}button:active{transform:scale(.97)}
button.o{background:linear-gradient(135deg,#ffb648,#ff7a12);border:0;color:#1d0f00;box-shadow:0 6px 20px rgba(255,138,31,.35)}
button.g{background:linear-gradient(135deg,#4ce38a,#1fb45a);border:0;color:#03210f;box-shadow:0 6px 20px rgba(47,211,107,.3)}
button:disabled{opacity:.4;cursor:default;transform:none}
button:focus-visible,input:focus-visible{outline:2px solid var(--acc2);outline-offset:2px}
input{font:inherit;font-size:16px;background:rgba(0,0,0,.35);color:var(--ink);border:1px solid var(--line);border-radius:14px;padding:11px 14px;width:100%;user-select:text}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<style>
#app{height:100dvh;display:grid;grid-template-rows:auto minmax(0,1fr)}
#top{display:grid;grid-template-columns:44px minmax(0,1fr) auto minmax(0,1fr) 44px;align-items:center;gap:10px;padding:8px 12px;padding-top:max(8px,env(safe-area-inset-top));background:var(--glass);border-bottom:1px solid var(--line);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
.ib{min-height:40px;width:40px;padding:0;border-radius:12px;display:grid;place-items:center}
.ib svg{width:20px;height:20px}
#net{width:9px;height:9px;border-radius:50%;background:var(--grn);justify-self:center;box-shadow:0 0 0 4px rgba(47,211,107,.15)}
#net.off{background:#ff4d4d;box-shadow:0 0 0 4px rgba(255,77,77,.15)}
.pl{display:grid;grid-template-columns:auto minmax(0,1fr);gap:10px;align-items:center;transition:opacity .3s}
.pl.r{grid-template-columns:minmax(0,1fr) auto;text-align:end}.pl.r .av{order:2}
.pl:not(.on){opacity:.6}
.av{--p:0;--c:var(--acc2);width:52px;height:52px;border-radius:50%;padding:3px;background:rgba(255,255,255,.08);position:relative}
.pl.on .av{background:conic-gradient(var(--c) calc(var(--p)*1%),rgba(255,255,255,.08) 0)}
.av b{display:grid;place-items:center;width:100%;height:100%;border-radius:50%;font-size:22px;font-weight:800;color:#fff;border:3px solid #0d1016}
.nm{font-size:16px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.nm em{font-style:normal;font-size:11px;font-weight:700;background:rgba(255,182,72,.16);color:var(--acc2);border-radius:999px;padding:1px 7px;margin:0 6px;vertical-align:2px}
.slots{display:flex;gap:4px;margin-top:4px}.pl.r .slots{justify-content:flex-end}
.slots i{width:17px;height:17px;border-radius:50%;background:rgba(255,255,255,.06);box-shadow:inset 0 1px 3px rgba(0,0,0,.5);flex:none;position:relative;overflow:hidden}
.mb{background:radial-gradient(circle at 35% 30%,rgba(255,255,255,.55),transparent 45%),var(--c)!important;box-shadow:inset -2px -3px 5px rgba(0,0,0,.35)!important}
.mb.st{background:radial-gradient(circle at 35% 30%,rgba(255,255,255,.55),transparent 45%),linear-gradient(#f4f1e8 26%,var(--c) 26% 74%,#f4f1e8 74%)!important}
.vs{font-weight:800;font-size:13px;color:var(--mute);background:rgba(255,255,255,.05);border:1px solid var(--line);border-radius:999px;padding:4px 10px;min-width:54px;text-align:center}
.vs.hot{color:#ff6b5e}
#main{display:grid;grid-template-columns:76px minmax(0,1fr) 44px;gap:14px;padding:14px;min-height:0;padding-bottom:max(14px,env(safe-area-inset-bottom))}
#side{display:flex;flex-direction:column;align-items:center;gap:10px;min-height:0}
#spin{width:62px;height:62px;border-radius:50%;background:radial-gradient(circle at 34% 28%,#fff 0,#f1efe9 35%,#c9c5bb 80%,#a9a49a);position:relative;cursor:crosshair;touch-action:none;flex:none;box-shadow:0 8px 22px rgba(0,0,0,.55),inset 0 -4px 8px rgba(0,0,0,.18)}
#spin::before{content:"";position:absolute;inset:18%;border-radius:50%;border:1px dashed rgba(0,0,0,.18)}
#sd{position:absolute;width:13px;height:13px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#ff7b7b,#d4141b);left:50%;top:50%;transform:translate(-50%,-50%);box-shadow:0 0 0 2px #fff,0 2px 6px rgba(0,0,0,.4);transition:left .08s,top .08s}
.lbl{color:var(--mute);font-size:11px;font-weight:600;letter-spacing:.2px}
#pw{position:relative;width:42px;flex:1;max-height:440px;min-height:150px;border-radius:999px;background:linear-gradient(180deg,rgba(255,255,255,.04),rgba(255,255,255,.02));border:1px solid var(--line);touch-action:none;cursor:ns-resize;overflow:hidden;box-shadow:inset 0 2px 10px rgba(0,0,0,.6)}
#pw.lock{opacity:.35;cursor:default}
#pf{position:absolute;left:3px;right:3px;top:3px;height:0;border-radius:999px;background:linear-gradient(180deg,#3ee07d,#ffd23f 50%,#ff5a2a);box-shadow:0 0 18px rgba(255,150,40,.55)}
#pc{position:absolute;left:50%;top:10px;width:10px;height:calc(100% - 20px);transform:translateX(-50%);border-radius:6px;background:linear-gradient(90deg,rgba(0,0,0,.3),rgba(255,255,255,.35) 45%,rgba(0,0,0,.3)),linear-gradient(#f5f5f5 0 2%,#2d7ff9 2% 4%,#f6e2b6 4% 58%,#111 58% 60%,#ffb648 60% 62%,#111 62%)}
#pv{font-size:13px;font-weight:800;color:var(--acc2);min-height:18px}
#area{position:relative;display:grid;place-items:center;min-height:0;min-width:0}
canvas{display:block;touch-action:none;border-radius:34px;box-shadow:0 24px 50px rgba(0,0,0,.55)}
#msg{position:absolute;left:50%;top:8px;transform:translateX(-50%);background:rgba(10,12,18,.9);border:1px solid var(--line);padding:6px 16px;border-radius:999px;font-size:14px;font-weight:600;white-space:nowrap;max-width:96%;overflow:hidden;text-overflow:ellipsis;pointer-events:none;transition:box-shadow .3s,border-color .3s}
#msg:empty{display:none}
#msg.me{border-color:rgba(255,182,72,.6);box-shadow:0 0 24px rgba(255,138,31,.35)}
#tube{width:34px;justify-self:center;border-radius:999px;border:1px solid var(--line);background:linear-gradient(90deg,rgba(0,0,0,.5),rgba(255,255,255,.04) 50%,rgba(0,0,0,.5));display:flex;flex-direction:column-reverse;align-items:center;gap:3px;padding:6px 0;max-height:460px;align-self:center;height:80%;overflow:hidden;box-shadow:inset 0 0 12px rgba(0,0,0,.6)}
#tube i{width:24px;height:24px;border-radius:50%;flex:none;animation:drop .45s cubic-bezier(.3,1.4,.6,1)}
@keyframes drop{from{transform:translateY(-140px)}}
.ov{position:fixed;inset:0;display:none;place-items:center;background:rgba(3,5,9,.66);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);padding:16px;z-index:5}
.ov.show{display:grid;animation:fade .2s}
@keyframes fade{from{opacity:0}}
.box{background:linear-gradient(180deg,rgba(32,37,48,.96),rgba(18,21,28,.96));border:1px solid var(--line);border-radius:26px;padding:24px;text-align:center;max-width:400px;width:100%;display:grid;gap:12px;box-shadow:0 30px 80px rgba(0,0,0,.6);animation:pop .25s cubic-bezier(.3,1.4,.6,1)}
@keyframes pop{from{transform:scale(.92);opacity:0}}
.box h2{font-size:28px;line-height:1.05;margin:0;font-weight:800}
.box p{margin:0;color:var(--mute)}
.ball8{width:76px;height:76px;border-radius:50%;margin:0 auto;background:radial-gradient(circle at 34% 28%,#6b7080 0,#1d2028 38%,#050608 75%);display:grid;place-items:center;box-shadow:0 14px 30px rgba(0,0,0,.6),inset -6px -8px 14px rgba(0,0,0,.6)}
.ball8 b{width:36px;height:36px;border-radius:50%;background:#fff;color:#111;display:grid;place-items:center;font-size:22px;font-weight:800;transform:translate(-4px,-5px)}
.bar{height:5px;border-radius:9px;background:rgba(255,255,255,.08);overflow:hidden}.bar i{display:block;height:100%;background:linear-gradient(90deg,#4ce38a,#ffb648);transition:width 1s linear}
#lobby{position:fixed;inset:0;overflow-y:auto;z-index:3;display:none;user-select:text;background:radial-gradient(1000px 600px at 50% -20%,rgba(58,168,255,.22),transparent 70%),radial-gradient(800px 500px at 110% 110%,rgba(255,138,31,.12),transparent 70%),var(--bg)}
#lobby.show{display:block}
.lb{max-width:540px;margin:0 auto;padding:36px 16px 48px;display:grid;gap:16px}
.hero{display:grid;justify-items:center;gap:10px;text-align:center}
.hero .ball8{width:96px;height:96px;animation:float 4s ease-in-out infinite}.hero .ball8 b{width:44px;height:44px;font-size:26px}
@keyframes float{50%{transform:translateY(-8px) rotate(-6deg)}}
.hero h1{margin:4px 0 0;font-size:44px;line-height:.95;font-weight:800;letter-spacing:-1px}
.hero h1 span{background:linear-gradient(135deg,#ffd27a,#ff7a12);-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{margin:0;color:var(--mute);text-align:center}
.card{background:var(--glass);border:1px solid var(--line);border-radius:22px;padding:16px;display:grid;gap:10px;backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
.card h3{margin:0;font-size:17px;font-weight:700;display:flex;align-items:center;gap:8px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--grn);box-shadow:0 0 0 0 rgba(47,211,107,.6);animation:pulse 1.8s infinite}
@keyframes pulse{70%{box-shadow:0 0 0 8px rgba(47,211,107,0)}100%{box-shadow:0 0 0 0 rgba(47,211,107,0)}}
.cnt{color:var(--mute);font-weight:600;font-size:14px}
.card label{color:var(--mute);font-size:14px}
.row{display:flex;gap:8px}.row input{flex:1}
#je{margin:0;color:#ff7b70;font-size:14px}#je:empty{display:none}
.card ul{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.card li{display:flex;align-items:center;gap:12px;padding:8px 10px;border-radius:16px;background:rgba(255,255,255,.035);border:1px solid rgba(255,255,255,.04)}
.card li.empty{background:none;border:0;color:var(--mute);padding:2px 0}
.ini{width:40px;height:40px;border-radius:50%;display:grid;place-items:center;font-weight:800;flex:none;color:#fff;position:relative}
.ini.on::after{content:"";position:absolute;right:-1px;bottom:-1px;width:11px;height:11px;border-radius:50%;background:var(--grn);border:2px solid #12151c}
.tx{flex:1;min-width:0}.tx b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:700}
.tx small{color:var(--mute)}.tx small.ok{color:var(--grn)}
.card li button{min-height:38px;padding:0 16px;border-radius:999px}
#toast{position:fixed;left:50%;bottom:22px;transform:translate(-50%,30px);opacity:0;background:rgba(24,28,36,.95);border:1px solid var(--line);padding:11px 20px;border-radius:16px;z-index:9;transition:.25s;pointer-events:none;max-width:92vw;text-align:center;font-weight:600;box-shadow:0 12px 30px rgba(0,0,0,.5)}
#toast.show{opacity:1;transform:translate(-50%,0)}
/* janela flutuante */
.tr{display:flex;align-items:center;gap:8px;justify-content:flex-end}
#top{grid-template-columns:44px minmax(0,1fr) auto minmax(0,1fr) auto!important}
#pipph{position:fixed;inset:0;z-index:20;display:grid;place-items:center;background:var(--bg);padding:16px}
#pipph[hidden]{display:none}
body.pip{background:var(--bg)}
body.pip #top{padding:4px 8px;gap:6px}
body.pip .av{width:36px;height:36px}body.pip .av b{font-size:15px;border-width:2px}
body.pip .nm{font-size:13px}body.pip .nm em{display:none}
body.pip .slots{gap:2px}body.pip .slots i{width:10px;height:10px}
body.pip .vs{font-size:11px;padding:2px 7px;min-width:38px}
body.pip #main{grid-template-columns:50px minmax(0,1fr);padding:6px;gap:6px}
body.pip #tube{display:none}
body.pip #spin{width:40px;height:40px}body.pip .lbl{display:none}body.pip #pw{width:28px;min-height:90px}
body.pip #msg{font-size:11px;padding:3px 10px;top:4px}
body.pip .ib{width:32px;min-height:32px}
body.pip #pipbtn{color:var(--acc2)}
/* gamificação */
button.big{min-height:66px;font-size:22px;font-weight:800;display:flex;align-items:center;justify-content:center;gap:12px;border-radius:20px;width:100%}
.bigball{width:38px;height:38px;border-radius:50%;background:radial-gradient(circle at 34% 28%,#6b7080,#111 70%);display:grid;place-items:center;box-shadow:0 4px 10px rgba(0,0,0,.4)}
.bigball b{width:18px;height:18px;border-radius:50%;background:#fff;color:#111;font-size:12px;display:grid;place-items:center}
.modes{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.mode{min-height:150px;display:grid;justify-items:center;align-content:center;gap:6px;border-radius:20px;padding:14px 8px;background:rgba(255,255,255,.05)}
.mode b{font-size:18px}.mode small{color:var(--mute);font-weight:600;font-size:13px}
#modeOn{border-color:rgba(47,211,107,.45)}#modeBot{border-color:rgba(124,92,255,.5)}
.mi{width:48px;height:48px;border-radius:50%;position:relative}
.mi.on{background:linear-gradient(135deg,#4ce38a,#1fb45a)}.mi.on::before,.mi.on::after{content:"";position:absolute;border-radius:50%;background:#fff}
.mi.on::before{width:14px;height:14px;left:9px;top:12px;box-shadow:16px 0 0 #fff}.mi.on::after{width:30px;height:12px;left:9px;top:28px;border-radius:12px 12px 4px 4px}
.mi.bot{background:linear-gradient(135deg,#9fb3c8,#4b5d73);border-radius:14px}.mi.bot::before{content:"";position:absolute;left:11px;top:16px;width:8px;height:8px;border-radius:50%;background:#7cf2ff;box-shadow:18px 0 0 #7cf2ff}.mi.bot::after{content:"";position:absolute;left:14px;bottom:10px;width:20px;height:4px;border-radius:3px;background:#20303f}
#pst1,#pstOn,#pstBot{display:grid;gap:12px}
#pst1>button,#pstOn>button,#pstBot>button{width:100%}
.bots button.sel{outline:2px solid var(--acc2);outline-offset:2px;background:rgba(255,182,72,.12)}
.plist{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.plist li{display:flex;align-items:center;gap:12px;padding:8px 10px;border-radius:16px;background:rgba(255,255,255,.04);border:1px solid var(--line)}
.plist li.empty{background:none;border:0;color:var(--mute);text-align:center;display:block}
.plist li button{min-height:38px;border-radius:999px}
@media(max-width:420px){.modes{grid-template-columns:1fr}.mode{min-height:110px}}
.bots{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.bots button{min-height:64px;display:grid;place-items:center;gap:0;padding:6px 4px;border-radius:16px;line-height:1.1}
.bots button small{font-weight:600;font-size:11px;color:var(--mute)}
.bots button[data-bot="1"]{border-color:rgba(76,227,138,.45)}.bots button[data-bot="2"]{border-color:rgba(58,168,255,.5)}.bots button[data-bot="3"]{border-color:rgba(255,138,31,.55)}.bots button[data-bot="4"]{border-color:rgba(255,77,94,.6);background:linear-gradient(135deg,rgba(255,77,94,.18),rgba(124,92,255,.18))}
@media(max-width:520px){.bots{grid-template-columns:repeat(2,minmax(0,1fr))}}
[hidden]{display:none!important}
.ini .lv{right:auto;left:-5px}
.me-card{display:grid;grid-template-columns:auto minmax(0,1fr);gap:14px;align-items:center}
.me-av{width:64px;height:64px;border-radius:50%;display:grid;place-items:center;font-size:28px;font-weight:800;color:#fff;position:relative;box-shadow:0 0 0 3px rgba(255,182,72,.5)}
.lv{position:absolute;right:-6px;bottom:-4px;background:linear-gradient(135deg,#ffd27a,#ff7a12);color:#241200;font-size:11px;font-weight:800;border-radius:999px;padding:1px 6px;border:2px solid #12151c}
.me-top{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.me-top b{font-size:20px}
.chip{display:inline-flex;align-items:center;gap:5px;font-size:13px;font-weight:700;border-radius:999px;padding:3px 10px;background:rgba(255,255,255,.06);border:1px solid var(--line)}
.chip.gold{color:#ffd27a}.chip.rank{color:#7cc4ff}
.xpb{height:8px;border-radius:9px;background:rgba(255,255,255,.08);overflow:hidden;margin:8px 0 4px}.xpb i{display:block;height:100%;border-radius:9px;background:linear-gradient(90deg,#3aa8ff,#7c5cff)}
.xpt{font-size:12px;color:var(--mute)}
.acts{display:flex;gap:8px;flex-wrap:wrap;grid-column:1/-1}.acts button{flex:1;min-height:40px}
.tabs{display:flex;gap:6px;background:rgba(0,0,0,.25);padding:4px;border-radius:12px}.tabs button{flex:1;min-height:34px;border:0;background:transparent;font-size:14px;color:var(--mute)}.tabs button.on{background:rgba(255,255,255,.1);color:#fff}
.rk{display:grid;grid-template-columns:28px 36px minmax(0,1fr) auto;gap:10px;align-items:center;cursor:pointer}
.rk .pos{font-weight:800;color:var(--mute);text-align:center}
.rk.p1 .pos{color:#ffd24a}.rk.p2 .pos{color:#d5dbe6}.rk.p3 .pos{color:#e39a5b}
.rk .pts{font-weight:800;text-align:end}.rk .pts small{display:block;font-weight:600;color:var(--mute);font-size:11px}
.rk.mine{border-color:rgba(255,182,72,.4)!important;background:rgba(255,182,72,.07)!important}
.feed li{font-size:14px;padding:6px 10px!important}.feed time{color:var(--mute);font-size:12px;margin-left:auto;flex:none}
.champ{font-size:13px;color:#ffd27a}
.medals{display:grid;grid-template-columns:repeat(auto-fill,minmax(96px,1fr));gap:8px}
.md{border-radius:14px;padding:10px 6px;text-align:center;background:rgba(255,255,255,.04);border:1px solid var(--line);display:grid;gap:4px;justify-items:center}
.md i{width:36px;height:36px;border-radius:50%;display:grid;place-items:center;font-style:normal;font-weight:800;font-size:16px;color:#241200;background:linear-gradient(135deg,#ffe29a,#ff9a2e);box-shadow:0 4px 12px rgba(255,138,31,.35)}
.md b{font-size:12px;line-height:1.1}.md small{font-size:10px;color:var(--mute);line-height:1.15}
.md.off{opacity:.38}.md.off i{background:#3a3f4a;color:#8d96a8;box-shadow:none}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.stats div{background:rgba(255,255,255,.04);border:1px solid var(--line);border-radius:14px;padding:8px 4px;text-align:center}
.stats b{display:block;font-size:20px}.stats small{color:var(--mute);font-size:11px}
.wide{max-width:560px;max-height:88dvh;overflow-y:auto;text-align:left}
.wide h2{text-align:center}
.titles{display:flex;gap:6px;flex-wrap:wrap;justify-content:center}
.shopg{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.it{border-radius:16px;padding:10px;background:rgba(255,255,255,.04);border:1px solid var(--line);display:grid;gap:8px}
.it.eq{border-color:rgba(47,211,107,.6)}
.sw{height:44px;border-radius:10px;position:relative;overflow:hidden}
.sw.cue{height:20px;margin:12px 0;border-radius:999px}
.it b{font-size:14px}.it small{color:var(--mute)}
.it button{min-height:36px;font-size:13px;padding:0 10px}
.coins{color:#ffd27a;font-weight:800}
.rw{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.rw div{background:rgba(255,255,255,.05);border-radius:14px;padding:10px 4px;border:1px solid var(--line)}
.rw b{display:block;font-size:22px}.rw small{color:var(--mute);font-size:12px}
.up{color:var(--grn)}.down{color:#ff6b5e}
.newm{display:flex;gap:6px;flex-wrap:wrap;justify-content:center}
.lvlup{font-weight:800;color:#ffd27a;font-size:18px;animation:pop .4s}
.avl{position:absolute;right:-4px;bottom:-3px;background:linear-gradient(135deg,#ffd27a,#ff7a12);color:#241200;font-size:10px;font-weight:800;border-radius:999px;padding:0 5px;border:2px solid #0d1016}
body.port #main{grid-template-columns:58px minmax(0,1fr);padding:10px;gap:10px}
body.port #tube{display:none}
@media(max-width:700px){#top{grid-template-columns:36px minmax(0,1fr) auto minmax(0,1fr) 12px;gap:6px;padding:6px 8px}.ib{width:34px;min-height:34px}.av{width:40px;height:40px}.av b{font-size:17px;border-width:2px}.nm{font-size:13px}.nm em{display:none}.slots{gap:2px}.slots i{width:10px;height:10px}.vs{font-size:11px;padding:3px 7px;min-width:40px}#main{grid-template-columns:58px minmax(0,1fr) 30px;gap:8px;padding:8px}#spin{width:48px;height:48px}#pw{width:34px}#tube{width:26px}#tube i{width:18px;height:18px}#msg{font-size:12px;padding:5px 12px}}
</style>
<div id="app">
<header id="top">
<button id="gear" class="ib" aria-label="Menu"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>
<div class="pl" id="p0"><div class="av" id="a0"><b>?</b></div><div><div class="nm" id="n0">Jogador 1</div><div class="slots" id="s0"></div></div></div>
<div class="vs" id="clock">VS</div>
<div class="pl r" id="p1"><div class="av" id="a1"><b>?</b></div><div><div class="nm" id="n1">Jogador 2</div><div class="slots" id="s1"></div></div></div>
<div class="tr"><button id="pipbtn" class="ib" title="Janela flutuante" aria-label="Abrir em janela flutuante"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><rect x="2.5" y="4.5" width="19" height="15" rx="2.5"/><rect x="12" y="11" width="7.5" height="6" rx="1.2" fill="currentColor"/></svg></button><span id="net" title="Conexão"></span></div>
</header>
<section id="main">
<div id="side">
<div id="spin" aria-label="Efeito na bola branca: toque para escolher, toque duas vezes para zerar"><span id="sd"></span></div>
<span class="lbl">EFEITO</span>
<div id="pw" aria-label="Força: arraste para baixo e solte"><div id="pf"></div><div id="pc"></div></div>
<span id="pv"></span>
</div>
<div id="area"><canvas id="t" aria-label="Mesa de sinuca"></canvas><div id="msg"></div></div>
<div id="tube" aria-label="Bolas encaçapadas"></div>
</section>
</div>

<section id="lobby">
<style>
#splash{position:fixed;inset:0;z-index:30;display:grid;place-items:center;align-content:center;gap:14px;background:radial-gradient(800px 500px at 50% 30%,rgba(58,168,255,.18),transparent 70%),var(--bg);text-align:center;padding:24px;transition:opacity .4s}
#splash.off{opacity:0;pointer-events:none}
#splash .ball8{width:96px;height:96px;animation:float 2.4s ease-in-out infinite}#splash .ball8 b{width:44px;height:44px;font-size:26px}
#splash p{margin:0;color:var(--mute);max-width:320px}#splash p b{color:var(--ink);font-size:18px;display:block;margin-bottom:4px}
.dots{display:flex;gap:6px}.dots i{width:9px;height:9px;border-radius:50%;background:var(--acc);animation:dot 1s infinite}.dots i:nth-child(2){animation-delay:.15s}.dots i:nth-child(3){animation-delay:.3s}
@keyframes dot{50%{transform:translateY(-6px);opacity:.4}}
#welcome{max-width:460px;margin:0 auto;padding:32px 16px 40px;display:grid;gap:18px}
.hart{position:relative;height:170px;margin:0 auto;width:300px}
.hart .ball8{position:absolute;left:24px;top:30px;width:110px;height:110px;z-index:2;animation:float 4s ease-in-out infinite}.hart .ball8 b{width:50px;height:50px;font-size:30px}
.hart .cfan{position:absolute;right:0;top:10px;--cw:70px;display:flex}
.hart .cfan .cd:first-child{transform:rotate(-12deg) translate(14px,6px)}.hart .cfan .cd:last-child{transform:rotate(10deg)}
.hart .pchip{position:absolute;right:96px;bottom:6px;width:46px;height:46px;border-radius:50%;background:radial-gradient(circle,#fff 0 30%,#e8771a 32% 58%,#fff 60% 68%,#e8771a 70%);box-shadow:0 6px 14px rgba(0,0,0,.5);z-index:3}
.wt{text-align:center}.wt h1{margin:0;font-size:40px;line-height:1;font-weight:800;letter-spacing:-1px}.wt h1 span{background:linear-gradient(135deg,#ffd27a,#ff7a12);-webkit-background-clip:text;background-clip:text;color:transparent}
.wt p{margin:8px 0 0;color:var(--mute)}
#nf{gap:10px}#nf h3{font-size:18px}
#wonline{text-align:center;color:var(--mute);margin:0;font-size:14px}
#shell{min-height:100%}
#shell[hidden]{display:none}
#nav{position:fixed;z-index:4;background:rgba(12,14,19,.92);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border-color:var(--line)}
#nav button{background:none;border:0;box-shadow:none;color:var(--mute);display:flex;align-items:center;gap:12px;font-weight:700;border-radius:14px}
#nav button svg{width:22px;height:22px;flex:none}
#nav button.on{color:#fff;background:rgba(255,255,255,.08)}#nav button.on svg{color:var(--acc2)}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;font-size:18px;padding:4px 8px 18px}.brand span{color:var(--acc2)}
#hdr{position:sticky;top:0;z-index:3;display:flex;align-items:center;gap:12px;padding:10px 16px;padding-top:max(10px,env(safe-area-inset-top));background:rgba(12,14,19,.9);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.hav{background:none;border:0;box-shadow:none;padding:0;min-height:0}
.me-av.sm{width:46px;height:46px;font-size:20px;box-shadow:0 0 0 2px rgba(255,182,72,.55)}
.hx{flex:1;min-width:0}.hx b{display:block;font-size:16px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.hx .xpb{margin:4px 0 2px;height:6px;max-width:260px}.hx small{color:var(--mute);font-size:12px}
#hcoins{min-height:36px;padding:0 12px;font-size:14px}
.bell{position:relative}.bell #bdg{position:absolute;right:-4px;top:-4px;min-width:18px;height:18px;border-radius:9px;background:#ff4d5e;color:#fff;font-size:11px;font-weight:800;display:grid;place-items:center;padding:0 4px;border:2px solid #0c0e13}
#bdg[hidden]{display:none}
#tabs{padding:18px 16px 110px;max-width:1080px;margin:0 auto}
.tab{display:none;gap:16px;animation:tabin .25s ease-out}.tab.on{display:grid}
@keyframes tabin{from{opacity:0;transform:translateY(8px)}}
.hi{margin:0;font-size:26px;font-weight:800}.hi small{display:block;font-size:14px;color:var(--mute);font-weight:500;margin-top:2px}
.games{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.game{border-radius:24px;overflow:hidden;border:1px solid var(--line);background:#12151c;display:grid;grid-template-rows:150px auto;transition:transform .2s,box-shadow .2s}
.game:hover{transform:translateY(-3px);box-shadow:0 18px 40px rgba(0,0,0,.45)}
.art{position:relative;overflow:hidden}
.g-pool .art{background:radial-gradient(ellipse at 50% 45%,#2fb8f3,#1797db 50%,#0b5f9c);box-shadow:inset 0 0 0 10px #262a32,inset 0 0 0 12px rgba(255,182,72,.35)}
.g-poker .art{background:radial-gradient(ellipse at 50% 45%,#1e9a5c,#0f6b3e 60%,#0a4a2b);box-shadow:inset 0 0 0 10px #5a3417,inset 0 0 0 12px #2a170a}
.ab{position:absolute;width:34px;height:34px;border-radius:50%;box-shadow:inset -4px -6px 10px rgba(0,0,0,.35),0 6px 10px rgba(0,0,0,.35)}
.ab::after{content:"";position:absolute;left:22%;top:16%;width:30%;height:24%;border-radius:50%;background:rgba(255,255,255,.6)}
.ab.b1{left:38%;top:34%;background:#f7c51e}.ab.b2{left:52%;top:46%;background:#e0262d}.ab.b3{left:24%;top:52%;background:#18181a}.ab.b4{left:66%;top:28%;background:linear-gradient(#f4f1e8 26%,#1f56d6 26% 74%,#f4f1e8 74%)}.ab.cue{left:12%;top:26%;background:#f6f4ee}
.stick{position:absolute;left:-30px;top:44px;width:170px;height:8px;border-radius:6px;background:linear-gradient(90deg,#16181d 0 40%,#ffb648 40% 43%,#dcb877 43% 96%,#2d7ff9 96%);transform:rotate(18deg);box-shadow:0 4px 8px rgba(0,0,0,.4)}
.g-poker .cfan{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);--cw:62px;display:flex}
.g-poker .cfan .cd:first-child{transform:rotate(-14deg) translate(18px,6px)}.g-poker .cfan .cd:last-child{transform:rotate(12deg) translate(-6px,0)}
.g-poker .pchip{position:absolute;width:34px;height:34px;border-radius:50%;background:radial-gradient(circle,#fff 0 30%,#e8771a 32% 58%,#fff 60% 68%,#e8771a 70%);box-shadow:0 4px 10px rgba(0,0,0,.5)}
.gi{padding:14px 16px 16px;display:grid;gap:8px}
.gi h3{margin:0;font-size:22px;font-weight:800}.gi p{margin:0;color:var(--mute);font-size:14px}
.gchips{display:flex;gap:6px;flex-wrap:wrap;min-height:26px}.gchips .chip{font-size:12px}
.gi button{min-height:50px;font-size:18px;border-radius:16px}
.home2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:14px;align-items:start}
.onrow{display:flex;gap:10px;overflow-x:auto;padding:4px 2px 8px;scroll-snap-type:x mandatory}
.op{flex:none;width:78px;display:grid;justify-items:center;gap:4px;background:none;border:0;box-shadow:none;padding:4px 0;min-height:0;scroll-snap-align:start;color:var(--ink)}
.op .ini{width:56px;height:56px;font-size:22px}
.op b{font-size:13px;max-width:76px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.op small{font-size:11px;color:var(--mute)}.op small.ok{color:var(--grn)}
.op.busy .ini::after{background:#e8b53a}.op.me .ini{box-shadow:0 0 0 2px rgba(255,182,72,.6)}
.invite-hint{margin:0;color:var(--mute);font-size:13px}
#podium{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;align-items:end;padding-top:10px}
.pod{display:grid;justify-items:center;gap:6px;text-align:center;cursor:pointer}
.pod .ini{width:58px;height:58px;font-size:24px}.pod.first .ini{width:72px;height:72px;font-size:30px;box-shadow:0 0 0 3px #ffd24a,0 0 24px rgba(255,210,74,.5)}
.pod b{font-size:14px;max-width:100%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.pod small{color:var(--mute);font-size:12px}
.pod .base{width:100%;border-radius:14px 14px 6px 6px;display:grid;place-items:center;font-weight:800;font-size:22px;color:#241200}
.pod.first .base{height:96px;background:linear-gradient(#ffe29a,#ffb648)}.pod.second .base{height:70px;background:linear-gradient(#eef2f7,#b9c2cf)}.pod.third .base{height:54px;background:linear-gradient(#f2c08f,#c97c3d)}
.crown{font-size:22px;color:#ffd24a;line-height:1}
#nstack{position:fixed;z-index:40;right:16px;top:76px;display:grid;gap:8px;width:min(340px,calc(100vw - 32px));pointer-events:none}
.nt{display:flex;gap:10px;align-items:center;background:rgba(24,28,36,.97);border:1px solid var(--line);border-radius:16px;padding:10px 12px;box-shadow:0 14px 30px rgba(0,0,0,.5);animation:ntin .35s cubic-bezier(.3,1.4,.6,1);pointer-events:auto;font-size:14px;font-weight:600}
.nt.out{animation:ntout .3s forwards}
@keyframes ntin{from{transform:translateX(30px);opacity:0}}@keyframes ntout{to{transform:translateX(30px);opacity:0}}
.ni{width:36px;height:36px;border-radius:50%;flex:none;display:grid;place-items:center;font-weight:800;color:#241200;background:linear-gradient(135deg,#ffe29a,#ff9a2e)}
.ni.lv{background:linear-gradient(135deg,#8fd3ff,#3aa8ff);color:#04223a}.ni.rk{background:linear-gradient(135deg,#ffe29a,#ffb648)}.ni.win{background:linear-gradient(135deg,#7cf2a0,#1fb45a);color:#03210f}
.nlist{list-style:none;margin:0;padding:0;display:grid;gap:6px;text-align:left}.nlist li{display:flex;gap:10px;align-items:center;padding:8px;border-radius:14px;background:rgba(255,255,255,.04)}.nlist li.new{background:rgba(58,168,255,.1)}
.nlist li span{flex:1;font-size:14px}.nlist time{color:var(--mute);font-size:12px;flex:none}
#celeb .box{position:relative;overflow:visible}
.cf{position:fixed;top:-12px;width:9px;height:14px;border-radius:2px;z-index:60;pointer-events:none;animation:fall linear forwards}
@keyframes fall{to{transform:translateY(110vh) rotate(720deg)}}
.cbig{width:110px;height:110px;margin:0 auto;border-radius:50%;display:grid;place-items:center;font-size:52px;font-weight:800;color:#241200;background:radial-gradient(circle at 35% 30%,#fff3c4,#ffb648 55%,#e8771a);box-shadow:0 0 0 8px rgba(255,182,72,.18),0 0 60px rgba(255,182,72,.55);animation:pop .5s cubic-bezier(.3,1.6,.5,1)}
.cbig.lvl{background:radial-gradient(circle at 35% 30%,#d8f0ff,#3aa8ff 55%,#1f56d6);color:#fff;box-shadow:0 0 0 8px rgba(58,168,255,.18),0 0 60px rgba(58,168,255,.55)}
#who .box{gap:10px}.who-av{width:84px;height:84px;margin:0 auto;font-size:34px}
@media(min-width:900px){
 #shell{display:grid;grid-template-columns:230px minmax(0,1fr)}
 #nav{position:sticky;top:0;height:100dvh;display:flex;flex-direction:column;gap:6px;padding:20px 14px;border-right:1px solid var(--line)}
 #nav button{min-height:48px;padding:0 14px;font-size:15px;width:100%}
 #tabs{padding:22px 28px 40px}
}
@media(max-width:899px){
 #nav{left:0;right:0;bottom:0;display:grid;grid-template-columns:repeat(4,1fr);border-top:1px solid var(--line);padding:6px 6px max(6px,env(safe-area-inset-bottom))}
 #nav .brand{display:none}
 #nav button{flex-direction:column;gap:2px;font-size:11px;min-height:54px;padding:0}
 .home2{grid-template-columns:minmax(0,1fr)}
 #nstack{top:auto;bottom:86px;left:50%;right:auto;transform:translateX(-50%)}
}
@media(max-width:560px){.games{grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:10px}.game{grid-template-rows:110px auto;border-radius:20px}.gi{padding:10px 12px 12px;gap:6px}.gi h3{font-size:18px}.gi p{font-size:12px}.gi button{min-height:44px;font-size:16px}.g-poker .cfan{--cw:46px}.ab{width:26px;height:26px}.hi{font-size:22px}.hx .xpb{max-width:none}}
</style>
<div id="splash"><div class="ball8"><b>8</b></div><p id="splt"><b>Carregando...</b></p><div class="dots"><i></i><i></i><i></i></div></div>
<div id="welcome">
<div class="hart"><div class="ball8"><b>8</b></div><div class="cfan" id="wfan"></div><div class="pchip"></div></div>
<div class="wt"><h1>JOGOS DA <span>TURMA</span></h1><p>Sinuca e poker com a galera do serviço. Sem propaganda.</p></div>
<form class="card" id="nf"><h3>Entrar</h3><label for="jn">Seu nome</label><input id="jn" maxlength="16" placeholder="Como a turma te chama" autocomplete="off"><label for="jp">PIN de 4 números</label><input id="jp" maxlength="4" inputmode="numeric" pattern="[0-9]*" placeholder="Crie um PIN na primeira vez" autocomplete="off"><button class="o" id="jok">Entrar</button><p class="xpt">Primeira vez? Seu perfil é criado com esse nome e PIN. Guarde o PIN: ele protege o seu ranking.</p><p id="je"></p></form>
<p id="wonline"></p>
</div>
<div id="shell" hidden>
<nav id="nav">
<div class="brand"><span class="bigball"><b>8</b></span><span style="color:var(--ink)">Jogos da <span>Turma</span></span></div>
<button data-tab="home" class="on"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M3 11l9-7 9 7v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/></svg><span>Início</span></button>
<button data-tab="rank"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M8 21h8M12 17v4M7 4h10v5a5 5 0 0 1-10 0zM7 6H4v2a3 3 0 0 0 3 3M17 6h3v2a3 3 0 0 1-3 3"/></svg><span>Ranking</span></button>
<button data-tab="prof"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/></svg><span>Perfil</span></button>
<button data-tab="shop"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M5 8h14l-1 12H6zM9 8V6a3 3 0 0 1 6 0v2"/></svg><span>Loja</span></button>
</nav>
<div>
<header id="hdr"><button class="hav" data-tab="prof" aria-label="Meu perfil"><span class="me-av sm" id="hav">?</span></button><div class="hx"><b id="hname"></b><div class="xpb"><i id="hxp" style="width:0"></i></div><small id="hxpt"></small></div><button class="chip gold" id="hcoins" data-tab="shop">◉ 0</button><button class="ib bell" id="bell" aria-label="Notificações"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M6 16V11a6 6 0 0 1 12 0v5l2 2H4zM10 20a2 2 0 0 0 4 0"/></svg><span id="bdg" hidden>0</span></button></header>
<main id="tabs">
<section class="tab on" id="t-home">
<h2 class="hi" id="hello">Bora jogar?</h2>
<div class="games">
<article class="game g-pool"><div class="art"><div class="stick"></div><i class="ab cue"></i><i class="ab b1"></i><i class="ab b2"></i><i class="ab b3"></i><i class="ab b4"></i></div><div class="gi"><h3>Sinuca</h3><p>8 bolas · 1 contra 1</p><div class="gchips" id="gcPool"></div><button class="o" id="playPool">Jogar</button></div></article>
<article class="game g-poker"><div class="art"><div class="cfan" id="pfan"></div><i class="pchip" style="left:16%;top:56%"></i><i class="pchip" style="left:74%;top:22%"></i></div><div class="gi"><h3>Poker</h3><p>Texas Hold'em · até 6</p><div class="gchips" id="gcPoker"></div><button class="o" id="playPoker">Jogar</button></div></article>
</div>
<div class="home2">
<div class="card"><h3><span class="dot"></span>Online agora <span class="cnt" id="cnt"></span></h3><div class="onrow" id="onrow"></div><p class="invite-hint" id="onhint">Toque em alguém para chamar para uma partida.</p></div>
<div class="card"><h3>Mesas rolando</h3><ul id="rlist"><li class="empty">Nenhuma partida agora.</li></ul></div>
</div>
</section>
<section class="tab" id="t-rank">
<h2 class="hi">Ranking <small id="season"></small></h2>
<div class="card"><div class="tabs"><button class="on" data-rg="pool">Sinuca</button><button data-rg="poker">Poker</button></div><div class="tabs"><button class="on" data-rk="mes">Do mês</button><button data-rk="geral">Geral</button></div><div id="podium"></div><ul id="rank"><li class="empty">Ninguém jogou ainda. Seja o primeiro!</li></ul><div id="champs"></div></div>
</section>
<section class="tab" id="t-prof"><div class="card" id="profbox"><p class="xpt">Carregando...</p></div><div class="card"><h3>Conta</h3><button id="logout">Trocar de jogador</button><button id="psom">Som: ligado</button></div></section>
<section class="tab" id="t-shop"><h2 class="hi">Lojinha <small>Você tem <span class="coins" id="scoins2">0</span> moedas. Ganhe jogando, vencendo e com medalhas.</small></h2><div class="card"><div class="tabs"><button class="on" data-st="cue">Tacos</button><button data-st="mesa">Mesas</button></div><div class="shopg" id="shopg2"></div></div></section>
</main>
</div>
</div>
<div id="nstack"></div>
</section>
<div class="ov" id="who"><div class="box" id="whobox"></div></div>
<div class="ov" id="notif"><div class="box wide"><h2>Notificações</h2><ul class="nlist" id="nlist"></ul><button id="notifx">Fechar</button></div></div>
<div class="ov" id="celeb"><div class="box" id="celebbox"></div></div>


<div class="ov" id="play"><div class="box wide">
<div id="pst0"><h2>Iniciar jogo</h2><p style="text-align:center">Qual jogo?</p>
<div class="modes"><button class="mode" id="gPool"><span class="mi" style="background:radial-gradient(circle at 34% 28%,#6b7080,#111 70%)"></span><b>Sinuca</b><small>8 bolas, 1 contra 1</small></button><button class="mode" id="gPoker" style="border-color:rgba(255,182,72,.5)"><span class="mi" style="background:linear-gradient(135deg,#fff,#dfe3ea);border-radius:8px;color:#d7262b;display:grid;place-items:center;font-size:26px;font-weight:800">♥</span><b>Poker</b><small>Texas Hold'em, até 6</small></button></div>
<button id="playx0">Cancelar</button></div>
<div id="pstPk" hidden><h2>Poker Texas Hold'em</h2><p style="text-align:center">Você cria a mesa e depois chama a turma ou completa com robôs. Com 2 pessoas ou mais vale ranking; só você com robôs é treino, com dicas completas.</p><button class="o" id="pkcreate">Criar mesa de poker</button><button id="backPk">Voltar</button></div>
<div id="pst1" hidden><h2>Sinuca</h2><p style="text-align:center">Como você quer jogar?</p>
<div class="modes"><button class="mode" id="modeOn"><span class="mi on"></span><b>Jogar online</b><small id="onAvail">Chame alguém da turma</small></button><button class="mode" id="modeBot"><span class="mi bot"></span><b>Contra o robô</b><small>Escolha o nível e treine</small></button></div>
<button id="playx">Voltar</button></div>
<div id="pstOn" hidden><h2>Quem você quer chamar?</h2><p style="text-align:center">Só aparece quem está disponível agora.</p><ul id="invlist" class="plist"></ul><button id="backOn">Voltar</button></div>
<div id="pstBot" hidden><h2>Contra o robô</h2><p style="text-align:center">Escolha o nível. Treino não vale ranking, mas dá XP e moedas.</p>
<div class="bots"><button data-lvl="1">Fácil<small>para aquecer</small></button><button data-lvl="2" class="sel">Médio<small>joga direitinho</small></button><button data-lvl="3">Difícil<small>raramente erra</small></button><button data-lvl="4">Mestre<small>boa sorte</small></button></div>
<p id="botinfo" style="text-align:center"></p><button class="o" id="botgo">Iniciar rodada</button><button id="backBot">Voltar</button></div>
</div></div>
<div class="ov" id="pmod"><div class="box wide" id="pbox"></div></div>
<div class="ov" id="shop"><div class="box wide"><h2>Lojinha</h2><p style="text-align:center">Você tem <span class="coins" id="scoins">0</span> moedas. Ganhe jogando, vencendo e com medalhas.</p><div class="tabs"><button class="on" data-st="cue">Tacos</button><button data-st="mesa">Mesas</button></div><div class="shopg" id="shopg"></div><button id="shopx">Fechar</button></div></div>
<div class="ov" id="inv"><div class="box"><div class="ball8"><b>8</b></div><h2 id="invt"></h2><p>Bora uma partida?</p><div class="bar"><i id="invb" style="width:100%"></i></div><button id="iyes" class="g">Aceitar</button><button id="ino">Agora não</button></div></div>
<div class="ov" id="ov"><div class="box"><div class="ball8"><b>8</b></div><h2 id="ovt"></h2><p id="ovp"></p><div id="ovr"></div><button id="again" class="g">Revanche</button><button id="ovlobby">Voltar ao saguão</button></div></div>
<div class="ov" id="menu"><div class="box">
<h2>Menu</h2>
<button id="mnovo" class="g">Novo jogo</button>
<button id="mloja">Lojinha</button>
<button id="msom">Som: ligado</button>
<button id="mlugar">Sair da mesa</button>
<p>PC: mova o mouse para mirar, segure e puxe para trás para dar força. Celular: arraste o dedo na mesa para girar o taco e puxe a barra de força. Setas do teclado fazem ajuste fino.</p>
<button id="mfechar">Fechar</button>
</div></div>
<div id="toast"></div>
<div id="pipph" hidden><div class="box"><div class="ball8"><b>8</b></div><h2>Jogando na janela flutuante</h2><p>A partida está na janelinha por cima das outras telas. Pode trabalhar à vontade.</p><button class="o" id="pipback">Trazer o jogo de volta</button></div></div>

<style>
/* ======================= POKER ======================= */
#pk{position:fixed;inset:0;z-index:2;display:grid;grid-template-rows:auto minmax(0,1fr) auto;background:radial-gradient(900px 500px at 50% 0,rgba(58,168,255,.14),transparent 70%),var(--bg)}
#pk[hidden]{display:none}
#pktop{display:flex;align-items:center;gap:10px;padding:8px 12px;padding-top:max(8px,env(safe-area-inset-top));background:var(--glass);border-bottom:1px solid var(--line)}
#pktop .tt{flex:1;min-width:0}#pktop .tt b{display:block;font-size:16px}#pktop .tt small{color:var(--mute);font-size:12px}
.tgl{display:flex;align-items:center;gap:8px;font-size:13px;font-weight:700;color:var(--mute);background:rgba(255,255,255,.05);border:1px solid var(--line);border-radius:999px;padding:4px 6px 4px 12px;cursor:pointer;min-height:36px}
.tgl i{width:38px;height:22px;border-radius:999px;background:#3a3f4a;position:relative;transition:background .2s}
.tgl i::after{content:"";position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:50%;background:#fff;transition:left .2s}
.tgl.on{color:#fff}.tgl.on i{background:var(--grn)}.tgl.on i::after{left:19px}
#pkmain{display:grid;grid-template-columns:minmax(0,1fr) 280px;gap:12px;padding:12px;min-height:0}
#pkmain.nohelp{grid-template-columns:minmax(0,1fr)}
#pkt{position:relative;min-height:0;display:grid;place-items:center;padding:46px 70px 78px}
.felt{position:relative;width:min(100%,calc((100dvh - 360px)*1.9));aspect-ratio:1.9;border-radius:999px;background:radial-gradient(ellipse at 50% 45%,#1e9a5c,#0f6b3e 62%,#0a4a2b);box-shadow:0 0 0 14px #5a3417,0 0 0 16px #2a170a,0 0 0 22px #6d4220,0 24px 60px rgba(0,0,0,.6),inset 0 0 60px rgba(0,0,0,.45)}
.felt::before{content:"";position:absolute;inset:9%;border-radius:999px;border:2px solid rgba(255,255,255,.08)}
.mid{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);display:grid;justify-items:center;gap:8px;width:70%}
#pkpot{font-weight:800;font-size:15px;background:rgba(0,0,0,.35);border-radius:999px;padding:3px 14px;display:flex;align-items:center;gap:6px}
#pkboard{display:flex;gap:6px;justify-content:center;min-height:calc(var(--cw)*1.4)}
#pkban{font-weight:700;font-size:14px;text-align:center;background:rgba(0,0,0,.45);border-radius:12px;padding:4px 12px;max-width:100%}
#pkban:empty{display:none}#pkban.win{background:linear-gradient(135deg,rgba(255,182,72,.9),rgba(255,122,18,.9));color:#241200}
:root{--cw:46px}
.cd{width:var(--cw);height:calc(var(--cw)*1.4);border-radius:7px;background:#fff;color:#16181d;position:relative;box-shadow:0 3px 8px rgba(0,0,0,.4);flex:none;font-family:Arial,sans-serif;font-weight:800}
.cd .r{position:absolute;left:5px;top:3px;font-size:calc(var(--cw)*.38);line-height:1}
.cd .s{position:absolute;left:5px;top:calc(var(--cw)*.42);font-size:calc(var(--cw)*.3);line-height:1}
.cd .b{position:absolute;right:5px;bottom:2px;font-size:calc(var(--cw)*.62);line-height:1}
.cd.red{color:#d7262b}
.cd.bk{background:repeating-linear-gradient(45deg,#1b3d8f 0 5px,#163273 5px 10px);border:3px solid #fff}
.cd.bk::after{content:"8";position:absolute;inset:0;margin:auto;width:46%;height:33%;border-radius:50%;background:#111;color:#fff;display:grid;place-items:center;font-size:calc(var(--cw)*.24)}
.cd.slot{background:rgba(255,255,255,.07);box-shadow:inset 0 0 0 2px rgba(255,255,255,.12)}
.cd.new{animation:flip .45s ease-out}
@keyframes flip{from{transform:rotateY(90deg) translateY(-12px);opacity:.2}}
.cd.hl{box-shadow:0 0 0 3px #ffd24a,0 0 18px rgba(255,210,74,.75);transform:translateY(-4px)}
.cd.dim{filter:brightness(.55)}
.st{position:absolute;display:grid;justify-items:center;gap:3px;transform:translate(-50%,-50%);width:132px;z-index:2;transition:opacity .3s}
.st.p0{left:50%;top:100%}.st.p1{left:9%;top:82%}.st.p2{left:9%;top:18%}.st.p3{left:50%;top:0%}.st.p4{left:91%;top:18%}.st.p5{left:91%;top:82%}
.st .av{width:52px;height:52px}
.st .av b{border-width:3px}
.st.turn .av{background:conic-gradient(var(--c) calc(var(--p)*1%),rgba(255,255,255,.1) 0)}
.st .nb{background:rgba(8,10,14,.88);border:1px solid var(--line);border-radius:12px;padding:2px 10px;text-align:center;min-width:100px;max-width:132px}
.st .nb b{display:block;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st .nb span{font-size:13px;color:#ffd27a;font-weight:800}
.st.turn .nb{border-color:var(--grn);box-shadow:0 0 14px rgba(47,211,107,.45)}
.st.fold{opacity:.42}.st.out{opacity:.3}
.st.win .nb{border-color:#ffd24a;box-shadow:0 0 20px rgba(255,210,74,.7)}
.st .hc{display:flex;gap:3px;--cw:30px;position:absolute;top:-6px;left:50%;transform:translateX(18px)}
.st.p0 .hc{--cw:58px;position:static;transform:none;order:-1;margin-bottom:-14px}
.st.p0 .hc .cd:last-child{transform:rotate(6deg)}.st.p0 .hc .cd:first-child{transform:rotate(-6deg)}
.st.p0 .hc .cd.hl{transform:translateY(-6px)}
.tag{font-size:11px;font-weight:800;border-radius:999px;padding:1px 8px;background:#3a3f4a;color:#fff;white-space:nowrap}
.tag.f{background:#c8333a}.tag.c{background:#2d6fd6}.tag.r{background:#e8771a}.tag.a{background:#b0123b}.tag.k{background:#4b5260}
.bt{position:absolute;display:flex;align-items:center;gap:4px;font-weight:800;font-size:13px;color:#ffd27a;transform:translate(-50%,-50%);z-index:1}
.bt i,.pkchip{width:16px;height:16px;border-radius:50%;background:radial-gradient(circle,#fff 0 28%,#e8771a 30% 60%,#fff 62% 70%,#e8771a 72%);box-shadow:0 1px 3px rgba(0,0,0,.5);display:inline-block}
.bt.p0{left:50%;top:76%}.bt.p1{left:24%;top:70%}.bt.p2{left:24%;top:30%}.bt.p3{left:50%;top:22%}.bt.p4{left:76%;top:30%}.bt.p5{left:76%;top:70%}
.dl{position:absolute;width:22px;height:22px;border-radius:50%;background:#fff;color:#111;font-size:12px;font-weight:800;display:grid;place-items:center;box-shadow:0 2px 6px rgba(0,0,0,.5);transform:translate(-50%,-50%);z-index:3;transition:left .5s,top .5s}
.dl.p0{left:62%;top:86%}.dl.p1{left:19%;top:88%}.dl.p2{left:19%;top:10%}.dl.p3{left:62%;top:12%}.dl.p4{left:81%;top:10%}.dl.p5{left:81%;top:88%}
.empty-seat{position:absolute;transform:translate(-50%,-50%);width:110px;text-align:center;border:2px dashed rgba(255,255,255,.18);border-radius:16px;padding:10px 6px;color:var(--mute);font-size:12px;font-weight:700}
.kick{position:absolute;right:-6px;top:-6px;width:24px;height:24px;min-height:0;padding:0;border-radius:50%;background:#c8333a;font-size:13px;line-height:1;border:2px solid #0d1016}
.plus{position:absolute;left:50%;top:30%;transform:translate(-50%,-50%);font-size:12px;color:#7cf2a0;font-weight:800;animation:up 1.6s ease-out forwards;white-space:nowrap}
@keyframes up{to{top:-30%;opacity:0}}
#pkhelp{background:var(--glass);border:1px solid var(--line);border-radius:20px;padding:14px;display:grid;gap:10px;align-content:start;overflow-y:auto;min-height:0}
#pkhelp[hidden]{display:none}
#pkhelp h4{margin:0;font-size:13px;color:var(--mute);font-weight:700}
.hand{font-size:20px;font-weight:800;line-height:1.15}
.meter{height:10px;border-radius:9px;background:linear-gradient(90deg,#c8333a,#e8771a 35%,#ffd24a 55%,#2fd36b);position:relative}
.meter i{position:absolute;top:-4px;width:6px;height:18px;border-radius:3px;background:#fff;box-shadow:0 0 6px rgba(0,0,0,.6);transform:translateX(-50%);transition:left .4s}
.mlab{display:flex;justify-content:space-between;font-size:11px;color:var(--mute)}
.pkeq{font-size:15px}.pkeq b{font-size:22px}
.sug{border-radius:14px;padding:10px 12px;background:rgba(58,168,255,.12);border:1px solid rgba(58,168,255,.35);font-size:14px}
.sug b{display:block;font-size:16px;margin-bottom:2px}
.coach{font-size:13px;color:#cfd6e2;background:rgba(255,255,255,.04);border-radius:12px;padding:8px 10px}
.lock{font-size:12px;color:var(--mute)}
.hbtn{display:flex;gap:6px}.hbtn button{flex:1;min-height:36px;font-size:13px}
#pkbar{padding:10px 12px;padding-bottom:max(10px,env(safe-area-inset-bottom));background:var(--glass);border-top:1px solid var(--line);display:grid;gap:8px}
.acts2{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.acts2 button{min-height:54px;font-size:17px;display:grid;place-items:center;line-height:1.05;border:0}
.acts2 button small{font-size:11px;font-weight:600;opacity:.85}
#aF{background:linear-gradient(#e0474e,#b3262d)}#aC{background:linear-gradient(#3b86f0,#2160c4)}#aR{background:linear-gradient(#ffb648,#ff7a12);color:#241200}
.rz{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:8px;align-items:center}
.rz input[type=range]{width:100%;accent-color:#ff8a1f;height:28px}
.rz button{min-height:38px;width:42px;padding:0;font-size:20px}
.pre{display:flex;gap:6px;flex-wrap:wrap}.pre button{min-height:32px;font-size:12px;padding:0 10px;border-radius:999px}
#rzv{font-weight:800;color:#ffd27a;min-width:90px;text-align:center}
.wait{display:flex;gap:8px;flex-wrap:wrap;align-items:center;justify-content:center}
.wait .bots button{min-height:44px}
.lvls{display:flex;gap:4px;background:rgba(0,0,0,.25);border-radius:12px;padding:3px}.lvls button{min-height:34px;font-size:12px;padding:0 10px;border:0;background:transparent;color:var(--mute)}.lvls button.on{background:rgba(255,255,255,.12);color:#fff}
.status{text-align:center;color:var(--mute);font-weight:600;min-height:24px}
.htab{display:grid;gap:6px}.htab div{display:grid;grid-template-columns:120px minmax(0,1fr);gap:8px;align-items:center;font-size:13px}
.htab .mini{display:flex;gap:2px;--cw:22px}.htab b{font-size:13px}
.steps{display:grid;gap:8px;text-align:left}.steps div{display:grid;grid-template-columns:28px minmax(0,1fr);gap:8px}.steps i{font-style:normal;width:26px;height:26px;border-radius:50%;background:var(--acc);color:#241200;display:grid;place-items:center;font-weight:800}
.places{display:grid;gap:6px}.places div{display:flex;align-items:center;gap:10px;background:rgba(255,255,255,.05);border-radius:12px;padding:6px 10px}.places b{width:28px;text-align:center}
@media(max-width:900px){#pkmain{grid-template-columns:minmax(0,1fr)}#pkhelp{order:2;max-height:30dvh}}
@media(max-width:700px){:root{--cw:34px}#pkt{padding:40px 44px 70px}.felt{width:100%}.st{width:96px}.st .av{width:40px;height:40px}.st .nb{min-width:76px;padding:1px 6px}.st .nb b,.st .nb span{font-size:11px}.st .hc{--cw:22px}.st.p0 .hc{--cw:46px}.tag{font-size:10px}#pktop .tgl span{display:none}.acts2 button{min-height:48px;font-size:15px}}
@media(max-width:900px){#pkhelp{max-height:132px;padding:10px 12px;gap:6px}#pkhelp .coach,#pkhelp .hbtn,#pkhelp .mlab{display:none}#pkhelp.open{max-height:46dvh}#pkhelp.open .coach,#pkhelp.open .hbtn{display:flex}#pkhelp.open .coach{display:block}#pkhelp .hand{font-size:17px}#pkhelp .sug{padding:6px 10px;font-size:13px}#pkhelp .sug b{font-size:14px}.more{display:block!important}}
#pkhelp{position:relative}.more{display:none;position:absolute;right:10px;top:8px;min-height:28px;font-size:12px;padding:0 10px;z-index:1}
@media(orientation:portrait) and (max-width:700px){#pkmain{grid-template-rows:minmax(0,1fr) auto;padding:8px;gap:8px}#pkt{padding:34px 40px 64px}.felt{width:min(100%,max(230px,calc((100dvh - 430px)*.62)));aspect-ratio:.62}.st.p1{left:6%;top:72%}.st.p2{left:6%;top:30%}.st.p4{left:94%;top:30%}.st.p5{left:94%;top:72%}.st.p3{top:3%}.bt.p1{left:26%;top:66%}.bt.p2{left:26%;top:36%}.bt.p3{top:16%}.bt.p4{left:74%;top:36%}.bt.p5{left:74%;top:66%}.bt.p0{top:80%}.dl.p0{left:68%;top:90%}.mid{width:86%}}
/* poker 2: animações, pré-ações, emojis */
.flyc{position:fixed;left:0;top:0;width:16px;height:16px;border-radius:50%;background:radial-gradient(circle,#fff 0 28%,#e8771a 30% 60%,#fff 62% 70%,#e8771a 72%);box-shadow:0 2px 5px rgba(0,0,0,.5);z-index:50;transition:transform .55s cubic-bezier(.3,.8,.4,1);pointer-events:none}
.cd.deal{animation:dealin .45s cubic-bezier(.2,.8,.3,1) backwards}
@keyframes dealin{from{transform:translate(var(--fx),var(--fy)) rotate(-40deg) scale(.5);opacity:.2}}
.cd.flipin{animation:flipin .55s ease-out}
@keyframes flipin{0%{transform:rotateY(90deg) scale(1.1)}100%{transform:rotateY(0)}}
.st.win .av{animation:winpulse 1s ease-in-out 2}
@keyframes winpulse{50%{transform:scale(1.12);box-shadow:0 0 30px rgba(255,210,74,.8)}}
.say{position:absolute;bottom:calc(100% + 4px);left:50%;transform:translateX(-50%);background:#fff;color:#16181d;font-weight:800;font-size:13px;border-radius:14px;padding:4px 10px;white-space:nowrap;box-shadow:0 6px 16px rgba(0,0,0,.45);animation:pop .3s cubic-bezier(.3,1.6,.5,1);z-index:6}
.say::after{content:"";position:absolute;left:50%;top:100%;transform:translateX(-50%);border:6px solid transparent;border-top-color:#fff}
.preacts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.preacts button{min-height:44px;font-size:14px;border-radius:14px;background:rgba(255,255,255,.05)}
.preacts button.on{background:rgba(47,211,107,.18);border-color:var(--grn);color:#fff}
.preacts button.on::before{content:"✓ "}
.pre{display:grid!important;grid-template-columns:repeat(5,minmax(0,1fr));gap:6px}.pre button{min-height:38px!important;font-size:13px!important;border-radius:12px!important;padding:0 4px!important}
#rzv{font-size:18px;text-align:right}
.rz{grid-template-columns:auto minmax(0,1fr) auto minmax(86px,auto)!important}
#pkpal{position:absolute;left:12px;bottom:150px;z-index:12;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;background:rgba(20,23,30,.97);border:1px solid var(--line);border-radius:18px;padding:10px;box-shadow:0 18px 40px rgba(0,0,0,.6);width:min(380px,calc(100% - 24px));animation:pop .2s}
#pkpal[hidden]{display:none}
#pkpal button{min-height:44px;font-size:13px;padding:0 4px;border-radius:12px}
#pkemo{font-size:20px}
.showc{display:flex;gap:8px;justify-content:center}.showc button{min-height:46px}
body.pip #pkmain{grid-template-columns:minmax(0,1fr);padding:6px}body.pip #pkhelp{display:none}
</style>
<div id="pk" hidden>
<header id="pktop">
<button id="pkmenu" class="ib" aria-label="Menu"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>
<div class="tt"><b>Poker Texas Hold'em</b><small id="pkinfo"></small></div>
<button class="ib" id="pkemo" aria-label="Emojis e frases" title="Emojis e frases">😊</button><button class="tgl" id="dtgl" aria-label="Dicas"><span>Dicas</span><i></i></button>
<button id="pkpip" class="ib" title="Janela flutuante" aria-label="Abrir em janela flutuante"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><rect x="2.5" y="4.5" width="19" height="15" rx="2.5"/><rect x="12" y="11" width="7.5" height="6" rx="1.2" fill="currentColor"/></svg></button>
</header>
<section id="pkmain">
<div id="pkt"><div class="felt" id="felt"><div class="mid"><div id="pkpot"><i class="pkchip"></i><span>Pote: 0</span></div><div id="pkboard"></div><div id="pkban"></div></div><div id="pkseats"></div></div></div>
<aside id="pkhelp"></aside>
</section>
<footer id="pkbar"></footer>
<div id="pkpal" hidden></div>
</div>

<div class="ov" id="pkm"><div class="box wide" id="pkmbox"></div></div>

<script>
{
const cv=document.getElementById('t'),cx=cv.getContext('2d');
const R=11,L=1000,W=500,RL=48,CW=L+RL*2,CH=W+RL*2,TURN=40,STEP=1/60;
const DPR=Math.min(2,window.devicePixelRatio||1);
const COL=['#f6f4ee','#f7c51e','#1f56d6','#e0262d','#6a34b0','#f57a1c','#169447','#8a1f24','#18181a'];
const col=n=>n<=8?COL[n]:COL[n-8];
const RGB=COL.map(h=>[parseInt(h.slice(1,3),16),parseInt(h.slice(3,5),16),parseInt(h.slice(5,7),16)]);
const kind=n=>n===8?8:n<8?'s':'l';
const GN={s:'Lisas',l:'Listradas'};
const PK=[[-10,-10,30],[L/2,-10,23],[L+10,-10,30],[-10,W+10,30],[L/2,W+10,23],[L+10,W+10,30]]; // desenho/animação
const CG=38,MG=27; // boca das caçapas: canto e meio
const JAWS=[[CG,0],[0,CG],[L-CG,0],[L,CG],[0,W-CG],[CG,W],[L,W-CG],[L-CG,W],[L/2-MG,0],[L/2+MG,0],[L/2-MG,W],[L/2+MG,W]];
const inMouthX=x=>x<CG||x>L-CG||Math.abs(x-L/2)<MG,inMouthY=y=>y<CG||y>W-CG;
let pipWin=null;
const win=()=>pipWin||window;
const $=id=>document.getElementById(id)||(pipWin?pipWin.document.getElementById(id):null);
const ls={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
let TK=ls.get('sinucaTk');if(!TK){TK=Math.random().toString(36).slice(2)+Date.now().toString(36);ls.set('sinucaTk',TK)}

const MEDAL={primeira:['Primeira vitória','Ganhou a primeira partida','★'],mesa_limpa:['Mesa limpa','Venceu sem o adversário encaçapar nenhuma','◎'],duas:['Duas de uma vez','2 bolas suas numa tacada','⁂'],embalado:['Embalado','3 vitórias seguidas','➚'],imparavel:['Imparável','5 vitórias seguidas','✹'],virada:['Virada','Venceu estando 4+ bolas atrás','↺'],abertura:['Abertura de ouro','Encaçapou na saída','✺'],na_mesa:['Dono da mesa','4 bolas seguidas na mesma vez','❖'],matador:['Matador','10 vitórias','✪'],veterano:['Veterano','50 partidas','✦'],colecionador:['Colecionador','3 itens da loja','◆'],campeao:['Campeão do mês','1º do ranking no mês','♛']};
const SHOP=[['cue_classico','cue','Taco Clássico',0,1],['cue_carbono','cue','Taco Carbono',150,2],['cue_rubi','cue','Taco Rubi',350,3],['cue_neon','cue','Taco Neon',500,4],['cue_dourado','cue','Taco Dourado',800,6],['cue_galaxia','cue','Taco Galáxia',1200,8],['mesa_azul','mesa','Mesa Azul',0,1],['mesa_verde','mesa','Mesa Verde Clássica',120,1],['mesa_vinho','mesa','Mesa Vinho',300,3],['mesa_roxa','mesa','Mesa Roxa',300,3],['mesa_grafite','mesa','Mesa Grafite',450,5],['mesa_por_do_sol','mesa','Mesa Pôr do Sol',700,7]].map(([id,t,name,price,lvl])=>({id,t,name,price,lvl}));
const TABLES={mesa_azul:['#2fb8f3','#1797db','#0b5f9c','#0d6aa8'],mesa_verde:['#45c172','#1f9a4c','#0d5f30','#137a3d'],mesa_vinho:['#c94a62','#962440','#560d1f','#7d1a31'],mesa_roxa:['#a27cf5','#6e43d4','#381b82','#5230a3'],mesa_grafite:['#66717f','#434c58','#1f242b','#353d47'],mesa_por_do_sol:['#ffbd6a','#f0742c','#8f2a3e','#b8452f']};
const CUES={
 cue_classico:[[0,'#e9eef5'],[.01,'#e9eef5'],[.011,'#2d7ff9'],[.026,'#2d7ff9'],[.027,'#fbf3e1'],[.04,'#fbf3e1'],[.041,'#f2dcac'],[.56,'#dcb877'],[.561,'#111'],[.575,'#111'],[.576,'#ffb648'],[.59,'#ffb648'],[.591,'#16181d'],[.75,'#262a33'],[.751,'#ff8a1f'],[.76,'#ff8a1f'],[.761,'#16181d'],[1,'#0b0c0f']],
 cue_carbono:[[0,'#f2f2f2'],[.012,'#f2f2f2'],[.013,'#222'],[.03,'#222'],[.031,'#4a4f58'],[.3,'#2b2f36'],[.56,'#1b1e24'],[.561,'#e8e8e8'],[.57,'#e8e8e8'],[.571,'#101114'],[.8,'#24272e'],[.801,'#e8e8e8'],[.81,'#e8e8e8'],[.811,'#101114'],[1,'#050506']],
 cue_rubi:[[0,'#f5f0f0'],[.012,'#f5f0f0'],[.013,'#2d7ff9'],[.026,'#2d7ff9'],[.027,'#fff3e6'],[.04,'#fff3e6'],[.041,'#e8c88f'],[.5,'#d9a65e'],[.501,'#ffd27a'],[.515,'#ffd27a'],[.516,'#8e0f1f'],[.7,'#c0182e'],[.701,'#ffd27a'],[.71,'#ffd27a'],[.711,'#5e0814'],[1,'#2a0308']],
 cue_neon:[[0,'#e9feff'],[.012,'#e9feff'],[.013,'#00e5ff'],[.03,'#00e5ff'],[.031,'#13161f'],[.3,'#1b2030'],[.56,'#121521'],[.561,'#ff2bd6'],[.58,'#ff2bd6'],[.581,'#0c0e16'],[.78,'#00e5ff'],[.79,'#00e5ff'],[.791,'#0c0e16'],[1,'#05060a']],
 cue_dourado:[[0,'#fffaf0'],[.012,'#fffaf0'],[.013,'#111'],[.03,'#111'],[.031,'#fff2c4'],[.2,'#f7d774'],[.45,'#d9a92e'],[.56,'#f5d36a'],[.561,'#111'],[.58,'#111'],[.581,'#f7d774'],[.75,'#b8861b'],[.751,'#111'],[.76,'#111'],[.761,'#e3b23c'],[1,'#7a5410']],
 cue_galaxia:[[0,'#ffffff'],[.012,'#ffffff'],[.013,'#7c5cff'],[.03,'#7c5cff'],[.031,'#c9d7ff'],[.2,'#8fa6ff'],[.4,'#5b4fe0'],[.56,'#2b1d7a'],[.561,'#00e5ff'],[.57,'#00e5ff'],[.571,'#1a0f4f'],[.8,'#3b1f8f'],[.801,'#ff6ad5'],[.81,'#ff6ad5'],[.811,'#120a33'],[1,'#05020f']]};
const cueCss=id=>'linear-gradient(90deg,'+(CUES[id]||CUES.cue_classico).map(([o,c])=>c+' '+(o*100).toFixed(1)+'%').join(',')+')';
const tableCss=id=>{const t=TABLES[id]||TABLES.mesa_azul;return`radial-gradient(circle at 50% 50%,${t[0]},${t[1]} 55%,${t[2]})`};
let botBusy=false;
let rkGame='pool';
let myProf=null,rkTab='mes',lastLobby=null,lastRes=null,shownRes=null,stTab='cue',myTable='mesa_azul';
let myRoom=null,myId=null,invShown=false,V=0,AS=0,LVv=0,seats=[null,null],G=null,me=-1,balls=[],aim=0,power=0,spin=[0,0],sim=false,playing=null,pending=null,rec=null,remote=null,waitT=null,acc=0,alpha=1,simT=0,lastAim='',lastAimT=0,off=0,lastTO=0,rot=false,som=ls.get('sinucaSom')!=='0',K=1,anims=[];

const name=i=>seats[i]?seats[i].name:'Jogador '+(i+1);
const cue=()=>balls[0];
const left=g=>balls.filter(b=>b.in&&b.n&&b.n!==8&&kind(b.n)===g).length;
const toB=a=>a.map(([n,x,y,i])=>({n,x,y,px:x,py:y,vx:0,vy:0,in:!!i}));
const fromB=()=>balls.map(b=>[b.n,b.x,b.y,b.in?1:0]);
const myTurn=()=>!!G&&G.phase==='aim'&&!sim&&me===G.turn;
const say=t=>{$('msg').textContent=t};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const show=(id,on)=>$(id).classList.toggle('show',on);
const hue=s=>{let h=0;for(const c of String(s))h=(h*31+c.charCodeAt(0))%360;return h};
const avBg=s=>`linear-gradient(135deg,hsl(${hue(s)} 80% 60%),hsl(${(hue(s)+40)%360} 75% 42%))`;

/* som */
let ac=null,lastS=0;
const unlock=()=>{if(!ac){try{ac=new (window.AudioContext||window.webkitAudioContext)()}catch(e){}}if(ac&&ac.state==='suspended')ac.resume().catch(()=>{})};
function snd(v,f,d,type){if(!ac||!som)return;const t=ac.currentTime;if(t-lastS<.018)return;lastS=t;const o=ac.createOscillator(),g=ac.createGain();o.type=type||'triangle';o.frequency.value=f;g.gain.setValueAtTime(Math.max(.001,Math.min(.3,v)),t);g.gain.exponentialRampToValueAtTime(.001,t+d);o.connect(g).connect(ac.destination);o.start(t);o.stop(t+d+.01)}

/* rede: o servidor segura a resposta até algo mudar */
function online(ok){$('net').classList.toggle('off',!ok)}
function toast(t){const e=$('toast');e.textContent=t;e.classList.add('show');clearTimeout(toast.t);toast.t=setTimeout(()=>e.classList.remove('show'),3200)}
function ingest(d){
 if(!d)return;
 if(d.now)off=d.now-Date.now()/1000;
 if(d.lv)LVv=d.lv;
 if(d.me){myId=d.me.id;if(d.me.room!==myRoom)switchRoom(d.me.room);me=d.me.room?d.me.seat:-1}
 else if('lv' in d&&!myRoom){myId=null;myProf=null}
 if(d.prof){myProf=d.prof;if(myProf.eq.mesa!==myTable){myTable=myProf.eq.mesa;if(tableCv)buildTable()}}
 if(!myRoom)meUI();
 if(d.room&&d.room.v>V){V=d.room.v;
  if(d.room.kind==='poker'){PKS=d.room;pkShow(true);pkRender()}
  else{pkShow(false);seats=d.room.seats;lastRes=d.room.last||null;onGame(d.room.game);hud();if(G&&G.phase==='over')rewards()}}
 if('as' in d)AS=d.as;
 if('aim' in d)remote=d.aim;
 if(d.lobby)lobbyUI(d.lobby);
 if(d.invite){$('invb').style.width=(d.invite.left/30*100)+'%';if(!invShown){invShown=true;$('invt').textContent=d.invite.name+(d.invite.game==='poker'?' te chamou para o poker!':' te chamou para a sinuca!');show('inv',true);snd(.2,660,.15,'sine');setTimeout(()=>snd(.2,990,.25,'sine'),140)}}
 else if(invShown&&!myRoom){invShown=false;show('inv',false)}
 if(d.note)toast(d.note);
}
async function post(path,body){
 try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({},body,{token:TK}))});
  const d=await r.json();online(true);if(d.err)return d;ingest(d);return d}
 catch(e){online(false);return{err:'Sem conexão com o servidor'}}
}
async function poll(){
 let wait=0;
 try{
  const q=myRoom?'/s?w=1&v='+V+'&a='+AS+(PKS&&PKS.phase==='wait'&&PKS.host===PKS.me?'&u=1':''):'/s?w=1&l=1&lv='+LVv;
  const r=await fetch(q,{cache:'no-store',headers:{'X-T':TK}});ingest(await r.json());online(true);splashOff();
 }catch(e){online(false);wait=1500}
 win().setTimeout(poll,wait);
}
function splashOff(){const s=$('splash');if(s&&!s.classList.contains('off')){s.classList.add('off');setTimeout(()=>{s.style.display='none'},450)}}
function switchRoom(rid){
 myRoom=rid;V=0;AS=0;if(!rid)LVv=0;PKS=null;pkBarKey='';pkShow(false);show('pkm',false);G=null;balls=[];seats=[null,null];sim=false;pending=null;playing=null;remote=null;anims=[];clearTimeout(waitT);
 show('ov',false);show('menu',false);if(rid){invShown=false;for(const m of['inv','play','pmod','shop','who','notif','celeb'])show(m,false)}
 $('lobby').classList.toggle('show',!rid);
 if(rid){layout();hud();hint()}else if(pipWin)pipWin.close();
}
function setH(id,h){const e=$(id);if(e.dataset.h!==h){e.dataset.h=h;e.innerHTML=h}}
const ago=t=>{const s=Date.now()/1000+off-t;return s<60?'agora':s<3600?Math.floor(s/60)+' min':s<86400?Math.floor(s/3600)+' h':Math.floor(s/86400)+' d'};
function lobbyUI(lb){
 lastLobby=lb;
 const others=lb.users.filter(u=>u.id!==myId),free=others.filter(u=>u.st==='livre');
 $('cnt').textContent=lb.users.length?lb.users.length+(lb.users.length>1?' pessoas':' pessoa'):'';
 $('wonline').textContent=lb.users.length?lb.users.length+(lb.users.length>1?' pessoas jogando agora':' pessoa jogando agora'):'';
 const stx={livre:'<small class="ok">Disponível</small>',jogando:'<small>Jogando</small>',assistindo:'<small>Assistindo</small>'};
 const meU=lb.users.find(u=>u.id===myId);
 let h=(meU?[meU]:[]).concat(others).map(u=>`<button class="op ${u.id===myId?'me':''} ${u.st!=='livre'?'busy':''}" data-who="${esc(u.id)}"><span class="ini on" style="background:${avBg(u.name)}">${esc(u.name.charAt(0).toUpperCase())}<span class="lv">${u.lvl}</span></span><b>${u.id===myId?'Você':esc(u.name)}</b>${stx[u.st]||''}</button>`).join('');
 if(!lb.users.length)h='<p class="invite-hint">Ninguém por aqui ainda.</p>';
 setH('onrow',h);
 $('onhint').textContent=free.length?'Toque em alguém para chamar para uma partida.':(others.length?'Todo mundo está jogando agora. Que tal treinar contra o robô?':'Só você por aqui. Mande o link para a turma ou jogue contra o robô.');
 setH('rlist',lb.rooms.length?lb.rooms.map(r=>`<li><span class="tx"><b>${r.poker?'♠ Poker: '+r.names.map(esc).join(', '):esc(r.names[0])+' <span style="color:var(--mute)">vs</span> '+esc(r.names[1])}</b><small>${r.poker&&r.phase==='wait'?'Montando a mesa':'Partida em andamento'}${r.watch?' · '+r.watch+' assistindo':''}</small></span>${myId?`<button data-watch="${esc(r.id)}">Assistir</button>`:''}</li>`).join(''):'<li class="empty">Nenhuma partida agora.</li>');
 // chips dos cartões de jogo
 const pos=(arr)=>{const i=arr.findIndex(r=>r.id===myId);return i>=0?i+1:0};
 const rp=pos(lb.rank.mes),rk=pos(lb.rank.pk_mes),lp=lb.rooms.filter(r=>!r.poker).length,lk=lb.rooms.filter(r=>r.poker).length;
 setH('gcPool',(rp?`<span class="chip rank">${rp}º no mês</span>`:'')+(lp?`<span class="chip">${lp} mesa${lp>1?'s':''} rolando</span>`:'')+(!rp&&!lp?'<span class="chip">Jogue e entre no ranking</span>':''));
 setH('gcPoker',(rk?`<span class="chip rank">${rk}º no mês</span>`:'')+(lk?`<span class="chip">${lk} mesa${lk>1?'s':''} rolando</span>`:'')+(!rk&&!lk?'<span class="chip">Com dicas para iniciantes</span>':''));
 rankUI();if($('play').classList.contains('show'))playUI();
 meUI();notifyFeed(lb.feed);rankWatch(rp,rk);
}
const ord=n=>n+'º';
function rankUI(){
 if(!lastLobby)return;const rk=lastLobby.rank,list=rk[(rkGame==='poker'?'pk_':'')+rkTab]||[];
 $('season').textContent=(rkGame==='poker'?'Poker':'Sinuca')+' · '+(rkTab==='mes'?rk.season:'desde sempre');
 const top=list.slice(0,3),av=r=>`<span class="ini" style="background:${avBg(r.name)}">${esc(r.name.charAt(0).toUpperCase())}<span class="lv">${r.lvl}</span></span>`;
 const pod=(r,cls,n)=>r?`<div class="pod ${cls}" data-prof="${esc(r.id)}">${n===1?'<span class="crown">♛</span>':''}${av(r)}<b>${esc(r.name)}</b><small>${r.pts} pts · ${r.w}V</small><div class="base">${n}</div></div>`:'<div></div>';
 setH('podium',top.length?pod(top[1],'second',2)+pod(top[0],'first',1)+pod(top[2],'third',3):'');
 setH('rank',list.length?list.slice(3).map((r,i)=>`<li class="rk ${r.id===myId?'mine':''}" data-prof="${esc(r.id)}"><span class="pos">${ord(i+4)}</span>${av(r)}<span class="tx"><b>${esc(r.name)}</b><small>${r.w}V · ${r.l}D</small></span><span class="pts">${r.pts}<small>pontos</small></span></li>`).join('')+(list.length<=3?'':''):'<li class="empty">Ninguém jogou ainda. Seja o primeiro!</li>');
 setH('champs',rk.champs.length&&rkGame==='pool'?'<p class="champ">Campeões do mês: '+rk.champs.map(c=>esc(c.name)+' ('+esc(c.season.slice(5))+'/'+esc(c.season.slice(2,4))+')').join(' · ')+'</p>':'');
}
document.querySelectorAll('[data-rg]').forEach(b=>b.onclick=()=>{rkGame=b.dataset.rg;document.querySelectorAll('[data-rg]').forEach(x=>x.classList.toggle('on',x===b));rankUI()});
document.querySelectorAll('[data-rk]').forEach(b=>b.onclick=()=>{rkTab=b.dataset.rk;document.querySelectorAll('[data-rk]').forEach(x=>x.classList.toggle('on',x===b));rankUI()});
let curTab='home';
function tab(t){curTab=t;document.querySelectorAll('#nav [data-tab]').forEach(b=>b.classList.toggle('on',b.dataset.tab===t));document.querySelectorAll('#tabs .tab').forEach(s=>s.classList.toggle('on',s.id==='t-'+t));$('lobby').scrollTop=0;if(t==='prof')loadMyProfile();if(t==='shop')shopUI()}
$('lobby').addEventListener('click',e=>{const b=e.target.closest('[data-tab]');if(b){tab(b.dataset.tab)}});
function meUI(){
 const logged=!!myId&&!!myProf;
 $('welcome').hidden=logged;$('shell').hidden=!logged;
 if(!logged)return;
 const p=myProf;
 $('hav').innerHTML=esc(p.name.charAt(0).toUpperCase())+'<span class="lv">'+p.lvl+'</span>';$('hav').style.background=avBg(p.name);
 $('hname').textContent=p.name;$('hxp').style.width=(p.xp/p.need*100).toFixed(1)+'%';$('hxpt').textContent='Nível '+p.lvl+' · '+p.xp+'/'+p.need+' XP';
 $('hcoins').textContent='◉ '+p.coins;$('scoins2').textContent=p.coins;
 const hr=new Date().getHours();$('hello').innerHTML=(hr<12?'Bom dia':hr<18?'Boa tarde':'Boa noite')+', '+esc(p.name)+'!<small>Bora jogar?</small>';
 celebCheck(p);
}
$('logout').onclick=async()=>{await post('/logout',{});myId=null;myProf=null;celebBase=null;meUI();toast('Você saiu. Entre com outro nome.')};
$('psom').onclick=()=>{som=!som;ls.set('sinucaSom',som?'1':'0');$('psom').textContent='Som: '+(som?'ligado':'desligado')};
$('psom').textContent='Som: '+(som?'ligado':'desligado');
document.addEventListener('click',e=>{const t=e.target.closest('[data-prof]');if(t&&!e.target.closest('button[data-inv]'))openProfile(t.dataset.prof)});
function profileHtml(p,mine){
 const pct=p.games?Math.round(p.wins/p.games*100):0,prec=p.shots?Math.round(p.pots/p.shots*100):0;
 return`<div style="display:grid;justify-items:center;gap:8px"><span class="me-av" style="background:${avBg(p.name)}">${esc(p.name.charAt(0).toUpperCase())}<span class="lv">${p.lvl}</span></span><h2>${esc(p.name)}</h2>${p.titles.length?`<div class="titles">${p.titles.map(t=>`<span class="chip gold">♛ ${esc(t)}</span>`).join('')}</div>`:''}<div class="titles"><span class="chip">Nível ${p.lvl}</span><span class="chip">Sinuca ${p.selo} pts</span>${p.pk?`<span class="chip">Poker ${p.pk.season.elo} pts</span>`:''}</div></div>
 <h3 style="margin:4px 0 0">Sinuca</h3><div class="stats"><div><b>${p.wins}</b><small>Vitórias</small></div><div><b>${p.losses}</b><small>Derrotas</small></div><div><b>${pct}%</b><small>Aproveit.</small></div><div><b>${p.games}</b><small>Partidas</small></div><div><b>${p.best}</b><small>Maior seq.</small></div><div><b>${p.pots}</b><small>Bolas</small></div><div><b>${prec}%</b><small>Acerto</small></div><div><b>${p.fouls}</b><small>Faltas</small></div></div>
 ${p.botw&&Object.keys(p.botw).length?`<p style="text-align:center">Contra robôs: ${[1,2,3,4].filter(k=>p.botw[k]).map(k=>['','Fácil','Médio','Difícil','Mestre'][k]+' '+p.botw[k]+'V').join(' · ')}</p>`:''}
 ${p.freg?`<p style="text-align:center">Freguês: <b>${esc(p.freg.name)}</b> (${p.freg.w} x ${p.freg.l})</p>`:''}
 ${p.pk?`<h3 style="margin:4px 0 0">Poker</h3><div class="stats"><div><b>${p.pk.season.elo}</b><small>Pts no mês</small></div><div><b>${p.pk.wins}</b><small>Mesas ganhas</small></div><div><b>${p.pk.games}</b><small>Mesas</small></div><div><b>${p.pk.hands}</b><small>Mãos ganhas</small></div></div>${p.pk.best>=0?`<p style="text-align:center">Melhor mão: <b>${['Carta alta','Um par','Dois pares','Trinca','Sequência','Flush','Full house','Quadra','Straight flush'][p.pk.best]}</b></p>`:''}`:''}
 <h3 style="margin:4px 0 0">Medalhas ${p.medals.length}/${Object.keys(MEDAL).length}</h3>
 <div class="medals">${Object.entries(MEDAL).map(([k,m])=>`<div class="md ${p.medals.includes(k)?'':'off'}"><i>${m[2]}</i><b>${m[0]}</b><small>${m[1]}</small></div>`).join('')}</div>`;
}
async function fetchProfile(id){try{const p=await (await fetch('/profile?id='+encodeURIComponent(id),{cache:'no-store'})).json();return p&&!p.err?p:null}catch(e){return null}}
async function openProfile(id){
 if(id===myId&&!myRoom){show('who',false);tab('prof');return}
 const p=await fetchProfile(id);if(!p){toast('Não consegui abrir o perfil');return}
 $('pbox').innerHTML=profileHtml(p)+'<button id="pclose">Fechar</button>';show('who',false);show('pmod',true);$('pclose').onclick=()=>show('pmod',false);
}
async function loadMyProfile(){if(!myId)return;const p=await fetchProfile(myId);if(p&&curTab==='prof')setH('profbox',profileHtml(p,true))}
function openShop(){if(!myProf){toast('Entre primeiro');return}if(!myRoom){tab('shop');return}shopUI();show('shop',true)}
function shopUI(){
 const p=myProf;if(!p)return;$('scoins').textContent=p.coins;$('scoins2').textContent=p.coins;
 const h=SHOP.filter(i=>i.t===stTab).map(i=>{
  const has=p.inv.includes(i.id),eq=p.eq[i.t]===i.id,lock=p.lvl<i.lvl;
  const sw=i.t==='cue'?`<div class="sw cue" style="background:${cueCss(i.id)}"></div>`:`<div class="sw" style="background:${tableCss(i.id)};border:4px solid #2a2e36"></div>`;
  const bt=eq?'<button disabled>Em uso</button>':has?`<button data-eq="${i.id}">Usar</button>`:lock?`<button disabled>Nível ${i.lvl}</button>`:`<button class="o" data-buy="${i.id}" ${p.coins<i.price?'disabled':''}>◉ ${i.price}</button>`;
  return`<div class="it ${eq?'eq':''}">${sw}<b>${i.name}</b><small>${i.price?'◉ '+i.price+' · nível '+i.lvl:'Grátis'}</small>${bt}</div>`}).join('');
 $('shopg').innerHTML=h;$('shopg2').innerHTML=h;
}
document.querySelectorAll('[data-st]').forEach(b=>b.onclick=()=>{stTab=b.dataset.st;document.querySelectorAll('[data-st]').forEach(x=>x.classList.toggle('on',x.dataset.st===stTab));shopUI()});
async function shopClick(e){
 const b=e.target.closest('[data-buy],[data-eq]');if(!b)return;b.disabled=true;
 const d=b.dataset.buy?await post('/buy',{item:b.dataset.buy}):await post('/equip',{item:b.dataset.eq});
 if(d.err){toast(d.err);shopUI();return}
 myProf=d.prof;if(myProf.eq.mesa!==myTable){myTable=myProf.eq.mesa;buildTable()}
 shopUI();meUI();toast(b.dataset.buy?'Comprado e equipado!':'Equipado!');
}
$('shopg').addEventListener('click',shopClick);$('shopg2').addEventListener('click',shopClick);
$('shopx').onclick=()=>show('shop',false);
/* jogos */
$('playPool').onclick=()=>{if(!myId)return;unlock();step('pst1');playUI();show('play',true)};
$('playPoker').onclick=async()=>{if(!myId)return;unlock();$('playPoker').disabled=true;const d=await post('/pk/create',{});$('playPoker').disabled=false;if(d.err)toast(d.err)};
/* tocar em alguém online */
$('onrow').addEventListener('click',e=>{
 const b=e.target.closest('[data-who]');if(!b||!lastLobby)return;const u=lastLobby.users.find(x=>x.id===b.dataset.who);if(!u)return;
 if(u.id===myId){tab('prof');return}
 const free=u.st==='livre';
 $('whobox').innerHTML=`<span class="ini on who-av" style="background:${avBg(u.name)}">${esc(u.name.charAt(0).toUpperCase())}<span class="lv">${u.lvl}</span></span><h2>${esc(u.name)}</h2><p>${free?'Disponível agora':u.st==='jogando'?'Está jogando agora':'Está assistindo uma partida'}</p>
 <button class="o" data-call="pool" ${free?'':'disabled'}>Chamar para Sinuca</button><button class="o" data-call="poker" ${free?'':'disabled'} style="background:linear-gradient(135deg,#4ce38a,#1fb45a);color:#03210f">Chamar para Poker</button><button data-prof="${esc(u.id)}">Ver perfil</button><button id="whox">Fechar</button>`;
 show('who',true);$('whox').onclick=()=>show('who',false);
 $('whobox').querySelectorAll('[data-call]').forEach(x=>x.onclick=async()=>{
  unlock();x.disabled=true;x.textContent='Chamando...';
  if(x.dataset.call==='poker'){const c=await post('/pk/create',{});if(c.err){toast(c.err);return}}
  const d=await post('/invite',{to:u.id});show('who',false);toast(d.err||'Convite enviado para '+u.name+'! Esperando a resposta...');
 });
});
/* notificações */
let feedBase=null,readT=+(ls.get('notifRead')||0);
const IMPORTANT=/subiu para o nível|ganhou a medalha|campeão|venceu a mesa|subiu para \dº|venceu o Robô (Difícil|Mestre)/;
function nIcon(t){return /nível/.test(t)?['lv','↑']:/medalha/.test(t)?['','★']:/campeão|º no ranking/.test(t)?['rk','♛']:/venceu/.test(t)?['win','✓']:['','•']}
function pushNote(txt,kind){
 const ic=kind||nIcon(txt),el=document.createElement('div');el.className='nt';el.innerHTML=`<span class="ni ${ic[0]}">${ic[1]}</span><span>${esc(txt)}</span>`;
 const st=$('nstack');st.prepend(el);while(st.children.length>3)st.lastElementChild.remove();
 setTimeout(()=>{el.classList.add('out');setTimeout(()=>el.remove(),300)},5200);
}
function notifyFeed(feed){
 if(!feed)return;lastFeed=feed;
 const newest=feed.length?feed[0].t:0;
 if(feedBase===null){feedBase=newest;if(!readT){readT=newest;ls.set('notifRead',String(readT))}}
 else{const fresh=feed.filter(f=>f.t>feedBase&&IMPORTANT.test(f.txt)&&!(myProf&&f.txt.startsWith(myProf.name+' ')));fresh.slice(0,3).reverse().forEach(f=>pushNote(f.txt));feedBase=Math.max(feedBase,newest)}
 const un=feed.filter(f=>f.t>readT).length;$('bdg').hidden=!un;$('bdg').textContent=un>9?'9+':un;
}
let lastFeed=[];
$('bell').onclick=()=>{
 setH('nlist',lastFeed.length?lastFeed.map(f=>{const ic=nIcon(f.txt);return`<li class="${f.t>readT?'new':''}"><span class="ni ${ic[0]}" style="width:30px;height:30px;font-size:13px">${ic[1]}</span><span>${esc(f.txt)}</span><time>${ago(f.t)}</time></li>`}).join(''):'<li class="empty">Nada por enquanto. Jogue uma partida!</li>');
 show('notif',true);if(lastFeed.length){readT=lastFeed[0].t;ls.set('notifRead',String(readT));$('bdg').hidden=true}
};
$('notifx').onclick=()=>show('notif',false);
/* subir no ranking */
let rankPrev=null;
function rankWatch(rp,rk){
 if(!myId)return;
 if(rankPrev&&rankPrev.id===myId){
  for(const[g,n,o]of[['sinuca',rp,rankPrev.rp],['poker',rk,rankPrev.rk]]){
   if(n===1&&o!==1)celebrate('rank','Você é o 1º do mês!','Liderando o ranking de '+g+'. Agora é defender a coroa.');
   else if(n&&o&&n<o)pushNote('Você subiu para '+n+'º no ranking de '+g+'!',['rk','♛'])
  }
 }
 rankPrev={id:myId,rp,rk};
}
/* comemorações das suas conquistas */
let celebBase=null;
function celebCheck(p){
 const key='celeb:'+p.id;let base=null;try{base=JSON.parse(ls.get(key)||'null')}catch(e){}
 if(!base){ls.set(key,JSON.stringify({lvl:p.lvl,m:p.medals||[]}));return}
 const newM=(p.medals||[]).filter(m=>!base.m.includes(m));
 if(p.lvl>base.lvl)celebrate('lvl','Nível '+p.lvl+'!','Você subiu de nível. Novos itens podem ter liberado na lojinha.');
 else if(newM.length)celebrate('medal','Nova medalha!',newM.map(m=>MEDAL[m]?MEDAL[m][0]+' — '+MEDAL[m][1]:m).join(' · ')+' (+100 moedas cada)');
 if(p.lvl>base.lvl||newM.length)ls.set(key,JSON.stringify({lvl:p.lvl,m:p.medals||[]}));
}
let celebQ=[];
function celebrate(kind,title,sub){
 if(myRoom)return;
 if($('celeb').classList.contains('show')){celebQ.push([kind,title,sub]);return}
 $('celebbox').innerHTML=`<div class="cbig ${kind==='lvl'?'lvl':''}">${kind==='lvl'?myProf.lvl:kind==='rank'?'♛':'★'}</div><h2>${esc(title)}</h2><p>${esc(sub)}</p><button class="o" id="celebx">Boa!</button>`;
 show('celeb',true);$('celebx').onclick=()=>{show('celeb',false);const n=celebQ.shift();if(n)setTimeout(()=>celebrate(...n),250)};
 const cols=['#ffb648','#ff7a12','#3aa8ff','#2fd36b','#ff4d5e','#7c5cff','#fff'];
 for(let i=0;i<70;i++){const c=document.createElement('i');c.className='cf';c.style.left=Math.random()*100+'vw';c.style.background=cols[i%cols.length];c.style.animationDuration=(1.8+Math.random()*1.6)+'s';c.style.animationDelay=(Math.random()*.6)+'s';document.body.appendChild(c);setTimeout(()=>c.remove(),4200)}
 [523,659,784,1047].forEach((f,i)=>setTimeout(()=>snd(.16,f,.18,'sine'),i*110));
}
/* menu iniciar jogo */
let botLvl=2;
const step=id=>{for(const s of['pst0','pstPk','pst1','pstOn','pstBot'])$(s).hidden=s!==id};
function openPlay(){if(!myId){toast('Entre com seu nome e PIN primeiro');return}unlock();step('pst0');playUI();show('play',true)}
$('gPool').onclick=()=>step('pst1');$('gPoker').onclick=()=>step('pstPk');$('backPk').onclick=()=>step('pst0');$('playx0').onclick=()=>show('play',false);
$('pkcreate').onclick=async()=>{$('pkcreate').disabled=true;const d=await post('/pk/create',{});$('pkcreate').disabled=false;if(d.err)toast(d.err)};
$('playx').onclick=()=>step('pst0');
$('modeOn').onclick=()=>{step('pstOn');playUI()};
$('modeBot').onclick=()=>{step('pstBot');botInfo()};
$('backOn').onclick=$('backBot').onclick=()=>step('pst1');
function botInfo(){document.querySelectorAll('[data-lvl]').forEach(b=>b.classList.toggle('sel',+b.dataset.lvl===botLvl));$('botinfo').innerHTML='Vitória contra o <b>Robô '+['','Fácil','Médio','Difícil','Mestre'][botLvl]+'</b>: até <b>+'+(10+12*botLvl+15)+' XP</b> e <b class="coins">+'+(5+10*botLvl+5)+' moedas</b>'}
document.querySelectorAll('[data-lvl]').forEach(b=>b.onclick=()=>{botLvl=+b.dataset.lvl;botInfo()});
$('botgo').onclick=async()=>{$('botgo').disabled=true;const d=await post('/bot',{lvl:botLvl});$('botgo').disabled=false;if(d.err)toast(d.err)};
function playUI(){
 if(!lastLobby)return;
 const av=lastLobby.users.filter(u=>u.id!==myId&&u.st==='livre');
 $('onAvail').textContent=av.length?av.length+(av.length>1?' pessoas disponíveis':' pessoa disponível'):'Ninguém disponível agora';
 setH('invlist',av.length?av.map(u=>`<li><span class="ini on" style="background:${avBg(u.name)}">${esc(u.name.charAt(0).toUpperCase())}<span class="lv">${u.lvl}</span></span><span class="tx"><b>${esc(u.name)}</b><small class="ok">Disponível</small></span><button class="g" data-inv="${esc(u.id)}">Chamar</button></li>`).join(''):'<li class="empty">Ninguém disponível agora. Mande o link do jogo para a turma ou jogue contra o robô enquanto espera.</li>');
}
$('invlist').addEventListener('click',async e=>{const b=e.target.closest('[data-inv]');if(!b)return;b.disabled=true;b.textContent='Chamando...';const d=await post('/invite',{to:b.dataset.inv});toast(d.err||'Convite enviado! Esperando a resposta...');if(d.err){b.disabled=false;b.textContent='Chamar'}});
function rewards(){
 if(!lastRes||shownRes===lastRes.id)return;shownRes=lastRes.id;
 const c=me>=0?lastRes.c[me]:null;
 if(!c){$('ovr').innerHTML='';return}
 $('ovr').innerHTML=`<div class="rw">${c.treino?'<div><b style="font-size:16px;padding:6px 0">Treino</b><small>sem ranking</small></div>':`<div><b class="${c.pts>=0?'up':'down'}">${c.pts>=0?'+':''}${c.pts}</b><small>pontos (${c.total})</small></div>`}<div><b>+${c.xp}</b><small>XP</small></div><div><b class="coins">+${c.coins}</b><small>moedas</small></div></div>${c.up?`<p class="lvlup">Subiu para o nível ${c.lvl}!</p>`:''}${c.medals.length?`<p>Novas medalhas:</p><div class="newm">${c.medals.map(k=>`<span class="chip gold">${MEDAL[k]?MEDAL[k][0]:k}</span>`).join('')}</div>`:''}`;
 if(c.pts>0||(c.treino&&lastRes.w===me))setTimeout(()=>{snd(.15,660,.12,'sine');setTimeout(()=>snd(.15,880,.12,'sine'),120);setTimeout(()=>snd(.15,1320,.25,'sine'),240)},200);
}
$('rlist').addEventListener('click',async e=>{const b=e.target.closest('[data-watch]');if(!b)return;unlock();const d=await post('/watch',{room:b.dataset.watch});if(d.err)toast(d.err)});
$('iyes').onclick=async()=>{unlock();show('inv',false);const d=await post('/answer',{ok:true});if(d.err)toast(d.err)};
$('ino').onclick=async()=>{show('inv',false);invShown=false;await post('/answer',{ok:false})};

/* estado */
function newGameObj(){
 const st=G?1-G.starter:0;
 const a=[[0,L*.25,W/2,1]],rows=[[1],[10,3],[14,8,6],[4,15,13,9],[11,2,12,5,7]],fx=L*.73,dx=2*R*.87+.25;
 rows.forEach((r,i)=>r.forEach((n,j)=>a.push([n,fx+i*dx,W/2+(j-i/2)*(2*R+.3),1])));
 return{balls:a,turn:st,starter:st,groups:[null,null],isBreak:true,hand:true,kitchen:true,phase:'aim',msg:name(st)+' abre a mesa.',wins:G?G.wins.slice():[0,0],over:null,shot:null,potted:[]};
}
function onGame(g){
 if(!g){G=null;balls=[];if(me===0)post('/new',{game:newGameObj()});return}
 if(g.phase==='moving'){if(!g.shot||g.shot.id!==playing)startSim(g);else G=g;return}
 if(sim){pending=g;return}
 clearTimeout(waitT);apply(g);
}
function apply(g){
 const same=G&&G.phase===g.phase&&G.turn===g.turn&&JSON.stringify(G.balls)===JSON.stringify(g.balls);
 const newTurn=!G||G.turn!==g.turn||G.phase!==g.phase;
 if(G&&G.phase==='over'&&g.phase==='aim')resetOri();
 G=g;if(!same||!balls.length){balls=toB(g.balls);power=0;pwr()}
 if(newTurn){spin=[0,0];spinUI();if(g.phase==='aim'&&g.turn===me&&me>=0)snd(.12,880,.12,'sine')}
 show('ov',g.phase==='over');if(g.phase!=='over')$('ovr').innerHTML='';
 if(g.phase==='over'&&g.over){$('ovt').textContent=name(g.over.w)+' venceu!';$('ovp').textContent=g.over.why;$('again').hidden=me<0}
 hint();hud();
}
function hint(){
 $('msg').classList.toggle('me',myTurn());
 if(!G)return say(me>=0?'Preparando a mesa...':'Aguardando os jogadores.');
 if(G.phase!=='aim')return say('');
 if(myTurn())say((G.msg?G.msg+' ':'')+'Sua vez!'+(G.hand?' Arraste a branca se quiser.':''));
 else say((G.msg?G.msg+' ':'')+'Vez de '+name(G.turn)+'.');
}
function startSim(g){
 clearTimeout(waitT);G=g;playing=g.shot.id;pending=null;
 balls=toB(g.shot.start);aim=g.shot.aim;power=0;pwr();
 const sp=g.shot.spin||[0,0];spin=sp.slice();spinUI();
 const c=cue(),v=g.shot.power*2100;c.vx=Math.cos(aim)*v;c.vy=Math.sin(aim)*v;
 const gr=g.groups[g.turn];rec={first:null,pot:[],onEight:!!gr&&left(gr)===0,spin:sp,dx:Math.cos(aim),dy:Math.sin(aim),hitDone:false,sideDone:false};
 sim=true;acc=0;alpha=0;simT=0;hint();hud();snd(Math.min(.3,v/5000),520,.06);
}
function endSim(){
 sim=false;alpha=1;for(const b of balls){b.px=b.x;b.py=b.y}
 if(pending){const p=pending;pending=null;apply(p);return}
 if(me<0||!G||G.phase!=='moving')return;
 const id=playing,go=()=>{if(G&&G.phase==='moving'&&G.shot&&G.shot.id===id)post('/result',{id,game:evaluate()})};
 const bs_=botSeat();
 if(me===G.shot.by||(bs_>=0&&G.shot.by===bs_&&me===1-bs_))go();else waitT=setTimeout(go,3000);
}
function evaluate(){
 const t=G.turn,op=1-t,c=cue(),obj=rec.pot.filter(n=>n!==0);
 const g=Object.assign({},G,{groups:G.groups.slice(),wins:G.wins.slice(),shot:null,over:null,potted:(G.potted||[]).slice()});
 let foul='';
 if(rec.pot.includes(0))foul='a branca caiu';
 else if(rec.first===null)foul='nenhuma bola foi tocada';
 else{const gr=g.groups[t];
  if(!gr){if(rec.first===8&&!g.isBreak)foul='tocou primeiro na bola 8'}
  else if(rec.onEight){if(rec.first!==8)foul='tinha que tocar primeiro na 8'}
  else if(kind(rec.first)!==gr)foul='tocou primeiro na bola do adversário'}
 for(const n of obj)if(!(n===8&&g.isBreak))g.potted.push(n);
 if(obj.includes(8)){
  if(g.isBreak){const b=balls.find(b=>b.n===8);b.in=true;spot(b,L*.73,W/2);g.potted=g.potted.filter(n=>n!==8)}
  else{const w=rec.onEight&&!foul?t:op;
   g.wins[w]++;g.phase='over';g.over={w,why:w===t?name(t)+' encaçapou a 8!':name(t)+(rec.onEight?' cometeu falta na bola 8.':' encaçapou a 8 antes da hora.')};
   g.msg='';g.balls=fromB();return g}
 }
 let note='';
 if(!g.groups[t]&&!foul&&!g.isBreak){const f=obj.find(n=>n!==8);if(f){g.groups[t]=kind(f);g.groups[op]=kind(f)==='s'?'l':'s';note=name(t)+' fica com as '+GN[g.groups[t]]+'. '}}
 const good=!foul&&obj.some(n=>n!==8&&(!g.groups[t]||kind(n)===g.groups[t]));
 g.isBreak=false;g.kitchen=false;g.hand=false;g.phase='aim';
 if(foul){g.turn=op;g.hand=true;if(!c.in){c.in=true;c.vx=c.vy=0;spot(c,L*.25,W/2)}g.msg='Falta: '+foul+'. Bola na mão para '+name(op)+'.'}
 else if(good){g.turn=t;g.msg=note+name(t)+' joga de novo.'}
 else{g.turn=op;g.msg=note}
 g.balls=fromB();return g;
}
function spot(b,x,y){let k=0;while(balls.some(o=>o.in&&o!==b&&Math.sqrt((o.x-x)**2+(o.y-y)**2)<2*R+.5)&&k<300){x+=2*R+1;if(x>L-R){x=R+1;y=y+2*R>W-R?R+1:y+2*R}k++}b.x=x;b.y=y;b.px=x;b.py=y}

/* física: passo fixo, igual em todos os aparelhos */
function pot(b){
 let best=PK[0],bd=1e9;for(const p of PK){const d=(b.x-p[0])**2+(b.y-p[1])**2;if(d<bd){bd=d;best=p}}
 anims.push({n:b.n,x:b.x,y:b.y,px:best[0],py:best[1],t:0});
 b.in=false;b.vx=b.vy=0;rec.pot.push(b.n);snd(.3,110,.22,'sine');tube();
}
/*PHYS-START*/
function phys(bs,rc,onPot,sound){
 const h=1/600;
 const cush=(b,ax)=>{
  if(b.n!==0||!rc||rc.sideDone||!rc.spin[0])return;
  rc.sideDone=true;const sp=Math.sqrt(b.vx*b.vx+b.vy*b.vy),k=rc.spin[0]*.45*sp;
  if(ax==='x')b.vy+=(b.vx>0?1:-1)*k;else b.vx+=(b.vy>0?-1:1)*k;
 };
 for(let s=0;s<10;s++){
  for(const b of bs){
   if(!b.in||(!b.vx&&!b.vy))continue;const sp=Math.sqrt(b.vx*b.vx+b.vy*b.vy);
   b.x+=b.vx*h;b.y+=b.vy*h;
   const ns=Math.max(0,sp-(140+.5*sp)*h);
   if(ns<4){b.vx=0;b.vy=0}else{b.vx*=ns/sp;b.vy*=ns/sp}
   if(b.x<-1||b.x>L+1||b.y<-1||b.y>W+1){onPot(b);continue}
   let hit=0;
   if(b.x<R&&!inMouthY(b.y)){b.x=R;b.vx=Math.abs(b.vx)*.8;hit=b.vx;cush(b,'x')}else if(b.x>L-R&&!inMouthY(b.y)){b.x=L-R;b.vx=-Math.abs(b.vx)*.8;hit=-b.vx;cush(b,'x')}
   if(b.y<R&&!inMouthX(b.x)){b.y=R;b.vy=Math.abs(b.vy)*.8;hit=b.vy;cush(b,'y')}else if(b.y>W-R&&!inMouthX(b.x)){b.y=W-R;b.vy=-Math.abs(b.vy)*.8;hit=-b.vy;cush(b,'y')}
   for(const[jx,jy]of JAWS){const dx=b.x-jx,dy=b.y-jy,d2=dx*dx+dy*dy;if(d2<R*R&&d2>0){const d=Math.sqrt(d2),nx=dx/d,ny=dy/d;b.x=jx+nx*R;b.y=jy+ny*R;const vn=b.vx*nx+b.vy*ny;if(vn<0){b.vx-=1.7*vn*nx;b.vy-=1.7*vn*ny;hit=-vn}}}
   if(sound&&hit>60)snd(hit/6000,180,.08,'sine');
  }
  for(let i=0;i<bs.length;i++){const a=bs[i];if(!a.in)continue;
   for(let j=i+1;j<bs.length;j++){const b=bs[j];if(!b.in)continue;
    const dx=b.x-a.x,dy=b.y-a.y,d2=dx*dx+dy*dy;if(d2>=4*R*R||d2===0)continue;
    const d=Math.sqrt(d2),nx=dx/d,ny=dy/d,ov=(2*R-d)/2;
    a.x-=nx*ov;a.y-=ny*ov;b.x+=nx*ov;b.y+=ny*ov;
    const vr=(a.vx-b.vx)*nx+(a.vy-b.vy)*ny;if(vr<=0)continue;
    const k=vr*1.95/2;a.vx-=k*nx;a.vy-=k*ny;b.vx+=k*nx;b.vy+=k*ny;
    if(rc&&rc.first===null){if(a.n===0)rc.first=b.n;else if(b.n===0)rc.first=a.n}
    if(rc&&!rc.hitDone&&(a.n===0||b.n===0)){rc.hitDone=true;const c=a.n===0?a:b,f=-rc.spin[1]*k*.85;c.vx+=rc.dx*f;c.vy+=rc.dy*f}
    if(sound)snd(vr/3200,1900+Math.random()*700,.04);
   }}
 }
}
/*PHYS-END*/
function tick(){phys(balls,rec,pot,true)}

/*AI-START*/
// Robô: escolhe a tacada. Níveis 1 Fácil, 2 Médio, 3 Difícil, 4 Mestre
const AIM_PT=[[-3,-3],[L/2,-9],[L+3,-3],[-3,W+3],[L/2,W+9],[L+3,W+3]];
const BOT_CFG={1:{err:.028,pnoise:.22,pick:5,sims:0,place:0},2:{err:.011,pnoise:.1,pick:1,sims:0,place:1},3:{err:.0045,pnoise:.05,pick:1,sims:10,place:1},4:{err:.0016,pnoise:.025,pick:1,sims:18,place:2}};
function aiTargets(st){
 const gr=st.groups[st.turn],bs=st.balls;
 const left_=g=>bs.filter(b=>b.in&&b.n&&b.n!==8&&(b.n<8?'s':'l')===g).length;
 if(!gr)return bs.filter(b=>b.in&&b.n&&b.n!==8);
 if(left_(gr)===0)return bs.filter(b=>b.in&&b.n===8);
 return bs.filter(b=>b.in&&b.n&&b.n!==8&&(b.n<8?'s':'l')===gr);
}
function segClear(bs,x1,y1,x2,y2,skip,rad){
 const dx=x2-x1,dy=y2-y1,l2=dx*dx+dy*dy||1;
 for(const b of bs){if(!b.in||skip.includes(b.n))continue;let t=((b.x-x1)*dx+(b.y-y1)*dy)/l2;t=Math.max(0,Math.min(1,t));const px=x1+dx*t-b.x,py=y1+dy*t-b.y;if(px*px+py*py<rad*rad)return false}
 return true;
}
function speedFor(dist,vend){let v=vend;for(let s=0;s<dist;s+=2)v+=2*(140+.5*v)/Math.max(v,30);return v}
function aiShots(st,cue){
 const out=[],bs=st.balls;
 for(const t of aiTargets(st)){
  for(let k=0;k<6;k++){
   const[px,py]=AIM_PT[k],dx=px-t.x,dy=py-t.y,d=Math.sqrt(dx*dx+dy*dy),ux=dx/d,uy=dy/d;
   if((k===1||k===4)&&Math.abs(uy)<.5)continue;
   const gx=t.x-ux*2*R,gy=t.y-uy*2*R;
   if(gx<R-2||gx>L-R+2||gy<R-2||gy>W-R+2)continue;
   const cx=gx-cue.x,cy=gy-cue.y,dc=Math.sqrt(cx*cx+cy*cy);if(dc<3)continue;
   const cos=(cx*ux+cy*uy)/dc;if(cos<.22)continue;
   if(!segClear(bs,cue.x,cue.y,gx,gy,[0,t.n],2*R-.5))continue;
   if(!segClear(bs,t.x,t.y,px,py,[t.n,0],2*R-1))continue;
   const vObj=speedFor(d,170),vC=speedFor(dc,vObj/(cos*.975)),power=Math.min(1,Math.max(.18,vC/2100*1.05));
   out.push({t,k,aim:Math.atan2(cy,cx),power,score:cos*cos/(1+(dc+d*1.6)/700),cut:cos});
  }
 }
 return out.sort((a,b)=>b.score-a.score);
}
function aiSim(st,cueX,cueY,aim,power){
 const bs=st.balls.map(b=>({n:b.n,x:b.n===0?cueX:b.x,y:b.n===0?cueY:b.y,vx:0,vy:0,in:b.in}));
 const c=bs[0],v=power*2100;c.vx=Math.cos(aim)*v;c.vy=Math.sin(aim)*v;
 const rc={first:null,pot:[],spin:[0,0],dx:Math.cos(aim),dy:Math.sin(aim),hitDone:false,sideDone:false};
 for(let i=0;i<900;i++){phys(bs,rc,b=>{b.in=false;b.vx=b.vy=0;rc.pot.push(b.n)},false);if(bs.every(b=>!b.in||(!b.vx&&!b.vy)))break}
 return{bs,rc};
}
function aiGood(st,rc,target){
 const gr=st.groups[st.turn],legalFirst=rc.first!==null&&(gr?(aiTargets(st).some(b=>b.n===rc.first)):rc.first!==8);
 if(!legalFirst||rc.pot.includes(0))return -2;
 if(rc.pot.includes(8)&&target.n!==8)return -3;
 return rc.pot.includes(target.n)?1:0;
}
function aiPlaceSpots(st){
 const bs=st.balls,out=[],maxX=st.kitchen?L*.25:L-R;
 for(const t of aiTargets(st))for(let k=0;k<6;k++){
  const[px,py]=AIM_PT[k],dx=px-t.x,dy=py-t.y,d=Math.sqrt(dx*dx+dy*dy),ux=dx/d,uy=dy/d;
  if((k===1||k===4)&&Math.abs(uy)<.5)continue;
  for(const back of[90,150,230]){const x=t.x-ux*(2*R+back),y=t.y-uy*(2*R+back);
   if(x<R||x>maxX||y<R||y>W-R)continue;
   if(bs.some(b=>b.in&&b.n&&Math.sqrt((b.x-x)**2+(b.y-y)**2)<2*R+2))continue;
   out.push([x,y])}
 }
 return out;
}
function botPlan(st,lvl,rnd){
 rnd=rnd||Math.random;const cfg=BOT_CFG[lvl]||BOT_CFG[2],cue0=st.balls[0];
 const gauss=()=>{let u=0;for(let i=0;i<6;i++)u+=rnd();return(u-3)/1.2};
 let cx=cue0.x,cy=cue0.y;
 if(st.isBreak){
  if(st.hand){cx=L*.25;cy=W/2+(rnd()-.5)*120}
  const a=Math.atan2(W/2-cy,L*.73-cx)+gauss()*cfg.err*.6;
  return{aim:a,power:lvl===1?.75:.95,cx,cy,spin:[0,0]};
 }
 // bola na mão: escolher onde pôr a branca
 if(st.hand){
  const spots=cfg.place?aiPlaceSpots(st):[];
  const free=(x,y)=>!st.balls.some(b=>b.in&&b.n&&Math.sqrt((b.x-x)**2+(b.y-y)**2)<2*R+2);
  if(spots.length&&cfg.place){
   let best=null,bs=-1e9;
   for(const[x,y]of spots.slice(0,40)){const sh=aiShots(st,{x,y,n:0});if(sh.length&&sh[0].score>bs){bs=sh[0].score;best=[x,y]}}
   if(best){cx=best[0];cy=best[1]}
  }else{
   for(let i=0;i<60;i++){const x=R+rnd()*((st.kitchen?L*.25:L-R)-R),y=R+rnd()*(W-2*R);if(free(x,y)){cx=x;cy=y;break}}
  }
 }
 const cue={x:cx,y:cy,n:0};
 let shots=aiShots(st,cue),pick=null;
 if(cfg.sims&&shots.length){
  let best=-1e9;
  for(const s of shots.slice(0,cfg.sims)){
   for(const pm of(lvl>=4?[.85,1,1.25]:[1,1.2])){
    const pw=Math.min(1,s.power*pm),{bs,rc}=aiSim(st,cx,cy,s.aim,pw),ok=aiGood(st,rc,s.t);
    let sc=ok*10+s.score;
    if(ok===1&&lvl>=4){const st2={...st,balls:bs};sc+=Math.min(3,aiShots(st2,bs[0]).length)*.6}
    if(sc>best){best=sc;pick={...s,power:pw}}
   }
  }
 }else if(shots.length){
  pick=shots[Math.min(shots.length-1,Math.floor(rnd()*cfg.pick))];
 }
 if(!pick){
  // sem tacada boa: bate direto na bola legal mais fácil para não cometer falta
  const ts=aiTargets(st).filter(t=>segClear(st.balls,cx,cy,t.x,t.y,[t.n,0],2*R-.5));
  const t=(ts.length?ts:aiTargets(st)).sort((a,b)=>((a.x-cx)**2+(a.y-cy)**2)-((b.x-cx)**2+(b.y-cy)**2))[0];
  if(!t)return{aim:0,power:.4,cx,cy,spin:[0,0]};
  const d=Math.sqrt((t.x-cx)**2+(t.y-cy)**2);
  pick={aim:Math.atan2(t.y-cy,t.x-cx),power:Math.min(.8,.25+d/1400)};
 }
 return{aim:pick.aim+gauss()*cfg.err,power:Math.max(.12,Math.min(1,pick.power*(1+gauss()*cfg.pnoise))),cx,cy,spin:[0,0]};
}
/*AI-END*/

/* robô na mesa: quem joga com ele calcula as tacadas dele */
function botSeat(){for(const i of[0,1])if(seats[i]&&seats[i].bot)return i;return -1}
const ease=t=>t<.5?2*t*t:1-Math.pow(-2*t+2,2)/2;
function botDrive(){
 const bsI=botSeat();
 if(bsI<0||me!==1-bsI||!G||G.phase!=='aim'||sim||G.turn!==bsI||botBusy||!balls.length)return;
 botBusy=true;const lvl=seats[bsI].bot;
 win().setTimeout(()=>{
  if(!G||G.phase!=='aim'||G.turn!==bsI||sim){botBusy=false;return}
  const st={balls:balls.map(b=>({n:b.n,x:b.x,y:b.y,vx:0,vy:0,in:b.in})),groups:G.groups,turn:G.turn,isBreak:G.isBreak,hand:G.hand,kitchen:G.kitchen};
  const plan=botPlan(st,lvl);
  const a0=aim,c=cue(),x0=c.x,y0=c.y,t0=performance.now(),D1=850+Math.random()*500,D2=550;
  let da=plan.aim-a0;da=Math.atan2(Math.sin(da),Math.cos(da));let lastP=0;
  const step=()=>{
   if(!G||G.phase!=='aim'||G.turn!==bsI||sim){botBusy=false;return}
   const t=performance.now()-t0;
   if(t<D1){const e=ease(t/D1);aim=a0+da*e;if(G.hand){c.x=x0+(plan.cx-x0)*e;c.y=y0+(plan.cy-y0)*e;c.px=c.x;c.py=c.y}power=0}
   else if(t<D1+D2){aim=plan.aim;c.x=plan.cx;c.y=plan.cy;c.px=c.x;c.py=c.y;power=plan.power*ease((t-D1)/D2)}
   else{botShoot(plan,bsI);return}
   pwr();
   if(t-lastP>110){lastP=t;post('/aim',{aim:{a:aim,p:power,x:c.x,y:c.y,s:[0,0]}})}
   win().requestAnimationFrame(step);
  };
  step();
 },650);
}
async function botShoot(plan,bsI){
 const c=cue();c.x=plan.cx;c.y=plan.cy;c.px=c.x;c.py=c.y;
 const shot={id:Math.random().toString(36).slice(2)+Date.now().toString(36),start:fromB(),aim:plan.aim,power:plan.power,spin:[0,0],by:bsI};
 const before=G;power=0;pwr();
 startSim(Object.assign({},G,{phase:'moving',shot}));
 const d=await post('/shot',{shot});botBusy=false;
 if(d.err&&playing===shot.id){sim=false;playing=null;alpha=1;apply(before)}
}

/* placar */
const mini=n=>`<i class="mb ${n>8?'st':''}" style="--c:${col(n)}"></i>`;
function hud(){
 for(const i of[0,1]){
  $('p'+i).classList.toggle('on',!!G&&G.turn===i&&G.phase!=='over');
  const nm=seats[i]?seats[i].name:'';
  $('n'+i).innerHTML=esc(nm?nm+(seats[i].on?'':' (offline)'):'(saiu)')+(me===i?'<em>você</em>':'');
  const b=$('a'+i).firstElementChild;b.innerHTML=nm?esc(nm.trim().charAt(0).toUpperCase())+(seats[i].lvl?'<span class="avl">'+seats[i].lvl+'</span>':''):'?';b.style.background=nm?(seats[i].bot?'linear-gradient(135deg,#9fb3c8,#4b5d73)':avBg(nm)):'#333';b.style.position='relative';
  const gr=G&&G.groups[i];
  $('s'+i).innerHTML=gr?(gr==='s'?[1,2,3,4,5,6,7]:[9,10,11,12,13,14,15]).map(n=>{const x=balls.find(b=>b.n===n);return x&&x.in?mini(n):'<i></i>'}).join(''):'<i></i>'.repeat(7);
 }
 $('pw').classList.toggle('lock',!myTurn());
 tube();
}
function tube(){
 const list=((G&&G.potted)||[]).slice();
 if(sim&&rec)for(const n of rec.pot)if(n)list.push(n);
 const h=list.join(',');if($('tube').dataset.h===h)return;
 const old=($('tube').dataset.h||'').split(',').filter(Boolean).length;$('tube').dataset.h=h;
 $('tube').innerHTML=list.map((n,i)=>mini(n).replace('<i ',i<old?'<i style="animation:none" ':'<i ')).join('');
}
function timer(){
 let txt='VS',hot=false;
 for(const i of[0,1]){const a=$('a'+i);
  if(G&&G.phase==='aim'&&G.turn===i&&G.deadline&&!sim){const rem=G.deadline-(Date.now()/1000+off),p=Math.max(0,Math.min(100,rem/TURN*100));a.style.setProperty('--p',p.toFixed(1));a.style.setProperty('--c',rem<10?'#ff5a4e':'#ffb648');txt=Math.max(0,Math.ceil(rem))+'s';hot=rem<10}
  else a.style.setProperty('--p','0');
 }
 $('clock').textContent=txt;$('clock').classList.toggle('hot',hot);
 if(G&&G.phase==='aim'&&!sim&&G.deadline&&Date.now()/1000+off>G.deadline+.6&&Date.now()-lastTO>2500){lastTO=Date.now();post('/timeout',{})}
}

/* ===== desenho ===== */
let tableCv=null,shadowCv=null;
function layout(){
 const w_=win();rot=w_.innerHeight>w_.innerWidth*1.15;$('app').ownerDocument.body.classList.toggle('port',rot);
 const lw=rot?CH:CW,lh=rot?CW:CH,a=$('area'),s=Math.min(a.clientWidth/lw,a.clientHeight/lh);
 if(!(s>0))return;
 const cw=Math.floor(lw*s),ch=Math.floor(lh*s);cv.style.width=cw+'px';cv.style.height=ch+'px';
 const k=Math.min(2.4,s*DPR);
 if(Math.abs(k-K)>.01||!tableCv||cv.width!==Math.round(lw*k)||cv.height!==Math.round(lh*k)){K=k;cv.width=Math.round(lw*k);cv.height=Math.round(lh*k);buildTable();buildShadow();for(const o of Object.values(ori))o.dirty=true}
}
addEventListener('resize',layout);
function rr(c,x,y,w,h,r){c.beginPath();c.roundRect?c.roundRect(x,y,w,h,r):c.rect(x,y,w,h)}
function buildTable(){
 const t=document.createElement('canvas');t.width=Math.round(CW*K);t.height=Math.round(CH*K);const c=t.getContext('2d');c.scale(K,K);
 // moldura
 let g=c.createLinearGradient(0,0,0,CH);g.addColorStop(0,'#3a3f49');g.addColorStop(.08,'#262a32');g.addColorStop(.92,'#1a1d23');g.addColorStop(1,'#111317');
 c.fillStyle=g;rr(c,0,0,CW,CH,34);c.fill();
 c.strokeStyle='rgba(255,255,255,.14)';c.lineWidth=1.5;rr(c,2,2,CW-4,CH-4,32);c.stroke();
 c.strokeStyle='rgba(255,182,72,.35)';c.lineWidth=1.2;rr(c,10,10,CW-20,CH-20,26);c.stroke();
 // tecido
 const fx=RL-14,fy=RL-14,fw=L+28,fh=W+28;
 const TC=TABLES[myTable]||TABLES.mesa_azul;g=c.createRadialGradient(RL+L/2,RL+W/2,20,RL+L/2,RL+W/2,L*.62);g.addColorStop(0,TC[0]);g.addColorStop(.55,TC[1]);g.addColorStop(1,TC[2]);
 c.fillStyle=g;c.fillRect(fx,fy,fw,fh);
 // textura do feltro
 const id=c.getImageData(Math.round(fx*K),Math.round(fy*K),Math.round(fw*K),Math.round(fh*K)),d=id.data;
 for(let i=0;i<d.length;i+=4){const n=(Math.random()-.5)*10;d[i]+=n;d[i+1]+=n;d[i+2]+=n}
 c.putImageData(id,Math.round(fx*K),Math.round(fy*K));
 // tabelas (almofadas) com bisel
 const cush=(pts)=>{c.beginPath();c.moveTo(pts[0][0],pts[0][1]);for(const p of pts.slice(1))c.lineTo(p[0],p[1]);c.closePath();c.fillStyle=TC[3];c.fill();c.strokeStyle='rgba(255,255,255,.18)';c.lineWidth=1;c.stroke()};
 const a=RL,b=14,cg=CG,mg=MG;
 cush([[a+cg-b,a-b],[a+L/2-mg,a-b],[a+L/2-mg+6,a],[a+cg,a]]);
 cush([[a+L/2+mg,a-b],[a+L-cg+b,a-b],[a+L-cg,a],[a+L/2+mg-6,a]]);
 cush([[a+cg-b,a+W+b],[a+L/2-mg,a+W+b],[a+L/2-mg+6,a+W],[a+cg,a+W]]);
 cush([[a+L/2+mg,a+W+b],[a+L-cg+b,a+W+b],[a+L-cg,a+W],[a+L/2+mg-6,a+W]]);
 cush([[a-b,a+cg-b],[a-b,a+W-cg+b],[a,a+W-cg],[a,a+cg]]);
 cush([[a+L+b,a+cg-b],[a+L+b,a+W-cg+b],[a+L,a+W-cg],[a+L,a+cg]]);
 // sombra interna da borda
 g=c.createLinearGradient(0,RL,0,RL+16);g.addColorStop(0,'rgba(0,0,0,.28)');g.addColorStop(1,'rgba(0,0,0,0)');c.fillStyle=g;c.fillRect(RL,RL,L,16);
 g=c.createLinearGradient(RL,0,RL+16,0);g.addColorStop(0,'rgba(0,0,0,.22)');g.addColorStop(1,'rgba(0,0,0,0)');c.fillStyle=g;c.fillRect(RL,RL,16,W);
 // linhas e marcas
 c.strokeStyle='rgba(255,255,255,.14)';c.lineWidth=1.2;c.beginPath();c.moveTo(RL+L*.25,RL);c.lineTo(RL+L*.25,RL+W);c.stroke();
 c.fillStyle='rgba(255,255,255,.35)';c.beginPath();c.arc(RL+L*.73,RL+W/2,2.4,0,7);c.fill();c.beginPath();c.arc(RL+L*.25,RL+W/2,2.4,0,7);c.fill();
 c.fillStyle='rgba(255,255,255,.06)';c.font='800 64px Outfit,sans-serif';c.textAlign='center';c.textBaseline='middle';c.fillText('8 BALL',RL+L/2,RL+W/2);
 // diamantes
 const dia=(x,y,v)=>{c.save();c.translate(x,y);if(v)c.rotate(Math.PI/2);const dg=c.createLinearGradient(-5,0,5,0);dg.addColorStop(0,'#cfd6e2');dg.addColorStop(.5,'#ffffff');dg.addColorStop(1,'#9aa3b2');c.fillStyle=dg;c.beginPath();c.moveTo(-5,0);c.lineTo(0,-2.6);c.lineTo(5,0);c.lineTo(0,2.6);c.closePath();c.fill();c.restore()};
 for(let i=1;i<8;i++){if(i===4)continue;const x=RL+L*i/8;dia(x,RL/2-8,0);dia(x,CH-RL/2+8,0)}
 for(let i=1;i<4;i++){const y=RL+W*i/4;dia(RL/2-8,y,1);dia(CW-RL/2+8,y,1)}
 // luz de cima
 g=c.createRadialGradient(RL+L/2,RL+W/2,0,RL+L/2,RL+W/2,L*.7);g.addColorStop(0,'rgba(255,255,255,.07)');g.addColorStop(.5,'rgba(255,255,255,0)');g.addColorStop(1,'rgba(0,0,0,.22)');
 c.fillStyle=g;c.fillRect(fx,fy,fw,fh);
 // garganta das caçapas
 const throat=pts=>{c.beginPath();c.moveTo(RL+pts[0][0],RL+pts[0][1]);for(const q of pts.slice(1))c.lineTo(RL+q[0],RL+q[1]);c.closePath();c.fillStyle='#050608';c.fill()};
 throat([[CG,0],[CG-12,-13],[-13,CG-12],[0,CG]]);throat([[L-CG,0],[L-CG+12,-13],[L+13,CG-12],[L,CG]]);
 throat([[0,W-CG],[-13,W-CG+12],[CG-12,W+13],[CG,W]]);throat([[L,W-CG],[L+13,W-CG+12],[L-CG+12,W+13],[L-CG,W]]);
 throat([[L/2-MG,0],[L/2-MG+5,-13],[L/2+MG-5,-13],[L/2+MG,0]]);throat([[L/2-MG,W],[L/2-MG+5,W+13],[L/2+MG-5,W+13],[L/2+MG,W]]);
 // caçapas
 for(const[px,py,pr]of PK){const x=RL+px,y=RL+py;
  g=c.createLinearGradient(x-pr,y-pr,x+pr,y+pr);g.addColorStop(0,'#f2f4f8');g.addColorStop(.45,'#8e96a3');g.addColorStop(.55,'#c9ced7');g.addColorStop(1,'#5d6470');
  c.fillStyle=g;c.beginPath();c.arc(x,y,pr+6,0,7);c.fill();
  c.fillStyle='#14161a';c.beginPath();c.arc(x,y,pr+3,0,7);c.fill();
  g=c.createRadialGradient(x,y,pr*.2,x,y,pr+2);g.addColorStop(0,'#000');g.addColorStop(.75,'#020203');g.addColorStop(1,'#2a2e36');
  c.fillStyle=g;c.beginPath();c.arc(x,y,pr+1,0,7);c.fill();
 }
 tableCv=t;
}
function buildShadow(){
 const s=Math.ceil(R*2.6*K),t=document.createElement('canvas');t.width=t.height=s;const c=t.getContext('2d');
 const g=c.createRadialGradient(s/2,s/2,0,s/2,s/2,s/2);g.addColorStop(0,'rgba(0,0,0,.5)');g.addColorStop(.55,'rgba(0,0,0,.28)');g.addColorStop(1,'rgba(0,0,0,0)');
 c.fillStyle=g;c.fillRect(0,0,s,s);shadowCv=t;
}
/* bolas 3D que rolam */
const ori={};
const LX=-.38,LY=-.46,LZ=.8,HN=Math.hypot(LX,LY,LZ+1),HX=LX/HN,HY=LY/HN,HZ=(LZ+1)/HN;
function resetOri(){for(const k in ori)delete ori[k]}
function getOri(n){let o=ori[n];if(!o){const a=Math.random()*6.28;o=ori[n]={q:[0,0,1],p:[Math.cos(a),Math.sin(a),0],u:[0,-1,0],dirty:true,cv:null,lx:null,ly:null}}return o}
function rotV(v,ax,ay,th){ // gira v em torno do eixo (ax,ay,0) unitário
 const c=Math.cos(th),s=Math.sin(th),d=ax*v[0]+ay*v[1];
 const cx_=ay*v[2],cy_=-ax*v[2],cz_=ax*v[1]-ay*v[0];
 return[v[0]*c+cx_*s+ax*d*(1-c),v[1]*c+cy_*s+ay*d*(1-c),v[2]*c+cz_*s];
}
function roll(o,dx,dy){
 const dist=Math.sqrt(dx*dx+dy*dy);if(dist<.02||dist>3*R)return;
 const ax=-dy/dist,ay=dx/dist,th=dist/R;
 o.q=rotV(o.q,ax,ay,th);o.p=rotV(o.p,ax,ay,th);o.u=rotV(o.u,ax,ay,th);o.dirty=true;
}
function sprite(n){
 const o=getOri(n),Rp=Math.max(6,Math.min(30,Math.round(R*K))),S=Rp*2+2,c0=S/2;
 if(o.cv&&o.cv.width===S&&!o.dirty)return o.cv;
 if(!o.cv||o.cv.width!==S){o.cv=document.createElement('canvas');o.cv.width=o.cv.height=S}
 o.dirty=false;
 const x=o.cv.getContext('2d'),img=x.createImageData(S,S),d=img.data,base=RGB[n<=8?n:n-8],[q0,q1,q2]=o.q,[p0,p1,p2]=o.p;
 for(let j=0;j<S;j++){const ny=(j+.5-c0)/Rp;
  for(let i=0;i<S;i++){const nx=(i+.5-c0)/Rp,r2=nx*nx+ny*ny;if(r2>=1.03)continue;
   const nz=Math.sqrt(Math.max(0,1-r2)),dq=nx*q0+ny*q1+nz*q2;
   let r,g,b,m;
   if(n===0){m=Math.max(0,Math.min(1,(dq-.962)/.02));r=246+(214-246)*m;g=244+(32-244)*m;b=238+(40-238)*m}
   else{
    r=base[0];g=base[1];b=base[2];
    if(n>8){m=Math.max(0,Math.min(1,(Math.abs(nx*p0+ny*p1+nz*p2)-.49)/.04));r+=(246-r)*m;g+=(244-g)*m;b+=(238-b)*m}
    m=Math.max(0,Math.min(1,(dq-.85)/.03));r+=(250-r)*m;g+=(250-g)*m;b+=(250-b)*m;
   }
   const lam=Math.max(0,nx*LX+ny*LY+nz*LZ);let sp=Math.max(0,nx*HX+ny*HY+nz*HZ);sp*=sp;sp*=sp;sp*=sp;sp*=sp;sp*=sp;
   const f=.3+.82*lam,add=sp*235+(1-nz)*18;
   const k=(j*S+i)*4;d[k]=Math.min(255,r*f+add);d[k+1]=Math.min(255,g*f+add);d[k+2]=Math.min(255,b*f+add);
   d[k+3]=Math.max(0,Math.min(255,(1-Math.sqrt(r2))*Rp*255+128));
  }}
 x.putImageData(img,0,0);
 if(n>0&&q2>.2){
  x.save();x.globalAlpha=Math.min(1,(q2-.2)*4);x.translate(c0+q0*Rp,c0+q1*Rp);
  const ph=Math.atan2(q1,q0);x.rotate(ph);x.scale(Math.max(.15,q2),1);x.rotate(-ph);
  x.rotate(Math.atan2(o.u[0],-o.u[1]));
  x.fillStyle='#14161c';x.font=`800 ${Math.round(Rp*.66)}px Arial,sans-serif`;x.textAlign='center';x.textBaseline='middle';x.fillText(n,0,Rp*.04);x.restore();
 }
 return o.cv;
}
function drawBall(n,x,y,sc){
 const sh=shadowCv,ss=R*2.6*sc;
 cx.drawImage(sh,RL+x-ss/2+(rot?-2.5:2.5),RL+y-ss/2+3.5,ss,ss);
 cx.drawImage(sprite(n),RL+x-(R+1/K)*sc,RL+y-(R+1/K)*sc,(2*R+2/K)*sc,(2*R+2/K)*sc);
}
function legal(n){const gr=G.groups[G.turn];if(!gr)return n!==8||G.isBreak;if(left(gr)===0)return n===8;return kind(n)===gr}
function ray(){
 const c=cue(),dx=Math.cos(aim),dy=Math.sin(aim);let best=1e9,hit=null;
 for(const b of balls){if(!b.in||!b.n)continue;const fx=b.x-c.x,fy=b.y-c.y,t=fx*dx+fy*dy;if(t<=0)continue;const d2=fx*fx+fy*fy-t*t;if(d2>4*R*R)continue;const tt=t-Math.sqrt(4*R*R-d2);if(tt<best){best=tt;hit=b}}
 const tx=dx>0?(L-R-c.x)/dx:dx<0?(R-c.x)/dx:1e9,ty=dy>0?(W-R-c.y)/dy:dy<0?(R-c.y)/dy:1e9,tw=Math.min(tx,ty);
 if(tw<best){best=tw;hit=null}
 return{hit,gx:c.x+dx*best,gy:c.y+dy*best,dx,dy};
}
function seg(x1,y1,x2,y2,w,color){cx.strokeStyle=color;cx.lineWidth=w;cx.beginPath();cx.moveTo(RL+x1,RL+y1);cx.lineTo(RL+x2,RL+y2);cx.stroke()}
function guide(){
 const c=cue(),r=ray(),ok=!r.hit||legal(r.hit.n);
 cx.lineCap='round';
 seg(c.x,c.y,r.gx,r.gy,5,'rgba(255,255,255,.12)');seg(c.x,c.y,r.gx,r.gy,1.8,'rgba(255,255,255,.95)');
 cx.fillStyle='rgba(255,255,255,.16)';cx.beginPath();cx.arc(RL+r.gx,RL+r.gy,R,0,7);cx.fill();
 cx.strokeStyle=ok?'#fff':'#ff4d4d';cx.lineWidth=1.8;cx.stroke();
 if(!r.hit)return;
 if(!ok){seg(r.gx-6,r.gy-6,r.gx+6,r.gy+6,2.4,'#ff4d4d');seg(r.gx+6,r.gy-6,r.gx-6,r.gy+6,2.4,'#ff4d4d');return}
 const nx=(r.hit.x-r.gx)/(2*R),ny=(r.hit.y-r.gy)/(2*R),d=r.dx*nx+r.dy*ny,len=40+110*d;
 const g=cx.createLinearGradient(RL+r.hit.x,RL+r.hit.y,RL+r.hit.x+nx*len,RL+r.hit.y+ny*len);g.addColorStop(0,'rgba(255,255,255,.95)');g.addColorStop(1,'rgba(255,255,255,0)');
 seg(r.hit.x,r.hit.y,r.hit.x+nx*len,r.hit.y+ny*len,2.4,g);
 let tx=r.dx-d*nx,ty=r.dy-d*ny;const f=-spin[1]*d*.85;tx+=r.dx*f;ty+=r.dy*f;
 cx.setLineDash([4,5]);seg(r.gx,r.gy,r.gx+tx*70,r.gy+ty*70,1.6,'rgba(255,255,255,.55)');cx.setLineDash([]);
}
function stick(){
 const c=cue(),back=R+7+power*140;
 cx.save();cx.translate(RL+c.x,RL+c.y);cx.rotate(aim+Math.PI);
 cx.fillStyle='rgba(0,0,0,.25)';cx.beginPath();cx.moveTo(back+8,4);cx.lineTo(back+490,9);cx.lineTo(back+490,15);cx.lineTo(back+8,8);cx.fill();
 const g=cx.createLinearGradient(back,0,back+490,0);
 const cid=(G&&seats[G.turn]&&seats[G.turn].cue)||'cue_classico';(CUES[cid]||CUES.cue_classico).forEach(([o,cc])=>g.addColorStop(o,cc));
 if(cid==='cue_neon'){cx.shadowColor='rgba(0,229,255,.7)';cx.shadowBlur=10}
 cx.fillStyle=g;cx.beginPath();cx.moveTo(back,-2.5);cx.lineTo(back+490,-6.5);cx.arcTo(back+496,-6.5,back+496,0,6.5);cx.arcTo(back+496,6.5,back+490,6.5,6.5);cx.lineTo(back,2.5);cx.closePath();cx.fill();
 const hl=cx.createLinearGradient(0,-6,0,6);hl.addColorStop(0,'rgba(255,255,255,.35)');hl.addColorStop(.45,'rgba(255,255,255,0)');hl.addColorStop(1,'rgba(0,0,0,.25)');
 cx.shadowBlur=0;cx.fillStyle=hl;cx.beginPath();cx.moveTo(back,-2.5);cx.lineTo(back+490,-6.5);cx.lineTo(back+490,6.5);cx.lineTo(back,2.5);cx.closePath();cx.fill();
 cx.restore();
}
function draw(t){
 cx.setTransform(K,0,0,K,0,0);
 if(rot){cx.translate(CH,0);cx.rotate(Math.PI/2)}
 if(tableCv)cx.drawImage(tableCv,0,0,CW,CH);
 if(!balls.length)return;
 const aiming=G&&G.phase==='aim'&&!sim;
 if(aiming){
  if(G.hand&&G.kitchen){cx.fillStyle='rgba(255,255,255,.05)';cx.fillRect(RL,RL,L*.25,W)}
  guide();
 }
 for(const a of anims){const p=Math.min(1,a.t/.28),e=p*p;drawBall(a.n,a.x+(a.px-a.x)*e,a.y+(a.py-a.y)*e,1-.55*p)}
 for(const b of balls){if(!b.in)continue;const x=b.px+(b.x-b.px)*alpha,y=b.py+(b.y-b.py)*alpha,o=getOri(b.n);
  if(o.lx!==null)roll(o,x-o.lx,y-o.ly);o.lx=x;o.ly=y;drawBall(b.n,x,y,1)}
 if(aiming){
  if(G.hand){const c=cue(),pu=1+Math.sin(t/220)*.12;cx.strokeStyle='rgba(255,255,255,.9)';cx.lineWidth=1.6;cx.setLineDash([3,4]);cx.beginPath();cx.arc(RL+c.x,RL+c.y,(R+8)*pu,0,7);cx.stroke();cx.setLineDash([])}
  stick();
 }
}

let last=performance.now(),lastTimer=0;
let loopTok=0;
function startLoop(){const tok=++loopTok;const f=()=>{if(tok!==loopTok)return;loop();win().requestAnimationFrame(f)};win().requestAnimationFrame(f)}
function loop(){
 const t=performance.now(),dt=Math.max(0,Math.min(.1,(t-last)/1000));last=t;
 if(sim){
  acc+=dt;simT+=dt;let k=0;
  while(acc>=STEP&&k<6){for(const b of balls){b.px=b.x;b.py=b.y}tick();acc-=STEP;k++}
  if(k===6)acc=0;alpha=acc/STEP;
  if(balls.every(b=>!b.in||(!b.vx&&!b.vy)))endSim();
  else if(pending&&simT>12){sim=false;alpha=1;const p=pending;pending=null;apply(p)}
 }else if(G&&G.phase==='aim'&&balls.length){
  if(myTurn()){
   const c=cue(),s=[aim.toFixed(4),power.toFixed(3),c.x.toFixed(1),c.y.toFixed(1),spin[0],spin[1]].join();
   if(s!==lastAim&&t-lastAimT>70){lastAim=s;lastAimT=t;post('/aim',{aim:{a:aim,p:power,x:c.x,y:c.y,s:spin}})}
  }else if(remote&&!botBusy){
   let da=remote.a-aim;da=Math.atan2(Math.sin(da),Math.cos(da));aim+=da*Math.min(1,dt*14);
   power+=(remote.p-power)*Math.min(1,dt*14);
   if(G.hand){const c=cue();c.x+=(remote.x-c.x)*Math.min(1,dt*14);c.y+=(remote.y-c.y)*Math.min(1,dt*14);c.px=c.x;c.py=c.y}
   if(remote.s&&(remote.s[0]!==spin[0]||remote.s[1]!==spin[1])){spin=remote.s.slice();spinUI()}
   pwr();
  }
 }
 for(const a of anims)a.t+=dt;anims=anims.filter(a=>a.t<.3);
 botDrive();
 if(t-lastTimer>100){lastTimer=t;timer();pkTimer()}
 draw(t);
}

/* controles */
function pt(e){
 const r=cv.getBoundingClientRect(),lw=rot?CH:CW,lh=rot?CW:CH,u=(e.clientX-r.left)/r.width*lw,v=(e.clientY-r.top)/r.height*lh;
 return rot?{x:v-RL,y:CH-u-RL}:{x:u-RL,y:v-RL};
}
const ang=p=>{const c=cue();return Math.atan2(p.y-c.y,p.x-c.x)};
function setAim(p){const c=cue(),dx=p.x-c.x,dy=p.y-c.y;if(dx*dx+dy*dy>16)aim=Math.atan2(dy,dx)}
function place(p){
 const c=cue(),x=Math.max(R,Math.min(G.kitchen?L*.25:L-R,p.x)),y=Math.max(R,Math.min(W-R,p.y));
 if(!balls.some(b=>b!==c&&b.in&&Math.sqrt((b.x-x)**2+(b.y-y)**2)<2*R+.5)){c.x=x;c.y=y;c.px=x;c.py=y}
}
let mode=null,a0=0,aim0=0,downP=null,moved=false;
cv.addEventListener('pointerdown',e=>{
 unlock();if(!myTurn())return;const p=pt(e),c=cue();cv.setPointerCapture(e.pointerId);
 const d=Math.sqrt((p.x-c.x)**2+(p.y-c.y)**2);downP=p;moved=false;
 if(G.hand&&d<R*2.8)mode='ball';
 else if(e.pointerType==='mouse'){mode='power';power=0;pwr()}
 else{mode='rot';a0=ang(p);aim0=aim}
});
cv.addEventListener('pointermove',e=>{
 const p=pt(e);
 if(!mode){if(e.pointerType==='mouse'&&myTurn())setAim(p);return}
 if(!myTurn())return;
 if(mode==='ball')place(p);
 else if(mode==='power'){power=Math.min(1,Math.sqrt((p.x-downP.x)**2+(p.y-downP.y)**2)/320);pwr()}
 else{if(!moved&&Math.sqrt((p.x-downP.x)**2+(p.y-downP.y)**2)>8)moved=true;if(moved){let da=ang(p)-a0;da=Math.atan2(Math.sin(da),Math.cos(da));aim=aim0+da}}
});
cv.addEventListener('pointerup',()=>{
 if(mode==='power'){mode=null;shoot();return}
 if(mode==='rot'&&!moved&&downP)setAim(downP);
 mode=null;
});
cv.addEventListener('pointercancel',()=>{mode=null;power=0;pwr()});

const pw=$('pw');let py=null;
function pwr(){$('pf').style.height=(power*100)+'%';$('pc').style.transform='translate(-50%,'+(power*50)+'px)';$('pv').textContent=power>.01?Math.round(power*100)+'%':''}
pw.addEventListener('pointerdown',e=>{unlock();if(!myTurn())return;pw.setPointerCapture(e.pointerId);py=e.clientY;power=0;pwr()});
pw.addEventListener('pointermove',e=>{if(py===null)return;power=Math.max(0,Math.min(1,(e.clientY-py)/(pw.clientHeight*.8)));pwr()});
pw.addEventListener('pointerup',()=>{if(py===null)return;py=null;shoot()});
pw.addEventListener('pointercancel',()=>{py=null;power=0;pwr()});
async function shoot(){
 if(!myTurn()||power<.03){power=0;pwr();return}
 const shot={id:Math.random().toString(36).slice(2)+Date.now().toString(36),start:fromB(),aim,power,spin:spin.slice(),by:me};
 const before=G;power=0;pwr();
 startSim(Object.assign({},G,{phase:'moving',shot}));   // começa na hora, sem esperar o servidor
 const d=await post('/shot',{shot});
 if(d.err&&playing===shot.id){sim=false;playing=null;alpha=1;apply(before);say(d.err)}
}

/* efeito */
const sp=$('spin');let spDrag=false,lastTap=0;
function spinUI(){$('sd').style.left=(50+spin[0]*42)+'%';$('sd').style.top=(50+spin[1]*42)+'%'}
function setSpin(e){const r=sp.getBoundingClientRect();let x=(e.clientX-r.left)/r.width*2-1,y=(e.clientY-r.top)/r.height*2-1;const m=Math.sqrt(x*x+y*y);if(m>.85){x*=.85/m;y*=.85/m}spin=[+x.toFixed(2),+y.toFixed(2)];spinUI()}
sp.addEventListener('pointerdown',e=>{unlock();if(!myTurn())return;if(Date.now()-lastTap<300){spin=[0,0];spinUI();return}lastTap=Date.now();spDrag=true;sp.setPointerCapture(e.pointerId);setSpin(e)});
sp.addEventListener('pointermove',e=>{if(spDrag&&myTurn())setSpin(e)});
sp.addEventListener('pointerup',()=>{spDrag=false});

const onKey=e=>{if(e.target.tagName==='INPUT'||!myTurn())return;if(e.key==='ArrowLeft'||e.key==='ArrowUp'){aim-=e.shiftKey?.002:.008;e.preventDefault()}if(e.key==='ArrowRight'||e.key==='ArrowDown'){aim+=e.shiftKey?.002:.008;e.preventDefault()}};
addEventListener('keydown',onKey);

/* janela flutuante (Picture-in-Picture) */
const MOVE=['app','ov','menu','toast','pk','pkm'];
const pipOK='documentPictureInPicture' in window;
async function pipOpen(){
 if(pipWin){pipWin.close();return}
 if(!pipOK){toast(/Android|iPhone|iPad/i.test(navigator.userAgent)?'O celular não deixa jogar em janela flutuante. Funciona no Chrome ou Edge do computador.':'Use o Chrome ou o Edge do computador para a janela flutuante.');return}
 let w;
 try{w=await documentPictureInPicture.requestWindow({width:Math.min(820,screen.availWidth),height:480})}catch(e){toast('Não consegui abrir a janela flutuante');return}
 document.querySelectorAll('style,link[rel="stylesheet"]').forEach(n=>w.document.head.appendChild(n.cloneNode(true)));
 w.document.title='Sinuca 8 Ball';w.document.body.classList.add('pip');
 for(const id of MOVE)w.document.body.appendChild(document.getElementById(id));
 pipWin=w;$('pipph').hidden=false;
 w.addEventListener('resize',layout);w.addEventListener('keydown',onKey);startLoop();
 w.addEventListener('pagehide',()=>{
  const app=w.document.getElementById('app');document.body.prepend(app);
  for(const id of MOVE.slice(1)){const n=w.document.getElementById(id);if(n)document.body.appendChild(n)}
  pipWin=null;document.getElementById('pipph').hidden=true;layout();startLoop();
 });
 layout();
}
$('pipbtn').onclick=()=>{unlock();pipOpen()};
$('pipback').onclick=()=>{if(pipWin)pipWin.close()};

/* menu */
$('gear').onclick=()=>show('menu',true);$('mloja').onclick=()=>{show('menu',false);openShop()};$('mfechar').onclick=()=>show('menu',false);
$('msom').textContent='Som: '+(som?'ligado':'desligado');
$('msom').onclick=()=>{som=!som;ls.set('sinucaSom',som?'1':'0');$('msom').textContent='Som: '+(som?'ligado':'desligado')};
$('mlugar').onclick=async()=>{show('menu',false);await post('/leave',{})};
$('ovlobby').onclick=async()=>{show('ov',false);await post('/leave',{})};
let sure=0;
$('mnovo').onclick=async()=>{
 if(me<0){$('mnovo').textContent='Só quem está jogando';return}
 if(G&&G.phase==='aim'&&Date.now()-sure>3000){sure=Date.now();$('mnovo').textContent='Toque de novo para confirmar';setTimeout(()=>{$('mnovo').textContent='Novo jogo'},3000);return}
 $('mnovo').textContent='Novo jogo';show('menu',false);const d=await post('/new',{game:newGameObj()});if(d.err)say(d.err);
};
$('again').onclick=async()=>{const d=await post('/new',{game:newGameObj()});if(d.err)say(d.err)};

/* =========================== POKER =========================== */
const SUITS=['♠','♥','♦','♣'],RKCH={11:'J',12:'Q',13:'K',14:'A'},RNM={2:'2',3:'3',4:'4',5:'5',6:'6',7:'7',8:'8',9:'9',10:'10',11:'Valete',12:'Dama',13:'Rei',14:'Ás'};
const PK_MED={pk_mesa:['Dono da mesa','Venceu uma mesa de poker','♠'],pk_blefe:['Blefe vencedor','Levou o pote com carta alta','♣'],pk_allin:['All-in salvador','Ganhou um all-in no showdown','♦'],pk_quadra:['Quadra','Ganhou com quadra ou melhor','♥'],pk_sf:['Sequência de ouro','Ganhou com straight flush','✦']};
Object.assign(MEDAL,PK_MED);
const rkOf=c=>(c>>2)+2,stOf=c=>c&3,mkC=(r,s)=>(r-2)*4+s;
let PKS=null,pkShownLast=null,pkPrevBoard=0,pkPrevHand=-1,pkEq=null,pkEqKey='',pkBarKey='',pkLvl=2,pkHelpTab=null;
const dicasOn=()=>!myProf||!myProf.prefs||myProf.prefs.dicas!==false;
function cardHtml(c,cls){cls=cls||'';if(c<0)return`<div class="cd bk ${cls}"></div>`;const r=rkOf(c),s=stOf(c),t=RKCH[r]||r;return`<div class="cd ${s===1||s===2?'red':''} ${cls}" data-c="${c}"><span class="r">${t}</span><span class="s">${SUITS[s]}</span><span class="b">${SUITS[s]}</span></div>`}
function straightTop(rs){const s=new Set(rs);if(s.has(14))s.add(1);for(let t=14;t>=5;t--){let ok=1;for(let k=0;k<5;k++)if(!s.has(t-k)){ok=0;break}if(ok)return t}return 0}
function pkEval(cards){
 const ranks=cards.map(rkOf).sort((a,b)=>b-a),cnt={},suits={};
 for(const r of ranks)cnt[r]=(cnt[r]||0)+1;
 for(const c of cards)(suits[stOf(c)]=suits[stOf(c)]||[]).push(rkOf(c));
 let flush=null;for(const k in suits)if(suits[k].length>=5)flush=suits[k].sort((a,b)=>b-a);
 if(flush){const sf=straightTop(flush);if(sf)return[8,sf]}
 const g=Object.entries(cnt).map(([r,n])=>[+r,n]).sort((a,b)=>b[1]-a[1]||b[0]-a[0]);
 if(g[0][1]===4){const q=g[0][0];return[7,q,Math.max(...ranks.filter(r=>r!==q))]}
 const trips=g.filter(x=>x[1]===3).map(x=>x[0]).sort((a,b)=>b-a),pairs=g.filter(x=>x[1]===2).map(x=>x[0]).sort((a,b)=>b-a);
 if(trips.length&&(trips.length>1||pairs.length))return[6,trips[0],Math.max(...trips.slice(1),...pairs)];
 if(flush)return[5,...flush.slice(0,5)];
 const st=straightTop(ranks);if(st)return[4,st];
 if(trips.length)return[3,trips[0],...ranks.filter(r=>r!==trips[0]).slice(0,2)];
 if(pairs.length>=2)return[2,pairs[0],pairs[1],...ranks.filter(r=>r!==pairs[0]&&r!==pairs[1]).slice(0,1)];
 if(pairs.length)return[1,pairs[0],...ranks.filter(r=>r!==pairs[0]).slice(0,3)];
 return[0,...ranks.slice(0,5)];
}
function cmpEv(a,b){for(let i=0;i<Math.max(a.length,b.length);i++){const x=a[i]||0,y=b[i]||0;if(x!==y)return x-y}return 0}
function evName(e){const c=e[0];if(c===8)return e[1]===14?'Royal flush':'Straight flush';if(c===7)return'Quadra de '+RNM[e[1]];if(c===6)return'Full house ('+RNM[e[1]]+' e '+RNM[e[2]]+')';if(c===5)return'Flush';if(c===4)return'Sequência até o '+RNM[e[1]];if(c===3)return'Trinca de '+RNM[e[1]];if(c===2)return'Dois pares ('+RNM[e[1]]+' e '+RNM[e[2]]+')';if(c===1)return'Par de '+RNM[e[1]];return'Carta alta '+RNM[e[1]]}
function best5(cards){
 if(cards.length<5)return null;let best=null,bc=null;const n=cards.length;
 for(let a=0;a<n;a++)for(let b=a+1;b<n;b++)for(let c=b+1;c<n;c++)for(let d=c+1;d<n;d++)for(let e=d+1;e<n;e++){const s=[cards[a],cards[b],cards[c],cards[d],cards[e]],ev=pkEval(s);if(!best||cmpEv(ev,best)>0){best=ev;bc=s}}
 return{ev:best,cards:bc};
}
function keyCards(b){ // cartas que formam a combinação (para destacar)
 if(!b)return[];const c=b.ev[0];if(c===0)return[];if([4,5,6,8].includes(c))return b.cards;
 const cnt={};for(const x of b.cards)cnt[rkOf(x)]=(cnt[rkOf(x)]||0)+1;return b.cards.filter(x=>cnt[rkOf(x)]>=2);
}
function preName(h){const[a,b]=h.map(rkOf).sort((x,y)=>y-x),s=stOf(h[0])===stOf(h[1]);if(a===b)return'Par de '+RNM[a]+(a>=10?' (ótimo começo!)':'');return RNM[a]+' e '+RNM[b]+(s?' do mesmo naipe':'')}
function equityJS(hole,board,n,iters){
 if(n<=0)return 1;const used=new Set([...hole,...board]),rest=[];for(let c=0;c<52;c++)if(!used.has(c))rest.push(c);
 const need=5-board.length,take=need+2*n;let win=0;
 for(let it=0;it<iters;it++){
  for(let k=0;k<take;k++){const j=k+Math.floor(Math.random()*(rest.length-k));const t=rest[k];rest[k]=rest[j];rest[j]=t}
  const bd=board.concat(rest.slice(0,need)),mine=pkEval(hole.concat(bd));let lost=false,tie=0;
  for(let o=0;o<n;o++){const ev=pkEval(rest.slice(need+2*o,need+2*o+2).concat(bd)),c=cmpEv(ev,mine);if(c>0){lost=true;break}if(c===0)tie++}
  if(!lost)win+=1/(1+tie);
 }
 return win/iters;
}
const PHR=['👍 Boa mão!','😂','😮 Uau!','😎 Fácil','🤔 Hmm...','🍀 Sorte!','🔥 Tô on fire','😅 Foi mal','🃏 Blefe?','💰 Valeu as fichas','⏳ Bora!','👋 Tchau'];
let noiseBuf=null;
function noise(dur,freq,vol,delay){if(!ac||!som)return;if(!noiseBuf){noiseBuf=ac.createBuffer(1,ac.sampleRate*.5,ac.sampleRate);const d=noiseBuf.getChannelData(0);for(let i=0;i<d.length;i++)d[i]=Math.random()*2-1}
 const s=ac.createBufferSource();s.buffer=noiseBuf;const f=ac.createBiquadFilter();f.type='bandpass';f.frequency.value=freq;f.Q.value=1.3;const g=ac.createGain(),t=ac.currentTime+(delay||0);g.gain.setValueAtTime(vol,t);g.gain.exponentialRampToValueAtTime(.001,t+dur);s.connect(f).connect(g).connect(ac.destination);s.start(t);s.stop(t+dur+.02)}
function tone(f,dur,vol,delay,type){if(!ac||!som)return;const t=ac.currentTime+(delay||0),o=ac.createOscillator(),g=ac.createGain();o.type=type||'triangle';o.frequency.value=f;g.gain.setValueAtTime(vol,t);g.gain.exponentialRampToValueAtTime(.001,t+dur);o.connect(g).connect(ac.destination);o.start(t);o.stop(t+dur+.02)}
const pkS={shuffle:()=>{for(let i=0;i<8;i++)noise(.05,2400+Math.random()*1800,.1,i*.045)},deal:d=>noise(.045,4300,.14,d),chip:d=>{tone(2300,.05,.07,d);tone(3150,.04,.05,(d||0)+.03)},chips:()=>{for(let i=0;i<5;i++)pkS.chip(i*.06)},win:()=>[523,659,784,1047].forEach((f,i)=>tone(f,.18,.12,i*.1,'sine')),tick:()=>tone(1250,.06,.07),turn:()=>{tone(660,.1,.09,0,'sine');tone(990,.14,.09,.1,'sine')},fold:()=>noise(.14,800,.09),flip:d=>noise(.07,3000,.13,d),pop:()=>tone(880,.08,.07,0,'sine')};
function pkDoc(){return $('pk').ownerDocument}
function fly(from,to,n,delay){
 if(!from||!to)return;const doc=pkDoc(),wv=doc.defaultView||window;
 for(let k=0;k<(n||1);k++){const e=doc.createElement('i');e.className='flyc';doc.body.appendChild(e);
  const x0=from.left+from.width/2-8+(Math.random()-.5)*10,y0=from.top+from.height/2-8,x1=to.left+to.width/2-8+(Math.random()-.5)*16,y1=to.top+to.height/2-8+(Math.random()-.5)*6,dl=(delay||0)+k*.07;
  e.style.transform=`translate(${x0}px,${y0}px)`;e.style.transitionDelay=dl+'s';
  wv.requestAnimationFrame(()=>wv.requestAnimationFrame(()=>{e.style.transform=`translate(${x1}px,${y1}px)`}));
  setTimeout(()=>e.remove(),dl*1000+700)}
}
const seatEl=i=>pkDoc().querySelector('#pkseats [data-seat="'+i+'"]');
const rectOf=el=>el?el.getBoundingClientRect():null;
let pkSnap=null,pkPre=null,pkPreBusy=false,pkTickSec=-1;
function pkShow(on){$('pk').hidden=!on;$('app').style.visibility=on?'hidden':''}
const rel=i=>PKS&&PKS.me>=0?(i-PKS.me+6)%6:i;
const tagCls=t=>/^Correu/.test(t)?'f':/^Cobriu/.test(t)?'c':/^(Aumentou|Apostou)/.test(t)?'r':/^All-in/.test(t)?'a':'k';
function pkWinners(){const r=PKS.result;if(!r)return[];const w=new Set();for(const p of r.pots)for(const i of p.win)w.add(i);return[...w]}
function pkRender(){
 if(!PKS)return;const P=PKS,me=P.me>=0?P.seats[P.me]:null;
 const oldBets={};pkDoc().querySelectorAll('#pkseats .bt').forEach(b=>{oldBets[b.dataset.s]=b.getBoundingClientRect()});
 $('pkinfo').textContent=P.phase==='wait'?'Montando a mesa':(P.hand?'Mão '+P.hand+' · Blinds '+P.blinds[0]+'/'+P.blinds[1]+' · '+(P.ranked?'vale ranking':'treino'):'');
 $('dtgl').classList.toggle('on',dicasOn());
 if(P.hand!==pkPrevHand){pkPrevBoard=0;pkPrevHand=P.hand}
 const wins=new Set(pkWinners()),show=P.phase==='show'||P.phase==='runout';
 // cartas destacadas
 let hl=new Set();
 if(show&&P.result&&P.result.show){for(const i of wins){const s=P.seats[i];if(s&&s.cards.length===2&&s.cards[0]>=0)keyCards(best5(s.cards.concat(P.board))).forEach(c=>hl.add(c))}}
 else if(dicasOn()&&me&&me.cards.length===2&&P.board.length>=3&&!me.folded)keyCards(best5(me.cards.concat(P.board))).forEach(c=>hl.add(c));
 let h='';
 for(let i=0;i<6;i++){
  const p=P.seats[i],pos=rel(i);
  if(!p){if(P.phase==='wait')h+=`<div class="st p${pos}"><div class="empty-seat" style="position:static;transform:none">Lugar livre</div></div>`;continue}
  const turn=P.phase==='play'&&P.turn===i,cls=['st','p'+pos,turn?'turn':'',p.folded&&!p.out?'fold':'',p.out?'out':'',wins.has(i)&&show?'win':''].join(' ');
  const bg=p.bot?'linear-gradient(135deg,#9fb3c8,#4b5d73)':avBg(p.name);
  const cards=p.cards.length?`<div class="hc">${p.cards.map(c=>cardHtml(c,hl.has(c)?'hl':'')).join('')}</div>`:'';
  const tag=p.out?`<span class="tag k">${p.place}º lugar</span>`:p.away?'<span class="tag k">saiu</span>':p.allin&&!/All-in/.test(p.last)?'<span class="tag a">All-in</span>':p.last?`<span class="tag ${tagCls(p.last)}">${esc(p.last)}</span>`:'';
  const res=show&&P.result&&P.result.hands&&P.result.hands[i]?`<span class="tag ${wins.has(i)?'r':'k'}">${esc(P.result.hands[i])}</span>`:'';
  const kick=P.phase==='wait'&&P.host===P.me&&p.bot?`<button class="kick" data-kick="${i}" aria-label="Tirar robô">×</button>`:'';
  const say=p.say?`<div class="say" data-t="${p.say.t}">${esc(PHR[p.say.k]||'')}</div>`:'';
  h+=`<div class="${cls}" data-seat="${i}">${pos===0?cards:''}<div class="av" style="position:relative">${say}<b style="background:${bg};position:relative">${esc(p.name.charAt(0).toUpperCase())}<span class="avl">${p.lvl||1}</span></b>${kick}</div>${pos!==0?cards:''}<div class="nb"><b>${esc(p.name)}${i===P.me?' (você)':''}</b><span>${p.chips}</span></div>${res||tag}</div>`;
  if(p.bet>0)h+=`<div class="bt p${pos}" data-s="${i}"><i></i>${p.bet}</div>`;
 }
 if(P.hand>0&&P.dealer>=0&&P.seats[P.dealer])h+=`<div class="dl p${rel(P.dealer)}">D</div>`;
 $('pkseats').innerHTML=h;
 // mesa
 let b='';for(let k=0;k<5;k++){const c=P.board[k];b+=c===undefined?'<div class="cd slot"></div>':cardHtml(c,(k>=pkPrevBoard?'new ':'')+(hl.has(c)?'hl':''))}
 $('pkboard').innerHTML=b;pkPrevBoard=P.board.length;
 $('pkpot').lastElementChild.textContent='Pote: '+P.pot;
 // faixa de resultado
 let ban='';
 if(show&&P.result){ban=P.result.pots.map(pt=>{const nm=pt.win.map(i=>P.seats[i]?P.seats[i].name:'?').join(' e ');return nm+(pt.win.length>1?' dividem ':' levou ')+pt.amt+(pt.hand?' com '+pt.hand:' (todos correram)')}).join(' · ');$('pkban').className='win'}
 else{ban=P.msg||'';$('pkban').className=''}
 $('pkban').textContent=ban;
 pkAnimate(oldBets);
 pkBar();pkHelp();pkPreRun();
 if(P.phase==='over')pkOver();
}
let pkPreHand=-1;
function pkAnimate(oldBets){
 const P=PKS,prev=pkSnap,doc=pkDoc();
 const snap={hand:P.hand,blen:P.board.length,bets:P.seats.map(s=>s?s.bet:0),cards:P.seats.map(s=>s?s.cards.join():''),folded:P.seats.map(s=>s?s.folded:false),res:P.result?JSON.stringify(P.result.pots):'',turn:P.turn,phase:P.phase,says:P.seats.map(s=>s&&s.say?s.say.t:0)};
 pkSnap=snap;$('pkemo').hidden=P.me<0;
 if(!prev)return;
 const pot=rectOf($('pkpot'));
 if(P.hand!==prev.hand&&P.hand>0&&P.phase==='play'){
  pkS.shuffle();const src=rectOf(doc.querySelector('#pkseats .dl')||$('pkpot'));let k=0;
  const order=[0,1,2,3,4,5].map(j=>(P.dealer+1+j)%6);
  for(const round of[0,1])for(const i of order){const el=seatEl(i);if(!el)continue;const c=el.querySelectorAll('.hc .cd')[round];if(!c)continue;const r=c.getBoundingClientRect();
   c.style.setProperty('--fx',(src.left+src.width/2-r.left-r.width/2)+'px');c.style.setProperty('--fy',(src.top+src.height/2-r.top-r.height/2)+'px');c.style.animationDelay=(k*.08+.35)+'s';c.classList.add('deal');pkS.deal(k*.08+.35);k++}
  P.seats.forEach((s,i)=>{if(s&&s.bet>0){const av=seatEl(i)&&seatEl(i).querySelector('.av');fly(rectOf(av),rectOf(doc.querySelector('#pkseats .bt[data-s="'+i+'"]')),1,.1)}});
  return;
 }
 if(P.hand!==prev.hand)return;
 P.seats.forEach((s,i)=>{if(!s)return;
  if(s.bet>prev.bets[i]){const av=seatEl(i)&&seatEl(i).querySelector('.av');fly(rectOf(av),rectOf(doc.querySelector('#pkseats .bt[data-s="'+i+'"]')),2);pkS.chip(.05)}
  if(s.folded&&!prev.folded[i])pkS.fold();
  if(s.say&&s.say.t!==prev.says[i])pkS.pop();
  if(prev.cards[i]==='-1,-1'&&s.cards.length&&s.cards[0]>=0){const el=seatEl(i);if(el)el.querySelectorAll('.hc .cd').forEach((c,j)=>{c.classList.add('flipin');pkS.flip(j*.1)})}
 });
 if(P.board.length>prev.blen||(P.result&&!prev.res)){let any=false;for(const k in oldBets){fly(oldBets[k],pot,2);any=true}if(any)pkS.chips();for(let k=prev.blen;k<P.board.length;k++)pkS.flip(.15+(k-prev.blen)*.12)}
 if(P.result&&snap.res!==prev.res){const ws=pkWinners(),mine=ws.includes(P.me);ws.forEach((w,j)=>{const av=seatEl(w)&&seatEl(w).querySelector('.av');fly(pot,rectOf(av),6,.55+j*.2)});setTimeout(()=>mine?pkS.win():pkS.chips(),600)}
 if(P.phase==='play'&&P.turn===P.me&&P.me>=0&&(prev.turn!==P.turn||prev.phase!=='play'))pkS.turn();
}
function pkPreRun(){
 const P=PKS,me=P.me>=0?P.seats[P.me]:null;
 if(P.hand!==pkPreHand){pkPre=null;pkPreHand=P.hand}
 if(me&&(me.folded||me.allin||me.out))pkPre=null;
 if(!pkPre||pkPreBusy||P.phase!=='play'||P.turn!==P.me||!me)return;
 const toCall=P.cur_bet-me.bet,a=pkPre;pkPre=null;let act=null;
 if(a==='cf')act=toCall<=0?'check':'fold';
 else if(a==='ck'){if(toCall<=0)act='check';else{toast('Alguém apostou. Escolha sua jogada.');pkBarKey='';pkBar();return}}
 else if(a==='ca')act=toCall<=0?'check':'call';
 pkPreBusy=true;setTimeout(async()=>{const r=await post('/pk/act',{action:act});pkPreBusy=false;if(r.err){toast(r.err);pkBarKey='';pkBar()}},350);
}
function pkBar(){
 const P=PKS,me=P.me>=0?P.seats[P.me]:null,bar=$('pkbar');
 const key=[P.phase,P.turn,P.cur_bet,me&&me.bet,me&&me.chips,P.hand,P.board.length,P.host===P.me,dicasOn(),P.seats.map(s=>s?s.name:'').join(),pkPre,P.result?((P.result.shown||[]).join()+'/'+P.result.show):''].join('|');
 if(key===pkBarKey)return;pkBarKey=key;
 if(P.phase==='wait'){
  const n=P.seats.filter(Boolean).length;
  if(P.host===P.me){
   bar.innerHTML=`<div class="wait"><button class="g" id="pkinv">Chamar alguém</button><div class="lvls">${[1,2,3,4].map(l=>`<button data-pl="${l}" class="${l===pkLvl?'on':''}">${['','Fácil','Médio','Difícil','Mestre'][l]}</button>`).join('')}</div><button id="pkaddbot">+ Robô</button><button class="o" id="pkstart" ${n<2?'disabled':''}>Começar (${n} jogador${n>1?'es':''})</button></div><div class="status">${n<2?'Precisa de pelo menos 2 jogadores. Chame alguém da turma ou adicione robôs.':'Quando todos estiverem na mesa, toque em Começar.'}</div>`;
  }else bar.innerHTML=`<div class="status">${me?'Você está na mesa. Aguardando quem criou começar a partida...':'Você está assistindo.'}</div>`;
  return;
 }
 const myTurn=me&&P.phase==='play'&&P.turn===P.me;
 if(!myTurn){
  let t='';
  if(P.phase==='play'){const tp=P.seats[P.turn];t=me&&me.folded&&!me.out?'Você correu nesta mão. Aguarde a próxima.':me&&me.out?'Você foi eliminado. Pode continuar assistindo.':'Vez de '+(tp?tp.name:'...')}
  else if(P.phase==='runout')t='Todos all-in! Abrindo as cartas...';
  else if(P.phase==='show')t='Próxima mão em instantes...';
  else if(P.phase==='over')t='Fim da partida';
  let extra='';
  if(P.phase==='play'&&me&&!me.folded&&!me.allin&&!me.out){const pa=(k,l)=>`<button data-pa="${k}" class="${pkPre===k?'on':''}">${l}</button>`;extra=`<div class="preacts">${pa('cf','Passar/Correr')}${pa('ck','Passar')}${pa('ca','Pagar qualquer')}</div>`}
  if(P.phase==='show'&&P.result&&!P.result.show&&me&&pkWinners().includes(P.me)&&!(P.result.shown||[]).includes(P.me))extra=`<div class="showc"><button class="o" id="pkshowc">Mostrar minhas cartas</button></div>`;
  bar.innerHTML=`<div class="status">${esc(t)}</div>${extra}`;return;
 }
 const toCall=P.cur_bet-me.bet,maxTo=me.bet+me.chips,minTo=Math.min(maxTo,P.cur_bet+P.min_raise),canRaise=maxTo>P.cur_bet,d=dicasOn(),bb=P.blinds[1];
 const cTxt=toCall<=0?'Mesa':toCall>=me.chips?'All-in '+me.chips:'Cobrir '+toCall;
 const cCap=toCall<=0?'passar de graça':'igualar a aposta';
 bar.innerHTML=`${canRaise?`<div class="rz"><button id="rzm" aria-label="Diminuir">−</button><input type="range" id="rz" min="${minTo}" max="${maxTo}" step="${Math.max(1,bb/2)}" value="${minTo}" aria-label="Valor da aposta"><button id="rzp" aria-label="Aumentar">+</button><span id="rzv"></span></div><div class="pre"><button data-pre="min">Mínimo</button><button data-pre="h">½ pote</button><button data-pre="t">¾ pote</button><button data-pre="p">Pote</button><button data-pre="all">All-in</button></div>`:''}
 <div class="acts2"><button id="aF" ${toCall<=0?'disabled':''}>Correr${d?'<small>desistir da mão</small>':''}</button><button id="aC">${cTxt}${d?'<small>'+cCap+'</small>':''}</button><button id="aR" ${canRaise?'':'disabled'}><span id="aRt">Aumentar</span>${d?'<small>subir a aposta</small>':''}</button></div>`;
 const rz=$('rz'),upd=()=>{if(!rz)return;const v=+rz.value;$('rzv').textContent=(v>=maxTo?'All-in ':'')+v;$('aRt').textContent=(v>=maxTo?'All-in ':(P.cur_bet===0?'Apostar ':'Aumentar p/ '))+v};
 if(rz){rz.oninput=upd;upd();
  $('rzm').onclick=()=>{rz.value=Math.max(minTo,+rz.value-bb);upd()};$('rzp').onclick=()=>{rz.value=Math.min(maxTo,+rz.value+bb);upd()};
  bar.querySelectorAll('[data-pre]').forEach(x=>x.onclick=()=>{const k=x.dataset.pre;let v=k==='min'?minTo:k==='all'?maxTo:P.cur_bet+Math.round(P.pot*({h:.5,t:.75,p:1}[k])/bb)*bb;pkS.chip();rz.value=Math.max(minTo,Math.min(maxTo,v));upd()});
 }
 const act=async(a,amt)=>{unlock();bar.querySelectorAll('button').forEach(x=>x.disabled=true);const r=await post('/pk/act',{action:a,amount:amt||0});if(r.err){toast(r.err);pkBarKey='';pkBar()}else snd(.12,a==='fold'?300:700,.08,'sine')};
 $('aF').onclick=()=>act('fold');$('aC').onclick=()=>act(toCall<=0?'check':'call');
 $('aR').onclick=()=>{const v=rz?+rz.value:minTo;act(v>=maxTo?'allin':'raise',v)};
}
function pkHelp(){
 const P=PKS,el=$('pkhelp'),d=dicasOn();
 $('pkmain').classList.toggle('nohelp',!d);el.hidden=!d;if(!d)return;
 const me=P.me>=0?P.seats[P.me]:null;let h='';
 const coach={wait:'Monte a mesa: chame alguém ou adicione robôs. Cada um começa com 1.000 fichas e ganha quem ficar com todas.',pre:'Pré-flop: só você vê suas 2 cartas. Pares e cartas altas (Ás, Rei, Dama) costumam valer a pena. Mão fraca? Corra sem medo.',flop:'Flop: 3 cartas abertas. Sua mão é a melhor combinação de 5 entre as suas 2 e as da mesa.',turn:'Turn: 4ª carta aberta. Se alguém apostar muito, pode ser mão forte.',river:'River: última carta. Se ninguém apostar, dá para chegar ao fim de graça usando Mesa.',show:'Quem tiver a melhor combinação de 5 cartas leva o pote. Se todos correrem, quem apostou leva sem mostrar.'};
 const st=P.phase==='wait'?'wait':(P.phase==='show'||P.phase==='runout')?'show':['pre','pre','pre','flop','turn','river'][P.board.length]||'pre';
 if(me&&me.cards.length===2&&!me.out&&P.phase!=='wait'){
  const b=best5(me.cards.concat(P.board));
  h+=`<div><h4>Sua mão</h4><div class="hand">${me.folded?'Você correu':b?evName(b.ev):preName(me.cards)}</div></div>`;
  if(!me.folded&&P.phase!=='over'){
   if(P.phase!=='play'){}
   else if(P.ranked){h+='<p class="lock">Chance de vencer e sugestão de jogada ficam só no treino contra robôs.</p>'}
   else{
    const opp=P.seats.filter((s,i)=>s&&i!==P.me&&!s.folded&&!s.out).length,key=me.cards.join()+'|'+P.board.join()+'|'+opp;
    if(key!==pkEqKey){pkEqKey=key;pkEq=null;setTimeout(()=>{if(pkEqKey!==key)return;pkEq={k:key,e:equityJS(me.cards,P.board,opp,1500),opp};pkHelp()},20)}
    if(pkEq&&pkEq.k===key){
     const e=pkEq.e,fair=1/(opp+1),pos=Math.max(.03,Math.min(.97,.5+(e-fair)*1.3)),toCall=P.cur_bet-me.bet,pot=P.pot,odds=toCall>0?toCall/(pot+toCall):0,relv=(e-fair)/(1-fair);
     let s,why;
     if(toCall<=0){if(relv>.35){s='Apostar';why='Sua mão está acima da média. Aposte uns '+Math.round(pot/2)+' (meio pote) para ganhar fichas de quem pagar.'}else{s='Mesa';why='Mão '+(relv>0?'média':'fraca')+'. Passe de graça e veja a próxima carta.'}}
     else if(e<odds*.95){s='Correr';why='Para continuar você paga '+toCall+' para tentar ganhar '+(pot+toCall)+'. Precisaria de '+Math.round(odds*100)+'% de chance e tem '+Math.round(e*100)+'%.'}
     else if(relv>.55){s='Aumentar';why='Mão forte! Aumente para os outros pagarem mais.'}
     else{s='Cobrir';why='O preço compensa: precisa de '+Math.round(odds*100)+'% de chance e você tem '+Math.round(e*100)+'%.'}
     h+=`<div class="sug"><b>${P.turn===P.me?'Sugestão: ':'Quando for sua vez: '}${s}</b>${why}</div><div class="pkeq">Chance de vencer: <b>${Math.round(e*100)}%</b> <small style="color:var(--mute)">contra ${opp} adversário${opp>1?'s':''}</small></div><div><h4>Força da mão</h4><div class="meter"><i style="left:${(pos*100).toFixed(0)}%"></i></div><div class="mlab"><span>Fraca</span><span>Média</span><span>Forte</span></div></div>`;
    }else h+='<div class="lock">Calculando sua chance...</div>';
   }
  }
 }
 h+=`<button class="more" data-more="1">${el.classList.contains('open')?'Menos dicas':'Mais dicas'}</button><div class="coach">${coach[st]}</div><div class="hbtn"><button data-hm="tab">Tabela de mãos</button><button data-hm="how">Como jogar</button></div>`;
 if(el.dataset.h!==h){el.dataset.h=h;el.innerHTML=h}
}
function pkModal(html){$('pkmbox').innerHTML=html+'<button id="pkmx">Fechar</button>';show('pkm',true);$('pkmx').onclick=()=>show('pkm',false)}
function pkTable(){
 const ex=[['Royal flush','Sequência do 10 ao Ás, mesmo naipe',[[14,0],[13,0],[12,0],[11,0],[10,0]]],['Straight flush','Sequência de mesmo naipe',[[9,1],[8,1],[7,1],[6,1],[5,1]]],['Quadra','4 cartas iguais',[[13,0],[13,1],[13,2],[13,3],[3,0]]],['Full house','Trinca + par',[[12,0],[12,1],[12,3],[7,1],[7,2]]],['Flush','5 do mesmo naipe',[[14,2],[11,2],[8,2],[6,2],[2,2]]],['Sequência','5 em ordem',[[10,0],[9,2],[8,1],[7,3],[6,0]]],['Trinca','3 cartas iguais',[[7,0],[7,1],[7,3],[13,2],[2,0]]],['Dois pares','2 pares',[[11,0],[11,2],[4,1],[4,3],[14,0]]],['Um par','2 cartas iguais',[[9,1],[9,3],[14,0],[13,2],[5,0]]],['Carta alta','Nenhuma combinação',[[14,3],[12,0],[9,1],[6,2],[3,0]]]];
 pkModal('<h2>Tabela de mãos</h2><p style="text-align:center">Da mais forte para a mais fraca</p><div class="htab">'+ex.map(([n,d,cs])=>`<div><span><b>${n}</b><br><small style="color:var(--mute)">${d}</small></span><span class="mini">${cs.map(([r,s])=>cardHtml(mkC(r,s))).join('')}</span></div>`).join('')+'</div>');
}
function pkHow(){
 const s=[['Objetivo','Ganhar as fichas dos outros. Cada um começa com 1.000 e vence quem ficar com todas.'],['Cartas','Você recebe 2 cartas que só você vê. Depois abrem 5 na mesa, para todos.'],['Rodadas','Pré-flop (só suas cartas) → Flop (3 na mesa) → Turn (4ª) → River (5ª). Em cada rodada todos podem apostar.'],['Ações','Correr = desistir. Mesa = passar sem apostar. Cobrir = igualar a aposta. Aumentar = subir a aposta. All-in = apostar tudo.'],['Blinds','Small blind (SB) e big blind (BB) são apostas obrigatórias que giram pela mesa e sobem a cada 5 mãos. O D marca quem dá as cartas.'],['Quem ganha','No final, quem tiver a melhor combinação de 5 cartas leva o pote. Se todos correrem, quem apostou leva sem mostrar.']];
 pkModal('<h2>Como jogar poker</h2><div class="steps">'+s.map(([t,d],i)=>`<div><i>${i+1}</i><span><b>${t}</b><br>${d}</span></div>`).join('')+'</div>');
}
function pkOver(){
 const P=PKS;if(!P.last||pkShownLast===P.last.id)return;pkShownLast=P.last.id;
 const c=P.me>=0?P.last.c[String(P.me)]:null,host=P.host===P.me;
 let h='<div class="ball8"><b>8</b></div><h2>'+esc(P.seats[P.last.order[0]]?P.seats[P.last.order[0]].name:'?')+' venceu a mesa!</h2><div class="places">'+P.last.order.map(i=>{const s=P.seats[i];return s?`<div><b>${s.place}º</b><span>${esc(s.name)}</span></div>`:''}).join('')+'</div>';
 if(c)h+=`<div class="rw">${c.treino?'<div><b style="font-size:16px;padding:6px 0">Treino</b><small>sem ranking</small></div>':`<div><b class="${c.pts>=0?'up':'down'}">${c.pts>=0?'+':''}${c.pts}</b><small>pontos (${c.total})</small></div>`}<div><b>+${c.xp}</b><small>XP</small></div><div><b class="coins">+${c.coins}</b><small>moedas</small></div></div>${c.up?`<p class="lvlup">Subiu para o nível ${c.lvl}!</p>`:''}${c.medals&&c.medals.length?`<p>Novas medalhas:</p><div class="newm">${c.medals.map(k=>`<span class="chip gold">${MEDAL[k]?MEDAL[k][0]:k}</span>`).join('')}</div>`:''}`;
 h+=(host?'<button class="g" id="pkagain">Jogar de novo</button>':'<p style="text-align:center">Quem criou a mesa pode começar outra.</p>')+'<button id="pklobby">Voltar ao saguão</button>';
 $('pkmbox').innerHTML=h;show('pkm',true);
 if(host)$('pkagain').onclick=async()=>{show('pkm',false);const r=await post('/pk/again',{});if(r.err)toast(r.err)};
 $('pklobby').onclick=async()=>{show('pkm',false);await post('/leave',{})};
 if(c&&c.place===1)setTimeout(()=>{snd(.15,660,.12,'sine');setTimeout(()=>snd(.15,880,.12,'sine'),120);setTimeout(()=>snd(.15,1320,.25,'sine'),240)},200);
}
function pkTimer(){
 if(PKS&&!$('pk').hidden)pkDoc().querySelectorAll('#pkseats .say').forEach(b=>{if(Date.now()/1000+off-(+b.dataset.t)>4)b.remove()});
 if(!PKS||$('pk').hidden||PKS.phase!=='play'||PKS.turn==null)return;
 const el=document.querySelector('#pk [data-seat="'+PKS.turn+'"] .av')||(pipWin&&pipWin.document.querySelector('#pk [data-seat="'+PKS.turn+'"] .av'));if(!el)return;
 const rem=PKS.deadline-(Date.now()/1000+off),p=Math.max(0,Math.min(100,rem/PKS.turn_secs*100));
 el.style.setProperty('--p',p.toFixed(1));el.style.setProperty('--c',rem<8?'#ff5a4e':'#2fd36b');
 if(PKS.turn===PKS.me&&rem>0&&rem<6){const sec=Math.ceil(rem);if(sec!==pkTickSec){pkTickSec=sec;pkS.tick()}}
}
// eventos da mesa
$('pk').addEventListener('click',async e=>{
 const t=e.target.closest('button');if(!t)return;unlock();
 if(t.id==='pkinv'){pkInvite();return}
 if(t.dataset.pa){pkPre=pkPre===t.dataset.pa?null:t.dataset.pa;pkBarKey='';pkBar();pkPreRun();return}
 if(t.id==='pkshowc'){t.disabled=true;const r=await post('/pk/show',{});if(r.err)toast(r.err);return}
 if(t.id==='pkemo'){const pal=$('pkpal');if(!pal.innerHTML)pal.innerHTML=PHR.map((s,k)=>`<button data-say="${k}">${s}</button>`).join('');pal.hidden=!pal.hidden;return}
 if(t.dataset.say){$('pkpal').hidden=true;const r=await post('/pk/say',{k:+t.dataset.say});if(r.err)toast(r.err);return}
 if(t.dataset.pl){pkLvl=+t.dataset.pl;pkBarKey='';pkBar();return}
 if(t.id==='pkaddbot'){const r=await post('/pk/bot',{lvl:pkLvl});if(r.err)toast(r.err);return}
 if(t.id==='pkstart'){t.disabled=true;const r=await post('/pk/start',{});if(r.err){toast(r.err);t.disabled=false}else{if(dicasOn()&&!ls.get('pkHow')){ls.set('pkHow','1');pkHow()}}return}
 if(t.dataset.kick){const r=await post('/pk/kick',{seat:+t.dataset.kick});if(r.err)toast(r.err);return}
 if(t.dataset.more){$('pkhelp').classList.toggle('open');$('pkhelp').dataset.h='';pkHelp();return}
 if(t.dataset.hm==='tab'){pkTable();return}
 if(t.dataset.hm==='how'){pkHow();return}
 if(t.id==='dtgl'){const v=!dicasOn();if(myProf){myProf.prefs=Object.assign({},myProf.prefs,{dicas:v})}pkBarKey='';pkRender();toast(v?'Dicas ligadas':'Dicas desligadas');post('/pref',{dicas:v});return}
 if(t.id==='pkpip'){pipOpen();return}
 if(t.id==='pkmenu'){pkModal('<h2>Menu</h2><button data-hm2="how">Como jogar</button><button data-hm2="tab">Tabela de mãos</button><button id="pksom">Som: '+(som?'ligado':'desligado')+'</button><button id="pkleave" class="o">Sair da mesa</button>');
  $('pkmbox').querySelector('[data-hm2="how"]').onclick=pkHow;$('pkmbox').querySelector('[data-hm2="tab"]').onclick=pkTable;
  $('pksom').onclick=()=>{som=!som;ls.set('sinucaSom',som?'1':'0');$('pksom').textContent='Som: '+(som?'ligado':'desligado')};
  $('pkleave').onclick=async()=>{show('pkm',false);await post('/leave',{})};return}
});
function pkInvite(){
 const av=lastLobby?lastLobby.users.filter(u=>u.id!==myId&&u.st==='livre'):[];
 pkModal('<h2>Chamar para o poker</h2><ul class="plist" id="pkinvl">'+(av.length?av.map(u=>`<li><span class="ini on" style="background:${avBg(u.name)}">${esc(u.name.charAt(0).toUpperCase())}<span class="lv">${u.lvl}</span></span><span class="tx"><b>${esc(u.name)}</b><small class="ok">Disponível</small></span><button class="g" data-inv="${esc(u.id)}">Chamar</button></li>`).join(''):'<li class="empty">Ninguém disponível agora. Mande o link para a turma ou complete a mesa com robôs.</li>')+'</ul>');
 $('pkinvl').addEventListener('click',async e=>{const b=e.target.closest('[data-inv]');if(!b)return;b.disabled=true;b.textContent='Chamando...';const d=await post('/invite',{to:b.dataset.inv});toast(d.err||'Convite enviado!');if(d.err){b.disabled=false;b.textContent='Chamar'}});
}

/* entrar */
$('jn').value=ls.get('sinucaNome')||'';
$('jp').addEventListener('input',()=>{$('jp').value=$('jp').value.replace(/\D/g,'').slice(0,4)});
$('nf').onsubmit=async e=>{
 e.preventDefault();unlock();
 const nm=$('jn').value.trim(),pin=$('jp').value.trim();
 if(!nm){$('je').textContent='Digite seu nome.';$('jn').focus();return}
 if(!/^\d{4}$/.test(pin)){$('je').textContent='O PIN tem que ter 4 números.';$('jp').focus();return}
 $('jok').disabled=true;const d=await post('/login',{name:nm,pin});$('jok').disabled=false;
 if(d.err){$('je').textContent=d.err;return}
 $('je').textContent='';$('jp').value='';ls.set('sinucaNome',nm);
 toast(d.novo?'Perfil criado! Bem-vindo, '+nm+'. Você ganhou 150 moedas.':'Bem-vindo de volta, '+nm+'!');
 LVv=0;
};

(async()=>{
 $('lobby').classList.add('show');layout();spinUI();pwr();meUI();
 $('wfan').innerHTML=cardHtml(mkC(14,0))+cardHtml(mkC(14,1));$('pfan').innerHTML=cardHtml(mkC(14,0))+cardHtml(mkC(13,1));
 setTimeout(()=>{if(!$('splash').classList.contains('off'))$('splt').innerHTML='<b>Acordando o servidor...</b>Quando ninguém joga por um tempo, ele tira um cochilo. Leva até 1 minuto para acordar.'},2500);
 poll();startLoop();
})();
}
</script>
</body>
</html>
"""


if __name__ == "__main__":
    try:
        store = Store()
        load_all()
    except Exception as e:
        print("")
        print("  ERRO: não consegui conectar no banco de dados.")
        print("  Confira a variável DATABASE_URL.  Detalhe:", e)
        print("")
        raise SystemExit(1)
    threading.Thread(target=saver, daemon=True).start()
    threading.Thread(target=pk_loop, daemon=True).start()
    ip = meu_ip()
    srv = Servidor(("0.0.0.0", PORT), H)
    print("")
    print("  SINUCA 8 BALL - servidor ligado!")
    print("  ---------------------------------")
    print("  Dados guardados em: %s" % ("banco Postgres (DATABASE_URL)" if DB_URL else store.file))
    print("  Jogadores cadastrados: %d" % len(profiles))
    if NUVEM:
        print("  Rodando na nuvem na porta %d" % PORT, flush=True)
    else:
        print("  Neste computador:   http://localhost:%d" % PORT)
        print("  Para o pessoal:     http://%s:%d" % (ip, PORT))
        print("  Para desligar: feche esta janela ou aperte Ctrl+C.")
    print("", flush=True)
    try:
        if not NUVEM:
            webbrowser.open("http://localhost:%d" % PORT)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        with lock:
            items, everything = snapshot_dirty()
        store.save(items, everything)
        print("Servidor desligado.")
