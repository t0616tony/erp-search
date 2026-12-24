# -*- coding: utf-8 -*-
# 公開 repo 的敏感資料掃描：私鑰、憑證檔、常見金鑰格式、寫死的帳密。
# 已知且已公開的內網主機位址列在 ALLOW_IP，之後新增其他內網 IP 會失敗。
import re, subprocess, sys
ALLOW_IP = {'192.168.2.8', '192.168.5.213'}
PATTERNS = [
    ('私鑰', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----')),
    ('GitHub token', re.compile(r'\bgh[pousr]_[A-Za-z0-9]{30,}\b')),
    ('AWS key', re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ('寫死的帳密', re.compile(r'(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)\b\s*[=:]\s*[\'"][^\'"\s]{4,}[\'"]')),
]
IP = re.compile(r'\b(?:10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b')
files = subprocess.check_output(['git', 'ls-files', '-z']).decode('utf-8', 'replace').split('\0')
bad = 0
for f in filter(None, files):
    if f.lower().endswith(('.pem', '.pfx', '.key', '.p12', '.keystore', '.jks')):
        print(f'禁止提交憑證檔: {f}'); bad += 1; continue
    try: text = open(f, encoding='utf-8', errors='replace').read()
    except OSError: continue
    for n, line in enumerate(text.splitlines(), 1):
        for name, p in PATTERNS:
            if p.search(line): print(f'{f}:{n}: {name}'); bad += 1
        for ip in IP.findall(line):
            if ip not in ALLOW_IP: print(f'{f}:{n}: 未列入白名單的內網 IP {ip}'); bad += 1
print('敏感資料掃描:', '失敗' if bad else '通過')
sys.exit(1 if bad else 0)
