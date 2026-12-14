# -*- coding: utf-8 -*-
# 共用網頁主機（ERP搜尋.exe --web --server）的監看視窗＋右下角系統匣圖示（v1.6）。
#   - 開機登入後自動啟動：只在右下角顯示圖示，不跳視窗。
#   - 點圖示（左鍵）→ 打開監看視窗；右鍵 → 選單（監看視窗／開啟網頁／結束主機）。
#   - 監看視窗按 X、最小化或「縮小到右下角」→ 收回右下角，主機照常運作；只有「結束主機」才會真的關掉。
#   - 「踢出選取的人」：立刻登出（可選暫停該帳號 30 分鐘不能再登入）；「解除暫停」清掉全部暫停。
# 系統匣用 Windows 內建 Shell_NotifyIconW（ctypes），不需另外安裝套件。
import os, sys, time, socket, queue, threading, ctypes
from ctypes import wintypes as W

# ---------------------------------------------------------------- 系統匣圖示
WM_USER, WM_DESTROY, WM_COMMAND = 0x0400, 0x0002, 0x0111
WM_LBUTTONUP, WM_LBUTTONDBLCLK, WM_RBUTTONUP = 0x0202, 0x0203, 0x0205
NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETVERSION = 0, 1, 2, 4
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 0x10
TPM_RIGHTBUTTON, TPM_RETURNCMD, MF_STRING, MF_SEPARATOR = 0x2, 0x100, 0, 0x800
CB_MSG = WM_USER + 20

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

class WNDCLASSW(ctypes.Structure):
    _fields_ = [('style', W.UINT), ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int), ('cbWndExtra', ctypes.c_int),
                ('hInstance', W.HINSTANCE), ('hIcon', W.HICON), ('hCursor', W.HANDLE), ('hbrBackground', W.HBRUSH),
                ('lpszMenuName', W.LPCWSTR), ('lpszClassName', W.LPCWSTR)]

class GUID(ctypes.Structure):
    _fields_ = [('a', ctypes.c_ulong), ('b', ctypes.c_ushort), ('c', ctypes.c_ushort), ('d', ctypes.c_ubyte * 8)]

class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [('cbSize', W.DWORD), ('hWnd', W.HWND), ('uID', W.UINT), ('uFlags', W.UINT), ('uCallbackMessage', W.UINT),
                ('hIcon', W.HICON), ('szTip', W.WCHAR * 128), ('dwState', W.DWORD), ('dwStateMask', W.DWORD),
                ('szInfo', W.WCHAR * 256), ('uVersion', W.UINT), ('szInfoTitle', W.WCHAR * 64), ('dwInfoFlags', W.DWORD),
                ('guidItem', GUID), ('hBalloonIcon', W.HICON)]

class MSG(ctypes.Structure):
    _fields_ = [('hwnd', W.HWND), ('message', W.UINT), ('wParam', W.WPARAM), ('lParam', W.LPARAM),
                ('time', W.DWORD), ('pt', W.POINT)]

u32, sh32, k32 = ctypes.windll.user32, ctypes.windll.shell32, ctypes.windll.kernel32
u32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]; u32.DefWindowProcW.restype = LRESULT
u32.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID]
u32.CreateWindowExW.restype = W.HWND
u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]; u32.RegisterClassW.restype = W.ATOM
u32.GetMessageW.argtypes = [ctypes.POINTER(MSG), W.HWND, W.UINT, W.UINT]
u32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]; u32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
u32.DispatchMessageW.restype = LRESULT
u32.CreatePopupMenu.restype = W.HMENU
u32.AppendMenuW.argtypes = [W.HMENU, W.UINT, ctypes.c_size_t, W.LPCWSTR]
u32.TrackPopupMenu.argtypes = [W.HMENU, W.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.HWND, W.LPVOID]
u32.DestroyMenu.argtypes = [W.HMENU]; u32.SetForegroundWindow.argtypes = [W.HWND]
u32.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
u32.LoadIconW.argtypes = [W.HINSTANCE, W.LPVOID]; u32.LoadIconW.restype = W.HICON
u32.RegisterWindowMessageW.argtypes = [W.LPCWSTR]; u32.RegisterWindowMessageW.restype = W.UINT
sh32.Shell_NotifyIconW.argtypes = [W.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
sh32.ExtractIconW.argtypes = [W.HINSTANCE, W.LPCWSTR, W.UINT]; sh32.ExtractIconW.restype = W.HICON
k32.GetModuleHandleW.argtypes = [W.LPCWSTR]; k32.GetModuleHandleW.restype = W.HMODULE


class Tray:
    """右下角圖示。on_action(名稱) 會在圖示執行緒呼叫：'show'、'web'、'quit'。"""
    MENU = [(1, '開啟監看視窗', 'show'), (2, '用瀏覽器開啟網頁', 'web'), (0, None, None), (3, '結束主機（同事將無法使用）', 'quit')]

    def __init__(self, tip, on_action):
        self.tip, self.on_action, self.hwnd, self.ready = tip, on_action, None, threading.Event()
        threading.Thread(target=self._run, daemon=True).start()
        self.ready.wait(5)

    def _nid(self, flags):
        n = NOTIFYICONDATAW(); n.cbSize = ctypes.sizeof(NOTIFYICONDATAW); n.hWnd = self.hwnd; n.uID = 1
        n.uFlags = flags; n.uCallbackMessage = CB_MSG; n.hIcon = self.icon; n.szTip = self.tip[:127]
        return n

    def _add(self):
        sh32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)))

    def _menu(self):
        m = u32.CreatePopupMenu()
        for i, text, _ in self.MENU:
            u32.AppendMenuW(m, MF_SEPARATOR if not i else MF_STRING, i, text)
        pt = W.POINT(); u32.GetCursorPos(ctypes.byref(pt))
        u32.SetForegroundWindow(self.hwnd)            # 不先設前景，點選單外面時選單不會消失
        cmd = u32.TrackPopupMenu(m, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, self.hwnd, None)
        u32.DestroyMenu(m)
        for i, _, act in self.MENU:
            if i and i == cmd: self.on_action(act)

    def _run(self):
        hinst = k32.GetModuleHandleW(None)
        self.icon = (sh32.ExtractIconW(hinst, sys.executable, 0) if getattr(sys, 'frozen', False) else None) or u32.LoadIconW(None, ctypes.c_void_p(32512))
        recreated = u32.RegisterWindowMessageW('TaskbarCreated')   # 檔案總管重開時要把圖示加回去

        def proc(hwnd, msg, wp, lp):
            if msg == CB_MSG:
                ev = lp & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK): self.on_action('show')
                elif ev == WM_RBUTTONUP: self._menu()
                return 0
            if msg == recreated and recreated:
                self._add(); return 0
            if msg == WM_DESTROY:
                u32.PostQuitMessage(0); return 0
            return u32.DefWindowProcW(hwnd, msg, wp, lp)

        self._proc = WNDPROC(proc)                          # 保留參照，避免被回收
        wc = WNDCLASSW(); wc.lpfnWndProc = self._proc; wc.hInstance = hinst; wc.lpszClassName = 'ERPSearchHostTray'
        u32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = u32.CreateWindowExW(0, wc.lpszClassName, 'ERPSearchHostTray', 0, 0, 0, 0, 0, None, None, hinst, None)
        self._add(); self.ready.set()
        msg = MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg)); u32.DispatchMessageW(ctypes.byref(msg))

    def set_tip(self, tip):
        if tip != self.tip and self.hwnd:
            self.tip = tip; sh32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid(NIF_TIP)))

    def balloon(self, title, text):
        if not self.hwnd: return
        n = self._nid(NIF_INFO); n.szInfoTitle = title[:63]; n.szInfo = text[:255]; n.dwInfoFlags = 1   # NIIF_INFO
        sh32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(n))

    def remove(self):
        if self.hwnd:
            sh32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid(0))); self.hwnd = None


def show_running():
    """主機已經在執行（埠被占用）時：叫出那一份的監看視窗。找不到就回傳 False。"""
    u32.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]; u32.FindWindowW.restype = W.HWND
    h = u32.FindWindowW('ERPSearchHostTray', None)
    return bool(h) and bool(u32.PostMessageW(h, CB_MSG, 1, WM_LBUTTONUP))


# ---------------------------------------------------------------- 監看視窗
def _addrs(port):
    host = socket.gethostname()
    ips = []
    try: ips = [ip for ip in socket.gethostbyname_ex(host)[2] if not ip.startswith('127.')]
    except Exception: pass
    return [f'http://{host}:{port}'] + [f'http://{ip}:{port}' for ip in ips]

def _ago(t):
    s = int(time.time() - t)
    return f'{s} 秒前' if s < 60 else (f'{s // 60} 分鐘前' if s < 3600 else f'{s // 3600} 小時 {s % 3600 // 60} 分前')

def run(port, max_sessions, snapshot, events, log_path, on_quit, show=False, on_kick=None, on_unblock=None):
    """主執行緒呼叫，直到結束主機才返回。
    snapshot() → [{'user','ip','since','last','n','state'}]；events → deque[(時間, 訊息)]（新的在後）。"""
    import tkinter as tk
    from tkinter import ttk, messagebox
    import webbrowser
    started, addrs, q = time.time(), _addrs(port), queue.Queue()
    tray = Tray(f'ERP搜尋共用主機（埠 {port}）', q.put)

    root = tk.Tk(); root.title('ERP搜尋 共用網頁主機 － 監看'); root.geometry('780x600'); root.minsize(600, 460)
    try: root.iconbitmap(default=sys.executable) if getattr(sys, 'frozen', False) else None
    except Exception: pass
    st = ttk.Style(); st.configure('Treeview', rowheight=24)
    f = ttk.Frame(root, padding=10); f.pack(fill='both', expand=True)

    head = ttk.Frame(f); head.pack(fill='x')
    lab_state = ttk.Label(head, text='● 運作中', foreground='#1b7f3b', font=('Microsoft JhengHei UI', 13, 'bold')); lab_state.pack(side='left')
    lab_up = ttk.Label(head, text=''); lab_up.pack(side='left', padx=14)
    ttk.Label(f, text='同事連線網址：' + '　'.join(addrs), foreground='#1a4fa8').pack(anchor='w', pady=(6, 0))
    ttk.Label(f, text=f'每人用自己的 ERP 帳密登入；閒置 30 分鐘自動登出；同時上限 {max_sessions} 人。', foreground='#666').pack(anchor='w')

    lab_n = ttk.Label(f, text='', font=('Microsoft JhengHei UI', 10, 'bold')); lab_n.pack(anchor='w', pady=(10, 2))
    cols = ('user', 'ip', 'since', 'last', 'n', 'state')
    tv = ttk.Treeview(f, columns=cols, show='headings', height=6, selectmode='browse')
    for c, t, w in zip(cols, ('帳號', '電腦 IP', '登入時間', '最後動作', '搜尋次數', '狀態'), (90, 120, 130, 110, 70, 150)):
        tv.heading(c, text=t); tv.column(c, width=w, anchor='w')
    tv.pack(fill='x')
    kb = ttk.Frame(f); kb.pack(fill='x', pady=(4, 0))

    def kick_sel():
        sel = tv.selection()
        if not sel:
            messagebox.showinfo('踢出', '請先在上面的名單點選要踢出的人。', parent=root); return
        sid = sel[0]; who = tv.item(sid, 'values')
        ans = messagebox.askyesnocancel('踢出', f'要把 {who[0]}（{who[1]}）登出嗎？\n\n'
                                       '「是」＝踢出，並暫停這個帳號 30 分鐘不能再登入\n'
                                       '「否」＝只踢出（對方可以馬上重新登入）\n「取消」＝不踢', icon='warning', parent=root)
        if ans is None: return
        if on_kick: on_kick(sid, 30 if ans else 0)
        refresh()
    def unblock():
        if on_unblock: on_unblock()
        refresh()
    ttk.Button(kb, text='踢出選取的人', command=kick_sel, state='normal' if on_kick else 'disabled').pack(side='left')
    ttk.Button(kb, text='解除全部暫停', command=unblock, state='normal' if on_unblock else 'disabled').pack(side='left', padx=6)
    ttk.Label(kb, text='被踢出的人網頁會回到登入畫面。', foreground='#888').pack(side='left', padx=6)

    ttk.Label(f, text='最近活動', font=('Microsoft JhengHei UI', 10, 'bold')).pack(anchor='w', pady=(10, 2))
    lb_f = ttk.Frame(f); lb_f.pack(fill='both', expand=True)
    lb = tk.Listbox(lb_f, font=('Consolas', 10), activestyle='none'); sb = ttk.Scrollbar(lb_f, command=lb.yview)
    lb.configure(yscrollcommand=sb.set); lb.pack(side='left', fill='both', expand=True); sb.pack(side='right', fill='y')

    def to_tray():
        root.withdraw()
    def show_win():
        root.deiconify(); root.state('normal'); root.lift(); root.attributes('-topmost', True)
        root.after(300, lambda: root.attributes('-topmost', False)); root.focus_force()
    def open_web(): webbrowser.open(f'http://127.0.0.1:{port}/')
    def open_log():
        if os.path.exists(log_path): os.startfile(log_path)
        else: messagebox.showinfo('紀錄檔', '還沒有紀錄檔。', parent=root)
    def quit_host(ask=True):
        if ask:
            show_win()
            n = len([s for s in snapshot() if s['state'] == '已連線'])
            msg = '結束後同事就無法使用共用網址' + (f'，目前有 {n} 人登入中會被登出' if n else '') + '。\n\n下次登入 Windows 會自動再啟動。確定要結束主機嗎？'
            if not messagebox.askyesno('結束主機', msg, icon='warning', parent=root): return
        tray.remove(); root.destroy(); on_quit()

    bar = ttk.Frame(f); bar.pack(fill='x', pady=(10, 0))
    ttk.Button(bar, text='用瀏覽器開啟網頁', command=open_web).pack(side='left')
    ttk.Button(bar, text='開啟紀錄檔', command=open_log).pack(side='left', padx=6)
    ttk.Button(bar, text='結束主機', command=quit_host).pack(side='right')
    ttk.Button(bar, text='縮小到右下角', command=to_tray).pack(side='right', padx=6)

    root.protocol('WM_DELETE_WINDOW', to_tray)                  # 按 X ＝ 縮回右下角，不會關掉主機
    root.bind('<Unmap>', lambda e: root.after(10, lambda: root.state() == 'iconic' and to_tray()) if e.widget is root else None)

    def refresh(ss=None):
        ss = snapshot() if ss is None else ss
        sel = tv.selection()
        tv.delete(*tv.get_children())
        for s in sorted(ss, key=lambda s: -s['last']):
            tv.insert('', 'end', iid=s['sid'], values=(s['user'], s['ip'], time.strftime('%m/%d %H:%M', time.localtime(s['since'])),
                                                       _ago(s['last']), s['n'], s['state']))
        keep = [i for i in sel if tv.exists(i)]
        if keep: tv.selection_set(keep)

    last_ev = [None]
    def tick():
        while True:
            try: act = q.get_nowait()
            except queue.Empty: break
            if act == 'show': show_win()
            elif act == 'web': open_web()
            elif act == 'quit': quit_host(); return
        up = int(time.time() - started)
        lab_up.config(text=f'已執行 {up // 86400} 天 {up % 86400 // 3600} 小時 {up % 3600 // 60} 分（啟動於 {time.strftime("%m/%d %H:%M", time.localtime(started))}）')
        ss = snapshot()
        on = [s for s in ss if s['state'] == '已連線']
        lab_n.config(text=f'目前登入：{len(on)} 人' + (f'（另有 {len(ss) - len(on)} 人連線中或登入失敗）' if len(ss) > len(on) else ''))
        tray.set_tip(f'ERP搜尋共用主機：運作中，{len(on)} 人登入')
        refresh(ss)
        evs = list(events)
        if evs and evs[-1] is not last_ev[0]:
            at_bottom = lb.yview()[1] > 0.98
            lb.delete(0, 'end')
            for t, m in evs: lb.insert('end', time.strftime('%m/%d %H:%M:%S  ', time.localtime(t)) + m)
            if at_bottom: lb.see('end')
            last_ev[0] = evs[-1]
        root.after(1000, tick)

    if show: show_win()
    else:
        root.withdraw()
        tray.balloon('ERP搜尋共用主機已啟動', f'在右下角執行中，點這個圖示可以打開監看視窗。\n同事網址：{addrs[0]}')
    root.after(200, tick)
    root.mainloop()
