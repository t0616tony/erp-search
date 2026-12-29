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
import os, sys, json, re, time, threading, tempfile, webbrowser, secrets, base64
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
FAIL_MAX, FAIL_WINDOW = 2, 15 * 60      # 同一帳號＋同一來源 IP：2 次
FAIL_MAX_USER = 5                         # 同一帳號不分來源的備援上限（保護 ERP 帳號不被猜到鎖住）；一般人不會被別人的輸錯影響
EXPORT_MAX = 20000                        # 匯出最多筆數，避免一個人拖垮共用主機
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
        self.lastsearch = None   # (條件 key, 結果, 時間)：未結清單重用，不重查
        self.job = None          # 目前的分段搜尋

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
FAILS = {}                        # 共用模式：(帳號, 來源IP) → [失敗時間]
FAILS_USER = {}                   # 共用模式：帳號 → [失敗時間]（不分來源）
BLOCK = {}                        # 共用模式：管理者踢出並暫停的帳號 → 解除時間
glock = threading.Lock()
UPDATE = {'v': ''}
TLS = {'on': False}   # 共用模式放了 server.pem（憑證＋私鑰）就改走 HTTPS，密碼不再明文傳（2026-12-24；產生方式見 tools\make_cert.cmd）

def check_update():
    try:
        newer, v = updater.has_update()
        if newer: UPDATE['v'] = v
    except Exception: pass

def slim(r):
    return {'id': r['id'], 'ntype': r['ntype'], 'dt': r['dt'] or '', 'title': r['title'], 'code': r.get('code', ''), 'seq': str(r.get('seq', '') or '')}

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
        return o is None or o in (f'http://{self._host()}', f'https://{self._host()}')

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
        return json.loads(self.rfile.read(min(n, 16384)).decode('utf-8') or '{}')

    def do_HEAD(self):   # 監控工具用 HEAD 探測時回 200（不回內容）
        if not self._ok_host(): return self._send(403, b'')
        self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.send_header('Content-Length', '0'); self.end_headers()

    def do_GET(self):
        if not self._ok_host(): return self._send(403, {'error': 'forbidden'})
        u = urlparse(self.path); qs = parse_qs(u.query); S = self._session()
        try:
            if u.path == '/':
                page = (PAGE.replace('__TYPES__', json.dumps(TYPES, ensure_ascii=False))
                            .replace('__VER__', updater.APP_VERSION).replace('__SERVER__', 'true' if SERVER else 'false'))
                return self._send(200, page, 'text/html; charset=utf-8')
            if u.path in ('/apple-touch-icon.png', '/apple-touch-icon-precomposed.png'):   # 加到 iPhone／iPad 主畫面用的圖示（不含任何資料，免登入）
                return self._send(200, ICON_PNG, 'image/png')
            if u.path == '/manifest.webmanifest':
                return self._send(200, MANIFEST, 'application/manifest+json; charset=utf-8')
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
                S.lastsearch = ((q, ty, ex, d1, d2, lim), rows, time.time(), list(getattr(L, 'last_errors', {}) or {}))
                if SERVER: S.nsearch += 1; event(f'搜尋 {S.user}：{len(rows)} 筆，{time.time() - t0:.1f} 秒')
                return self._send(200, {'rows': [slim(r) for r in rows], 'more': list(more), 'errors': list(getattr(L, 'last_errors', {}) or {}), 'notice': getattr(L, 'notice', ''), 'secs': round(time.time() - t0, 1)})
            if u.path == '/api/search_start':     # 分段搜尋：每一類查完就可以先拿走（/api/search_poll），最後結果與 /api/search 相同
                q, ty, ex, d1, d2, lim = args_of(qs)
                if not q and not (d1 or d2): return self._send(400, {'error': '請輸入關鍵字或日期區間'})
                job = {'id': os.urandom(6).hex(), 'parts': [], 'done': False, 'final': None, 'err': '', 'lock': threading.Lock()}
                S.job = job
                def run(L=L, S=S):
                    t0 = time.time()
                    def on_part(t, rows, over, bad):
                        with job['lock']: job['parts'].append({'t': t, 'ti': TYPES.index(t) if t in TYPES else 99, 'rows': [slim(r) for r in rows], 'over': over, 'bad': bad})
                    try:
                        rows, more = L.search(q, ty, ex, d1, d2, lim, on_part=on_part)
                        S.lastsearch = ((q, ty, ex, d1, d2, lim), rows, time.time(), list(getattr(L, 'last_errors', {}) or {}))
                        if SERVER: S.nsearch += 1; event(f'搜尋 {S.user}：{len(rows)} 筆，{time.time() - t0:.1f} 秒')
                        job['final'] = {'n': len(rows), 'more': list(more), 'errors': list(getattr(L, 'last_errors', {}) or {}), 'notice': getattr(L, 'notice', ''), 'secs': round(time.time() - t0, 1)}
                    except Exception as e: job['err'] = f'查詢失敗：{e}'
                    job['done'] = True
                threading.Thread(target=run, daemon=True).start()
                return self._send(200, {'job': job['id']})
            if u.path == '/api/search_poll':
                job = getattr(S, 'job', None); jid = (qs.get('job') or [''])[0]; n = int((qs.get('n') or ['0'])[0] or 0)
                if not job or job['id'] != jid: return self._send(200, {'gone': True})   # 已經開始新的搜尋
                with job['lock']: parts = job['parts'][n:]; total = len(job['parts'])
                return self._send(200, {'parts': parts, 'n': n + len(parts), 'done': job['done'] and total == n + len(parts), 'final': job['final'], 'error': job['err']})
            if u.path == '/api/detail':
                t0 = time.time(); me, rels = L.detail((qs.get('id') or [''])[0], head=(qs.get('head') or [''])[0] == '1')
                if not me: return self._send(200, {'me': None, 'rels': []})
                return self._send(200, {'me': {**slim(me), 'meta': {k: v for k, v in me['meta'].items() if v}},
                                        'rels': [{'arrow': a, 'rel': rel, **slim(x)} for a, rel, x in rels],
                                        'secs': round(time.time() - t0, 1)})
            if u.path == '/api/pending':     # 未結清單：卡在「未採購／未驗收／未請款」的單（依搜尋結果推算）
                q, ty, ex, d1, d2, lim = args_of(qs)
                if not q and not (d1 or d2): return self._send(400, {'error': '請輸入關鍵字或日期區間'})
                ls, t0 = S.lastsearch, time.time()
                reuse = bool(ls and ls[0] == (q, ty, ex, d1, d2, lim) and (lim == 0 or lim >= 300) and time.time() - ls[2] < 600)   # 條件沒變且上限≥300：重用剛才的結果（與重查相同）
                if reuse: rows, errs = ls[1], ls[3]
                else:
                    rows = L.search(q, ty, ex, d1, d2, min(lim or 300, 300))[0]; errs = list(getattr(L, 'last_errors', {}) or {})
                keep = ('類型', '請購單號', '請購日期', '請購人', '品名', '採購單號', '採購日期', '廠商', '採購金額', '進貨/收驗單號', '進貨日期', '入庫性質', '請款單號')
                g = L.pending_lists(rows[:300])
                return self._send(200, {'n': min(len(rows), 300), 'reused': reuse, 'errors': errs, 'secs': round(time.time() - t0, 1), 'groups': {k: [{c: r[c] for c in keep} for r in v][:200] for k, v in g.items()}})
            if u.path == '/api/price':        # 某料號歷次採購單價
                item = (qs.get('item') or [''])[0].strip()
                if not item: return self._send(400, {'error': '沒有料號'})
                return self._send(200, {'rows': L.price_history(item)})
            if u.path == '/api/dup':          # 重複發票請款檢查
                g = L.dup_invoices(norm_date((qs.get('d1') or [''])[0]), norm_date((qs.get('d2') or [''])[0]), 60)
                return self._send(200, {'groups': [{'inv': x['inv'], 'n': x['n'], 'same': x['same'], 'rps': [slim(r) for r in x['rps']]} for x in g]})
            if u.path == '/api/export':
                q, ty, ex, d1, d2, _ = args_of(qs)
                if not q and not (d1 or d2): return self._send(400, {'error': '請先輸入搜尋條件'})
                rows, trunc = L.search(q, ty, ex, d1, d2, EXPORT_MAX)
                bad = list(getattr(L, 'last_errors', {}) or {})
                if bad: return self._send(409, {'error': '匯出中止：' + '、'.join(bad) + ' 查詢失敗（逾時或連線問題），匯出的檔案會缺資料。請稍後再試，或縮小條件（日期、類別）'})
                fd, path = tempfile.mkstemp(suffix='.xlsx'); os.close(fd)
                try:
                    export_xlsx(path, L, rows)
                    with open(path, 'rb') as f: data = f.read()
                finally:
                    try: os.remove(path)
                    except OSError: pass
                name = f"ERP搜尋_{'_'.join(q.split()) or '日期'}{'_前%d筆' % EXPORT_MAX if trunc else ''}.xlsx"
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
            f = [t for t in FAILS.get((user, ip), []) if now - t < FAIL_WINDOW]; FAILS[(user, ip)] = f
            fu = [t for t in FAILS_USER.get(user, []) if now - t < FAIL_WINDOW]; FAILS_USER[user] = fu
            if len(f) >= FAIL_MAX or len(fu) >= FAIL_MAX_USER:
                w = f if len(f) >= FAIL_MAX else fu
                return self._send(429, {'error': f'這個帳號從這台電腦剛剛登入失敗 {len(w)} 次，為了避免 ERP 帳號被鎖，請 {int((FAIL_WINDOW - (now - w[0])) / 60) + 1} 分鐘後再試，或先確認密碼。'})
            old = SESSIONS.pop(self._sid(), None)
            if sum(1 for x in SESSIONS.values() if x.live or x.connecting) >= MAX_SESSIONS:
                if old: SESSIONS[self._sid()] = old
                return self._send(503, {'error': f'目前同時使用人數已滿（{MAX_SESSIONS} 人），請稍後再試。'})
            sid = secrets.token_urlsafe(32); s = Session(user); s.ip = ip; SESSIONS[sid] = s
        if old: old.close()
        def run(cred):
            if s.connect(cred): log(f'登入 {user} {ip}')
            elif s.needcred:
                with glock: FAILS.setdefault((user, ip), []).append(time.time()); FAILS_USER.setdefault(user, []).append(time.time())
                log(f'登入失敗 {user} {ip}')
        threading.Thread(target=run, args=((user, pw),), daemon=True).start(); pw = None
        return self._send(200, {'ok': True}, extra=[('Set-Cookie', f'erpsid={sid}; Path=/; HttpOnly; SameSite=Strict' + ('; Secure' if TLS['on'] else ''))])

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
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="format-detection" content="telephone=no">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="ERP搜尋"><meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)"><meta name="theme-color" content="#1d2229" media="(prefers-color-scheme: dark)">
<link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="manifest" href="/manifest.webmanifest">
<style>
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%;text-size-adjust:100%}body{margin:0;-webkit-tap-highlight-color:transparent;padding:0 env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);font:15px "Microsoft JhengHei UI","Microsoft JhengHei",sans-serif;color:#222;background:#f4f3ef;height:100vh;height:100dvh;display:flex;flex-direction:column}
header{background:#fff;border-bottom:1px solid #ddd;padding:10px 14px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
header h1{font-size:16px;margin:0 10px 0 0}header h1 small{color:#888;font-weight:normal}
input,select,button{font:inherit;padding:5px 8px;border:1px solid #bbb;border-radius:4px;background:#fff}
#q{width:320px}.d{width:110px}#ex{width:140px}
button{cursor:pointer;touch-action:manipulation}button.pri{background:#2f6fd6;color:#fff;border-color:#2f6fd6}button:disabled{opacity:.5;cursor:default}
#who{color:#555;font-size:13px}
#status{color:#666;font-size:13px;padding:4px 14px;background:#fafaf8;border-bottom:1px solid #e5e5e5;min-height:24px}
#upd{display:none;background:#fff3c4;padding:6px 14px;border-bottom:1px solid #e8d27a;font-size:14px}
main{flex:1;display:flex;min-height:0}
#left{flex:3;overflow:auto;border-right:1px solid #ddd;background:#fff}
#right{flex:2;overflow:auto;padding:12px 14px}
table{border-collapse:collapse;width:100%}th,td{padding:5px 8px;border-bottom:1px solid #eee;text-align:left;vertical-align:top}
th{position:sticky;top:0;background:#f0efe9;font-weight:600}tr.r{cursor:pointer}@media (hover:hover){tr.r:hover{background:#eef4ff}}@media (hover:hover) and (prefers-color-scheme:dark){tr.r:hover{background:#243044}}tr.sel{background:#dbe7ff}
td.t{white-space:nowrap;text-align:center;color:#555}td.dt{white-space:nowrap;color:#555}
.tag{display:inline-block;font-size:12px;padding:1px 6px;border-radius:10px;background:#e8e6df}
#me h2{font-size:16px;margin:0 0 8px}dl{display:grid;grid-template-columns:max-content 1fr;gap:3px 10px;margin:0 0 14px;background:#faf9f6;padding:10px;border:1px solid #e5e2d8;border-radius:6px}
dt{color:#666}dd{margin:0;word-break:break-all}
#rels a{display:block;padding:5px 8px;border-bottom:1px solid #e8e8e8;color:#1a4fa8;text-decoration:none}@media (hover:hover){#rels a:hover{background:#eef4ff}}
.bn{background:#e8eef7;border-radius:6px;padding:6px 10px;margin:0 0 8px;font-size:13px}.bn.bw{background:#fbe0d6;color:#9a3412;font-weight:600}.chg{background:#fff3c4;color:#7a5a00;border-radius:8px;padding:0 6px;font-size:12px;font-weight:600}
.muted{color:#888}#back{margin-bottom:8px}
#login{display:none;position:fixed;inset:0;background:rgba(0,0,0,.35);align-items:center;justify-content:center}
#login form{background:#fff;padding:20px 24px;border-radius:8px;width:min(360px,92vw);display:flex;flex-direction:column;gap:10px}
#login h3{margin:0}#lerr{color:#c0392b;font-size:13px}
@media (prefers-color-scheme:dark){body{background:#14171c;color:#e6e8eb}header,#left,#login form{background:#1d2229;border-color:#2c333d}input,select,button{background:#14171c;color:#e6e8eb;border-color:#3a424d}#status{background:#181c22;color:#98a2b3;border-color:#2c333d}th{background:#242b34}td,th{border-color:#2c333d}tr.sel{background:#2b3f63}dl{background:#181c22;border-color:#2c333d}#rels a{color:#8ab4f8;border-color:#2c333d}.tag{background:#2b3340;color:#cdd5e0}#left{border-color:#2c333d}}
.tag.t-請購,.tag.t-物料請購{background:#dbe8fb;color:#1a4fa8}.tag.t-採購,.tag.t-物料採購,.tag.t-採購變更{background:#dff2e1;color:#1d6b34}.tag.t-收驗,.tag.t-採購入庫,.tag.t-庫存異動{background:#fff0c9;color:#7a5a00}.tag.t-請款,.tag.t-付款{background:#fbe0d6;color:#9a3412}.tag.t-資產取得,.tag.t-資產卡{background:#e6e0f5;color:#4b3a8f}
.acts{display:flex;gap:8px;margin:0 0 10px;flex-wrap:wrap}h3.g{font-size:14px;margin:14px 0 6px}.pl a,.dl a{display:block;padding:6px 8px;border-bottom:1px solid #8883;text-decoration:none;color:inherit}.warn{color:#c0392b;font-weight:600}
td.low{color:#1d6b34;font-weight:600}td.high{color:#c0392b;font-weight:600}
.adv{display:contents}#tgl{display:none}
.tl{display:flex;flex-wrap:wrap;gap:4px 6px;align-items:center;margin:0 0 10px;font-size:13px}.tl-s{background:#e8eef7;border-radius:8px;padding:3px 8px}.tl-s b{margin-left:5px}.tl-s i{margin-left:5px;font-style:normal;color:#888}.tl-miss{background:#fbe0d6;color:#9a3412}.tl-a{color:#888}
.psum{background:#faf9f6;border:1px solid #e5e2d8;border-radius:6px;padding:8px 10px;margin:0 0 10px;line-height:1.6}.psum .lo{color:#1d6b34}.psum .hi{color:#c0392b}
@media (prefers-color-scheme:dark){.tl-s{background:#24344d}.tl-miss{background:#4a2a1d;color:#f4a98a}.psum{background:#181c22;border-color:#2c333d}}
@media (pointer:coarse){input,select,button{font-size:16px}#left,#right{-webkit-overflow-scrolling:touch;overscroll-behavior:contain}}
#cls{display:none}
@media (max-width:800px){button,input,select{padding:9px 10px;min-height:40px}main{flex-direction:column}#left{flex:1;max-height:none;border-right:0;border-bottom:1px solid #ddd}#q{width:100%}header{padding:8px 10px}#right{display:none;position:fixed;inset:0;z-index:5;background:#f4f3ef;padding:calc(10px + env(safe-area-inset-top)) calc(12px + env(safe-area-inset-right)) calc(14px + env(safe-area-inset-bottom)) calc(12px + env(safe-area-inset-left))}body.det #right{display:block}#cls{display:inline-block;margin:0 8px 8px 0}#me table{display:block;overflow-x:auto}dl{grid-template-columns:minmax(max-content,38%) 1fr}header h1{display:none}#tgl{display:inline-block}.adv{display:none;flex-wrap:wrap;gap:8px;width:100%}.adv.open{display:flex}.d{width:42vw}#ex{width:100%}}
@media (prefers-color-scheme:dark) and (max-width:800px){#right{background:#14171c}}
</style></head><body>
<header>
 <h1>ERP 搜尋 <small>網頁版 v__VER__</small></h1>
 <input id="q" list="qh" enterkeyhint="search" autocapitalize="off" autocorrect="off" placeholder="關鍵字（中文名／單號／代號，空白分隔＝同時符合）" autofocus><datalist id="qh"></datalist>
 <select id="type"></select>
 <button id="go" class="pri" disabled>搜尋</button>
 <button id="clr">清除</button>
 <button id="tgl">條件</button>
<div class="adv" id="adv">
 <span>日期 <input id="d1" class="d" inputmode="numeric" placeholder="20260101"> ～ <input id="d2" class="d" inputmode="numeric"></span>
 <span>排除 <input id="ex"></span>
 <span>每類最多 <select id="lim"><option>100</option><option selected>300</option><option>1000</option><option>不限</option></select></span>
 <button id="xls" disabled>匯出 Excel</button>
 <button id="pend" disabled title="依目前搜尋條件，列出卡在未採購／未驗收／未請款的單">未結清單</button>
 <button id="wlb" disabled title="加入追蹤的單據，有新連線時告知">追蹤名單</button>
 <button id="dupb" disabled title="同一張發票出現在兩張以上請款單">重複發票</button>
 <span id="who"></span>
 <button id="cred">ERP 帳密</button>
 <button id="out" hidden>登出</button>
 <button id="quit" title="關閉查詢服務">結束</button>
</div>
</header>
<div id="upd"></div>
<div id="status">連線 ERP 中…</div>
<main>
 <div id="left"><table><thead><tr><th style="width:80px">類別</th><th style="width:100px">日期</th><th>標題</th></tr></thead><tbody id="rows"></tbody></table></div>
 <div id="right"><button id="cls">← 回清單</button><button id="back" hidden>← 上一筆</button><div id="me" class="muted">點左邊一筆看單據內容與關聯</div><div id="rels"></div></div>
</main>
<div id="login"><form>
 <h3>登入 ERP 搜尋</h3>
 <div id="lhint" class="muted" style="font-size:13px"></div>
 <input id="lu" placeholder="ERP 帳號" autocomplete="username" autocapitalize="off" autocorrect="off" spellcheck="false">
 <input id="lp" type="password" placeholder="ERP 密碼" autocomplete="current-password">
 <div id="lerr"></div>
 <div style="display:flex;gap:8px;justify-content:flex-end"><button type="button" id="lcancel">取消</button><button class="pri">登入</button></div>
</form></div>
<script>
const $=s=>document.querySelector(s), TYPES=__TYPES__, SERVER=__SERVER__;
TYPES.forEach(t=>$('#type').add(new Option(t,t)));
const say=(s,w)=>{const e=$('#status');e.textContent=s;e.style.color=w?'#d33':'';e.style.fontWeight=w?'600':''}, esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let seq=0, hist=[], ready=false, cur=null;
// ---- v1.12 共用小工具（網頁版與手機版相同）：進度時間軸、分享短版、卡了幾天、單價走勢
const STG=[['請購',['請購','物料請購']],['採購',['採購','物料採購','採購變更']],['驗收',['收驗','採購入庫','庫存異動']],['請款',['請款']],['付款',['付款']],['資產',['資產取得','資產卡']]];
const d8=s=>{const m=String(s||'').replace(/\D/g,'');return m.length===8?new Date(+m.slice(0,4),+m.slice(4,6)-1,+m.slice(6,8)):null};
const daysSince=s=>{const d=s instanceof Date?s:d8(s);return d?Math.max(0,Math.floor((Date.now()-d.getTime())/864e5)):null};
function stages(docs){return STG.map(([n,ts])=>{const mine=docs.filter(x=>ts.includes(x.ntype));const ds=mine.map(x=>d8(x.dt)).filter(Boolean).sort((a,b)=>a-b);return {n,d:ds[0]||null,has:mine.length>0,codes:[...new Set(mine.map(x=>x.code).filter(Boolean))]}})}
function tlHtml(docs){const S=stages(docs),last=S.map(s=>s.has).lastIndexOf(true);if(last<0)return '';
 const md=d=>d?`${d.getMonth()+1}/${d.getDate()}`:'';let prev=null,h='';
 S.forEach((s,i)=>{if(i>last)return;
  if(!s.has){h+=`<span class="tl-s tl-miss">${s.n} 無</span>`;return}
  const gap=prev&&s.d?Math.round((s.d-prev)/864e5):null;if(s.d)prev=s.d;
  h+=`${h?'<span class="tl-a">→</span>':''}<span class="tl-s">${s.n}<b>${md(s.d)}</b>${gap!==null?`<i>+${gap}天</i>`:''}</span>`});
 const nx=S[last+1],ld=S[last].d;
 if(nx&&ld&&last<3)h+=`<span class="tl-a">→</span><span class="tl-s tl-miss">${nx.n} 尚無（已 ${daysSince(ld)} 天）</span>`;
 return `<div class="tl">${h}</div>`}
function shortText(docs){const S=stages(docs),last=S.map(s=>s.has).lastIndexOf(true);if(last<0)return '';
 const parts=[];S.forEach((s,i)=>{if(i>last)return;parts.push(s.has?`${s.n} ${s.codes.slice(0,3).join('、')}${s.codes.length>3?` 等${s.codes.length}張`:''}`:`（${s.n}：無）`)});
 if(last<3)parts.push(`（尚無${S[last+1].n}）`);return parts.join(' → ')}
function sparkSvg(vals){if(vals.length<2)return '';const w=240,h=48,mn=Math.min(...vals),mx=Math.max(...vals),r=mx-mn||1;
 const pts=vals.map((v,i)=>`${(i*(w-8)/(vals.length-1)+4).toFixed(1)},${(h-6-(v-mn)/r*(h-12)).toFixed(1)}`);
 return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" style="max-width:320px;display:block;margin:6px 0"><polyline fill="none" stroke="currentColor" stroke-width="2" points="${pts.join(' ')}"/><circle cx="${pts[pts.length-1].split(',')[0]}" cy="${pts[pts.length-1].split(',')[1]}" r="3.5" fill="currentColor"/></svg>`}
function priceSummary(rows,fm){const us=rows.filter(r=>r.unit>0);if(!us.length)return '';const u=us.map(r=>r.unit),avg=u.reduce((a,b)=>a+b,0)/u.length,cur=us[0],pre=us[1];
 const chg=pre?((cur.unit-pre.unit)/pre.unit*100):null;
 return `<div class="psum"><div>上次：${esc(cur.dt)} ${esc(cur.vendor||cur.code)}　單價 <b>${fm(cur.unit)}</b>${chg!==null?`（比前一次 <b class="${chg>0?'hi':chg<0?'lo':''}">${chg>0?'+':''}${chg.toFixed(1)}%</b>）`:''}</div><div>最低 ${fm(Math.min(...u))}　最高 ${fm(Math.max(...u))}　平均 ${fm(avg)}（${us.length} 筆）</div>${sparkSvg(us.slice().reverse().map(r=>r.unit))}<div class="muted">走勢：左舊 → 右新</div></div>`}

if(SERVER){$('#quit').hidden=true;$('#cred').hidden=true;$('#lcancel').hidden=true;
 $('#lhint').textContent='請用自己登入 ERP 的帳號密碼。只能查你 ERP 帳號權限內的資料；密碼不會存檔；關掉網頁 30 分鐘後自動登出。連續輸錯可能讓 ERP 帳號被鎖，請小心輸入。'}
else $('#lhint').textContent='輸入自己登入 ERP 的帳密。會用 Windows 加密只存在這台電腦的你的帳號下。';
function params(){return new URLSearchParams({q:$('#q').value,type:$('#type').value,ex:$('#ex').value,d1:$('#d1').value,d2:$('#d2').value,limit:$('#lim').value})}
async function api(u){const r=await fetch(u);const j=await r.json();if(r.status===401){dstash.clear();ready=false;setReady(false);poll();throw new Error('請重新登入（可能閒置太久自動登出，或被主機管理者登出）')}if(!r.ok)throw new Error(j.error||r.status);return j}
function setReady(v){ready=v;$('#go').disabled=$('#xls').disabled=$('#pend').disabled=$('#dupb').disabled=$('#wlb').disabled=!v;if(v)setTimeout(()=>checkWatches(true),6000);$('#out').hidden=!(SERVER&&v)}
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
 dstash.clear();$('#lp').value='';$('#login').style.display='none';say('登入 ERP 中…（約需 5～10 秒）');setTimeout(poll,800)};
$('#lcancel').onclick=()=>$('#login').style.display='none';
$('#cred').onclick=()=>showLogin('');
$('#out').onclick=async()=>{dstash.clear();await fetch('/api/logout',{method:'POST'}).catch(()=>{});setReady(false);$('#rows').innerHTML='';allRows=[];shownN=0;$('#me').className='muted';$('#me').textContent='點左邊一筆看單據內容與關聯';$('#rels').innerHTML='';$('#who').textContent='';say('已登出');showLogin('')};
const RK='erp_recent';function recent(){try{return JSON.parse(localStorage.getItem(RK)||'[]')}catch(e){return[]}}
function remember(){const t=$('#q').value.trim();if(!t)return;const a=[t].concat(recent().filter(x=>x!==t)).slice(0,12);try{localStorage.setItem(RK,JSON.stringify(a))}catch(e){}fillRecent()}
function fillRecent(){$('#qh').innerHTML=recent().map(x=>`<option value="${esc(x)}">`).join('')}fillRecent();
let allRows=[],shownN=0;const PG=100;   // 捲到底自動載入更多：資料已在記憶體，分批畫出來
function rowHtml(r){return `<tr class="r" data-id="${esc(r.id)}"><td class="t"><span class="tag t-${esc(r.ntype)}">${esc(r.ntype)}</span></td><td class="dt">${esc(r.dt)}</td><td>${esc(r.title)}</td></tr>`}
function drawRows(upTo){const t=$('#rows'),end=Math.min(allRows.length,upTo||shownN+PG);
 if(!shownN)t.innerHTML='';const s=document.getElementById('sentrow');if(s)s.remove();
 t.insertAdjacentHTML('beforeend',allRows.slice(shownN,end).map(rowHtml).join(''));shownN=end;
 if(shownN<allRows.length)t.insertAdjacentHTML('beforeend',`<tr id="sentrow"><td colspan="3" class="muted" style="text-align:center">往下捲載入更多（已顯示 ${shownN} / ${allRows.length}）</td></tr>`);
 else if(allRows.length>PG)t.insertAdjacentHTML('beforeend',`<tr><td colspan="3" class="muted" style="text-align:center">已顯示全部 ${allRows.length} 筆</td></tr>`)}
$('#left').addEventListener('scroll',()=>{const l=$('#left');if(shownN<allRows.length&&l.scrollTop+l.clientHeight>=l.scrollHeight-300)drawRows()});
// 分段搜尋：每一類查完就先顯示，其餘類別繼續查；全部到齊後的順序與筆數和一次查完完全相同（日期新到舊，同日依類別順序）
const nap=ms=>new Promise(r=>setTimeout(r,ms));
function mergeParts(parts){const rows=[].concat(...parts.slice().sort((a,b)=>a.ti-b.ti).map(p=>p.rows));
 return rows.map((r,i)=>[r,i]).sort((a,b)=>a[0].dt<b[0].dt?1:a[0].dt>b[0].dt?-1:a[1]-b[1]).map(x=>x[0])}
async function search(){if(!ready)return;remember();const my=++seq;say('查詢 ERP 中…');const t0=Date.now();
 try{const st=await api('/api/search_start?'+params());const parts=[];let n=0,first=true;
  for(;;){if(my!==seq)return;const j=await api(`/api/search_poll?job=${st.job}&n=${n}`);if(my!==seq||j.gone)return;
   if(j.error)throw new Error(j.error);
   if(j.parts.length){parts.push(...j.parts);n=j.n;const keep=first?0:shownN,top=$('#left').scrollTop;allRows=mergeParts(parts);shownN=0;drawRows(Math.max(PG,keep));if(first)$('#left').scrollTop=0;else $('#left').scrollTop=top;first=false;
    if(!j.done)say(`已查到 ${allRows.length} 筆（${((Date.now()-t0)/1000).toFixed(1)} 秒），其他類別還在查…`)}
   if(j.done){const f=j.final||{more:[],errors:[]};allRows=mergeParts(parts);const keep=shownN;shownN=0;drawRows(Math.max(PG,keep));
    let m=`找到 ${allRows.length} 筆（${f.secs} 秒，即時 ERP）`;if(f.more.length)m+=`；${f.more.join('、')} 超過上限，只列最新（可加條件或調高上限／匯出）`;if(f.notice)m+='；⚠ '+f.notice;if(f.errors&&f.errors.length)m+=`；⚠ ${f.errors.join('、')} 沒有查完（逾時或失敗），結果不完整，不代表沒有資料。請再搜尋一次或縮小條件`;say(m,!!(f.errors&&f.errors.length));return}
   await nap(first?80:120)}}
 catch(e){if(my===seq)say(e.message)}}
// 單據內容：每次都問 ERP。看過的單據先立刻顯示上次內容（標「更新中」），ERP 回來後換成最新並標出變動；失敗時標明是幾點的舊資料。
// 只存在這個分頁的記憶體，登出／換人登入就清掉。
const dstash=new Map();
const hhmm=t=>new Date(t).toTimeString().slice(0,8);
function drawDetail(j,o){   // o: {bn:提示文字, warn:是否警示, prev:上次的內容（用來標變動）, head:只有主體、關聯還在查}
 const itm=j.me.meta['料號']||'',pm=o.prev?o.prev.me.meta:null,pids=o.prev?new Set(o.prev.rels.map(x=>x.id)):null;
 const mark=(k,v)=>pm&&pm[k]!==undefined&&pm[k]!==v?` <span class="chg">已變更（原：${esc(pm[k])||'空白'}）</span>`:(pm&&pm[k]===undefined&&v?' <span class="chg">新增</span>':'');
 $('#me').dataset.id=j.me.id;$('#me').classList.remove('muted');cur=j;
 $('#me').innerHTML=(o.bn?`<div class="bn${o.warn?' bw':''}">${o.bn}</div>`:'')+`<h2>${esc(j.me.title)} <span class="muted">[${esc(j.me.dt)}]</span></h2><div class="acts"><button id="cp">複製關聯</button><button id="cps">複製短版</button><button id="wt" data-id="${esc(j.me.id)}">${isWatched(j.me.id)?'取消追蹤':'加入追蹤'}</button>${itm?`<button id="ph" data-item="${esc(itm)}">歷史單價</button>`:''}</div>${o.head?'':tlHtml([j.me].concat(j.rels))}<dl>`+Object.entries(j.me.meta).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}${mark(k,v)}</dd>`).join('')+'</dl><b>關聯（點一下可跳）</b>'+(o.head?' <span class="muted">查詢中…</span>':'');
 $('#rels').innerHTML=o.head?'':j.rels.map(x=>`<a href="#" data-id="${esc(x.id)}">${esc(x.arrow)} ${esc(x.rel)}：${esc(x.title)}${x.dt?` <span class="muted">[${esc(x.dt)}]</span>`:''}${pids&&!pids.has(x.id)?' <span class="chg">新</span>':''}</a>`).join('')}
async function show(id,push=true){if(!id)return;const my=++seq;openDet();
 if(push&&$('#me').dataset.id)hist.push($('#me').dataset.id);$('#back').hidden=!hist.length;
 const old=dstash.get(id);$('#rels').innerHTML='';
 if(old)drawDetail(old.j,{bn:`更新中…（先顯示 ${hhmm(old.t)} 的內容）`});else{$('#me').innerHTML='查詢 ERP 中…';delete $('#me').dataset.id}
 let done=false;
 if(!old)api('/api/detail?head=1&id='+encodeURIComponent(id)).then(h=>{if(!done&&my===seq&&h.me)drawDetail(h,{head:true})}).catch(()=>{});
 try{const j=await api('/api/detail?id='+encodeURIComponent(id));done=true;if(my!==seq)return;
  if(!j.me){dstash.delete(id);$('#me').textContent='查無此單據（可能已作廢）';return}
  drawDetail(j,{prev:old&&old.j});dstash.set(id,{t:Date.now(),j});if(dstash.size>60)dstash.delete(dstash.keys().next().value);
  say(`單據內容與關聯 ${j.rels.length} 筆（${j.secs} 秒，即時 ERP）`)}
 catch(e){done=true;if(my!==seq)return;
  if(old){drawDetail(old.j,{bn:`⚠ 更新失敗（${esc(e.message)}）。目前顯示的是 ${hhmm(old.t)} 的舊資料，不是最新`,warn:true});say('單據更新失敗，顯示的是舊資料',true)}
  else $('#me').textContent=e.message}}
$('#rows').onclick=e=>{const tr=e.target.closest('tr.r');if(!tr)return;document.querySelectorAll('tr.sel').forEach(x=>x.classList.remove('sel'));tr.classList.add('sel');hist=[];show(tr.dataset.id,false)};
$('#rels').onclick=e=>{const a=e.target.closest('a');if(a){e.preventDefault();if(a.dataset.id)show(a.dataset.id)}};
const WK='erp_watch';function watches(){try{return JSON.parse(localStorage.getItem(WK)||'[]')}catch(e){return[]}}
function saveWatches(a){try{localStorage.setItem(WK,JSON.stringify(a.slice(0,30)))}catch(e){}}
function isWatched(id){return watches().some(w=>w.id===id)}
function toggleWatch(j){const a=watches(),id=j.me.id;if(a.some(w=>w.id===id)){saveWatches(a.filter(w=>w.id!==id));return}
 const rels=j.rels.map(x=>x.id);saveWatches([{id,title:j.me.title,rels,seen:rels.slice(),added:Date.now()}].concat(a))}
let watchNew=0;
async function checkWatches(silent){const a=watches();if(!a.length)return 0;let n=0,fail=0;const s0=seq;
 for(const w of a.slice(0,20)){try{const j=await api('/api/detail?id='+encodeURIComponent(w.id));if(!j.me)continue;
  w.newRels=j.rels.filter(x=>!w.seen.includes(x.id)).map(x=>({arrow:x.arrow,rel:x.rel,id:x.id,title:x.title}));w.rels=j.rels.map(x=>x.id);w.title=j.me.title;if(w.newRels.length)n++}catch(e){fail++}}
 saveWatches(a);watchNew=n;$('#wlb').textContent=n?`追蹤名單（${n} 筆有新連線）`:'追蹤名單';if(n&&silent&&seq===s0)say(`🔔 追蹤名單有 ${n} 筆單據有新連線，按「追蹤名單」看`);if(fail&&!silent)say(`⚠ 追蹤名單有 ${fail} 筆這次沒查成功，沒有新連線的結論不完整，請稍後再按一次`,true);return n}
$('#wlb').onclick=async()=>{if(!ready)return;say('檢查追蹤名單中…');await checkWatches(false);const a=watches();
 panel(`<h2>追蹤名單</h2><div class="muted">在單據內容按「加入追蹤」。這裡告知新連上的關聯（例如請購出現採購、驗收、請款）。只在開啟網頁或按這裡時檢查；名單存在這台電腦的瀏覽器。</div>`+
  (a.length?a.map(w=>`<h3 class="g ${w.newRels&&w.newRels.length?'warn':''}"><a href="#" data-wid="${esc(w.id)}">${w.newRels&&w.newRels.length?'🔔 ':''}${esc(w.title)}</a></h3>`+(w.newRels&&w.newRels.length?'<div class="dl">'+w.newRels.map(r=>`<a href="#" data-id="${esc(r.id)}">新：${esc(r.arrow)} ${esc(r.rel)}：${esc(r.title)}</a>`).join('')+'</div>':'<div class="muted">無變化</div>')).join(''):'<p>還沒有追蹤的單據。</p>'));
 say(watchNew?`${watchNew} 筆有新連線`:'追蹤名單沒有新連線')};
const mq=window.matchMedia('(max-width:800px)');
function openDet(){if(!mq.matches||document.body.classList.contains('det'))return;document.body.classList.add('det');try{history.pushState({det:1},'')}catch(e){}$('#right').scrollTop=0}
function closeDet(fromPop){if(!document.body.classList.contains('det'))return;document.body.classList.remove('det');if(!fromPop){try{history.back()}catch(e){}}}
window.addEventListener('popstate',()=>closeDet(true));
$('#cls').onclick=()=>closeDet(false);
function panel(h){openDet();$('#me').dataset.id='';$('#me').classList.remove('muted');$('#me').innerHTML=h;$('#rels').innerHTML='';cur=null}
function copyText(t){const done=()=>say('已複製，可貼到 LINE 或信件');if(navigator.clipboard&&window.isSecureContext)navigator.clipboard.writeText(t).then(done,()=>fb());else fb();
 function fb(){const a=document.createElement('textarea');a.value=t;a.setAttribute('readonly','');a.style.cssText='position:fixed;top:0;left:0;opacity:0;font-size:16px';document.body.appendChild(a);a.focus();a.select();a.setSelectionRange(0,t.length);try{if(!document.execCommand('copy'))throw 0;done()}catch(e){say('複製失敗，請手動選取')}a.remove()}}
$('#me').onclick=e=>{const b=e.target.closest('button');
 if(b&&b.id==='cp'&&cur){copyText([cur.me.title+' ['+cur.me.dt+']'].concat(cur.rels.map(x=>`${x.arrow} ${x.rel}：${x.title}`+(x.dt?` [${x.dt}]`:''))).join('\n'));return}
 if(b&&b.id==='cps'&&cur){copyText(`${cur.me.title.split(' ').slice(0,3).join(' ')}\n`+shortText([cur.me].concat(cur.rels)));return}
 if(b&&b.id==='oldtg'){pendOld=!pendOld;pendPanel();return}
 if(b&&b.id==='samtg'){dupSame=!dupSame;dupPanel();return}
 if(b&&b.id==='ph'){priceOf(b.dataset.item);return}
 if(b&&b.id==='wt'&&cur){toggleWatch(cur);b.textContent=isWatched(cur.me.id)?'取消追蹤':'加入追蹤';say(isWatched(cur.me.id)?'已加入追蹤名單，之後有新連線會告知':'已取消追蹤');return}
 const wr=e.target.closest('[data-wid]');if(wr){e.preventDefault();const a=watches(),w=a.find(x=>x.id===wr.dataset.wid);if(w){w.seen=w.rels.slice();saveWatches(a)}show(wr.dataset.wid);return}
 const a=e.target.closest('a');if(a){e.preventDefault();if(a.dataset.id)show(a.dataset.id);else if(a.dataset.q){$('#q').value=a.dataset.q;$('#type').value='全部';search()}}};
async function priceOf(item){say('查歷史單價中…');try{const j=await api('/api/price?item='+encodeURIComponent(item));
 const us=j.rows.map(r=>r.unit).filter(x=>x>0),lo=Math.min(...us),hi=Math.max(...us),fm=n=>Number(n).toLocaleString('zh-TW',{maximumFractionDigits:2});
 panel(`<h2>料號 ${esc(item)} 歷次採購</h2>${priceSummary(j.rows,fm)}<div class="muted">單價＝金額÷數量（推算，可能含稅，未區分幣別，僅供參考）。綠＝最低、紅＝最高。點單號跳到該單。${j.rows.length>=60?'<span class="warn">只列最近 60 筆。</span>':''}</div><table><tr><th>日期</th><th>廠商</th><th>數量</th><th>已入庫/驗收</th><th>金額</th><th>單價</th></tr>`+
  j.rows.map(r=>`<tr><td class="dt">${esc(r.dt)}</td><td><a href="#" data-id="${esc(r.id)}">${esc(r.vendor)||esc(r.code)}</a></td><td>${fm(r.qty)}</td><td>${fm(r.rcv||0)}</td><td>${fm(r.amt)}</td><td class="${us.length>1&&r.unit===lo?'low':us.length>1&&r.unit===hi?'high':''}">${fm(r.unit)}</td></tr>`).join('')+'</table>');
 say(`歷次採購 ${j.rows.length} 筆`)}catch(e){say(e.message)}}
let pendJ=null,pendOld=false,dupJ=null,dupSame=false;
function pendPanel(){const KD={'未採購':'請購日期','未驗收':'採購日期','未請款':'進貨日期'};let hid=0;
 const body=Object.entries(pendJ.groups).map(([k,v])=>{const rs=v.map(r=>({r,d:daysSince(r[KD[k]])})).sort((a,b)=>(b.d??-1)-(a.d??-1));const sh=rs.filter(x=>pendOld||x.d===null||x.d<=365);hid+=rs.length-sh.length;
  return `<h3 class="g">${esc(k)}（${sh.length}${sh.length<rs.length?'／'+rs.length:''}）</h3><div class="pl">`+(sh.length?sh.map(({r,d})=>`<a href="#" data-q="${esc((r['採購單號']||r['請購單號']).replace(/-\d+$/,''))}"><b class="${d>180?'warn':''}">卡 ${d===null?'?':d} 天</b> ${esc(r['採購單號']||r['請購單號'])} ${esc(r['品名'])} ${esc(r['廠商'])} <span class="muted">${esc(r['採購日期']||r['請購日期'])}${r['採購金額']?' $'+esc(r['採購金額']):''}</span></a>`).join(''):'<div class="muted">沒有</div>')+'</div>'}).join('');
 panel(`<h2>未結清單（看了 ${pendJ.n} 筆搜尋結果）</h2><div class="muted">依搜尋結果推算，不是 ERP 的結案狀態。「卡 N 天」＝從上一關的日期算到今天，由久到近排序。點單號可搜尋該單。</div>`+(hid||pendOld?`<div class="acts"><button id="oldtg">${pendOld?'隱藏超過 1 年的':`顯示超過 1 年的（${hid} 筆）`}</button></div>`:'')+body)}
$('#pend').onclick=async()=>{if(!ready)return;const p=params();if(!p.get('q').trim()&&!p.get('d1')&&!p.get('d2')){say('請先輸入關鍵字或日期區間，再按「未結清單」');return}
 say('展開流程中…（依目前條件，最多看 300 筆）');try{pendJ=await api('/api/pending?'+p);pendOld=false;pendPanel();
 const pe=pendJ.errors||[];say('未結清單完成'+(pendJ.secs!==undefined?`（${pendJ.secs} 秒${pendJ.reused?'，用剛才的搜尋結果':''}）`:'')+(pe.length?`；⚠ ${pe.join('、')} 沒有查完，這份清單不完整，不代表沒有未結單據`:''),!!pe.length)}catch(e){say(e.message,true)}};
function dupPanel(){const gs=dupJ.groups.filter(g=>!dupSame||g.same);
 panel(`<h2>重複發票檢查</h2><div class="muted">${$('#d1').value||$('#d2').value?'日期區間':'全部期間'}內，同一個發票號碼出現在 2 張以上有效請款單。分批請款可能正常；<span class="warn">紅字＝其中有金額相同</span>，優先確認。金額相同的排最前面。${dupJ.groups.length>=60?'<span class="warn">只列前 60 組。</span>':''}</div><div class="acts"><button id="samtg">${dupSame?'顯示全部':'只看金額相同'}</button></div>`+
  (gs.length?gs.map(g=>`<h3 class="g ${g.same?'warn':''}">${esc(g.inv)}（${g.n} 張${g.same?'，有金額相同':''}）</h3><div class="dl">`+g.rps.map(r=>`<a href="#" data-id="${esc(r.id)}">${esc(r.title)} <span class="muted">[${esc(r.dt)}]</span></a>`).join('')+'</div>').join(''):'<p>沒有發現重複發票。</p>'))}
$('#dupb').onclick=async()=>{if(!ready)return;say('檢查重複發票中…（約需數秒）');try{dupJ=await api('/api/dup?d1='+encodeURIComponent($('#d1').value)+'&d2='+encodeURIComponent($('#d2').value));dupSame=false;dupPanel();say(`重複發票 ${dupJ.groups.length} 組`)}catch(e){say(e.message)}};
$('#back').onclick=()=>{const id=hist.pop();$('#back').hidden=!hist.length;show(id,false)};
$('#tgl').onclick=()=>$('#adv').classList.toggle('open');
$('#go').onclick=search;
['#q','#d1','#d2','#ex'].forEach(s=>$(s).addEventListener('keydown',e=>{if(e.key==='Enter')search()}));
$('#clr').onclick=()=>{['#q','#d1','#d2','#ex'].forEach(s=>$(s).value='');$('#type').value='全部';$('#rows').innerHTML='';allRows=[];shownN=0;$('#me').className='muted';$('#me').textContent='點左邊一筆看單據內容與關聯';delete $('#me').dataset.id;$('#rels').innerHTML='';hist=[];$('#back').hidden=true;closeDet(false);say('已清除');$('#q').focus()};
$('#xls').onclick=()=>{const p=params();if(!p.get('q').trim()&&!p.get('d1')&&!p.get('d2')){say('請先輸入搜尋條件');return}
 say('匯出中（查 ERP 全部符合資料，並展開 請購→採購→進貨→請款→付款）…完成後會出現在瀏覽器的下載');
 fetch('/api/export?'+p).then(async r=>{if(!r.ok){let m='匯出失敗';try{m=(await r.json()).error||m}catch(e){}say(m,true);return}const cd=r.headers.get('Content-Disposition')||'',mm=/filename\*=UTF-8''([^;]+)/.exec(cd),b=await r.blob(),a=document.createElement('a');a.href=URL.createObjectURL(b);a.download=mm?decodeURIComponent(mm[1]):'ERP搜尋.xlsx';document.body.appendChild(a);a.click();setTimeout(()=>{URL.revokeObjectURL(a.href);document.body.removeChild(a)},2000);say('匯出完成，檔案在瀏覽器的下載')}).catch(e=>say('匯出失敗：'+e.message,true))};
$('#quit').onclick=async()=>{try{await fetch('/api/quit',{method:'POST'})}catch(e){}say('查詢服務已結束，可以關閉這個分頁');setReady(false)};
setInterval(()=>fetch('/api/status').catch(()=>{}),30000);  // 心跳：分頁開著就不會自動結束／登出
poll();
</script></body></html>'''

ICON_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAIAAACyr5FlAAAU2UlEQVR42u2de3DcV3XHz7n39/vtb1+SdvWyJEu240f8ih1wHGIbJ8EmYYbhnbgO5EWSEjqTFhjapDCdgbQF2iYNU5IwnbY8nFIegzMkPEpgkpjQQGJsiPEDP7DjSJZfsmxZq339dn+/e0//uJJsSyvZxLZ2tTrf2fFopN317v4+e+455557Di795G5gsUpJ8EfAYjhYDAeL4WAxHCyGg8VwsBgOFsPBYjhYDAeLxXCwGA4Ww8FiOFgMB4vhYDEcLIaDxXCwGA4Wi+FgMRwshoPFcLAYDhbDwWI4WAwHi+FgMRwsFsPBYjhYDAeL4WAxHCyGg8VwsCaZrOp7S4iACAiICERAROf+dej3QERw7h9Z1QgHIghEAFCaCj75ASlNmsASKCUAAeDgv35AmkAKkAIdC22JQiAAaM2cVBccCCAEElDBJ6+oCKAmLDsanbakvWC66zqivcFpTVpnsQH7jhZSWXUiFXT2FA6dLPamgmxOSYERR9gWEpDWTMUkh8OYCl/RQDYQiB2NznVXRpfNjiyZFW5L2mFnTF9q+dzo8M+ZvO7sLWx7Pb/lQHbr/tyJlG8JjISEFKg02xHASdfeGhEkoufrXFE31lhrlsRvvrpm+dxozD0DhCYgIqJB58PYDCPjZiCAQEQ887Q9/cErezM//V3qN3/MZT0VC0tryiMyyeCQAguBznq6vd657frELSvqmuts8ydzIY2/iRf2bERAAESEiGLoMX884n3rpb4fb00N5FRNRE5lKzJp4BAIBJDKqelJZ/3qxG2rE/VxCwCUBgAaYQbehIhA05nnOXCssGHTqZ9sTWU9XRORmmgK+quTAw5LYtbTRHTXmvq/eFdDchCLS8DEaJklSQo0iDz6TM/zvx+IhYUtxVQzIXLadQ9UPhmn0sHc1tBj907/yPXJcEgoTQgoxKUnY9jV1QSaoKHGeu/y2sYaa8v+XDqvwiExpfCoaDgEAiCczqgPXVf35P3tc1rcN4HFiOXgAh+ICAJBExDAkpnh6xfFdh7yDvYUYq6cOnxULhxCgK8o79PDt7U++MHmkC2UBnkBWGiCIRfBJErPuWkadC+IBrOo4yOCCEpTU639vuW1/Tn16t5sNCQAGY5yRiVQKJJjiy/c3rr+7QmlTb7r/EyYuEMgiqGwZSCnigEVAyr45CsI2Yhn3WHwUeNSIhC1BsfGNUvivqLN+7K2vCwrGifBLshmeD7FwvIbf9WxqCMcKLIkjo8FEAgxuGa8frxw8Hhh72Fvd7eXyqlDvUWTICciKXFmo5OIWQvb3YXt7pyWUHOdDUN593HcWyGMvYGHPtg8e1roM/99JOYKs0fDcExojssPyLHENz8xY2G7Oz4ZZoGQAgHhjZ7iL3amN+1M7+rKZzylFFgShQDHQnMFEYAIjp7ytYZnf9NvSayPW9fMiay5Kn7D4lj9+SIgRJAIgaJbVtQBwYMbDtfFZHXDUXGhLCJkPP3le6e/d3nt+GQoPRhw7ujMb/z16R//NpXKKsfCsCPkUEprdHrC5EwBgICCAHJFrTS1Nzh/tirxgbfVTW+wAUDr8ZawQJMl8Asbj3/9+ZP1cStQVQtIZfkclsC+jPrHj7TeujIxDhkmsykFdvUWH32m54sbj287mHMsEQtJWyKZO9Dg3Uo8dugmEMKOCDsi66mXdmV++tqAV6SFHeGQjcaElMYXUBHduDje3etvO5iLVm/8UkFwWBJPZYJbVyb+5gPN45BhvtaI8O1f9n36G4d/sy8bdUXYkcYn+FMvk6FECoy50vNp086BX+7KzGoOzWh0zPbsaEKG92tWLohu2pnpTQWOjVW5vlQKHEJArkBzWkJP3t9uW2KshV9pkALSefXZbx396k97LYnxsNT6EjiGmkAIiLnyRMr/4ZaUFHDtvKhxOUvyQQSuI66eFX5mcwovOH3CcLxJFQN6/P72K6aFzHUai4x9R7wH/uPwL3amG2osY0guoTSBY6Ml8fnt6e6TxZXzoyFb6DH4CDRNS9hS4Avb07FQFS4uFVFDKgWkcuqetQ3Xzo0aAsYiY3e3d9e/de06lG+ssQJ1WTbDjB1qqrGefqX/z588lM4rMUbIKhGVpvveWX/dldG0p4RgOC5DeFIIqC3pPPDuBuMklrxgUsCBY4V7Hu9K51VtRPqXOUbwFTXXWVsPZD/21UNeUROU4AMRANCS+OAHm4kA2HJcerOBmMnrO25IxsNSE4024KY4ZyCvHtxwpC8TREJiYqJHP6D6mPXqvuwXnz5u9llK2jxFsGx25IbF8XReS8FwXFKz4fm6vcFZvzpBBCWjR0UkEP7he8e3HczVReRE5hV8RY011lOb+r7zf31SmNqRUW+BAAA+/q766kuYlhkOgZgr6DtuTNZFZUm/T2mwBH7/V6c3vnK6ocbyJzzjpDQlY/KLG4/vPexJUcL/FQI0wTVzou+4Kp72dDV5HqK8ZsNXurHWXreyjqCEt2HClu6TxUef6amNyLLU2hCBFOArevh7x3xFg2Xsoxc+gDtvTBJV1X6tKK/ZyHh67dJ4Mm6N5W0gwH/+/NTJgcCxypZoUhpqXLl5X/a53w0IhNHGSyIQwfK5kQXtbq5AVZPzKKsRJJKI735rDQAAYckIZU93/gevnq6LyfJuYSiiqCue+N9er6jNDu25NhAUUcgWa6+Ke0Utq4WOssGBCF5AHU3OW2ZHoNSaYj7/777cny9qUe5PmwhcGw8e957fnkYoEbmY+p+1S+PhkFDV4peWDQ6BmC/olfNjUVMTiiVW+u7e4o+39sfDshI2PgnAtvAbL5wKFI2GVQgggAXT3bmtrlckFAzHxVgOAEBYPicylhkHgBd3pvszypZYCfklrSHiiL2HvT2HPcQSYYvWZElcOjNc8HV1FBKWDQ5f65qwXDrLHbbJI+wKEWzakbEt1BWTehSInq9f2J4GgLFe1TVzIsAO6cUGsQG0JJ3mOpsARnyapEEgHOot7OjMhUOick42KyDXFi/tyviK5KilxdQQzWsNxdwqOeFSRjioLWm7thi9J25g2H+skPGUVVHfQgLbgqN9xb50gGMcemirt2vCVqCrIaAtExyAgaYr21wAGL21akp29nQXAgUVVeVNBJbAVE69fqwApeDQBGFHzGhy/IDhuAhvVGsw5+Kp1NIOAHuPeJasIIdj+LUVfdp7pDCW22FJdB1RHU0+ygMHAdkWtiat4aV6BDpK0+mMqsxNTkQ4ORCMFe4CQFvS1gQ4+f3SMsFBYAnoaHRGOaODZXnZgu7qLdpWxdVmaiBL4L6jhWELd+6LJwDoaHSUJmTLcRHGA/yAxll3RAV/uuO/tnHeF8PxJ9jnqhRvvE2Eaanc1zY1DtqXdctejPflswRW7CWwx02/VE29T7mSYOgHtKe7MJzVGJEtiIbkzCbH9ysuWyAAfUULprsAMLpzqXFR93R7lqi4IHwy5TkUQbagSy4fBIAIybhlOi9UoEtRH5fj3CHj6epwO8qW55AIx/r8knkOExAu7nC1pkrLFigi18FF7aX3CxGgGNCpdCAlw3ERzqYl8WBPseRhQ/OhX9kWsi2sqKbT5pRbXdSa0eSMjkoGMzSeOtbnV2CGZvLAQWBb2H2ymCuUOE9mPvS5raFk3PIraQcLEQpFmj0tVBMpUStv3kXXiWJ/TlmC4bgYOCT2DviHeotQagdLETTV2svnRvMFqpxsmPFGb1oal6KESTMe6O7DhaopIy1b1GUJzOb1toN5KLmDRQQANy2Nq0pyOwJNNWF54+IYAMjRDgciAPz2QE4gEnA9x0X6pAI3/zEHpTYpBCIBrF4YbW9wvKAinH8pIOvpa+dFOxpDmmBElSgRSIRcQe/ozLkOVseJ+7LBoQnCLm7Znz05EJR0O7SGRMz68OpkJl8RVtr4m/ffXPrYo+kb87vXc10niq5VJb1cRBk/a0eKE/3+5n1ZKJ1QAiL4wNtqpyXsoiqz8RACsgW9fG70rbMjZpbP6DeEAC9sT6uSpzoZjje3svxoa4qgRMWXSZW2JO171tT3Z7VVVr8UAZSGT7+vSZYKQ4hACOzPBi/tSkdCQvO5lUuwsmiIumLz3mxnT0GUKvY3jQ9uvyGxuMPNlK87iiWxL6NuWVG3bE6kZG8ZTYAAv9iZOdRbNFWxDMel8fIyBfXNF/ugVB4dEYAgFpYP39aiyzSsTyDki7qj0fnMLc2le8vQYL30U5v6XFtU06i4MsOhCOJh+aMt/V0nCmKMBgeBpmvnRT/9/ua+tLLlhC4u5j/zFT1yd1siZpXM5yoCgfCzbQM7OnOREFZTZ7By7y4TWAIHcurrL/ThqB3a4YyI0vTxdzXcuirRkwomkg8psXcg+Pz6lrfNi6qSnWuHzMbXnj9VfQ0ny196oIhqIvKHW/q7eotSYMm6bXMA7uHbpq2cHz2VmQg+EMCS2JsKPnZzw+03JMdsYzdkNnZ25qJV11CwAupSCKSAnKe/tPE4jFEAZox5PCz/64GOa+dGewcC63KmPgQCIpzo9+99Z/3n1rfoMdrYmVXmdCZ47NkT1RSknDGcldCHlAjCDu7q8lrr7atmhJUucTFMZOva4t3LalM59ererOsIeRn2tyyJnk8Fn/7+I62feE+T1oNTV0raPCnw89899qs9mbqoDHS1jWGpoCa1tiVe3ZtduyTeUGOZSzKaDyJwLFyzJN5QY728O+MVdDgkLhUepmv26YxqTdpP3N/xnmtqTd+psXopWwKf3dz/+E96W5N2KqdDFvscl8142BLSefXQU0e8ooYxOvMZPjTBnTcmv/vXs66+InJqICgGJAVeTJJMChAIOU+n8/qWFYmn//aKlfOjJQ3YcIZGCth/rPDghiOP3Tt9wydnxl2RK1CVtZqsIMtBBOGQONhTSGXV2iVxpUmUujjDo7WmJewPrUjMaHL2HfGOnQ40kWOhEBfqi5gpbkIgEWQ87Qe0bE70n+5su++m+khIjOWBDqa8BKSy6p6vdH7qfU3rViWScWvVgujPXktnC9qpIvtRWSM1NEHMla/szSpNb18YC1RpPkz8YvY4FrS7t65MzJ4WOtLnHz8dZDxFgChQyjOzusTQgDeBKNHMJYZAkVekTEGHLLFyfvThD7d86r1NHY2OiTjGysbSUD/B2x/rXLcqcec76k2X7eY6e9WC2HOvDVQTH5U4V1YgZDz9z3e1fWhF3Tjf4KG1f7BVhibY/kbuxR3pl3dnjvb5qawyTUtHbMr4igRCyMZEzLqiObR2afz6RbHZ00LD68U4SfrhsOWhDUcWtrsfXVs/PPrDvIzd3Z5pwB12UGmG43K8JgQiyBb0l+5oXbcqYdb+cVYLAtD6TDcVpeFEv/9GT2F3t9eXUfuOeibs1US2hQumu8m4tWC6O6s5lIzJYXtAdJ7zJgbTQNFnv3V0flvovpsaRgyFqT4+KnQitUEhlVMfXVP/ufUt5/1OD3+zh4dJX1iGBbQ+Z5D9mGQokhIHcurur3S+/9q6s23GaDNWNXxU7lxZRAg7YvO+bFdvccWVUdcR47ggZ/mYSAAwNDnWTJc1Ew3MTZmxb4TD9x/fgzXBkZS4p9u774mudasSY5FhPCGlqWr8jwo+K0ugNSRj1rOb+9c/+sbv38hZEongvN9FMzdJCjQ3YaKSoZtlfikuqCLH9MCUAr7/69Pv/9Lrd62pv3tN/fhjCaVApWlhu/vNT8yIh2W+OInj20qfZa8Joq48kfJ/tGWAAJbNjkiBZvv+stZbmQGAAvHkQPC57xz99+dO/us909etSpx3yG012Y9JQHWgKBISAuGRH/Tc8eXOV/dmBQ5OAVaXej/DPKcxAIGiZzb3r3vk4NOv9DfWWlfNcAEuNEFeHfajQh3SkouFlJjOKwBYvTB27zsbVs6PnmX8LypDaoYXm4tqwt2fbE1t2HRqZ1c+4ohwSGQ9HXXFU5+cubDdVfpCfd7J7p9OGjgGDZ0AIEjntRBww6L4basTb18Yc6zhIJYAwLiY53EzAWBw8Cwh4HAcdCodbNqR/vYv+3Z05kO2MHutptd2vkjxsDRzsqcIH5MMjmGjTUQZT2uCBe3ujYtia5bEl8yMnG26h0YPj1x3BCDgyE2TrKe37M++uCP98h8y3SeLIRsjIUlEZ9dnTEE+JiUcw1YEAXMF7fk67Ii5LaHFM8LL5kTmtYbaG5zaiBzfz+3PBm/0FPd0e789kNt1KN91oqiIIiERssQILKYsH5MYjqHQABBRE3lFKgQaAKIhURuRM5tCtoXtDU5r0jZrh7n/vqPeQFadzqpjfX5/VhV8jQiuI0I2IqCm84wjnVJ8THo4RlBiLoPSVAxIa9BEI66BKSGzJFoSLIliKLN+4WHP1OGjeuA4513h4MiO0XsyZMqYCegi+r5NET4EVKNMzltrUJqCc29KG4tyUadglIawg+m8uufxrt3dnslqVF/+ozrhmABNBT4YDuaD4WA+GA7mg+FgPhgO5oPhYD4qkw+Gg/lgOJgPhoP5YDiYD4aD+SgrHwzHJOAjVzh/yTvDMUX5qI3KgZySE84HwzEJ+Nj40Ky3XBFJZSd6CjPDUfl8QHuD87W/7LhqRjjj6Yns1MtwVD4fECiKh+W/3NUadoTWMGGtxxiOScCHJVFpmtfmXr8ons5ryXAwHyNEBDdfHTfDMxkO5uOMTGl9S9KyJdJEHcpmOCaV/ZjY8WAMR+XwcR4qiGDP4YIfECIvK1OOj/H70iAi/HzbgCUnbrogw1EBfOTUvU90He3zpYBAlbibH5AU8ML29Jb92Zgr9ESdg2I4ys9HxBV96eBTXz+czitLDh7n1HrwUJbWYFv4h0Pe3/3PUVsi+xxTSybH9drrubu/0rWzKy+HupYJAeaH514buO/JrnReTfBIl+o8KzsZJQVmPBUJiVULYjctjbckbEDYc9h7flt664GsLdGxUU/swVqGo4IkBCgN2bwGACkBAHxFlsCYKy7m2PeblsWXpHKkNSBAbVQCgMl0ISIB6TKdxGc4KtBFPctElLVDJTukLIaDxXCwGA4Ww8FiOFgMB4vhYDEcLIaDxXCwWAwHi+FgMRwshoPFcLAYDhbDwWI4WAwHi+FgsRgOFsPBYjhYDAeL4WAxHCyGg8VwsBgOFsPBYjEcLIaD9Sb0/zgvI6fROPI2AAAAAElFTkSuQmCC")
MANIFEST = {'name': 'ERP 搜尋', 'short_name': 'ERP搜尋', 'start_url': '/', 'scope': '/', 'display': 'standalone',
            'background_color': '#f4f3ef', 'theme_color': '#ffffff', 'lang': 'zh-Hant',
            'icons': [{'src': '/apple-touch-icon.png', 'sizes': '180x180', 'type': 'image/png'}]}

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
    pem = os.environ.get('ERP_WEB_CERT') or os.path.join(os.path.dirname(os.path.abspath(sys.executable if getattr(sys, 'frozen', False) else __file__)), 'server.pem')
    if SERVER and os.path.exists(pem):
        try:
            import ssl
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.minimum_version = ssl.TLSVersion.TLSv1_2; ctx.load_cert_chain(pem)
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True); TLS['on'] = True
        except Exception as e:
            log(f'HTTPS 憑證載入失敗，改用 HTTP：{e}')
    if not SERVER:
        threading.Thread(target=LOCAL.connect, daemon=True).start()
        threading.Thread(target=check_update, daemon=True).start()
    else:
        log(f'共用模式啟動（v{updater.APP_VERSION}），埠 {PORT}，{"HTTPS" if TLS["on"] else "HTTP（密碼明文，建議加 server.pem）"}，同時上限 {MAX_SESSIONS} 人')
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
