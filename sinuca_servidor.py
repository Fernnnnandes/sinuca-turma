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
        return {k: json.loads(v) for k, v in self.run("SELECT k, v FROM sinuca_kv WHERE k NOT LIKE 'bk:%'")}

    # ---- backups (guardados à parte, não são carregados na partida) ----
    def bk_dir(self):
        d = os.path.join(os.path.dirname(self.file), "backups")
        os.makedirs(d, exist_ok=True)
        return d

    def bk_put(self, k, obj):
        if self.file:
            with open(os.path.join(self.bk_dir(), k.replace(":", "_") + ".json"), "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False)
            return
        self.run("INSERT INTO sinuca_kv (k, v) VALUES (:k, :v) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
                 k=k, v=json.dumps(obj, ensure_ascii=False))

    def bk_list(self):
        if self.file:
            return sorted(f[:-5].replace("_", ":", 1) for f in os.listdir(self.bk_dir()) if f.startswith("bk_"))
        return sorted(r[0] for r in self.run("SELECT k FROM sinuca_kv WHERE k LIKE 'bk:%'"))

    def bk_get(self, k):
        if self.file:
            fn = os.path.join(self.bk_dir(), k.replace(":", "_") + ".json")
            if not os.path.exists(fn):
                return None
            with open(fn, encoding="utf-8") as f:
                return json.load(f)
        rows = self.run("SELECT v FROM sinuca_kv WHERE k = :k", k=k)
        return json.loads(rows[0][0]) if rows else None

    def bk_del(self, k):
        if self.file:
            fn = os.path.join(self.bk_dir(), k.replace(":", "_") + ".json")
            if os.path.exists(fn):
                os.remove(fn)
            return
        self.run("DELETE FROM sinuca_kv WHERE k = :k", k=k)

    def save(self, items, everything):
        if self.file:
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(everything, f, ensure_ascii=False)
            os.replace(tmp, self.file)
            return
        for k, v in items.items():
            if v is None:
                self.run("DELETE FROM sinuca_kv WHERE k = :k", k=k)
                continue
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
        elif k.startswith("p:"):
            items[k] = json.loads(json.dumps(profiles[k[2:]])) if k[2:] in profiles else None
    everything = None
    if store.file:
        everything = {"meta": meta, **{"p:" + p: v for p, v in profiles.items()}}
        everything = json.loads(json.dumps(everything))
    dirty.clear()
    return items, everything


def saver():
    while True:
        time.sleep(2)
        try:
            auto_backup()
        except Exception as e:
            print("Erro no backup automático:", e, flush=True)
        with lock:
            try:
                camp_tick()
            except Exception as e:
                print("Erro no campeonato:", e, flush=True)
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
         "botw": p.get("botw", {}), "pk": pk_ensure(p), "tr": tr_ensure(p), "av": av_of(p)}
    if p["vs"]:
        fid, rec = max(p["vs"].items(), key=lambda kv: kv[1][0] - kv[1][1])
        if fid in profiles and rec[0] > rec[1]:
            o["freg"] = {"name": profiles[fid]["name"], "w": rec[0], "l": rec[1]}
    if full:
        o["prefs"] = p.get("prefs", {"dicas": True})
        o["daily"] = daily_view(p)
        o["camps"] = p.get("camps", 0)
        o["coins"] = p["coins"]
        o["inv"] = p["inv"]
    o["hist"] = p.get("hist", [])[:12]
    o["rival"] = rival_of(p)
    return o


def ranking():
    ps = list(profiles.values())
    for p in ps:
        ensure_season(p)
    mes = sorted([p for p in ps if p["season"]["games"] > 0], key=lambda p: (-p["season"]["elo"], -p["season"]["wins"]))
    geral = sorted([p for p in ps if p["games"] > 0], key=lambda p: (-p["elo"], -p["wins"]))
    row = lambda p, m: {"id": p["id"], "name": p["name"], "lvl": level_of(p["xp"])[0], "av": av_of(p),
                        "pts": p["season"]["elo"] if m else p["elo"],
                        "w": p["season"]["wins"] if m else p["wins"], "l": p["season"]["losses"] if m else p["losses"]}
    for p in ps:
        pk_ensure(p)
    pmes = sorted([p for p in ps if p["pk"]["season"]["games"] > 0], key=lambda p: (-p["pk"]["season"]["elo"], -p["pk"]["season"]["wins"]))
    pger = sorted([p for p in ps if p["pk"]["games"] > 0], key=lambda p: (-p["pk"]["elo"], -p["pk"]["wins"]))
    prow = lambda p, m: {"id": p["id"], "name": p["name"], "lvl": level_of(p["xp"])[0], "av": av_of(p),
                         "pts": p["pk"]["season"]["elo"] if m else p["pk"]["elo"],
                         "w": p["pk"]["season"]["wins"] if m else p["pk"]["wins"],
                         "l": (p["pk"]["season"]["games"] - p["pk"]["season"]["wins"]) if m else (p["pk"]["games"] - p["pk"]["wins"])}
    for p in ps:
        tr_ensure(p)
    tmes = sorted([p for p in ps if p["tr"]["season"]["games"] > 0], key=lambda p: (-p["tr"]["season"]["elo"], -p["tr"]["season"]["wins"]))
    tger = sorted([p for p in ps if p["tr"]["games"] > 0], key=lambda p: (-p["tr"]["elo"], -p["tr"]["wins"]))
    trow = lambda p, m: {"id": p["id"], "name": p["name"], "lvl": level_of(p["xp"])[0], "av": av_of(p),
                         "pts": p["tr"]["season"]["elo"] if m else p["tr"]["elo"],
                         "w": p["tr"]["season"]["wins"] if m else p["tr"]["wins"],
                         "l": (p["tr"]["season"]["games"] - p["tr"]["season"]["wins"]) if m else (p["tr"]["games"] - p["tr"]["wins"])}
    return {"tr_mes": [trow(p, 1) for p in tmes[:30]], "tr_geral": [trow(p, 0) for p in tger[:30]],
            "mes": [row(p, 1) for p in mes[:30]], "geral": [row(p, 0) for p in geral[:30]],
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
                      "pid": p["id"], "av": av_of(p)} if p else None)
    return {"v": r["v"], "seats": seats, "game": r["game"], "last": r.get("last")}


def lobby():
    t0 = now()
    us = []
    for tok, u in users.items():
        p = profiles.get(u["pid"])
        if p and t0 - u["seen"] < ONLINE and not any(x["id"] == p["id"] for x in us):
            st = "livre" if not u["room"] else ("jogando" if u["seat"] >= 0 else "assistindo")
            us.append({"id": p["id"], "name": p["name"], "st": st, "lvl": level_of(p["xp"])[0], "room": u["room"] if u["room"] in rooms else None, "av": av_of(p)})
    us.sort(key=lambda x: x["name"].lower())
    rs = []
    for rid, r in rooms.items():
        w = sum(1 for u in users.values() if u["room"] == rid and u["seat"] < 0)
        if r.get("kind") == "poker":
            rs.append({"id": rid, "poker": True, "names": [p["name"] for p in r["ps"] if p], "phase": r["phase"], "watch": w})
        elif r.get("kind") == "truco":
            rs.append({"id": rid, "truco": True, "names": [p["name"] for p in r["ps"] if p], "phase": r["phase"], "watch": w,
                       "score": r["score"], "mode": r["mode"]})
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
    if r.get("kind") in ("poker", "truco"):
        (tr_leave if r["kind"] == "truco" else pk_leave)(r, tok)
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
            p["last"] = now()
            touch(p)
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
        ch_event(h, "pool_games")
        add_hist(h, "pool", "V" if won else "D", "vs " + BOTS[lvl][0], None)
        ch_event(h, "pool_pots", tr["pots"][hs])
        if won:
            ch_event(h, "pool_win")
            ch_event(h, "any_win2")
            if lvl >= 3:
                ch_event(h, "pool_bot3")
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
        ch_event(p, "pool_games")
        ch_event(p, "pool_pots", tr["pots"][i])
        ch_event(p, "any_online")
        if won:
            ch_event(p, "pool_win")
            ch_event(p, "any_win2")
    feed("%s venceu %s (+%d pts)" % (pw["name"], pl["name"], ch["d"]))
    is_camp = camp_on_result(pw, pl)
    add_hist(pw, "pool", "V", "vs " + pl["name"], ch["d"])
    add_hist(pl, "pool", "D", "vs " + pw["name"], -ch["d"])
    add_vs(pw, pl, True)
    pos_depois = [x["id"] for x in ranking()["mes"]]
    if pw["id"] in pos_depois:
        nova = pos_depois.index(pw["id"]) + 1
        antiga = pos_antes.index(pw["id"]) + 1 if pw["id"] in pos_antes else 999
        if nova < antiga and nova <= 3:
            feed("%s subiu para %dº no ranking do mês" % (pw["name"], nova))
    r["last"] = {"id": secrets.token_hex(3), "w": w, "c": [ch.get(0), ch.get(1)], "camp": is_camp}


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
                        o["camp"] = camp_view(p["id"])
                    r = rooms.get(me["room"])
                    if r:
                        if v != r["v"]:
                            o["room"] = view(r, tok)
                        o["aim"] = r["aim"]
                        o["as"] = r["aseq"]
                    inv = invites.get(tok)
                    if inv:
                        o["invite"] = {"name": uname(inv["from"]), "left": max(0, int(30 - (now() - inv["at"]))), "game": inv.get("game", "pool"), "camp": inv.get("camp", 0)}
                    if tok in notes:
                        o["note"] = notes.pop(tok)
                if em_saguao or q.get("u") == ["1"]:
                    o["lobby"] = lobby()
                    o["lobby"]["chat"] = chat_list()
            return self.out(200, o)
        if extra_get(self, u):
            return
        self.out(404, {"err": "não encontrado"})

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        p_ = urlparse(self.path).path
        if n > (30_000_000 if p_ == "/adm/restore" else 1_000_000):
            return self.out(413, {"err": "grande demais"})
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.out(400, {"err": "json inválido"})
        if p_.startswith("/adm/"):
            return adm_route(self, p_, d)
        if p_ == "/push/msg":
            return push_msg_route(self, d)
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
                p["last"] = now()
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
            if p_.startswith("/push/"):
                return push_route(self, p_, d, tok, me, p)
            if p_ == "/chat":
                return chat_route(self, d, p)
            if p_.startswith("/camp/"):
                return camp_route(self, p_, d, tok, me, p)

            # ---- loja ----
            if p_ == "/buy":
                it = SHOPMAP.get(d.get("item"))
                if not it:
                    return self.out(404, {"err": "Item não existe"})
                if it["id"] in p["inv"]:
                    return self.out(409, {"err": "Você já tem esse item"})
                if it["price"] <= 0:
                    return self.out(409, {"err": "Esse é grátis: é só usar"})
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
                if not it or (it["id"] not in p["inv"] and it["price"] > 0):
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
                if minha and minha.get("kind") == "truco":
                    if minha["phase"] != "wait":
                        return self.out(409, {"err": "A partida já começou"})
                    if all(minha["ps"][k] and not minha["ps"][k]["bot"] for k in tr_seats(minha)):
                        return self.out(409, {"err": "A mesa está cheia"})
                    invites[alvo] = {"from": tok, "at": now(), "room": me["room"], "game": "truco"}
                    push_send([users[alvo]["pid"]], "Convite para o truco", "%s te chamou para uma mesa de truco!" % p["name"], "inv")
                    return self.out(200, {"ok": 1})
                if minha and minha.get("kind") == "poker":
                    if minha["phase"] != "wait":
                        return self.out(409, {"err": "A partida já começou"})
                    if all(minha["ps"]):
                        return self.out(409, {"err": "A mesa está cheia. Tire um robô para abrir lugar."})
                    invites[alvo] = {"from": tok, "at": now(), "room": me["room"], "game": "poker"}
                    push_send([users[alvo]["pid"]], "Convite para o poker", "%s te chamou para uma mesa de poker!" % p["name"], "inv")
                    return self.out(200, {"ok": 1})
                invites[alvo] = {"from": tok, "at": now()}
                push_send([users[alvo]["pid"]], "Convite para a sinuca", "%s te chamou para uma partida de sinuca!" % p["name"], "inv")
                return self.out(200, {"ok": 1})
            if p_ == "/answer":
                inv = invites.pop(tok, None)
                if not inv:
                    return self.out(409, {"err": "O convite expirou"})
                de = inv["from"]
                if not d.get("ok"):
                    notes[de] = "%s recusou o convite." % p["name"]
                    return self.out(200, {"ok": 1})
                if inv.get("room") and rooms.get(inv["room"], {}).get("kind") == "truco":
                    r = rooms.get(inv["room"])
                    if r["phase"] != "wait":
                        return self.out(409, {"err": "Essa mesa já começou ou acabou"})
                    free = [k for k in tr_seats(r) if not r["ps"][k]] or [k for k in tr_seats(r) if r["ps"][k]["bot"]]
                    if not free:
                        return self.out(409, {"err": "A mesa encheu"})
                    leave(tok)
                    tr_seat_player(r, free[0], tok=tok)
                    me.update(room=inv["room"], seat=free[0])
                    r["v"] += 1
                    notes[de] = "%s entrou na mesa de truco!" % p["name"]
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

            if p_.startswith("/tr/"):
                return tr_route(self, p_, d, tok, me, p)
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
                g["msg"] = "Tempo esgotado! Bola na mão para %s." % (uname(r["seats"][o_]) if r["seats"][o_] else (BOTS[r["bot"]["lvl"]][0] if r.get("bot") and r["bot"]["seat"] == o_ else "o adversário"))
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
    if r["hand"] > 0 and r.get("hist") is not None:
        r["prev"] = {"hand": r["hand"], "acts": r["hist"], "board": r["board"][:], "result": r["result"],
                     "all": {str(k): q["cards"][:] for k, q in enumerate(r["ps"]) if q and q["cards"]},
                     "shown": [k for k, q in enumerate(r["ps"]) if q and q.get("show") and not q["folded"]]}
    r["hist"] = []
    r["hand"] += 1
    lvl = min(len(BLINDS) - 1, (r["hand"] - 1) // (3 if r.get("prize") else HANDS_PER_LEVEL))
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
        if not p["bot"]:
            ch_event(profiles.get(p["pid"]), "pk_hands")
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
        ganhou = set()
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
                if i not in ganhou and not r["ps"][i]["bot"]:
                    ganhou.add(i)
                    q = profiles.get(r["ps"][i]["pid"])
                    ch_event(q, "pk_hands")
                    if best[0] >= 2:
                        ch_event(q, "pk_pair")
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
        ch_event(prof, "pk_games")
        add_hist(prof, "poker", "%dº" % p["place"], "%d na mesa" % n, d if r["ranked"] else None)
        if r["ranked"]:
            ch_event(prof, "any_online")
        if won:
            ch_event(prof, "any_win2")
        if n >= 4 and p["place"] <= 3:
            ch_event(prof, "pk_top3")
        out["c"][str(i)] = {"xp": xp, "coins": coins, "pts": d, "total": pk["season"]["elo"], "place": p["place"],
                            "medals": medals_now.get(str(i), []), "lvl": lvl1, "up": lvl1 > lvl0, "treino": not r["ranked"]}
    for a in range(len(humans)):
        for b in range(a + 1, len(humans)):
            (ia, pa), (ib, pb) = humans[a], humans[b]
            add_vs(profiles.get(pa["pid"]), profiles.get(pb["pid"]), pa["place"] < pb["place"])
    torneio_pay(r, out, humans)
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
    r.setdefault("hist", []).append({"st": len(r["board"]), "s": i, "t": p["last"]})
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
            tr_tick()


def pk_prev_view(r, me_i):
    pv = r.get("prev")
    if not pv:
        return None
    cards = {k: c for k, c in pv["all"].items() if int(k) in pv["shown"] or int(k) == me_i}
    return {"hand": pv["hand"], "acts": pv["acts"], "board": pv["board"], "result": pv["result"], "cards": cards}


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
                      "pid": p["pid"], "av": av_of(profiles.get(p["pid"])) if not p["bot"] else None,
                      "say": p["say"] if p.get("say") and now() - p["say"]["t"] < 4 else None})
    o = {"v": r["v"], "kind": "poker", "phase": r["phase"], "seats": seats, "me": me_i, "host": r["seats"].index(r["host"]) if r["host"] in r["seats"] else -1,
         "board": r["board"], "turn": r["turn"], "deadline": r["deadline"], "cur_bet": r["cur_bet"], "min_raise": r["min_raise"],
         "dealer": r["dealer"], "sb": r.get("sb"), "bb": r.get("bb"), "blinds": r["blinds"], "hand": r["hand"],
         "pot": sum(p["total"] for p in r["ps"] if p), "result": r["result"], "ranked": r["ranked"], "msg": r["msg"],
         "last": r["last"], "turn_secs": PK_TURN, "torneio": bool(r.get("torneio")), "prize": r.get("prize", 0),
         "fee": TORNEIO_FEE, "tbonus": TORNEIO_BONUS, "prev": pk_prev_view(r, me_i)}
    return o


def view(r, tok):
    if r.get("kind") == "truco":
        return tr_view(r, tok)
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
        r.pop("prize", None)
        if r.get("torneio"):
            err = torneio_start(r)
            if err:
                return self.out(409, {"err": err})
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
    elif p_ == "/pk/torneio":
        if not is_host or r["phase"] not in ("wait", "over"):
            return self.out(403, {"err": "Só quem criou a mesa escolhe isso"})
        r["torneio"] = bool(d.get("on"))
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


# =====================================================================
#  ADMIN, BACKUP, APP (PWA) E AVISOS NO CELULAR
# =====================================================================
import base64, urllib.request

ADMIN_PIN = os.environ.get("ADMIN_PIN", "").strip()
adm_fails = [0, 0.0]
BK_EVERY = 7 * 86400
BK_KEEP = 4


def full_dump():
    return json.loads(json.dumps({"meta": meta, "profiles": profiles, "ver": 1, "t": now()}))


def make_backup(tag="auto"):
    with lock:
        data = full_dump()
        meta["bk_at"] = now()
        dirty.add("meta")
    k = "bk:" + datetime.now(BR).strftime("%Y-%m-%d_%H%M%S") + ("" if tag == "auto" else "_" + tag)
    store.bk_put(k, data)
    autos = [x for x in store.bk_list() if x.count("_") == 1]
    for old in autos[:-BK_KEEP]:
        store.bk_del(old)
    return k


def auto_backup():
    if store and now() - meta.get("bk_at", 0) > BK_EVERY and profiles:
        make_backup()


def kick_pid(pid, msg=None):
    for t in [t for t, u in users.items() if u["pid"] == pid]:
        leave(t)
        invites.pop(t, None)
        users.pop(t, None)


def adm_list():
    t0 = now()
    seen = {}
    for t, u in users.items():
        seen[u["pid"]] = max(seen.get(u["pid"], 0), u["seen"])
    ps = []
    for p in profiles.values():
        pk = p.get("pk") or {}
        ps.append({"id": p["id"], "name": p["name"], "lvl": level_of(p["xp"])[0], "elo": p["elo"],
                   "pk": pk.get("elo", 1000), "coins": p["coins"], "games": p["games"] + pk.get("games", 0),
                   "created": p.get("created", 0), "last": p.get("last", 0) or seen.get(p["id"], 0),
                   "on": t0 - seen.get(p["id"], 0) < ONLINE, "push": len(p.get("push") or [])})
    ps.sort(key=lambda x: x["name"].lower())
    rs = []
    for rid, r in rooms.items():
        if r.get("kind") == "poker":
            rs.append({"id": rid, "game": "Poker", "names": [x["name"] for x in r["ps"] if x], "phase": r["phase"]})
        else:
            rs.append({"id": rid, "game": "Sinuca", "names": [BOTS[r["bot"]["lvl"]][0] if r.get("bot") and r["bot"]["seat"] == i else (uname(t) if t else "(vago)") for i, t in enumerate(r["seats"])], "phase": ""})
    return {"players": ps, "rooms": rs, "bk_at": meta.get("bk_at", 0), "season": season_label(meta["season"]),
            "db": "Postgres (Neon)" if DB_URL else "arquivo local", "push": PUSH_OK, "camp": adm_camp_view()}


def adm_camp_view():
    c = camp()
    nm = lambda x: profiles[x]["name"] if x in profiles else "—"
    o = {"state": c["state"], "n": len(c["insc"]), "names": [nm(x) for x in c["insc"]], "close": c["close"], "deadline": c["deadline"], "msg": c.get("msg", "")}
    if c["state"] == "jogo":
        o["rname"] = camp_round_name(c)
        o["pend"] = [{"a": m["a"], "an": nm(m["a"]), "b": m["b"], "bn": nm(m["b"])} for m in c["rounds"][c["r"]] if m["w"] is None and m["b"]]
    if c["state"] == "fim":
        o["champ"] = nm(c["champ"])
    return o


def adm_route(self, p_, d):
    if not ADMIN_PIN:
        return self.out(200, {"err": "O painel está desligado. No Render, crie a variável ADMIN_PIN com uma senha."})
    if adm_fails[0] >= 5 and now() - adm_fails[1] < 300:
        return self.out(200, {"err": "Muitas tentativas erradas. Espere 5 minutos."})
    if not secrets.compare_digest(str(self.headers.get("X-A", "")), ADMIN_PIN):
        if now() - adm_fails[1] > 300:
            adm_fails[0] = 0
        adm_fails[0] += 1
        adm_fails[1] = now()
        return self.out(200, {"err": "Senha do admin errada", "auth": 0})
    adm_fails[0] = 0
    if p_ == "/adm/backup":
        k = make_backup("manual")
        return self.out(200, {"ok": 1, "msg": "Backup feito: " + k[3:]})
    if p_ == "/adm/backups":
        return self.out(200, {"ok": 1, "list": store.bk_list()[::-1]})
    if p_ == "/adm/bkget":
        data = store.bk_get(str(d.get("k", "")))
        return self.out(200, {"ok": 1, "data": data} if data else {"err": "Backup não encontrado"})
    if p_ == "/adm/restore":
        data = d.get("data")
        if str(d.get("k", "")).startswith("bk:"):
            data = store.bk_get(d["k"])
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict) or not isinstance(data.get("meta"), dict):
            return self.out(200, {"err": "Arquivo de backup inválido"})
        for v in data["profiles"].values():
            if not isinstance(v, dict) or not {"id", "name", "pin", "xp", "elo"} <= set(v):
                return self.out(200, {"err": "Arquivo de backup inválido (perfil com defeito)"})
        make_backup("antes-de-restaurar")
        with lock:
            for t in list(users):
                leave(t)
            users.clear()
            invites.clear()
            for pid in profiles:
                dirty.add("p:" + pid)
            profiles.clear()
            for pid, v in data["profiles"].items():
                profiles[v["id"]] = v
                dirty.add("p:" + v["id"])
            meta.clear()
            meta.update({"season": "", "feed": [], "champs": []})
            meta.update(data["meta"])
            meta["bk_at"] = now()
            dirty.add("meta")
            LV[0] += 1
            cond.notify_all()
        return self.out(200, {"ok": 1, "msg": "Dados restaurados: %d jogadores" % len(data["profiles"])})
    with lock:
        LV[0] += 1
        cond.notify_all()
        if p_.startswith("/adm/camp_"):
            res = adm_camp(self, p_, d)
            if res is not None:
                return res
        if p_ == "/adm/list":
            return self.out(200, adm_list())
        if p_ == "/adm/chat_clear":
            meta["chat"] = []
            dirty.add("meta")
            return self.out(200, {"ok": 1, "msg": "Papo da turma limpo"})
        if p_ == "/adm/export":
            return self.out(200, {"ok": 1, "data": full_dump()})
        p = profiles.get(str(d.get("id", "")))
        if p_ == "/adm/pin":
            pin = str(d.get("pin", ""))
            if not p:
                return self.out(200, {"err": "Jogador não encontrado"})
            if not (pin.isdigit() and len(pin) == 4):
                return self.out(200, {"err": "O PIN tem que ter 4 números"})
            p["pin"] = hpin(p["id"], pin)
            p["tokens"] = []
            kick_pid(p["id"])
            fails.pop(p["name"].lower(), None)
            touch(p)
            return self.out(200, {"ok": 1, "msg": "PIN de %s trocado. Ele entra de novo com o PIN novo." % p["name"]})
        if p_ == "/adm/coins":
            try:
                n = int(d.get("n"))
            except (TypeError, ValueError):
                return self.out(200, {"err": "Quantidade inválida"})
            if not p or abs(n) > 100000:
                return self.out(200, {"err": "Jogador não encontrado"})
            p["coins"] = max(0, p["coins"] + n)
            touch(p)
            if n > 0:
                for t, u in users.items():
                    if u["pid"] == p["id"]:
                        notes[t] = "Você ganhou %d moedas de presente!" % n
                feed("%s ganhou %d moedas de presente" % (p["name"], n))
            return self.out(200, {"ok": 1, "msg": "%s agora tem %d moedas" % (p["name"], p["coins"])})
        if p_ == "/adm/rename":
            nome = " ".join(str(d.get("name") or "").split())[:16]
            if not p or not nome:
                return self.out(200, {"err": "Nome inválido"})
            if any(x["name"].lower() == nome.lower() and x["id"] != p["id"] for x in profiles.values()):
                return self.out(200, {"err": "Já existe alguém com esse nome"})
            p["name"] = nome
            touch(p)
            return self.out(200, {"ok": 1, "msg": "Nome trocado para " + nome})
        if p_ == "/adm/del":
            if not p:
                return self.out(200, {"err": "Jogador não encontrado"})
            kick_pid(p["id"])
            profiles.pop(p["id"], None)
            dirty.add("p:" + p["id"])
            return self.out(200, {"ok": 1, "msg": "%s foi excluído" % p["name"]})
        if p_ == "/adm/close":
            rid = str(d.get("rid", ""))
            r = rooms.get(rid)
            if not r:
                return self.out(200, {"err": "Mesa não encontrada"})
            for t, u in users.items():
                if u["room"] == rid:
                    u["room"] = None
                    u["seat"] = -1
                    notes[t] = "A mesa foi encerrada pelo admin."
            rooms.pop(rid, None)
            return self.out(200, {"ok": 1, "msg": "Mesa encerrada"})
    return self.out(200, {"err": "ação desconhecida"})


# ---------------- avisos no celular (Web Push sem conteúdo + busca da mensagem) ----------------
try:
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    PUSH_OK = True
except Exception:
    PUSH_OK = False
_vapid = {}
push_box = {}      # endpoint -> lista de mensagens
call_at = {}       # pid -> último "chamar a turma"


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def vapid():
    if not PUSH_OK:
        return None
    if not _vapid:
        raw = meta.get("vapid")
        if raw:
            key = serialization.load_pem_private_key(raw.encode(), None)
        else:
            key = ec.generate_private_key(ec.SECP256R1())
            meta["vapid"] = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()).decode()
            dirty.add("meta")
        _vapid["key"] = key
        _vapid["pub"] = b64u(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    return _vapid


def vapid_jwt(aud):
    v = vapid()
    h = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    c = b64u(json.dumps({"aud": aud, "exp": int(now()) + 12 * 3600, "sub": "mailto:jogos@turma.app"}).encode())
    sig = v["key"].sign((h + "." + c).encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(sig)
    return h + "." + c + "." + b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def push_post(ep):
    u = urlparse(ep)
    req = urllib.request.Request(ep, data=b"", method="POST", headers={
        "TTL": "600", "Urgency": "high", "Content-Length": "0",
        "Authorization": "vapid t=%s, k=%s" % (vapid_jwt(u.scheme + "://" + u.netloc), vapid()["pub"])})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def push_send(pids, title, body, tag="call"):
    """Guarda a mensagem e acorda o celular de cada jogador (fora do lock a parte de rede)."""
    if not PUSH_OK:
        return
    alvos = []
    for pid in pids:
        p = profiles.get(pid)
        for sub in (p or {}).get("push") or []:
            box = push_box.setdefault(sub, [])
            box.append({"title": title, "body": body, "tag": tag, "t": now()})
            del box[:-3]
            alvos.append((pid, sub))
    if not alvos:
        return

    def run():
        for pid, ep in alvos:
            st = push_post(ep)
            if st in (404, 410):
                with lock:
                    p = profiles.get(pid)
                    if p and ep in (p.get("push") or []):
                        p["push"].remove(ep)
                        touch(p)
    threading.Thread(target=run, daemon=True).start()


def push_msg_route(self, d):
    ep = str(d.get("ep", ""))
    with lock:
        box = push_box.pop(ep, [])
    box = [m for m in box if now() - m["t"] < 900]
    return self.out(200, {"msgs": box})


def push_route(self, p_, d, tok, me, p):
    if p_ == "/push/key":
        v = vapid()
        return self.out(200, {"key": v["pub"]} if v else {"err": "Avisos indisponíveis neste servidor"})
    if p_ == "/push/sub":
        ep = str(d.get("ep", ""))
        if not ep.startswith("https://") or len(ep) > 600:
            return self.out(200, {"err": "Inscrição inválida"})
        for x in profiles.values():
            if x["id"] != p["id"] and ep in (x.get("push") or []):
                x["push"].remove(ep)
                touch(x)
        lst = [e for e in (p.get("push") or []) if e != ep]
        p["push"] = (lst + [ep])[-4:]
        touch(p)
        return self.out(200, {"ok": 1})
    if p_ == "/push/unsub":
        ep = str(d.get("ep", ""))
        p["push"] = [e for e in (p.get("push") or []) if e != ep]
        touch(p)
        return self.out(200, {"ok": 1})
    if p_ == "/push/call":
        jogo = d.get("game") if d.get("game") in ("poker", "truco") else "sinuca"
        if now() - call_at.get(p["id"], 0) < 600:
            falta = int((600 - (now() - call_at[p["id"]])) / 60) + 1
            return self.out(200, {"err": "Você já chamou a turma. Espere %d min para chamar de novo." % falta})
        on = {u["pid"] for t, u in users.items() if is_on(t)}
        alvos = [x["id"] for x in profiles.values() if x["id"] != p["id"] and x.get("push") and x["id"] not in on]
        if not alvos:
            return self.out(200, {"err": "Ninguém fora do jogo ativou os avisos ainda."})
        call_at[p["id"]] = now()
        push_send(alvos, "Bora jogar %s?" % jogo, "%s está chamando a turma! Toque para entrar." % p["name"])
        feed("%s chamou a turma para jogar %s" % (p["name"], jogo))
        return self.out(200, {"ok": 1, "msg": "Chamado enviado para %d pessoa%s" % (len(alvos), "" if len(alvos) == 1 else "s")})
    return self.out(404, {"err": "não encontrado"})


# ---------------- arquivos do app (PWA) ----------------
MANIFEST = {
    "name": "Jogos da Turma", "short_name": "Jogos", "start_url": "/", "scope": "/", "display": "standalone",
    "orientation": "any", "background_color": "#0d0f14", "theme_color": "#0d0f14", "lang": "pt-BR",
    "description": "Sinuca e poker com a turma, sem propaganda.",
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
              {"src": "/icon-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]}

SW_JS = r"""
const V='jt-v1';
self.addEventListener('install',e=>{self.skipWaiting()});
self.addEventListener('activate',e=>{e.waitUntil(self.clients.claim())});
self.addEventListener('fetch',e=>{
 const u=new URL(e.request.url);
 if(e.request.method!=='GET'||u.origin!==location.origin)return;
 if(u.pathname==='/'){e.respondWith(fetch(e.request).then(r=>{const c=r.clone();caches.open(V).then(x=>x.put('/',c));return r}).catch(()=>caches.match('/').then(r=>r||new Response('<meta charset=utf-8><body style="background:#0d0f14;color:#fff;font:16px system-ui;padding:40px;text-align:center"><h2>Sem internet</h2><p>Conecte-se e tente de novo.</p>',{headers:{'Content-Type':'text/html'}}))))}
});
self.addEventListener('push',e=>{e.waitUntil((async()=>{
 const sub=await self.registration.pushManager.getSubscription();
 let msgs=[];try{const r=await fetch('/push/msg',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ep:sub?sub.endpoint:''})});msgs=(await r.json()).msgs||[]}catch(x){}
 const cl=await self.clients.matchAll({type:'window',includeUncontrolled:true});
 const visivel=cl.some(c=>c.visibilityState==='visible');
 if(!msgs.length)msgs=[{title:'Jogos da Turma',body:'Tem gente chamando para jogar!',tag:'call'}];
 if(visivel&&msgs.every(m=>m.tag==='inv'))return;
 for(const m of msgs.slice(-2))await self.registration.showNotification(m.title,{body:m.body,tag:m.tag,icon:'/icon-192.png',badge:'/icon-192.png',renotify:true,vibrate:[120,60,120],data:{url:'/'}});
})())});
self.addEventListener('notificationclick',e=>{e.notification.close();e.waitUntil((async()=>{
 const cl=await self.clients.matchAll({type:'window',includeUncontrolled:true});
 for(const c of cl){if('focus' in c)return c.focus()}
 return self.clients.openWindow('/');
})())});
"""


def extra_get(self, u):
    pth = u.path
    if pth == "/admin":
        self.out(200, ADMIN_PAGE.encode("utf-8"), "text/html")
        return True
    if pth == "/manifest.json":
        self.out(200, json.dumps(MANIFEST, ensure_ascii=False).encode("utf-8"), "application/manifest+json")
        return True
    if pth == "/sw.js":
        b = SW_JS.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Service-Worker-Allowed", "/")
        self.end_headers()
        self.wfile.write(b)
        return True
    if pth in ICONS:
        b = base64.b64decode(ICONS[pth])
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "public, max-age=604800")
        self.end_headers()
        self.wfile.write(b)
        return True
    return False


# =====================================================================
#  COMPETIÇÃO: DESAFIOS DO DIA, CAMPEONATO DA SEMANA E TORNEIO DE POKER
# =====================================================================
import random as _rnd

MEDALS.update({
    "camp": ("Campeão da semana", "Ganhou o campeonato semanal de sinuca"),
    "pk_torneio": ("Rei do torneio", "Ganhou um torneio de poker"),
    "desafios": ("Disciplinado", "Completou os 3 desafios de um dia"),
})

# ---------------- desafios do dia ----------------
DESAFIOS = {
    # chave: (texto, meta, moedas, xp, grupo)
    "pool_games": ("Jogue 2 partidas de sinuca", 2, 40, 20, "pool"),
    "pool_win": ("Vença 1 partida de sinuca", 1, 60, 30, "pool"),
    "pool_bot3": ("Vença o Robô Difícil ou Mestre na sinuca", 1, 80, 40, "pool"),
    "pool_pots": ("Encaçape 10 bolas suas", 10, 50, 25, "pool"),
    "pk_games": ("Jogue 1 mesa de poker até o fim", 1, 40, 20, "pk"),
    "pk_hands": ("Ganhe 5 mãos no poker", 5, 50, 25, "pk"),
    "pk_pair": ("Ganhe uma mão no showdown com dois pares ou melhor", 1, 60, 30, "pk"),
    "pk_top3": ("Fique entre os 3 primeiros numa mesa de poker com 4 ou mais", 1, 60, 30, "pk"),
    "any_online": ("Jogue 1 partida contra alguém da turma", 1, 70, 35, "any"),
    "any_win2": ("Vença 2 partidas (sinuca ou poker)", 2, 70, 35, "any"),
}
DESAFIO_BONUS = 50


def today_br():
    return datetime.now(BR).strftime("%Y-%m-%d")


def daily_of(p):
    d = p.get("daily")
    hoje = today_br()
    if not d or d.get("d") != hoje:
        rng = _rnd.Random(hoje + p["id"])
        grupos = rng.sample(["pool", "pk", "tr"], 2) + ["any"]
        ks = [rng.choice(sorted(k for k, v in DESAFIOS.items() if v[4] == g)) for g in grupos]
        d = p["daily"] = {"d": hoje, "ks": ks, "prog": {k: 0 for k in ks}, "done": [], "bonus": False}
        touch(p)
    return d


def daily_view(p):
    d = daily_of(p)
    return {"d": d["d"], "bonus": d["bonus"], "extra": DESAFIO_BONUS,
            "list": [{"k": k, "txt": DESAFIOS[k][0], "goal": DESAFIOS[k][1], "n": min(d["prog"].get(k, 0), DESAFIOS[k][1]),
                      "coins": DESAFIOS[k][2], "done": k in d["done"]} for k in d["ks"]]}


def tell(pid, txt):
    for t, u in users.items():
        if u["pid"] == pid:
            notes[t] = (notes[t] + " · " + txt) if notes.get(t) else txt


def ch_event(p, key, n=1):
    """Soma progresso num desafio do dia; paga quando completa."""
    if not p or n <= 0:
        return
    d = daily_of(p)
    if key not in d["ks"] or key in d["done"]:
        return
    d["prog"][key] = d["prog"].get(key, 0) + n
    txt, goal, coins, xp, _ = DESAFIOS[key]
    if d["prog"][key] >= goal:
        d["done"].append(key)
        p["coins"] += coins
        p["xp"] += xp
        msg = "Desafio concluído: %s (+%d moedas)" % (txt, coins)
        if len(d["done"]) == len(d["ks"]) and not d["bonus"]:
            d["bonus"] = True
            p["coins"] += DESAFIO_BONUS
            give_medal(p, "desafios", [])
            msg += " · Todos os desafios de hoje! +%d de bônus" % DESAFIO_BONUS
            feed("%s completou os desafios do dia" % p["name"])
        tell(p["id"], msg)
    touch(p)


# ---------------- campeonato da semana (sinuca) ----------------
#  Inscrições: segunda 00h até quarta 12h. Jogos: até sexta 18h.
CAMP_PRIZE = {1: 500, 2: 200, 3: 80}
CAMP_MIN = 3


def week_start(t=None):
    d = datetime.fromtimestamp(t if t is not None else now(), BR)
    d = d.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=d.weekday())
    return d


def camp_times(ws):
    close = ws + timedelta(days=2, hours=12)       # quarta 12h
    end = ws + timedelta(days=4, hours=18)         # sexta 18h
    return close.timestamp(), end.timestamp()


def camp_new():
    ws = week_start()
    close, end = camp_times(ws)
    if now() > close - 12 * 3600:
        # aberto no meio da semana: inscrições até o próximo meio-dia com pelo menos 20h, jogos por 2 dias e meio
        d = datetime.now(BR).replace(hour=12, minute=0, second=0, microsecond=0)
        while d.timestamp() < now() + 20 * 3600:
            d += timedelta(days=1)
        close = d.timestamp()
        end = close + 54 * 3600
    return {"id": ws.strftime("%Y-%m-%d"), "state": "insc", "insc": [], "rounds": [], "r": 0,
            "close": close, "end": end, "deadline": close, "champ": None, "vice": None, "asks": {}, "msg": ""}


def camp():
    c = meta.get("camp")
    if not c or (c["id"] != week_start().strftime("%Y-%m-%d") and (c["state"] in ("fim", "cancel") or now() >= c["end"])):
        if c and c["state"] == "jogo":
            camp_finish(c, force=True)
        c = meta["camp"] = camp_new()
        dirty.add("meta")
    return c


def seed_order(n):
    """Posições de chaveamento clássico (1 x n, 2 x n-1 ...)."""
    o = [1]
    while len(o) < n:
        m = len(o) * 2 + 1
        o = [x for s in o for x in (s, m - s)]
    return o


def camp_start(c):
    ps = [pid for pid in c["insc"] if pid in profiles]
    if len(ps) < CAMP_MIN:
        c["state"] = "cancel"
        c["msg"] = "Campeonato cancelado: precisava de pelo menos %d inscritos." % CAMP_MIN
        feed("O campeonato da semana foi cancelado (poucos inscritos)")
        for pid in ps:
            tell(pid, c["msg"])
        dirty.add("meta")
        return
    for pid in ps:
        ensure_season(profiles[pid])
    ps.sort(key=lambda pid: -profiles[pid]["season"]["elo"])
    size = 1
    while size < len(ps):
        size *= 2
    order = seed_order(size)
    slots = [ps[s - 1] if s <= len(ps) else None for s in order]
    rnd = []
    for k in range(0, size, 2):
        a, b = slots[k], slots[k + 1]
        if a is None:
            a, b = b, a
        rnd.append({"a": a, "b": b, "w": a if b is None else None, "how": "folga" if b is None else ""})
    c["rounds"] = [rnd]
    c["r"] = 0
    c["state"] = "jogo"
    c["seeds"] = {pid: k + 1 for k, pid in enumerate(ps)}
    c["n_rounds"] = size.bit_length() - 1
    camp_set_deadline(c)
    feed("Começou o campeonato da semana com %d jogadores!" % len(ps))
    push_send(ps, "Campeonato começou!", "As chaves saíram. Veja quem é seu adversário e marque a partida.", "camp")
    for pid in ps:
        tell(pid, "O campeonato começou! Veja seu adversário na tela inicial.")
    camp_advance(c)
    dirty.add("meta")


def camp_set_deadline(c):
    left = c["n_rounds"] - c["r"]
    t0 = max(now(), c["close"])
    c["deadline"] = t0 + max(3600, (c["end"] - t0) / max(1, left))
    c["asks"] = {}


def camp_round_name(c, r=None):
    r = c["r"] if r is None else r
    left = c.get("n_rounds", 1) - r
    return {1: "Final", 2: "Semifinal", 3: "Quartas de final", 4: "Oitavas de final"}.get(left, "%dª rodada" % (r + 1))


def camp_advance(c):
    """Se a rodada atual acabou, monta a próxima (ou encerra)."""
    while c["state"] == "jogo":
        rnd = c["rounds"][c["r"]]
        if any(m["w"] is None for m in rnd):
            return
        ws = [m["w"] for m in rnd]
        if len(ws) == 1:
            return camp_finish(c)
        nxt = [{"a": ws[k], "b": ws[k + 1], "w": None, "how": ""} for k in range(0, len(ws), 2)]
        c["rounds"].append(nxt)
        c["r"] += 1
        camp_set_deadline(c)
        nome = camp_round_name(c)
        feed("Campeonato: começou a %s" % nome.lower() if nome != "Final" else "Campeonato: está definida a grande final!")
        for m in nxt:
            for pid, opp in ((m["a"], m["b"]), (m["b"], m["a"])):
                if pid in profiles and opp in profiles:
                    tell(pid, "Campeonato · %s: seu adversário é %s" % (nome, profiles[opp]["name"]))
        push_send([x for m in nxt for x in (m["a"], m["b"])], "Campeonato · " + nome, "Você avançou! Veja seu próximo adversário.", "camp")


def camp_finish(c, force=False):
    if c["state"] != "jogo":
        return
    if force:
        rnd = c["rounds"][c["r"]]
        for m in rnd:
            if m["w"] is None:
                camp_wo(c, m)
        while len(c["rounds"][c["r"]]) > 1:
            ws = [m["w"] for m in c["rounds"][c["r"]]]
            nxt = [{"a": ws[k], "b": ws[k + 1], "w": None, "how": ""} for k in range(0, len(ws), 2)]
            for m in nxt:
                camp_wo(c, m)
            c["rounds"].append(nxt)
            c["r"] += 1
    final = c["rounds"][-1][0]
    c["champ"] = final["w"]
    c["vice"] = final["b"] if final["w"] == final["a"] else final["a"]
    c["state"] = "fim"
    places = {c["champ"]: 1, c["vice"]: 2}
    if len(c["rounds"]) >= 2:
        for m in c["rounds"][-2]:
            perdeu = m["b"] if m["w"] == m["a"] else m["a"]
            if perdeu:
                places.setdefault(perdeu, 3)
    for pid, pl in places.items():
        p = profiles.get(pid)
        if not p:
            continue
        p["coins"] += CAMP_PRIZE[pl]
        if pl == 1:
            give_medal(p, "camp", [])
            p.setdefault("camps", 0)
            p["camps"] += 1
        touch(p)
        tell(pid, {1: "Você é o CAMPEÃO da semana! +%d moedas", 2: "Vice-campeão da semana! +%d moedas",
                   3: "Você ficou entre os 4 melhores do campeonato! +%d moedas"}[pl] % CAMP_PRIZE[pl])
    cp = profiles.get(c["champ"])
    if cp:
        feed("%s é o campeão de sinuca da semana!" % cp["name"])
        push_send([x for x in c["insc"] if x != c["champ"]], "Temos um campeão!", "%s ganhou o campeonato de sinuca da semana." % cp["name"], "camp")
    dirty.add("meta")


def camp_wo(c, m):
    """Prazo acabou sem partida: avança quem pediu o jogo; se os dois (ou ninguém) pediram, o de melhor posição."""
    a, b = m["a"], m["b"]
    if b is None or a is None:
        m["w"] = a or b
        m["how"] = "folga"
        return
    asks = c.get("asks", {})
    if (a in asks) != (b in asks):
        m["w"] = a if a in asks else b
    else:
        sa, sb = c.get("seeds", {}).get(a, 99), c.get("seeds", {}).get(b, 99)
        m["w"] = a if sa <= sb else b
    m["how"] = "W.O."
    if m["w"] in profiles:
        perdeu = b if m["w"] == a else a
        feed("Campeonato: %s avançou por W.O.%s" % (profiles[m["w"]]["name"], (" contra " + profiles[perdeu]["name"]) if perdeu in profiles else ""))


def camp_tick():
    c = camp()
    t = now()
    if c["state"] == "insc" and t >= c["close"]:
        camp_start(c)
    elif c["state"] == "jogo" and t >= c["deadline"]:
        for m in c["rounds"][c["r"]]:
            if m["w"] is None:
                camp_wo(c, m)
        camp_advance(c)
        dirty.add("meta")
        LV[0] += 1


def camp_match_of(c, pid):
    if c["state"] != "jogo":
        return None
    for m in c["rounds"][c["r"]]:
        if pid in (m["a"], m["b"]):
            return m
    return None


def camp_on_result(pw, pl):
    """Chamado ao fim de uma partida online de sinuca."""
    c = camp()
    m = camp_match_of(c, pw["id"])
    if not m or m["w"] is not None or {m["a"], m["b"]} != {pw["id"], pl["id"]}:
        return False
    m["w"] = pw["id"]
    m["how"] = "jogo"
    nome = camp_round_name(c)
    feed("Campeonato · %s: %s venceu %s" % (nome, pw["name"], pl["name"]))
    tell(pl["id"], "Que pena! Você saiu do campeonato na %s." % nome.lower())
    if nome != "Final":
        tell(pw["id"], "Você venceu e avançou no campeonato!")
    camp_advance(c)
    dirty.add("meta")
    return True


def camp_view(pid):
    c = camp()
    nm = lambda x: profiles[x]["name"] if x in profiles else ("—" if x is None else "?")
    o = {"id": c["id"], "state": c["state"], "n": len(c["insc"]), "in": pid in c["insc"], "close": c["close"],
         "end": c["end"], "deadline": c["deadline"], "msg": c.get("msg", ""), "prize": CAMP_PRIZE,
         "names": [nm(x) for x in c["insc"]][:40], "min": CAMP_MIN}
    if c["state"] in ("jogo", "fim"):
        o["rounds"] = [{"name": camp_round_name(c, k), "ms": [{"a": nm(m["a"]), "b": nm(m["b"]) if m["b"] else None,
                        "w": (0 if m["w"] == m["a"] else 1) if m["w"] else None, "how": m["how"],
                        "me": pid in (m["a"], m["b"])} for m in rnd]} for k, rnd in enumerate(c["rounds"])]
        o["rname"] = camp_round_name(c)
        m = camp_match_of(c, pid)
        if m and m["w"] is None and m["b"]:
            opp = m["b"] if m["a"] == pid else m["a"]
            ot = next((t for t, u in users.items() if u["pid"] == opp and is_on(t)), None)
            o["match"] = {"opp": nm(opp), "oppid": opp, "on": bool(ot), "asked": pid in c.get("asks", {}),
                          "oasked": opp in c.get("asks", {})}
        elif m and m["w"] == pid and c["state"] == "jogo":
            o["wait"] = m["how"] or "jogo"
        o["alive"] = any(pid in (mm["a"], mm["b"]) for mm in c["rounds"][c["r"]]) if c["state"] == "jogo" else False
    if c["state"] == "fim":
        o["champ"], o["vice"] = nm(c["champ"]), nm(c["vice"])
    return o


def camp_route(self, p_, d, tok, me, p):
    c = camp()
    if p_ == "/camp/join":
        if c["state"] != "insc":
            return self.out(200, {"err": "As inscrições estão fechadas"})
        if p["id"] not in c["insc"]:
            c["insc"].append(p["id"])
            feed("%s se inscreveu no campeonato da semana" % p["name"])
        dirty.add("meta")
        return self.out(200, {"ok": 1, "msg": "Inscrição feita! As chaves saem quando as inscrições fecharem."})
    if p_ == "/camp/leave":
        if c["state"] != "insc":
            return self.out(200, {"err": "Não dá mais para sair: o campeonato já começou"})
        if p["id"] in c["insc"]:
            c["insc"].remove(p["id"])
        dirty.add("meta")
        return self.out(200, {"ok": 1, "msg": "Inscrição cancelada"})
    if p_ == "/camp/call":
        m = camp_match_of(c, p["id"])
        if not m or m["w"] is not None or not m["b"]:
            return self.out(200, {"err": "Você não tem partida pendente"})
        opp = m["b"] if m["a"] == p["id"] else m["a"]
        c.setdefault("asks", {})[p["id"]] = now()
        dirty.add("meta")
        ot = next((t for t, u in users.items() if u["pid"] == opp and is_on(t)), None)
        if ot and not users[ot]["room"] and not me["room"]:
            invites[ot] = {"from": tok, "at": now(), "camp": 1}
            push_send([opp], "Partida do campeonato", "%s está te esperando para a partida do campeonato!" % p["name"], "inv")
            return self.out(200, {"ok": 1, "msg": "Convite enviado para %s" % profiles[opp]["name"]})
        push_send([opp], "Partida do campeonato", "%s quer jogar a partida do campeonato com você. Entre no jogo!" % p["name"], "camp")
        tell(opp, "%s quer jogar a partida do campeonato com você!" % p["name"])
        return self.out(200, {"ok": 1, "msg": "%s não está online agora. Mandamos um aviso; quando entrar, chame de novo." % profiles[opp]["name"]})
    return self.out(404, {"err": "não encontrado"})


def adm_camp(self, p_, d):
    c = camp()
    if p_ == "/adm/camp_close":
        if c["state"] != "insc":
            return self.out(200, {"err": "As inscrições já estão fechadas"})
        c["close"] = now()
        camp_start(c)
        return self.out(200, {"ok": 1, "msg": "Inscrições fechadas" if c["state"] == "jogo" else c["msg"]})
    if p_ == "/adm/camp_round":
        if c["state"] != "jogo":
            return self.out(200, {"err": "O campeonato não está em andamento"})
        c["deadline"] = now()
        camp_tick()
        return self.out(200, {"ok": 1, "msg": "Rodada encerrada (quem não jogou foi decidido por W.O.)"})
    if p_ == "/adm/camp_reset":
        meta["camp"] = camp_new()
        dirty.add("meta")
        return self.out(200, {"ok": 1, "msg": "Campeonato reiniciado: inscrições abertas"})
    if p_ == "/adm/camp_win":
        m = None
        if c["state"] == "jogo":
            for mm in c["rounds"][c["r"]]:
                if mm["w"] is None and str(d.get("pid")) in (mm["a"], mm["b"]):
                    m = mm
        if not m:
            return self.out(200, {"err": "Partida não encontrada"})
        m["w"] = str(d["pid"])
        m["how"] = "admin"
        camp_advance(c)
        dirty.add("meta")
        return self.out(200, {"ok": 1, "msg": "Vencedor definido"})
    return None


# ---------------- torneio de poker ----------------
TORNEIO_FEE = 50
TORNEIO_BONUS = 100
TORNEIO_SPLIT = {2: [0.7, 0.3], 3: [0.6, 0.3, 0.1]}


def torneio_start(r):
    """Cobra a inscrição de cada pessoa da mesa. Retorna erro ou None."""
    hs = [p for p in r["ps"] if p and not p["bot"]]
    if len(hs) < 2:
        return "O torneio precisa de pelo menos 2 pessoas da turma na mesa"
    for p in hs:
        prof = profiles.get(p["pid"])
        if not prof or prof["coins"] < TORNEIO_FEE:
            return "%s não tem %d moedas para entrar no torneio" % (p["name"], TORNEIO_FEE)
    for p in hs:
        prof = profiles[p["pid"]]
        prof["coins"] -= TORNEIO_FEE
        touch(prof)
    r["prize"] = TORNEIO_FEE * len(hs) + TORNEIO_BONUS
    feed("Começou um torneio de poker valendo %d moedas!" % r["prize"])
    return None


def torneio_pay(r, out, humans):
    prize = r.pop("prize", 0)
    if not prize:
        return
    order = sorted(humans, key=lambda ip: ip[1]["place"] or 99)
    split = TORNEIO_SPLIT[min(3, max(2, len(order)))]
    for k, (i, p) in enumerate(order[:len(split)]):
        val = int(prize * split[k])
        prof = profiles.get(p["pid"])
        if not prof:
            continue
        prof["coins"] += val
        got = []
        if k == 0:
            give_medal(prof, "pk_torneio", got)
            feed("%s ganhou o torneio de poker (+%d moedas)" % (prof["name"], val))
        touch(prof)
        c = out["c"].get(str(i))
        if c:
            c["prize"] = val
            c["coins"] += val
            c["medals"] = c.get("medals", []) + got
    out["prize"] = prize


# ---------------- histórico e rivais (perfil) ----------------
def add_hist(prof, g, res, opp, pts=None):
    if not prof:
        return
    h = prof.setdefault("hist", [])
    h.insert(0, {"g": g, "t": int(now()), "r": res, "o": opp, "p": pts})
    del h[20:]
    touch(prof)


def add_vs(a, b, a_won):
    if not a or not b or a["id"] == b["id"]:
        return
    for x, y, w in ((a, b, a_won), (b, a, not a_won)):
        rec = x.setdefault("vsall", {}).setdefault(y["id"], [0, 0])
        rec[0 if w else 1] += 1
        touch(x)


def rival_of(p):
    vs = {k: v for k, v in (p.get("vsall") or {}).items() if k in profiles}
    if not vs:
        return None
    rid, rec = max(vs.items(), key=lambda kv: (kv[1][0] + kv[1][1], kv[1][1]))
    return {"name": profiles[rid]["name"], "id": rid, "w": rec[0], "l": rec[1]}


# ---------------- papo da turma (chat do saguão) ----------------
CHAT_MAX = 40
chat_last = {}


def chat_list():
    return meta.setdefault("chat", [])[-CHAT_MAX:]


def chat_route(self, d, p):
    txt = " ".join(str(d.get("txt") or "").split())[:140]
    if not txt:
        return self.out(200, {"err": "Escreva alguma coisa"})
    if now() - chat_last.get(p["id"], 0) < 2.5:
        return self.out(200, {"err": "Calma! Espere um pouquinho"})
    chat_last[p["id"]] = now()
    c = meta.setdefault("chat", [])
    c.append({"id": secrets.token_hex(3), "pid": p["id"], "n": p["name"], "t": int(now()), "x": txt, "av": av_of(p)})
    del c[:-CHAT_MAX]
    dirty.add("meta")
    LV[0] += 1
    cond.notify_all()
    return self.out(200, {"ok": 1})


# ---------------- avatares (ícone + cor + moldura) ----------------
AV_ICONS = [
    # (id, emoji, nome, preço)  preço 0 = grátis
    ("av_letra", "", "Letra do nome", 0), ("av_8", "🎱", "Bola 8", 0), ("av_esp", "♠️", "Espadas", 0),
    ("av_paus", "♣️", "Paus", 0), ("av_cor", "♥️", "Copas", 0), ("av_cur", "🃏", "Coringa", 0),
    ("av_oculos", "😎", "Estiloso", 0), ("av_cao", "🐶", "Cachorro", 0), ("av_gato", "🐱", "Gato", 0),
    ("av_raposa", "🦊", "Raposa", 0), ("av_sapo", "🐸", "Sapo", 0), ("av_estrela", "⭐", "Estrela", 0),
    ("av_leao", "🦁", "Leão", 80), ("av_urso", "🐻", "Urso", 80), ("av_panda", "🐼", "Panda", 80),
    ("av_macaco", "🐵", "Macaco", 80), ("av_coruja", "🦉", "Coruja", 80), ("av_pinguim", "🐧", "Pinguim", 80),
    ("av_pizza", "🍕", "Pizza", 60), ("av_burger", "🍔", "Hambúrguer", 60), ("av_taco", "🌮", "Taco", 60),
    ("av_donut", "🍩", "Rosquinha", 60), ("av_cafe", "☕", "Café", 60), ("av_melancia", "🍉", "Melancia", 60),
    ("av_bola", "⚽", "Futebol", 100), ("av_basquete", "🏀", "Basquete", 100), ("av_carro", "🏎️", "Corrida", 100),
    ("av_luva", "🥊", "Boxe", 100), ("av_guitarra", "🎸", "Guitarra", 100), ("av_game", "🎮", "Gamer", 100),
    ("av_ninja", "🥷", "Ninja", 150), ("av_cowboy", "🤠", "Cowboy", 150), ("av_mago", "🧙", "Mago", 150),
    ("av_heroi", "🦸", "Herói", 150), ("av_robo", "🤖", "Robô", 150), ("av_et", "👽", "ET", 150),
    ("av_fantasma", "👻", "Fantasma", 150), ("av_caveira", "💀", "Caveira", 150), ("av_diabo", "😈", "Diabinho", 150),
    ("av_dragao", "🐉", "Dragão", 250), ("av_unicornio", "🦄", "Unicórnio", 250), ("av_tubarao", "🦈", "Tubarão", 250),
    ("av_dino", "🦖", "Dinossauro", 250), ("av_polvo", "🐙", "Polvo", 250), ("av_aguia", "🦅", "Águia", 250),
    ("av_coroa", "👑", "Coroa", 400), ("av_diamante", "💎", "Diamante", 400), ("av_fogo", "🔥", "Fogo", 400),
    ("av_raio", "⚡", "Raio", 400), ("av_foguete", "🚀", "Foguete", 400), ("av_trofeu", "🏆", "Troféu", 400),
]
AV_COLORS = [
    ("avc_auto", "Cor do nome", 0), ("avc_azul", "Azul", 0), ("avc_verde", "Verde", 0), ("avc_roxo", "Roxo", 0),
    ("avc_laranja", "Laranja", 0), ("avc_rosa", "Rosa", 0), ("avc_grafite", "Grafite", 0),
    ("avc_ouro", "Ouro", 200), ("avc_por", "Pôr do sol", 200), ("avc_oceano", "Oceano", 200),
    ("avc_neon", "Neon", 250), ("avc_fogo", "Fogo", 300), ("avc_galaxia", "Galáxia", 300), ("avc_arco", "Arco-íris", 400),
]
AV_FRAMES = [
    ("avf_nenhuma", "Sem moldura", 0), ("avf_prata", "Prata", 150), ("avf_ouro", "Ouro", 300),
    ("avf_neon", "Neon", 400), ("avf_fogo", "Fogo", 500), ("avf_diamante", "Diamante", 600), ("avf_arco", "Arco-íris", 700),
]
AV_EMOJI = {i: e for i, e, _, _ in AV_ICONS}
for _id, _e, _n, _pr in AV_ICONS:
    SHOP.append({"id": _id, "t": "av", "name": _n, "price": _pr, "lvl": 1, "emoji": _e})
for _id, _n, _pr in AV_COLORS:
    SHOP.append({"id": _id, "t": "avc", "name": _n, "price": _pr, "lvl": 1})
for _id, _n, _pr in AV_FRAMES:
    SHOP.append({"id": _id, "t": "avf", "name": _n, "price": _pr, "lvl": 1})
SHOPMAP.update({i["id"]: i for i in SHOP})


def av_of(p):
    if not p:
        return None
    eq = p.get("eq", {})
    ic = eq.get("av")
    c = eq.get("avc")
    f = eq.get("avf")
    if not ic and not c and not f:
        return None
    return {"i": AV_EMOJI.get(ic) or "", "c": c if c and c != "avc_auto" else "", "f": f if f and f != "avf_nenhuma" else ""}


# =====================================================================
#  TRUCO PAULISTA (1x1 ou 2x2, com robôs)
# =====================================================================
TR_ORDER = [4, 5, 6, 7, 12, 11, 13, 14, 2, 3]          # da mais fraca para a mais forte
TR_DECK = [(r - 2) * 4 + s for r in TR_ORDER for s in range(4)]   # mesma codificação de carta do poker
TR_SUITP = {2: 0, 0: 1, 1: 2, 3: 3}                       # ouros < espadas < copas < paus (zap)
TR_VALUES = [1, 3, 6, 9, 12]
TR_TURN = 25
TR_BOTS = {1: "Fácil", 2: "Médio", 3: "Difícil", 4: "Mestre"}
TR_BOT_NAMES = ["Robô Zap", "Robô Espadilha", "Robô Copas", "Robô Pica-fumo", "Robô Truqueiro"]
TR_RNAME = {4: "4", 5: "5", 6: "6", 7: "7", 12: "Dama", 11: "Valete", 13: "Rei", 14: "Ás", 2: "2", 3: "3"}
TR_ASKNAME = {3: "Truco", 6: "Seis", 9: "Nove", 12: "Doze"}
MEDALS.update({
    "tr_mesa": ("Truqueiro", "Venceu uma partida de truco valendo ranking"),
    "tr_doze": ("Doze!", "Ganhou uma mão valendo 12 pontos"),
    "tr_virada": ("Virada", "Venceu o truco depois de estar 6 pontos atrás"),
})
DESAFIOS.update({
    "tr_games": ("Jogue 1 partida de truco até o fim", 1, 40, 20, "tr"),
    "tr_truco": ("Ganhe uma mão trucada (valendo 3 ou mais)", 1, 60, 30, "tr"),
    "tr_hands": ("Ganhe 5 mãos no truco", 5, 50, 25, "tr"),
})


def tr_rank(c):
    return (c >> 2) + 2


def tr_suit(c):
    return c & 3


def tr_mani(vira):
    k = TR_ORDER.index(tr_rank(vira))
    return TR_ORDER[(k + 1) % len(TR_ORDER)]


def tr_power(c, mani, covered=False):
    if covered:
        return -1
    if tr_rank(c) == mani:
        return 100 + TR_SUITP[tr_suit(c)]
    return TR_ORDER.index(tr_rank(c))


def tr_ensure(prof):
    t = prof.setdefault("tr", {"elo": 1000, "games": 0, "wins": 0, "botw": {},
                               "season": {"id": meta["season"], "elo": 1000, "wins": 0, "games": 0}})
    if t["season"]["id"] != meta["season"]:
        t["season"] = {"id": meta["season"], "elo": 1000, "wins": 0, "games": 0}
    return t


def tr_new_room(host_tok):
    rid = secrets.token_hex(3)
    r = {"v": 1, "kind": "truco", "mode": 2, "seats": [None] * 4, "ps": [None] * 4, "host": host_tok,
         "phase": "wait", "score": [0, 0], "dealer": -1, "handno": 0, "vira": None, "mani": None,
         "played": [], "vazas": [], "turn": None, "deadline": 0, "value": 1, "ask": None, "raiser": None,
         "onze": None, "ferro": False, "next_at": 0, "bot_at": 0, "ranked": False, "last": None, "result": None,
         "msg": "", "aim": None, "aseq": 0, "game": None, "log": [], "maxdiff": [0, 0], "starter": None}
    rooms[rid] = r
    return rid, r


def tr_seat_player(r, i, tok=None, bot=None):
    if bot:
        used = {p["name"].split(" (")[0] for p in r["ps"] if p}
        nm = next((n for n in TR_BOT_NAMES if n not in used), "Robô")
        name, pid = "%s (%s)" % (nm, TR_BOTS[bot]), ""
    else:
        p = prof_of(tok)
        name, pid = (p["name"], p["id"]) if p else ("?", "")
    r["ps"][i] = {"tok": tok, "bot": bot, "name": name, "pid": pid, "hand": [], "away": False, "say": None}
    r["seats"][i] = tok


def tr_seats(r):
    """Lugares em jogo, na ordem da mesa."""
    return [0, 2] if r["mode"] == 1 else [0, 1, 2, 3]


def tr_team(r, i):
    return (i % 2) if r["mode"] == 2 else (0 if i in (0, 1) else 1)


def tr_next(r, i):
    s = tr_seats(r)
    return s[(s.index(i) + 1) % len(s)]


def tr_start_game(r):
    if r["mode"] == 1:
        for k in (1, 3):
            r["ps"][k] = None
            r["seats"][k] = None
    humans = [p for p in r["ps"] if p and not p["bot"]]
    teams_h = {tr_team(r, i) for i, p in enumerate(r["ps"]) if p and not p["bot"]}
    r["ranked"] = len(humans) >= 2 and len(teams_h) == 2
    r["score"] = [0, 0]
    r["maxdiff"] = [0, 0]
    r["handno"] = 0
    r["last"] = None
    r["dealer"] = RNG.choice(tr_seats(r))
    r["phase"] = "play"
    tr_start_hand(r)


def tr_start_hand(r):
    deck = TR_DECK[:]
    RNG.shuffle(deck)
    r["handno"] += 1
    r["dealer"] = tr_next(r, r["dealer"])
    for i in tr_seats(r):
        r["ps"][i]["hand"] = [deck.pop() for _ in range(3)]
    r["vira"] = deck.pop()
    r["mani"] = tr_mani(r["vira"])
    r["played"] = []
    r["vazas"] = []
    r["value"] = 1
    r["ask"] = None
    r["raiser"] = None
    r["result"] = None
    r["onze"] = None
    r["msg"] = ""
    r["log"] = []
    r["ferro"] = r["score"][0] == 11 and r["score"][1] == 11
    r["sinais"] = []
    r["known"] = {}
    first = tr_next(r, r["dealer"])
    r["starter"] = first
    r["turn"] = first
    r["phase"] = "play"
    eleven = [t for t in (0, 1) if r["score"][t] == 11]
    if len(eleven) == 1:
        # mão de onze: o time com 11 vê as cartas do parceiro e decide se joga
        r["onze"] = {"team": eleven[0]}
        r["phase"] = "onze"
        dec = next(i for i in tr_seats(r) if tr_team(r, i) == eleven[0])
        r["turn"] = dec
        r["msg"] = "Mão de onze! %s decide se joga (vale 3) ou corre." % ("Sua dupla" if r["mode"] == 2 else r["ps"][dec]["name"])
    tr_set_turn(r, r["turn"])
    tr_bot_signals(r)


def tr_set_turn(r, i):
    r["turn"] = i
    r["deadline"] = now() + TR_TURN
    p = r["ps"][i]
    r["bot_at"] = now() + (RNG.uniform(0.9, 1.8) if p and p["bot"] else 0.4)


def tr_can_ask(r, i):
    if r["phase"] != "play" or r["ask"] or r["onze"] or r["ferro"]:
        return False
    if r["value"] >= 12:
        return False
    return r["raiser"] != tr_team(r, i)


def tr_ask(r, i):
    if r["turn"] != i or not tr_can_ask(r, i):
        return "Agora não dá para pedir"
    to = TR_VALUES[TR_VALUES.index(r["value"]) + 1]
    resp = tr_next(r, i)
    while tr_team(r, resp) == tr_team(r, i):
        resp = tr_next(r, resp)
    r["ask"] = {"team": tr_team(r, i), "to": to, "by": i, "resp": resp, "back": i}
    tr_pick_resp(r)
    r["msg"] = "%s pediu %s!" % (r["ps"][i]["name"], TR_ASKNAME[to].upper())
    r["log"].append({"s": i, "t": TR_ASKNAME[to] + "!"})
    return None


def tr_team_seats(r, t):
    return [k for k in tr_seats(r) if tr_team(r, k) == t]


def tr_human(r, k):
    q = r["ps"][k]
    return q and not q["bot"] and not q["away"]


def tr_pick_resp(r):
    """No 2x2 quem decide é a dupla: escolhe uma pessoa (se houver) e guarda a opinião do robô parceiro."""
    a = r["ask"]
    t = 1 - a["team"]
    seats = tr_team_seats(r, t)
    humans = [k for k in seats if tr_human(r, k)]
    a["rteam"] = t
    a["prop"] = None
    a["bot_op"] = None
    if humans and not tr_human(r, a["resp"]):
        a["resp"] = humans[0]
    if r["mode"] == 2 and humans:
        bots = [k for k in seats if not tr_human(r, k)]
        if bots and r["ps"][bots[0]]["bot"]:
            a["bot_op"] = {"s": bots[0], "a": tr_bot_answer(r, bots[0])}
    tr_set_turn(r, a["resp"])


def tr_answer(r, i, ans):
    a = r["ask"]
    if not a or tr_team(r, i) == a["team"] or (r["turn"] != i and not (r["mode"] == 2 and tr_human(r, i))):
        return "Não é você quem responde"
    if ans not in ("accept", "fold", "raise"):
        return "Resposta inválida"
    if ans == "raise" and a["to"] >= 12:
        return "Já está valendo 12"
    if r["mode"] == 2:
        humans = [k for k in tr_team_seats(r, a["rteam"]) if tr_human(r, k)]
        if len(humans) == 2:
            pr = a.get("prop")
            if not pr or pr["s"] == i:
                # primeira resposta vira proposta: o parceiro tem alguns segundos para concordar ou mudar
                a["prop"] = {"s": i, "a": ans, "until": now() + 8}
                nm = r["ps"][i]["name"]
                r["msg"] = "%s quer %s" % (nm, {"accept": "aceitar 👍", "fold": "correr 🏃", "raise": "aumentar 🔥"}[ans])
                return None
    return tr_do_answer(r, i, ans)


def tr_do_answer(r, i, ans):
    a = r["ask"]
    nm = r["ps"][i]["name"]
    if ans == "accept":
        r["value"] = a["to"]
        r["raiser"] = a["team"]
        r["ask"] = None
        r["msg"] = "%s aceitou! A mão vale %d." % (nm, r["value"])
        r["log"].append({"s": i, "t": "Aceito!"})
        tr_set_turn(r, a["back"])
    elif ans == "fold":
        r["log"].append({"s": i, "t": "Corri"})
        r["ask"] = None
        tr_end_hand(r, a["team"], r["value"], "%s correu do %s" % (nm, TR_ASKNAME[a["to"]].lower()))
    elif ans == "raise":
        if a["to"] >= 12:
            return "Já está valendo 12"
        to2 = TR_VALUES[TR_VALUES.index(a["to"]) + 1]
        r["value"] = a["to"]
        r["raiser"] = a["team"]
        r["log"].append({"s": i, "t": TR_ASKNAME[to2] + "!"})
        r["ask"] = {"team": tr_team(r, i), "to": to2, "by": i, "resp": a["by"], "back": a["back"]}
        r["msg"] = "%s aumentou: %s!" % (nm, TR_ASKNAME[to2].upper())
        tr_pick_resp(r)
    else:
        return "Resposta inválida"
    return None


def tr_onze(r, i, play):
    o = r["onze"]
    if r["phase"] != "onze" or not o or tr_team(r, i) != o["team"] or r["turn"] != i:
        return "Não é sua decisão"
    if play:
        r["value"] = 3
        r["phase"] = "play"
        r["msg"] = "Vão jogar a mão de onze (vale 3)!"
        tr_set_turn(r, r["starter"])
    else:
        tr_end_hand(r, 1 - o["team"], 1, "Correram da mão de onze")
    return None


def tr_play(r, i, idx, covered=False):
    if r["phase"] != "play" or r["turn"] != i or r["ask"]:
        return "Não é sua vez"
    p = r["ps"][i]
    if not isinstance(idx, int) or not (0 <= idx < len(p["hand"])):
        return "Carta inválida"
    if covered and not r["vazas"]:
        return "Na primeira rodada não pode jogar coberta"
    c = p["hand"].pop(idx)
    r["played"].append({"s": i, "c": c, "cov": bool(covered)})
    r["msg"] = ""
    if len(r["played"]) < len(tr_seats(r)):
        tr_set_turn(r, tr_next(r, i))
        return None
    # fim da vaza
    best = max(tr_power(x["c"], r["mani"], x["cov"]) for x in r["played"])
    tops = [x for x in r["played"] if tr_power(x["c"], r["mani"], x["cov"]) == best]
    teams = {tr_team(r, x["s"]) for x in tops}
    w = tops[0]["s"]
    winner = -1 if len(teams) > 1 else tr_team(r, w)
    r["vazas"].append({"w": winner, "cards": r["played"], "s": w})
    r["played_last"] = r["played"]
    r["played"] = []
    r["phase"] = "vaza"
    r["next_at"] = now() + 1.4
    r["vaza_next"] = w
    r["msg"] = "Cangou! (empate)" if winner < 0 else "%s fez a %dª" % (r["ps"][w]["name"], len(r["vazas"]))
    return None


def tr_hand_winner(vz):
    ws = [v["w"] for v in vz]
    for t in (0, 1):
        if ws.count(t) >= 2:
            return t
    if len(ws) >= 2:
        if ws[0] == -1 and ws[1] != -1:
            return ws[1]
        if ws[0] != -1 and ws[1] == -1:
            return ws[0]
    if len(ws) == 3:
        if ws[2] == -1:
            return ws[0] if ws[0] != -1 else (ws[1] if ws[1] != -1 else -2)
        return ws[2]
    return None


def tr_after_vaza(r):
    w = tr_hand_winner(r["vazas"])
    if w is None:
        r["phase"] = "play"
        tr_set_turn(r, r["vaza_next"])
        return
    if w == -2:
        tr_end_hand(r, -1, 0, "Todas as rodadas empataram: ninguém pontua")
    else:
        tr_end_hand(r, w, r["value"], "")


def tr_end_hand(r, team, pts, why):
    r["ask"] = None
    if team >= 0:
        r["score"][team] = min(12, r["score"][team] + pts)
        diff = r["score"][1 - team] - r["score"][team]
        for t in (0, 1):
            r["maxdiff"][t] = max(r["maxdiff"][t], r["score"][1 - t] - r["score"][t])
        for i in tr_seats(r):
            q = r["ps"][i]
            if tr_team(r, i) == team and not q["bot"]:
                prof = profiles.get(q["pid"])
                ch_event(prof, "tr_hands")
                if pts >= 3:
                    ch_event(prof, "tr_truco")
                if pts >= 12 and prof:
                    give_medal(prof, "tr_doze", r.setdefault("medals_now", {}).setdefault(str(i), []))
    names = " e ".join(r["ps"][i]["name"] for i in tr_seats(r) if tr_team(r, i) == team) if team >= 0 else ""
    r["result"] = {"team": team, "pts": pts, "why": why, "names": names,
                   "hands": {str(i): r["ps"][i]["hand"] for i in tr_seats(r)}}
    r["msg"] = why or ("%s %s %d ponto%s" % (names, "levaram" if r["mode"] == 2 else "levou", pts, "" if pts == 1 else "s"))
    r["phase"] = "show"
    r["next_at"] = now() + 3.2
    if max(r["score"]) >= 12:
        r["next_at"] = now() + 2.4
        r["ending"] = True


def tr_finish(r):
    team = 0 if r["score"][0] >= 12 else 1
    r["phase"] = "over"
    r["turn"] = None
    out = {"id": secrets.token_hex(3), "team": team, "score": r["score"][:], "c": {}}
    medals_now = r.pop("medals_now", {})
    humans = [(i, r["ps"][i]) for i in tr_seats(r) if r["ps"][i] and not r["ps"][i]["bot"] and profiles.get(r["ps"][i]["pid"])]
    ea = None
    if r["ranked"]:
        avg = []
        for t in (0, 1):
            es = [tr_ensure(profiles[p["pid"]])["season"]["elo"] for i, p in humans if tr_team(r, i) == t]
            avg.append(sum(es) / len(es) if es else 1000)
        ea = 1 / (1 + 10 ** ((avg[1] - avg[0]) / 400))
    botlvl = max([r["ps"][i]["bot"] for i in tr_seats(r) if r["ps"][i]["bot"]] or [1])
    for i, p in humans:
        prof = profiles[p["pid"]]
        t = tr_ensure(prof)
        won = tr_team(r, i) == team
        lvl0 = level_of(prof["xp"])[0]
        got = medals_now.get(str(i), [])
        if r["ranked"]:
            e = ea if tr_team(r, i) == 0 else 1 - ea
            d = round(32 * ((1 if won else 0) - e))
            t["elo"] = max(100, t["elo"] + d)
            t["season"]["elo"] = max(100, t["season"]["elo"] + d)
            t["games"] += 1
            t["season"]["games"] += 1
            xp, coins = (60, 50) if won else (25, 15)
            if won:
                t["wins"] += 1
                t["season"]["wins"] += 1
                give_medal(prof, "tr_mesa", got)
                ch_event(prof, "any_win2")
            ch_event(prof, "any_online")
        else:
            d = 0
            xp, coins = (10 + 8 * botlvl, 5 + 8 * botlvl) if won else (10, 5)
            if won:
                bw = t.setdefault("botw", {})
                bw[str(botlvl)] = bw.get(str(botlvl), 0) + 1
                ch_event(prof, "any_win2")
        if won and r["maxdiff"][tr_team(r, i)] >= 6:
            give_medal(prof, "tr_virada", got)
        ch_event(prof, "tr_games")
        add_hist(prof, "truco", "V" if won else "D", "%d × %d" % (r["score"][tr_team(r, i)], r["score"][1 - tr_team(r, i)]), d if r["ranked"] else None)
        for j, q in humans:
            if tr_team(r, j) != tr_team(r, i) and j > i:
                add_vs(prof, profiles.get(q["pid"]), won)
        prof["xp"] += xp
        prof["coins"] += coins
        lvl1 = level_of(prof["xp"])[0]
        if lvl1 > lvl0:
            feed("%s subiu para o nível %d" % (prof["name"], lvl1))
        touch(prof)
        out["c"][str(i)] = {"xp": xp, "coins": coins, "pts": d, "total": t["season"]["elo"], "won": won,
                            "medals": got, "lvl": lvl1, "up": lvl1 > lvl0, "treino": not r["ranked"]}
    names = " e ".join(r["ps"][i]["name"] for i in tr_seats(r) if tr_team(r, i) == team)
    out["names"] = names
    if r["ranked"]:
        feed("%s venceram no truco (%d x %d)" % (names, r["score"][team], r["score"][1 - team]) if r["mode"] == 2 else
             "%s venceu no truco (%d x %d)" % (names, r["score"][team], r["score"][1 - team]))
    elif any(tr_team(r, i) == team for i, _ in humans):
        feed("%s ganhou dos robôs no truco" % names)
    r["last"] = out
    LV[0] += 1


# ---------------- robôs ----------------
def tr_strength(r, i):
    """0 a 1: força da mão do robô (cartas restantes, manilhas e rodadas já feitas)."""
    hand = r["ps"][i]["hand"]
    if not hand:
        return 0
    pw = sorted((tr_power(c, r["mani"]) for c in hand), reverse=True)
    sc = sum((min(p, 100) / 9 if p < 100 else 1.15 + (p - 100) * .12) for p in pw) / 3
    myt = tr_team(r, i)
    won = sum(1 for v in r["vazas"] if v["w"] == myt)
    lost = sum(1 for v in r["vazas"] if v["w"] == 1 - myt)
    sc += .25 * won - .3 * lost
    if r["mode"] == 2:
        sc += .06
        kn = r.get("known", {}).get(str(i), {})
        for k2, sig in kn.items():
            k2 = int(k2)
            forte = {"zap": .2, "copas": .17, "espadilha": .15, "pica": .13, "tres": .08, "dois": .05, "nada": -.06}.get(sig, 0)
            if tr_team(r, k2) == myt:
                sc += forte
            elif (r["ps"][i]["bot"] or 0) >= 3:
                sc -= forte * .7
    return max(0, min(1.3, sc))


def tr_bot_card(r, i):
    p = r["ps"][i]
    lvl = p["bot"] or 2
    mani = r["mani"]
    hand = p["hand"]
    order = sorted(range(len(hand)), key=lambda k: tr_power(hand[k], mani))
    if lvl == 1 and RNG.random() < .5:
        return RNG.randrange(len(hand)), False
    played = r["played"]
    myt = tr_team(r, i)
    if not played:
        if not r["vazas"]:
            # primeira rodada: médio joga a do meio; mestre esconde a maior
            return (order[1] if lvl >= 3 and len(order) == 3 else order[-1]), False
        # se já ganhou uma rodada, pode jogar a mais fraca coberta e guardar a forte
        if lvl >= 3 and any(v["w"] == myt for v in r["vazas"]) and len(hand) >= 2:
            return order[0], RNG.random() < .4
        return order[-1], False
    best = max(tr_power(x["c"], mani, x["cov"]) for x in played)
    best_team = tr_team(r, next(x["s"] for x in played if tr_power(x["c"], mani, x["cov"]) == best))
    if best_team == myt and lvl >= 2:
        return order[0], lvl >= 3 and len(r["vazas"]) >= 1 and RNG.random() < .3
    for k in order:
        if tr_power(hand[k], mani) > best:
            return k, False
    for k in order:
        if tr_power(hand[k], mani) == best and lvl >= 2:
            return k, False
    return order[0], lvl >= 3 and len(r["vazas"]) >= 1


def tr_bot_ask(r, i):
    if not tr_can_ask(r, i):
        return False
    lvl = r["ps"][i]["bot"] or 2
    s = tr_strength(r, i)
    need = {1: .95, 2: .82, 3: .75, 4: .72}[lvl] + .04 * TR_VALUES.index(r["value"])
    blefe = {1: .02, 2: .04, 3: .09, 4: .12}[lvl]
    if r["score"][1 - tr_team(r, i)] + r["value"] >= 12 and r["value"] > 1:
        need += .1
    return s >= need or RNG.random() < blefe


def tr_bot_answer(r, i):
    lvl = r["ps"][i]["bot"] or 2
    s = tr_strength(r, i)
    to = r["ask"]["to"]
    acc = {1: .35, 2: .55, 3: .6, 4: .62}[lvl] + .04 * TR_VALUES.index(to)
    if lvl == 1:
        acc += RNG.uniform(-.25, .25)
    if r["score"][1 - tr_team(r, i)] + r["value"] >= 12:
        acc -= .2   # se correr perde o jogo, aceita mais
    if s >= acc + .35 and to < 12 and lvl >= 2:
        return "raise"
    if s >= acc or (lvl >= 3 and RNG.random() < .08):
        return "accept"
    return "fold"


def tr_bot_onze(r, i):
    team = tr_team(r, i)
    tot = 0
    for k in tr_seats(r):
        if tr_team(r, k) == team:
            tot += tr_strength(r, k)
    tot /= (2 if r["mode"] == 2 else 1)
    return tot >= .55


def tr_auto(r, i):
    """Jogada automática (robô, ausente ou tempo esgotado)."""
    p = r["ps"][i]
    bot = p["bot"] and not p["away"]
    if r["phase"] == "onze":
        return tr_onze(r, i, tr_bot_onze(r, i) if bot else False)
    if r["ask"]:
        return tr_answer(r, i, tr_bot_answer(r, i) if bot else "fold")
    if bot and tr_bot_ask(r, i):
        return tr_ask(r, i)
    if bot:
        k, cov = tr_bot_card(r, i)
        if cov and not r["vazas"]:
            cov = False
        return tr_play(r, i, k, cov)
    hand = p["hand"]
    k = min(range(len(hand)), key=lambda x: tr_power(hand[x], r["mani"]))
    return tr_play(r, i, k)


def tr_tick():
    t = now()
    mudou = False
    for rid, r in list(rooms.items()):
        if r.get("kind") != "truco":
            continue
        try:
            ph = r["phase"]
            a = r.get("ask")
            if ph == "play" and a and a.get("prop") and t >= a["prop"]["until"]:
                pr = a["prop"]
                tr_do_answer(r, pr["s"], pr["a"])
                r["v"] += 1
                mudou = True
                continue
            if ph == "play" and a and a.get("prop"):
                continue
            if ph in ("play", "onze") and r["turn"] is not None:
                i = r["turn"]
                p = r["ps"][i]
                if not p:
                    continue
                offline = not p["bot"] and not p["away"] and not is_on(p["tok"]) and t >= r["deadline"] - TR_TURN + 4
                if ((p["bot"] or p["away"]) and t >= r["bot_at"]) or offline or (not p["bot"] and t >= r["deadline"]):
                    timeout = not p["bot"] and not p["away"] and t >= r["deadline"]
                    tr_auto(r, i)
                    if timeout:
                        r["msg"] = "%s demorou demais (jogada automática)" % p["name"]
                    r["v"] += 1
                    mudou = True
            elif ph == "vaza" and t >= r["next_at"]:
                tr_after_vaza(r)
                r["v"] += 1
                mudou = True
            elif ph == "show" and t >= r["next_at"]:
                if r.pop("ending", False):
                    tr_finish(r)
                else:
                    tr_start_hand(r)
                r["v"] += 1
                mudou = True
        except Exception as e:
            print("Erro no truco:", e, flush=True)
            import traceback
            traceback.print_exc()
    if mudou:
        cond.notify_all()


def tr_leave(r, tok):
    if tok not in r["seats"]:
        return
    i = r["seats"].index(tok)
    if r["phase"] in ("wait", "over"):
        r["ps"][i] = None
    else:
        r["ps"][i]["away"] = True
        r["msg"] = "%s saiu da mesa (um robô assume as jogadas)" % r["ps"][i]["name"]
        if r["turn"] == i:
            r["bot_at"] = now() + .3
    r["seats"][i] = None
    if r["host"] == tok:
        r["host"] = next((t for t in r["seats"] if t), None)
    r["v"] += 1


def tr_view(r, tok):
    me_i = r["seats"].index(tok) if tok in r["seats"] else -1
    myteam = tr_team(r, me_i) if me_i >= 0 else -1
    see_partner = r["phase"] == "onze" and r["onze"] and myteam == r["onze"]["team"] and r["mode"] == 2
    show = r["phase"] == "show" and r["result"]
    seats = []
    for i, p in enumerate(r["ps"]):
        if not p:
            seats.append(None)
            continue
        mine = i == me_i
        partner = see_partner and tr_team(r, i) == myteam
        hand = p["hand"] if (mine or partner) else [-1] * len(p["hand"])
        seats.append({"name": p["name"], "bot": p["bot"], "away": p["away"], "n": len(p["hand"]), "hand": hand,
                      "team": tr_team(r, i), "on": True if p["bot"] else is_on(p["tok"]), "pid": p["pid"],
                      "av": av_of(profiles.get(p["pid"])) if not p["bot"] else None,
                      "lvl": p["bot"] if p["bot"] else (level_of(profiles[p["pid"]]["xp"])[0] if p["pid"] in profiles else 1),
                      "say": p["say"] if p.get("say") and now() - p["say"]["t"] < 4 else None})
    vazas = [{"w": v["w"], "cards": [{"s": x["s"], "c": -1 if x["cov"] else x["c"]} for x in v["cards"]]} for v in r["vazas"]]
    played = [{"s": x["s"], "c": -1 if x["cov"] else x["c"]} for x in r["played"]]
    if r["phase"] == "vaza":
        played = [{"s": x["s"], "c": -1 if x["cov"] else x["c"]} for x in r.get("played_last", [])]
    o = {"v": r["v"], "kind": "truco", "mode": r["mode"], "phase": r["phase"], "seats": seats, "me": me_i,
         "host": r["seats"].index(r["host"]) if r["host"] in r["seats"] else -1, "score": r["score"],
         "vira": r["vira"], "mani": r["mani"], "played": played, "vazas": vazas, "turn": r["turn"],
         "deadline": r["deadline"], "value": r["value"], "ask": ({"team": r["ask"]["team"], "to": r["ask"]["to"], "by": r["ask"]["by"]} if r["ask"] else None),
         "raiser": r["raiser"], "onze": r["onze"], "ferro": r["ferro"], "dealer": r["dealer"], "handno": r["handno"],
         "result": r["result"] if show else None, "msg": r["msg"], "ranked": r["ranked"], "last": r["last"],
         "turn_secs": TR_TURN, "can_ask": me_i >= 0 and r["turn"] == me_i and tr_can_ask(r, me_i), "log": r["log"][-6:],
         "sinais": tr_sinal_view(r, me_i), "spy": TR_SPY}
    if r["ask"]:
        a = r["ask"]
        o["ask"].update({"rteam": a.get("rteam"), "prop": ({"s": a["prop"]["s"], "a": a["prop"]["a"], "until": a["prop"]["until"]} if a.get("prop") else None),
                         "bot_op": a.get("bot_op"), "resp": a["resp"]})
    return o


TR_SINAIS = {"zap": ("😉", "Zap (manilha de paus)"), "copas": ("🤨", "Copas (manilha)"), "espadilha": ("😏", "Espadilha (manilha)"),
             "pica": ("😛", "Pica-fumo (manilha)"), "tres": ("😬", "Tenho 3"), "dois": ("😙", "Tenho 2"), "nada": ("😑", "Não tenho nada")}
TR_SPY = 0.30


def tr_sinal(r, i, k):
    if r["mode"] != 2 or r["phase"] not in ("play", "onze", "vaza") or k not in TR_SINAIS:
        return "Agora não dá para fazer sinal"
    q = r["ps"][i]
    if q.get("sig_t") and now() - q["sig_t"] < 3:
        return "Calma! Espere um pouquinho"
    q["sig_t"] = now()
    seen = [k2 for k2 in tr_seats(r) if k2 != i and tr_team(r, k2) == tr_team(r, i)]
    spies = [k2 for k2 in tr_seats(r) if tr_team(r, k2) != tr_team(r, i) and RNG.random() < TR_SPY]
    r.setdefault("sinais", []).append({"id": secrets.token_hex(3), "s": i, "k": k, "t": now(), "seen": seen, "spy": spies})
    del r["sinais"][:-8]
    for k2 in seen + spies:
        r.setdefault("known", {}).setdefault(str(k2), {})[str(i)] = k
    return None


def tr_sinal_view(r, me_i):
    out = []
    for s in r.get("sinais", []):
        if now() - s["t"] > 4 or s["t"] > now():
            continue
        if me_i == s["s"]:
            out.append({"id": s["id"], "s": s["s"], "k": s["k"], "t": s["t"], "me": 1, "caught": len(s["spy"])})
        elif me_i in s["seen"]:
            out.append({"id": s["id"], "s": s["s"], "k": s["k"], "t": s["t"]})
        elif me_i in s["spy"]:
            out.append({"id": s["id"], "s": s["s"], "k": s["k"], "t": s["t"], "spy": 1})
    return out


def tr_bot_signals(r):
    """No começo da mão os robôs às vezes fazem sinal para o parceiro."""
    if r["mode"] != 2:
        return
    for i in tr_seats(r):
        q = r["ps"][i]
        if not q["bot"] or RNG.random() > (0.35 + 0.1 * q["bot"]):
            continue
        mani = [c for c in q["hand"] if tr_rank(c) == r["mani"]]
        if mani:
            k = {3: "zap", 1: "copas", 0: "espadilha", 2: "pica"}[tr_suit(max(mani, key=lambda c: TR_SUITP[tr_suit(c)]))]
        elif any(tr_rank(c) == 3 for c in q["hand"]):
            k = "tres"
        elif any(tr_rank(c) == 2 for c in q["hand"]):
            k = "dois"
        else:
            k = "nada"
        q["sig_t"] = 0
        tr_sinal(r, i, k)
        r["sinais"][-1]["t"] = now() + RNG.uniform(1.0, 3.0)


def tr_route(self, p_, d, tok, me, prof):
    if p_ == "/tr/create":
        leave(tok)
        invites.pop(tok, None)
        rid, r = tr_new_room(tok)
        tr_seat_player(r, 0, tok=tok)
        me.update(room=rid, seat=0)
        return self.out(200, {"ok": 1})
    r = rooms.get(me["room"])
    if not r or r.get("kind") != "truco":
        return self.out(409, {"err": "Você não está numa mesa de truco"})
    i = r["seats"].index(tok) if tok in r["seats"] else -1
    host = r["host"] == tok
    err = None
    if p_ == "/tr/mode":
        if not host or r["phase"] not in ("wait", "over"):
            return self.out(403, {"err": "Só quem criou a mesa escolhe"})
        m = 1 if d.get("mode") == 1 else 2
        if m == 1:
            for k in (1, 3):
                if r["ps"][k] and not r["ps"][k]["bot"]:
                    return self.out(409, {"err": "Tem gente nos lugares 2 e 4. Para 1 contra 1, só 2 pessoas."})
            for k in (1, 3):
                r["ps"][k] = None
                r["seats"][k] = None
        r["mode"] = m
    elif p_ == "/tr/bot":
        if not host or r["phase"] != "wait":
            return self.out(403, {"err": "Só quem criou a mesa adiciona robôs"})
        lvl = d.get("lvl") if d.get("lvl") in TR_BOTS else 2
        free = [k for k in tr_seats(r) if not r["ps"][k]]
        if d.get("seat") in free:
            free = [d["seat"]]
        if not free:
            return self.out(409, {"err": "A mesa está cheia"})
        tr_seat_player(r, free[0], bot=lvl)
    elif p_ == "/tr/kick":
        k = d.get("seat")
        if not host or r["phase"] != "wait" or not isinstance(k, int) or not (0 <= k < 4) or not r["ps"][k] or not r["ps"][k]["bot"]:
            return self.out(403, {"err": "Não dá para tirar esse lugar"})
        r["ps"][k] = None
    elif p_ == "/tr/swap":
        # trocar de lugar (escolher dupla) antes de começar
        k = d.get("seat")
        if r["phase"] != "wait" or i < 0 or not isinstance(k, int) or k not in tr_seats(r) or k == i:
            return self.out(409, {"err": "Não dá para trocar"})
        if r["ps"][k] and not r["ps"][k]["bot"]:
            return self.out(409, {"err": "Esse lugar é de outra pessoa"})
        r["ps"][i], r["ps"][k] = r["ps"][k], r["ps"][i]
        r["seats"][i], r["seats"][k] = r["seats"][k], r["seats"][i]
        me["seat"] = k
    elif p_ == "/tr/start":
        if not host or r["phase"] not in ("wait", "over"):
            return self.out(403, {"err": "Só quem criou a mesa pode começar"})
        for k in range(4):
            q = r["ps"][k]
            if q and not q["bot"] and not r["seats"][k]:
                r["ps"][k] = None
        if any(not r["ps"][k] for k in tr_seats(r)):
            return self.out(409, {"err": "Complete a mesa: chame alguém ou adicione robôs nos lugares vazios"})
        tr_start_game(r)
        LV[0] += 1
    elif p_ == "/tr/again":
        if not host or r["phase"] != "over":
            return self.out(403, {"err": "Só quem criou a mesa pode recomeçar"})
        for k in range(4):
            q = r["ps"][k]
            if q and not q["bot"] and not r["seats"][k]:
                r["ps"][k] = None
        r.update(phase="wait", last=None, result=None, score=[0, 0], vira=None, played=[], vazas=[], msg="")
        for q in r["ps"]:
            if q:
                q["hand"] = []
                q["away"] = False
    elif p_ == "/tr/play":
        err = tr_play(r, i, d.get("idx"), bool(d.get("cov")))
    elif p_ == "/tr/truco":
        err = tr_ask(r, i)
    elif p_ == "/tr/answer":
        err = tr_answer(r, i, d.get("a"))
    elif p_ == "/tr/onze":
        err = tr_onze(r, i, bool(d.get("play")))
    elif p_ == "/tr/sinal":
        if i < 0:
            return self.out(403, {"err": "Só quem está na mesa"})
        err = tr_sinal(r, i, d.get("k"))
    elif p_ == "/tr/say":
        if i < 0:
            return self.out(403, {"err": "Só quem está na mesa"})
        k = d.get("k")
        if not isinstance(k, int) or not (0 <= k < 12):
            return self.out(400, {"err": "inválido"})
        q = r["ps"][i]
        if q.get("say") and now() - q["say"]["t"] < 1.5:
            return self.out(200, {"err": "Calma! Espere um pouquinho"})
        q["say"] = {"k": k, "t": now()}
    else:
        return self.out(404, {"err": "não encontrado"})
    if err:
        return self.out(409, {"err": err})
    r["v"] += 1
    cond.notify_all()
    return self.out(200, {"ok": 1})


ICONS = {'/icon-192.png': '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', '/icon-512.png': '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', '/icon-maskable.png': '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', '/apple-touch-icon.png': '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'}


PAGE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="theme-color" content="#07090d">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon-192.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Jogos">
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
#rpl{position:absolute;left:10px;bottom:10px;z-index:3;min-height:36px;padding:0 14px;border-radius:999px;font-size:13px;background:rgba(10,12,18,.85);border:1px solid var(--line);color:#fff}#rpl[hidden]{display:none}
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
<div id="area"><canvas id="t" aria-label="Mesa de sinuca"></canvas><div id="msg"></div><button id="rpl" hidden title="Ver a última tacada de novo, em câmera lenta">↺ Replay</button></div>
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
.games{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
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
.home3{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
@media(max-width:820px){.home3{grid-template-columns:minmax(0,1fr)}}
.dlist{list-style:none;margin:0;padding:0;display:grid;gap:10px}
.dlist li{display:grid;grid-template-columns:28px minmax(0,1fr) auto;gap:10px;align-items:center}
.dlist .ck{width:28px;height:28px;border-radius:50%;border:2px solid rgba(255,255,255,.18);display:grid;place-items:center;font-size:14px;color:transparent}
.dlist li.ok .ck{background:var(--grn);border-color:var(--grn);color:#062b14;font-weight:900}
.dlist .dt{font-size:14px;font-weight:600;line-height:1.3}.dlist li.ok .dt{color:var(--mute);text-decoration:line-through}
.dlist .bar{height:5px;border-radius:4px;background:rgba(255,255,255,.08);margin-top:5px;overflow:hidden}.dlist .bar i{display:block;height:100%;background:linear-gradient(90deg,#ffb23e,#ff8a1f);border-radius:4px;transition:width .4s}
.dlist .rw2{font-size:12px;font-weight:800;color:#ffd36b;white-space:nowrap}
.dfoot{margin:12px 0 0;color:var(--mute);font-size:13px}
.ccard .prz{display:flex;gap:6px;flex-wrap:wrap;margin:2px 0 10px}.ccard .prz span{font-size:12px;font-weight:700;background:rgba(255,255,255,.06);border-radius:10px;padding:4px 8px}
.ccard .cline{margin:0 0 10px;font-size:14px;line-height:1.45}.ccard .cline b{color:#fff}
.ccard .vs{display:flex;align-items:center;gap:10px;background:rgba(255,255,255,.05);border-radius:14px;padding:10px 12px;margin:0 0 10px}
.ccard .vs b{flex:1;text-align:center;font-size:15px}.ccard .vs i{font-style:normal;color:var(--mute);font-weight:800;font-size:12px}
.ccard .cbtns{display:flex;gap:8px;flex-wrap:wrap}.ccard .cbtns button{flex:1;min-height:42px;border-radius:14px;font-size:14px}
.ccard .names{color:var(--mute);font-size:13px;margin:0 0 10px}
.box.wide{width:min(920px,96vw)}
.bracket{display:flex;gap:14px;overflow-x:auto;padding:4px 2px 12px;margin-bottom:14px;text-align:left}
.bracket .col{min-width:170px;display:flex;flex-direction:column;gap:10px;justify-content:space-around}
.bracket .col h4{margin:0 0 2px;font-size:12px;color:var(--mute);text-transform:uppercase;letter-spacing:.05em}
.bracket .m{background:rgba(255,255,255,.05);border-radius:12px;overflow:hidden;border:1px solid rgba(255,255,255,.06)}.bracket .m.me{border-color:#ffb23e}
.bracket .m div{padding:7px 10px;font-size:13px;display:flex;justify-content:space-between;gap:6px}.bracket .m div+div{border-top:1px solid rgba(255,255,255,.06)}
.bracket .m .w{font-weight:800;color:#fff}.bracket .m .l{color:var(--mute);text-decoration:line-through}.bracket .m small{color:var(--mute);font-size:11px}
#chatl{list-style:none;margin:0;padding:0;display:grid;gap:6px;max-height:230px;overflow-y:auto}
#chatl li{display:grid;grid-template-columns:30px minmax(0,1fr);gap:8px;align-items:start}
#chatl li .ini{width:30px;height:30px;font-size:13px}
#chatl li .bub{background:rgba(255,255,255,.06);border-radius:4px 14px 14px 14px;padding:6px 10px;font-size:14px;line-height:1.35;word-wrap:break-word;min-width:0}
#chatl li .bub b{font-size:12px;color:#ffd27a;margin-right:6px}#chatl li .bub small{color:var(--mute);font-size:11px;margin-left:6px}
#chatl li.mine{grid-template-columns:minmax(0,1fr)}#chatl li.mine .ini{display:none}#chatl li.mine .bub{background:rgba(47,211,107,.14);border-radius:14px 4px 14px 14px;justify-self:end;max-width:85%}
#chatl li.empty{display:block;color:var(--mute);font-size:13px}
.qph{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0 8px}.qph button{min-height:32px;font-size:12px;border-radius:999px;padding:0 10px}
#chatf{display:flex;gap:8px}#chatf input{flex:1;min-width:0;min-height:42px}#chatf button{min-height:42px;padding:0 16px}
.hist{list-style:none;margin:0;padding:0;display:grid;gap:5px;width:100%}.hist li{display:grid;grid-template-columns:24px 64px minmax(0,1fr) auto;gap:8px;align-items:center;background:rgba(255,255,255,.04);border-radius:10px;padding:6px 10px;font-size:13px}
.hist .r{font-weight:900;text-align:center;border-radius:7px;padding:1px 0}.hist .r.V,.hist .r.p1{background:rgba(47,211,107,.2);color:#8ff0b0}.hist .r.D{background:rgba(255,90,78,.18);color:#ff9a90}.hist .r.px{background:rgba(255,255,255,.08)}
.hist small{color:var(--mute)}.hist .pp{font-weight:800;font-size:12px}.hist .pp.up{color:#8ff0b0}.hist .pp.dn{color:#ff9a90}
.rival{background:linear-gradient(135deg,rgba(255,90,78,.14),rgba(255,182,72,.1));border:1px solid rgba(255,150,80,.35);border-radius:14px;padding:8px 14px;text-align:center;width:100%}
.nlist li .ni{flex:none!important;width:34px!important;height:34px!important;font-size:16px!important}
.ni.win{background:linear-gradient(135deg,#7ef0a8,#22b85c);color:#04210f}.ni.md{background:linear-gradient(135deg,#ffe29a,#ffb020)}.ni.lv{background:linear-gradient(135deg,#9cc9ff,#3a7bea);color:#fff}.ni.rk{background:linear-gradient(135deg,#ffd36b,#e8771a)}.ni.hi{background:rgba(255,255,255,.12);color:#fff}.ni.tr{background:linear-gradient(135deg,#ffb27a,#c8572a)}.ni.ch{background:linear-gradient(135deg,#c7a6ff,#7a4ff0);color:#fff}
.hoje{display:grid;gap:8px;padding:12px}
.hrow{display:flex;align-items:center;gap:12px;text-align:left;background:rgba(255,255,255,.04);border:1px solid var(--line);border-radius:16px;padding:10px 14px;min-height:58px;width:100%}
.hrow .hic{font-size:24px}.hrow .htx{flex:1;min-width:0;display:grid}.hrow .htx b{font-size:15px}.hrow .htx small{color:var(--mute);font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.hrow .hgo{font-size:24px;color:var(--mute)}
.mgrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.mgrid button{display:grid;justify-items:center;gap:4px;min-height:86px;border-radius:18px;font-size:14px}.mgrid button span{font-size:26px}.mgrid button.on{background:rgba(255,255,255,.1);border-color:var(--acc2)}
@media(max-width:560px){.mgrid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.msec{display:none}.msec.on{display:block}.msec>.card{margin-top:14px}
.howb{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}.howb button{min-height:56px;font-size:15px}
#chatfab{position:fixed;right:18px;bottom:22px;z-index:6;width:58px;height:58px;border-radius:50%;padding:0;display:grid;place-items:center;background:linear-gradient(135deg,#ffb648,#ff7a12);color:#241200;border:0;box-shadow:0 10px 26px rgba(0,0,0,.5)}
#chatfab svg{width:26px;height:26px}
#chatfab #chatn{position:absolute;top:-2px;right:-2px;min-width:22px;height:22px;border-radius:11px;background:#e5484d;color:#fff;font-size:12px;font-weight:800;display:grid;place-items:center;padding:0 5px;border:2px solid #0d0f14}
#chatfab #chatn[hidden]{display:none}
@media(max-width:820px){#chatfab{bottom:84px;right:14px;width:52px;height:52px}}
#chatdr{position:fixed;top:0;right:0;bottom:0;width:min(380px,100%);z-index:7;background:#12151c;border-left:1px solid var(--line);box-shadow:-20px 0 50px rgba(0,0,0,.5);display:flex;flex-direction:column;padding:14px;gap:8px;transform:translateX(105%);transition:transform .28s ease}
#chatdr.open{transform:none}
#chatdr .chd{display:flex;align-items:center;justify-content:space-between}#chatdr .chd h3{margin:0}
#chatdr #chatl{flex:1;max-height:none}
@media(max-width:560px){#chatdr{top:auto;height:78dvh;width:100%;border-left:0;border-top:1px solid var(--line);border-radius:22px 22px 0 0;transform:translateY(105%)}#chatdr.open{transform:none}}
.avbig{width:46px;height:46px;font-size:20px;display:grid;place-items:center;border-radius:50%;color:#fff;font-weight:800}.avbig.xl{width:76px;height:76px;font-size:34px}
.avsw{display:grid;place-items:center;height:70px;background:rgba(255,255,255,.04)!important;border-radius:14px}
.avtop{display:flex;align-items:center;gap:14px;margin-bottom:10px}.avtop b{font-size:18px;display:block}.avtop small{color:var(--mute);font-size:13px}
.avgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(78px,1fr));gap:8px;margin-top:10px}
.avit{display:grid;justify-items:center;gap:6px;padding:10px 4px;border-radius:14px;min-height:0;background:rgba(255,255,255,.04)}
.avit small{font-size:11px;color:var(--mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.avit.eq{border-color:var(--grn);background:rgba(47,211,107,.1)}.avit.eq small{color:#8ff0b0}
.avit.lockd small{color:#ffd27a;font-weight:800}
.callrow{display:flex;gap:6px;margin-top:12px;flex-wrap:wrap;align-items:center}.callrow span{font-size:13px;color:var(--mute);font-weight:700;margin-right:2px}.callrow button{min-height:34px;font-size:13px;border-radius:999px;padding:0 14px}
.appcard{display:flex;align-items:center;gap:14px}.appcard img{width:54px;height:54px;border-radius:14px;flex:none;box-shadow:0 6px 16px rgba(0,0,0,.4)}.appcard>div{flex:1;min-width:0}.appcard h3{margin:0 0 2px}.appcard p{margin:0;color:var(--mute);font-size:13px}
.appbtns{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}.appbtns button{min-height:40px;font-size:14px;border-radius:12px;padding:0 14px}
#apphint{margin:10px 0 0;color:var(--mute);font-size:13px;line-height:1.45}
#iosov .box ol{text-align:left;margin:0 0 14px;padding-left:22px;line-height:1.7}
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
 #nav{left:0;right:0;bottom:0;display:grid;grid-template-columns:repeat(5,1fr);border-top:1px solid var(--line);padding:6px 6px max(6px,env(safe-area-inset-bottom))}
 #nav .brand{display:none}
 #nav button{flex-direction:column;gap:2px;font-size:11px;min-height:54px;padding:0}
 .home2{grid-template-columns:minmax(0,1fr)}
 #nstack{top:auto;bottom:86px;left:50%;right:auto;transform:translateX(-50%)}
}
@media(max-width:560px){.games{grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}.g-truco .tfan{--cw:34px}.games .gchips{display:none}.games .gi p{font-size:11px!important}.games .gi{padding:8px 8px 10px!important}.games .gi h3{font-size:16px!important}.g-poker .cfan{--cw:38px!important}.game{grid-template-rows:110px auto;border-radius:20px}.gi{padding:10px 12px 12px;gap:6px}.gi h3{font-size:18px}.gi p{font-size:12px}.gi button{min-height:44px;font-size:16px}.g-poker .cfan{--cw:46px}.ab{width:26px;height:26px}.hi{font-size:22px}.hx .xpb{max-width:none}}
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
<button data-tab="more"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg><span>Mais</span></button>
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
<article class="game g-truco"><div class="art"><div class="tfan" id="tfan"></div></div><div class="gi"><h3>Truco</h3><p>Paulista · 1x1 ou 2x2</p><div class="gchips" id="gcTruco"></div><button class="o" id="playTruco">Jogar</button></div></article>
</div>
<div class="card hoje"><button class="hrow" data-go="more" data-sec="des"><span class="hic">🎯</span><span class="htx"><b>Desafios de hoje</b><small id="hDes">...</small></span><span class="hgo">›</span></button><button class="hrow" data-go="more" data-sec="camp"><span class="hic">🏆</span><span class="htx"><b>Campeonato da semana</b><small id="hCamp">...</small></span><span class="hgo">›</span></button></div>
<div class="card appcard" id="instcard" hidden><img src="/icon-192.png" alt=""><div><h3>Instale o app</h3><p>Abre em tela cheia, com ícone no celular, e avisa quando te chamarem.</p><div class="appbtns"><button class="o" id="instgo">Instalar</button><button id="instno">Agora não</button></div></div></div>
<div class="home2">
<div class="card"><h3><span class="dot"></span>Online agora <span class="cnt" id="cnt"></span></h3><div class="onrow" id="onrow"></div><p class="invite-hint" id="onhint">Toque em alguém para chamar para uma partida.</p><div class="callrow"><span>🔔 Avisar a turma:</span><button id="callPool" title="Avisa no celular quem ativou os avisos">Sinuca</button><button id="callPoker" title="Avisa no celular quem ativou os avisos">Poker</button><button id="callTruco" title="Avisa no celular quem ativou os avisos">Truco</button></div></div>
<div class="card"><h3>Mesas rolando</h3><ul id="rlist"><li class="empty">Nenhuma partida agora.</li></ul></div>
</div>
</section>
<section class="tab" id="t-rank">
<h2 class="hi">Ranking <small id="season"></small></h2>
<div class="card"><div class="tabs"><button class="on" data-rg="pool">Sinuca</button><button data-rg="poker">Poker</button><button data-rg="truco">Truco</button></div><div class="tabs"><button class="on" data-rk="mes">Do mês</button><button data-rk="geral">Geral</button></div><div id="podium"></div><ul id="rank"><li class="empty">Ninguém jogou ainda. Seja o primeiro!</li></ul><div id="champs"></div></div>
</section>
<section class="tab" id="t-prof"><div class="card" id="avcard"><h3>Seu avatar</h3><div id="avedit"></div></div><div class="card" id="profbox"><p class="xpt">Carregando...</p></div></section>
<section class="tab" id="t-more"><h2 class="hi">Mais</h2>
<div class="mgrid"><button data-sec="des"><span>🎯</span>Desafios</button><button data-sec="camp"><span>🏆</span>Campeonato</button><button data-sec="how"><span>📖</span>Como jogar</button><button data-sec="cfg"><span>⚙️</span>Configurações</button></div>
<div class="msec" id="sec-des">
<div class="card" id="dcard"><h3>🎯 Desafios de hoje <span class="cnt" id="dcnt"></span></h3><ul class="dlist" id="dlist"></ul><p class="dfoot" id="dfoot"></p></div>
</div>
<div class="msec" id="sec-camp"><div class="card ccard" id="ccard"><h3>🏆 Campeonato da semana <span class="cnt" id="cstate"></span></h3><div id="cbody"><p class="invite-hint">Carregando...</p></div></div></div>
<div class="msec" id="sec-how"><div class="card"><h3>Como jogar</h3><div class="howb"><button data-how="pool">🎱 Sinuca</button><button data-how="poker">♠ Poker</button><button data-how="truco">♣ Truco</button></div></div></div>
<div class="msec" id="sec-cfg"><div class="card"><div class="appcard"><img src="/icon-192.png" alt=""><div><h3>App e avisos</h3><p id="appst">Jogos da Turma no seu celular.</p></div></div><div class="appbtns"><button class="o" id="instbtn">Instalar app</button><button id="pushbtn">Avisos: desligados</button></div><p id="apphint"></p></div><div class="card"><h3>Conta</h3><button id="logout">Trocar de jogador</button><button id="psom">Som: ligado</button></div></div>
</section>
<section class="tab" id="t-shop"><h2 class="hi">Lojinha <small>Você tem <span class="coins" id="scoins2">0</span> moedas. Ganhe jogando, vencendo e com medalhas.</small></h2><div class="card"><div class="tabs"><button class="on" data-st="cue">Tacos</button><button data-st="mesa">Mesas</button><button data-st="av">Ícones</button><button data-st="avc">Cores</button><button data-st="avf">Molduras</button></div><div class="shopg" id="shopg2"></div></div></section>
</main>
<button id="chatfab" aria-label="Papo da turma"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M4 5h16v11H9l-5 4z"/></svg><span id="chatn" hidden></span></button>
<div id="chatdr" aria-hidden="true"><div class="chd"><h3>💬 Papo da turma</h3><button id="chatx" class="ib" aria-label="Fechar">✕</button></div><ul id="chatl"><li class="empty">Ninguém falou nada ainda. Puxe o assunto!</li></ul><div class="qph" id="qph"></div><form id="chatf" autocomplete="off"><input id="chati" maxlength="140" placeholder="Mande uma mensagem para a turma"><button class="o" aria-label="Enviar">Enviar</button></form></div>
</div>
</div>
<div id="nstack"></div>
</section>
<div class="ov" id="who"><div class="box" id="whobox"></div></div>
<div class="ov" id="campov"><div class="box wide"><h2>🏆 Chaves do campeonato</h2><div class="bracket" id="bracket"></div><button id="campx" class="o">Fechar</button></div></div>
<div class="ov" id="iosov"><div class="box"><h2>Instalar no iPhone</h2><ol><li>No Safari, toque em <b>Compartilhar</b> (o quadrado com a seta para cima).</li><li>Escolha <b>Adicionar à Tela de Início</b>.</li><li>Toque em <b>Adicionar</b>. Depois abra o jogo pelo ícone novo.</li></ol><p class="xpt" style="margin:0 0 14px">Para receber avisos no iPhone, ative-os abrindo o jogo pelo ícone.</p><button id="iosx" class="o">Entendi</button></div></div>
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
<div class="ov" id="shop"><div class="box wide"><h2>Lojinha</h2><p style="text-align:center">Você tem <span class="coins" id="scoins">0</span> moedas. Ganhe jogando, vencendo e com medalhas.</p><div class="tabs"><button class="on" data-st="cue">Tacos</button><button data-st="mesa">Mesas</button><button data-st="av">Ícones</button><button data-st="avc">Cores</button><button data-st="avf">Molduras</button></div><div class="shopg" id="shopg"></div><button id="shopx">Fechar</button></div></div>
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
.felt{position:relative;width:min(100%,calc((100dvh - 360px)*1.9));aspect-ratio:1.9;border-radius:999px;background:radial-gradient(ellipse at 50% 38%,rgba(255,255,240,.16),transparent 58%),url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='180' height='180'><filter id='n'><feTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2' stitchTiles='stitch'/><feColorMatrix values='0 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 .11 0'/></filter><rect width='100%' height='100%' filter='url(%23n)'/></svg>"),radial-gradient(ellipse at 50% 45%,#1f9c5e,#14794b 52%,#0c5233 82%,#083d25);box-shadow:0 0 0 4px #8a5a2c,0 0 0 6px #4a2c14,0 0 0 26px #1c0f07,0 30px 70px rgba(0,0,0,.65),inset 0 0 80px rgba(0,0,0,.55)}
.felt::after{content:"";position:absolute;inset:-26px;border-radius:999px;padding:20px;background:linear-gradient(180deg,rgba(255,255,255,.2),rgba(255,255,255,0) 22%,rgba(0,0,0,0) 72%,rgba(0,0,0,.45)),radial-gradient(ellipse at 50% 0%,#6e432a,#3e2416 45%,#1f120a 85%);-webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none;z-index:0}
.flogo{position:absolute;left:50%;top:30%;transform:translate(-50%,-50%);font-weight:900;letter-spacing:.32em;font-size:clamp(9px,1.5vw,15px);color:rgba(255,255,255,.07);white-space:nowrap;pointer-events:none;text-transform:uppercase}
.felt::before{content:"";position:absolute;inset:9%;border-radius:999px;border:2px solid rgba(255,255,255,.08)}
.mid{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);display:grid;justify-items:center;gap:8px;width:70%}
#pkpot{font-weight:800;font-size:15px;background:rgba(0,0,0,.35);border-radius:999px;padding:3px 14px;display:flex;align-items:center;gap:6px}
#pkboard{display:flex;gap:6px;justify-content:center;min-height:calc(var(--cw)*1.4)}
#pkban{font-weight:700;font-size:14px;text-align:center;background:rgba(0,0,0,.45);border-radius:12px;padding:4px 12px;max-width:100%}
#pkban:empty{display:none}#pkban.win{background:linear-gradient(135deg,rgba(255,182,72,.9),rgba(255,122,18,.9));color:#241200}
:root{--cw:46px}
.cd{width:var(--cw);height:calc(var(--cw)*1.4);border-radius:calc(var(--cw)*.11);background:linear-gradient(160deg,#ffffff,#f6f3ea);color:#17181c;position:relative;box-shadow:0 1px 0 rgba(0,0,0,.25),0 4px 10px rgba(0,0,0,.45);flex:none;font-family:Georgia,'Times New Roman',serif;font-weight:700;overflow:hidden;border:1px solid #d6d1c4}
.cd.red{color:#c81f2a}
.cd .ix{position:absolute;left:calc(var(--cw)*.06);top:calc(var(--cw)*.05);display:grid;justify-items:center;font-size:calc(var(--cw)*.28);line-height:.95;letter-spacing:-.04em;z-index:1}
.cd .ix i{font-style:normal;font-size:calc(var(--cw)*.22)}
.cd .ix.ix2{left:auto;top:auto;right:calc(var(--cw)*.06);bottom:calc(var(--cw)*.05);transform:rotate(180deg)}
.cd .pips{position:absolute;inset:12% 20%}
.cd .pips b{position:absolute;transform:translate(-50%,-50%);font-size:calc(var(--cw)*.24);line-height:1;font-weight:400}
.cd .pips b.u{transform:translate(-50%,-50%) rotate(180deg)}
.cd .ace{position:absolute;inset:0;display:grid;place-items:center;font-size:calc(var(--cw)*.62);line-height:1}
.cd .face{position:absolute;inset:13% 17%;border-radius:3px;overflow:hidden}
.cd .face svg{width:100%;height:100%;display:block}
.cd .ctr{display:none;position:absolute;right:calc(var(--cw)*.08);bottom:calc(var(--cw)*.04);font-size:calc(var(--cw)*.5);line-height:1}
.st:not(.p0) .hc .cd .ix,.htab .mini .cd .ix,.cd.sm .ix{font-size:calc(var(--cw)*.42);font-family:Arial,sans-serif;font-weight:800;left:calc(var(--cw)*.08)}
.st:not(.p0) .hc .cd .ix i,.htab .mini .cd .ix i,.cd.sm .ix i{display:none}
.st:not(.p0) .hc .cd .pips,.st:not(.p0) .hc .cd .face,.st:not(.p0) .hc .cd .ace,.st:not(.p0) .hc .cd .ix2,.htab .mini .cd .pips,.htab .mini .cd .face,.htab .mini .cd .ace,.htab .mini .cd .ix2,.cd.sm .pips,.cd.sm .face,.cd.sm .ace,.cd.sm .ix2{display:none}
.st:not(.p0) .hc .cd .ctr,.htab .mini .cd .ctr,.cd.sm .ctr{display:block}
@media(max-width:700px){#pkboard .cd .ix{font-size:calc(var(--cw)*.42);font-family:Arial,sans-serif;font-weight:800}#pkboard .cd .ix i,#pkboard .cd .pips,#pkboard .cd .face,#pkboard .cd .ace,#pkboard .cd .ix2{display:none}#pkboard .cd .ctr{display:block}}
.cd.bk{background:radial-gradient(circle at 50% 50%,rgba(255,255,255,.12),transparent 60%),repeating-linear-gradient(45deg,rgba(255,255,255,.16) 0 1px,transparent 1px 5px),repeating-linear-gradient(-45deg,rgba(255,255,255,.16) 0 1px,transparent 1px 5px),#a5161f;border:1px solid #fff;box-shadow:inset 0 0 0 calc(var(--cw)*.06) #fff,inset 0 0 0 calc(var(--cw)*.08) #a5161f,0 4px 10px rgba(0,0,0,.45)}
.cd.bk i{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:42%;aspect-ratio:1;border-radius:50%;background:#fff;color:#a5161f;display:grid;place-items:center;font-style:normal;font-size:calc(var(--cw)*.24);font-family:Arial,sans-serif}
.cd.bk i::before{content:"♠"}
.cd.slot{background:rgba(255,255,255,.07);box-shadow:inset 0 0 0 2px rgba(255,255,255,.12)}
.cd.new{animation:flip .45s ease-out}
@keyframes flip{from{transform:rotateY(90deg) translateY(-12px);opacity:.2}}
.cd.hl{border-color:#ffd24a;box-shadow:0 0 0 2px #ffd24a,0 0 16px 3px rgba(255,200,60,.85);transform:translateY(-5px);animation:glow 1.6s ease-in-out infinite}
@keyframes glow{50%{box-shadow:0 0 0 2px #ffe58a,0 0 26px 7px rgba(255,200,60,.95)}}
.cd.dim{filter:brightness(.62) saturate(.7)}
.hc.pre-g .cd{box-shadow:0 0 0 3px #2fd36b,0 0 14px rgba(47,211,107,.7)}.hc.pre-y .cd{box-shadow:0 0 0 3px #ffc94a,0 0 14px rgba(255,201,74,.6)}.hc.pre-r .cd{box-shadow:0 0 0 3px #ff5a4e,0 0 12px rgba(255,90,78,.5)}
.hname{background:rgba(10,12,16,.9);border:1px solid #ffd24a;color:#ffe3a1;font-weight:800;font-size:13px;border-radius:999px;padding:2px 12px;white-space:nowrap;margin-top:2px}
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
.bt{position:absolute;display:flex;align-items:flex-end;gap:5px;font-weight:800;font-size:13px;color:#ffe3a1;transform:translate(-50%,-50%);z-index:1;text-shadow:0 1px 2px #000}
.bt b{background:rgba(0,0,0,.5);border-radius:999px;padding:0 7px;line-height:18px}
.stk{display:inline-flex;align-items:flex-end;gap:1px}
.stk .col{position:relative;width:20px;display:inline-block}
.ch{position:absolute;left:0;width:20px;height:15px;border-radius:50%;background:radial-gradient(ellipse at 50% 46%,var(--cc) 0 36%,rgba(255,255,255,.85) 37% 42%,var(--cc) 43% 60%,transparent 61%),repeating-conic-gradient(from 8deg,var(--cs,#fff) 0 14deg,var(--cc) 14deg 45deg);box-shadow:0 2px 0 rgba(0,0,0,.55),inset 0 -1px 0 rgba(0,0,0,.25)}
#pkpot{flex-direction:column;gap:4px;background:none;padding:0}
#pkpot>span:last-child{background:rgba(0,0,0,.45);border-radius:999px;padding:2px 12px}
.pkchip{width:16px;height:16px;border-radius:50%;background:radial-gradient(circle,#fff 0 28%,#e8771a 30% 60%,#fff 62% 70%,#e8771a 72%);box-shadow:0 1px 3px rgba(0,0,0,.5);display:inline-block}
.bt.p0{left:50%;top:76%}.bt.p1{left:24%;top:70%}.bt.p2{left:24%;top:30%}.bt.p3{left:50%;top:22%}.bt.p4{left:76%;top:30%}.bt.p5{left:76%;top:70%}
.dl{position:absolute;width:26px;height:26px;border-radius:50%;background:radial-gradient(circle,#fff 0 58%,#e9e9e9 60% 70%,#fff 72%);border:1px solid #bdbdbd;color:#111;font-size:12px;font-weight:900;font-family:Arial,sans-serif;display:grid;place-items:center;box-shadow:0 2px 6px rgba(0,0,0,.5);transform:translate(-50%,-50%);z-index:3;transition:left .5s,top .5s}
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
.lh{text-align:left;margin-bottom:10px}.lh>b{font-size:14px;color:#ffd27a}.lh ul{list-style:none;margin:6px 0 0;padding:0;display:grid;gap:4px}.lh li{display:flex;align-items:center;gap:8px;justify-content:space-between;background:rgba(255,255,255,.04);border-radius:10px;padding:4px 10px;font-size:13px}.lh em{font-style:normal}
.avemo{font-size:1.05em;line-height:1;filter:drop-shadow(0 1px 1px rgba(0,0,0,.35))}
.htab{display:grid;gap:6px}.htab div{display:grid;grid-template-columns:120px minmax(0,1fr);gap:8px;align-items:center;font-size:13px}
.htab .mini{display:flex;gap:2px;--cw:22px}.htab b{font-size:13px}
.steps{display:grid;gap:8px;text-align:left}.steps div{display:grid;grid-template-columns:28px minmax(0,1fr);gap:8px}.steps i{font-style:normal;width:26px;height:26px;border-radius:50%;background:var(--acc);color:#241200;display:grid;place-items:center;font-weight:800}
.places{display:grid;gap:6px}.places div{display:flex;align-items:center;gap:10px;background:rgba(255,255,255,.05);border-radius:12px;padding:6px 10px}.places b{width:28px;text-align:center}
@media(max-width:900px){#pkmain{grid-template-columns:minmax(0,1fr)}#pkhelp{order:2;max-height:30dvh}}
@media(max-width:700px){:root{--cw:34px}#pkt{padding:40px 44px 70px}.felt{width:100%}.st{width:96px}.st .av{width:40px;height:40px}.st .nb{min-width:76px;padding:1px 6px}.st .nb b,.st .nb span{font-size:11px}.st .hc{--cw:22px}.st.p0 .hc{--cw:46px}.tag{font-size:10px}#pktop .tgl span{display:none}.acts2 button{min-height:48px;font-size:15px}}
@media(max-width:900px){#pkhelp{max-height:132px;padding:10px 12px;gap:6px}#pkhelp .coach,#pkhelp .hbtn,#pkhelp .mlab{display:none}#pkhelp.open{max-height:46dvh}#pkhelp.open .coach,#pkhelp.open .hbtn{display:flex}#pkhelp.open .coach{display:block}#pkhelp .hand{font-size:17px}#pkhelp .sug{padding:6px 10px;font-size:13px}#pkhelp .sug b{font-size:14px}.more{display:block!important}}
#pkhelp{position:relative}
@media(max-width:700px){.hname{display:none}#pkban{font-size:12px;padding:3px 10px}}
@media(max-width:900px){#pkhelp:not(.open)>div:nth-of-type(n+4){display:none}#pkhelp .vbox{padding:6px 9px;gap:4px}}
.vbox{background:rgba(255,255,255,.04);border:1px solid var(--line);border-radius:14px;padding:9px 11px;display:grid;gap:6px}
.vbox .lbl{font-size:12px;color:var(--mute);font-weight:700}
.vbox small{font-size:12px;color:#cfd6e2;line-height:1.35}.vbox small b{color:#fff}
.sug2{background:rgba(47,211,107,.1);border-color:rgba(47,211,107,.45)}.sug2>b{font-size:18px;color:#8ff0b0}
.seg{display:grid;grid-template-columns:repeat(4,1fr);gap:4px}.seg i{height:10px;border-radius:5px;background:rgba(255,255,255,.1)}
.seg.l1 i:nth-child(-n+1){background:#ff5a4e}.seg.l2 i:nth-child(-n+2){background:#ffb648}.seg.l3 i:nth-child(-n+3){background:#b5e35a}.seg.l4 i{background:#2fd36b}
.ghosts{display:flex;gap:3px;flex-wrap:wrap;align-items:center;--cw:24px}.ghosts .cd{opacity:.8;border:1.5px dashed #ff8fb0;box-shadow:none}.more2{font-size:12px;color:var(--mute);font-weight:800}
.vs2{display:grid;grid-template-columns:auto minmax(0,1fr) 36px;gap:4px 8px;align-items:center;font-size:12px;color:var(--mute)}.vs2 b{color:#fff;text-align:right}
.b2{height:8px;border-radius:4px;background:rgba(255,255,255,.08);overflow:hidden}.b2 i{display:block;height:100%;border-radius:4px}
.okv{color:#8ff0b0!important;font-weight:700}.nov{color:#ff9a90!important;font-weight:700}
#pkbar button.sugg{outline:3px solid #8ff0b0;outline-offset:2px;position:relative;animation:sugp 1.4s ease-in-out infinite}
#pkbar button.sugg::after{content:"sugerido";position:absolute;top:-11px;left:50%;transform:translateX(-50%);background:#2fd36b;color:#062b14;font-size:11px;font-weight:800;border-radius:8px;padding:1px 8px;line-height:16px}
@keyframes sugp{50%{outline-color:rgba(143,240,176,.35)}}.more{display:none;position:absolute;right:10px;top:8px;min-height:28px;font-size:12px;padding:0 10px;z-index:1}
@media(orientation:portrait) and (max-width:700px){#pkmain{grid-template-rows:minmax(0,1fr) auto;padding:8px;gap:8px}#pkt{padding:34px 40px 64px}.felt{width:min(100%,max(230px,calc((100dvh - 430px)*.62)));aspect-ratio:.62}.st.p1{left:6%;top:72%}.st.p2{left:6%;top:30%}.st.p4{left:94%;top:30%}.st.p5{left:94%;top:72%}.st.p3{top:3%}.bt.p1{left:26%;top:66%}.bt.p2{left:26%;top:36%}.bt.p3{top:16%}.bt.p4{left:74%;top:36%}.bt.p5{left:74%;top:66%}.bt.p0{top:80%}.dl.p0{left:68%;top:90%}.mid{width:86%}}

/* ================= TRUCO ================= */
#tr{position:fixed;inset:0;z-index:2;display:grid;grid-template-rows:auto minmax(0,1fr) auto;background:radial-gradient(900px 500px at 50% 0,rgba(255,160,60,.12),transparent 70%),var(--bg)}
#tr[hidden]{display:none}
#trtop{display:flex;align-items:center;gap:10px;padding:8px 12px;padding-top:max(8px,env(safe-area-inset-top));background:var(--glass);border-bottom:1px solid var(--line)}
#trtop .tt{flex:1;min-width:0}#trtop .tt b{display:block;font-size:16px}#trtop .tt small{color:var(--mute);font-size:12px}
#trmain{display:grid;grid-template-columns:minmax(0,1fr) 280px;gap:12px;padding:12px;min-height:0}
#trmain.nohelp{grid-template-columns:minmax(0,1fr)}
#trt{position:relative;min-height:0;display:grid;place-items:center;padding:64px 80px 96px}
#trt .felt{width:min(100%,calc((100dvh - 380px)*1.7));aspect-ratio:1.7}
#trscore{position:absolute;left:10px;top:8px;display:flex;align-items:center;gap:10px;background:rgba(8,10,14,.9);border:1px solid var(--line);border-radius:16px;padding:6px 12px;z-index:4;white-space:nowrap}
#trscore .tm{display:grid;justify-items:center;line-height:1.05}#trscore .tm b{font-size:24px}#trscore .tm small{font-size:11px;color:var(--mute);font-weight:700}
#trscore .tm.us b{color:#4ce38a}#trscore .tm.them b{color:#ff9b54}
#trscore .x{color:var(--mute);font-weight:800}
#trscore .val{background:linear-gradient(135deg,#ffb648,#ff7a12);color:#241200;font-weight:900;border-radius:10px;padding:3px 9px;font-size:13px}
#trscore .vz{display:flex;gap:4px}#trscore .vz i{width:12px;height:12px;border-radius:50%;background:rgba(255,255,255,.12);display:grid;place-items:center;font-style:normal;font-size:9px;font-weight:900}
#trscore .vz i.w{background:#2fd36b;color:#062b14}#trscore .vz i.l{background:#ff5a4e}#trscore .vz i.e{background:#8a90a0;color:#111}
.trmid{position:absolute;inset:0;pointer-events:none}
#trvira{position:absolute;left:27%;top:50%;transform:translate(-50%,-50%);display:grid;justify-items:center;gap:4px;--cw:48px;z-index:2}
#trvira .deck{position:relative}#trvira .deck .cd.bk{position:absolute;left:4px;top:-4px;transform:rotate(8deg)}#trvira .deck .vc{position:relative;transform:rotate(-6deg)}
#trvira small{font-size:11px;font-weight:800;background:rgba(0,0,0,.5);border-radius:999px;padding:1px 9px;color:#ffe3a1;white-space:nowrap}
#trplay{position:absolute;left:50%;top:50%;width:0;height:0;--cw:56px}
#trplay .pc{position:absolute;transform:translate(-50%,-50%);transition:transform .3s}
#trplay .pc.p0{left:0;top:58px}#trplay .pc.p1{left:74px;top:0}#trplay .pc.p2{left:0;top:-58px}#trplay .pc.p3{left:-74px;top:0}
#trplay .pc.win .cd{box-shadow:0 0 0 3px #ffd24a,0 0 22px 6px rgba(255,200,60,.9)}
#trplay .pc .cd{animation:trin .3s ease-out}
@keyframes trin{from{transform:translateY(30px) scale(.8);opacity:.2}}
#trban{position:absolute;left:50%;top:36%;transform:translate(-50%,-50%);z-index:5;font-weight:900;text-align:center;pointer-events:none}
#trban:empty{display:none}
#trban.big{font-size:clamp(22px,4vw,40px);color:#fff;text-shadow:0 4px 0 #b3262d,0 8px 20px rgba(0,0,0,.7);animation:trpop .5s cubic-bezier(.3,1.6,.5,1)}
#trban.res{font-size:15px;background:linear-gradient(135deg,rgba(255,182,72,.95),rgba(255,122,18,.95));color:#241200;border-radius:14px;padding:6px 14px;max-width:80%}
@keyframes trpop{from{transform:translate(-50%,-50%) scale(.3);opacity:0}}
.ts{position:absolute;display:grid;justify-items:center;gap:3px;transform:translate(-50%,-50%);width:150px;z-index:3}
.ts.p0{left:20%;top:97%}.ts.p1{left:100%;top:50%}.ts.p2{left:50%;top:0}.ts.p3{left:0;top:50%}
.ts .av{width:50px;height:50px}.ts .av b{border-width:3px}
.ts.turn .av{background:conic-gradient(var(--c) calc(var(--p)*1%),rgba(255,255,255,.1) 0)}
.ts .nb{background:rgba(8,10,14,.9);border:2px solid var(--tc,#555);border-radius:12px;padding:2px 10px;text-align:center;min-width:100px;max-width:150px}
.ts .nb b{display:block;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ts .nb span{font-size:11px;font-weight:800;color:var(--tc)}
.ts.us{--tc:#4ce38a}.ts.them{--tc:#ff9b54}
.ts.turn .nb{box-shadow:0 0 16px var(--tc)}
.ts .backs{display:flex;--cw:26px;position:absolute;top:-10px;left:50%;transform:translateX(26px)}
.ts .backs .cd{margin-left:-12px}.ts .backs .cd:first-child{margin-left:0}
.ts.p0 .backs{display:none}
.ts .say{z-index:6}
.ts .tlog{font-size:11px;font-weight:900;border-radius:999px;padding:1px 9px;background:#c8333a;color:#fff;white-space:nowrap;animation:trpop2 .4s}
@keyframes trpop2{from{transform:scale(.4)}}
.ts .kick{right:22px}
.empty2{border:2px dashed rgba(255,255,255,.2);border-radius:16px;padding:10px 6px;color:var(--mute);font-size:12px;font-weight:700;width:120px;text-align:center;background:rgba(0,0,0,.15)}
button.empty2{cursor:pointer;min-height:0}
#trhand{position:absolute;left:50%;bottom:-6px;transform:translate(-50%,100%);display:flex;gap:10px;--cw:74px;z-index:4}
#trhand .cd{cursor:default;transition:transform .2s,box-shadow .2s}
#trhand.can .cd{cursor:pointer}
#trhand.can .cd:hover{transform:translateY(-12px)}
#trhand .cd.mani::after{content:"manilha";position:absolute;left:50%;bottom:-2px;transform:translate(-50%,100%);font:800 10px Arial,sans-serif;color:#241200;background:#ffd24a;border-radius:6px;padding:0 6px;white-space:nowrap}
#trhand .cd.mani{box-shadow:0 0 0 2px #ffd24a,0 0 14px rgba(255,210,74,.7)}
#trhand .cd.sugc{box-shadow:0 0 0 3px #2fd36b,0 0 22px 6px rgba(47,211,107,.75);transform:translateY(-10px);animation:sugp2 1.4s ease-in-out infinite}
#trhand .cd.sugc::before{content:"sugerida";position:absolute;left:50%;top:-4px;transform:translate(-50%,-100%);font:800 10px Arial,sans-serif;color:#062b14;background:#2fd36b;border-radius:6px;padding:0 6px;z-index:2}
@keyframes sugp2{50%{box-shadow:0 0 0 3px #8ff0b0,0 0 10px 2px rgba(47,211,107,.4)}}
#trhand .pw{position:absolute;right:4px;top:4px;font:800 10px Arial,sans-serif;color:#6b6f7a}
#trpartner{display:none}#trpartner.partner{display:flex;gap:4px;position:absolute;--cw:40px;right:3%;top:8%;z-index:4}
#trpartner.partner::before{content:"Cartas do parceiro";position:absolute;top:-18px;left:0;font-size:11px;font-weight:800;color:#ffe3a1;white-space:nowrap}
#trhelp{background:var(--glass);border:1px solid var(--line);border-radius:20px;padding:14px;display:grid;gap:10px;align-content:start;overflow-y:auto;min-height:0;position:relative}
#trhelp[hidden]{display:none}
.order{display:flex;gap:2px;flex-wrap:wrap}.order span{font:800 12px Arial,sans-serif;background:rgba(255,255,255,.08);border-radius:6px;padding:3px 6px}.order span.m{background:#ffd24a;color:#241200}
.suits{display:flex;gap:6px;font-size:12px;color:#cfd6e2;flex-wrap:wrap}.suits b{color:#fff}
#trbar{padding:10px 12px;padding-bottom:max(10px,env(safe-area-inset-bottom));background:var(--glass);border-top:1px solid var(--line);display:grid;gap:8px}
.tracts{display:flex;gap:8px;justify-content:center;flex-wrap:wrap}
.tracts button{min-height:52px;font-size:17px;padding:0 20px;border-radius:16px}
.tracts .tru{background:linear-gradient(#ff5a4e,#c8222c);color:#fff;font-weight:900;letter-spacing:.04em;border:0}
.tracts .acc{background:linear-gradient(#3fdc86,#1fb45a);color:#03210f;border:0}
.tracts .flee{background:linear-gradient(#5b6270,#3a3f4a);color:#fff;border:0}
.sig{position:absolute;bottom:calc(100% + 6px);left:50%;transform:translateX(-50%);width:max-content;min-width:70px;background:#fff;color:#16181d;border-radius:16px;padding:4px 10px;display:grid;justify-items:center;box-shadow:0 8px 20px rgba(0,0,0,.5);animation:pop .3s cubic-bezier(.3,1.6,.5,1);z-index:7;white-space:nowrap}
.sig b{font-size:30px;line-height:1.1}.sig small{font-size:11px;font-weight:800}
.sig.spy{background:#2a1a0a;color:#ffd27a;border:2px dashed #ff9b54}.sig.mine{background:#e8fff0}
.sig::after{content:"";position:absolute;left:50%;top:100%;transform:translateX(-50%);border:6px solid transparent;border-top-color:#fff}.sig.spy::after{border-top-color:#ff9b54}
#trpal{position:absolute;left:12px;bottom:150px;z-index:12;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;background:rgba(20,23,30,.97);border:1px solid var(--line);border-radius:18px;padding:10px;box-shadow:0 18px 40px rgba(0,0,0,.6);width:min(400px,calc(100% - 24px))}
#trpal[hidden]{display:none}#trpal button{min-height:44px;font-size:13px;padding:0 4px;border-radius:12px}
#trpal.sigpal{grid-template-columns:repeat(4,minmax(0,1fr))}#trpal.sigpal button{display:grid;justify-items:center;gap:2px;min-height:62px;font-size:11px}#trpal.sigpal button span{font-size:24px}
.sigh{grid-column:1/-1;font-weight:800;font-size:13px}.sigh small{display:block;color:var(--mute);font-weight:600}
.sigl{display:flex;flex-wrap:wrap;gap:4px}.sigl span{font-size:12px;background:rgba(255,255,255,.06);border-radius:8px;padding:2px 7px}
.tracts button.mine{outline:3px solid #ffd24a;outline-offset:2px}
.trask small{display:block;font-size:13px;font-weight:600;color:#cfd6e2;margin-top:4px}
.tracts .cov.on{background:rgba(255,201,74,.2);border-color:#ffc94a;color:#ffe3a1}
#trbar .sugg{outline:3px solid #8ff0b0;outline-offset:2px;position:relative;animation:sugp 1.4s ease-in-out infinite}
#trbar .sugg::after{content:"sugerido";position:absolute;top:-11px;left:50%;transform:translateX(-50%);background:#2fd36b;color:#062b14;font-size:11px;font-weight:800;border-radius:8px;padding:1px 8px;line-height:16px}
.trask{text-align:center;font-weight:800;font-size:16px}.trask b{color:#ff9b54}
.modes{display:flex;gap:4px;background:rgba(0,0,0,.25);border-radius:12px;padding:3px}.modes button{min-height:36px;font-size:13px;padding:0 12px;border:0;background:transparent;color:var(--mute)}.modes button.on{background:rgba(255,255,255,.12);color:#fff}
.g-truco .art{background:radial-gradient(ellipse at 50% 45%,#c2753a,#8a4a1f 60%,#5a2c10);box-shadow:inset 0 0 0 10px #3b1d0b,inset 0 0 0 12px #1f0e05}
.g-truco .tfan{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);--cw:52px;display:flex}
.g-truco .tfan .cd{margin-left:-14px}.g-truco .tfan .cd:nth-child(1){transform:rotate(-14deg) translateY(6px);margin-left:0}.g-truco .tfan .cd:nth-child(3){transform:rotate(14deg) translateY(6px)}
@media(max-width:900px){#trmain{grid-template-columns:minmax(0,1fr)}#trhelp{order:2;max-height:120px;padding:10px 12px;gap:6px}#trhelp.open{max-height:46dvh}#trhelp:not(.open)>*:nth-child(n+3){display:none}#trhelp .more{display:block!important}}
@media(max-width:700px){#trt{padding:56px 40px 104px}#trt .felt{width:100%}.ts{width:110px}.ts .av{width:40px;height:40px}.ts .nb{min-width:76px;padding:1px 6px}.ts .nb b{font-size:11px}#trhand{--cw:62px;gap:6px}#trplay{--cw:44px}#trplay .pc.p0{top:44px}#trplay .pc.p2{top:-44px}#trplay .pc.p1{left:56px}#trplay .pc.p3{left:-56px}#trvira{--cw:36px;left:25%}.tracts button{min-height:48px;font-size:15px;padding:0 14px}#trscore{top:2px;left:4px;padding:4px 8px;gap:6px}.ts.p0{left:12%;top:96%}#trscore .tm b{font-size:19px}}
@media(orientation:portrait) and (max-width:700px){.ts.p0{left:50%;top:86%}#trban{top:62%}#trt .felt{width:min(100%,max(230px,calc((100dvh - 470px)*.7)));aspect-ratio:.7}.ts.p1{left:94%}.ts.p3{left:6%}#trvira{left:50%;top:24%}}

/* poker 2: animações, pré-ações, emojis */
.flyc{position:fixed;left:0;top:0;width:20px;height:15px;border-radius:50%;--cc:#c8333a;background:radial-gradient(ellipse at 50% 46%,var(--cc) 0 36%,rgba(255,255,255,.85) 37% 42%,var(--cc) 43% 60%,transparent 61%),repeating-conic-gradient(from 8deg,#fff 0 14deg,var(--cc) 14deg 45deg);box-shadow:0 2px 5px rgba(0,0,0,.5);z-index:50;transition:transform .55s cubic-bezier(.3,.8,.4,1);pointer-events:none}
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
.tornrow{display:flex;align-items:center;gap:10px;margin-top:8px;flex-wrap:wrap}.tornrow button{min-height:40px;border-radius:12px;font-size:14px}.tornrow button.on{background:rgba(255,201,74,.18);border-color:#ffc94a;color:#ffe3a1}.tornrow span{color:var(--mute);font-size:13px;flex:1;min-width:200px}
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
<div id="pkt"><div class="felt" id="felt"><div class="flogo">Jogos da Turma</div><div class="mid"><div id="pkpot"><span>Pote: 0</span></div><div id="pkboard"></div><div id="pkban"></div></div><div id="pkseats"></div></div></div>
<aside id="pkhelp"></aside>
</section>
<footer id="pkbar"></footer>
<div id="pkpal" hidden></div>
</div>

<div class="ov" id="pkm"><div class="box wide" id="pkmbox"></div></div>
<div id="tr" hidden>
<header id="trtop">
<button id="trmenu" class="ib" aria-label="Menu"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>
<div class="tt"><b>Truco Paulista</b><small id="trinfo"></small></div>
<button class="ib" id="tremo" aria-label="Emojis e frases" title="Emojis e frases">😊</button><button class="tgl" id="trdtgl" aria-label="Dicas"><span>Dicas</span><i></i></button>
</header>
<section id="trmain">
<div id="trt"><div id="trscore"></div><div class="felt"><div class="flogo">Jogos da Turma</div><div class="trmid"><div id="trvira"></div><div id="trplay"></div></div><div id="trban"></div><div id="trseats"></div><div id="trpartner"></div><div id="trhand"></div></div></div>
<aside id="trhelp"></aside>
</section>
<footer id="trbar"></footer>
<div id="trpal" hidden></div>
</div>
<div class="ov" id="trm"><div class="box wide" id="trmbox"></div></div>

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

// ---------------- avatares ----------------
const AVI=[["av_letra", "", "Letra do nome", 0], ["av_8", "🎱", "Bola 8", 0], ["av_esp", "♠️", "Espadas", 0], ["av_paus", "♣️", "Paus", 0], ["av_cor", "♥️", "Copas", 0], ["av_cur", "🃏", "Coringa", 0], ["av_oculos", "😎", "Estiloso", 0], ["av_cao", "🐶", "Cachorro", 0], ["av_gato", "🐱", "Gato", 0], ["av_raposa", "🦊", "Raposa", 0], ["av_sapo", "🐸", "Sapo", 0], ["av_estrela", "⭐", "Estrela", 0], ["av_leao", "🦁", "Leão", 80], ["av_urso", "🐻", "Urso", 80], ["av_panda", "🐼", "Panda", 80], ["av_macaco", "🐵", "Macaco", 80], ["av_coruja", "🦉", "Coruja", 80], ["av_pinguim", "🐧", "Pinguim", 80], ["av_pizza", "🍕", "Pizza", 60], ["av_burger", "🍔", "Hambúrguer", 60], ["av_taco", "🌮", "Taco", 60], ["av_donut", "🍩", "Rosquinha", 60], ["av_cafe", "☕", "Café", 60], ["av_melancia", "🍉", "Melancia", 60], ["av_bola", "⚽", "Futebol", 100], ["av_basquete", "🏀", "Basquete", 100], ["av_carro", "🏎️", "Corrida", 100], ["av_luva", "🥊", "Boxe", 100], ["av_guitarra", "🎸", "Guitarra", 100], ["av_game", "🎮", "Gamer", 100], ["av_ninja", "🥷", "Ninja", 150], ["av_cowboy", "🤠", "Cowboy", 150], ["av_mago", "🧙", "Mago", 150], ["av_heroi", "🦸", "Herói", 150], ["av_robo", "🤖", "Robô", 150], ["av_et", "👽", "ET", 150], ["av_fantasma", "👻", "Fantasma", 150], ["av_caveira", "💀", "Caveira", 150], ["av_diabo", "😈", "Diabinho", 150], ["av_dragao", "🐉", "Dragão", 250], ["av_unicornio", "🦄", "Unicórnio", 250], ["av_tubarao", "🦈", "Tubarão", 250], ["av_dino", "🦖", "Dinossauro", 250], ["av_polvo", "🐙", "Polvo", 250], ["av_aguia", "🦅", "Águia", 250], ["av_coroa", "👑", "Coroa", 400], ["av_diamante", "💎", "Diamante", 400], ["av_fogo", "🔥", "Fogo", 400], ["av_raio", "⚡", "Raio", 400], ["av_foguete", "🚀", "Foguete", 400], ["av_trofeu", "🏆", "Troféu", 400]],AVCL=[["avc_auto", "Cor do nome", 0], ["avc_azul", "Azul", 0], ["avc_verde", "Verde", 0], ["avc_roxo", "Roxo", 0], ["avc_laranja", "Laranja", 0], ["avc_rosa", "Rosa", 0], ["avc_grafite", "Grafite", 0], ["avc_ouro", "Ouro", 200], ["avc_por", "Pôr do sol", 200], ["avc_oceano", "Oceano", 200], ["avc_neon", "Neon", 250], ["avc_fogo", "Fogo", 300], ["avc_galaxia", "Galáxia", 300], ["avc_arco", "Arco-íris", 400]],AVFR=[["avf_nenhuma", "Sem moldura", 0], ["avf_prata", "Prata", 150], ["avf_ouro", "Ouro", 300], ["avf_neon", "Neon", 400], ["avf_fogo", "Fogo", 500], ["avf_diamante", "Diamante", 600], ["avf_arco", "Arco-íris", 700]];
const AVE={};AVI.forEach(([id,e])=>AVE[id]=e);
const AVC={avc_azul:'linear-gradient(135deg,#5aa0ff,#2a5fd6)',avc_verde:'linear-gradient(135deg,#4ce38a,#1fa65a)',avc_roxo:'linear-gradient(135deg,#b07cff,#6a3fd6)',avc_laranja:'linear-gradient(135deg,#ffb648,#ff7a12)',avc_rosa:'linear-gradient(135deg,#ff8fc0,#e0457f)',avc_grafite:'linear-gradient(135deg,#6b7280,#2f343e)',avc_ouro:'linear-gradient(135deg,#fff1a8,#e0a21a 55%,#a8740a)',avc_por:'linear-gradient(160deg,#ffcf5a,#ff7a5a 40%,#e0457f 70%,#7a3fd6)',avc_oceano:'linear-gradient(160deg,#7ff0f0,#2a9fd6 50%,#1a3c8f)',avc_neon:'linear-gradient(135deg,#39ff88,#00d4ff)',avc_fogo:'radial-gradient(circle at 50% 80%,#ffe27a,#ff6a1a 50%,#b3161e)',avc_galaxia:'radial-gradient(circle at 30% 30%,#e2d0ff,#7a4fe0 35%,#2a1466 70%,#0d0620)',avc_arco:'conic-gradient(#ff5a7a,#ffb648,#ffe14a,#4ce38a,#3ab6ff,#8a6bff,#ff5a7a)'};
const AVF={avf_prata:'0 0 0 3px #e4e8ef,0 0 10px rgba(255,255,255,.55)',avf_ouro:'0 0 0 3px #ffd24a,0 0 0 4px #a8740a,0 0 14px rgba(255,200,60,.85)',avf_neon:'0 0 0 3px #39ff88,0 0 10px #39ff88,0 0 20px #00d4ff',avf_fogo:'0 0 0 3px #ff8a1f,0 -4px 14px 3px rgba(255,120,20,.9),0 0 24px 6px rgba(255,60,20,.55)',avf_diamante:'0 0 0 3px #e8fbff,0 0 0 5px #6ad1ff,0 0 18px #9be8ff',avf_arco:'0 0 0 2px #ff5a7a,0 0 0 4px #ffd24a,0 0 0 6px #4ce38a,0 0 0 8px #3ab6ff'};
function avCh(o){const a=o&&o.av;return a&&a.i?'<span class="avemo">'+a.i+'</span>':esc(((o&&(o.name||o.n))||'?').charAt(0).toUpperCase())}
function avBgA(o){const a=o&&o.av;let bg=a&&a.c&&AVC[a.c]?AVC[a.c]:avBg((o&&(o.name||o.n))||'');if(a&&a.f&&AVF[a.f])bg+=';box-shadow:'+AVF[a.f];return bg}
AVI.forEach(([id,e,name,price])=>SHOP.push({id,t:'av',name,price,lvl:1,emoji:e}));AVCL.forEach(([id,name,price])=>SHOP.push({id,t:'avc',name,price,lvl:1}));AVFR.forEach(([id,name,price])=>SHOP.push({id,t:'avf',name,price,lvl:1}));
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
let replaying=null,lastShot=null,myRoom=null,myId=null,invShown=false,V=0,AS=0,LVv=0,seats=[null,null],G=null,me=-1,balls=[],aim=0,power=0,spin=[0,0],sim=false,playing=null,pending=null,rec=null,remote=null,waitT=null,acc=0,alpha=1,simT=0,lastAim='',lastAimT=0,off=0,lastTO=0,rot=false,som=ls.get('sinucaSom')!=='0',K=1,anims=[];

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
  if(d.room.kind==='truco'){TRS=d.room;pkShow(false);trShow(true);trRender()}
  else if(d.room.kind==='poker'){trShow(false);PKS=d.room;pkShow(true);pkRender()}
  else{pkShow(false);trShow(false);seats=d.room.seats;lastRes=d.room.last||null;onGame(d.room.game);hud();if(G&&G.phase==='over')rewards()}}
 if('as' in d)AS=d.as;
 if('aim' in d)remote=d.aim;
 if(d.camp){CAMP=d.camp;campUI()}
 if(d.lobby)lobbyUI(d.lobby);
 if(d.invite){$('invb').style.width=(d.invite.left/30*100)+'%';if(!invShown){invShown=true;$('invt').textContent=d.invite.name+(d.invite.camp?' quer jogar a partida do CAMPEONATO!':d.invite.game==='truco'?' te chamou para o truco!':d.invite.game==='poker'?' te chamou para o poker!':' te chamou para a sinuca!');show('inv',true);snd(.2,660,.15,'sine');setTimeout(()=>snd(.2,990,.25,'sine'),140)}}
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
 myRoom=rid;V=0;AS=0;if(!rid)LVv=0;replaying=null;lastShot=null;$('rpl').hidden=true;PKS=null;pkBarKey='';pkShow(false);show('pkm',false);TRS=null;trBarKey='';trShow(false);show('trm',false);trPrevPlayed=0;G=null;balls=[];seats=[null,null];sim=false;pending=null;playing=null;remote=null;anims=[];clearTimeout(waitT);
 show('ov',false);show('menu',false);if(rid){invShown=false;for(const m of['inv','play','pmod','shop','who','notif','celeb'])show(m,false)}
 $('lobby').classList.toggle('show',!rid);if($('chatfab'))$('chatfab').hidden=!!rid;if(rid&&$('chatdr'))$('chatdr').classList.remove('open');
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
 let h=(meU?[meU]:[]).concat(others).map(u=>`<button class="op ${u.id===myId?'me':''} ${u.st!=='livre'?'busy':''}" data-who="${esc(u.id)}"><span class="ini on" style="background:${avBgA(u)}">${avCh(u)}<span class="lv">${u.lvl}</span></span><b>${u.id===myId?'Você':esc(u.name)}</b>${stx[u.st]||''}</button>`).join('');
 if(!lb.users.length)h='<p class="invite-hint">Ninguém por aqui ainda.</p>';
 setH('onrow',h);
 $('onhint').textContent=free.length?'Toque em alguém para chamar para uma partida.':(others.length?'Todo mundo está jogando agora. Que tal treinar contra o robô?':'Só você por aqui. Mande o link para a turma ou jogue contra o robô.');
 setH('rlist',lb.rooms.length?lb.rooms.map(r=>`<li><span class="tx"><b>${r.truco?'♣ Truco'+(r.phase!=='wait'?' ('+r.score[0]+' × '+r.score[1]+')':'')+': '+r.names.map(esc).join(', '):r.poker?'♠ Poker: '+r.names.map(esc).join(', '):esc(r.names[0])+' <span style="color:var(--mute)">vs</span> '+esc(r.names[1])}</b><small>${(r.poker||r.truco)&&r.phase==='wait'?'Montando a mesa':'Partida em andamento'}${r.watch?' · '+r.watch+' assistindo':''}</small></span>${myId?`<button data-watch="${esc(r.id)}">Assistir</button>`:''}</li>`).join(''):'<li class="empty">Nenhuma partida agora.</li>');
 // chips dos cartões de jogo
 const pos=(arr)=>{const i=arr.findIndex(r=>r.id===myId);return i>=0?i+1:0};
 const rp=pos(lb.rank.mes),rk=pos(lb.rank.pk_mes),lp=lb.rooms.filter(r=>!r.poker&&!r.truco).length,lk=lb.rooms.filter(r=>r.poker).length,rt=pos(lb.rank.tr_mes),lt=lb.rooms.filter(r=>r.truco).length;
 setH('gcTruco',(rt?`<span class="chip rank">${rt}º no mês</span>`:'')+(lt?`<span class="chip">${lt} mesa${lt>1?'s':''} rolando</span>`:'')+(!rt&&!lt?'<span class="chip">Com robôs e dicas</span>':''));
 setH('gcPool',(rp?`<span class="chip rank">${rp}º no mês</span>`:'')+(lp?`<span class="chip">${lp} mesa${lp>1?'s':''} rolando</span>`:'')+(!rp&&!lp?'<span class="chip">Jogue e entre no ranking</span>':''));
 setH('gcPoker',(rk?`<span class="chip rank">${rk}º no mês</span>`:'')+(lk?`<span class="chip">${lk} mesa${lk>1?'s':''} rolando</span>`:'')+(!rk&&!lk?'<span class="chip">Com dicas para iniciantes</span>':''));
 chatUI(lb.chat);rankUI();if($('play').classList.contains('show'))playUI();
 meUI();notifyFeed(lb.feed);rankWatch(rp,rk);
}
const ord=n=>n+'º';
function rankUI(){
 if(!lastLobby)return;const rk=lastLobby.rank,list=rk[({poker:'pk_',truco:'tr_'}[rkGame]||'')+rkTab]||[];
 $('season').textContent=({poker:'Poker',truco:'Truco'}[rkGame]||'Sinuca')+' · '+(rkTab==='mes'?rk.season:'desde sempre');
 const top=list.slice(0,3),av=r=>`<span class="ini" style="background:${avBgA(r)}">${avCh(r)}<span class="lv">${r.lvl}</span></span>`;
 const pod=(r,cls,n)=>r?`<div class="pod ${cls}" data-prof="${esc(r.id)}">${n===1?'<span class="crown">♛</span>':''}${av(r)}<b>${esc(r.name)}</b><small>${r.pts} pts · ${r.w}V</small><div class="base">${n}</div></div>`:'<div></div>';
 setH('podium',top.length?pod(top[1],'second',2)+pod(top[0],'first',1)+pod(top[2],'third',3):'');
 setH('rank',list.length?list.slice(3).map((r,i)=>`<li class="rk ${r.id===myId?'mine':''}" data-prof="${esc(r.id)}"><span class="pos">${ord(i+4)}</span>${av(r)}<span class="tx"><b>${esc(r.name)}</b><small>${r.w}V · ${r.l}D</small></span><span class="pts">${r.pts}<small>pontos</small></span></li>`).join('')+(list.length<=3?'':''):'<li class="empty">Ninguém jogou ainda. Seja o primeiro!</li>');
 setH('champs',rk.champs.length&&rkGame==='pool'?'<p class="champ">Campeões do mês: '+rk.champs.map(c=>esc(c.name)+' ('+esc(c.season.slice(5))+'/'+esc(c.season.slice(2,4))+')').join(' · ')+'</p>':'');
}
document.querySelectorAll('[data-rg]').forEach(b=>b.onclick=()=>{rkGame=b.dataset.rg;document.querySelectorAll('[data-rg]').forEach(x=>x.classList.toggle('on',x===b));rankUI()});
document.querySelectorAll('[data-rk]').forEach(b=>b.onclick=()=>{rkTab=b.dataset.rk;document.querySelectorAll('[data-rk]').forEach(x=>x.classList.toggle('on',x===b));rankUI()});
let curTab='home';
function moreSec(s){document.querySelectorAll('.msec').forEach(x=>x.classList.toggle('on',x.id==='sec-'+s));document.querySelectorAll('.mgrid [data-sec]').forEach(b=>b.classList.toggle('on',b.dataset.sec===s));ls.set('moreSec',s)}
function tab(t){curTab=t;if(t==='more'&&!document.querySelector('.msec.on'))moreSec(ls.get('moreSec')||'des');document.querySelectorAll('#nav [data-tab]').forEach(b=>b.classList.toggle('on',b.dataset.tab===t));document.querySelectorAll('#tabs .tab').forEach(s=>s.classList.toggle('on',s.id==='t-'+t));$('lobby').scrollTop=0;if(t==='prof'){loadMyProfile();avEditUI()}if(t==='shop')shopUI()}
$('lobby').addEventListener('click',e=>{const b=e.target.closest('[data-tab]');if(b){tab(b.dataset.tab)}});
function meUI(){
 const logged=!!myId&&!!myProf;
 $('welcome').hidden=logged;$('shell').hidden=!logged;
 if(!logged)return;
 const p=myProf;
 $('hav').innerHTML=avCh(p)+'<span class="lv">'+p.lvl+'</span>';$('hav').style.cssText='background:'+avBgA(p);
 $('hname').textContent=p.name;$('hxp').style.width=(p.xp/p.need*100).toFixed(1)+'%';$('hxpt').textContent='Nível '+p.lvl+' · '+p.xp+'/'+p.need+' XP';
 $('hcoins').textContent='◉ '+p.coins;$('scoins2').textContent=p.coins;
 const hr=new Date().getHours();$('hello').innerHTML=(hr<12?'Bom dia':hr<18?'Boa tarde':'Boa noite')+', '+esc(p.name)+'!<small>Bora jogar?</small>';
 celebCheck(p);dailyUI();if(curTab==='prof')avEditUI();
}
$('logout').onclick=async()=>{await post('/logout',{});myId=null;myProf=null;celebBase=null;meUI();toast('Você saiu. Entre com outro nome.')};
$('psom').onclick=()=>{som=!som;ls.set('sinucaSom',som?'1':'0');$('psom').textContent='Som: '+(som?'ligado':'desligado')};
$('psom').textContent='Som: '+(som?'ligado':'desligado');
document.addEventListener('click',e=>{const t=e.target.closest('[data-prof]');if(t&&!e.target.closest('button[data-inv]'))openProfile(t.dataset.prof)});
function profileHtml(p,mine){
 const pct=p.games?Math.round(p.wins/p.games*100):0,prec=p.shots?Math.round(p.pots/p.shots*100):0;
 return`<div style="display:grid;justify-items:center;gap:8px"><span class="me-av" style="background:${avBgA(p)}">${avCh(p)}<span class="lv">${p.lvl}</span></span><h2>${esc(p.name)}</h2>${p.titles.length?`<div class="titles">${p.titles.map(t=>`<span class="chip gold">♛ ${esc(t)}</span>`).join('')}</div>`:''}<div class="titles"><span class="chip">Nível ${p.lvl}</span><span class="chip">Sinuca ${p.selo} pts</span>${p.pk?`<span class="chip">Poker ${p.pk.season.elo} pts</span>`:''}</div></div>
 <h3 style="margin:4px 0 0">Sinuca</h3><div class="stats"><div><b>${p.wins}</b><small>Vitórias</small></div><div><b>${p.losses}</b><small>Derrotas</small></div><div><b>${pct}%</b><small>Aproveit.</small></div><div><b>${p.games}</b><small>Partidas</small></div><div><b>${p.best}</b><small>Maior seq.</small></div><div><b>${p.pots}</b><small>Bolas</small></div><div><b>${prec}%</b><small>Acerto</small></div><div><b>${p.fouls}</b><small>Faltas</small></div></div>
 ${p.botw&&Object.keys(p.botw).length?`<p style="text-align:center">Contra robôs: ${[1,2,3,4].filter(k=>p.botw[k]).map(k=>['','Fácil','Médio','Difícil','Mestre'][k]+' '+p.botw[k]+'V').join(' · ')}</p>`:''}
 ${p.freg?`<p style="text-align:center">Freguês: <b>${esc(p.freg.name)}</b> (${p.freg.w} x ${p.freg.l})</p>`:''}
 ${p.rival?`<div class="rival">⚔️ Maior rival: <b>${esc(p.rival.name)}</b> · ${p.rival.w} × ${p.rival.l}</div>`:''}
 ${p.tr&&p.tr.games?`<h3 style="margin:4px 0 0">Truco</h3><div class="stats"><div><b>${p.tr.season.elo}</b><small>Pts no mês</small></div><div><b>${p.tr.wins}</b><small>Vitórias</small></div><div><b>${p.tr.games-p.tr.wins}</b><small>Derrotas</small></div><div><b>${p.tr.games}</b><small>Partidas</small></div></div>`:''}
 ${p.hist&&p.hist.length?`<h3 style="margin:4px 0 0">Últimas partidas</h3><ul class="hist">${p.hist.map(x=>{const ic={pool:'🎱',poker:'♠',truco:'♣'}[x.g]||'•',cls=x.r==='V'||x.r==='D'?x.r:(x.r==='1º'?'p1':'px');return`<li><span>${ic}</span><span class="r ${cls}">${x.r==='V'?'Vitória':x.r==='D'?'Derrota':esc(x.r)+' lugar'}</span><span>${esc(x.o)} <small>· ${ago(x.t)}</small></span>${x.p!=null?`<span class="pp ${x.p>=0?'up':'dn'}">${x.p>=0?'+':''}${x.p}</span>`:'<small>treino</small>'}</li>`}).join('')}</ul>`:''}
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
  const isAv=i.t.startsWith('av'),has=p.inv.includes(i.id)||(isAv&&!i.price),eq=(p.eq[i.t]||({av:'av_letra',avc:'avc_auto',avf:'avf_nenhuma'}[i.t]))===i.id,lock=!isAv&&p.lvl<i.lvl;
  const sw=isAv?`<div class="sw avsw">${avPrev(i)}</div>`:i.t==='cue'?`<div class="sw cue" style="background:${cueCss(i.id)}"></div>`:`<div class="sw" style="background:${tableCss(i.id)};border:4px solid #2a2e36"></div>`;
  const bt=eq?'<button disabled>Em uso</button>':has?`<button data-eq="${i.id}">Usar</button>`:lock?`<button disabled>Nível ${i.lvl}</button>`:`<button class="o" data-buy="${i.id}" ${p.coins<i.price?'disabled':''}>◉ ${i.price}</button>`;
  return`<div class="it ${eq?'eq':''}">${sw}<b>${i.name}</b><small>${i.price?'◉ '+i.price+(isAv?'':' · nível '+i.lvl):'Grátis'}</small>${bt}</div>`}).join('');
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
function avPrev(i,base){const p=myProf||{},eq=p.eq||{};const o={name:p.name||'?',av:{i:AVE[eq.av]||'',c:eq.avc&&eq.avc!=='avc_auto'?eq.avc:'',f:eq.avf&&eq.avf!=='avf_nenhuma'?eq.avf:''}};
 if(i.t==='av')o.av.i=i.emoji||'';if(i.t==='avc')o.av.c=i.id==='avc_auto'?'':i.id;if(i.t==='avf')o.av.f=i.id==='avf_nenhuma'?'':i.id;
 return`<span class="ini avbig" style="background:${avBgA(o)}">${avCh(o)}</span>`}
let avTab='av';
function avEditUI(){
 const p=myProf;if(!p||!$('avedit'))return;
 const cur=`<span class="ini avbig xl" style="background:${avBgA(p)}">${avCh(p)}</span>`;
 const items=SHOP.filter(i=>i.t===avTab);
 const h=`<div class="avtop">${cur}<div><b>${esc(p.name)}</b><small>Escolha um ícone, uma cor e uma moldura. Os marcados com ◉ você compra com moedas (você tem ◉ ${p.coins}).</small></div></div>
 <div class="tabs"><button data-avt="av" class="${avTab==='av'?'on':''}">Ícones</button><button data-avt="avc" class="${avTab==='avc'?'on':''}">Cores</button><button data-avt="avf" class="${avTab==='avf'?'on':''}">Molduras</button></div>
 <div class="avgrid">${items.map(i=>{const has=!i.price||p.inv.includes(i.id),eq=(p.eq[i.t]||({av:'av_letra',avc:'avc_auto',avf:'avf_nenhuma'}[i.t]))===i.id;
  return`<button class="avit ${eq?'eq':''} ${has?'':'lockd'}" ${has?`data-eq="${i.id}"`:`data-buy="${i.id}"`} title="${esc(i.name)}${has?'':' · ◉ '+i.price}">${avPrev(i)}<small>${eq?'✓ em uso':has?esc(i.name):'◉ '+i.price}</small></button>`}).join('')}</div>`;
 setH('avedit',h);
}
$('avedit').addEventListener('click',async e=>{const t=e.target.closest('[data-avt]');if(t){avTab=t.dataset.avt;avEditUI();return}
 const b=e.target.closest('[data-buy],[data-eq]');if(!b)return;
 if(b.dataset.buy){const it=SHOP.find(x=>x.id===b.dataset.buy);if(myProf.coins<it.price){toast('Faltam ◉ '+(it.price-myProf.coins)+' moedas. Jogue mais um pouco!');return}}
 await shopClick(e);avEditUI();loadMyProfile()});
$('shopx').onclick=()=>show('shop',false);
/* jogos */
$('playPool').onclick=()=>{if(!myId)return;unlock();step('pst1');playUI();show('play',true)};
$('playTruco').onclick=async()=>{if(!myId)return;unlock();$('playTruco').disabled=true;const d=await post('/tr/create',{});$('playTruco').disabled=false;if(d.err)toast(d.err)};
$('playPoker').onclick=async()=>{if(!myId)return;unlock();$('playPoker').disabled=true;const d=await post('/pk/create',{});$('playPoker').disabled=false;if(d.err)toast(d.err)};
/* tocar em alguém online */
$('onrow').addEventListener('click',e=>{
 const b=e.target.closest('[data-who]');if(!b||!lastLobby)return;const u=lastLobby.users.find(x=>x.id===b.dataset.who);if(!u)return;
 if(u.id===myId){tab('prof');return}
 const free=u.st==='livre';
 $('whobox').innerHTML=`<span class="ini on who-av" style="background:${avBgA(u)}">${avCh(u)}<span class="lv">${u.lvl}</span></span><h2>${esc(u.name)}</h2><p>${free?'Disponível agora':u.st==='jogando'?'Está jogando agora':'Está assistindo uma partida'}</p>
 <button class="o" data-call="pool" ${free?'':'disabled'}>Chamar para Sinuca</button><button class="o" data-call="poker" ${free?'':'disabled'} style="background:linear-gradient(135deg,#4ce38a,#1fb45a);color:#03210f">Chamar para Poker</button><button class="o" data-call="truco" ${free?'':'disabled'} style="background:linear-gradient(135deg,#ff9b54,#c8572a);color:#241200">Chamar para Truco</button>${!free&&u.room?`<button class="o" data-watchu="${esc(u.room)}" style="background:linear-gradient(135deg,#6aa8ff,#2f6fe0);color:#fff">👀 Assistir partida</button>`:''}<button data-prof="${esc(u.id)}">Ver perfil</button><button id="whox">Fechar</button>`;
 show('who',true);$('whox').onclick=()=>show('who',false);
 $('whobox').querySelectorAll('[data-watchu]').forEach(x=>x.onclick=async()=>{unlock();show('who',false);const d=await post('/watch',{room:x.dataset.watchu});if(d.err)toast(d.err)});
 $('whobox').querySelectorAll('[data-call]').forEach(x=>x.onclick=async()=>{
  unlock();x.disabled=true;x.textContent='Chamando...';
  if(x.dataset.call==='poker'){const c=await post('/pk/create',{});if(c.err){toast(c.err);return}}
  if(x.dataset.call==='truco'){const c=await post('/tr/create',{});if(c.err){toast(c.err);return}}
  const d=await post('/invite',{to:u.id});show('who',false);toast(d.err||'Convite enviado para '+u.name+'! Esperando a resposta...');
 });
});
/* notificações */
let feedBase=null,readT=+(ls.get('notifRead')||0);
const IMPORTANT=/subiu para o nível|ganhou a medalha|campeão|venceu a mesa|no truco \(|subiu para \dº|venceu o Robô (Difícil|Mestre)/;
function nIcon(t){return /nível/.test(t)?['lv','⬆']:/medalha/.test(t)?['md','⭐']:/campeão|º no ranking|campeonato/i.test(t)?['rk','🏆']:/truco/.test(t)?['tr','♣']:/poker/.test(t)?['win','♠']:/venceu|venceram|ganhou/.test(t)?['win','✓']:/entrou na turma/.test(t)?['hi','👋']:/desafio/i.test(t)?['md','🎯']:/chamou/.test(t)?['ch','🔔']:['hi','•']}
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

// ---------------- app (PWA) e avisos no celular ----------------
const isApp=()=>matchMedia('(display-mode: standalone)').matches||navigator.standalone===true;
const isIOS=/iphone|ipad|ipod/i.test(navigator.userAgent)||(navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);
let instEv=null,pushOn=false;
if('serviceWorker' in navigator&&window.isSecureContext)navigator.serviceWorker.register('/sw.js').then(()=>pushCheck()).catch(()=>{});
addEventListener('beforeinstallprompt',e=>{e.preventDefault();instEv=e;appUI()});
addEventListener('appinstalled',()=>{instEv=null;toast('App instalado! Agora abra pelo ícone.');appUI()});
function b64key(s){const p='='.repeat((4-s.length%4)%4),b=atob((s+p).replace(/-/g,'+').replace(/_/g,'/'));return Uint8Array.from(b,c=>c.charCodeAt(0))}
async function pushCheck(){try{if(!('PushManager' in window)||Notification.permission!=='granted'){pushOn=false}else{const reg=await navigator.serviceWorker.ready,s=await reg.pushManager.getSubscription();pushOn=!!s;if(s&&TK)post('/push/sub',{ep:s.endpoint})}}catch(e){pushOn=false}appUI()}
function appUI(){
 const app=isApp(),canPush='PushManager' in window&&'serviceWorker' in navigator&&window.isSecureContext;
 $('instbtn').hidden=app;$('pushbtn').textContent='Avisos: '+(pushOn?'ligados':'desligados');$('pushbtn').className=pushOn?'o':'';
 $('appst').textContent=app?'Você está usando o app. Boa!':'Instale para abrir em tela cheia, com ícone próprio.';
 let h='';
 if(!canPush)h=isIOS&&!app?'No iPhone, os avisos funcionam só com o app instalado: instale e ative os avisos por lá.':'Este navegador não recebe avisos. Use o Chrome ou instale o app.';
 else if(typeof Notification!=='undefined'&&Notification.permission==='denied')h='Os avisos estão bloqueados no navegador. Libere em Configurações do site → Notificações.';
 else h=pushOn?'Você recebe um aviso quando alguém te convidar ou chamar a turma, mesmo com o jogo fechado.':'Ative para saber quando a turma te chamar para jogar, mesmo com o jogo fechado.';
 $('apphint').textContent=h;
 let dis=false;try{dis=localStorage.getItem('instNo')==='1'}catch(e){}
 $('instcard').hidden=app||dis||!(instEv||isIOS)||!matchMedia('(pointer:coarse)').matches;
}
async function doInstall(){
 if(instEv){instEv.prompt();const r=await instEv.userChoice.catch(()=>null);instEv=null;appUI();return}
 if(isIOS){show('iosov',true);return}
 toast('No menu do navegador (⋮), toque em "Instalar app" ou "Adicionar à tela inicial".');
}
$('instbtn').onclick=doInstall;$('instgo').onclick=doInstall;
$('instno').onclick=()=>{try{localStorage.setItem('instNo','1')}catch(e){}appUI()};
$('iosx').onclick=()=>show('iosov',false);
$('pushbtn').onclick=async()=>{
 if(!('PushManager' in window)||!('serviceWorker' in navigator)||!window.isSecureContext){if(isIOS&&!isApp())show('iosov',true);else toast($('apphint').textContent);return}
 const btn=$('pushbtn');btn.disabled=true;
 try{
  const reg=await navigator.serviceWorker.ready;let s=await reg.pushManager.getSubscription();
  if(pushOn&&s){await post('/push/unsub',{ep:s.endpoint});await s.unsubscribe().catch(()=>{});pushOn=false;toast('Avisos desligados')}
  else{
   const perm=await Notification.requestPermission();
   if(perm!=='granted'){toast('Você não permitiu os avisos.');return}
   const k=await post('/push/key',{});if(k.err){toast(k.err);return}
   if(!s)s=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:b64key(k.key)});
   const r=await post('/push/sub',{ep:s.endpoint});if(r.err){toast(r.err);return}
   pushOn=true;toast('Pronto! Você vai receber os avisos da turma.')
  }
 }catch(e){toast('Não deu para ativar os avisos neste aparelho.')}
 finally{btn.disabled=false;appUI()}
};
async function callTurma(game){const r=await post('/push/call',{game});toast(r.err||r.msg)}
$('callPool').onclick=()=>callTurma('sinuca');$('callTruco').onclick=()=>callTurma('truco');$('callPoker').onclick=()=>callTurma('poker');
appUI();

// ---------------- desafios do dia ----------------
let CAMP=null;
function dailyUI(){
 const d=myProf&&myProf.daily;if(!d){$('dcard').hidden=true;return}$('dcard').hidden=false;
 const ok=d.list.filter(x=>x.done).length;$('dcnt').textContent=ok+'/'+d.list.length;
 setH('dlist',d.list.map(x=>`<li class="${x.done?'ok':''}"><span class="ck">✓</span><div><div class="dt">${esc(x.txt)}</div>${x.goal>1&&!x.done?`<div class="bar"><i style="width:${(x.n/x.goal*100).toFixed(0)}%"></i></div>`:''}</div><span class="rw2">${x.done?'feito':(x.goal>1?x.n+'/'+x.goal+' · ':'')+'◉ '+x.coins}</span></li>`).join(''));
 $('hDes').textContent=ok===d.list.length?'Tudo feito hoje! ✅':ok+' de '+d.list.length+' feitos · '+d.list.filter(x=>!x.done).map(x=>x.txt).slice(0,1).join('');
 $('dfoot').textContent=d.bonus?'Você completou tudo hoje! Amanhã tem desafios novos.':'Complete os 3 e ganhe mais ◉ '+d.extra+' de bônus. Renova todo dia à meia-noite.';
}
// ---------------- campeonato da semana ----------------
function falta(t){const s=Math.max(0,t-(Date.now()/1000+off));if(s<60)return'menos de 1 min';const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?d+'d '+h+'h':h?h+'h '+m+'min':m+' min'}
function quando(t){return new Date(t*1000).toLocaleString('pt-BR',{weekday:'long',hour:'2-digit',minute:'2-digit'})}
function campUI(){
 const c=CAMP;if(!c)return;
 const prz=`<div class="prz"><span>🥇 ◉ ${c.prize[1]}</span><span>🥈 ◉ ${c.prize[2]}</span><span>🏅 semifinal ◉ ${c.prize[3]}</span></div>`;
 let h='',st='';
 if(c.state==='insc'){
  st=c.n+' inscrito'+(c.n===1?'':'s');
  h=`<p class="cline">Mata-mata de sinuca com a turma. Inscrições até <b>${quando(c.close)}</b> (faltam ${falta(c.close)}). Depois, cada um joga sua partida até o prazo da rodada.</p>${prz}${c.n?`<p class="names">${c.names.map(esc).join(', ')}</p>`:''}<div class="cbtns">${c.in?'<button id="cleave">Sair da inscrição</button>':'<button class="o" id="cjoin">Quero participar</button>'}</div>`;
 }else if(c.state==='jogo'){
  st=c.rname;
  if(c.match){const m=c.match;h=`<p class="cline"><b>${esc(c.rname)}</b> · prazo: faltam ${falta(c.deadline)}</p><div class="vs"><b>Você</b><i>x</i><b>${esc(m.opp)}</b></div><p class="cline" style="font-size:13px;color:var(--mute)">${m.on?esc(m.opp)+' está online agora!':esc(m.opp)+' está fora do jogo.'} ${m.oasked?'Ele já pediu a partida.':''} Se o prazo acabar sem jogo, avança quem pediu a partida.</p><div class="cbtns"><button class="o" id="ccall">${m.on?'Chamar para jogar agora':'Avisar que quero jogar'}</button><button id="cbr">Ver chaves</button></div>`}
  else if(c.wait)h=`<p class="cline">✅ ${c.wait==='folga'?'Você ganhou folga nesta rodada e já está na próxima fase!':c.wait==='W.O.'?'Você avançou por W.O. e está na próxima fase!':'Você venceu e está na próxima fase!'} A ${esc(c.rname.toLowerCase())} termina em ${falta(c.deadline)}.</p><div class="cbtns"><button class="o" id="cbr">Ver chaves</button></div>`;
  else h=`<p class="cline">${c.rounds&&c.rounds[0].ms.some(m=>m.me)?'Você foi eliminado desta vez. Acompanhe a disputa!':'Disputa em andamento.'} A ${esc(c.rname.toLowerCase())} termina em ${falta(c.deadline)}.</p>${prz}<div class="cbtns"><button class="o" id="cbr">Ver chaves</button></div>`;
 }else if(c.state==='fim'){
  st='encerrado';h=`<p class="cline">🏆 Campeão: <b>${esc(c.champ)}</b><br>🥈 Vice: ${esc(c.vice)}</p><p class="cline" style="color:var(--mute);font-size:13px">Novo campeonato abre segunda-feira.</p><div class="cbtns"><button id="cbr">Ver chaves</button></div>`;
 }else{st='cancelado';h=`<p class="cline">${esc(c.msg||'Campeonato cancelado.')}</p><p class="cline" style="color:var(--mute);font-size:13px">Novo campeonato abre segunda-feira.</p>`}
 $('cstate').textContent=st;
 $('hCamp').textContent=c.state==='insc'?(c.in?'Você está inscrito ✅ · ':'Inscrições abertas · ')+c.n+' inscrito'+(c.n===1?'':'s'):c.state==='jogo'?(c.match?'Sua partida: você x '+c.match.opp:c.rname+' em andamento'):c.state==='fim'?'Campeão: '+c.champ:'Cancelado esta semana';
 if($('cbody').dataset.k!==h){$('cbody').dataset.k=h;$('cbody').innerHTML=h}
 if($('campov').classList.contains('show'))bracketUI();
}
function bracketUI(){
 const c=CAMP;if(!c||!c.rounds){setH('bracket','<p>As chaves saem quando as inscrições fecharem.</p>');return}
 setH('bracket',c.rounds.map(r=>`<div class="col"><h4>${esc(r.name)}</h4>${r.ms.map(m=>{const cl=i=>m.w==null||(i===1&&!m.b)?'':(m.w===i?'w':'l');return`<div class="m ${m.me?'me':''}"><div class="${cl(0)}">${esc(m.a)}${m.w===0&&m.how&&m.how!=='jogo'&&m.how!=='folga'?` <small>${m.how}</small>`:''}</div><div class="${cl(1)}">${m.b?esc(m.b):'<small>— folga —</small>'}${m.w===1&&m.how&&m.how!=='jogo'?` <small>${m.how}</small>`:''}</div></div>`}).join('')}</div>`).join(''));
}
$('cbody').addEventListener('click',async e=>{const b=e.target.closest('button');if(!b)return;
 if(b.id==='cjoin'||b.id==='cleave'){b.disabled=true;const r=await post(b.id==='cjoin'?'/camp/join':'/camp/leave',{});toast(r.err||r.msg);b.disabled=false}
 if(b.id==='ccall'){unlock();b.disabled=true;const r=await post('/camp/call',{});toast(r.err||r.msg);setTimeout(()=>b.disabled=false,4000)}
 if(b.id==='cbr'){bracketUI();show('campov',true)}
});
$('campx').onclick=()=>show('campov',false);
setInterval(()=>{if(CAMP&&!myRoom){$('cbody').dataset.k='';campUI()}},30000);

// ---------------- papo da turma ----------------
const QPH=['Bora jogar? 🎱','Quem topa um truco? ♣','Poker agora? ♠','GG! 👏','Revanche? 😤','Já volto ⏳','Kkkkk 😂','Boa! 🔥'];
$('qph').innerHTML=QPH.map((t,k)=>`<button type="button" data-qp="${k}">${t}</button>`).join('');
let chatSeen=+(ls.get('chatSeen')||0),chatTop='';
function chatUI(list){
 if(!list)return;const k=list.length?list[list.length-1].id:'';
 const h=list.length?list.map(m=>{const mine=m.pid===myId;return`<li class="${mine?'mine':''}">${mine?'':`<span class="ini" style="background:${avBgA(m)}">${avCh(m)}</span>`}<div class="bub">${mine?'':`<b>${esc(m.n)}</b>`}${esc(m.x)}<small>${ago(m.t)}</small></div></li>`}).join(''):'<li class="empty">Ninguém falou nada ainda. Puxe o assunto!</li>';
 const el=$('chatl'),atBottom=el.scrollHeight-el.scrollTop-el.clientHeight<40;
 if(el.dataset.h!==h){el.dataset.h=h;el.innerHTML=h;if(atBottom||k!==chatTop)el.scrollTop=el.scrollHeight}
 const drOpen=$('chatdr').classList.contains('open');if(drOpen&&list.length){chatSeen=Date.now()/1000+off;ls.set('chatSeen',String(chatSeen))}
 const novos=list.filter(m=>m.t>chatSeen&&m.pid!==myId).length;$('chatn').textContent=novos>9?'9+':novos;$('chatn').hidden=!novos;
 if(k&&k!==chatTop&&chatTop&&list[list.length-1].pid!==myId&&!drOpen){const m=list[list.length-1];if(!myRoom)toast('💬 '+m.n+': '+m.x)}
 chatTop=k;
}
async function chatSend(txt){if(!txt.trim())return;unlock();const r=await post('/chat',{txt});if(r.err)toast(r.err);else{$('chati').value='';chatSeen=Date.now()/1000+off;ls.set('chatSeen',String(chatSeen))}}
$('chatf').onsubmit=e=>{e.preventDefault();chatSend($('chati').value)};
$('qph').addEventListener('click',e=>{const b=e.target.closest('[data-qp]');if(b)chatSend(QPH[+b.dataset.qp])});
function chatOpen(on){$('chatdr').classList.toggle('open',on);$('chatdr').setAttribute('aria-hidden',on?'false':'true');if(on){chatSeen=Date.now()/1000+off;ls.set('chatSeen',String(chatSeen));$('chatn').hidden=true;const el=$('chatl');el.scrollTop=el.scrollHeight;setTimeout(()=>{if(matchMedia('(pointer:fine)').matches)$('chati').focus()},250)}}
$('chatfab').onclick=()=>chatOpen(!$('chatdr').classList.contains('open'));$('chatx').onclick=()=>chatOpen(false);
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('chatdr').classList.contains('open'))chatOpen(false)});
document.addEventListener('click',e=>{const g=e.target.closest('[data-go]');if(g){tab(g.dataset.go);if(g.dataset.sec)moreSec(g.dataset.sec);return}const s=e.target.closest('.mgrid [data-sec]');if(s){moreSec(s.dataset.sec);return}
 const h=e.target.closest('[data-how]');if(h){const k=h.dataset.how;if(k==='poker')pkHow();else if(k==='truco')trHow();else{$('pbox').innerHTML='<h2>Como jogar sinuca</h2><div class="steps">'+[['Objetivo','Encaçapar todas as suas bolas (lisas ou listradas) e depois a 8.'],['Mirar','No PC, mova o mouse para mirar; segure e puxe para trás para dar força. No celular, arraste o dedo para girar o taco e puxe a barra de força.'],['Efeito','Toque na bolinha branca do canto para dar efeito (para cima, para baixo ou para os lados).'],['Faltas','Encaçapar a branca, não tocar em nenhuma bola ou tocar primeiro na bola do adversário dá bola na mão para o outro.'],['Bola 8','Só pode ser encaçapada depois das suas bolas. Se cair antes, você perde.']].map(([t,d],i)=>`<div><i>${i+1}</i><span><b>${t}</b><br>${d}</span></div>`).join('')+'</div><button id="pclose">Fechar</button>';show('pmod',true);$('pclose').onclick=()=>show('pmod',false)}}});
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
 setH('invlist',av.length?av.map(u=>`<li><span class="ini on" style="background:${avBgA(u)}">${avCh(u)}<span class="lv">${u.lvl}</span></span><span class="tx"><b>${esc(u.name)}</b><small class="ok">Disponível</small></span><button class="g" data-inv="${esc(u.id)}">Chamar</button></li>`).join(''):'<li class="empty">Ninguém disponível agora. Mande o link do jogo para a turma ou jogue contra o robô enquanto espera.</li>');
}
$('invlist').addEventListener('click',async e=>{const b=e.target.closest('[data-inv]');if(!b)return;b.disabled=true;b.textContent='Chamando...';const d=await post('/invite',{to:b.dataset.inv});toast(d.err||'Convite enviado! Esperando a resposta...');if(d.err){b.disabled=false;b.textContent='Chamar'}});
function rewards(){
 if(!lastRes||shownRes===lastRes.id)return;shownRes=lastRes.id;
 const c=me>=0?lastRes.c[me]:null;
 if(!c){$('ovr').innerHTML='';return}
 $('ovr').innerHTML=`<div class="rw">${c.treino?'<div><b style="font-size:16px;padding:6px 0">Treino</b><small>sem ranking</small></div>':`<div><b class="${c.pts>=0?'up':'down'}">${c.pts>=0?'+':''}${c.pts}</b><small>pontos (${c.total})</small></div>`}<div><b>+${c.xp}</b><small>XP</small></div><div><b class="coins">+${c.coins}</b><small>moedas</small></div></div>${lastRes.camp?`<p class="lvlup">${lastRes.w===me?'🏆 Vitória no campeonato! Você avançou.':'Partida do campeonato: você foi eliminado.'}</p>`:''}${c.up?`<p class="lvlup">Subiu para o nível ${c.lvl}!</p>`:''}${c.medals.length?`<p>Novas medalhas:</p><div class="newm">${c.medals.map(k=>`<span class="chip gold">${MEDAL[k]?MEDAL[k][0]:k}</span>`).join('')}</div>`:''}`;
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
 if(typeof rplUI==='function'&&!replaying)rplUI();
 $('msg').classList.toggle('me',myTurn());
 if(!G)return say(me>=0?'Preparando a mesa...':'Aguardando os jogadores.');
 if(G.phase!=='aim')return say('');
 if(myTurn())say((G.msg?G.msg+' ':'')+'Sua vez!'+(G.hand?' Arraste a branca se quiser.':''));
 else say((G.msg?G.msg+' ':'')+'Vez de '+name(G.turn)+'.');
}
function startSim(g){
 clearTimeout(waitT);G=g;playing=g.shot.id;pending=null;
 replaying=null;lastShot={start:g.shot.start,aim:g.shot.aim,power:g.shot.power,spin:g.shot.spin,by:g.shot.by};$('rpl').hidden=true;
 balls=toB(g.shot.start);aim=g.shot.aim;power=0;pwr();
 const sp=g.shot.spin||[0,0];spin=sp.slice();spinUI();
 const c=cue(),v=g.shot.power*2100;c.vx=Math.cos(aim)*v;c.vy=Math.sin(aim)*v;
 const gr=g.groups[g.turn];rec={first:null,pot:[],onEight:!!gr&&left(gr)===0,spin:sp,dx:Math.cos(aim),dy:Math.sin(aim),hitDone:false,sideDone:false};
 sim=true;acc=0;alpha=0;simT=0;hint();hud();snd(Math.min(.3,v/5000),520,.06);
}
function rplUI(){const b=$('rpl');if(!b||!lastShot)return;const mine=G&&G.phase==='aim'&&myTurn();b.disabled=!!mine;b.title=mine?'Replay fica disponível quando não for sua vez (para não gastar seu tempo)':'Ver a última tacada de novo, em câmera lenta';b.textContent=mine?'↺ Replay (depois da sua vez)':'↺ Replay'}
function startReplay(){
 if(replaying){replaying.stop=true;return}
 if(!lastShot||sim||!G||(G.phase!=='aim'&&G.phase!=='over')||(G.phase==='aim'&&myTurn()))return;
 replaying={aim,spin:spin.slice(),power};
 balls=toB(lastShot.start);aim=lastShot.aim;const sp=lastShot.spin||[0,0];spin=sp.slice();spinUI();
 const c=cue(),v=lastShot.power*2100;c.vx=Math.cos(aim)*v;c.vy=Math.sin(aim)*v;
 rec={first:null,pot:[],onEight:false,spin:sp,dx:Math.cos(aim),dy:Math.sin(aim),hitDone:false,sideDone:false};
 sim=true;acc=0;alpha=0;simT=0;$('rpl').hidden=true;say('↺ Replay: tacada de '+name(lastShot.by)+' · toque em Parar para sair');$('rpl').hidden=false;$('rpl').disabled=false;$('rpl').textContent='■ Parar replay';
}
function endSim(){
 if(replaying){const r=replaying;replaying=null;sim=false;alpha=1;aim=r.aim;spin=r.spin;power=r.power;spinUI();pwr();
  if(pending){const p=pending;pending=null;apply(p)}else if(G){balls=toB(G.balls);hint()}$('rpl').hidden=!lastShot;rplUI();return}
 sim=false;alpha=1;for(const b of balls){b.px=b.x;b.py=b.y}
 if(lastShot)$('rpl').hidden=false;rplUI();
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
  if(replaying&&(replaying.stop||simT>9)){acc=0;for(const b of balls){b.vx=0;b.vy=0}}
  acc+=dt*(replaying?.6:1);simT+=dt;let k=0;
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
const MOVE=['app','ov','menu','toast','pk','pkm','tr','trm'];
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
Object.assign(MEDAL,PK_MED,{camp:['Campeão da semana','Ganhou o campeonato semanal de sinuca','🏆'],pk_torneio:['Rei do torneio','Ganhou um torneio de poker','♛'],desafios:['Disciplinado','Completou os 3 desafios de um dia','🎯'],tr_mesa:['Truqueiro','Venceu uma partida de truco valendo ranking','♣'],tr_doze:['Doze!','Ganhou uma mão valendo 12 pontos','12'],tr_virada:['Virada','Venceu o truco depois de estar 6 pontos atrás','↺']});
const rkOf=c=>(c>>2)+2,stOf=c=>c&3,mkC=(r,s)=>(r-2)*4+s;
let PKS=null,pkShownLast=null,pkPrevBoard=0,pkPrevHand=-1,pkEq=null,pkEqKey='',pkBarKey='',pkLvl=2,pkHelpTab=null;
const dicasOn=()=>!myProf||!myProf.prefs||myProf.prefs.dicas!==false;
const PIPS={2:[[50,10],[50,90]],3:[[50,10],[50,50],[50,90]],4:[[22,10],[78,10],[22,90],[78,90]],5:[[22,10],[78,10],[50,50],[22,90],[78,90]],6:[[22,10],[78,10],[22,50],[78,50],[22,90],[78,90]],7:[[22,10],[78,10],[50,30],[22,50],[78,50],[22,90],[78,90]],8:[[22,10],[78,10],[50,30],[22,50],[78,50],[50,70],[22,90],[78,90]],9:[[22,10],[78,10],[22,36],[78,36],[50,50],[22,64],[78,64],[22,90],[78,90]],10:[[22,10],[78,10],[50,23],[22,36],[78,36],[22,64],[78,64],[50,77],[22,90],[78,90]]};
const FACE={};
function faceSvg(r,s){
 const k=r+'_'+s;if(FACE[k])return FACE[k];
 const red=s===1||s===2,robe=red?'#c81f2a':'#2b4f9e',trim='#e2b23a',dark=red?'#7d1018':'#17305f',S=SUITS[s];
 const head=r===13?`<path d="M13 9 l2 -5 3 3 2 -4 2 4 3 -3 2 5z" fill="${trim}" stroke="${dark}" stroke-width=".6"/><path d="M15 21 q5 4 10 0 l-1 3 q-4 2 -8 0z" fill="#8a5a2c"/>`
  :r===12?`<path d="M12 16 q0 -10 8 -10 q8 0 8 10 l0 6 -3 -2 0 -6 -10 0 0 6 -3 2z" fill="#e2b23a" opacity=".85"/><circle cx="16" cy="7" r="1" fill="${robe}"/><circle cx="20" cy="5.6" r="1.2" fill="${robe}"/><circle cx="24" cy="7" r="1" fill="${robe}"/>`
  :`<path d="M13 11 q7 -9 14 0 z" fill="${robe}" stroke="${dark}" stroke-width=".6"/><path d="M26 9 q6 -6 4 -9" stroke="${trim}" stroke-width="1.4" fill="none"/>`;
 const half=`<rect x="0" y="0" width="40" height="28" fill="#fbf3df"/><path d="M7 28 L10 21 Q20 16.5 30 21 L33 28Z" fill="${robe}"/><path d="M10 21 L15 28 M30 21 L25 28" stroke="${trim}" stroke-width="1.2"/><path d="M15.5 19 L20 24 L24.5 19" stroke="#fff" stroke-width="1.4" fill="none"/><rect x="18.6" y="23" width="2.8" height="5" fill="${trim}"/><circle cx="20" cy="13" r="5.6" fill="#f2d2ae" stroke="${dark}" stroke-width=".5"/><circle cx="18" cy="12.6" r=".7" fill="${dark}"/><circle cx="22" cy="12.6" r=".7" fill="${dark}"/>${head}<text x="7" y="26" font-size="7" fill="${red?'#c81f2a':'#17181c'}" font-family="Arial">${S}</text>`;
 return FACE[k]=`<svg viewBox="0 0 40 56" preserveAspectRatio="none" aria-hidden="true"><g>${half}</g><g transform="rotate(180 20 28)">${half}</g><line x1="2" y1="28" x2="38" y2="28" stroke="${trim}" stroke-width=".8"/><rect x=".5" y=".5" width="39" height="55" fill="none" stroke="${trim}" stroke-width="1"/></svg>`;
}
function cardHtml(c,cls){cls=cls||'';if(c<0)return`<div class="cd bk ${cls}"><i></i></div>`;const r=rkOf(c),s=stOf(c),t=RKCH[r]||r,S=SUITS[s];
 const mid=r<=10?`<div class="pips">${PIPS[r].map(([x,y])=>`<b style="left:${x}%;top:${y}%"${y>55?' class="u"':''}>${S}</b>`).join('')}</div>`:r===14?`<div class="ace">${S}</div>`:`<div class="face">${faceSvg(r,s)}</div>`;
 return`<div class="cd ${s===1||s===2?'red':''} ${cls}" data-c="${c}"><span class="ix">${t}<i>${S}</i></span>${mid}<span class="ix ix2">${t}<i>${S}</i></span><span class="ctr">${S}</span></div>`}
const CHV=[[500,'#6f3bb0','#f3d36b'],[100,'#1b1d22','#fff'],[25,'#1d8a4c','#fff'],[5,'#c8333a','#fff'],[1,'#ebe7dc','#2d6fd6']];
function chipsHtml(amt,o){o=o||{};const cols=[];let left=Math.max(0,amt|0);
 for(const[v,cc,cs]of CHV){const n=Math.floor(left/v);if(n>0){left-=n*v;cols.push([cc,cs,Math.min(n,o.per||6)])}}
 if(!cols.length)return'';
 return`<span class="stk">${cols.slice(0,o.cols||3).map(([cc,cs,n])=>`<span class="col" style="height:${15+3*(n-1)}px">${Array.from({length:n},(_,k)=>`<i class="ch" style="--cc:${cc};--cs:${cs};bottom:${k*3}px"></i>`).join('')}</span>`).join('')}</span>`}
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
function preRate(h){const[a,b]=h.map(rkOf).sort((x,y)=>y-x),s=stOf(h[0])===stOf(h[1]);
 if(a===b)return a>=7?'g':'y';
 if(a===14&&b>=11||a===13&&b===12&&s||a===14&&b>=10&&s)return'g';
 if(a===14&&(s||b>=9)||a>=10&&b>=10||s&&a-b===1&&b>=4||s&&a-b===2&&b>=6||a===13&&s)return'y';
 return'r'}
function outsJS(hole,board){
 if(board.length<3||board.length>4)return null;const cur=best5(hole.concat(board)).ev[0];if(cur>=4)return null;
 const used=new Set([...hole,...board]),hit={};let n=0;const outs=[];
 for(let c=0;c<52;c++){if(used.has(c))continue;const b=best5(hole.concat(board,[c]));const cat=b.ev[0];
  if(cat>cur&&cat>=2&&keyCards(b).some(x=>hole.includes(x))){n++;outs.push(c);hit[cat]=(hit[cat]||0)+1}}
 if(!n)return null;const tgt=+Object.keys(hit).sort((x,y)=>hit[y]-hit[x]||y-x)[0];
 const left=52-used.size,next=n/left,river=board.length===3?1-(1-n/left)*(1-n/(left-1)):next;
 return{n,outs,tgt:['','Par','Dois pares','Trinca','Sequência','Flush','Full house','Quadra','Straight flush'][tgt],next,river,street:board.length}}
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
function pkShow(on){$('pk').hidden=!on;$('app').style.visibility=on||!$('tr').hidden?'hidden':''}
const rel=i=>PKS&&PKS.me>=0?(i-PKS.me+6)%6:i;
const tagCls=t=>/^Correu/.test(t)?'f':/^Cobriu/.test(t)?'c':/^(Aumentou|Apostou)/.test(t)?'r':/^All-in/.test(t)?'a':'k';
function pkWinners(){const r=PKS.result;if(!r)return[];const w=new Set();for(const p of r.pots)for(const i of p.win)w.add(i);return[...w]}
function pkRender(){
 if(!PKS)return;const P=PKS,me=P.me>=0?P.seats[P.me]:null;
 const oldBets={};pkDoc().querySelectorAll('#pkseats .bt').forEach(b=>{oldBets[b.dataset.s]=b.getBoundingClientRect()});
 $('pkinfo').textContent=P.phase==='wait'?(P.torneio?'Torneio · montando a mesa':'Montando a mesa'):(P.hand?'Mão '+P.hand+' · Blinds '+P.blinds[0]+'/'+P.blinds[1]+' · '+(P.prize?'🏆 torneio valendo '+P.prize:P.ranked?'vale ranking':'treino'):'');
 $('dtgl').classList.toggle('on',dicasOn());
 if(P.hand!==pkPrevHand){pkPrevBoard=0;pkPrevHand=P.hand}
 const wins=new Set(pkWinners()),show=P.phase==='show'||P.phase==='runout';
 // cartas destacadas
 let hl=new Set();
 if(show&&P.result&&P.result.show){for(const i of wins){const s=P.seats[i];if(s&&s.cards.length===2&&s.cards[0]>=0)keyCards(best5(s.cards.concat(P.board))).forEach(c=>hl.add(c))}}
 else if(dicasOn()&&me&&me.cards.length===2&&P.board.length>=3&&!me.folded)keyCards(best5(me.cards.concat(P.board))).forEach(c=>hl.add(c));
 const dimOn=!show&&hl.size>0,myName=me&&me.cards.length===2&&me.cards[0]>=0&&!me.folded&&!me.out&&dicasOn()&&P.phase!=='wait'?(P.board.length>=3?evName(best5(me.cards.concat(P.board)).ev):preName(me.cards).replace(' (ótimo começo!)','')):'';
 const preCls=me&&me.cards.length===2&&me.cards[0]>=0&&!me.folded&&P.board.length===0&&P.phase==='play'&&dicasOn()&&!P.ranked?' pre-'+preRate(me.cards):'';
 let h='';
 for(let i=0;i<6;i++){
  const p=P.seats[i],pos=rel(i);
  if(!p){if(P.phase==='wait')h+=`<div class="st p${pos}"><div class="empty-seat" style="position:static;transform:none">Lugar livre</div></div>`;continue}
  const turn=P.phase==='play'&&P.turn===i,cls=['st','p'+pos,turn?'turn':'',p.folded&&!p.out?'fold':'',p.out?'out':'',wins.has(i)&&show?'win':''].join(' ');
  const bg=p.bot?'linear-gradient(135deg,#9fb3c8,#4b5d73)':avBgA(p);
  const cards=p.cards.length?`<div class="hc${i===P.me?preCls:''}">${p.cards.map(c=>cardHtml(c,hl.has(c)?'hl':(dimOn&&i===P.me?'dim':''))).join('')}</div>`:'';
  const tag=p.out?`<span class="tag k">${p.place}º lugar</span>`:p.away?'<span class="tag k">saiu</span>':p.allin&&!/All-in/.test(p.last)?'<span class="tag a">All-in</span>':p.last?`<span class="tag ${tagCls(p.last)}">${esc(p.last)}</span>`:'';
  const res=show&&P.result&&P.result.hands&&P.result.hands[i]?`<span class="tag ${wins.has(i)?'r':'k'}">${esc(P.result.hands[i])}</span>`:'';
  const kick=P.phase==='wait'&&P.host===P.me&&p.bot?`<button class="kick" data-kick="${i}" aria-label="Tirar robô">×</button>`:'';
  const say=p.say?`<div class="say" data-t="${p.say.t}">${esc(PHR[p.say.k]||'')}</div>`:'';
  h+=`<div class="${cls}" data-seat="${i}">${pos===0?cards:''}<div class="av" style="position:relative">${say}<b style="background:${bg};position:relative">${avCh(p)}<span class="avl">${p.lvl||1}</span></b>${kick}</div>${pos!==0?cards:''}<div class="nb"><b>${esc(p.name)}${i===P.me?' (você)':''}</b><span>${p.chips}</span></div>${i===P.me&&myName&&!res?`<span class="hname">${esc(myName)}</span>`:(res||tag)}</div>`;
  if(p.bet>0)h+=`<div class="bt p${pos}" data-s="${i}">${chipsHtml(p.bet,{cols:2,per:5})}<b>${p.bet}</b></div>`;
 }
 if(P.hand>0&&P.dealer>=0&&P.seats[P.dealer])h+=`<div class="dl p${rel(P.dealer)}">D</div>`;
 $('pkseats').innerHTML=h;
 // mesa
 let b='';for(let k=0;k<5;k++){const c=P.board[k];b+=c===undefined?'<div class="cd slot"></div>':cardHtml(c,(k>=pkPrevBoard?'new ':'')+(hl.has(c)?'hl':(dimOn?'dim':'')))}
 $('pkboard').innerHTML=b;pkPrevBoard=P.board.length;
 const potH=chipsHtml(P.pot,{cols:4,per:7})+'<span>Pote: '+P.pot+'</span>';if($('pkpot').dataset.h!==potH){$('pkpot').dataset.h=potH;$('pkpot').innerHTML=potH}
 // faixa de resultado
 let ban='';
 if(show&&P.result){ban=P.result.pots.map(pt=>{const nm=pt.win.map(i=>P.seats[i]?P.seats[i].name:'?').join(' e ');return nm+(pt.win.length>1?' dividem ':' levou ')+pt.amt+(pt.hand?' com '+pt.hand:' (todos correram)')}).join(' · ');
  if(P.result.show&&P.board.length===5){const w=[...wins][0],ws=P.seats[w];let lb=null;P.seats.forEach((s,i)=>{if(s&&!wins.has(i)&&!s.folded&&s.cards.length===2&&s.cards[0]>=0){const b5=best5(s.cards.concat(P.board));if(b5&&(!lb||cmpEv(b5.ev,lb)>0))lb=b5.ev}});
   if(ws&&ws.cards[0]>=0&&lb&&P.result.pots.length===1&&P.result.pots[0].win.length===1){const wb=best5(ws.cards.concat(P.board));if(wb){const wn=evName(wb.ev),ln=evName(lb);ban=ws.name+' levou '+P.result.pots[0].amt+': '+(wn===ln?wn+', venceu no desempate (carta mais alta de apoio)':wn+' vence '+ln.replace(/^Carta alta/,'carta alta'))}}}
  $('pkban').className='win'}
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
 const key=[P.torneio,P.phase,P.turn,P.cur_bet,me&&me.bet,me&&me.chips,P.hand,P.board.length,P.host===P.me,dicasOn(),P.seats.map(s=>s?s.name:'').join(),pkPre,P.result?((P.result.shown||[]).join()+'/'+P.result.show):''].join('|');
 if(key===pkBarKey)return;pkBarKey=key;
 if(P.phase==='wait'){
  const n=P.seats.filter(Boolean).length;
  if(P.host===P.me){
   bar.innerHTML=`<div class="wait"><button class="g" id="pkinv">Chamar alguém</button><div class="lvls">${[1,2,3,4].map(l=>`<button data-pl="${l}" class="${l===pkLvl?'on':''}">${['','Fácil','Médio','Difícil','Mestre'][l]}</button>`).join('')}</div><button id="pkaddbot">+ Robô</button><button class="o" id="pkstart" ${n<2?'disabled':''}>Começar (${n} jogador${n>1?'es':''})</button></div><div class="tornrow"><button id="pktor" class="${P.torneio?'on':''}" aria-pressed="${P.torneio}">🏆 Torneio valendo moedas</button><span>${P.torneio?`Cada pessoa paga ${P.fee} moedas. O prêmio (inscrições + ${P.tbonus} da casa) vai para os melhores. Blinds sobem mais rápido.`:'Ligue para disputar um prêmio em moedas (precisa de 2+ pessoas).'}</span></div><div class="status">${n<2?'Precisa de pelo menos 2 jogadores. Chame alguém da turma ou adicione robôs.':'Quando todos estiverem na mesa, toque em Começar.'}</div>`;
  }else bar.innerHTML=`<div class="status">${P.torneio?`🏆 Mesa de torneio: ao começar, cada pessoa paga ${P.fee} moedas e o prêmio vai para os melhores. `:''}${me?'Você está na mesa. Aguardando quem criou começar a partida...':'Você está assistindo.'}</div>`;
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
 pkSugKey='';pkMarkSug();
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
    if(key!==pkEqKey){pkEqKey=key;pkEq=null;setTimeout(()=>{if(pkEqKey!==key)return;pkEq={k:key,e:equityJS(me.cards,P.board,opp,1500),opp,outs:outsJS(me.cards,P.board)};pkHelp();pkMarkSug()},20)}
    if(pkEq&&pkEq.k===key){
     const A=pkAdvice();
     const lvl=A.relv<0?1:A.relv<.25?2:A.relv<.55?3:4,lab=['','Fraca','Média','Forte','Muito forte'][lvl];
     h+=`<div class="vbox sug2"><span class="lbl">${P.turn===P.me?'Sugestão':'Quando for sua vez'}</span><b>${A.s}${A.amt?' '+A.amt:''}</b><small>${A.why}</small></div>`;
     h+=`<div class="vbox"><span class="lbl">Força da sua mão</span><div class="seg l${lvl}"><i></i><i></i><i></i><i></i></div><small><b>${lab}</b> · você ganha ${Math.round(A.e*100)}% contra ${opp} adversário${opp>1?'s':''}</small></div>`;
     const O=pkEq.outs;
     if(O&&!me.folded){const show=O.outs.slice(0,8);h+=`<div class="vbox"><span class="lbl">Cartas que te ajudam</span><div class="ghosts">${show.map(c=>cardHtml(c,'sm ghost')).join('')}${O.n>8?`<span class="more2">+${O.n-8}</span>`:''}</div><small>${O.n} carta${O.n>1?'s':''} te dão <b>${O.tgt}</b> · ${Math.round(O.next*100)}% na próxima${O.street===3?`, ${Math.round(O.river*100)}% até o fim`:''}</small></div>`}
     if(A.toCall>0){const ok=A.e>=A.odds;h+=`<div class="vbox"><span class="lbl">Vale pagar ${A.toCall}?</span><div class="vs2"><span>Sua chance</span><div class="b2"><i style="width:${Math.round(A.e*100)}%;background:#2fd36b"></i></div><b>${Math.round(A.e*100)}%</b><span>Preço</span><div class="b2"><i style="width:${Math.round(A.odds*100)}%;background:#ff5a4e"></i></div><b>${Math.round(A.odds*100)}%</b></div><small class="${ok?'okv':'nov'}">${ok?'✓ Vale: sua chance é maior que o preço':'✗ Não compensa: o preço é maior que sua chance'}</small></div>`}
    }else h+='<div class="lock">Calculando sua chance...</div>';
   }
  }
 }
 h+=`<button class="more" data-more="1">${el.classList.contains('open')?'Menos dicas':'Mais dicas'}</button><div class="coach">${coach[st]}</div><div class="hbtn"><button data-hm="tab">Tabela de mãos</button><button data-hm="how">Como jogar</button>${P.prev?'<button data-hm="last">Última mão</button>':''}</div>`;
 if(el.dataset.h!==h){el.dataset.h=h;el.innerHTML=h}
}
function pkAdvice(){
 const P=PKS,me=P.seats[P.me];if(!pkEq||!me)return null;const e=pkEq.e,opp=pkEq.opp,fair=1/(opp+1),toCall=Math.max(0,P.cur_bet-me.bet),pot=P.pot,odds=toCall>0?toCall/(pot+toCall):0,relv=(e-fair)/(1-fair),bb=P.blinds[1]||20;
 const maxTo=me.bet+me.chips,minTo=Math.min(maxTo,P.cur_bet+P.min_raise),rnd=v=>Math.max(minTo,Math.min(maxTo,Math.round(v/bb)*bb));
 let s,why,btn,amt=0;
 if(toCall<=0){if(relv>.35&&maxTo>P.cur_bet){s='Apostar';amt=rnd(P.cur_bet+pot*.6);why='Mão acima da média: aposte para ganhar fichas de quem pagar.';btn='aR'}else{s='Mesa';why='Passe de graça e veja a próxima carta.';btn='aC'}}
 else if(e<odds*.95){s='Correr';why='O preço para continuar é maior que sua chance.';btn='aF'}
 else if(relv>.55&&maxTo>P.cur_bet){s='Aumentar';amt=rnd(P.cur_bet+pot*.75);why='Mão forte! Aumente para os outros pagarem mais.';btn='aR'}
 else{s=toCall>=me.chips?'All-in':'Cobrir';why='O preço compensa a sua chance.';btn='aC'}
 if(amt>=maxTo){s='All-in';amt=maxTo}
 return{s,why,btn,amt,e,odds,toCall,relv}}
let pkSugKey='';
function pkMarkSug(){
 const P=PKS;if(!P||P.ranked||!dicasOn()||P.phase!=='play'||P.turn!==P.me)return;
 const A=pkAdvice();if(!A||!pkEq||pkEq.k!==pkEqKey)return;const doc=pkDoc();
 doc.querySelectorAll('#pkbar .sugg').forEach(x=>x.classList.remove('sugg'));
 const b=doc.getElementById(A.btn);if(!b||b.disabled)return;b.classList.add('sugg');
 const rz=doc.getElementById('rz'),k=pkEqKey+'|'+P.cur_bet;
 if(A.btn==='aR'&&rz&&A.amt&&pkSugKey!==k){pkSugKey=k;rz.value=A.amt;rz.oninput&&rz.oninput()}
}
function pkLast(){
 const P=PKS,v=P&&P.prev;if(!v){toast('Ainda não teve mão anterior');return}
 const nm=i=>P.seats[i]?P.seats[i].name:'?',ST=['Pré-flop','','','Flop','Turn','River'];
 const groups={};for(const a of v.acts){(groups[a.st]=groups[a.st]||[]).push(a)}
 let h='<h2>Mão '+v.hand+'</h2>';
 for(const st of [0,3,4,5]){const acts=groups[st];if(!acts&&st>v.board.length)continue;
  h+=`<div class="lh"><b>${ST[st]}</b>${st?`<span class="mini" style="--cw:28px;display:inline-flex;gap:2px;margin-left:8px">${v.board.slice(0,st).map(c=>cardHtml(c,'sm')).join('')}</span>`:''}<ul>${(acts||[]).map(a=>`<li><span>${esc(nm(a.s))}</span><em class="tag ${tagCls(a.t)}">${esc(a.t)}</em></li>`).join('')||'<li><small style="color:var(--mute)">ninguém apostou</small></li>'}</ul></div>`}
 const cs=Object.entries(v.cards||{});
 if(cs.length)h+='<div class="lh"><b>Cartas</b><ul>'+cs.map(([i,c])=>`<li><span>${esc(nm(+i))}${+i===P.me?' (você)':''}</span><span class="mini" style="--cw:28px;display:inline-flex;gap:2px">${c.map(x=>cardHtml(x,'sm')).join('')}</span>${v.board.length>=3&&c.length===2?`<small style="color:var(--mute)">${esc(evName(best5(c.concat(v.board)).ev))}</small>`:''}</li>`).join('')+'</ul></div>';
 if(v.result)h+='<p class="lvlup">'+v.result.pots.map(pt=>esc(pt.win.map(nm).join(' e '))+(pt.win.length>1?' dividiram ':' levou ')+pt.amt+(pt.hand?' com '+esc(pt.hand):'')).join(' · ')+'</p>';
 pkModal(h);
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
 if(c)h+=`<div class="rw">${c.treino?'<div><b style="font-size:16px;padding:6px 0">Treino</b><small>sem ranking</small></div>':`<div><b class="${c.pts>=0?'up':'down'}">${c.pts>=0?'+':''}${c.pts}</b><small>pontos (${c.total})</small></div>`}<div><b>+${c.xp}</b><small>XP</small></div><div><b class="coins">+${c.coins}</b><small>moedas</small></div></div>${c.prize?`<p class="lvlup">🏆 Prêmio do torneio: +${c.prize} moedas!</p>`:''}${c.up?`<p class="lvlup">Subiu para o nível ${c.lvl}!</p>`:''}${c.medals&&c.medals.length?`<p>Novas medalhas:</p><div class="newm">${c.medals.map(k=>`<span class="chip gold">${MEDAL[k]?MEDAL[k][0]:k}</span>`).join('')}</div>`:''}`;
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
 if(t.id==='pktor'){const r=await post('/pk/torneio',{on:!PKS.torneio});if(r.err)toast(r.err);return}
 if(t.id==='pkaddbot'){const r=await post('/pk/bot',{lvl:pkLvl});if(r.err)toast(r.err);return}
 if(t.id==='pkstart'){t.disabled=true;const r=await post('/pk/start',{});if(r.err){toast(r.err);t.disabled=false}else{if(dicasOn()&&!ls.get('pkHow')){ls.set('pkHow','1');pkHow()}}return}
 if(t.dataset.kick){const r=await post('/pk/kick',{seat:+t.dataset.kick});if(r.err)toast(r.err);return}
 if(t.dataset.more){$('pkhelp').classList.toggle('open');$('pkhelp').dataset.h='';pkHelp();return}
 if(t.dataset.hm==='tab'){pkTable();return}
 if(t.dataset.hm==='how'){pkHow();return}
 if(t.dataset.hm==='last'){pkLast();return}
 if(t.id==='dtgl'){const v=!dicasOn();if(myProf){myProf.prefs=Object.assign({},myProf.prefs,{dicas:v})}pkBarKey='';pkRender();toast(v?'Dicas ligadas':'Dicas desligadas');post('/pref',{dicas:v});return}
 if(t.id==='pkpip'){pipOpen();return}
 if(t.id==='pkmenu'){pkModal('<h2>Menu</h2><button data-hm2="how">Como jogar</button><button data-hm2="tab">Tabela de mãos</button>'+(PKS&&PKS.prev?'<button data-hm2="last">Última mão</button>':'')+'<button id="pksom">Som: '+(som?'ligado':'desligado')+'</button><button id="pkleave" class="o">Sair da mesa</button>');
  $('pkmbox').querySelector('[data-hm2="how"]').onclick=pkHow;if($('pkmbox').querySelector('[data-hm2="last"]'))$('pkmbox').querySelector('[data-hm2="last"]').onclick=pkLast;$('pkmbox').querySelector('[data-hm2="tab"]').onclick=pkTable;
  $('pksom').onclick=()=>{som=!som;ls.set('sinucaSom',som?'1':'0');$('pksom').textContent='Som: '+(som?'ligado':'desligado')};
  $('pkleave').onclick=async()=>{show('pkm',false);await post('/leave',{})};return}
});
function pkInvite(){
 const av=lastLobby?lastLobby.users.filter(u=>u.id!==myId&&u.st==='livre'):[];
 pkModal('<h2>Chamar para o poker</h2><ul class="plist" id="pkinvl">'+(av.length?av.map(u=>`<li><span class="ini on" style="background:${avBgA(u)}">${avCh(u)}<span class="lv">${u.lvl}</span></span><span class="tx"><b>${esc(u.name)}</b><small class="ok">Disponível</small></span><button class="g" data-inv="${esc(u.id)}">Chamar</button></li>`).join(''):'<li class="empty">Ninguém disponível agora. Mande o link para a turma ou complete a mesa com robôs.</li>')+'</ul>');
 $('pkinvl').addEventListener('click',async e=>{const b=e.target.closest('[data-inv]');if(!b)return;b.disabled=true;b.textContent='Chamando...';const d=await post('/invite',{to:b.dataset.inv});toast(d.err||'Convite enviado!');if(d.err){b.disabled=false;b.textContent='Chamar'}});
}


/* ================= TRUCO ================= */
let TRS=null,trCov=false,trBarKey='',trShownLast=null,trPrevPlayed=0,trBanT=null,trLastLog='';
const TR_ORDER=[4,5,6,7,12,11,13,14,2,3],TR_SP={2:0,0:1,1:2,3:3},TR_ASK={3:'Truco',6:'Seis',9:'Nove',12:'Doze'},TR_NXT={1:3,3:6,6:9,9:12};
const TR_RN={4:'4',5:'5',6:'6',7:'7',12:'Dama',11:'Valete',13:'Rei',14:'Ás',2:'2',3:'3'},TR_RS={4:'4',5:'5',6:'6',7:'7',12:'Q',11:'J',13:'K',14:'A',2:'2',3:'3'};
const trPow=(c,m)=>c<0?-1:(rkOf(c)===m?100+TR_SP[stOf(c)]:TR_ORDER.indexOf(rkOf(c)));
function trShow(on){$('tr').hidden=!on;if(on)$('app').style.visibility='hidden';else if($('pk').hidden)$('app').style.visibility=''}
const trRel=i=>{const P=TRS,me=P.me>=0?P.me:0;return P.mode===1?(i===me?0:2):(i-me+4)%4};
const trMyTeam=()=>TRS.me>=0?TRS.seats[TRS.me].team:0;
function trStrengthJS(hand,mani,vazas,team,mode){
 if(!hand.length)return 0;const pw=hand.map(c=>trPow(c,mani)).sort((a,b)=>b-a);
 let sc=pw.reduce((s,p)=>s+(p<100?Math.min(p,100)/9:1.15+(p-100)*.12),0)/3;
 sc+=.25*vazas.filter(v=>v.w===team).length-.3*vazas.filter(v=>v.w===1-team).length;if(mode===2)sc+=.06;return Math.max(0,Math.min(1.3,sc))}
function trSugCard(P){
 const me=P.seats[P.me],h=me.hand,m=P.mani,ord=h.map((c,k)=>k).sort((a,b)=>trPow(h[a],m)-trPow(h[b],m)),team=me.team;
 if(!P.played.length){if(!P.vazas.length)return ord.length===3?ord[1]:ord[ord.length-1];if(P.vazas.some(v=>v.w===team)&&ord.length>=2)return ord[0];return ord[ord.length-1]}
 let best=-2,bs=-1;for(const x of P.played){const p=trPow(x.c,m);if(p>best){best=p;bs=x.s}}
 if(P.seats[bs].team===team)return ord[0];
 for(const k of ord)if(trPow(h[k],m)>best)return k;
 return ord[0]}
function trAdvice(P){
 const me=P.seats[P.me];if(!me)return null;const s=trStrengthJS(me.hand,P.mani,P.vazas,me.team,P.mode);
 let ask=false,ans=null;
 if(P.can_ask)ask=s>=.75+.04*[1,3,6,9,12].indexOf(P.value);
 if(P.ask&&P.ask.team!==me.team){const acc=.6+.04*[1,3,6,9,12].indexOf(P.ask.to)-(P.score[1-me.team]+P.value>=12?.2:0);ans=s>=acc+.35&&P.ask.to<12?'raise':s>=acc?'accept':'fold'}
 return{s,ask,ans,card:P.phase==='play'&&!P.ask&&P.turn===P.me&&me.hand.length?trSugCard(P):-1}}
function trRender(){
 if(!TRS)return;const P=TRS,me=P.me>=0?P.seats[P.me]:null,mt=me?me.team:0,d=dicasOn(),train=!P.ranked&&d;
 $('trinfo').textContent=P.phase==='wait'?(P.mode===2?'2 contra 2 · montando a mesa':'1 contra 1 · montando a mesa'):(P.ferro?'Mão de ferro · ':'')+'Mão '+P.handno+' · '+(P.ranked?'vale ranking':'treino');
 $('trdtgl').classList.toggle('on',d);
 // placar
 const vz=[0,1,2].map(k=>{const v=P.vazas[k];return v?`<i class="${v.w<0?'e':v.w===mt?'w':'l'}">${v.w<0?'=':''}</i>`:'<i></i>'}).join('');
 setH('trscore',P.phase==='wait'?`<div class="tm us"><b>Nós</b></div><span class="x">×</span><div class="tm them"><b>Eles</b></div>`:
  `<div class="tm us"><b>${P.score[mt]}</b><small>NÓS</small></div><span class="x">×</span><div class="tm them"><b>${P.score[1-mt]}</b><small>ELES</small></div><span class="val">vale ${P.value}</span><span class="vz" title="Rodadas desta mão">${vz}</span>`);
 // vira
 setH('trvira',P.vira!=null&&P.phase!=='wait'&&P.phase!=='over'?`<div class="deck">${cardHtml(-1)}<div class="vc">${cardHtml(P.vira)}</div></div><small>Vira · manilha: ${TR_RN[P.mani]}</small>`:'');
 // jogadores
 let h='';const seatsIdx=P.mode===1?[0,2]:[0,1,2,3];
 for(const i of seatsIdx){
  const p=P.seats[i],pos=trRel(i);
  if(!p){h+=`<div class="ts p${pos}">${P.phase==='wait'&&P.me>=0?`<button class="empty2" data-tswap="${i}">Lugar livre<br><small>${P.mode===2&&(i%2)===(P.me%2)?'(sua dupla)':'(adversário)'} · sentar aqui</small></button>`:'<div class="empty2">Lugar livre</div>'}</div>`;continue}
  const turn=(P.phase==='play'||P.phase==='onze')&&P.turn===i,team=p.team===mt?'us':'them';
  const bg=p.bot?'linear-gradient(135deg,#9fb3c8,#4b5d73)':avBgA(p);
  const kick=P.phase==='wait'&&P.host===P.me&&p.bot?`<button class="kick" data-trkick="${i}" aria-label="Tirar robô">×</button>`:'';
  const sg=(P.sinais||[]).filter(s=>s.s===i).pop();
  const say=sg?`<div class="sig ${sg.spy?'spy':''} ${sg.me?'mine':''}" data-t="${sg.t}"><b>${TR_SIG[sg.k][0]}</b><small>${sg.me?'seu sinal: '+TR_SIG[sg.k][1]:sg.spy?'👀 '+TR_SIG[sg.k][1]+'?':TR_SIG[sg.k][1]}</small></div>`:p.say?`<div class="say" data-t="${p.say.t}">${esc(PHR[p.say.k]||'')}</div>`:'';
  const lg=P.log.length&&P.log[P.log.length-1].s===i&&P.phase==='play'?`<span class="tlog">${esc(P.log[P.log.length-1].t)}</span>`:'';
  const backs=p.n&&i!==P.me?`<div class="backs">${Array.from({length:p.n},()=>cardHtml(-1)).join('')}</div>`:'';
  h+=`<div class="ts p${pos} ${team} ${turn?'turn':''}" data-seat="${i}">${backs}<div class="av" style="position:relative">${say}<b style="background:${bg};position:relative">${avCh(p)}<span class="avl">${p.lvl||1}</span></b>${kick}</div><div class="nb"><b>${esc(p.name)}${i===P.me?' (você)':''}</b><span>${p.team===mt?'Nós':'Eles'}${p.away?' · saiu':''}</span></div>${lg}</div>`;
 }
 $('trseats').innerHTML=h;
 // cartas jogadas
 let best=-2,bs=-1;for(const x of P.played){const pw=trPow(x.c,P.mani);if(pw>best){best=pw;bs=x.s}}
 setH('trplay',P.played.map(x=>`<div class="pc p${trRel(x.s)} ${(P.phase==='vaza'||d)&&x.s===bs&&x.c>=0?'win':''}">${cardHtml(x.c)}</div>`).join(''));
 if(P.played.length>trPrevPlayed)pkS.deal(0);trPrevPlayed=P.played.length;
 // minha mão
 const A=train&&me&&P.me>=0?trAdvice(P):null;
 let mh='';
 if(me&&me.hand.length&&P.phase!=='wait'){const can=P.phase==='play'&&P.turn===P.me&&!P.ask;
  mh=me.hand.map((c,k)=>{const cls=(d&&rkOf(c)===P.mani?'mani ':'')+(A&&A.card===k&&can?'sugc':'');return cardHtml(c,cls).replace('<div class="cd','<div data-tri="'+k+'" class="cd')}).join('');
  $('trhand').className=can?'can':''}
 // mão de onze: cartas do parceiro
 let partner='';
 if(P.phase==='onze'&&P.mode===2&&me){const pi=[0,1,2,3].find(i=>i!==P.me&&P.seats[i]&&P.seats[i].team===mt);if(pi!=null&&P.seats[pi].hand[0]>=0)partner=P.seats[pi].hand.map(c=>cardHtml(c)).join('')}
 setH('trhand',mh);setH('trpartner',partner);$('trpartner').className=partner?'partner':'';
 // faixa
 const ban=$('trban');
 if(P.phase==='show'&&P.result){ban.className='res';ban.textContent=P.msg}
 else if(P.ask&&P.phase==='play'){ban.className='big';ban.textContent=TR_ASK[P.ask.to].toUpperCase()+'!'}
 else{ban.className='';ban.textContent=P.phase==='vaza'&&P.msg?'':''}
 const lastLog=P.handno+'|'+P.log.length;if(lastLog!==trLastLog){trLastLog=lastLog;if(P.ask&&P.phase==='play'){snd(.2,520,.12,'square');setTimeout(()=>snd(.2,780,.18,'square'),120)}}
 for(const s of P.sinais||[]){if(trSigSeen.has(s.id))continue;trSigSeen.add(s.id);
  if(s.spy)toast('👀 Você viu o sinal de '+(P.seats[s.s]?P.seats[s.s].name:'um adversário')+': '+TR_SIG[s.k][1]+'!');
  else if(s.me&&s.caught)toast('😬 Xiii! '+(s.caught>1?'Os adversários':'Um adversário')+' viu seu sinal.');
  else if(!s.me)pkS.pop()}
 trBar(A);trHelp(A);
 if(P.phase==='over')trOver();
}
function trBar(A){
 const P=TRS,bar=$('trbar'),me=P.me>=0?P.seats[P.me]:null;
 const key=[P.phase,P.turn,P.mode,P.ask&&P.ask.to,P.ask&&JSON.stringify(P.ask.prop),P.ask&&P.ask.prop&&Math.ceil(P.ask.prop.until-(Date.now()/1000+off)),P.can_ask,P.value,me&&me.hand.length,P.vazas.length,trCov,P.host===P.me,P.seats.map(s=>s?s.name:'').join(),A&&A.ask,A&&A.ans,P.msg].join('|');
 if(key===trBarKey)return;trBarKey=key;
 if(P.phase==='wait'){
  const n=(P.mode===1?[0,2]:[0,1,2,3]).filter(i=>P.seats[i]).length,need=P.mode===1?2:4;
  if(P.host===P.me){bar.innerHTML=`<div class="wait"><div class="modes"><button data-trmode="1" class="${P.mode===1?'on':''}">1 contra 1</button><button data-trmode="2" class="${P.mode===2?'on':''}">2 contra 2</button></div><button class="g" id="trinv">Chamar alguém</button><div class="lvls">${[1,2,3,4].map(l=>`<button data-tl="${l}" class="${l===pkLvl?'on':''}">${['','Fácil','Médio','Difícil','Mestre'][l]}</button>`).join('')}</div><button id="traddbot">+ Robô</button><button class="o" id="trstart" ${n<need?'disabled':''}>Começar (${n}/${need})</button></div><div class="status">${n<need?'Complete a mesa: chame a turma ou adicione robôs. Toque num lugar livre para escolher sua dupla.':'Mesa completa! Toque em Começar.'}</div>`}
  else bar.innerHTML=`<div class="status">Você está na mesa. Aguardando quem criou começar...${P.me>=0?' Toque num lugar livre para trocar de lugar.':''}</div>`;
  return}
 if(!me){bar.innerHTML=`<div class="status">Você está assistindo${P.phase==='play'&&P.seats[P.turn]?' · vez de '+esc(P.seats[P.turn].name):''}</div>`;return}
 if(P.phase==='onze'&&P.turn===P.me){bar.innerHTML=`<div class="trask">Mão de onze! ${P.mode===2?'Veja as cartas da sua dupla e decida':'Decida'}:</div><div class="tracts"><button class="acc" id="tron1">Jogar (vale 3)</button><button class="flee" id="tron0">Correr (eles ganham 1)</button></div>`;return}
 if(P.phase==='play'&&P.ask&&P.ask.team!==me.team&&(P.turn===P.me||P.mode===2)){
  const asker=P.seats[P.ask.by],pr=P.ask.prop,bo=P.ask.bot_op,AN={accept:'aceitar',fold:'correr',raise:'aumentar'};
  let top=`${esc(asker?asker.name:'?')} pediu <b>${TR_ASK[P.ask.to].toUpperCase()}</b>! Se aceitar, a mão vale ${P.ask.to}.`;
  if(pr&&pr.s===P.me)top+=`<br><small>Você quer ${AN[pr.a]}. Esperando sua dupla (${Math.max(0,Math.ceil(pr.until-(Date.now()/1000+off)))}s)... dá para mudar.</small>`;
  else if(pr)top+=`<br><small>🗣️ ${esc(P.seats[pr.s].name)} quer <b>${AN[pr.a]}</b>. Concorda ou escolha outra coisa.</small>`;
  else if(P.mode===2&&!bo)top+=`<br><small>Combine com sua dupla: quem responder primeiro faz a proposta.</small>`;
  if(bo)top+=`<br><small>🤖 ${esc(P.seats[bo.s].name.split(' (')[0])}: eu ${{accept:'aceitaria 👍',fold:'correria 🏃',raise:'aumentaria 🔥'}[bo.a]}</small>`;
  const lab=(k,t)=>pr&&pr.s!==P.me&&pr.a===k?'Concordo: '+t:t;
  bar.innerHTML=`<div class="trask">${top}</div><div class="tracts"><button class="acc" id="tracc">${lab('accept','Aceitar')}</button><button class="flee" id="trfold">${lab('fold','Correr ('+(P.mode===2?'eles ganham':'ele ganha')+' '+P.value+')')}</button>${P.ask.to<12?`<button class="tru" id="trraise">${lab('raise',TR_ASK[TR_NXT[P.ask.to]].toUpperCase()+'!')}</button>`:''}</div>`;
  if(pr&&pr.s===P.me){const id={accept:'tracc',fold:'trfold',raise:'trraise'}[pr.a];const b2=$(id);if(b2)b2.classList.add('mine')}
  if(A&&A.ans){const id={accept:'tracc',fold:'trfold',raise:'trraise'}[A.ans];const b2=$(id);if(b2)b2.classList.add('sugg')}
  return}
 if(P.phase==='play'&&P.turn===P.me&&!P.ask){
  bar.innerHTML=`<div class="status">Sua vez: toque numa carta para jogar${trCov?' (coberta)':''}</div><div class="tracts">${P.mode===2?'<button id="trsigb">😉 Sinal</button>':''}${P.can_ask?`<button class="tru" id="trask">${TR_ASK[TR_NXT[P.value]].toUpperCase()}!</button>`:''}${P.vazas.length?`<button class="cov ${trCov?'on':''}" id="trcov">${trCov?'✓ ':''}Jogar coberta</button>`:''}</div>`;
  if(A&&A.ask&&$('trask'))$('trask').classList.add('sugg');
  return}
 let t='';
 if(P.phase==='play'){const tp=P.seats[P.turn];t=P.ask?'Esperando a resposta de '+(tp?tp.name:'...'):'Vez de '+(tp?tp.name:'...')}
 else if(P.phase==='onze')t='Mão de onze: esperando a decisão';
 else if(P.phase==='vaza')t=P.msg||'';
 else if(P.phase==='show')t='Próxima mão em instantes...';
 else if(P.phase==='over')t='Fim da partida';
 bar.innerHTML=`<div class="status">${esc(t)}</div>${P.mode===2&&me.hand.length&&(P.phase==='play'||P.phase==='onze'||P.phase==='vaza')?'<div class="tracts"><button id="trsigb">😉 Fazer sinal para a dupla</button></div>':''}`;
}
const TR_SIG={zap:['😉','Zap'],copas:['🤨','Copas'],espadilha:['😏','Espadilha'],pica:['😛','Pica-fumo'],tres:['😬','Tenho 3'],dois:['😙','Tenho 2'],nada:['😑','Não tenho nada']};
let trSigSeen=new Set();
function trSigPal(){const pal=$('trpal');pal.innerHTML='<div class="sigh">Sinal para sua dupla <small>(cuidado: cada adversário tem 30% de chance de ver)</small></div>'+Object.entries(TR_SIG).map(([k,[e,t]])=>`<button data-trsig="${k}"><span>${e}</span>${t}</button>`).join('');pal.classList.add('sigpal');pal.hidden=false}
function trHelp(A){
 const P=TRS,el=$('trhelp'),d=dicasOn();$('trmain').classList.toggle('nohelp',!d);el.hidden=!d;if(!d)return;
 const me=P.me>=0?P.seats[P.me]:null;let h='';
 if(P.phase==='wait')h+=`<div class="coach">Truco Paulista: cada um recebe 3 cartas e vence a mão quem ganhar 2 das 3 rodadas. A partida vai até 12 pontos. Peça <b>TRUCO</b> para a mão valer 3 (depois 6, 9 e 12)!</div>`;
 else if(P.mani){
  if(me&&!P.ranked&&A){const lvl=A.s<.45?1:A.s<.65?2:A.s<.85?3:4,lab=['','Fraca','Média','Forte','Muito forte'][lvl];
   let sug='';
   if(P.ask&&A.ans&&P.turn===P.me)sug={accept:'Aceite: sua mão aguenta.',fold:'Corra: sua mão está fraca para essa aposta.',raise:'Aumente! Sua mão está muito forte.'}[A.ans];
   else if(A.ask&&P.turn===P.me)sug='Peça truco! Sua mão está forte.';
   else if(A.card>=0)sug='Jogue a carta marcada em verde.';
   h+=`<div class="vbox sug2"><span class="lbl">Sugestão</span><b>${sug?esc(sug.split(':')[0].split('!')[0]):'Aguarde sua vez'}</b><small>${sug&&sug.includes(':')?esc(sug.split(':')[1]):''}</small></div><div class="vbox"><span class="lbl">Força da sua mão</span><div class="seg l${lvl}"><i></i><i></i><i></i><i></i></div><small><b>${lab}</b>${me.hand.filter(c=>rkOf(c)===P.mani).length?' · você tem manilha!':''}</small></div>`}
  else if(me&&P.ranked)h+='<p class="lock">Sugestões de jogada e força da mão ficam só no treino contra robôs.</p>';
  h+=`<div class="vbox"><span class="lbl">Ordem das cartas (fraca → forte)</span><div class="order">${TR_ORDER.map(r=>`<span class="${r===P.mani?'m':''}">${TR_RS[r]}</span>`).join('')}</div><small>As manilhas desta mão são os <b>${TR_RN[P.mani]}</b> e ganham de todas:</small><div class="suits"><span><b>♣</b> Zap</span>›<span><b style="color:#ff6b6b">♥</b> Copas</span>›<span><b>♠</b> Espadilha</span>›<span><b style="color:#ff6b6b">♦</b> Pica-fumo</span></div></div>`;
  if(P.mode===2)h+=`<div class="vbox"><span class="lbl">Cola dos sinais (só a dupla deveria ver)</span><div class="sigl">${Object.values(TR_SIG).map(([e,t])=>`<span>${e} ${t}</span>`).join('')}</div></div>`;
  h+=`<div class="coach">Ganha a mão quem fizer 2 rodadas. Se a 1ª empatar ("cangar"), quem ganhar a 2ª leva. A partir da 2ª rodada dá para jogar carta coberta (vale zero) para esconder o jogo.</div>`;
 }
 h=`<button class="more" data-trmore="1">${el.classList.contains('open')?'Menos dicas':'Mais dicas'}</button>`+h;
 if(el.dataset.h!==h){el.dataset.h=h;el.innerHTML=h}
}
function trModal(html){$('trmbox').innerHTML=html+'<button id="trmx">Fechar</button>';show('trm',true);$('trmx').onclick=()=>show('trm',false)}
function trHow(){
 const s=[['Duplas','No 2 contra 2, quem senta na sua frente é sua dupla. No 1 contra 1, é você contra um.'],['Cartas','Cada um recebe 3 cartas. Uma carta é virada na mesa (a vira): a próxima na ordem vira manilha e ganha de todas.'],['Ordem','Da mais fraca para a mais forte: 4, 5, 6, 7, Dama, Valete, Rei, Ás, 2, 3. Entre manilhas: ♣ Zap > ♥ Copas > ♠ Espadilha > ♦ Pica-fumo.'],['Rodadas','Cada um joga uma carta por rodada; a maior vence. Ganha a mão quem fizer 2 das 3 rodadas.'],['Truco!','Na sua vez, peça TRUCO: se aceitarem, a mão vale 3. Quem aceitou pode pedir SEIS, depois NOVE e DOZE. Se correrem, você leva o valor anterior.'],['Mão de onze','Quem chega a 11 pontos vê as cartas da dupla e decide se joga (vale 3) ou corre (o outro time ganha 1). Não dá para trucar.'],['Vitória','Ganha quem fizer 12 pontos primeiro.']];
 trModal('<h2>Como jogar truco</h2><div class="steps">'+s.map(([t,d],i)=>`<div><i>${i+1}</i><span><b>${t}</b><br>${d}</span></div>`).join('')+'</div>');
}
function trOver(){
 const P=TRS;if(!P.last||trShownLast===P.last.id)return;trShownLast=P.last.id;
 const c=P.me>=0?P.last.c[String(P.me)]:null,host=P.host===P.me,mt=trMyTeam(),win=P.last.team===mt;
 let h=`<div class="ball8"><b>${win&&P.me>=0?'🏆':'♣'}</b></div><h2>${P.me>=0?(win?'Vitória!':'Não foi dessa vez'):esc(P.last.names)+' venceu'}</h2><p style="text-align:center;font-size:22px;font-weight:900">Nós ${P.last.score[mt]} × ${P.last.score[1-mt]} Eles</p>`;
 if(c)h+=`<div class="rw">${c.treino?'<div><b style="font-size:16px;padding:6px 0">Treino</b><small>sem ranking</small></div>':`<div><b class="${c.pts>=0?'up':'down'}">${c.pts>=0?'+':''}${c.pts}</b><small>pontos (${c.total})</small></div>`}<div><b>+${c.xp}</b><small>XP</small></div><div><b class="coins">+${c.coins}</b><small>moedas</small></div></div>${c.up?`<p class="lvlup">Subiu para o nível ${c.lvl}!</p>`:''}${c.medals&&c.medals.length?`<p>Novas medalhas:</p><div class="newm">${c.medals.map(k=>`<span class="chip gold">${MEDAL[k]?MEDAL[k][0]:k}</span>`).join('')}</div>`:''}`;
 h+=(host?'<button class="g" id="tragain">Jogar de novo</button>':'<p style="text-align:center">Quem criou a mesa pode começar outra.</p>')+'<button id="trlobby">Voltar ao início</button>';
 $('trmbox').innerHTML=h;show('trm',true);
 if(host)$('tragain').onclick=async()=>{show('trm',false);const r=await post('/tr/again',{});if(r.err)toast(r.err)};
 $('trlobby').onclick=async()=>{show('trm',false);await post('/leave',{})};
 if(win&&P.me>=0)pkS.win();
}
function trInvite(){
 const av=lastLobby?lastLobby.users.filter(u=>u.id!==myId&&u.st==='livre'):[];
 trModal('<h2>Chamar para o truco</h2><ul class="plist" id="trinvl">'+(av.length?av.map(u=>`<li><span class="ini on" style="background:${avBgA(u)}">${avCh(u)}<span class="lv">${u.lvl}</span></span><span class="tx"><b>${esc(u.name)}</b><small class="ok">Disponível</small></span><button class="g" data-inv="${esc(u.id)}">Chamar</button></li>`).join(''):'<li class="empty">Ninguém disponível agora. Use o botão "Chamar p/ truco" da tela inicial para avisar no celular.</li>')+'</ul>');
 $('trinvl').addEventListener('click',async e=>{const b=e.target.closest('[data-inv]');if(!b)return;b.disabled=true;b.textContent='Chamando...';const d=await post('/invite',{to:b.dataset.inv});toast(d.err||'Convite enviado!');if(d.err){b.disabled=false;b.textContent='Chamar'}});
}
$('tr').addEventListener('click',async e=>{
 const t=e.target.closest('button,[data-tri]');if(!t)return;unlock();
 const tr=async(path,body)=>{const r=await post(path,body||{});if(r.err){toast(r.err);trBarKey='';trBar(TRS&&!TRS.ranked&&dicasOn()&&TRS.me>=0?trAdvice(TRS):null)}return r};
 if(t.dataset.tri!=null){const P=TRS;if(!P||P.phase!=='play'||P.turn!==P.me||P.ask)return;const k=+t.dataset.tri;t.style.transform='translateY(-40px) scale(.9)';t.style.opacity='.4';const c=trCov;trCov=false;await tr('/tr/play',{idx:k,cov:c});return}
 if(t.dataset.trmode){await tr('/tr/mode',{mode:+t.dataset.trmode});return}
 if(t.dataset.tl){pkLvl=+t.dataset.tl;trBarKey='';trBar();return}
 if(t.dataset.trkick){await tr('/tr/kick',{seat:+t.dataset.trkick});return}
 if(t.dataset.tswap){await tr('/tr/swap',{seat:+t.dataset.tswap});return}
 if(t.dataset.trmore){$('trhelp').classList.toggle('open');$('trhelp').dataset.h='';trHelp(TRS&&!TRS.ranked&&TRS.me>=0?trAdvice(TRS):null);return}
 switch(t.id){
  case'traddbot':await tr('/tr/bot',{lvl:pkLvl});break;
  case'trstart':t.disabled=true;await tr('/tr/start');break;
  case'trinv':trInvite();break;
  case'trask':await tr('/tr/truco');snd(.2,520,.12,'square');break;
  case'tracc':await tr('/tr/answer',{a:'accept'});break;
  case'trfold':await tr('/tr/answer',{a:'fold'});break;
  case'trraise':await tr('/tr/answer',{a:'raise'});break;
  case'tron1':await tr('/tr/onze',{play:true});break;
  case'tron0':await tr('/tr/onze',{play:false});break;
  case'trsigb':trSigPal();break;
  case'trcov':trCov=!trCov;trBarKey='';trBar(null);break;
  case'trdtgl':{const on=!dicasOn();const r=await post('/pref',{dicas:on});if(!r.err&&r.prof)myProf=r.prof;trBarKey='';trRender();break}
  case'tremo':{const pal=$('trpal');if(pal.classList.contains('sigpal')){pal.classList.remove('sigpal');pal.innerHTML=''}if(!pal.innerHTML)pal.innerHTML=PHR.map((s,k)=>`<button data-trsay="${k}">${s}</button>`).join('');pal.hidden=!pal.hidden;break}
  case'trmenu':trModal('<h2>Menu</h2><button id="trhow">Como jogar truco</button><button id="trsom">Som: '+(som?'ligado':'desligado')+'</button><button id="trleave" class="o">Sair da mesa</button>');
   $('trhow').onclick=trHow;$('trsom').onclick=()=>{som=!som;ls.set('sinucaSom',som?'1':'0');$('trsom').textContent='Som: '+(som?'ligado':'desligado')};$('trleave').onclick=async()=>{show('trm',false);await post('/leave',{})};break;
 }
 if(t.dataset.trsig){$('trpal').hidden=true;$('trpal').classList.remove('sigpal');$('trpal').innerHTML='';const r=await post('/tr/sinal',{k:t.dataset.trsig});if(r.err)toast(r.err);else toast('Sinal enviado para sua dupla');return}
 if(t.dataset.trsay){$('trpal').hidden=true;const r=await post('/tr/say',{k:+t.dataset.trsay});if(r.err)toast(r.err)}
});
setInterval(()=>{
 if(!TRS||$('tr').hidden)return;
 document.querySelectorAll('#trseats .say,#trseats .sig').forEach(b=>{if(Date.now()/1000+off-(+b.dataset.t)>4)b.remove()});
 if(TRS.ask&&TRS.ask.prop)trBar(!TRS.ranked&&dicasOn()&&TRS.me>=0?trAdvice(TRS):null);
 if(!(TRS.phase==='play'||TRS.phase==='onze')||TRS.turn==null)return;
 const el=document.querySelector('#tr [data-seat="'+TRS.turn+'"] .av');if(!el)return;
 const rem=TRS.deadline-(Date.now()/1000+off),p=Math.max(0,Math.min(100,rem/TRS.turn_secs*100));
 el.style.setProperty('--p',p.toFixed(1));el.style.setProperty('--c',rem<7?'#ff5a4e':'#2fd36b');
},250);

$('rpl').onclick=()=>{unlock();startReplay()};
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
 $('wfan').innerHTML=cardHtml(mkC(14,0))+cardHtml(mkC(14,1));$('pfan').innerHTML=cardHtml(mkC(14,0))+cardHtml(mkC(13,1));$('tfan').innerHTML=cardHtml(mkC(4,3))+cardHtml(mkC(7,1))+cardHtml(mkC(14,0));
 setTimeout(()=>{if(!$('splash').classList.contains('off'))$('splt').innerHTML='<b>Acordando o servidor...</b>Quando ninguém joga por um tempo, ele tira um cochilo. Leva até 1 minuto para acordar.'},2500);
 poll();startLoop();
})();
}
</script>
</body>
</html>
"""

ADMIN_PAGE = r"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Admin · Jogos da Turma</title><link rel="icon" href="/icon-192.png">
<style>
:root{--bg:#0d0f14;--card:#171a22;--line:#262a35;--tx:#eef0f5;--mut:#8b91a1;--grn:#2fd36b;--red:#ff5a4e;--yel:#ffc94a;--blu:#4ea3ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{position:sticky;top:0;z-index:5;background:rgba(13,15,20,.92);backdrop-filter:blur(10px);border-bottom:1px solid var(--line);padding:12px 16px;display:flex;align-items:center;gap:12px}
header img{width:34px;height:34px;border-radius:9px}header h1{font-size:17px;margin:0;flex:1}header small{color:var(--mut);display:block;font-weight:500;font-size:12px}
main{max-width:980px;margin:0 auto;padding:16px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:16px}
.card h2{font-size:15px;margin:0 0 12px;display:flex;align-items:center;gap:8px}.card h2 span{color:var(--mut);font-weight:500;font-size:13px;margin-left:auto}
button{font:inherit;font-weight:700;color:var(--tx);background:#232733;border:1px solid #31364400;border-radius:12px;padding:9px 14px;cursor:pointer;min-height:40px}
button:hover{background:#2c3140}button.g{background:var(--grn);color:#062b14}button.r{background:rgba(255,90,78,.14);color:#ff8a80}button.b{background:rgba(78,163,255,.14);color:#9ccaff}
input{font:inherit;color:var(--tx);background:#0f1218;border:1px solid var(--line);border-radius:12px;padding:10px 12px;min-height:42px;width:100%}
input:focus{outline:2px solid var(--blu);border-color:transparent}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}.stat{background:#10131a;border-radius:14px;padding:12px}.stat b{font-size:22px;display:block}.stat small{color:var(--mut)}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px 8px;border-bottom:1px solid var(--line);vertical-align:middle}th{color:var(--mut);font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.04em}
td .row{flex-wrap:nowrap;justify-content:flex-end}td button{min-height:34px;padding:6px 10px;font-size:13px}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block;background:#3a3f4c;margin-right:6px}.dot.on{background:var(--grn);box-shadow:0 0 8px var(--grn)}
.mut{color:var(--mut);font-size:13px}.tag{font-size:11px;background:#232733;border-radius:8px;padding:2px 7px;color:var(--mut);margin-left:6px}
#login{max-width:380px;margin:12vh auto;text-align:center}#login img{width:72px;border-radius:18px}#login h1{font-size:22px}
#toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);background:#fff;color:#111;font-weight:700;border-radius:14px;padding:12px 18px;box-shadow:0 12px 30px rgba(0,0,0,.5);z-index:20;max-width:90vw}
#toast.err{background:var(--red);color:#fff}
#dlg{position:fixed;inset:0;background:rgba(0,0,0,.6);display:grid;place-items:center;z-index:15;padding:16px}#dlg>div{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:20px;width:min(420px,100%);display:grid;gap:12px}
#dlg h3{margin:0;font-size:17px}#dlg p{margin:0;color:var(--mut)}
[hidden]{display:none!important}
@media(max-width:700px){.hide-m{display:none}td,th{padding:9px 4px}td .row{flex-wrap:wrap}}
</style></head><body>
<section id="login"><img src="/icon-192.png" alt=""><h1>Painel do admin</h1><p class="mut">Digite a senha que você colocou na variável ADMIN_PIN do Render.</p>
<form id="lf" class="row" style="flex-wrap:nowrap"><input id="pw" type="password" placeholder="Senha do admin" autocomplete="current-password"><button class="g">Entrar</button></form></section>
<div id="app" hidden>
<header><img src="/icon-192.png" alt=""><h1>Painel do admin<small id="sub"></small></h1><button id="reload">Atualizar</button><button id="out">Sair</button></header>
<main>
<div class="stats" id="stats"></div>
<div class="card"><h2>Jogadores <span id="pcount"></span></h2><input id="q" placeholder="Buscar jogador..." style="margin-bottom:8px">
<table><thead><tr><th>Nome</th><th class="hide-m">Nível</th><th class="hide-m">Sinuca</th><th class="hide-m">Poker</th><th>Moedas</th><th class="hide-m">Último acesso</th><th></th></tr></thead><tbody id="plist"></tbody></table></div>
<div class="card"><h2>Campeonato da semana <span id="cinfo"></span></h2><div id="cbox"></div>
<div class="row" style="margin-top:10px"><button class="b" data-a="camp_close">Fechar inscrições agora</button><button class="b" data-a="camp_round">Encerrar rodada agora</button><button class="r" data-a="camp_reset">Reiniciar campeonato</button></div></div>
<div class="card"><h2>Papo da turma</h2><p class="mut" style="margin:0 0 8px">Apaga todas as mensagens do chat do saguão.</p><button class="r" data-a="chat_clear">Limpar o papo da turma</button></div>
<div class="card"><h2>Mesas abertas <span id="rcount"></span></h2><div id="rlist"></div></div>
<div class="card"><h2>Backup <span id="bkinfo"></span></h2>
<p class="mut" style="margin-top:0">O servidor faz um backup sozinho toda semana e guarda os 4 últimos. Você também pode baixar uma cópia para o seu computador.</p>
<div class="row"><button class="g" id="bknow">Fazer backup agora</button><button class="b" id="bkdl">Baixar cópia (.json)</button><button id="bkup">Restaurar de um arquivo...</button><input type="file" id="bkfile" accept=".json,application/json" hidden></div>
<table style="margin-top:10px"><tbody id="bklist"></tbody></table></div>
</main></div>
<div id="dlg" hidden><div><h3 id="dt"></h3><p id="dp"></p><input id="di"><div class="row" style="justify-content:flex-end"><button id="dn">Cancelar</button><button class="g" id="dy">Confirmar</button></div></div></div>
<div id="toast" hidden></div>
<script>
const $=id=>document.getElementById(id);let PW='',DATA=null;
try{PW=sessionStorage.getItem('admpw')||''}catch(e){}
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function toast(t,err){const e=$('toast');e.textContent=t;e.className=err?'err':'';e.hidden=false;clearTimeout(e._t);e._t=setTimeout(()=>e.hidden=true,3500)}
async function api(a,body){try{const r=await fetch('/adm/'+a,{method:'POST',headers:{'Content-Type':'application/json','X-A':PW},body:JSON.stringify(body||{})});return await r.json()}catch(e){return{err:'Sem conexão com o servidor'}}}
function ago(t){if(!t)return'—';const s=Date.now()/1000-t;if(s<60)return'agora';if(s<3600)return Math.floor(s/60)+' min';if(s<86400)return Math.floor(s/3600)+' h';return Math.floor(s/86400)+' dias'}
function when(t){return t?new Date(t*1000).toLocaleString('pt-BR',{dateStyle:'short',timeStyle:'short'}):'nunca'}
function ask(title,text,val,type){return new Promise(res=>{$('dt').textContent=title;$('dp').textContent=text;const i=$('di');i.hidden=val===null;i.value=val||'';i.type=type||'text';$('dlg').hidden=false;if(val!==null)setTimeout(()=>i.focus(),50);
 const done=v=>{$('dlg').hidden=true;$('dy').onclick=$('dn').onclick=i.onkeydown=null;res(v)};$('dy').onclick=()=>done(val===null?true:i.value);$('dn').onclick=()=>done(null);i.onkeydown=e=>{if(e.key==='Enter')done(i.value)}})}
async function load(){const d=await api('list');if(d.err){if(d.auth===0||/Senha|desligado|tentativas/.test(d.err)){$('app').hidden=true;$('login').hidden=false}toast(d.err,1);return false}
 DATA=d;$('login').hidden=true;$('app').hidden=false;render();loadBk();return true}
function render(){const d=DATA,q=$('q').value.trim().toLowerCase();
 $('sub').textContent='Temporada '+d.season+' · dados em '+d.db;
 const on=d.players.filter(p=>p.on).length,coins=d.players.reduce((a,p)=>a+p.coins,0),push=d.players.filter(p=>p.push).length;
 $('stats').innerHTML=[[d.players.length,'jogadores'],[on,'online agora'],[d.rooms.length,'mesas abertas'],[push,'com avisos no celular'],[coins.toLocaleString('pt-BR'),'moedas na turma']].map(([b,s])=>`<div class="stat"><b>${b}</b><small>${s}</small></div>`).join('');
 const ps=d.players.filter(p=>!q||p.name.toLowerCase().includes(q));$('pcount').textContent=ps.length;
 $('plist').innerHTML=ps.map(p=>`<tr><td><span class="dot ${p.on?'on':''}"></span><b>${esc(p.name)}</b>${p.push?'<span class="tag">🔔</span>':''}</td><td class="hide-m">${p.lvl}</td><td class="hide-m">${p.elo}</td><td class="hide-m">${p.pk}</td><td>${p.coins}</td><td class="hide-m mut">${p.on?'online':ago(p.last)}</td>
 <td><div class="row"><button data-a="pin" data-id="${p.id}">Novo PIN</button><button data-a="coins" data-id="${p.id}">Moedas</button><button data-a="rename" data-id="${p.id}">Nome</button><button class="r" data-a="del" data-id="${p.id}">Excluir</button></div></td></tr>`).join('')||'<tr><td colspan="7" class="mut">Ninguém encontrado.</td></tr>';
 $('rcount').textContent=d.rooms.length;
 $('rlist').innerHTML=d.rooms.length?`<table><tbody>${d.rooms.map(r=>`<tr><td><b>${r.game}</b> <span class="mut">${esc(r.names.join(', '))}</span></td><td><div class="row"><button class="r" data-a="close" data-rid="${r.id}">Encerrar mesa</button></div></td></tr>`).join('')}</tbody></table>`:'<p class="mut" style="margin:0">Nenhuma mesa aberta agora.</p>';
 $('bkinfo').textContent='último: '+when(d.bk_at);
 const c=d.camp,stn={insc:'inscrições abertas',jogo:'em andamento',fim:'encerrado',cancel:'cancelado'};$('cinfo').textContent=stn[c.state]||c.state;
 let ch='';
 if(c.state==='insc')ch=`<p class="mut" style="margin:0">${c.n} inscrito(s)${c.n?': '+c.names.map(esc).join(', '):''}. Fecha ${when(c.close)}.</p>`;
 if(c.state==='jogo')ch=`<p class="mut" style="margin:0 0 8px">${esc(c.rname)} · prazo ${when(c.deadline)}. Se alguém jogou fora do sistema, defina o vencedor:</p>`+(c.pend.length?`<table><tbody>${c.pend.map(m=>`<tr><td>${esc(m.an)} <span class="mut">x</span> ${esc(m.bn)}</td><td><div class="row"><button data-a="camp_win" data-pid="${m.a}">Vitória ${esc(m.an)}</button><button data-a="camp_win" data-pid="${m.b}">Vitória ${esc(m.bn)}</button></div></td></tr>`).join('')}</tbody></table>`:'<p class="mut">Nenhuma partida pendente.</p>');
 if(c.state==='fim')ch=`<p style="margin:0">🏆 Campeão: <b>${esc(c.champ)}</b></p>`;
 if(c.state==='cancel')ch=`<p class="mut" style="margin:0">${esc(c.msg)}</p>`;
 $('cbox').innerHTML=ch}
async function loadBk(){const d=await api('backups');if(d.err)return;
 $('bklist').innerHTML=d.list.length?d.list.map(k=>{const s=k.slice(3),dt=s.slice(0,10).split('-').reverse().join('/'),hr=s.slice(11,13)+':'+s.slice(13,15),tipo=s.includes('_manual')?'manual':s.includes('antes')?'antes de restaurar':'automático';
  return`<tr><td>${dt} às ${hr} <span class="tag">${tipo}</span></td><td><div class="row"><button class="b" data-a="bkget" data-k="${k}">Baixar</button><button class="r" data-a="bkres" data-k="${k}">Restaurar</button></div></td></tr>`}).join(''):'<tr><td class="mut">Ainda não há backups guardados.</td></tr>'}
function download(obj,name){const b=new Blob([JSON.stringify(obj)],{type:'application/json'}),a=document.createElement('a');a.href=URL.createObjectURL(b);a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),2000)}
const P=id=>DATA.players.find(p=>p.id===id);
document.addEventListener('click',async e=>{const b=e.target.closest('button[data-a]');if(!b)return;const a=b.dataset.a,p=b.dataset.id&&P(b.dataset.id);let r;
 if(a==='pin'){const v=await ask('Novo PIN para '+p.name,'Digite 4 números. Ele vai precisar entrar de novo com esse PIN.','','tel');if(v==null)return;r=await api('pin',{id:p.id,pin:v.trim()})}
 if(a==='coins'){const v=await ask('Moedas para '+p.name,'Ele tem '+p.coins+'. Digite quanto dar (ou um número negativo para tirar).','100','number');if(v==null)return;r=await api('coins',{id:p.id,n:parseInt(v,10)})}
 if(a==='rename'){const v=await ask('Trocar nome','Novo nome para '+p.name+' (até 16 letras).',p.name);if(v==null)return;r=await api('rename',{id:p.id,name:v})}
 if(a==='del'){if(!await ask('Excluir '+p.name+'?','O perfil, as moedas, medalhas e o ranking dele serão apagados. Dá para recuperar só restaurando um backup.',null))return;r=await api('del',{id:p.id})}
 if(a==='close'){if(!await ask('Encerrar mesa?','Quem estiver nela volta para o início. A partida não conta para o ranking.',null))return;r=await api('close',{rid:b.dataset.rid})}
 if(a==='camp_close'){if(!await ask('Fechar inscrições agora?','As chaves são sorteadas na hora (precisa de pelo menos 3 inscritos).',null))return;r=await api('camp_close')}
 if(a==='camp_round'){if(!await ask('Encerrar a rodada agora?','Partidas não jogadas são decididas por W.O. (avança quem pediu a partida; senão, o mais bem colocado).',null))return;r=await api('camp_round')}
 if(a==='camp_reset'){if(!await ask('Reiniciar o campeonato?','Apaga as chaves e inscrições desta semana e abre inscrições de novo. Prêmios já pagos continuam.',null))return;r=await api('camp_reset')}
 if(a==='camp_win'){r=await api('camp_win',{pid:b.dataset.pid})}
 if(a==='chat_clear'){if(!await ask('Limpar o papo da turma?','Todas as mensagens do chat do saguão serão apagadas.',null))return;r=await api('chat_clear')}
 if(a==='bkget'){r=await api('bkget',{k:b.dataset.k});if(r.ok){download(r.data,'jogos-turma-'+b.dataset.k.slice(3)+'.json');return}}
 if(a==='bkres'){if(!await ask('Restaurar este backup?','Todos os dados atuais serão trocados pelos do backup (antes disso o servidor guarda uma cópia de segurança). Quem estiver jogando será desconectado.',null))return;r=await api('restore',{k:b.dataset.k})}
 if(r){if(r.err)toast(r.err,1);else{toast(r.msg||'Feito!');load()}}
});
$('lf').onsubmit=async e=>{e.preventDefault();PW=$('pw').value;try{sessionStorage.setItem('admpw',PW)}catch(x){}if(await load())toast('Bem-vindo!')};
$('out').onclick=()=>{PW='';try{sessionStorage.removeItem('admpw')}catch(x){}$('app').hidden=true;$('login').hidden=false;$('pw').value=''};
$('reload').onclick=()=>load().then(ok=>ok&&toast('Atualizado'));$('q').oninput=render;
$('bknow').onclick=async()=>{const r=await api('backup');if(r.err)toast(r.err,1);else{toast(r.msg);load()}};
$('bkdl').onclick=async()=>{const r=await api('export');if(r.err)return toast(r.err,1);download(r.data,'jogos-turma-'+new Date().toISOString().slice(0,10)+'.json')};
$('bkup').onclick=()=>$('bkfile').click();
$('bkfile').onchange=async()=>{const f=$('bkfile').files[0];$('bkfile').value='';if(!f)return;let data;try{data=JSON.parse(await f.text())}catch(e){return toast('Esse arquivo não é um backup válido',1)}
 const n=data&&data.profiles?Object.keys(data.profiles).length:0;if(!await ask('Restaurar este arquivo?','Ele tem '+n+' jogadores. Todos os dados atuais serão trocados por estes (antes o servidor guarda uma cópia de segurança).',null))return;
 const r=await api('restore',{data});if(r.err)toast(r.err,1);else{toast(r.msg);load()}};
if(PW)load();else $('pw').focus();
setInterval(()=>{if(!$('app').hidden&&$('dlg').hidden)api('list').then(d=>{if(!d.err){DATA=d;render()}})},15000);
</script></body></html>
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
    try:
        vapid()
    except Exception as e:
        print("Avisos no celular indisponíveis:", e, flush=True)
    threading.Thread(target=saver, daemon=True).start()
    threading.Thread(target=pk_loop, daemon=True).start()
    ip = meu_ip()
    srv = Servidor(("0.0.0.0", PORT), H)
    print("")
    print("  SINUCA 8 BALL - servidor ligado!")
    print("  ---------------------------------")
    print("  Dados guardados em: %s" % ("banco Postgres (DATABASE_URL)" if DB_URL else store.file))
    print("  Jogadores cadastrados: %d" % len(profiles))
    print("  Painel do admin: %s" % ("/admin (senha na variável ADMIN_PIN)" if ADMIN_PIN else "desligado (crie a variável ADMIN_PIN)"))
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
