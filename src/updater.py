# -*- coding: utf-8 -*-
# 自動更新（電腦版）：到 GitHub 看最新版，有新版就下載 ERP-search.zip、關閉程式、覆蓋程式資料夾、重新開啟。
# - 不用 GitHub API（公司同一個對外 IP，每小時只有 60 次額度），改讀 releases/latest 轉址後的網址拿版本號。
# - 帳密存在 %APPDATA%\ERP搜尋\cred.dat，不在程式資料夾，更新不會動到。
import os, re, sys, subprocess, tempfile, urllib.request, urllib.error, zipfile, shutil, hashlib

APP_VERSION = '1.13'
REPO = 't0616tony/erp-search'
LATEST_URL = f'https://github.com/{REPO}/releases/latest'
ZIP_URL = f'https://github.com/{REPO}/releases/latest/download/ERP-search.zip'
SHA_URL = ZIP_URL + '.sha256'   # 發版時一起上傳的 SHA-256 驗證碼（見 build.ps1）；有就必須相符
UA = {'User-Agent': 'erp-search-updater'}

def vtuple(v):
    return tuple(int(x) for x in re.findall(r'\d+', v or '')) or (0,)

def latest_version(timeout=8):
    """回傳 GitHub 上最新版號（例如 '1.2'）；連不上丟例外。"""
    req = urllib.request.Request(LATEST_URL, headers=UA, method='HEAD')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        url = r.geturl()
    m = re.search(r'/releases/tag/v?([\w.\-]+)$', url)
    if not m: raise RuntimeError('讀不到最新版號')
    return m.group(1)

def has_update(timeout=8):
    """(是否有新版, 最新版號)"""
    v = latest_version(timeout)
    return vtuple(v) > vtuple(APP_VERSION), v

def app_dir():
    return os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else None

def can_self_update():
    d = app_dir()
    if not d: return False, '目前是用原始碼執行，不支援自動更新（請用 git pull）。'
    try:
        t = os.path.join(d, '.write_test'); open(t, 'w').close(); os.remove(t)
    except Exception:
        return False, f'程式資料夾沒有寫入權限：{d}\n請手動下載新版：{ZIP_URL}'
    return True, ''

def download_and_install(progress=lambda s: None):
    """下載新版並啟動安裝腳本；成功回傳 True，呼叫端隨後要結束程式。"""
    d = app_dir()
    work = tempfile.mkdtemp(prefix='erp-search-update-')
    zpath = os.path.join(work, 'ERP-search.zip')
    req = urllib.request.Request(ZIP_URL, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r, open(zpath, 'wb') as f:
        total = int(r.headers.get('Content-Length') or 0); got = 0
        while True:
            b = r.read(1 << 16)
            if not b: break
            f.write(b); got += len(b)
            if total: progress(f'下載新版中… {got * 100 // total}%（{got / 1048576:.1f}/{total / 1048576:.1f} MB）')
    progress('驗證檔案…')
    want = None
    try:
        with urllib.request.urlopen(urllib.request.Request(SHA_URL, headers=UA), timeout=15) as r:
            m = re.search(r'\b[0-9a-fA-F]{64}\b', r.read(4096).decode('ascii', 'ignore'))
            want = m.group(0).lower() if m else None
    except urllib.error.HTTPError as e:
        if e.code != 404: raise                 # 沒有驗證碼（舊版發布）→ 略過；其他錯誤不更新
    if want:
        h = hashlib.sha256()
        with open(zpath, 'rb') as f:
            for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
        if h.hexdigest() != want: raise RuntimeError('新版檔案驗證失敗（SHA-256 不符），已取消更新，請通知管理者')
    progress('解壓縮中…')
    new = os.path.join(work, 'new')
    with zipfile.ZipFile(zpath) as z:
        z.extractall(new)
    exe = os.path.basename(sys.executable)
    src = None
    for root, dirs, files in os.walk(new):
        if exe in files: src = root; break
    if not src: raise RuntimeError(f'新版壓縮檔裡找不到 {exe}')
    # 安裝腳本只含 ASCII，路徑都用參數傳（中文路徑才不會因 cmd 字碼頁出錯）
    bat = os.path.join(work, 'install.cmd')
    with open(bat, 'w', encoding='ascii') as f:
        f.write('@echo off\r\n'
                'set n=0\r\n'
                ':wait\r\n'
                'tasklist /FI "PID eq %~3" /NH 2>nul | find " %~3 " >nul || goto copy\r\n'
                'set /a n+=1\r\n'
                'if %n% GEQ 60 goto copy\r\n'
                'ping -n 2 127.0.0.1 >nul\r\n'
                'goto wait\r\n'
                ':copy\r\n'
                'ping -n 2 127.0.0.1 >nul\r\n'
                'robocopy "%~1" "%~2" /E /R:10 /W:1 /NFL /NDL /NJH /NJS /NP >"%~5\\robocopy.log"\r\n'
                'if errorlevel 8 (copy /y "%~5\\robocopy.log" "%~2\\update_failed.txt" >nul) else (del "%~2\\update_failed.txt" 2>nul)\r\n'
                'start "" "%~2\\%~4"\r\n')
    subprocess.Popen(['cmd.exe', '/c', bat, src, d, str(os.getpid()), exe, work],
                     creationflags=0x08000000 | 0x00000200,  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
                     close_fds=True, cwd=work)
    return True

def last_update_failed():
    d = app_dir()
    return bool(d) and os.path.exists(os.path.join(d, 'update_failed.txt'))
