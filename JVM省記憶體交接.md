# ERP 搜尋：JVM 省記憶體交接（2026-12-17）

給「ERP搜尋器」專案與之後接手的人。原本計畫把主機改寫成 Rust，實測後改做 JVM 調校（使用者 2026-12-17 同意）。

## 為什麼不改 Rust
- 共用主機 `ERP搜尋.exe --web --server` 的 Python 部分只佔約 28 MB，改 Rust 最多省 25 MB，工程大、風險高。
- 真正吃記憶體的是 Java 查詢服務（jt400 連 AS/400，沒辦法換成 Rust）：每位登入者開 2 個，每個約 150 MB。

## 改了什麼（只有兩個檔，src 與 skill 兩份都改了）
1. `erp_client.py` 新增 `JVM_FLAGS`，啟動 java 時加上：
   `-Xmx128m -Xss512k -XX:+UseSerialGC -XX:TieredStopAtLevel=1 -XX:CICompilerCount=1 -XX:ReservedCodeCacheSize=16m -XX:MaxMetaspaceSize=48m`
2. `ErpServer.java` 改成邊讀邊輸出（原本整批放進 StringBuilder 才輸出）。只有在還沒輸出任何資料前出錯才會重連重試，所以不會重複輸出欄名列；輸出途中出錯就回 `\x1eERR`，呼叫端照舊丟例外。輸出格式（換行用 `\n`）與舊版逐位元相同。
   - 重要：只加 `-Xmx` 不改 Java 會出事。舊版整批暫存時，-Xmx64m 查 10 萬列、-Xmx512m 查 30 萬列都會 OutOfMemory 讓程序當掉。改成邊讀邊輸出後，-Xmx128m 查 30 萬列只用約 83 MB。

## 成效（實測，真實 ERP）
| | 舊版 | 新版 |
|---|---|---|
| 每個 Java 程序（工作集／私有） | 約 122～154／204～214 MB | 約 80／150 MB |
| 每位登入者（2 個） | 約 263 MB | 約 163 MB |
| 10 人同時 | 約 2.6 GB | 約 1.6 GB |
| 速度 | 8 組搜尋＋21 筆明細 54.4 秒 | 52.5 秒 |

並行比對（共用主機設定 workers=2、cache=False）：8 組搜尋（含日期區間、排除字、類別、不限筆數）、21 筆明細與關聯、Excel 匯出兩頁，新舊版**完全一致**。Java 層單獨比對 4 種查詢（含錯誤訊息）逐位元一致。

## 目前狀態
- 原始碼已改：`src\erp_client.py`、`src\ErpServer.java`（本資料夾），以及 `C:\Users\s1201\.claude\skills\erp-graph\scripts\erp_client.py`、`java\ErpServer.java`／`.class`（skill 版已重新編譯並實測可用）。
- 2026-12-17 已改版號 1.7、build、共用主機已換成 v1.7（驗證 Java 帶 -Xmx128m，每個約 80 MB）。2026-12-17 已發布 GitHub v1.7（commit 4699b32，zip＋APK 1.7／code 7，同金鑰）。Android 版程式不用改（不用 ErpServer）。
- 換主機的步驟照 CLAUDE.md：build → 關掉主機的 ERP搜尋.exe → 複製 `dist\ERP搜尋` 到 `C:\Users\s1201\ERP搜尋主機` → 由排程「ERP搜尋共用網頁主機」或 `啟動共用網頁主機.cmd` 重開。注意 build.ps1 會先清空 `dist`。

## 備份與還原
- 分享版：`src\erp_client.py.bak-20261217`、`src\ErpServer.java.bak-20261217`
- skill 版：`scripts\erp_client.py.bak-20261217`、`scripts\java\ErpServer.java.bak-20261217`、`scripts\java\ErpServer.class.bak-20261217`
- 還原：把 .bak 檔複製回原檔名即可（skill 版三個檔一起還原）。只想關掉參數不改 Java 也可以：把 `JVM_FLAGS` 設成 `[]`。
- 共用主機要退回 v1.6：關掉 ERP搜尋.exe，把 `C:\Users\s1201\ERP搜尋主機.bak-v1.6-20261217` 複製回 `C:\Users\s1201\ERP搜尋主機`，再執行排程「ERP搜尋共用網頁主機」。v1.6 發布用的 zip／APK 備份在 `dist.bak-v1.6-20261217`。

## 第二步：每人 2 個 Java 合併成 1 個（2026-12-17，v1.8 已上線）
- 2026-12-17 使用者同意後：共用主機已換 v1.8（舊版備份 `C:\Users\s1201\ERP搜尋主機.bak-v1.7-20261217`，退回方法同上：關 ERP搜尋.exe → 複製回去 → 執行排程）；GitHub v1.8 已發布（commit dc60c44，zip＋APK 1.8／code 8，同金鑰）。
- `ErpServer.java` 新增多通道模式 `ErpServer mux <N>`：一個 JVM 開 N 條 JDBC 連線，每條一個執行緒。請求 `<通道>\t<最多列數>\t<SQL>`；回應分塊 `<通道>\t<位元組數>\n`＋內容，同通道的塊接起來與舊協定內容相同。仍是邊讀邊輸出（約 32K 字一塊），不整批暫存。不帶參數＝舊單通道協定（保留相容）。
- `erp_client.py`：新增 `_Mux`（一個 Java 程序＋背景執行緒依通道分送）與 `open_erps(n, cred)`；`Erp` 變成一條通道，介面不變（`q`、`p`、`close`），另加 `revive()`。`Erp(cred)` 單獨用時開 1 通道的服務。
- `erp_live.py`：`Live` 改用 `open_erps(workers, cred)`（先登入第 0 條，其餘背景登入），`_new_erp` 改名 `_retry(fn)`；服務掛掉時 `e.revive()` 重開一次，所有通道一起恢復。
- 分享版（src）與 skill 版（`skills\erp-graph\scripts`，含 `java\ErpServer*.class` 已重新編譯）都改了，`.class` 多了內部類別檔（`ErpServer$Chan.class` 等），build.ps1 照舊會全部編進 runtime。
- 版號 1.8；手機版程式不用改，APK 只升 1.8／code 8。

### 實測（真實 ERP，workers=2、cache=False，同共用主機設定）
| | v1.7（2 個 JVM） | v1.8（1 個 JVM） |
|---|---|---|
| Java 程序數 | 2 | 1 |
| 工作集（結束時／尖峰） | 169／172 MB | 87／91 MB |
| 私有記憶體（結束時／尖峰） | 308／312 MB | 156／160 MB |
| 總時間 | 218 秒 | 119 秒（舊版先跑，ERP 端可能有暖機，只能說不會變慢） |

並行比對：8 組搜尋（含日期區間、排除字、類別、不限筆數）、22 筆明細與關聯、Excel 匯出兩頁、10 萬列大查詢（排序後雜湊）、SQL 錯誤與非 SELECT 拒絕訊息、4 個查詢同時跑——新舊版**完全一致**。另測：把 Java 程序砍掉後下一個查詢自動重開並成功；`Live.close()` 後沒有殘留 java。用 v1.8 建置出來的 runtime 再查一次，結果與 v1.7 相同、只有 1 個 java（`ErpServer mux 2`，約 84 MB）。

### 備份與還原（第二步）
- 分享版：`src\ErpServer.java.bak-20261217b`、`src\erp_client.py.bak-20261217b`、`src\erp_live.py.bak-20261217b`、`src\updater.py.bak-20261217b`（1.7 版號）
- skill 版：`scripts\erp_client.py.bak-20261217b`、`scripts\erp_live.py.bak-20261217b`、`scripts\java\ErpServer.java.bak-20261217b`、`ErpServer.class.bak-20261217b`（還原時把 `ErpServer$*.class` 刪掉也可以，留著無害）
- v1.7 成品（zip＋APK＋dist\ERP搜尋）：`dist.bak-v1.7-20261217`
