# -*- coding: utf-8 -*-
# ERP 搜尋 網頁版（v1.4 起）。用法：ERP搜尋.exe --web（或雙擊「ERP搜尋網頁版.cmd」）。
# - 與視窗版共用 erp_live.py／erp_client.py（即時、唯讀 SELECT），帳密同一份（%APPDATA%\ERP搜尋\cred.dat）。
# - 只聽 127.0.0.1：只有這台電腦自己的瀏覽器開得到，別台電腦連不進來。
# - 關掉瀏覽器分頁約 90 秒後自動結束並關閉 ERP 連線；也可按頁面上的「結束」。
import os, sys, json, re, time, threading, tempfile, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, quote
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from erp_live import Live, ALL_TYPES, export_xlsx
from erp_client import NeedCred, LoginFailed, save_cred, load_cred
import updater

PORT = int(os.environ.get('ERP_WEB_PORT', '8765'))
IDLE_SECS = 90
TYPES = ['全部'] + ALL_TYPES
ORIGINS = {f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}'}

state = {'live': None, 'status': '連線 ERP 中…（只讀，不會修改資料）', 'error': '', 'needcred': False,
         'connecting': False, 'update': '', 'last': time.time()}
lock = threading.Lock()

def norm_date(s):
    s = (s or '').strip()
    m = re.fullmatch(r'(\d{4})[/\-.]?(\d{1,2})[/\-.]?(\d{1,2})', s)
    return f"{m.group(1)}{int(m.group(2)):02d}{int(m.group(3)):02d}" if m else ''

def connect():
    with lock:
        if state['connecting'] or state['live']: return
        state.update(connecting=True, error='', needcred=False, status='連線 ERP 中…（只讀，不會修改資料）')
    try:
        state['live'] = Live(workers=4, on_status=lambda s: state.__setitem__('status', s))
        state['status'] = '已連線 ERP（即時資料）'
    except NeedCred:
        state.update(needcred=True, error='請先輸入自己的 ERP 帳號密碼')
    except LoginFailed as e:
        state.update(needcred=True, error=f'ERP 登入失敗：{e}（連續輸錯可能讓帳號被鎖，請小心輸入）')
    except Exception as e:
        state['error'] = f'連不上 ERP：{e}（請確認在公司內網或已連 VPN）'
    finally:
        state['connecting'] = False

def check_update():
    try:
        newer, v = updater.has_update()
        if newer: state['update'] = v
    except Exception: pass

def slim(r):
    return {'id': r['id'], 'ntype': r['ntype'], 'dt': r['dt'] or '', 'title': r['title']}

def args_of(qs):
    g = lambda k: (qs.get(k) or [''])[0].strip()
    lim = g('limit') or '300'
    return g('q'), (g('type') or '全部'), g('ex'), norm_date(g('d1')), norm_date(g('d2')), (0 if lim == '不限' else int(lim))

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _ok_host(self):   # 擋 DNS rebinding：只接受 localhost / 127.0.0.1
        return (self.headers.get('Host') or '').split(':')[0] in ('127.0.0.1', 'localhost')

    def _ok_origin(self):  # 擋其他網站偷送 POST（CSRF）
        o = self.headers.get('Origin')
        return o is None or o in ORIGINS

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra=()):
        if isinstance(body, (dict, list)): body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str): body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype); self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store'); self.send_header('X-Frame-Options', 'DENY')
        for k, v in extra: self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        if not self._ok_host(): return self._send(403, {'error': 'forbidden'})
        state['last'] = time.time()
        u = urlparse(self.path); qs = parse_qs(u.query); L = state['live']
        try:
            if u.path == '/':
                page = PAGE.replace('__TYPES__', json.dumps(TYPES, ensure_ascii=False)).replace('__VER__', updater.APP_VERSION)
                return self._send(200, page, 'text/html; charset=utf-8')
            if u.path == '/api/status':
                user = ''
                if state['needcred']:
                    try: user = load_cred()[0]
                    except Exception: pass
                return self._send(200, {'ready': L is not None, 'status': state['status'], 'error': state['error'],
                                        'needcred': state['needcred'], 'user': user, 'update': state['update'],
                                        'zip': updater.ZIP_URL})
            if not L: return self._send(503, {'error': state['error'] or '尚未連線 ERP'})
            if u.path == '/api/search':
                q, ty, ex, d1, d2, lim = args_of(qs)
                if not q and not (d1 or d2): return self._send(400, {'error': '請輸入關鍵字或日期區間'})
                t0 = time.time(); rows, more = L.search(q, ty, ex, d1, d2, lim)
                return self._send(200, {'rows': [slim(r) for r in rows], 'more': list(more), 'secs': round(time.time() - t0, 1)})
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
        state['last'] = time.time()
        p = urlparse(self.path).path
        if p == '/api/quit':
            self._send(200, {'ok': True}); threading.Thread(target=shutdown, daemon=True).start(); return
        if p == '/api/login':
            try:
                n = int(self.headers.get('Content-Length') or 0)
                j = json.loads(self.rfile.read(min(n, 4096)).decode('utf-8'))
                user, pw = str(j.get('user', '')).strip().upper(), str(j.get('pw', ''))
                if not user or not pw: return self._send(400, {'error': '請輸入帳號和密碼'})
                save_cred(user, pw); pw = None
            except Exception as e:
                return self._send(400, {'error': f'帳密格式錯誤：{e}'})
            threading.Thread(target=connect, daemon=True).start()
            return self._send(200, {'ok': True})
        self._send(404, {'error': 'not found'})

def shutdown():
    try:
        if state['live']: state['live'].close()
    finally:
        os._exit(0)

def watchdog():
    while True:
        time.sleep(10)
        if time.time() - state['last'] > IDLE_SECS: shutdown()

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
#login form{background:#fff;padding:20px 24px;border-radius:8px;width:340px;display:flex;flex-direction:column;gap:10px}
#login h3{margin:0}#lerr{color:#c0392b;font-size:13px}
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
 <button id="cred">ERP 帳密</button>
 <button id="quit" title="關閉查詢服務">結束</button>
</header>
<div id="upd"></div>
<div id="status">連線 ERP 中…</div>
<main>
 <div id="left"><table><thead><tr><th style="width:80px">類別</th><th style="width:100px">日期</th><th>標題</th></tr></thead><tbody id="rows"></tbody></table></div>
 <div id="right"><button id="back" hidden>← 上一筆</button><div id="me" class="muted">點左邊一筆看單據內容與關聯</div><div id="rels"></div></div>
</main>
<div id="login"><form>
 <h3>ERP 帳號密碼</h3>
 <div class="muted" style="font-size:13px">輸入自己登入 ERP 的帳密。會用 Windows 加密只存在這台電腦的你的帳號下。</div>
 <input id="lu" placeholder="帳號" autocomplete="username">
 <input id="lp" type="password" placeholder="密碼" autocomplete="current-password">
 <div id="lerr"></div>
 <div style="display:flex;gap:8px;justify-content:flex-end"><button type="button" id="lcancel">取消</button><button class="pri">登入</button></div>
</form></div>
<script>
const $=s=>document.querySelector(s), TYPES=__TYPES__;
TYPES.forEach(t=>$('#type').add(new Option(t,t)));
const say=s=>$('#status').textContent=s, esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let seq=0, hist=[];
function params(){return new URLSearchParams({q:$('#q').value,type:$('#type').value,ex:$('#ex').value,d1:$('#d1').value,d2:$('#d2').value,limit:$('#lim').value})}
async function api(u){const r=await fetch(u);const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
function showLogin(err,user){$('#lerr').textContent=err||'';if(user&&!$('#lu').value)$('#lu').value=user;$('#login').style.display='flex';($('#lu').value?$('#lp'):$('#lu')).focus()}
async function poll(){try{const j=await api('/api/status');
 if(j.update){$('#upd').style.display='block';$('#upd').innerHTML=`有新版 v${esc(j.update)}：請開「ERP搜尋.exe」（視窗版）按上方「更新到 v${esc(j.update)}」自動更新，或<a href="${esc(j.zip)}">手動下載</a>。`}
 if(j.ready){$('#go').disabled=$('#xls').disabled=false;say('已連線 ERP（即時資料）。關鍵字可空白分隔多個（同時符合）；日期 20260101 或 2026/01/01');return}
 if(j.needcred){say(j.error);showLogin(j.error,j.user);return}
 if(j.error){say(j.error);return}
 say(j.status)}catch(e){say('查詢服務沒有回應（可能已結束，請重新開啟「ERP搜尋網頁版」）');return}setTimeout(poll,700)}
$('#login form').onsubmit=async e=>{e.preventDefault();const u=$('#lu').value.trim(),p=$('#lp').value;if(!u||!p){$('#lerr').textContent='請輸入帳號和密碼';return}
 try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user:u,pw:p})});const j=await r.json();if(!r.ok)throw new Error(j.error)}
 catch(err){$('#lerr').textContent=err.message;return}
 $('#lp').value='';$('#login').style.display='none';say('登入中…');setTimeout(poll,500)};
$('#lcancel').onclick=()=>$('#login').style.display='none';
$('#cred').onclick=()=>showLogin('');
async function search(){if($('#go').disabled)return;const my=++seq;say('查詢 ERP 中…');
 try{const j=await api('/api/search?'+params());if(my!==seq)return;
  $('#rows').innerHTML=j.rows.map(r=>`<tr class="r" data-id="${esc(r.id)}"><td class="t"><span class="tag">${esc(r.ntype)}</span></td><td class="dt">${esc(r.dt)}</td><td>${esc(r.title)}</td></tr>`).join('');
  let m=`找到 ${j.rows.length} 筆（${j.secs} 秒，即時 ERP）`;if(j.more.length)m+=`；${j.more.join('、')} 超過上限，只列最新（可加條件或調高上限／匯出）`;say(m)}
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
$('#rels').onclick=e=>{const a=e.target.closest('a');if(a){e.preventDefault();show(a.dataset.id)}};
$('#back').onclick=()=>{const id=hist.pop();$('#back').hidden=!hist.length;show(id,false)};
$('#go').onclick=search;
['#q','#d1','#d2','#ex'].forEach(s=>$(s).addEventListener('keydown',e=>{if(e.key==='Enter')search()}));
$('#clr').onclick=()=>{['#q','#d1','#d2','#ex'].forEach(s=>$(s).value='');$('#type').value='全部';$('#rows').innerHTML='';$('#me').className='muted';$('#me').textContent='點左邊一筆看單據內容與關聯';delete $('#me').dataset.id;$('#rels').innerHTML='';hist=[];$('#back').hidden=true;say('已清除');$('#q').focus()};
$('#xls').onclick=()=>{const p=params();if(!p.get('q').trim()&&!p.get('d1')&&!p.get('d2')){say('請先輸入搜尋條件');return}
 say('匯出中（查 ERP 全部符合資料，並展開 請購→採購→進貨→請款→付款）…完成後會出現在瀏覽器的下載');location.href='/api/export?'+p};
$('#quit').onclick=async()=>{try{await fetch('/api/quit',{method:'POST'})}catch(e){}say('查詢服務已結束，可以關閉這個分頁');$('#go').disabled=$('#xls').disabled=true};
setInterval(()=>fetch('/api/status').catch(()=>{}),30000);  // 心跳：分頁開著就不會自動結束
poll();
</script></body></html>'''

def main():
    url = f'http://127.0.0.1:{PORT}/'
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', PORT), H)
    except OSError:   # 已經開著：直接開瀏覽器到那個分頁
        webbrowser.open(url); return
    threading.Thread(target=connect, daemon=True).start()
    threading.Thread(target=check_update, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    if '--no-browser' not in sys.argv: webbrowser.open(url)
    srv.serve_forever()

if __name__ == '__main__':
    main()
