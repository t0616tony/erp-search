# -*- coding: utf-8 -*-
# ERP 搜尋（分享版）：連 ERP 常駐查詢服務（runtime\ErpServer）。
# 帳密：每位使用者第一次開啟時自行輸入，以 Windows DPAPI（目前使用者範圍）加密存於
#   %APPDATA%\ERP搜尋\cred.dat，只有本人在本機能解開。若這台電腦已設定「ERP 自動登入」
#   （C:\ProgramData\ARTS_AutoLogin\cred.dat），也會直接沿用。
# 帳密只透過環境變數傳給 Java 子行程，不顯示、不寫明文。
import os, sys, ctypes, subprocess, threading, queue
from ctypes import wintypes

if getattr(sys, 'frozen', False):
    APP = os.path.dirname(sys.executable)
else:
    APP = os.path.dirname(os.path.abspath(__file__))
RUNTIME = os.path.join(APP, 'runtime')
ENTROPY = b'ARTS-ERP-AutoLogin-v1'
USER_CRED = os.path.join(os.environ.get('APPDATA', APP), 'ERP搜尋', 'cred.dat')
MACHINE_CRED = r'C:\ProgramData\ARTS_AutoLogin\cred.dat'
# 2026-12-17 JVM 省記憶體：每個查詢服務約 150 MB → 80 MB（ErpServer 已改邊讀邊輸出，小 heap 也能查 30 萬列）；
# 同日起每人的多條連線共用一個 JVM（ErpServer mux），不再每條各開一個。
JVM_FLAGS = ['-Xmx128m', '-Xss512k', '-XX:+UseSerialGC', '-XX:TieredStopAtLevel=1', '-XX:CICompilerCount=1',
             '-XX:ReservedCodeCacheSize=16m', '-XX:MaxMetaspaceSize=48m']

class _Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]

def _blob(b):
    buf = ctypes.create_string_buffer(b, len(b))
    return _Blob(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

def _dpapi(data: bytes, protect: bool) -> bytes:
    bi, k1 = _blob(data); be, k2 = _blob(ENTROPY); bo = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(bi), None, ctypes.byref(be), None, None, 0x1, ctypes.byref(bo))
    if not ok and protect:  # 目前使用者範圍不可用（少數受限帳號）→ 改用本機範圍（同 ERP 自動登入的做法）
        ok = fn(ctypes.byref(bi), None, ctypes.byref(be), None, None, 0x1 | 0x4, ctypes.byref(bo))
    if not ok:
        raise RuntimeError('DPAPI 失敗')
    try: return ctypes.string_at(bo.pbData, bo.cbData)
    finally: ctypes.windll.kernel32.LocalFree(bo.pbData)

class ErpError(Exception): pass
class NeedCred(ErpError): pass
class LoginFailed(ErpError): pass

def load_cred():
    """回傳 (帳號, 密碼)；沒有設定或解不開時丟 NeedCred。"""
    for path in (USER_CRED, MACHINE_CRED):
        if os.path.exists(path):
            try:
                user, pw = _dpapi(open(path, 'rb').read(), False).decode('utf-8').split('\n', 1)
                return user.strip(), pw
            except Exception:
                continue
    raise NeedCred('尚未設定 ERP 帳號密碼')

def save_cred(user, pw):
    os.makedirs(os.path.dirname(USER_CRED), exist_ok=True)
    with open(USER_CRED, 'wb') as f:
        f.write(_dpapi(f"{user.strip()}\n{pw}".encode('utf-8'), True))

def clear_cred():
    try: os.remove(USER_CRED)
    except FileNotFoundError: pass

def _lines(qq):
    """把某通道收到的分塊接起來，一行一行給（去掉行尾 \\r\\n）。服務中斷時結束。"""
    buf = b''
    while True:
        d = qq.get()
        if d is None: return
        buf += d
        parts = buf.split(b'\n'); buf = parts.pop()
        for x in parts: yield x.decode('utf-8').rstrip('\r')

class _Mux:
    """一個 Java 查詢服務（ErpServer mux N）：N 條 JDBC 連線共用一個 JVM（2026-12-17，每人省約 80 MB）。
    各通道的回應分塊送回，由背景執行緒依通道分到各自的佇列。"""
    def __init__(self, n, cred=None):
        self.n, self.cred = n, cred   # cred=(帳號, 密碼)：網頁共用模式由登入者自己提供，只放記憶體（重開服務時要用）
        self.lock, self.wlock = threading.Lock(), threading.Lock()
        self.p = None
        self._start()

    def _start(self):
        user, pw = self.cred if self.cred else load_cred()
        env = dict(os.environ, ERPUSER=user, ERPPW=pw)
        java = os.path.join(RUNTIME, 'jre', 'bin', 'java.exe')
        if not os.path.exists(java): raise ErpError(f'找不到 {java}，程式資料夾不完整，請重新解壓縮')
        cp = os.path.join(RUNTIME, 'jt400.jar') + ';' + RUNTIME
        p = subprocess.Popen([java, *JVM_FLAGS, '-Dfile.encoding=UTF-8', '-cp', cp, 'ErpServer', 'mux', str(self.n)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                             creationflags=0x08000000)  # CREATE_NO_WINDOW
        env = None; pw = None
        b = p.stdout.readline()
        first = b.decode('utf-8').rstrip('\r\n') if b else ''
        if not first.startswith('\x1eREADY'):
            msg = first.split('\t', 1)[-1] if first else 'ERP 查詢服務啟動失敗'
            try: p.kill()
            except Exception: pass
            low = msg.lower()
            if 'password' in low or 'user id' in low or 'userid' in low or '密碼' in msg or 'disabled' in low:
                raise LoginFailed(msg)
            raise ErpError(msg)
        qs = [queue.Queue() for _ in range(self.n)]
        threading.Thread(target=self._reader, args=(p, qs), daemon=True).start()
        self.p, self.qs = p, qs

    @staticmethod
    def _reader(p, qs):
        f = p.stdout
        try:
            while True:
                h = f.readline()
                if not h: break
                ch, ln = h.split(b'\t'); ln = int(ln)
                d = f.read(ln)
                if len(d) < ln: break
                qs[int(ch)].put(d)
        except Exception:
            pass
        for qq in qs: qq.put(None)    # 服務結束：叫醒所有等待中的通道

    def request(self, ch, max_rows, sql):
        with self.wlock:
            p, qq = self.p, self.qs[ch]
            if p.poll() is not None: raise ErpError('ERP 查詢服務已結束，請重開程式')
            p.stdin.write(f"{ch}\t{int(max_rows)}\t{sql}\n".encode('utf-8')); p.stdin.flush()
        return qq

    def restart(self):
        """服務掛掉時重開（多個通道同時發現時只重開一次）。"""
        with self.lock:
            if self.p is not None and self.p.poll() is None: return
            try: self.p.kill()
            except Exception: pass
            self._start()

    def close(self):
        with self.lock:
            p = self.p
            if p is None or p.poll() is not None: return
            try: p.stdin.close(); p.wait(3)
            except Exception: p.kill()

class Erp:
    """唯讀查詢的一條連線（通道）。q(sql, max) -> list[dict]。執行緒安全（序列化）。
    Erp(cred) 單獨開一個只有 1 條連線的服務；要多條請用 open_erps(n)，共用同一個 JVM。"""
    def __init__(self, cred=None, _mux=None, _ch=0):
        self.mux = _mux or _Mux(1, cred)
        self.ch = _ch
        self.lock = threading.Lock()
        self.last_ms = 0

    @property
    def p(self): return self.mux.p

    def q(self, sql, max_rows=0):
        sql = ' '.join(sql.split())
        with self.lock:
            lines = _lines(self.mux.request(self.ch, max_rows, sql))
            head = next(lines, None)
            if head is None: raise ErpError('ERP 查詢服務中斷')
            if head.startswith('\x1eERR'): raise ErpError(head.split('\t', 1)[-1])
            cols = head.split('\t'); rows = []
            for l in lines:
                if l.startswith('\x1eEND'):
                    self.last_ms = int(l.split('\t')[2]); return rows
                if l.startswith('\x1eERR'): raise ErpError(l.split('\t', 1)[-1])
                v = l.split('\t'); rows.append(dict(zip(cols, v + [''] * (len(cols) - len(v)))))
            raise ErpError('ERP 查詢服務中斷')

    def revive(self): self.mux.restart()

    def close(self): self.mux.close()

def open_erps(n, cred=None):
    """開 n 條連線，共用一個 Java 查詢服務（先登入第 1 條，其餘在背景登入）。"""
    m = _Mux(n, cred)
    return [Erp(_mux=m, _ch=i) for i in range(n)]

def lit(s):
    """SQL 字串常值（單引號跳脫）。"""
    return "'" + str(s).replace("'", "''") + "'"

def like(s):
    """LIKE 用的 %...% 常值（跳脫 % _ 與單引號，搭配 ESCAPE '!'）。"""
    s = str(s).replace('!', '!!').replace('%', '!%').replace('_', '!_').replace("'", "''")
    return "'%" + s + "%'"
