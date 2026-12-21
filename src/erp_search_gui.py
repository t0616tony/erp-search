# -*- coding: utf-8 -*-
# ERP 搜尋 桌面程式（Tkinter）。2026-12-03 起改為「即時查 ERP」（erp_live.py，唯讀 SELECT），不再查本機 erp.db。
import os, sys, csv, re, time, threading, queue, traceback
import tkinter as tk
from tkinter import ttk, font, filedialog, messagebox
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from erp_live import Live, ALL_TYPES, export_xlsx
import updater
from erp_client import NeedCred, LoginFailed, save_cred, clear_cred, load_cred

TYPES = ['全部'] + ALL_TYPES
LIMITS = ['100', '300', '1000', '不限']

def norm_date(s):
    """20260101 / 2026/1/1 / 2026-01-01 → '20260101'；空白或無法辨識回傳 ''。"""
    s = (s or '').strip()
    m = re.fullmatch(r'(\d{4})[/\-.]?(\d{1,2})[/\-.]?(\d{1,2})', s)
    return f"{m.group(1)}{int(m.group(2)):02d}{int(m.group(3)):02d}" if m else ''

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
        self.q = tk.Entry(top, width=44); self.q.pack(side='left', padx=6); self.q.focus()
        self.ty = ttk.Combobox(top, values=TYPES, width=8, state='readonly'); self.ty.set('全部'); self.ty.pack(side='left', padx=4)
        self.btn = tk.Button(top, text='搜尋', command=self.search, width=8, state='disabled'); self.btn.pack(side='left', padx=4)
        tk.Button(top, text='清除', command=self.clear, width=6).pack(side='left', padx=2)
        tk.Button(top, text='匯出 Excel', command=self.export).pack(side='left', padx=8)
        tk.Button(top, text='ERP 帳密', command=lambda: self.ask_cred('')).pack(side='left', padx=2)
        self.upd = tk.Button(top, text='檢查更新', command=lambda: self.check_update(True)); self.upd.pack(side='left', padx=2)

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
        self.tree.bind('<<TreeviewSelect>>', self.on_pick)
        pan.add(left, stretch='always', width=680)

        right = tk.Frame(pan)
        tk.Label(right, text='單據內容', anchor='w').pack(fill='x')
        self.detail = tk.Text(right, height=13, wrap='word', bg='#faf9f6'); self.detail.pack(fill='both', expand=False)
        tk.Label(right, text='關聯（雙擊可跳）', anchor='w').pack(fill='x', pady=(6, 0))
        self.neigh = tk.Listbox(right); self.neigh.pack(fill='both', expand=True)
        self.neigh.bind('<Double-Button-1>', self.on_neigh)
        pan.add(right, stretch='always', width=400)

        self.rows = {}         # tree item -> record
        self.neigh_ids = []    # listbox index -> id
        self.live = None
        self.jobs = queue.Queue()
        self.busy = False
        self.seq = 0           # 只顯示最後一次請求的結果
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
            self.live = Live(workers=4, on_status=lambda s: self.jobs.put(('status', s)))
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
            self.btn.config(state='disabled'); self.say('連線 ERP 中…（只讀，不會修改資料）')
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
                elif kind == 'ready':
                    self.btn.config(state='normal'); self.say('已連線 ERP（即時資料）。關鍵字可空白分隔多個（同時符合）；日期 20260101 或 2026/01/01')
                elif kind == 'search' and v[0] == self.seq: self._show_search(*v[1:])
                elif kind == 'detail' and v[0] == self.seq: self._show_detail(*v[1:])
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
        self.bg('search', lambda: self.live.search(q, ty, ex, d1, d2, lim))
    def _show_search(self, res, secs):
        rows, more = res
        self.tree.delete(*self.tree.get_children()); self.rows.clear()
        for r in rows:
            it = self.tree.insert('', 'end', values=(r['ntype'], r['dt'] or '', r['title'])); self.rows[it] = r
        if self.sort_col: self.sort_by(self.sort_col, toggle=False)
        msg = f'找到 {len(rows)} 筆（{secs:.1f} 秒，即時 ERP）'
        if more: msg += f"；{'、'.join(more)} 超過上限，只列最新（可加條件或調高上限／匯出）"
        err = getattr(self.live, 'last_errors', {}) or {}
        if err: msg += f"；{'、'.join(err)} 這次查詢失敗已略過，其他類別結果正常（可再按一次搜尋）"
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
        self.detail.delete('1.0', 'end'); self.neigh.delete(0, 'end')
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
        if not self.live or not nid: return
        self.detail.delete('1.0', 'end'); self.neigh.delete(0, 'end'); self.neigh_ids = []
        self.detail.insert('end', '查詢 ERP 中…')
        self.bg('detail', lambda: self.live.detail(nid))
    def _show_detail(self, res, secs):
        me, rels = res
        self.detail.delete('1.0', 'end'); self.neigh.delete(0, 'end'); self.neigh_ids = []
        if not me: self.detail.insert('end', '查無此單據（可能已作廢）'); return
        self.detail.insert('end', f"{me['title']}    [{me['dt']}]\n\n")
        for k, v in me['meta'].items():
            if v: self.detail.insert('end', f"  {k}：{v}\n")
        for arrow, rel, x in rels:
            self.neigh.insert('end', f"{arrow} {rel}：{x['title']}" + (f"  [{x['dt']}]" if x['dt'] else ''))
            self.neigh_ids.append(x['id'])
        self.say(f'單據內容與關聯 {len(rels)} 筆（{secs:.1f} 秒，即時 ERP）')

    def on_pick(self, e):
        sel = self.tree.selection()
        if sel: self.show_node(self.rows.get(sel[0], {}).get('id'))
    def on_neigh(self, e):
        i = self.neigh.curselection()
        if i: self.show_node(self.neigh_ids[i[0]])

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
