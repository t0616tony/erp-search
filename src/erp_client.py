# -*- coding: utf-8 -*-
# ERP 搜尋（分享版）：連 ERP 常駐查詢服務（runtime\ErpServer）。
# 帳密：每位使用者第一次開啟時自行輸入，以 Windows DPAPI（目前使用者範圍）加密存於
#   %APPDATA%\ERP搜尋\cred.dat，只有本人在本機能解開。若這台電腦已設定「ERP 自動登入」
#   （C:\ProgramData\ARTS_AutoLogin\cred.dat），也會直接沿用。
# 帳密只透過環境變數傳給 Java 子行程，不顯示、不寫明文。
import os, sys, ctypes, subprocess, threading
from ctypes import wintypes

if getattr(sys, 'frozen', False):
    APP = os.path.dirname(sys.executable)
else:
    APP = os.path.dirname(os.path.abspath(__file__))
RUNTIME = os.path.join(APP, 'runtime')
ENTROPY = b'ARTS-ERP-AutoLogin-v1'
USER_CRED = os.path.join(os.environ.get('APPDATA', APP), 'ERP搜尋', 'cred.dat')
MACHINE_CRED = r'C:\ProgramData\ARTS_AutoLogin\cred.dat'
# 2026-12-17 JVM 省記憶體：每個查詢服務約 150 MB → 80 MB（ErpServer 已改邊讀邊輸出，小 heap 也能查 30 萬列）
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

class Erp:
    """唯讀查詢。q(sql, max) -> list[dict]。執行緒安全（序列化）。"""
    def __init__(self, cred=None):
        user, pw = cred if cred else load_cred()   # cred=(帳號, 密碼)：網頁共用模式由登入者自己提供，只放記憶體
        env = dict(os.environ, ERPUSER=user, ERPPW=pw)
        java = os.path.join(RUNTIME, 'jre', 'bin', 'java.exe')
        if not os.path.exists(java): raise ErpError(f'找不到 {java}，程式資料夾不完整，請重新解壓縮')
        cp = os.path.join(RUNTIME, 'jt400.jar') + ';' + RUNTIME
        self.p = subprocess.Popen([java, *JVM_FLAGS, '-Dfile.encoding=UTF-8', '-cp', cp, 'ErpServer'],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                  creationflags=0x08000000)  # CREATE_NO_WINDOW
        env = None; pw = None
        self.lock = threading.Lock()
        first = self._line()
        if not first.startswith('\x1eREADY'):
            msg = first.split('\t', 1)[-1] if first else 'ERP 查詢服務啟動失敗'
            try: self.p.kill()
            except Exception: pass
            low = msg.lower()
            if 'password' in low or 'user id' in low or 'userid' in low or '密碼' in msg or 'disabled' in low:
                raise LoginFailed(msg)
            raise ErpError(msg)
        self.last_ms = 0

    def _line(self):
        b = self.p.stdout.readline()
        return b.decode('utf-8').rstrip('\r\n') if b else ''

    def q(self, sql, max_rows=0):
        sql = ' '.join(sql.split())
        with self.lock:
            if self.p.poll() is not None: raise ErpError('ERP 查詢服務已結束，請重開程式')
            self.p.stdin.write(f"{int(max_rows)}\t{sql}\n".encode('utf-8')); self.p.stdin.flush()
            head = self._line()
            if head.startswith('\x1eERR'): raise ErpError(head.split('\t', 1)[-1])
            cols = head.split('\t'); rows = []
            while True:
                l = self._line()
                if l.startswith('\x1eEND'):
                    self.last_ms = int(l.split('\t')[2]); break
                if l.startswith('\x1eERR'): raise ErpError(l.split('\t', 1)[-1])
                if l == '' and self.p.poll() is not None: raise ErpError('ERP 查詢服務中斷')
                v = l.split('\t'); rows.append(dict(zip(cols, v + [''] * (len(cols) - len(v)))))
            return rows

    def close(self):
        try: self.p.stdin.close(); self.p.wait(3)
        except Exception: self.p.kill()

def lit(s):
    """SQL 字串常值（單引號跳脫）。"""
    return "'" + str(s).replace("'", "''") + "'"

def like(s):
    """LIKE 用的 %...% 常值（跳脫 % _ 與單引號，搭配 ESCAPE '!'）。"""
    s = str(s).replace('!', '!!').replace('%', '!%').replace('_', '!_').replace("'", "''")
    return "'%" + s + "%'"
