@echo off
rem 產生共用主機用的自簽 HTTPS 憑證 server.pem（需 openssl，Git for Windows 內附）。
rem 用法：make_cert.cmd 主機名稱(例 F5440117) 主機IP(例 192.168.5.213)  → 把 server.pem 放到 ERP搜尋.exe 旁邊後重啟主機。
rem 第一次用瀏覽器開 https://主機:8765 會出現憑證警告，選「進階→繼續前往」一次即可；server.pem 含私鑰，不要上傳 GitHub。
set H=%1
set IP=%2
openssl req -x509 -newkey rsa:2048 -nodes -days 1825 -keyout k.pem -out c.pem -subj "/CN=%H%" -addext "subjectAltName=DNS:%H%,IP:%IP%"
type c.pem k.pem > server.pem
del c.pem k.pem
echo 已產生 server.pem
