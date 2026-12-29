# ERP 搜尋（即時・唯讀）

直接查公司 ERP（AS/400 DB2）的請購、物料請購、採購、物料採購、採購變更、收驗、庫存異動、請款、付款，
以及廠商、品項、倉庫、人員、部門，點一筆就能沿著上下游關聯一路跳。**只讀取，不會修改 ERP。**

## 電腦版（Windows）
1. **直接下載最新版：https://github.com/t0616tony/erp-search/releases/latest/download/ERP-search.zip**
2. 解壓縮後雙擊 `ERP搜尋.exe`（不用安裝 Python／Java）。
3. 第一次開啟輸入**自己的 ERP 帳號密碼**，會用 Windows 加密只存在自己電腦。
4. 需在公司內網或 VPN。詳細操作見 `使用說明.txt`。
5. **v1.4 起有網頁版**：雙擊 `ERP搜尋網頁版.cmd`，瀏覽器會自動開 `http://127.0.0.1:8765`（只在自己電腦有效，帳密與視窗版共用）。
6. **v1.2 起會自動檢查更新**：有新版時按上方「更新到 vX」即可自動下載安裝（帳密保留）。

## 共用網頁主機（公司內網輸入網址就能用）
在一台常開的電腦上執行 `ERP搜尋.exe --web --server`，公司內網任何電腦（或連公司 Wi-Fi 的手機）打開 `http://<主機名稱或 IP>:8765` 即可使用：
- 每個人用**自己的 ERP 帳密**登入，只看得到自己 ERP 帳號權限內的資料；密碼只放主機記憶體、不存檔。
- 關掉網頁 30 分鐘後自動登出；同一帳號 15 分鐘內登入失敗 2 次會暫停 15 分鐘（避免 ERP 帳號被鎖）；同時上限預設 10 人（環境變數 `ERP_WEB_MAX`）。
- 登入／登出紀錄寫在主機的 `%APPDATA%\ERP搜尋\web_server.log`。
- 主機要開放防火牆 TCP 8765（需系統管理員）。內網走 HTTP 未加密，請勿開放到網際網路。

## 手機版（Android）
1. **用手機開這個連結下載安裝檔：https://github.com/t0616tony/erp-search/releases/latest/download/ERP-search.apk**
2. 點下載好的 `ERP-search.apk` 安裝。第一次會問「是否允許這個來源安裝應用程式」，選允許（公司內部 App，沒有上架 Google Play）。
3. 打開「ERP搜尋」，輸入**自己的 ERP 帳號密碼**（用 Android 金鑰庫加密，只存在自己手機）。
4. 手機要連**公司 Wi-Fi 或 VPN** 才查得到。功能和電腦版相同：搜尋（含備註）、看單據內容、點關聯跳轉、返回鍵回上一張、匯出 Excel（請購→採購→進貨→請款→付款 一組一列）。
5. **v1.3 起會自動檢查更新**：有新版時上方出現黃色提示，點一下用瀏覽器下載，下載完點開 `ERP-search.apk` 覆蓋安裝（帳密保留）。
- 需要 Android 8.0 以上。iPhone／iPad 不能裝這個 App（iOS 不能自行安裝非 App Store 的 App），改用 Safari 開共用主機網頁並「加入主畫面」，見下方「iPhone／iPad」。

## 關聯
- 事務：請購 → 採購 → 收驗 → 請款 → 付款
- 物料：物料請購 → 物料採購（↔ 採購變更）→ 進貨/庫存異動 → 請款 → 付款
- 固定資產：請款 → 資產取得單 → 資產卡（資產卡本身沒有請購單號，經由請款往前連到收驗／採購／請購）
- 全鏈連動：任何一張單據都會直接列出整條鏈上的其他單據（請購…入庫往後到付款與固定資產；付款、資產往前到請購）。請款沒有來源單據時標「無（常見於費用類，不是斷線）」，不會用發票號或金額猜關聯。

## 從原始碼建置（電腦版）
需要 Python 3.11（`pip install pyinstaller`）與 ERP 自動登入附的 JDK／jt400（`C:\ProgramData\ARTS_AutoLogin\jdbc`）：
```powershell
pwsh -File build.ps1 -Python <python.exe 路徑>
```
產出 `dist\ERP搜尋\` 與 `dist\ERP搜尋.zip`。

## 從原始碼建置（手機版）
需要 Android SDK（`platforms;android-34`、`build-tools;34.0.0`）與同一份 JDK／jt400，不用 Gradle：
```powershell
pwsh -File android\build-android.ps1 -Version 1.4 -Code 4 -KeyDir <簽章金鑰資料夾>
```
產出 `dist\ERP-search.apk`。搜尋邏輯在 `android/assets/erp.js`，是 `src/erp_live.py` 的逐行移植，兩邊要一起改。
簽章金鑰在 `%USERPROFILE%\.erp-search\`（不進 git）。之後發新版要用同一把金鑰，手機才能直接覆蓋更新。

## iPhone／iPad（網頁版加入主畫面）
1. iPhone 連上公司 Wi-Fi（或公司 VPN），用 **Safari** 開共用主機網址（例如 `http://<主機IP>:8765`；電腦名稱解析不了就用 IP）。
2. 用自己的 ERP 帳密登入，確認能搜尋。
3. 點下方「分享」→「加入主畫面」→ 名稱 ERP搜尋 →「加入」。之後從主畫面圖示開啟，像 App 一樣全螢幕。
- 點一筆單據會整頁顯示內容，左滑（或按「← 回清單」）回到清單。
- 閒置 30 分鐘會自動登出，重新輸入帳密即可。匯出 Excel 會出現在 Safari 的下載（檔案 App）。
- 不要把共用主機開放到網際網路；在外面請先連公司 VPN。
