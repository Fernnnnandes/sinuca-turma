# -*- coding: utf-8 -*-
"""
Sinuca 8 Ball - jogo de sinuca para a rede local (mesmo Wi-Fi), sem propaganda.
Como usar:  python sinuca_servidor.py      (porta opcional: python sinuca_servidor.py 9000)
Depois mande para o pessoal o endereco que aparecer na tela.
Usa so a biblioteca padrao do Python, nao precisa instalar nada.
"""
import json, os, secrets, socket, sys, threading, time, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

NUVEM = bool(os.environ.get("PORT"))  # no Render a porta vem pela variavel PORT
PORT = int(os.environ.get("PORT") or (sys.argv[1] if len(sys.argv) > 1 else 8080))
TURN = 40          # segundos por jogada
ONLINE = 16        # segundos sem sinal para aparecer offline
FORGET = 600       # segundos sem sinal para sair de tudo

lock = threading.Lock()
cond = threading.Condition(lock)
LV = [1]       # versao do saguao
users = {}    # token -> {id, name, seen, room, seat}
rooms = {}    # id -> {v, seats:[token|None, token|None], game, aim}
invites = {}  # token do convidado -> {from, at}
notes = {}    # token -> aviso


def now():
    return time.time()


def uname(tok):
    u = users.get(tok)
    return u["name"] if u else "?"


def is_on(tok):
    u = users.get(tok)
    return bool(u) and now() - u["seen"] < ONLINE


def pubroom(r):
    return {"v": r["v"], "seats": [{"name": uname(t), "on": is_on(t)} if t else None for t in r["seats"]],
            "game": r["game"]}


def lobby():
    t0 = now()
    us = []
    for tok, u in users.items():
        if t0 - u["seen"] < ONLINE and u.get("name"):
            st = "livre" if not u["room"] else ("jogando" if u["seat"] >= 0 else "assistindo")
            us.append({"id": u["id"], "name": u["name"], "st": st})
    us.sort(key=lambda x: x["name"].lower())
    rs = []
    for rid, r in rooms.items():
        rs.append({"id": rid, "names": [uname(t) if t else "(vago)" for t in r["seats"]],
                   "watch": sum(1 for u in users.values() if u["room"] == rid and u["seat"] < 0)})
    return {"users": us, "rooms": rs}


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
                g["msg"] = "%s saiu da mesa." % u["name"]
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


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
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
                if me:
                    me["seen"] = now()
                    o["me"] = {"id": me["id"], "room": me["room"], "seat": me["seat"], "name": me["name"]}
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
        self.out(404, {"err": "nao encontrado"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > 1_000_000:
            return self.out(413, {"err": "grande demais"})
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.out(400, {"err": "json invalido"})
        p = urlparse(self.path).path
        tok = str(d.get("token") or "")
        with lock:
            cond.notify_all()
            if p != "/aim":
                LV[0] += 1
            if p == "/hello":
                nome = str(d.get("name") or "").strip()[:16]
                if not tok or not nome:
                    return self.out(400, {"err": "Digite seu nome"})
                u = users.get(tok)
                if not u:
                    u = users[tok] = {"id": secrets.token_hex(4), "name": nome, "seen": now(), "room": None, "seat": -1}
                u["name"] = nome
                u["seen"] = now()
                return self.out(200, {"ok": 1})
            me = users.get(tok)
            if not me:
                return self.out(403, {"err": "Entre com seu nome primeiro"})
            me["seen"] = now()

            # ---- saguao ----
            if p == "/invite":
                alvo = next((t for t, u in users.items() if u["id"] == d.get("to")), None)
                if not alvo or alvo == tok or not is_on(alvo):
                    return self.out(409, {"err": "Essa pessoa nao esta disponivel"})
                if users[alvo]["room"]:
                    return self.out(409, {"err": "Essa pessoa ja esta numa mesa"})
                invites[alvo] = {"from": tok, "at": now()}
                return self.out(200, {"ok": 1})
            if p == "/answer":
                inv = invites.pop(tok, None)
                if not inv:
                    return self.out(409, {"err": "O convite expirou"})
                de = inv["from"]
                if not d.get("ok"):
                    notes[de] = "%s recusou o convite." % me["name"]
                    return self.out(200, {"ok": 1})
                if not is_on(de) or users[de]["room"]:
                    return self.out(409, {"err": "Quem chamou nao esta mais disponivel"})
                leave(tok)
                rid = secrets.token_hex(3)
                rooms[rid] = {"v": 1, "seats": [de, tok], "game": None, "aim": None, "aseq": 0}
                users[de].update(room=rid, seat=0)
                me.update(room=rid, seat=1)
                notes[de] = "%s aceitou! Boa partida." % me["name"]
                return self.out(200, {"ok": 1})
            if p == "/watch":
                if d.get("room") not in rooms:
                    return self.out(409, {"err": "Essa mesa acabou"})
                leave(tok)
                me.update(room=d.get("room"), seat=-1)
                return self.out(200, {"ok": 1})
            if p == "/leave":
                leave(tok)
                return self.out(200, {"ok": 1})

            # ---- mesa ----
            r = rooms.get(me["room"])
            if not r:
                return self.out(409, {"err": "Voce nao esta numa mesa"})
            seat = r["seats"].index(tok) if tok in r["seats"] else -1
            g = r["game"]
            if p == "/aim":
                if g and g.get("phase") == "aim" and seat == g.get("turn"):
                    r["aim"] = d.get("aim")
                    r["aseq"] += 1
                return self.out(200, {"ok": 1})
            if p == "/timeout":
                if not g or g.get("phase") != "aim" or now() < g.get("deadline", 1e18):
                    return self.out(409, {"err": "ainda nao"})
                o_ = 1 - g["turn"]
                g["turn"] = o_
                g["hand"] = True
                g["msg"] = "Tempo esgotado! Bola na mão para %s." % (uname(r["seats"][o_]) if r["seats"][o_] else "Jogador %d" % (o_ + 1))
                r["aim"] = None
            elif p == "/new":
                if seat < 0:
                    return self.out(403, {"err": "So quem esta jogando pode iniciar"})
                if g and g.get("phase") == "moving":
                    return self.out(409, {"err": "Espere as bolas pararem"})
                r["game"] = d.get("game")
                r["aim"] = None
            elif p == "/shot":
                if not g or g.get("phase") != "aim" or seat != g.get("turn"):
                    return self.out(409, {"err": "Nao e sua vez"})
                g["phase"] = "moving"
                g["shot"] = d.get("shot")
                r["aim"] = None
            elif p == "/result":
                if not g or g.get("phase") != "moving" or seat < 0 or (g.get("shot") or {}).get("id") != d.get("id"):
                    return self.out(409, {"err": "ignorado"})
                r["game"] = d.get("game")
            else:
                return self.out(404, {"err": "nao encontrado"})
            g = r["game"]
            if g and g.get("phase") == "aim":
                g["deadline"] = now() + TURN
            r["v"] += 1
            o = {"room": pubroom(r), "now": now()}
        self.out(200, o)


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
<span id="net" title="Conexão"></span>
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
<div class="hero"><div class="ball8"><b>8</b></div><h1>SINUCA <span>8 BALL</span></h1><p class="sub">Sem propaganda. Só a turma.</p></div>
<form class="card" id="nf"><label for="jn">Seu nome</label><div class="row"><input id="jn" maxlength="16" placeholder="Como a turma te chama" autocomplete="off"><button class="o" id="jok">Entrar</button></div><p id="je"></p></form>
<div class="card"><h3><span class="dot"></span>Online agora <span class="cnt" id="cnt"></span></h3><ul id="ulist"><li class="empty">Ninguém por aqui ainda.</li></ul></div>
<div class="card"><h3>Mesas rolando</h3><ul id="rlist"><li class="empty">Nenhuma partida agora.</li></ul></div>
<p class="sub">Mande o endereço desta página para a turma e chame alguém para jogar.</p>
</div>
</section>

<div class="ov" id="inv"><div class="box"><div class="ball8"><b>8</b></div><h2 id="invt"></h2><p>Bora uma partida?</p><div class="bar"><i id="invb" style="width:100%"></i></div><button id="iyes" class="g">Aceitar</button><button id="ino">Agora não</button></div></div>
<div class="ov" id="ov"><div class="box"><div class="ball8"><b>8</b></div><h2 id="ovt"></h2><p id="ovp"></p><button id="again" class="g">Jogar de novo</button><button id="ovlobby">Voltar ao saguão</button></div></div>
<div class="ov" id="menu"><div class="box">
<h2>Menu</h2>
<button id="mnovo" class="g">Novo jogo</button>
<button id="msom">Som: ligado</button>
<button id="mlugar">Sair da mesa</button>
<p>PC: mova o mouse para mirar, segure e puxe para trás para dar força. Celular: arraste o dedo na mesa para girar o taco e puxe a barra de força. Setas do teclado fazem ajuste fino.</p>
<button id="mfechar">Fechar</button>
</div></div>
<div id="toast"></div>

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
const $=id=>document.getElementById(id);
const ls={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
let TK=ls.get('sinucaTk');if(!TK){TK=Math.random().toString(36).slice(2)+Date.now().toString(36);ls.set('sinucaTk',TK)}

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
 if(d.room&&d.room.v>V){V=d.room.v;seats=d.room.seats;onGame(d.room.game);hud()}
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
 setTimeout(poll,wait);
}
function switchRoom(rid){
 myRoom=rid;V=0;AS=0;G=null;balls=[];seats=[null,null];sim=false;pending=null;playing=null;remote=null;anims=[];clearTimeout(waitT);
 show('ov',false);show('menu',false);if(rid){invShown=false;show('inv',false)}
 $('lobby').classList.toggle('show',!rid);
 if(rid){layout();hud();hint()}
}
function lobbyUI(lb){
 $('cnt').textContent=lb.users.length?lb.users.length+(lb.users.length>1?' pessoas':' pessoa'):'';
 const st={livre:'<small class="ok">Disponível</small>',jogando:'<small>Jogando</small>',assistindo:'<small>Assistindo</small>'};
 let h=lb.users.map(u=>{
  const mine=u.id===myId,bt=mine?'<small>você</small>':(u.st==='livre'&&myId?`<button class="g" data-inv="${esc(u.id)}">Chamar</button>`:'');
  return`<li><span class="ini on" style="background:${avBg(u.name)}">${esc(u.name.charAt(0).toUpperCase())}</span><span class="tx"><b>${esc(u.name)}</b>${st[u.st]||''}</span>${bt}</li>`}).join('');
 if(!lb.users.length)h='<li class="empty">Ninguém por aqui ainda.</li>';
 else if(myId&&lb.users.length<2)h+='<li class="empty">Esperando mais alguém abrir o link...</li>';
 if($('ulist').dataset.h!==h){$('ulist').dataset.h=h;$('ulist').innerHTML=h}
 const r=lb.rooms.length?lb.rooms.map(r=>`<li><span class="tx"><b>${esc(r.names[0])} <span style="color:var(--mute)">vs</span> ${esc(r.names[1])}</b><small>${r.watch?r.watch+' assistindo':'Partida em andamento'}</small></span>${myId?`<button data-watch="${esc(r.id)}">Assistir</button>`:''}</li>`).join(''):'<li class="empty">Nenhuma partida agora.</li>';
 if($('rlist').dataset.h!==r){$('rlist').dataset.h=r;$('rlist').innerHTML=r}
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
 show('ov',g.phase==='over');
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
 if(me===G.shot.by)go();else waitT=setTimeout(go,3000);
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
function cushion(b,ax){
 if(b.n!==0||!rec||rec.sideDone||!rec.spin[0])return;
 rec.sideDone=true;const sp=Math.sqrt(b.vx*b.vx+b.vy*b.vy),k=rec.spin[0]*.45*sp;
 if(ax==='x')b.vy+=(b.vx>0?1:-1)*k;else b.vx+=(b.vy>0?-1:1)*k;
}
function tick(){
 const h=1/600;
 for(let s=0;s<10;s++){
  for(const b of balls){
   if(!b.in||(!b.vx&&!b.vy))continue;const sp=Math.sqrt(b.vx*b.vx+b.vy*b.vy);
   b.x+=b.vx*h;b.y+=b.vy*h;
   const ns=Math.max(0,sp-(140+.5*sp)*h);
   if(ns<4){b.vx=0;b.vy=0}else{b.vx*=ns/sp;b.vy*=ns/sp}
   if(b.x<-1||b.x>L+1||b.y<-1||b.y>W+1){pot(b);continue}
   let hit=0;
   if(b.x<R&&!inMouthY(b.y)){b.x=R;b.vx=Math.abs(b.vx)*.8;hit=b.vx;cushion(b,'x')}else if(b.x>L-R&&!inMouthY(b.y)){b.x=L-R;b.vx=-Math.abs(b.vx)*.8;hit=-b.vx;cushion(b,'x')}
   if(b.y<R&&!inMouthX(b.x)){b.y=R;b.vy=Math.abs(b.vy)*.8;hit=b.vy;cushion(b,'y')}else if(b.y>W-R&&!inMouthX(b.x)){b.y=W-R;b.vy=-Math.abs(b.vy)*.8;hit=-b.vy;cushion(b,'y')}
   for(const[jx,jy]of JAWS){const dx=b.x-jx,dy=b.y-jy,d2=dx*dx+dy*dy;if(d2<R*R&&d2>0){const d=Math.sqrt(d2),nx=dx/d,ny=dy/d;b.x=jx+nx*R;b.y=jy+ny*R;const vn=b.vx*nx+b.vy*ny;if(vn<0){b.vx-=1.7*vn*nx;b.vy-=1.7*vn*ny;hit=-vn}}}
   if(hit>60)snd(hit/6000,180,.08,'sine');
  }
  for(let i=0;i<balls.length;i++){const a=balls[i];if(!a.in)continue;
   for(let j=i+1;j<balls.length;j++){const b=balls[j];if(!b.in)continue;
    const dx=b.x-a.x,dy=b.y-a.y,d2=dx*dx+dy*dy;if(d2>=4*R*R||d2===0)continue;
    const d=Math.sqrt(d2),nx=dx/d,ny=dy/d,ov=(2*R-d)/2;
    a.x-=nx*ov;a.y-=ny*ov;b.x+=nx*ov;b.y+=ny*ov;
    const vr=(a.vx-b.vx)*nx+(a.vy-b.vy)*ny;if(vr<=0)continue;
    const k=vr*1.95/2;a.vx-=k*nx;a.vy-=k*ny;b.vx+=k*nx;b.vy+=k*ny;
    if(rec&&rec.first===null){if(a.n===0)rec.first=b.n;else if(b.n===0)rec.first=a.n}
    if(rec&&!rec.hitDone&&(a.n===0||b.n===0)){rec.hitDone=true;const c=a.n===0?a:b,f=-rec.spin[1]*k*.85;c.vx+=rec.dx*f;c.vy+=rec.dy*f}
    snd(vr/3200,1900+Math.random()*700,.04);
   }}
 }
}

/* placar */
const mini=n=>`<i class="mb ${n>8?'st':''}" style="--c:${col(n)}"></i>`;
function hud(){
 for(const i of[0,1]){
  $('p'+i).classList.toggle('on',!!G&&G.turn===i&&G.phase!=='over');
  const nm=seats[i]?seats[i].name:'';
  $('n'+i).innerHTML=esc(nm?nm+(seats[i].on?'':' (offline)'):'(saiu)')+(me===i?'<em>você</em>':'');
  const b=$('a'+i).firstElementChild;b.textContent=nm?nm.trim().charAt(0).toUpperCase():'?';b.style.background=nm?avBg(nm):'#333';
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
 rot=innerHeight>innerWidth*1.15;document.body.classList.toggle('port',rot);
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
 g=c.createRadialGradient(RL+L/2,RL+W/2,20,RL+L/2,RL+W/2,L*.62);g.addColorStop(0,'#2fb8f3');g.addColorStop(.55,'#1797db');g.addColorStop(1,'#0b5f9c');
 c.fillStyle=g;c.fillRect(fx,fy,fw,fh);
 // textura do feltro
 const id=c.getImageData(Math.round(fx*K),Math.round(fy*K),Math.round(fw*K),Math.round(fh*K)),d=id.data;
 for(let i=0;i<d.length;i+=4){const n=(Math.random()-.5)*10;d[i]+=n;d[i+1]+=n;d[i+2]+=n}
 c.putImageData(id,Math.round(fx*K),Math.round(fy*K));
 // tabelas (almofadas) com bisel
 const cush=(pts)=>{c.beginPath();c.moveTo(pts[0][0],pts[0][1]);for(const p of pts.slice(1))c.lineTo(p[0],p[1]);c.closePath();c.fillStyle='#0d6aa8';c.fill();c.strokeStyle='rgba(255,255,255,.18)';c.lineWidth=1;c.stroke()};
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
 [[0,'#e9eef5'],[.01,'#e9eef5'],[.011,'#2d7ff9'],[.026,'#2d7ff9'],[.027,'#fbf3e1'],[.04,'#fbf3e1'],[.041,'#f2dcac'],[.56,'#dcb877'],[.561,'#111'],[.575,'#111'],[.576,'#ffb648'],[.59,'#ffb648'],[.591,'#16181d'],[.75,'#262a33'],[.751,'#ff8a1f'],[.76,'#ff8a1f'],[.761,'#16181d'],[1,'#0b0c0f']].forEach(([o,cc])=>g.addColorStop(o,cc));
 cx.fillStyle=g;cx.beginPath();cx.moveTo(back,-2.5);cx.lineTo(back+490,-6.5);cx.arcTo(back+496,-6.5,back+496,0,6.5);cx.arcTo(back+496,6.5,back+490,6.5,6.5);cx.lineTo(back,2.5);cx.closePath();cx.fill();
 const hl=cx.createLinearGradient(0,-6,0,6);hl.addColorStop(0,'rgba(255,255,255,.35)');hl.addColorStop(.45,'rgba(255,255,255,0)');hl.addColorStop(1,'rgba(0,0,0,.25)');
 cx.fillStyle=hl;cx.beginPath();cx.moveTo(back,-2.5);cx.lineTo(back+490,-6.5);cx.lineTo(back+490,6.5);cx.lineTo(back,2.5);cx.closePath();cx.fill();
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
function loop(t){
 const dt=Math.min(.1,(t-last)/1000);last=t;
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
  }else if(remote){
   let da=remote.a-aim;da=Math.atan2(Math.sin(da),Math.cos(da));aim+=da*Math.min(1,dt*14);
   power+=(remote.p-power)*Math.min(1,dt*14);
   if(G.hand){const c=cue();c.x+=(remote.x-c.x)*Math.min(1,dt*14);c.y+=(remote.y-c.y)*Math.min(1,dt*14);c.px=c.x;c.py=c.y}
   if(remote.s&&(remote.s[0]!==spin[0]||remote.s[1]!==spin[1])){spin=remote.s.slice();spinUI()}
   pwr();
  }
 }
 for(const a of anims)a.t+=dt;anims=anims.filter(a=>a.t<.3);
 if(t-lastTimer>100){lastTimer=t;timer()}
 draw(t);requestAnimationFrame(loop);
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

addEventListener('keydown',e=>{if(e.target.tagName==='INPUT'||!myTurn())return;if(e.key==='ArrowLeft'||e.key==='ArrowUp'){aim-=e.shiftKey?.002:.008;e.preventDefault()}if(e.key==='ArrowRight'||e.key==='ArrowDown'){aim+=e.shiftKey?.002:.008;e.preventDefault()}});

/* menu */
$('gear').onclick=()=>show('menu',true);$('mfechar').onclick=()=>show('menu',false);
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
async function hello(){
 const nm=$('jn').value.trim();if(!nm){$('je').textContent='Digite seu nome.';$('jn').focus();return}
 unlock();ls.set('sinucaNome',nm);const d=await post('/hello',{name:nm});
 $('je').textContent=d.err||'';if(!d.err){$('jok').textContent='Salvar';toast('Pronto, '+nm+'! Agora é só chamar alguém.')}
}
$('nf').onsubmit=e=>{e.preventDefault();hello()};

(async()=>{
 $('lobby').classList.add('show');layout();spinUI();pwr();
 if($('jn').value.trim()){await post('/hello',{name:$('jn').value.trim()});$('jok').textContent='Salvar'}
 poll();requestAnimationFrame(loop);
})();
}
</script>
</body>
</html>
"""


if __name__ == "__main__":
    ip = meu_ip()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    link = "http://%s:%d" % (ip, PORT)
    print("")
    print("  SINUCA 8 BALL - servidor ligado!")
    print("  ---------------------------------")
    print("  Neste computador:   http://localhost:%d" % PORT)
    print("  Para o pessoal:     %s" % link)
    print("")
    print("  Para desligar: feche esta janela ou aperte Ctrl+C.")
    print("")
    if NUVEM:
        print("Rodando na nuvem na porta %d" % PORT)
    try:
        if not NUVEM:
            webbrowser.open("http://localhost:%d" % PORT)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Servidor desligado.")
