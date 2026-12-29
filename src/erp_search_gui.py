# -*- coding: utf-8 -*-
# ERP 搜尋 桌面程式（Tkinter）。2026-12-03 起改為「即時查 ERP」（erp_live.py，唯讀 SELECT），不再查本機 erp.db。
import os, sys, csv, re, time, threading, queue, traceback
import tkinter as tk
from tkinter import ttk, font, filedialog, messagebox
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from erp_live import Live, ALL_TYPES, export_xlsx
import updater
import gui_extras as gx
from erp_client import NeedCred, LoginFailed, save_cred, clear_cred, load_cred

TYPES = ['全部'] + ALL_TYPES
TAG_BG = {'請購': '#eaf1fd', '物料請購': '#eaf1fd', '採購': '#e8f6ea', '物料採購': '#e8f6ea', '採購變更': '#e8f6ea',
          '收驗': '#fff6dc', '採購入庫': '#fff6dc', '庫存異動': '#fff6dc', '請款': '#fdebe4', '付款': '#fdebe4', '資產取得': '#efeaf9', '資產卡': '#efeaf9'}   # 類別底色（與網頁版、手機版的色標一致）
LIMITS = ['100', '300', '1000', '不限']

def norm_date(s):
    """20260101 / 2026/1/1 / 2026-01-01 → '20260101'；空白或無法辨識回傳 ''。"""
    s = (s or '').strip()
    m = re.fullmatch(r'(\d{4})[/\-.]?(\d{1,2})[/\-.]?(\d{1,2})', s)
    return f"{m.group(1)}{int(m.group(2)):02d}{int(m.group(3)):02d}" if m else ''

def _neg(dt):   # 日期字串由新到舊排序用的鍵（空日期排最後）
    return tuple(-ord(c) for c in dt) + (1,) if dt else (2,)

class App:
    def __init__(self, root):
        self.root = root
        root.title(f'ERP 搜尋（即時・唯讀） v{updater.APP_VERSION}')
        root.geometry('1100x680')
        try:
            for n in ('TkDefaultFont', 'TkTextFont'):
                font.nametofont(n).configure(family='Microsoft JhengHei UI', size=11)
        except Exception: pass

        top = tk.Frame(root); top.pack(fill='x', padx=10, pady=(8, 2))
        tk.Label(top, text='關鍵字').pack(side='left')
        self.recent = gx.Store('recent', 12); self.watchs = gx.Store('watch', 30)
        self.q = ttk.Combobox(top, width=42, values=self.recent.load()); self.q.pack(side='left', padx=6); self.q.focus()
        self.q.bind('<<ComboboxSelected>>', lambda e: self.root.after(50, self.search))
        self.ty = ttk.Combobox(top, values=TYPES, width=8, state='readonly'); self.ty.set('全部'); self.ty.pack(side='left', padx=4)
        self.btn = tk.Button(top, text='搜尋', command=self.search, width=8, state='disabled'); self.btn.pack(side='left', padx=4)
        tk.Button(top, text='清除', command=self.clear, width=6).pack(side='left', padx=2)
        tk.Button(top, text='匯出 Excel', command=self.export).pack(side='left', padx=8)
        tk.Button(top, text='ERP 帳密', command=lambda: self.ask_cred('')).pack(side='left', padx=2)
        self.upd = tk.Button(top, text='檢查更新', command=lambda: self.check_update(True)); self.upd.pack(side='left', padx=2)

        acts = tk.Frame(root); acts.pack(fill='x', padx=10, pady=(0, 4))
        self.b_pend = tk.Button(acts, text='未結清單', command=self.pending, state='disabled'); self.b_pend.pack(side='left', padx=(0, 6))
        self.b_dup = tk.Button(acts, text='重複發票', command=self.dups, state='disabled'); self.b_dup.pack(side='left', padx=6)
        self.b_watch = tk.Button(acts, text='追蹤名單', command=self.watchlist, state='disabled'); self.b_watch.pack(side='left', padx=6)
        tk.Label(acts, text='未結清單／重複發票依目前的關鍵字與日期條件', fg='#888').pack(side='left', padx=10)

        bar = tk.Frame(root); bar.pack(fill='x', padx=10, pady=(0, 6))
        tk.Label(bar, text='日期').pack(side='left')
        self.d1 = tk.Entry(bar, width=11); self.d1.pack(side='left', padx=(6, 2))
        tk.Label(bar, text='～').pack(side='left')
        self.d2 = tk.Entry(bar, width=11); self.d2.pack(side='left', padx=(2, 10))
        tk.Label(bar, text='排除').pack(side='left')
        self.ex = tk.Entry(bar, width=18); self.ex.pack(side='left', padx=(6, 10))
        tk.Label(bar, text='每類最多').pack(side='left')
        self.lim = ttk.Combobox(bar, values=LIMITS, width=6, state='readonly'); self.lim.set('300'); self.lim.pack(side='left', padx=4)
        self.status = tk.Label(bar, text='', fg='#666', anchor='w'); self.status.pack(side='left', padx=10, fill='x', expand=True)
        for w in (self.q, self.d1, self.d2, self.ex): w.bind('<Return>', lambda e: self.search())

        pan = tk.PanedWindow(root, sashwidth=6); pan.pack(fill='both', expand=True, padx=10, pady=(0, 10))
        left = tk.Frame(pan)
        cols = ('類別', '日期', '標題')
        self.tree = ttk.Treeview(left, columns=cols, show='headings', height=20)
        for c, w in zip(cols, (70, 90, 600)):
            self.tree.heading(c, text=c, command=lambda c=c: self.sort_by(c)); self.tree.column(c, width=w, anchor='w')
        self.sort_col, self.sort_rev = None, False
        self.tree.column('類別', anchor='center')
        sb = ttk.Scrollbar(left, orient='vertical', command=self.tree.yview); self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True); sb.pack(side='right', fill='y')
        for t, c in TAG_BG.items(): self.tree.tag_configure('t' + t, background=c)
        self.tree.bind('<<TreeviewSelect>>', self.on_pick)
        pan.add(left, stretch='always', width=680)

        right = tk.Frame(pan)
        tk.Label(right, text='單據內容', anchor='w').pack(fill='x')
        self.tl = tk.Label(right, text='', anchor='w', justify='left', wraplength=400, fg='#1a4fa8', font=('Microsoft JhengHei UI', 10, 'bold')); self.tl.pack(fill='x')
        ab = tk.Frame(right); ab.pack(fill='x', pady=(2, 4))
        self.b_cp = tk.Button(ab, text='複製關聯', command=lambda: self.copy_rel(False), state='disabled'); self.b_cp.pack(side='left', padx=(0, 4))
        self.b_cps = tk.Button(ab, text='複製短版', command=lambda: self.copy_rel(True), state='disabled'); self.b_cps.pack(side='left', padx=4)
        self.b_wt = tk.Button(ab, text='加入追蹤', command=self.toggle_watch, state='disabled'); self.b_wt.pack(side='left', padx=4)
        self.b_ph = tk.Button(ab, text='歷史單價', command=self.price, state='disabled'); self.b_ph.pack(side='left', padx=4)
        self.detail = tk.Text(right, height=13, wrap='word', bg='#faf9f6'); self.detail.pack(fill='both', expand=False)
        tk.Label(right, text='關聯（雙擊可跳）', anchor='w').pack(fill='x', pady=(6, 0))
        self.neigh = tk.Listbox(right); self.neigh.pack(fill='both', expand=True)
        self.neigh.bind('<Double-Button-1>', self.on_neigh)
        pan.add(right, stretch='always', width=400)

        self.rows = {}         # tree item -> record
        self.neigh_ids = []    # listbox index -> id
        self.live = None
        self.cur = None        # 目前顯示的單據 (me, rels)
        self.last = None       # (搜尋條件 key, 結果 rows)：未結清單重用，不重查
        self.jobs = queue.Queue()
        self.busy = False
        self.seq = 0           # 只顯示最後一次請求的結果
        self.dstash, self.dhead = {}, {'done': True}   # 看過的單據（只用來先顯示，一定會再問 ERP）；換帳號就清掉
        root.protocol('WM_DELETE_WINDOW', self.quit)
        self.say('連線 ERP 中…（只讀，不會修改資料）')
        threading.Thread(target=self._connect, daemon=True).start()
        root.after(100, self._poll)
        if updater.last_update_failed():
            root.after(500, lambda: messagebox.showwarning('更新', '上次自動更新沒有完成（檔案可能被占用）。\n請關閉所有 ERP 搜尋視窗後再按「檢查更新」，或手動下載：\n' + updater.ZIP_URL))
        root.after(1500, lambda: self.check_update(False))

    # ---------- 背景執行（Tk 只能在主執行緒更新畫面）
    def say(self, s): self.status.config(text=s)
    def _connect(self):
        try:
            self.dstash.clear(); self.live = Live(workers=4, on_status=lambda s: self.jobs.put(('status', s)))
            self.jobs.put(('ready', None))
        except NeedCred:
            self.jobs.put(('needcred', ''))
        except LoginFailed as e:
            self.jobs.put(('needcred', f'ERP 登入失敗：{e}'))
        except Exception as e:
            self.jobs.put(('status', f'連不上 ERP：{e}（請確認在公司內網或已連 VPN）'))

    # ---------- 自動更新（GitHub）
    def check_update(self, manual):
        def run():
            try: self.jobs.put(('update', (manual,) + updater.has_update()))
            except Exception as e:
                if manual: self.jobs.put(('update_err', f'檢查更新失敗：{e}（需能連到 github.com）'))
        threading.Thread(target=run, daemon=True).start()
        if manual: self.say('檢查更新中…')
    def _on_update(self, manual, newer, ver):
        if not newer:
            self.upd.config(text='檢查更新', bg=self.root.cget('bg'))
            if manual: messagebox.showinfo('檢查更新', f'目前已是最新版 v{updater.APP_VERSION}。')
            return
        self.upd.config(text=f'更新到 v{ver}', bg='#ffd966', command=lambda: self.do_update(ver))
        if manual: self.do_update(ver)
        else: self.say(f'有新版 v{ver}（目前 v{updater.APP_VERSION}），按上方「更新到 v{ver}」安裝。')
    def do_update(self, ver):
        ok, why = updater.can_self_update()
        if not ok: messagebox.showwarning('更新', why); return
        if not messagebox.askyesno('更新', f'要更新到 v{ver} 嗎？\n\n會下載新版（約 50 MB），完成後程式自動關閉、更新、再重新開啟。\nERP 帳密會保留。'):
            return
        self.upd.config(state='disabled')
        def run():
            try:
                updater.download_and_install(lambda s: self.jobs.put(('status', s)))
                self.jobs.put(('update_go', None))
            except Exception as e:
                self.jobs.put(('update_err', f'更新失敗：{e}'))
        threading.Thread(target=run, daemon=True).start()

    def ask_cred(self, why):
        """輸入 ERP 帳密（加密存本機，只有自己這個 Windows 帳號能解開）。"""
        d = tk.Toplevel(self.root); d.title('ERP 帳號密碼'); d.resizable(False, False); d.transient(self.root); d.grab_set()
        f = tk.Frame(d, padx=16, pady=12); f.pack()
        if why: tk.Label(f, text=why, fg='#b00', wraplength=360, justify='left').grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 8))
        tk.Label(f, text='請輸入你自己的 ERP 帳號密碼（與登入 ERP 相同）。\n只會加密存在這台電腦、你的 Windows 帳號底下。\n連續輸錯可能導致 ERP 帳號被鎖，請小心輸入。',
                 justify='left', fg='#444').grid(row=1, column=0, columnspan=2, sticky='w', pady=(0, 8))
        tk.Label(f, text='帳號').grid(row=2, column=0, sticky='e'); u = tk.Entry(f, width=24); u.grid(row=2, column=1, pady=3)
        tk.Label(f, text='密碼').grid(row=3, column=0, sticky='e'); p = tk.Entry(f, width=24, show='●'); p.grid(row=3, column=1, pady=3)
        try: u.insert(0, load_cred()[0])
        except Exception: pass
        (p if u.get() else u).focus()
        def ok(e=None):
            if not u.get().strip() or not p.get(): return
            save_cred(u.get().strip().upper(), p.get()); d.destroy()
            if self.live:
                try: self.live.close()
                except Exception: pass
                self.live = None
            for b in (self.btn, self.b_pend, self.b_dup, self.b_watch): b.config(state='disabled')
            self.say('連線 ERP 中…（只讀，不會修改資料）')
            threading.Thread(target=self._connect, daemon=True).start()
        b = tk.Frame(f); b.grid(row=4, column=0, columnspan=2, pady=(10, 0))
        tk.Button(b, text='儲存並連線', width=12, command=ok).pack(side='left', padx=4)
        tk.Button(b, text='取消', width=8, command=d.destroy).pack(side='left', padx=4)
        p.bind('<Return>', ok); u.bind('<Return>', lambda e: p.focus())
    def bg(self, kind, fn):
        self.seq += 1; my = self.seq
        def run():
            t0 = time.time()
            try: self.jobs.put((kind, (my, fn(), time.time() - t0)))
            except Exception as e: self.jobs.put(('status', f'查詢失敗：{e}'))
        threading.Thread(target=run, daemon=True).start()
    def _poll(self):
        try:
            while True:
                kind, v = self.jobs.get_nowait()
                if kind == 'status': self.say(v)
                elif kind == 'update': self._on_update(*v)
                elif kind == 'update_err': self.say(v); self.upd.config(state='normal')
                elif kind == 'update_go': self.say('安裝新版中，程式即將重新開啟…'); self.root.after(300, self.quit)
                elif kind == 'needcred':
                    self.say(v or '請先設定 ERP 帳號密碼'); self.ask_cred(v)
                elif kind == 'cb': v()
                elif kind == 'ready':
                    for b in (self.btn, self.b_pend, self.b_dup, self.b_watch): b.config(state='normal')
                    self.root.after(6000, lambda: self.check_watches(True))
                    self.say('已連線 ERP（即時資料）。關鍵字可空白分隔多個（同時符合）；日期 20260101 或 2026/01/01')
                elif kind == 'search' and v[0] == self.seq: self._show_search(*v[1:])
                elif kind == 'search_part' and v[0] == self.seq: self._search_part(*v[1:])
                elif kind == 'detail' and v[0] == self.seq: self._show_detail(*v[1:])
                elif kind == 'detail_err' and v[0] == self.seq: self._detail_err(*v[1:])
                elif kind == 'detail_head' and v[0] == self.seq and not self.dhead['done']: self._draw_detail(v[1], head=True)
                elif kind == 'export': self.say(v[1])
        except queue.Empty: pass
        self.root.after(100, self._poll)

    def args(self):
        return (self.q.get().strip(), self.ty.get(), self.ex.get().strip(), norm_date(self.d1.get()), norm_date(self.d2.get()))

    # ---------- 搜尋
    def search(self):
        if not self.live: return
        q, ty, ex, d1, d2 = self.args()
        if not q and not (d1 or d2): self.say('請輸入關鍵字或日期區間'); return
        lim = 0 if self.lim.get() == '不限' else int(self.lim.get())
        self.say('查詢 ERP 中…')
        if q:
            h = [q] + [x for x in self.recent.load() if x != q]; self.recent.save(h); self.q.config(values=h[:12])
        key = (q, ty, ex, d1, d2, lim)
        self.parts = []; my = self.seq + 1; t0 = time.time()
        def on_part(t, rows, over, bad): self.jobs.put(('search_part', (my, t, rows, t0)))   # 每一類查完先顯示
        def job():
            res = self.live.search(q, ty, ex, d1, d2, lim, on_part=on_part); self.last = (key, res[0]); return res
        self.bg('search', job)
    def _search_part(self, t, rows, t0):
        self.parts.append((ALL_TYPES.index(t) if t in ALL_TYPES else 99, rows))
        allr = [r for _, rs in sorted(self.parts, key=lambda p: p[0]) for r in rs]
        allr = [x[0] for x in sorted(((r, i) for i, r in enumerate(allr)), key=lambda x: (_neg(x[0]['dt'] or ''), x[1]))]
        self._fill(allr)
        self.say(f'已查到 {len(allr)} 筆（{time.time() - t0:.1f} 秒），其他類別還在查…')
    def _fill(self, rows):
        self.tree.delete(*self.tree.get_children()); self.rows.clear()
        for r in rows:
            it = self.tree.insert('', 'end', values=(r['ntype'], r['dt'] or '', r['title']), tags=('t' + r['ntype'],)); self.rows[it] = r
        if self.sort_col: self.sort_by(self.sort_col, toggle=False)
    def _show_search(self, res, secs):
        rows, more = res
        self._fill(rows)
        msg = f'找到 {len(rows)} 筆（{secs:.1f} 秒，即時 ERP）'
        if more: msg += f"；{'、'.join(more)} 超過上限，只列最新（可加條件或調高上限／匯出）"
        err = getattr(self.live, 'last_errors', {}) or {}
        if err: msg += f"；{'、'.join(err)} 這次查詢失敗已略過，其他類別結果正常（可再按一次搜尋）"
        note = getattr(self.live, 'notice', '')
        if note: msg += '；⚠ ' + note
        self.say(msg)

    def sort_by(self, col, toggle=True):
        """點欄標題排序，再點一次反向（2026-12-21）。空值一律排最後。"""
        if toggle:
            self.sort_rev = (not self.sort_rev) if self.sort_col == col else False
            self.sort_col = col
        i = ('類別', '日期', '標題').index(col)
        items = [(self.tree.set(k, col), k) for k in self.tree.get_children('')]
        full = [x for x in items if x[0]]; empty = [x for x in items if not x[0]]
        full.sort(key=lambda x: x[0], reverse=self.sort_rev)
        for n, (_, k) in enumerate(full + empty): self.tree.move(k, '', n)
        for c in ('類別', '日期', '標題'):
            self.tree.heading(c, text=c + (('  ▼' if self.sort_rev else '  ▲') if c == self.sort_col else ''))


    def clear(self):
        for w in (self.q, self.d1, self.d2, self.ex): w.delete(0, 'end')
        self.ty.set('全部'); self.tree.delete(*self.tree.get_children()); self.rows.clear()
        self.detail.delete('1.0', 'end'); self.neigh.delete(0, 'end'); self.cur = None; self.tl.config(text=''); self.set_act_state()
        self.say('已清除'); self.q.focus()

    def export(self):
        """匯出目前條件的全部符合資料（不受顯示上限），含單據內容欄位。"""
        if not self.live: return
        q, ty, ex, d1, d2 = self.args()
        if not q and not (d1 or d2): self.say('請先輸入搜尋條件'); return
        path = filedialog.asksaveasfilename(defaultextension='.xlsx', filetypes=[('Excel 活頁簿', '*.xlsx')],
                                            initialfile=f"ERP搜尋_{'_'.join(q.split()) or '日期'}.xlsx")
        if not path: return
        self.say('匯出中（查 ERP 全部符合資料，並展開 請購→採購→進貨→請款→付款）…')
        def job():
            rows, _ = self.live.search(q, ty, ex, d1, d2, 0)
            nc, nr = export_xlsx(path, self.live, rows)
            try: os.startfile(path)
            except Exception: pass
            return f'已匯出：請採進請款 {nc} 組、搜尋結果 {nr} 筆 → {path}'
        def run():
            try: self.jobs.put(('export', (0, job())))
            except Exception as e: self.jobs.put(('status', f'匯出失敗：{e}'))
        threading.Thread(target=run, daemon=True).start()

    # ---------- 單據內容＋關聯
    def show_node(self, nid):
        """每次都問 ERP。看過的單據先立刻顯示上次內容（標「更新中」），ERP 回來後換成最新並標出變動；失敗時標明是幾點的舊資料。"""
        if not self.live or not nid: return
        self.seq += 1; my = self.seq
        old = self.dstash.get(nid)
        if old: self._draw_detail(old[1], banner=f'（更新中…先顯示 {time.strftime("%H:%M:%S", time.localtime(old[0]))} 的內容）')
        else:
            self.detail.delete('1.0', 'end'); self.neigh.delete(0, 'end'); self.neigh_ids = []; self.detail.insert('end', '查詢 ERP 中…')
        self.dhead = {'my': my, 'done': False}; st = self.dhead
        def full():
            t0 = time.time()
            try: self.jobs.put(('detail', (my, self.live.detail(nid), time.time() - t0, nid)))
            except Exception as e: self.jobs.put(('detail_err', (my, nid, str(e))))
        def head():   # 先顯示單據本身，關聯接著補
            try:
                r = self.live.detail(nid, head=True)
                if r[0] and not st['done']: self.jobs.put(('detail_head', (my, r)))
            except Exception: pass
        threading.Thread(target=full, daemon=True).start()
        if not old: threading.Thread(target=head, daemon=True).start()
    def _draw_detail(self, res, banner='', warn=False, prev=None, head=False):
        me, rels = res
        pm = prev[0]['meta'] if prev else None; pids = {x['id'] for _, _, x in prev[1]} if prev else None
        self.detail.delete('1.0', 'end'); self.neigh.delete(0, 'end'); self.neigh_ids = []
        self.cur = (me, rels); self.tl.config(text='' if head else gx.timeline_text([me] + [x for _, _, x in rels])); self.set_act_state()
        if banner: self.detail.insert('end', banner + '\n\n')
        self.detail.insert('end', f"{me['title']}    [{me['dt']}]\n\n")
        for k, v in me['meta'].items():
            if not v: continue
            tag = ''
            if pm is not None:
                if k not in pm: tag = '　【新增】'
                elif pm[k] != v: tag = f"　【已變更，原：{pm[k] or '空白'}】"
            self.detail.insert('end', f"  {k}：{v}{tag}\n")
        if head: self.neigh.insert('end', '關聯查詢中…')
        for arrow, rel, x in rels:
            self.neigh.insert('end', ('【新】' if pids is not None and x['id'] not in pids else '') + f"{arrow} {rel}：{x['title']}" + (f"  [{x['dt']}]" if x['dt'] else ''))
            self.neigh_ids.append(x['id'])
    def _show_detail(self, res, secs, nid):
        self.dhead['done'] = True
        me, rels = res
        old = self.dstash.pop(nid, None)
        if not me:
            self.detail.delete('1.0', 'end'); self.neigh.delete(0, 'end'); self.neigh_ids = []
            self.detail.insert('end', '查無此單據（可能已作廢）'); self.cur = None; self.tl.config(text=''); self.set_act_state(); return
        self._draw_detail(res, prev=old[1] if old else None)
        self.dstash[nid] = (time.time(), res)
        while len(self.dstash) > 60: self.dstash.pop(next(iter(self.dstash)))
        self.say(f'單據內容與關聯 {len(rels)} 筆（{secs:.1f} 秒，即時 ERP）')
    def _detail_err(self, nid, msg):
        self.dhead['done'] = True
        old = self.dstash.get(nid)
        if old:
            self._draw_detail(old[1], banner=f'⚠ 更新失敗（{msg}）。目前顯示的是 {time.strftime("%H:%M:%S", time.localtime(old[0]))} 的舊資料，不是最新')
            self.say('單據更新失敗，顯示的是舊資料')
        else: self.say(f'查詢失敗：{msg}')

    def on_pick(self, e):
        sel = self.tree.selection()
        if sel: self.show_node(self.rows.get(sel[0], {}).get('id'))
    def on_neigh(self, e):
        i = self.neigh.curselection()
        if i: self.show_node(self.neigh_ids[i[0]])


    # ---------- v1.15 新功能（與網頁版、手機版同步）：複製關聯／短版、追蹤名單、歷史單價、未結清單、重複發票
    def set_act_state(self):
        on = 'normal' if self.cur else 'disabled'
        for b in (self.b_cp, self.b_cps, self.b_wt): b.config(state=on)
        me = self.cur[0] if self.cur else None
        self.b_ph.config(state='normal' if me and me['meta'].get('料號') else 'disabled')
        if me: self.b_wt.config(text='取消追蹤' if any(w['id'] == me['id'] for w in self.watchs.load()) else '加入追蹤')

    def copy_rel(self, short):
        if not self.cur: return
        me, rels = self.cur
        if short: t = ' '.join(me['title'].split(' ')[:3]) + '\n' + gx.short_text([me] + [x for _, _, x in rels])
        else: t = '\n'.join([f"{me['title']} [{me['dt']}]"] + [f"{a} {r}：{x['title']}" + (f" [{x['dt']}]" if x['dt'] else '') for a, r, x in rels])
        self.root.clipboard_clear(); self.root.clipboard_append(t); self.say('已複製，可貼到 LINE 或信件')

    def toggle_watch(self):
        if not self.cur: return
        me, rels = self.cur; a = self.watchs.load()
        if any(w['id'] == me['id'] for w in a): self.watchs.save([w for w in a if w['id'] != me['id']]); self.say('已取消追蹤')
        else:
            ids = [x['id'] for _, _, x in rels]
            self.watchs.save([{'id': me['id'], 'title': me['title'], 'rels': ids, 'seen': list(ids), 'added': int(time.time())}] + a); self.say('已加入追蹤名單，之後有新連線會告知')
        self.set_act_state()

    def check_watches(self, silent):
        """背景查追蹤名單（最多 20 筆）：有沒有新連上的關聯。silent＝開啟時自動查，只在狀態列提示。"""
        if not self.live or getattr(self, '_wbusy', False): return
        a = self.watchs.load()
        if not a: return
        self._wbusy = True
        def run():
            n = fail = 0
            for w in a[:20]:
                try:
                    me, rels = self.live.detail(w['id'])
                    if not me: continue
                    w['newRels'] = [{'arrow': ar, 'rel': rl, 'id': x['id'], 'title': x['title']} for ar, rl, x in rels if x['id'] not in w['seen']]
                    w['rels'] = [x['id'] for _, _, x in rels]; w['title'] = me['title']; n += 1 if w['newRels'] else 0
                except Exception: fail += 1
            self.watchs.save(a); self._wbusy = False
            def done():
                self.b_watch.config(text=f'追蹤名單（{n} 筆有新連線）' if n else '追蹤名單')
                if n and silent: self.say(f'🔔 追蹤名單有 {n} 筆單據有新連線，按「追蹤名單」看')
                elif fail and silent: self.say(f'追蹤名單有 {fail} 筆這次沒查成功，之後再查')
            self.jobs.put(('cb', done))
        threading.Thread(target=run, daemon=True).start()

    def watchlist(self):
        if not self.live: return
        self.say('檢查追蹤名單中…')
        a = self.watchs.load()
        if not a: self.say('還沒有追蹤的單據（在單據內容按「加入追蹤」）'); return
        def run():
            n = 0
            for w in a[:20]:
                try:
                    me, rels = self.live.detail(w['id'])
                    if not me: continue
                    w['newRels'] = [{'arrow': ar, 'rel': rl, 'id': x['id'], 'title': x['title']} for ar, rl, x in rels if x['id'] not in w['seen']]
                    w['rels'] = [x['id'] for _, _, x in rels]; w['title'] = me['title']; n += 1 if w['newRels'] else 0
                except Exception: pass
            self.watchs.save(a)
            self.jobs.put(('cb', lambda: self._watch_panel(a, n)))
        threading.Thread(target=run, daemon=True).start()
    def _watch_panel(self, a, n):
        self.b_watch.config(text=f'追蹤名單（{n} 筆有新連線）' if n else '追蹤名單')
        win, tv = self.panel('追蹤名單', '雙擊一筆看內容並標為已讀。🔔＝有新連上的關聯（例如請購多了採購、驗收、請款）。只在開啟程式或按這裡時檢查。',
                             [('狀態', 130), ('標題', 560)], 'tw')
        for w in a:
            nw = w.get('newRels') or []
            iid = tv.insert('', 'end', values=('🔔 有新連線' if nw else '無變化', w['title']), tags=('new',) if nw else ())
            tv.pl[iid] = w['id']
            for r in nw: tv.insert(iid, 'end', values=('新', f"{r['arrow']} {r['rel']}：{r['title']}")); tv.pl[tv.get_children(iid)[-1]] = r['id']
            if nw: tv.item(iid, open=True)
        tv.tag_configure('new', foreground='#b42318')
        def open_(e):
            i = tv.selection()
            if not i: return
            wid = tv.pl.get(i[0]); par = tv.parent(i[0])
            root_id = tv.pl.get(par) if par else wid
            ws = self.watchs.load()
            for w in ws:
                if w['id'] == root_id: w['seen'] = list(w.get('rels', w['seen'])); w['newRels'] = []
            self.watchs.save(ws); self.show_node(wid)
        tv.bind('<Double-Button-1>', open_)
        self.say(f'{n} 筆有新連線' if n else '追蹤名單沒有新連線')

    def panel(self, title, note, cols, kind):
        """開一個結果視窗（Treeview）。回傳 (視窗, Treeview)；雙擊列的處理由呼叫端綁定。"""
        win = tk.Toplevel(self.root); win.title(title); win.geometry('900x560'); win.transient(self.root)
        tk.Label(win, text=note, anchor='w', justify='left', wraplength=860, fg='#555').pack(fill='x', padx=10, pady=(8, 4))
        bar = tk.Frame(win); bar.pack(fill='x', padx=10); win.bar = bar
        fr = tk.Frame(win); fr.pack(fill='both', expand=True, padx=10, pady=8)
        tv = ttk.Treeview(fr, columns=[c for c, _ in cols], show='headings' if kind != 'tw' else 'tree headings')
        for c, w in cols: tv.heading(c, text=c); tv.column(c, width=w, anchor='w')
        if kind == 'tw': tv.column('#0', width=0, stretch=False)
        sb = ttk.Scrollbar(fr, orient='vertical', command=tv.yview); tv.configure(yscrollcommand=sb.set)
        tv.pack(side='left', fill='both', expand=True); sb.pack(side='right', fill='y')
        tv.pl = {}
        return win, tv

    def price(self):
        if not self.cur: return
        item = self.cur[0]['meta'].get('料號', '')
        if not item: return
        self.say('查歷史單價中…')
        def run():
            try: rows = self.live.price_history(item)
            except Exception as e: self.jobs.put(('status', f'查詢失敗：{e}')); return
            self.jobs.put(('cb', lambda: self._price_panel(item, rows)))
        threading.Thread(target=run, daemon=True).start()
    def _price_panel(self, item, rows):
        fm = lambda n: f'{n:,.2f}'.rstrip('0').rstrip('.')
        win, tv = self.panel(f'料號 {item} 歷次採購', '單價＝金額÷數量（推算，可能含稅，未區分幣別，僅供參考）。綠＝最低、紅＝最高。雙擊一筆在主視窗看該單。' + ('　⚠ 只列最近 60 筆。' if len(rows) >= 60 else ''),
                             [('日期', 100), ('廠商', 300), ('數量', 90), ('金額', 120), ('單價', 100)], 'p')
        sm = gx.price_summary(rows)
        if sm: tk.Label(win, text=sm, anchor='w', justify='left', fg='#1a4fa8').pack(fill='x', padx=10, before=win.bar)
        us = [r['unit'] for r in rows if r['unit'] > 0]; lo, hi = (min(us), max(us)) if us else (0, 0)
        if len(us) > 1:      # 走勢圖（左舊→右新）
            cv = tk.Canvas(win, height=56, bg='#faf9f6', highlightthickness=0); cv.pack(fill='x', padx=10, before=win.bar)
            vals = list(reversed(us)); w, h = 860, 56; r_ = (hi - lo) or 1
            pts = [(8 + i * (w - 16) / (len(vals) - 1), h - 8 - (v - lo) / r_ * (h - 16)) for i, v in enumerate(vals)]
            cv.create_line(*[c for p in pts for c in p], fill='#1a4fa8', width=2); cv.create_oval(pts[-1][0] - 4, pts[-1][1] - 4, pts[-1][0] + 4, pts[-1][1] + 4, fill='#1a4fa8')
            tk.Label(win, text='走勢：左舊 → 右新', fg='#888', anchor='w').pack(fill='x', padx=10, before=win.bar)
        tv.tag_configure('lo', foreground='#1d6b34'); tv.tag_configure('hi', foreground='#b42318')
        for r in rows:
            tag = ('lo',) if len(us) > 1 and r['unit'] == lo else ('hi',) if len(us) > 1 and r['unit'] == hi else ()
            iid = tv.insert('', 'end', values=(r['dt'], r['vendor'] or r['code'], fm(r['qty']), fm(r['amt']), fm(r['unit'])), tags=tag); tv.pl[iid] = r['id']
        tv.bind('<Double-Button-1>', lambda e: tv.selection() and self.show_node(tv.pl.get(tv.selection()[0])))
        self.say(f'歷次採購 {len(rows)} 筆')

    def pending(self):
        if not self.live: return
        q, ty, ex, d1, d2 = self.args()
        if not q and not (d1 or d2): self.say('請先輸入關鍵字或日期區間，再按「未結清單」'); return
        lim = 0 if self.lim.get() == '不限' else int(self.lim.get())
        key = (q, ty, ex, d1, d2, lim); last = self.last
        same = bool(last and last[0] == key and (lim == 0 or lim >= 300))
        self.say('展開請購→採購→驗收→請款中…' + ('（用剛才的搜尋結果）' if same else '（條件有變或上限較小，需重新搜尋）'))
        def run():
            t0 = time.time()
            try:
                rows = last[1] if same else self.live.search(q, ty, ex, d1, d2, 300)[0]
                g = self.live.pending_lists(rows[:300]); errs = list(getattr(self.live, 'last_errors', {}) or {})
            except Exception as e: self.jobs.put(('status', f'查詢失敗：{e}')); return
            self.jobs.put(('cb', lambda: self._pending_panel(g, min(len(rows), 300), time.time() - t0, errs)))
        threading.Thread(target=run, daemon=True).start()
    def _pending_panel(self, g, n, secs, errs):
        KD = {'未採購': '請購日期', '未驗收': '採購日期', '未請款': '進貨日期'}
        win = tk.Toplevel(self.root); win.title('未結清單'); win.geometry('980x600'); win.transient(self.root)
        tk.Label(win, text=f'看了 {n} 筆搜尋結果。依搜尋結果推算，不是 ERP 的結案狀態。「卡 N 天」＝從上一關的日期算到今天，由久到近排序。雙擊一筆搜尋該單。',
                 anchor='w', justify='left', wraplength=940, fg='#555').pack(fill='x', padx=10, pady=(8, 2))
        if errs: tk.Label(win, text=f"⚠ {'、'.join(errs)} 沒有查完，這份清單可能不完整，可稍後再按一次", fg='#b42318', anchor='w').pack(fill='x', padx=10)
        old = tk.BooleanVar(value=False)
        top = tk.Frame(win); top.pack(fill='x', padx=10); tk.Checkbutton(top, text='顯示超過 1 年的', variable=old, command=lambda: fill()).pack(side='left')
        nb = ttk.Notebook(win); nb.pack(fill='both', expand=True, padx=10, pady=8)
        cols = [('卡幾天', 70), ('日期', 90), ('單號', 150), ('品名', 280), ('廠商', 200), ('金額', 90)]
        tvs = {}; pend_no = {}
        for k in g:
            fr = tk.Frame(nb); nb.add(fr, text=k)
            tv = ttk.Treeview(fr, columns=[c for c, _ in cols], show='headings')
            for c, w in cols: tv.heading(c, text=c); tv.column(c, width=w, anchor='w')
            sb = ttk.Scrollbar(fr, orient='vertical', command=tv.yview); tv.configure(yscrollcommand=sb.set)
            tv.pack(side='left', fill='both', expand=True); sb.pack(side='right', fill='y'); tvs[k] = (tv, fr)
            tv.tag_configure('old', foreground='#b42318')
            tv.bind('<Double-Button-1>', lambda e, tv=tv: self._pend_open(tv, pend_no))
        def fill():
            hid = 0
            for k, v in g.items():
                tv, _ = tvs[k]; tv.delete(*tv.get_children())
                rs = sorted(((gx.days_since(r[KD[k]]), r) for r in v), key=lambda x: -(x[0] if x[0] is not None else -1))
                sh = [x for x in rs if old.get() or x[0] is None or x[0] <= 365][:200]; hid += len(rs) - len(sh)
                for d, r in sh:
                    no = r['採購單號'] or r['請購單號']
                    iid = tv.insert('', 'end', values=('?' if d is None else f'{d} 天', r['採購日期'] or r['請購日期'], no, r['品名'], r['廠商'], r['採購金額'] or ''), tags=('old',) if d and d > 180 else ())
                    pend_no[iid] = re.sub(r'-\d+$', '', no)
                nb.tab(tvs[k][1], text=f'{k}（{len(sh)}' + (f'／{len(rs)}' if len(sh) < len(rs) else '') + '）')
        fill()
        self.say(f'未結清單完成（{secs:.1f} 秒）')
    def _pend_open(self, tv, pend_no):
        i = tv.selection()
        if not i: return
        self.q.set(pend_no.get(i[0], '')); self.ty.set('全部'); self.search(); self.root.lift()

    def dups(self):
        if not self.live: return
        d1, d2 = norm_date(self.d1.get()), norm_date(self.d2.get())
        self.say('檢查重複發票中…（約需數秒）')
        def run():
            try: g = self.live.dup_invoices(d1, d2, 60)
            except Exception as e: self.jobs.put(('status', f'查詢失敗：{e}')); return
            self.jobs.put(('cb', lambda: self._dup_panel(g, d1, d2)))
        threading.Thread(target=run, daemon=True).start()
    def _dup_panel(self, g, d1, d2):
        win, tv = self.panel('重複發票檢查', f"{'日期區間' if d1 or d2 else '全部期間'}內，同一個發票號碼出現在 2 張以上有效請款單。分批請款可能正常；紅字＝其中有金額相同，優先確認，且排最前面。雙擊請款單在主視窗看。" + ('　⚠ 只列前 60 組。' if len(g) >= 60 else ''),
                             [('發票／請款單', 700), ('日期', 100)], 'tw')
        only = tk.BooleanVar(value=False)
        tk.Checkbutton(win.bar, text='只看金額相同', variable=only, command=lambda: fill()).pack(side='left')
        tv.tag_configure('same', foreground='#b42318')
        def fill():
            tv.delete(*tv.get_children()); tv.pl.clear(); n = 0
            for x in g:
                if only.get() and not x['same']: continue
                n += 1
                iid = tv.insert('', 'end', values=(f"{x['inv']}（{x['n']} 張" + ('，有金額相同）' if x['same'] else '）'), ''), tags=('same',) if x['same'] else (), open=True)
                for r in x['rps']:
                    c = tv.insert(iid, 'end', values=(r['title'], r['dt'] or '')); tv.pl[c] = r['id']
            if not n: tv.insert('', 'end', values=('沒有發現重複發票', ''))
        fill()
        tv.bind('<Double-Button-1>', lambda e: tv.selection() and tv.pl.get(tv.selection()[0]) and self.show_node(tv.pl[tv.selection()[0]]))
        self.say(f'重複發票 {len(g)} 組')

    def quit(self):
        try:
            if self.live: self.live.close()
        finally: self.root.destroy()

def main():
    if '--web' in sys.argv:   # 網頁版（v1.4）：在本機開查詢服務，用瀏覽器操作
        import erp_search_web; erp_search_web.main(); return
    if '--selftest' in sys.argv:
        if getattr(sys, 'frozen', False):
            sys.stdout = open(os.path.join(os.environ.get('TEMP', '.'), 'erp_selftest.txt'), 'w', encoding='utf-8')
        L = Live(workers=1, cache=False); rows, _ = L.search('GP2026', '採購', limit=3); L.close()
        print('selftest ok, rows=', len(rows)); sys.stdout.flush(); return
    root = tk.Tk(); App(root); root.mainloop()

main()
