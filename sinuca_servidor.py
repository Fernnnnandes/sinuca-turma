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
         "botw": p.get("botw", {})}
    if p["vs"]:
        fid, rec = max(p["vs"].items(), key=lambda kv: kv[1][0] - kv[1][1])
        if fid in profiles and rec[0] > rec[1]:
            o["freg"] = {"name": profiles[fid]["name"], "w": rec[0], "l": rec[1]}
    if full:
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
    return {"mes": [row(p, 1) for p in mes[:30]], "geral": [row(p, 0) for p in geral[:30]],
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
    rs = [{"id": rid, "names": [BOTS[r["bot"]["lvl"]][0] if r.get("bot") and r["bot"]["seat"] == i else (uname(t) if t else "(vago)") for i, t in enumerate(r["seats"])],
           "watch": sum(1 for u in users.values() if u["room"] == rid and u["seat"] < 0)} for rid, r in rooms.items()]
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
                            o["room"] = pubroom(r)
                        o["aim"] = r["aim"]
                        o["as"] = r["aseq"]
                    inv = invites.get(tok)
                    if inv:
                        o["invite"] = {"name": uname(inv["from"]), "left": max(0, int(30 - (now() - inv["at"])))}
                    if tok in notes:
                        o["note"] = notes.pop(tok)
                if em_saguao:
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
            o = {"room": pubroom(r), "now": now()}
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


PAGE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="theme-color" content="#07090d">
<title>Sinuca 8 Ball</title>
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
<div class="lb">
<div class="hero" id="hero"><div class="ball8"><b>8</b></div><h1>SINUCA <span>8 BALL</span></h1><p class="sub">Sem propaganda. Só a turma.</p></div>
<form class="card" id="nf"><h3>Entrar na turma</h3><label for="jn">Seu nome</label><input id="jn" maxlength="16" placeholder="Como a turma te chama" autocomplete="off"><label for="jp">PIN de 4 números</label><input id="jp" maxlength="4" inputmode="numeric" pattern="[0-9]*" placeholder="Crie um PIN na primeira vez" autocomplete="off"><button class="o" id="jok">Entrar</button><p class="xpt">Primeira vez? Seu perfil é criado com esse nome e PIN. Guarde o PIN: ele protege o seu ranking.</p><p id="je"></p></form>
<div class="card" id="mecard" hidden></div>
<div class="card" id="startcard" hidden><button class="o big" id="startbtn"><span class="bigball"><b>8</b></span>Iniciar jogo</button><p class="xpt" style="text-align:center;margin:0">Chame alguém da turma ou treine contra o robô</p></div>
<div class="card"><h3><span class="dot"></span>Online agora <span class="cnt" id="cnt"></span></h3><ul id="ulist"><li class="empty">Ninguém por aqui ainda.</li></ul></div>
<div class="card"><h3>Ranking <span class="cnt" id="season"></span></h3><div class="tabs"><button class="on" data-rk="mes">Do mês</button><button data-rk="geral">Geral</button></div><ul id="rank"><li class="empty">Ninguém jogou ainda. Seja o primeiro!</li></ul><div id="champs"></div></div>
<div class="card"><h3>Mesas rolando</h3><ul id="rlist"><li class="empty">Nenhuma partida agora.</li></ul></div>
<div class="card"><h3>Acontecendo</h3><ul id="feed" class="feed"><li class="empty">Nada ainda.</li></ul></div>
<p class="sub">Mande o endereço desta página para a turma e chame alguém para jogar.</p>
</div>
</section>

<div class="ov" id="play"><div class="box wide">
<div id="pst1"><h2>Iniciar jogo</h2><p style="text-align:center">Como você quer jogar?</p>
<div class="modes"><button class="mode" id="modeOn"><span class="mi on"></span><b>Jogar online</b><small id="onAvail">Chame alguém da turma</small></button><button class="mode" id="modeBot"><span class="mi bot"></span><b>Contra o robô</b><small>Escolha o nível e treine</small></button></div>
<button id="playx">Cancelar</button></div>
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
 if(d.room&&d.room.v>V){V=d.room.v;seats=d.room.seats;lastRes=d.room.last||null;onGame(d.room.game);hud();if(G&&G.phase==='over')rewards()}
 if('as' in d)AS=d.as;
 if('aim' in d)remote=d.aim;
 if(d.lobby)lobbyUI(d.lobby);
 if(d.invite){$('invb').style.width=(d.invite.left/30*100)+'%';if(!invShown){invShown=true;$('invt').textContent=d.invite.name+' te chamou!';show('inv',true);snd(.2,660,.15,'sine');setTimeout(()=>snd(.2,990,.25,'sine'),140)}}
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
  const q=myRoom?'/s?w=1&v='+V+'&a='+AS:'/s?w=1&l=1&lv='+LVv;
  const r=await fetch(q,{cache:'no-store',headers:{'X-T':TK}});ingest(await r.json());online(true);
 }catch(e){online(false);wait=1500}
 win().setTimeout(poll,wait);
}
function switchRoom(rid){
 myRoom=rid;V=0;AS=0;if(!rid)LVv=0;G=null;balls=[];seats=[null,null];sim=false;pending=null;playing=null;remote=null;anims=[];clearTimeout(waitT);
 show('ov',false);show('menu',false);if(rid){invShown=false;show('inv',false);show('play',false);show('pmod',false);show('shop',false)}
 $('lobby').classList.toggle('show',!rid);
 if(rid){layout();hud();hint()}else if(pipWin)pipWin.close();
}
function setH(id,h){const e=$(id);if(e.dataset.h!==h){e.dataset.h=h;e.innerHTML=h}}
const ago=t=>{const s=Date.now()/1000+off-t;return s<60?'agora':s<3600?Math.floor(s/60)+' min':s<86400?Math.floor(s/3600)+' h':Math.floor(s/86400)+' d'};
function lobbyUI(lb){
 lastLobby=lb;
 $('cnt').textContent=lb.users.length?lb.users.length+(lb.users.length>1?' pessoas':' pessoa'):'';
 const st={livre:'<small class="ok">Disponível</small>',jogando:'<small>Jogando</small>',assistindo:'<small>Assistindo</small>'};
 let h=lb.users.map(u=>{
  const mine=u.id===myId,bt=mine?'<small>você</small>':(u.st==='livre'&&myId?`<button class="g" data-inv="${esc(u.id)}">Chamar</button>`:'');
  return`<li><span class="ini on" data-prof="${esc(u.id)}" style="background:${avBg(u.name)};cursor:pointer">${esc(u.name.charAt(0).toUpperCase())}<span class="lv">${u.lvl}</span></span><span class="tx" data-prof="${esc(u.id)}" style="cursor:pointer"><b>${esc(u.name)}</b>${st[u.st]||''}</span>${bt}</li>`}).join('');
 if(!lb.users.length)h='<li class="empty">Ninguém por aqui ainda.</li>';
 else if(myId&&lb.users.length<2)h+='<li class="empty">Esperando mais alguém abrir o link...</li>';
 setH('ulist',h);
 setH('rlist',lb.rooms.length?lb.rooms.map(r=>`<li><span class="tx"><b>${esc(r.names[0])} <span style="color:var(--mute)">vs</span> ${esc(r.names[1])}</b><small>${r.watch?r.watch+' assistindo':'Partida em andamento'}</small></span>${myId?`<button data-watch="${esc(r.id)}">Assistir</button>`:''}</li>`).join(''):'<li class="empty">Nenhuma partida agora.</li>');
 rankUI();if($('play').classList.contains('show'))playUI();
 meUI();
 setH('feed',lb.feed.length?lb.feed.map(f=>`<li>${esc(f.txt)}<time>${ago(f.t)}</time></li>`).join(''):'<li class="empty">Nada ainda.</li>');
}
function rankUI(){
 if(!lastLobby)return;const rk=lastLobby.rank,list=rk[rkTab];
 $('season').textContent=rkTab==='mes'?'· '+rk.season:'· desde sempre';
 setH('rank',list.length?list.map((r,i)=>`<li class="rk p${i+1} ${r.id===myId?'mine':''}" data-prof="${esc(r.id)}"><span class="pos">${i<3?['♛','2º','3º'][i]:(i+1)+'º'}</span><span class="ini" style="background:${avBg(r.name)}">${esc(r.name.charAt(0).toUpperCase())}<span class="lv">${r.lvl}</span></span><span class="tx"><b>${esc(r.name)}</b><small>${r.w}V · ${r.l}D</small></span><span class="pts">${r.pts}<small>pontos</small></span></li>`).join(''):'<li class="empty">Ninguém jogou ainda. Seja o primeiro!</li>');
 setH('champs',rk.champs.length?'<p class="champ">Campeões: '+rk.champs.map(c=>esc(c.name)+' ('+esc(c.season.slice(5))+'/'+esc(c.season.slice(2,4))+')').join(' · ')+'</p>':'');
}
document.querySelectorAll('[data-rk]').forEach(b=>b.onclick=()=>{rkTab=b.dataset.rk;document.querySelectorAll('[data-rk]').forEach(x=>x.classList.toggle('on',x===b));rankUI()});
function meUI(){
 const logged=!!myId&&!!myProf;
 $('nf').hidden=logged;$('mecard').hidden=!logged;$('startcard').hidden=!logged;$('hero').style.display=logged?'none':'';
 if(!logged)return;
 const p=myProf,pos=lastLobby?lastLobby.rank.mes.findIndex(r=>r.id===p.id):-1;
 setH('mecard',`<div class="me-card"><span class="me-av" style="background:${avBg(p.name)}">${esc(p.name.charAt(0).toUpperCase())}<span class="lv">${p.lvl}</span></span><div><div class="me-top"><b>${esc(p.name)}</b><span class="chip gold">◉ ${p.coins}</span>${pos>=0?`<span class="chip rank">${pos+1}º no mês</span>`:''}<span class="chip">${p.selo} pts</span></div><div class="xpb"><i style="width:${(p.xp/p.need*100).toFixed(1)}%"></i></div><div class="xpt">Nível ${p.lvl} · ${p.xp}/${p.need} XP para o nível ${p.lvl+1}</div></div><div class="acts"><button class="o" data-prof="${esc(p.id)}">Meu perfil</button><button id="openshop">Lojinha</button><button id="logout">Trocar jogador</button></div></div>`);
}
$('mecard').addEventListener('click',async e=>{
 if(e.target.id==='openshop')openShop();
 if(e.target.id==='logout'){await post('/logout',{});myId=null;myProf=null;meUI();toast('Você saiu. Entre com outro nome.')}
});
document.addEventListener('click',e=>{const t=e.target.closest('[data-prof]');if(t&&!e.target.closest('button[data-inv]'))openProfile(t.dataset.prof)});
async function openProfile(id){
 let p=null;try{p=await (await fetch('/profile?id='+encodeURIComponent(id),{cache:'no-store'})).json()}catch(e){}
 if(!p||p.err){toast('Não consegui abrir o perfil');return}
 const pct=p.games?Math.round(p.wins/p.games*100):0,prec=p.shots?Math.round(p.pots/p.shots*100):0;
 $('pbox').innerHTML=`<div style="display:grid;justify-items:center;gap:8px"><span class="me-av" style="background:${avBg(p.name)}">${esc(p.name.charAt(0).toUpperCase())}<span class="lv">${p.lvl}</span></span><h2>${esc(p.name)}</h2>${p.titles.length?`<div class="titles">${p.titles.map(t=>`<span class="chip gold">♛ ${esc(t)}</span>`).join('')}</div>`:''}<div class="titles"><span class="chip">Nível ${p.lvl}</span><span class="chip">${p.selo} pts no mês</span><span class="chip">${p.elo} pts geral</span></div></div>
 <div class="stats"><div><b>${p.wins}</b><small>Vitórias</small></div><div><b>${p.losses}</b><small>Derrotas</small></div><div><b>${pct}%</b><small>Aproveit.</small></div><div><b>${p.games}</b><small>Partidas</small></div><div><b>${p.best}</b><small>Maior seq.</small></div><div><b>${p.pots}</b><small>Bolas</small></div><div><b>${prec}%</b><small>Acerto</small></div><div><b>${p.fouls}</b><small>Faltas</small></div></div>
 ${p.botw&&Object.keys(p.botw).length?`<p style="text-align:center">Contra robôs: ${[1,2,3,4].filter(k=>p.botw[k]).map(k=>['','Fácil','Médio','Difícil','Mestre'][k]+' '+p.botw[k]+'V').join(' · ')}</p>`:''}
 ${p.freg?`<p style="text-align:center">Freguês: <b>${esc(p.freg.name)}</b> (${p.freg.w} x ${p.freg.l})</p>`:''}
 <h3 style="margin:4px 0 0">Medalhas ${p.medals.length}/${Object.keys(MEDAL).length}</h3>
 <div class="medals">${Object.entries(MEDAL).map(([k,m])=>`<div class="md ${p.medals.includes(k)?'':'off'}"><i>${m[2]}</i><b>${m[0]}</b><small>${m[1]}</small></div>`).join('')}</div>
 <button id="pclose">Fechar</button>`;
 show('pmod',true);$('pclose').onclick=()=>show('pmod',false);
}
function openShop(){if(!myProf){toast('Entre primeiro');return}shopUI();show('shop',true)}
function shopUI(){
 const p=myProf;$('scoins').textContent=p.coins;
 $('shopg').innerHTML=SHOP.filter(i=>i.t===stTab).map(i=>{
  const has=p.inv.includes(i.id),eq=p.eq[i.t]===i.id,lock=p.lvl<i.lvl;
  const sw=i.t==='cue'?`<div class="sw cue" style="background:${cueCss(i.id)}"></div>`:`<div class="sw" style="background:${tableCss(i.id)};border:4px solid #2a2e36"></div>`;
  const bt=eq?'<button disabled>Em uso</button>':has?`<button data-eq="${i.id}">Usar</button>`:lock?`<button disabled>Nível ${i.lvl}</button>`:`<button class="o" data-buy="${i.id}" ${p.coins<i.price?'disabled':''}>◉ ${i.price}</button>`;
  return`<div class="it ${eq?'eq':''}">${sw}<b>${i.name}</b><small>${i.price?'◉ '+i.price+' · nível '+i.lvl:'Grátis'}</small>${bt}</div>`}).join('');
}
document.querySelectorAll('[data-st]').forEach(b=>b.onclick=()=>{stTab=b.dataset.st;document.querySelectorAll('[data-st]').forEach(x=>x.classList.toggle('on',x===b));shopUI()});
$('shopg').addEventListener('click',async e=>{
 const b=e.target.closest('[data-buy],[data-eq]');if(!b)return;b.disabled=true;
 const d=b.dataset.buy?await post('/buy',{item:b.dataset.buy}):await post('/equip',{item:b.dataset.eq});
 if(d.err){toast(d.err);shopUI();return}
 myProf=d.prof;if(myProf.eq.mesa!==myTable){myTable=myProf.eq.mesa;buildTable()}
 shopUI();meUI();toast(b.dataset.buy?'Comprado e equipado!':'Equipado!');
 if(d.medals&&d.medals.length)toast('Nova medalha: '+MEDAL[d.medals[0]][0]+' (+100 moedas)');
});
$('shopx').onclick=()=>show('shop',false);
/* menu iniciar jogo */
let botLvl=2;
const step=id=>{for(const s of['pst1','pstOn','pstBot'])$(s).hidden=s!==id};
function openPlay(){if(!myId){toast('Entre com seu nome e PIN primeiro');return}unlock();step('pst1');playUI();show('play',true)}
$('startbtn').onclick=openPlay;
$('playx').onclick=()=>show('play',false);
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
$('ulist').addEventListener('click',async e=>{const b=e.target.closest('[data-inv]');if(!b)return;unlock();b.disabled=true;b.textContent='Chamando...';const d=await post('/invite',{to:b.dataset.inv});toast(d.err||'Convite enviado! Esperando resposta...')});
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
 if(t-lastTimer>100){lastTimer=t;timer()}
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
const MOVE=['app','ov','menu','toast'];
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
