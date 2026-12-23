# -*- coding: utf-8 -*-
# ERP 搜尋 網頁版（v1.4 起）。與視窗版共用 erp_live.py／erp_client.py（即時、唯讀 SELECT）。
#
# 兩種模式：
#   本機模式  ERP搜尋.exe --web           只聽 127.0.0.1:8765，只有自己電腦開得到；帳密與視窗版共用
#                                          （%APPDATA%\ERP搜尋\cred.dat）。關掉分頁約 90 秒自動結束。
#   共用模式  ERP搜尋.exe --web --server  聽全部網卡 :8765，公司內網任何電腦輸入 http://<主機>:8765 即可用。
#                                          每個人用「自己的 ERP 帳密」登入，各自一組 ERP 連線，看得到的資料
#                                          = 自己帳號的權限。密碼只放記憶體、不存檔；關掉網頁 30 分鐘後自動登出。
#                                          同一帳號 15 分鐘內登入失敗 2 次就暫停 15 分鐘（避免 ERP 帳號被鎖）。
import os, sys, json, re, time, threading, tempfile, webbrowser, secrets
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs, quote
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from erp_live import Live, ALL_TYPES, export_xlsx
from erp_client import NeedCred, LoginFailed, save_cred, load_cred
import updater

SERVER = '--server' in sys.argv
PORT = int(os.environ.get('ERP_WEB_PORT', '8765'))
LOCAL_IDLE = 90            # 本機模式：分頁關掉多久後結束程式
SESSION_IDLE = 30 * 60     # 共用模式：閒置多久自動登出
MAX_SESSIONS = int(os.environ.get('ERP_WEB_MAX', '10'))   # 共用模式同時登入上限（每人約 2 條 ERP 連線）
FAIL_MAX, FAIL_WINDOW = 2, 15 * 60
TYPES = ['全部'] + ALL_TYPES
LOG = os.path.join(os.environ.get('APPDATA', '.'), 'ERP搜尋', 'web_server.log')

def norm_date(s):
    s = (s or '').strip()
    m = re.fullmatch(r'(\d{4})[/\-.]?(\d{1,2})[/\-.]?(\d{1,2})', s)
    return f"{m.group(1)}{int(m.group(2)):02d}{int(m.group(3)):02d}" if m else ''

EVENTS = deque(maxlen=300)   # 共用模式：監看視窗「最近活動」（只放記憶體）

def event(msg):
    if SERVER: EVENTS.append((time.time(), msg))

def log(msg):
    if not SERVER: return
    event(msg)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, 'a', encoding='utf-8') as f: f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + msg + '\n')
    except Exception: pass

class Session:
    def __init__(self, user=''):
        self.user, self.live, self.error, self.needcred, self.connecting = user, None, '', False, False
        self.status, self.last = '連線 ERP 中…（只讀，不會修改資料）', time.time()
        self.ip, self.since, self.nsearch = '', time.time(), 0

    def connect(self, cred=None):
        self.connecting, self.error, self.needcred = True, '', False
        try:
            self.live = Live(workers=2 if SERVER else 4, on_status=lambda s: setattr(self, 'status', s), cred=cred, cache=not SERVER)   # 共用主機每人一份快取太吃記憶體，只在單機模式用快取
            self.status = '已連線 ERP（即時資料）'
            return True
        except NeedCred:
            self.needcred, self.error = True, '請先輸入自己的 ERP 帳號密碼'
        except LoginFailed as e:
            self.needcred, self.error = True, f'ERP 登入失敗：{e}（連續輸錯可能讓帳號被鎖，請小心輸入）'
        except Exception as e:
            self.error = f'連不上 ERP：{e}（請確認在公司內網或已連 VPN）'
        finally:
            self.connecting = False
        return False

    def close(self):
        L, self.live = self.live, None
        if L:
            try: L.close()
            except Exception: pass

LOCAL = Session()                 # 本機模式唯一的 session
SESSIONS = {}                     # 共用模式：cookie → Session
FAILS = {}                        # 共用模式：帳號 → [失敗時間]
BLOCK = {}                        # 共用模式：管理者踢出並暫停的帳號 → 解除時間
glock = threading.Lock()
UPDATE = {'v': ''}

def check_update():
    try:
        newer, v = updater.has_update()
        if newer: UPDATE['v'] = v
    except Exception: pass

def slim(r):
    return {'id': r['id'], 'ntype': r['ntype'], 'dt': r['dt'] or '', 'title': r['title']}

def args_of(qs):
    g = lambda k: (qs.get(k) or [''])[0].strip()
    lim = g('limit') or '300'
    return g('q'), (g('type') or '全部'), g('ex'), norm_date(g('d1')), norm_date(g('d2')), (0 if lim == '不限' else int(lim))

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _host(self): return (self.headers.get('Host') or '').strip()

    def _ok_host(self):
        if SERVER: return bool(self._host())
        return self._host().split(':')[0] in ('127.0.0.1', 'localhost')   # 擋 DNS rebinding

    def _ok_origin(self):   # 擋其他網站偷送 POST（CSRF）：Origin 必須是本服務自己
        o = self.headers.get('Origin')
        return o is None or o == f'http://{self._host()}'

    def _sid(self):
        c = SimpleCookie(self.headers.get('Cookie') or '')
        return c['erpsid'].value if 'erpsid' in c else ''

    def _session(self):
        if not SERVER: return LOCAL
        s = SESSIONS.get(self._sid())
        if s: s.last = time.time()
        return s

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra=()):
        if isinstance(body, (dict, list)): body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str): body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype); self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store'); self.send_header('X-Frame-Options', 'DENY')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for k, v in extra: self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get('Content-Length') or 0)
        return json.loads(self.rfile.read(min(n, 4096)).decode('utf-8') or '{}')

    def do_GET(self):
        if not self._ok_host(): return self._send(403, {'error': 'forbidden'})
        u = urlparse(self.path); qs = parse_qs(u.query); S = self._session()
        try:
            if u.path == '/':
                page = (PAGE.replace('__TYPES__', json.dumps(TYPES, ensure_ascii=False))
                            .replace('__VER__', updater.APP_VERSION).replace('__SERVER__', 'true' if SERVER else 'false'))
                return self._send(200, page, 'text/html; charset=utf-8')
            if u.path == '/api/status':
                if not S: return self._send(200, {'ready': False, 'needcred': True, 'error': '', 'status': '請登入', 'user': '', 'update': UPDATE['v'], 'zip': updater.ZIP_URL})
                user = S.user
                if not SERVER and S.needcred:
                    try: user = load_cred()[0]
                    except Exception: pass
                return self._send(200, {'ready': S.live is not None, 'status': S.status, 'error': S.error, 'needcred': S.needcred,
                                        'connecting': S.connecting, 'user': user, 'update': UPDATE['v'], 'zip': updater.ZIP_URL})
            L = S.live if S else None
            if not L: return self._send(401 if SERVER and not S else 503, {'error': (S and S.error) or '尚未登入 ERP'})
            if u.path == '/api/search':
                q, ty, ex, d1, d2, lim = args_of(qs)
                if not q and not (d1 or d2): return self._send(400, {'error': '請輸入關鍵字或日期區間'})
                t0 = time.time(); rows, more = L.search(q, ty, ex, d1, d2, lim)
                if SERVER: S.nsearch += 1; event(f'搜尋 {S.user}：{len(rows)} 筆，{time.time() - t0:.1f} 秒')
                return self._send(200, {'rows': [slim(r) for r in rows], 'more': list(more), 'errors': list(getattr(L, 'last_errors', {}) or {}), 'secs': round(time.time() - t0, 1)})
            if u.path == '/api/detail':
                t0 = time.time(); me, rels = L.detail((qs.get('id') or [''])[0])
                if not me: return self._send(200, {'me': None, 'rels': []})
                return self._send(200, {'me': {**slim(me), 'meta': {k: v for k, v in me['meta'].items() if v}},
                                        'rels': [{'arrow': a, 'rel': rel, **slim(x)} for a, rel, x in rels],
                                        'secs': round(time.time() - t0, 1)})
            if u.path == '/api/export':
                q, ty, ex, d1, d2, _ = args_of(qs)
                if not q and not (d1 or d2): return self._send(400, {'error': '請先輸入搜尋條件'})
                rows, _ = L.search(q, ty, ex, d1, d2, 0)
                fd, path = tempfile.mkstemp(suffix='.xlsx'); os.close(fd)
                try:
                    export_xlsx(path, L, rows)
                    with open(path, 'rb') as f: data = f.read()
                finally:
                    try: os.remove(path)
                    except OSError: pass
                name = f"ERP搜尋_{'_'.join(q.split()) or '日期'}.xlsx"
                return self._send(200, data, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                  [('Content-Disposition', f"attachment; filename*=UTF-8''{quote(name)}")])
            return self._send(404, {'error': 'not found'})
        except Exception as e:
            return self._send(500, {'error': f'查詢失敗：{e}'})

    def do_POST(self):
        if not self._ok_host() or not self._ok_origin(): return self._send(403, {'error': 'forbidden'})
        p = urlparse(self.path).path
        if p == '/api/quit' and not SERVER:
            self._send(200, {'ok': True}); threading.Thread(target=shutdown, daemon=True).start(); return
        if p == '/api/logout' and SERVER:
            s = SESSIONS.pop(self._sid(), None)
            if s: log(f'登出 {s.user} {self.client_address[0]}'); s.close()
            return self._send(200, {'ok': True}, extra=[('Set-Cookie', 'erpsid=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict')])
        if p == '/api/login':
            try:
                j = self._body(); user, pw = str(j.get('user', '')).strip().upper(), str(j.get('pw', ''))
            except Exception:
                return self._send(400, {'error': '帳密格式錯誤'})
            if not user or not pw: return self._send(400, {'error': '請輸入帳號和密碼'})
            if not SERVER:
                save_cred(user, pw); pw = None
                LOCAL.close(); threading.Thread(target=LOCAL.connect, daemon=True).start()
                return self._send(200, {'ok': True})
            return self._login(user, pw)
        self._send(404, {'error': 'not found'})

    def _login(self, user, pw):
        ip = self.client_address[0]; now = time.time()
        with glock:
            if BLOCK.get(user, 0) > now:
                return self._send(403, {'error': f'主機管理者已暫停這個帳號使用共用網址，請 {int((BLOCK[user] - now) / 60) + 1} 分鐘後再試。'})
            f = [t for t in FAILS.get(user, []) if now - t < FAIL_WINDOW]; FAILS[user] = f
            if len(f) >= FAIL_MAX:
                return self._send(429, {'error': f'這個帳號剛剛登入失敗 {len(f)} 次，為了避免 ERP 帳號被鎖，請 {int((FAIL_WINDOW - (now - f[0])) / 60) + 1} 分鐘後再試，或先確認密碼。'})
            old = SESSIONS.pop(self._sid(), None)
            if sum(1 for x in SESSIONS.values() if x.live or x.connecting) >= MAX_SESSIONS:
                if old: SESSIONS[self._sid()] = old
                return self._send(503, {'error': f'目前同時使用人數已滿（{MAX_SESSIONS} 人），請稍後再試。'})
            sid = secrets.token_urlsafe(32); s = Session(user); s.ip = ip; SESSIONS[sid] = s
        if old: old.close()
        def run(cred):
            if s.connect(cred): log(f'登入 {user} {ip}')
            elif s.needcred:
                with glock: FAILS.setdefault(user, []).append(time.time())
                log(f'登入失敗 {user} {ip}')
        threading.Thread(target=run, args=((user, pw),), daemon=True).start(); pw = None
        return self._send(200, {'ok': True}, extra=[('Set-Cookie', f'erpsid={sid}; Path=/; HttpOnly; SameSite=Strict')])

def shutdown():
    try:
        LOCAL.close()
        for s in list(SESSIONS.values()): s.close()
    finally:
        os._exit(0)

def watchdog():
    while True:
        time.sleep(10); now = time.time()
        if not SERVER:
            if now - LOCAL.last > LOCAL_IDLE: shutdown()
            continue
        with glock:
            idle = [k for k, s in SESSIONS.items() if not s.connecting and now - s.last > SESSION_IDLE]
            gone = [SESSIONS.pop(k) for k in idle]
        for s in gone: log(f'閒置登出 {s.user}'); s.close()

def kick(sid, block_min=0):
    """監看視窗「踢出」：立刻登出這個人（關掉他的 ERP 連線）；block_min>0 時這個帳號暫停登入幾分鐘。"""
    with glock:
        s = SESSIONS.pop(sid, None)
        if s and block_min: BLOCK[s.user] = time.time() + block_min * 60
    if s:
        log(f'管理者踢出 {s.user} {s.ip}' + (f'，暫停 {block_min} 分鐘' if block_min else '')); s.close()
    return s is not None

def unblock_all():
    with glock: n = len(BLOCK); BLOCK.clear()
    if n: log(f'管理者解除暫停 {n} 個帳號')

def snapshot():
    with glock: ss = list(SESSIONS.items())
    return [{'sid': k, 'blocked': BLOCK.get(s.user, 0) > time.time(), 'user': s.user, 'ip': s.ip, 'since': s.since, 'last': s.last, 'n': s.nsearch,
             'state': '已連線' if s.live else ('連線中…' if s.connecting else (s.error[:30] or '未連線'))} for k, s in ss]

class LocalTouch(H):   # 本機模式：任何請求都算「分頁還開著」
    def do_GET(self):
        LOCAL.last = time.time(); super().do_GET()
    def do_POST(self):
        LOCAL.last = time.time(); super().do_POST()

PAGE = r'''<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8"><title>ERP 搜尋（網頁版） v__VER__</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}body{margin:0;font:15px "Microsoft JhengHei UI","Microsoft JhengHei",sans-serif;color:#222;background:#f4f3ef;height:100vh;display:flex;flex-direction:column}
header{background:#fff;border-bottom:1px solid #ddd;padding:10px 14px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
header h1{font-size:16px;margin:0 10px 0 0}header h1 small{color:#888;font-weight:normal}
input,select,button{font:inherit;padding:5px 8px;border:1px solid #bbb;border-radius:4px;background:#fff}
#q{width:320px}.d{width:110px}#ex{width:140px}
button{cursor:pointer}button.pri{background:#2f6fd6;color:#fff;border-color:#2f6fd6}button:disabled{opacity:.5;cursor:default}
#who{color:#555;font-size:13px}
#status{color:#666;font-size:13px;padding:4px 14px;background:#fafaf8;border-bottom:1px solid #e5e5e5;min-height:24px}
#upd{display:none;background:#fff3c4;padding:6px 14px;border-bottom:1px solid #e8d27a;font-size:14px}
main{flex:1;display:flex;min-height:0}
#left{flex:3;overflow:auto;border-right:1px solid #ddd;background:#fff}
#right{flex:2;overflow:auto;padding:12px 14px}
table{border-collapse:collapse;width:100%}th,td{padding:5px 8px;border-bottom:1px solid #eee;text-align:left;vertical-align:top}
th{position:sticky;top:0;background:#f0efe9;font-weight:600}tr.r{cursor:pointer}tr.r:hover{background:#eef4ff}tr.sel{background:#dbe7ff}
td.t{white-space:nowrap;text-align:center;color:#555}td.dt{white-space:nowrap;color:#555}
.tag{display:inline-block;font-size:12px;padding:1px 6px;border-radius:10px;background:#e8e6df}
#me h2{font-size:16px;margin:0 0 8px}dl{display:grid;grid-template-columns:max-content 1fr;gap:3px 10px;margin:0 0 14px;background:#faf9f6;padding:10px;border:1px solid #e5e2d8;border-radius:6px}
dt{color:#666}dd{margin:0;word-break:break-all}
#rels a{display:block;padding:5px 8px;border-bottom:1px solid #e8e8e8;color:#1a4fa8;text-decoration:none}#rels a:hover{background:#eef4ff}
.muted{color:#888}#back{margin-bottom:8px}
#login{display:none;position:fixed;inset:0;background:rgba(0,0,0,.35);align-items:center;justify-content:center}
#login form{background:#fff;padding:20px 24px;border-radius:8px;width:360px;display:flex;flex-direction:column;gap:10px}
#login h3{margin:0}#lerr{color:#c0392b;font-size:13px}
@media (max-width:800px){main{flex-direction:column}#left{flex:none;max-height:45vh;border-right:0;border-bottom:1px solid #ddd}#q{width:100%}}
</style></head><body>
<header>
 <h1>ERP 搜尋 <small>網頁版 v__VER__</small></h1>
 <input id="q" placeholder="關鍵字（中文名／單號／代號，空白分隔＝同時符合）" autofocus>
 <select id="type"></select>
 <button id="go" class="pri" disabled>搜尋</button>
 <button id="clr">清除</button>
 <span>日期 <input id="d1" class="d" placeholder="20260101"> ～ <input id="d2" class="d"></span>
 <span>排除 <input id="ex"></span>
 <span>每類最多 <select id="lim"><option>100</option><option selected>300</option><option>1000</option><option>不限</option></select></span>
 <button id="xls" disabled>匯出 Excel</button>
 <span id="who"></span>
 <button id="cred">ERP 帳密</button>
 <button id="out" hidden>登出</button>
 <button id="quit" title="關閉查詢服務">結束</button>
</header>
<div id="upd"></div>
<div id="status">連線 ERP 中…</div>
<main>
 <div id="left"><table><thead><tr><th style="width:80px">類別</th><th style="width:100px">日期</th><th>標題</th></tr></thead><tbody id="rows"></tbody></table></div>
 <div id="right"><button id="back" hidden>← 上一筆</button><div id="me" class="muted">點左邊一筆看單據內容與關聯</div><div id="rels"></div></div>
</main>
<div id="login"><form>
 <h3>登入 ERP 搜尋</h3>
 <div id="lhint" class="muted" style="font-size:13px"></div>
 <input id="lu" placeholder="ERP 帳號" autocomplete="username">
 <input id="lp" type="password" placeholder="ERP 密碼" autocomplete="current-password">
 <div id="lerr"></div>
 <div style="display:flex;gap:8px;justify-content:flex-end"><button type="button" id="lcancel">取消</button><button class="pri">登入</button></div>
</form></div>
<script>
const $=s=>document.querySelector(s), TYPES=__TYPES__, SERVER=__SERVER__;
TYPES.forEach(t=>$('#type').add(new Option(t,t)));
const say=s=>$('#status').textContent=s, esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let seq=0, hist=[], ready=false;
if(SERVER){$('#quit').hidden=true;$('#cred').hidden=true;$('#lcancel').hidden=true;
 $('#lhint').textContent='請用自己登入 ERP 的帳號密碼。只能查你 ERP 帳號權限內的資料；密碼不會存檔；關掉網頁 30 分鐘後自動登出。連續輸錯可能讓 ERP 帳號被鎖，請小心輸入。'}
else $('#lhint').textContent='輸入自己登入 ERP 的帳密。會用 Windows 加密只存在這台電腦的你的帳號下。';
function params(){return new URLSearchParams({q:$('#q').value,type:$('#type').value,ex:$('#ex').value,d1:$('#d1').value,d2:$('#d2').value,limit:$('#lim').value})}
async function api(u){const r=await fetch(u);const j=await r.json();if(r.status===401){ready=false;setReady(false);poll();throw new Error('請重新登入（可能閒置太久自動登出，或被主機管理者登出）')}if(!r.ok)throw new Error(j.error||r.status);return j}
function setReady(v){ready=v;$('#go').disabled=$('#xls').disabled=!v;$('#out').hidden=!(SERVER&&v)}
function showLogin(err,user){$('#lerr').textContent=err||'';if(user&&!$('#lu').value)$('#lu').value=user;$('#login').style.display='flex';($('#lu').value?$('#lp'):$('#lu')).focus()}
async function poll(){let j;try{const r=await fetch('/api/status');j=await r.json()}catch(e){say(SERVER?'連不到查詢主機，請稍後再試或通知管理人':'查詢服務沒有回應（可能已結束，請重新開啟「ERP搜尋網頁版」）');return}
 if(j.update&&!SERVER){$('#upd').style.display='block';$('#upd').innerHTML=`有新版 v${esc(j.update)}：請開「ERP搜尋.exe」（視窗版）按上方「更新到 v${esc(j.update)}」自動更新，或<a href="${esc(j.zip)}">手動下載</a>。`}
 $('#who').textContent=SERVER&&j.user?`使用者：${j.user}`:'';
 if(j.ready){setReady(true);say('已連線 ERP（即時資料）。關鍵字可空白分隔多個（同時符合）；日期 20260101 或 2026/01/01');return}
 setReady(false);
 if((j.needcred||SERVER)&&!j.connecting){say(j.error||'請先登入');showLogin(j.error,j.user);return}
 if(j.error&&!j.connecting){say(j.error);return}
 say(j.status);setTimeout(poll,700)}
$('#login form').onsubmit=async e=>{e.preventDefault();const u=$('#lu').value.trim(),p=$('#lp').value;if(!u||!p){$('#lerr').textContent='請輸入帳號和密碼';return}
 try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user:u,pw:p})});const j=await r.json();if(!r.ok)throw new Error(j.error)}
 catch(err){$('#lerr').textContent=err.message;return}
 $('#lp').value='';$('#login').style.display='none';say('登入 ERP 中…（約需 5～10 秒）');setTimeout(poll,800)};
$('#lcancel').onclick=()=>$('#login').style.display='none';
$('#cred').onclick=()=>showLogin('');
$('#out').onclick=async()=>{await fetch('/api/logout',{method:'POST'}).catch(()=>{});setReady(false);$('#rows').innerHTML='';$('#me').className='muted';$('#me').textContent='點左邊一筆看單據內容與關聯';$('#rels').innerHTML='';$('#who').textContent='';say('已登出');showLogin('')};
async function search(){if(!ready)return;const my=++seq;say('查詢 ERP 中…');
 try{const j=await api('/api/search?'+params());if(my!==seq)return;
  $('#rows').innerHTML=j.rows.map(r=>`<tr class="r" data-id="${esc(r.id)}"><td class="t"><span class="tag">${esc(r.ntype)}</span></td><td class="dt">${esc(r.dt)}</td><td>${esc(r.title)}</td></tr>`).join('');
  let m=`找到 ${j.rows.length} 筆（${j.secs} 秒，即時 ERP）`;if(j.more.length)m+=`；${j.more.join('、')} 超過上限，只列最新（可加條件或調高上限／匯出）`;if(j.errors&&j.errors.length)m+=`；${j.errors.join('、')} 這次查詢失敗已略過，其他類別結果正常（可再搜尋一次）`;say(m)}
 catch(e){if(my===seq)say(e.message)}}
async function show(id,push=true){if(!id)return;const my=++seq;
 if(push&&$('#me').dataset.id)hist.push($('#me').dataset.id);$('#back').hidden=!hist.length;
 $('#me').innerHTML='查詢 ERP 中…';$('#rels').innerHTML='';
 try{const j=await api('/api/detail?id='+encodeURIComponent(id));if(my!==seq)return;
  if(!j.me){$('#me').textContent='查無此單據（可能已作廢）';return}
  $('#me').dataset.id=id;$('#me').classList.remove('muted');
  $('#me').innerHTML=`<h2>${esc(j.me.title)} <span class="muted">[${esc(j.me.dt)}]</span></h2><dl>`+Object.entries(j.me.meta).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')+'</dl><b>關聯（點一下可跳）</b>';
  $('#rels').innerHTML=j.rels.map(x=>`<a href="#" data-id="${esc(x.id)}">${esc(x.arrow)} ${esc(x.rel)}：${esc(x.title)}${x.dt?` <span class="muted">[${esc(x.dt)}]</span>`:''}</a>`).join('');
  say(`單據內容與關聯 ${j.rels.length} 筆（${j.secs} 秒，即時 ERP）`)}catch(e){$('#me').textContent=e.message}}
$('#rows').onclick=e=>{const tr=e.target.closest('tr.r');if(!tr)return;document.querySelectorAll('tr.sel').forEach(x=>x.classList.remove('sel'));tr.classList.add('sel');hist=[];show(tr.dataset.id,false)};
$('#rels').onclick=e=>{const a=e.target.closest('a');if(a){e.preventDefault();if(a.dataset.id)show(a.dataset.id)}};
$('#back').onclick=()=>{const id=hist.pop();$('#back').hidden=!hist.length;show(id,false)};
$('#go').onclick=search;
['#q','#d1','#d2','#ex'].forEach(s=>$(s).addEventListener('keydown',e=>{if(e.key==='Enter')search()}));
$('#clr').onclick=()=>{['#q','#d1','#d2','#ex'].forEach(s=>$(s).value='');$('#type').value='全部';$('#rows').innerHTML='';$('#me').className='muted';$('#me').textContent='點左邊一筆看單據內容與關聯';delete $('#me').dataset.id;$('#rels').innerHTML='';hist=[];$('#back').hidden=true;say('已清除');$('#q').focus()};
$('#xls').onclick=()=>{const p=params();if(!p.get('q').trim()&&!p.get('d1')&&!p.get('d2')){say('請先輸入搜尋條件');return}
 say('匯出中（查 ERP 全部符合資料，並展開 請購→採購→進貨→請款→付款）…完成後會出現在瀏覽器的下載');location.href='/api/export?'+p};
$('#quit').onclick=async()=>{try{await fetch('/api/quit',{method:'POST'})}catch(e){}say('查詢服務已結束，可以關閉這個分頁');setReady(false)};
setInterval(()=>fetch('/api/status').catch(()=>{}),30000);  // 心跳：分頁開著就不會自動結束／登出
poll();
</script></body></html>'''

class Server(ThreadingHTTPServer):
    """獨占埠號：Windows 上預設的 SO_REUSEADDR 會讓第二份程式綁到同一個埠、把連線搶走，
    導致「已經開著」偵測不到、兩份主機同時跑（v1.6 修正）。"""
    allow_reuse_address = False
    def server_bind(self):
        import socket
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

def main():
    host = '0.0.0.0' if SERVER else '127.0.0.1'
    url = f'http://127.0.0.1:{PORT}/'
    try:
        srv = Server((host, PORT), H if SERVER else LocalTouch)
    except OSError:   # 已經開著：本機模式開瀏覽器到那個分頁；共用主機叫出已在執行那份的監看視窗
        if not SERVER: webbrowser.open(url)
        elif os.name == 'nt':
            try:
                import host_monitor; host_monitor.show_running()
            except Exception: pass
        return
    srv.daemon_threads = True
    if not SERVER:
        threading.Thread(target=LOCAL.connect, daemon=True).start()
        threading.Thread(target=check_update, daemon=True).start()
    else:
        log(f'共用模式啟動（v{updater.APP_VERSION}），埠 {PORT}，同時上限 {MAX_SESSIONS} 人')
    threading.Thread(target=watchdog, daemon=True).start()
    if not SERVER and '--no-browser' not in sys.argv: webbrowser.open(url)
    if SERVER and '--no-tray' not in sys.argv and os.name == 'nt':
        # 共用主機：右下角圖示＋監看視窗（v1.6）。網頁服務在背景執行緒，視窗關掉（縮回右下角）也照常服務。
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            import host_monitor
            host_monitor.run(PORT, MAX_SESSIONS, snapshot, EVENTS, LOG, shutdown, show='--show' in sys.argv, on_kick=kick, on_unblock=unblock_all)
        except Exception as e:      # 圖示／視窗出問題也不影響服務
            log(f'監看視窗無法開啟：{e}')
            threading.Event().wait()
        shutdown(); return
    srv.serve_forever()

if __name__ == '__main__':
    main()
