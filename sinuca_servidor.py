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
ONLINE = 10        # segundos sem sinal para aparecer offline
FORGET = 600       # segundos sem sinal para sair de tudo

lock = threading.Lock()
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
            try:
                v = int(q.get("v", ["0"])[0])
            except ValueError:
                v = 0
            tok = self.headers.get("X-T", "")
            with lock:
                prune()
                o = {"now": now()}
                me = users.get(tok)
                if me:
                    me["seen"] = now()
                    o["me"] = {"id": me["id"], "room": me["room"], "seat": me["seat"], "name": me["name"]}
                    r = rooms.get(me["room"])
                    if r:
                        if v != r["v"]:
                            o["room"] = pubroom(r)
                        o["aim"] = r["aim"]
                    inv = invites.get(tok)
                    if inv:
                        o["invite"] = {"name": uname(inv["from"])}
                    if tok in notes:
                        o["note"] = notes.pop(tok)
                if q.get("l") == ["1"]:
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
                rooms[rid] = {"v": 1, "seats": [de, tok], "game": None, "aim": None}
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
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>Sinuca 8 Ball</title>
<link href="https://fonts.googleapis.com/css2?family=Baloo+2:wght@600;700;800&display=swap" rel="stylesheet">
<style>
:root{color-scheme:dark;--bg:#0b0b0d;--bar:#141519;--line:#2a2d35;--ink:#f2f4f7;--mute:#9aa1ad;--gold:#ffb300;--org:#f58220;--grn:#2fbf4a}
*{box-sizing:border-box;min-width:0;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;background:var(--bg);color:var(--ink);font:600 15px/1.3 'Baloo 2',system-ui,sans-serif;overflow:hidden;user-select:none;-webkit-user-select:none}
button{font:inherit;font-weight:800;cursor:pointer;border:0;border-radius:12px;min-height:44px;padding:0 18px;color:#fff;background:#2b2f38;box-shadow:inset 0 -3px 0 rgba(0,0,0,.35)}
button.o{background:linear-gradient(#ff9a2e,#e46e0c)}button.g{background:linear-gradient(#45d364,#22a33b)}
button:disabled{opacity:.45;cursor:default}
button:focus-visible,input:focus-visible{outline:3px solid var(--gold);outline-offset:2px}
input{font:inherit;font-size:16px;background:#0d0e12;color:var(--ink);border:2px solid var(--line);border-radius:12px;padding:10px 12px;width:100%;user-select:text}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<style>
#app{height:100dvh;display:grid;grid-template-rows:auto minmax(0,1fr);}
#top{display:grid;grid-template-columns:44px minmax(0,1fr) minmax(0,1fr) 44px;align-items:center;gap:8px;padding:6px 8px;background:var(--bar);border-bottom:1px solid var(--line)}
#gear{min-height:40px;width:40px;padding:0;background:transparent;box-shadow:none;font-size:24px;color:#cfd3da}
#net{width:10px;height:10px;border-radius:50%;background:var(--grn);justify-self:center}
#net.off{background:#e53935}
.pl{display:grid;grid-template-columns:auto minmax(0,1fr);gap:8px;align-items:center}
.pl.r{grid-template-columns:minmax(0,1fr) auto;text-align:end}
.pl.r .av{order:2}
.av{--p:0;--c:var(--gold);width:50px;height:50px;border-radius:14px;padding:3px;background:#2a2d35}
.pl.on .av{background:conic-gradient(var(--c) calc(var(--p)*1%),#2a2d35 0)}
.av b{display:grid;place-items:center;width:100%;height:100%;border-radius:11px;font-size:24px;font-weight:800;color:#fff}
.pl .nm{font-size:16px;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pl .nm em{font-style:normal;font-size:11px;background:var(--gold);color:#221600;border-radius:6px;padding:0 5px;margin:0 5px;vertical-align:2px}
.pl:not(.on) .nm{color:var(--mute)}
.slots{display:flex;gap:3px;margin-top:2px}
.pl.r .slots{justify-content:flex-end}
.slots i{width:18px;height:18px;border-radius:50%;background:#22252c;box-shadow:inset 0 1px 3px rgba(0,0,0,.6);flex:none;position:relative;overflow:hidden}
.slots i.b{box-shadow:none}
.slots i.st{background:#f4f1e8!important}
.slots i.st::before{content:"";position:absolute;inset:5px 0;background:var(--c)}
.slots i::after{content:attr(data-n);position:absolute;inset:4px;background:#fff;border-radius:50%;font:800 7px/10px Arial;color:#111;text-align:center}
.slots i:not(.b)::after{display:none}
#main{display:grid;grid-template-columns:72px minmax(0,1fr) 40px;gap:10px;padding:10px;min-height:0}
#side{display:flex;flex-direction:column;align-items:center;gap:12px;min-height:0}
#spin{width:60px;height:60px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#fff,#e8e6df 55%,#b9b6ad);position:relative;cursor:crosshair;touch-action:none;flex:none;box-shadow:0 3px 10px rgba(0,0,0,.6)}
#spin::before,#spin::after{content:"";position:absolute;background:rgba(0,0,0,.12)}
#spin::before{left:50%;top:10%;bottom:10%;width:1px}#spin::after{top:50%;left:10%;right:10%;height:1px}
#sd{position:absolute;width:12px;height:12px;border-radius:50%;background:#e3262b;left:50%;top:50%;transform:translate(-50%,-50%);box-shadow:0 0 0 2px rgba(255,255,255,.7)}
#side small{color:var(--mute);font-size:11px;margin-top:-8px}
#pw{position:relative;width:36px;flex:1;max-height:420px;min-height:140px;border-radius:18px;background:#16181d;border:2px solid #2a2d35;touch-action:none;cursor:ns-resize;overflow:hidden}
#pw.lock{opacity:.35;cursor:default}
#pf{position:absolute;left:0;right:0;top:0;height:0;background:linear-gradient(#ffd54a,#ff8a1f 60%,#e5341c)}
#pc{position:absolute;left:50%;top:6px;width:12px;height:calc(100% - 12px);transform:translateX(-50%);border-radius:6px;background:linear-gradient(90deg,rgba(0,0,0,.25),rgba(255,255,255,.25) 40%,rgba(0,0,0,.25)),linear-gradient(#f2f2f2 0 2%,#3b82f6 2% 4%,#e9cf98 4% 60%,#1d120a 60% 63%,#7b4a24 63% 66%,#2a1a0f 66%)}
#area{position:relative;display:grid;place-items:center;min-height:0;min-width:0}
canvas{display:block;touch-action:none;border-radius:18px}
#msg{position:absolute;left:50%;top:6px;transform:translateX(-50%);background:rgba(10,12,16,.88);border:1px solid #2a2d35;padding:4px 14px;border-radius:999px;font-size:14px;white-space:nowrap;max-width:96%;overflow:hidden;text-overflow:ellipsis;pointer-events:none}
#msg:empty{display:none}
#tube{border-radius:20px;border:3px solid var(--org);background:#0f1013;display:flex;flex-direction:column-reverse;align-items:center;gap:2px;padding:4px 0;max-height:440px;align-self:center;height:80%;overflow:hidden}
#tube i{width:24px;height:24px;border-radius:50%;flex:none;position:relative;overflow:hidden}
#tube i.st{background:#f4f1e8!important}#tube i.st::before{content:"";position:absolute;inset:7px 0;background:var(--c)}
#tube i::after{content:attr(data-n);position:absolute;inset:6px;background:#fff;border-radius:50%;font:800 8px/12px Arial;color:#111;text-align:center}
.ov{position:fixed;inset:0;display:none;place-items:center;background:rgba(0,0,0,.72);padding:14px;z-index:5}
.ov.show{display:grid}
.box{background:#1a1c22;border:2px solid #34384a;border-radius:22px;padding:20px 22px;text-align:center;max-width:420px;width:100%;display:grid;gap:10px;box-shadow:0 20px 60px rgba(0,0,0,.6)}
.box h2{font-size:30px;line-height:1.05;margin:0;color:#fff}
.box h2 span{color:var(--org)}
.box p{margin:0;color:var(--mute);font-weight:600}
.ball8{width:70px;height:70px;border-radius:50%;margin:0 auto;background:radial-gradient(circle at 35% 30%,#555,#111 60%);display:grid;place-items:center;box-shadow:0 6px 20px rgba(0,0,0,.6)}
.ball8 b{width:34px;height:34px;border-radius:50%;background:#fff;color:#111;display:grid;place-items:center;font-size:22px;font-weight:800}
#lobby{position:fixed;inset:0;overflow-y:auto;background:radial-gradient(ellipse at 50% 0,#1d2a44,#0b0b0d 70%);z-index:3;display:none;user-select:text}
#lobby.show{display:block}
.lb{max-width:560px;margin:0 auto;padding:28px 16px 40px;display:grid;gap:14px}
.lb h1{margin:0;text-align:center;font-size:40px;line-height:1;font-weight:800}.lb h1 span{color:var(--org)}
.sub{margin:0;text-align:center;color:var(--mute)}
.card{background:#16181e;border:1px solid #2a2d35;border-radius:18px;padding:14px 16px;display:grid;gap:8px}
.card h3{margin:0;font-size:18px}.card h3 span{color:var(--grn);font-size:15px}
.card label{color:var(--mute);font-size:14px}
.row{display:flex;gap:8px}.row input{flex:1}
#je{margin:0;color:#ff6b6b;font-size:14px}#je:empty{display:none}
.card ul{list-style:none;margin:0;padding:0;display:grid;gap:6px}
.card li{display:flex;align-items:center;gap:10px;padding:6px 8px;border-radius:12px;background:#1d2027}
.card li.empty{background:none;color:var(--mute);padding:4px 0}
.card li .ini{width:36px;height:36px;border-radius:10px;display:grid;place-items:center;font-weight:800;flex:none;background:linear-gradient(#5b8def,#3557c4)}
.card li .tx{flex:1;min-width:0}.card li .tx b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card li .tx small{color:var(--mute)}.card li .tx small.ok{color:var(--grn)}
.card li button{min-height:40px;padding:0 14px}
#toast{position:fixed;left:50%;bottom:18px;transform:translate(-50%,30px);opacity:0;background:#1f222a;border:1px solid #3a3f4c;padding:10px 18px;border-radius:14px;z-index:9;transition:.25s;pointer-events:none;max-width:92vw;text-align:center}
#toast.show{opacity:1;transform:translate(-50%,0)}
body.port #main{grid-template-columns:56px minmax(0,1fr);padding:8px;gap:8px}
body.port #tube{display:none}
@media(max-width:700px){#top{grid-template-columns:36px minmax(0,1fr) minmax(0,1fr) 14px;gap:6px}.av{width:40px;height:40px}.av b{font-size:19px}.pl .nm{font-size:14px}.slots{gap:2px;overflow:hidden}.slots i{width:10px;height:10px}.slots i::after{display:none}#main{grid-template-columns:56px minmax(0,1fr) 30px;gap:6px;padding:6px}#spin{width:48px;height:48px}#pw{width:30px}#tube i{width:18px;height:18px}#tube i::after{display:none}#msg{font-size:12px}}
</style>
<div id="app">
<header id="top">
<button id="gear" aria-label="Menu">&#9881;</button>
<div class="pl" id="p0"><div class="av" id="a0"><b style="background:linear-gradient(#ff9a2e,#e46e0c)">?</b></div><div><div class="nm" id="n0">Jogador 1</div><div class="slots" id="s0"></div></div></div>
<div class="pl r" id="p1"><div class="av" id="a1"><b style="background:linear-gradient(#a06cf0,#6a3fc4)">?</b></div><div><div class="nm" id="n1">Jogador 2</div><div class="slots" id="s1"></div></div></div>
<span id="net" title="Conexão"></span>
</header>
<section id="main">
<div id="side">
<div id="spin" aria-label="Efeito na bola branca: toque para escolher, toque duas vezes para zerar"><span id="sd"></span></div>
<small>Efeito</small>
<div id="pw" aria-label="Força: arraste para baixo e solte"><div id="pf"></div><div id="pc"></div></div>
</div>
<div id="area"><canvas id="t" aria-label="Mesa de sinuca"></canvas><div id="msg"></div></div>
<div id="tube" aria-label="Bolas encaçapadas"></div>
</section>
</div>

<div class="ov" id="ov"><div class="box"><div class="ball8"><b>8</b></div><h2 id="ovt"></h2><p id="ovp"></p><button id="again" class="g">Jogar de novo</button></div></div>

<section id="lobby">
<div class="lb">
<div class="ball8"><b>8</b></div>
<h1>SINUCA <span>8 BALL</span></h1>
<p class="sub">Sem propaganda. Só para a turma.</p>
<form class="card" id="nf"><label for="jn">Seu nome</label><div class="row"><input id="jn" maxlength="16" placeholder="Como o pessoal te chama" autocomplete="off"><button class="o" id="jok">Entrar</button></div><p id="je"></p></form>
<div class="card"><h3>Online agora <span id="cnt"></span></h3><ul id="ulist"><li class="empty">Ninguém por aqui ainda.</li></ul></div>
<div class="card"><h3>Mesas rolando</h3><ul id="rlist"><li class="empty">Nenhuma partida agora.</li></ul></div>
<p class="sub">Mande o endereço desta página para a turma e chame alguém para jogar.</p>
</div>
</section>

<div class="ov" id="inv"><div class="box"><div class="ball8"><b>8</b></div><h2 id="invt"></h2><p>Quer jogar uma partida agora?</p><button id="iyes" class="g">Aceitar</button><button id="ino">Recusar</button></div></div>
<div id="toast"></div>

<div class="ov" id="menu"><div class="box">
<h2>Menu</h2>
<button id="mlugar" class="o">Sair da mesa</button>
<button id="mnovo" class="g">Novo jogo</button>
<button id="msom">Som: ligado</button>
<p>PC: mova o mouse para mirar, segure e puxe para trás para dar força. Celular: arraste o dedo na mesa para girar o taco e puxe a barra de força. Setas do teclado fazem ajuste fino.</p>
<button id="mfechar">Fechar</button>
</div></div>

<script>
{
const cv=document.getElementById('t'),cx=cv.getContext('2d');
const R=11,L=1000,W=500,RL=46,CW=L+RL*2,CH=W+RL*2,TURN=40;
const dpr=Math.min(2,window.devicePixelRatio||1);
const COL=['#f4f1e8','#f7c51e','#1f56d6','#e0262d','#6a34b0','#f57a1c','#169447','#8a1f24','#141414'];
const col=n=>n<=8?COL[n]:COL[n-8];
const kind=n=>n===8?8:n<8?'s':'l';
const GN={s:'Lisas',l:'Listradas'};
const PK=[[-5,-5,25],[L/2,-7,19.5],[L+5,-5,25],[-5,W+5,25],[L/2,W+7,19.5],[L+5,W+5,25]];
const $=id=>document.getElementById(id);
const ls={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
let TK=ls.get('sinucaTk');if(!TK){TK=Math.random().toString(36).slice(2)+Date.now().toString(36);ls.set('sinucaTk',TK)}

let myRoom=null,myId=null,myName='',invShown=false,V=0,seats=[null,null],G=null,me=-1,balls=[],aim=0,power=0,spin=[0,0],sim=false,playing=null,pending=null,rec=null,remote=null,waitT=null,acc=0,simT=0,lastAim='',lastAimT=0,off=0,lastTO=0,rot=false,som=ls.get('sinucaSom')!=='0';

const name=i=>seats[i]?seats[i].name:'Jogador '+(i+1);
const cue=()=>balls[0];
const left=g=>balls.filter(b=>b.in&&b.n&&b.n!==8&&kind(b.n)===g).length;
const toB=a=>a.map(([n,x,y,i])=>({n,x,y,vx:0,vy:0,in:!!i}));
const fromB=()=>balls.map(b=>[b.n,b.x,b.y,b.in?1:0]);
const myTurn=()=>!!G&&G.phase==='aim'&&!sim&&me===G.turn;
const say=t=>{$('msg').textContent=t};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

/* som */
let ac=null,lastS=0;
const unlock=()=>{if(!ac){try{ac=new (window.AudioContext||window.webkitAudioContext)()}catch(e){}}if(ac&&ac.state==='suspended')ac.resume().catch(()=>{})};
function snd(v,f,d){if(!ac||!som)return;const t=ac.currentTime;if(t-lastS<.02)return;lastS=t;const o=ac.createOscillator(),g=ac.createGain();o.type='triangle';o.frequency.value=f;g.gain.setValueAtTime(Math.max(.001,Math.min(.3,v)),t);g.gain.exponentialRampToValueAtTime(.001,t+d);o.connect(g).connect(ac.destination);o.start(t);o.stop(t+d+.01)}

/* rede */
function online(ok){$('net').classList.toggle('off',!ok)}
function toast(t){const e=$('toast');e.textContent=t;e.classList.add('show');clearTimeout(toast.t);toast.t=setTimeout(()=>e.classList.remove('show'),3500)}
function ingest(d){
 if(!d)return;
 if(d.now)off=d.now-Date.now()/1000;
 if(d.me){myId=d.me.id;myName=d.me.name;if(d.me.room!==myRoom)switchRoom(d.me.room);me=d.me.room?d.me.seat:-1}
 if(d.room&&d.room.v>V){V=d.room.v;seats=d.room.seats;onGame(d.room.game);hud()}
 if('aim' in d)remote=d.aim;
 if(d.lobby)lobbyUI(d.lobby);
 if(d.invite){if(!invShown){invShown=true;$('invt').textContent=d.invite.name+' te chamou!';show('inv',true);snd(.2,880,.2)}}
 else if(invShown){invShown=false;show('inv',false)}
 if(d.note)toast(d.note);
}
async function post(path,body){
 try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({},body,{token:TK}))});
  const d=await r.json();online(true);if(d.err)return d;ingest(d);return d}
 catch(e){online(false);return{err:'Sem conexão com o servidor'}}
}
async function poll(){
 try{const r=await fetch('/s?v='+V+(myRoom?'':'&l=1'),{cache:'no-store',headers:{'X-T':TK}});ingest(await r.json());online(true)}catch(e){online(false)}
 setTimeout(poll,myRoom?250:800);
}
function switchRoom(rid){
 myRoom=rid;V=0;G=null;balls=[];seats=[null,null];sim=false;pending=null;playing=null;remote=null;clearTimeout(waitT);
 show('ov',false);show('menu',false);$('lobby').classList.toggle('show',!rid);
 if(rid){layout();hud();hint()}
}
function lobbyUI(lb){
 const others=lb.users.filter(u=>u.id!==myId);
 $('cnt').textContent=lb.users.length?'· '+lb.users.length:'';
 $('ulist').innerHTML=lb.users.length?lb.users.map(u=>{
  const mine=u.id===myId,st=u.st==='livre'?'<small class="ok">Disponível</small>':'<small>'+(u.st==='jogando'?'Jogando':'Assistindo')+'</small>';
  const bt=mine?'<small>você</small>':(u.st==='livre'&&myId?`<button class="g" data-inv="${esc(u.id)}">Chamar</button>`:'');
  return`<li><span class="ini">${esc(u.name.charAt(0).toUpperCase())}</span><span class="tx"><b>${esc(u.name)}</b>${st}</span>${bt}</li>`}).join(''):'<li class="empty">Ninguém por aqui ainda.</li>';
 if(myId&&!others.length)$('ulist').insertAdjacentHTML('beforeend','<li class="empty">Esperando mais alguém abrir o link...</li>');
 $('rlist').innerHTML=lb.rooms.length?lb.rooms.map(r=>`<li><span class="tx"><b>${esc(r.names[0])} x ${esc(r.names[1])}</b><small>${r.watch?r.watch+' assistindo':'Partida em andamento'}</small></span>${myId?`<button data-watch="${esc(r.id)}">Assistir</button>`:''}</li>`).join(''):'<li class="empty">Nenhuma partida agora.</li>';
}
$('ulist').addEventListener('click',async e=>{const b=e.target.closest('[data-inv]');if(!b)return;unlock();b.disabled=true;b.textContent='Chamando...';const d=await post('/invite',{to:b.dataset.inv});toast(d.err||'Convite enviado! Esperando resposta...')});
$('rlist').addEventListener('click',async e=>{const b=e.target.closest('[data-watch]');if(!b)return;unlock();const d=await post('/watch',{room:b.dataset.watch});if(d.err)toast(d.err)});
$('iyes').onclick=async()=>{unlock();show('inv',false);const d=await post('/answer',{ok:true});if(d.err)toast(d.err)};
$('ino').onclick=async()=>{show('inv',false);await post('/answer',{ok:false})};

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
 G=g;if(!same||!balls.length){balls=toB(g.balls);power=0;pwr()}
 if(newTurn){spin=[0,0];spinUI()}
 $('ov').classList.toggle('show',g.phase==='over');
 if(g.phase==='over'&&g.over){$('ovt').textContent=name(g.over.w)+' venceu!';$('ovp').textContent=g.over.why;$('again').hidden=me<0}
 hint();hud();
}
function hint(){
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
 sim=true;acc=0;simT=0;say('');hud();snd(Math.min(.3,v/5000),700,.05);
}
function endSim(){
 sim=false;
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
  if(g.isBreak){const b=balls.find(b=>b.n===8);b.in=true;spot(b,L*.73,W/2)}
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
function spot(b,x,y){let k=0;while(balls.some(o=>o.in&&o!==b&&Math.sqrt((o.x-x)**2+(o.y-y)**2)<2*R+.5)&&k<300){x+=2*R+1;if(x>L-R){x=R+1;y=y+2*R>W-R?R+1:y+2*R}k++}b.x=x;b.y=y}

/* física: passo fixo, igual em todos os aparelhos */
function pot(b){b.in=false;b.vx=b.vy=0;rec.pot.push(b.n);snd(.28,120,.18);tube()}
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
   for(const[px,py,pr]of PK){const dx=b.x-px,dy=b.y-py;if(dx*dx+dy*dy<pr*pr){pot(b);break}}
   if(!b.in)continue;
   let hit=0;
   if(b.x<R){b.x=R;b.vx=Math.abs(b.vx)*.8;hit=b.vx;cushion(b,'x')}else if(b.x>L-R){b.x=L-R;b.vx=-Math.abs(b.vx)*.8;hit=-b.vx;cushion(b,'x')}
   if(b.y<R){b.y=R;b.vy=Math.abs(b.vy)*.8;hit=b.vy;cushion(b,'y')}else if(b.y>W-R){b.y=W-R;b.vy=-Math.abs(b.vy)*.8;hit=-b.vy;cushion(b,'y')}
   if(hit>60)snd(hit/6000,230,.07);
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
    snd(vr/3500,1600+Math.random()*600,.05);
   }}
 }
}

/* placar */
function miniBall(n,cls){return`<i class="b ${n>8?'st':''} ${cls||''}" data-n="${n}" style="background:${col(n)};--c:${col(n)}"></i>`}
function hud(){
 for(const i of[0,1]){
  $('p'+i).classList.toggle('on',!!G&&G.turn===i&&G.phase==='aim');
  $('n'+i).innerHTML=esc(seats[i]?seats[i].name+(seats[i].on?'':' (offline)'):'(saiu)')+(me===i?'<em>você</em>':'');
  $('a'+i).firstElementChild.textContent=seats[i]?seats[i].name.trim().charAt(0).toUpperCase():'?';
  const gr=G&&G.groups[i],sb=balls;
  let h='';
  if(gr){const ns=gr==='s'?[1,2,3,4,5,6,7]:[9,10,11,12,13,14,15];h=ns.map(n=>{const b=sb.find(b=>b.n===n);return b&&b.in?miniBall(n):'<i></i>'}).join('')}
  else h='<i></i>'.repeat(7);
  $('s'+i).innerHTML=h;
 }
 $('pw').classList.toggle('lock',!myTurn());
 tube();
}
function tube(){
 const list=((G&&G.potted)||[]).slice();
 if(sim&&rec)for(const n of rec.pot)if(n)list.push(n);
 $('tube').innerHTML=list.map(n=>miniBall(n)).join('');
}
function timer(){
 for(const i of[0,1]){const a=$('a'+i);
  if(G&&G.phase==='aim'&&G.turn===i&&G.deadline&&!sim){const rem=G.deadline-(Date.now()/1000+off),p=Math.max(0,Math.min(100,rem/TURN*100));a.style.setProperty('--p',p.toFixed(1));a.style.setProperty('--c',rem<10?'#ff3b30':'#ffb300')}
  else a.style.setProperty('--p','0');
 }
 if(G&&G.phase==='aim'&&!sim&&G.deadline&&Date.now()/1000+off>G.deadline+.6&&Date.now()-lastTO>2500){lastTO=Date.now();post('/timeout',{})}
}

/* desenho */
function layout(){
 rot=innerHeight>innerWidth*1.15;document.body.classList.toggle('port',rot);
 const lw=rot?CH:CW,lh=rot?CW:CH;
 if(cv.width!==Math.round(lw*dpr)||cv.height!==Math.round(lh*dpr)){cv.width=Math.round(lw*dpr);cv.height=Math.round(lh*dpr)}
 const a=$('area'),s=Math.min(a.clientWidth/lw,a.clientHeight/lh);
 cv.style.width=Math.floor(lw*s)+'px';cv.style.height=Math.floor(lh*s)+'px';
}
addEventListener('resize',layout);
function rr(x,y,w,h,r){cx.beginPath();cx.roundRect?cx.roundRect(x,y,w,h,r):cx.rect(x,y,w,h)}
function dot(x,y,r){cx.beginPath();cx.arc(x,y,r,0,7);cx.fill()}
function table(){
 let g=cx.createLinearGradient(0,0,0,CH);g.addColorStop(0,'#4a4d54');g.addColorStop(.5,'#2e3036');g.addColorStop(1,'#232429');
 cx.fillStyle=g;rr(0,0,CW,CH,30);cx.fill();
 cx.strokeStyle='rgba(255,255,255,.12)';cx.lineWidth=2;rr(3,3,CW-6,CH-6,28);cx.stroke();
 cx.fillStyle='#0d5f99';cx.fillRect(RL-14,RL-14,L+28,W+28);
 g=cx.createRadialGradient(RL+L/2,RL+W/2,30,RL+L/2,RL+W/2,L*.6);g.addColorStop(0,'#25b6f0');g.addColorStop(.6,'#1694d6');g.addColorStop(1,'#0e6fae');
 cx.fillStyle=g;cx.fillRect(RL,RL,L,W);
 cx.fillStyle='rgba(0,0,0,.18)';cx.fillRect(RL,RL,L,5);cx.fillRect(RL,RL,5,W);
 cx.fillStyle='rgba(255,255,255,.9)';
 for(let i=1;i<8;i++){if(i===4)continue;const x=RL+L*i/8;dot(x,RL/2-6,3);dot(x,CH-RL/2+6,3)}
 for(let i=1;i<4;i++){const y=RL+W*i/4;dot(RL/2-6,y,3);dot(CW-RL/2+6,y,3)}
 for(const[px,py,pr]of PK){const x=RL+px,y=RL+py;
  cx.fillStyle='#c9ccd2';cx.beginPath();cx.arc(x,y,pr+9,0,7);cx.fill();
  cx.fillStyle='#7d8188';cx.beginPath();cx.arc(x,y,pr+5,0,7);cx.fill();
  const pg=cx.createRadialGradient(x,y,2,x,y,pr+3);pg.addColorStop(0,'#000');pg.addColorStop(.85,'#050505');pg.addColorStop(1,'#1c1c1c');cx.fillStyle=pg;cx.beginPath();cx.arc(x,y,pr+3,0,7);cx.fill();
 }
 cx.strokeStyle='rgba(255,255,255,.16)';cx.lineWidth=1.5;cx.beginPath();cx.moveTo(RL+L*.25,RL);cx.lineTo(RL+L*.25,RL+W);cx.stroke();
 cx.fillStyle='rgba(255,255,255,.3)';dot(RL+L*.73,RL+W/2,2.5);
}
function ball(b){
 const x=RL+b.x,y=RL+b.y,n=b.n;
 cx.fillStyle='rgba(0,0,0,.33)';cx.beginPath();cx.ellipse(x+(rot?-3:3),y+(rot?3:4),R,R*.9,0,0,7);cx.fill();
 cx.save();cx.beginPath();cx.arc(x,y,R,0,7);cx.clip();
 cx.fillStyle=n>8?'#f4f1e8':col(n);cx.fillRect(x-R,y-R,2*R,2*R);
 if(n>8){cx.fillStyle=col(n);if(rot)cx.fillRect(x-R*.58,y-R,R*1.16,2*R);else cx.fillRect(x-R,y-R*.58,2*R,R*1.16)}
 if(n){cx.fillStyle='#fff';cx.beginPath();cx.arc(x,y,R*.48,0,7);cx.fill();cx.save();cx.translate(x,y);if(rot)cx.rotate(-Math.PI/2);cx.fillStyle='#111';cx.font='800 9px Arial,sans-serif';cx.textAlign='center';cx.textBaseline='middle';cx.fillText(n,0,.5);cx.restore()}
 let g=cx.createRadialGradient(x,y,R*.4,x,y,R);g.addColorStop(0,'rgba(0,0,0,0)');g.addColorStop(1,'rgba(0,0,0,.4)');cx.fillStyle=g;cx.fillRect(x-R,y-R,2*R,2*R);
 const hx=rot?x+R*.4:x-R*.38,hy=y-R*.4;
 g=cx.createRadialGradient(hx,hy,0,hx,hy,R*.65);g.addColorStop(0,'rgba(255,255,255,.9)');g.addColorStop(1,'rgba(255,255,255,0)');cx.fillStyle=g;cx.fillRect(x-R,y-R,2*R,2*R);
 cx.restore();
}
function legal(n){const gr=G.groups[G.turn];if(!gr)return n!==8||G.isBreak;if(left(gr)===0)return n===8;return kind(n)===gr}
function ray(){
 const c=cue(),dx=Math.cos(aim),dy=Math.sin(aim);let best=1e9,hit=null;
 for(const b of balls){if(!b.in||!b.n)continue;const fx=b.x-c.x,fy=b.y-c.y,t=fx*dx+fy*dy;if(t<=0)continue;const d2=fx*fx+fy*fy-t*t;if(d2>4*R*R)continue;const tt=t-Math.sqrt(4*R*R-d2);if(tt<best){best=tt;hit=b}}
 const tx=dx>0?(L-R-c.x)/dx:dx<0?(R-c.x)/dx:1e9,ty=dy>0?(W-R-c.y)/dy:dy<0?(R-c.y)/dy:1e9,tw=Math.min(tx,ty);
 if(tw<best){best=tw;hit=null}
 return{hit,gx:c.x+dx*best,gy:c.y+dy*best,dx,dy};
}
function line(x1,y1,x2,y2){cx.beginPath();cx.moveTo(RL+x1,RL+y1);cx.lineTo(RL+x2,RL+y2);cx.stroke()}
function guide(){
 const c=cue(),r=ray(),ok=!r.hit||legal(r.hit.n);
 cx.lineWidth=2;cx.strokeStyle='rgba(255,255,255,.95)';line(c.x,c.y,r.gx,r.gy);
 cx.strokeStyle=ok?'#fff':'#ff3b30';cx.lineWidth=2;cx.beginPath();cx.arc(RL+r.gx,RL+r.gy,R,0,7);cx.stroke();
 if(!r.hit)return;
 if(!ok){line(r.gx-6,r.gy-6,r.gx+6,r.gy+6);line(r.gx+6,r.gy-6,r.gx-6,r.gy+6);return}
 const nx=(r.hit.x-r.gx)/(2*R),ny=(r.hit.y-r.gy)/(2*R),d=r.dx*nx+r.dy*ny;
 cx.strokeStyle='rgba(255,255,255,.9)';cx.lineWidth=2.5;line(r.hit.x,r.hit.y,r.hit.x+nx*(40+90*d),r.hit.y+ny*(40+90*d));
 let tx=r.dx-d*nx,ty=r.dy-d*ny;const f=-spin[1]*d*.85;tx+=r.dx*f;ty+=r.dy*f;
 cx.strokeStyle='rgba(255,255,255,.5)';cx.lineWidth=2;line(r.gx,r.gy,r.gx+tx*70,r.gy+ty*70);
}
function stick(){
 const c=cue(),back=R+8+power*130;
 cx.save();cx.translate(RL+c.x,RL+c.y);cx.rotate(aim+Math.PI);
 cx.fillStyle='rgba(0,0,0,.28)';cx.fillRect(back+6,3,470,8);
 const g=cx.createLinearGradient(back,0,back+470,0);
 [[0,'#f0f0f0'],[.012,'#f0f0f0'],[.013,'#3b82f6'],[.03,'#3b82f6'],[.031,'#f3dca8'],[.6,'#d9b26f'],[.61,'#1d120a'],[.63,'#1d120a'],[.64,'#8a5428'],[.7,'#6b3d1c'],[.71,'#2a1a0f'],[1,'#120b06']].forEach(([o,c])=>g.addColorStop(o,c));
 cx.fillStyle=g;cx.beginPath();cx.moveTo(back,-2.6);cx.lineTo(back+470,-6);cx.lineTo(back+470,6);cx.lineTo(back,2.6);cx.closePath();cx.fill();
 cx.fillStyle='rgba(255,255,255,.18)';cx.fillRect(back+10,-2,460,1.2);
 cx.restore();
}
function draw(){
 cx.setTransform(dpr,0,0,dpr,0,0);cx.clearRect(0,0,CW,CW);
 if(rot){cx.translate(CH,0);cx.rotate(Math.PI/2)}
 table();
 if(!balls.length)return;
 const aiming=G&&G.phase==='aim'&&!sim;
 if(aiming)guide();
 for(const b of balls)if(b.in)ball(b);
 if(aiming){
  if(G.hand){const c=cue();cx.strokeStyle='rgba(255,255,255,.95)';cx.lineWidth=2;cx.setLineDash([4,4]);cx.beginPath();cx.arc(RL+c.x,RL+c.y,R+8,0,7);cx.stroke();cx.setLineDash([]);
   if(G.kitchen){cx.fillStyle='rgba(255,255,255,.06)';cx.fillRect(RL,RL,L*.25,W)}}
  stick();
 }
}

let last=performance.now(),lastTimer=0;
function loop(t){
 const dt=Math.min(.1,(t-last)/1000);last=t;
 if(sim){
  acc+=dt;simT+=dt;let k=0;
  while(acc>=1/60&&k<6){tick();acc-=1/60;k++}
  if(balls.every(b=>!b.in||(!b.vx&&!b.vy)))endSim();
  else if(pending&&simT>12){sim=false;const p=pending;pending=null;apply(p)}
 }else if(G&&G.phase==='aim'){
  if(myTurn()){
   const c=cue(),s=[aim.toFixed(4),power.toFixed(3),c.x.toFixed(1),c.y.toFixed(1),spin[0].toFixed(2),spin[1].toFixed(2)].join();
   if(s!==lastAim&&t-lastAimT>110){lastAim=s;lastAimT=t;post('/aim',{aim:{a:aim,p:power,x:c.x,y:c.y,s:spin}})}
  }else if(remote&&balls.length){aim=remote.a;power=remote.p;if(G.hand){balls[0].x=remote.x;balls[0].y=remote.y}if(remote.s&&(remote.s[0]!==spin[0]||remote.s[1]!==spin[1])){spin=remote.s.slice();spinUI()}pwr()}
 }
 if(t-lastTimer>100){lastTimer=t;timer()}
 draw();requestAnimationFrame(loop);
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
 if(!balls.some(b=>b!==c&&b.in&&Math.sqrt((b.x-x)**2+(b.y-y)**2)<2*R+.5)){c.x=x;c.y=y}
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
const up=e=>{
 if(mode==='power'){mode=null;shoot();return}
 if(mode==='rot'&&!moved&&downP)setAim(downP);
 mode=null;
};
cv.addEventListener('pointerup',up);cv.addEventListener('pointercancel',()=>{mode=null;power=0;pwr()});

const pw=$('pw');let py=null;
function pwr(){$('pf').style.height=(power*100)+'%';$('pc').style.transform='translate(-50%,'+(power*45)+'px)'}
pw.addEventListener('pointerdown',e=>{unlock();if(!myTurn())return;pw.setPointerCapture(e.pointerId);py=e.clientY;power=0;pwr()});
pw.addEventListener('pointermove',e=>{if(py===null)return;power=Math.max(0,Math.min(1,(e.clientY-py)/(pw.clientHeight*.8)));pwr()});
pw.addEventListener('pointerup',()=>{if(py===null)return;py=null;shoot()});
pw.addEventListener('pointercancel',()=>{py=null;power=0;pwr()});
async function shoot(){
 if(!myTurn()||power<.03){power=0;pwr();return}
 const shot={id:Math.random().toString(36).slice(2)+Date.now().toString(36),start:fromB(),aim,power,spin:spin.slice(),by:me};
 power=0;pwr();const d=await post('/shot',{shot});if(d.err)say(d.err);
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
const show=(id,on)=>$(id).classList.toggle('show',on);
$('gear').onclick=()=>show('menu',true);$('mfechar').onclick=()=>show('menu',false);
$('msom').textContent='Som: '+(som?'ligado':'desligado');
$('msom').onclick=()=>{som=!som;ls.set('sinucaSom',som?'1':'0');$('msom').textContent='Som: '+(som?'ligado':'desligado')};
$('mlugar').onclick=async()=>{show('menu',false);await post('/leave',{});};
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
 $('lobby').classList.add('show');layout();spinUI();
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
    print("  Todos precisam estar no mesmo Wi-Fi/rede.")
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
