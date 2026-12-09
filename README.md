# ERP 搜尋（即時・唯讀）

直接查公司 ERP（AS/400 DB2）的請購、物料請購、採購、物料採購、採購變更、收驗、庫存異動、請款、付款，
以及廠商、品項、倉庫、人員、部門，點一筆就能沿著上下游關聯一路跳。**只讀取，不會修改 ERP。**

## 下載與使用
1. **直接下載最新版：https://github.com/t0616tony/erp-search/releases/latest/download/ERP-search.zip**
2. 解壓縮後雙擊 `ERP搜尋.exe`（不用安裝 Python／Java）。
3. 第一次開啟輸入**自己的 ERP 帳號密碼**，會用 Windows 加密只存在自己電腦。
4. 需在公司內網或 VPN。詳細操作見 `使用說明.txt`。

## 關聯
- 事務：請購 → 採購 → 收驗 → 請款 → 付款
- 物料：物料請購 → 物料採購（↔ 採購變更）→ 進貨/庫存異動 → 請款 → 付款

## 從原始碼建置
需要 Python 3.11（`pip install pyinstaller`）與 ERP 自動登入附的 JDK／jt400（`C:\ProgramData\ARTS_AutoLogin\jdbc`）：
```powershell
pwsh -File build.ps1 -Python <python.exe 路徑>
```
產出 `dist\ERP搜尋\` 與 `dist\ERP搜尋.zip`。
