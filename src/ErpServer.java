import java.sql.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.*;

// 常駐唯讀查詢服務（給 ERP 搜尋 GUI 用），保持 JDBC 連線，省掉每次啟動 JVM＋登入的時間。
// 帳密由環境變數 ERPUSER/ERPPW 傳入，不輸出。只允許 SELECT/WITH/VALUES、不得含分號；連線設 readOnly。
//
// 單通道模式（不帶參數，舊協定）：stdin/stdout，UTF-8，一行一個請求
//   請求：<最多列數>\t<SQL（單行）>
//   回應：欄名列(Tab 分隔)、資料列…，最後一行 "\u001eEND\t<列數>\t<毫秒>"；錯誤時回 "\u001eERR\t<訊息>"
//
// 多通道模式（參數 mux <N>，2026-12-17）：一個 JVM 開 N 條 JDBC 連線，每條一個執行緒，省掉多開 JVM 的記憶體。
//   啟動：先登入第 0 條，成功印一行 "\u001eREADY"（失敗印 "\u001eERR\t…" 後結束），其餘各條在背景登入。
//   請求：<通道>\t<最多列數>\t<SQL（單行）>
//   回應：分塊輸出，每塊 "<通道>\t<位元組數>\n" 接著該數量的 UTF-8 位元組；把同一通道的塊接起來，
//         內容與單通道模式的回應相同。每塊都在整行結尾切開，約 32K 字一塊（不整批暫存）。
public class ErpServer {

    interface Sink { void print(String s) throws IOException; void row() throws IOException; }

    static class Chan {
        final int id;
        Connection conn;
        Chan(int id) { this.id = id; }

        Connection conn() throws Exception {
            if (conn != null && !conn.isClosed()) return conn;
            String host = System.getenv().getOrDefault("ERPHOST", "192.168.2.8");
            com.ibm.as400.access.AS400 sys = new com.ibm.as400.access.AS400(host, System.getenv("ERPUSER"), System.getenv("ERPPW").toCharArray());
            sys.setGuiAvailable(false);
            sys.setServicePort(com.ibm.as400.access.AS400.SIGNON, 8476);
            sys.setServicePort(com.ibm.as400.access.AS400.DATABASE, 8471);
            // 2026-12-14 穩定性：socket 逾時 120 秒（連線卡住不會永遠等）、block size 512KB（大量資料少來回）
            java.util.Properties p = new java.util.Properties();
            p.setProperty("socket timeout", "120000");
            p.setProperty("block size", "512");
            p.setProperty("prefetch", "true");
            conn = new com.ibm.as400.access.AS400JDBCDriver().connect(sys, p, null);
            conn.setReadOnly(true);
            return conn;
        }

        void close() { try { if (conn != null) conn.close(); } catch (Exception ig) {} conn = null; }

        // 執行一個請求並把回應寫到 out（格式見檔頭）。
        // 2026-12-17：邊讀邊輸出（不整批暫存），大量資料不會撐爆記憶體，JVM 可用小 heap。
        // 只有在還沒輸出任何東西前出錯才重連重試，所以不會重複輸出欄名列；輸出途中出錯就回 ERR（呼叫端會丟例外）。
        void handle(int max, String sql, Sink out) throws IOException {
            String low = sql.toLowerCase();
            if (!(low.startsWith("select") || low.startsWith("with") || low.startsWith("values")) || sql.indexOf(';') >= 0) {
                out.print("\u001eERR\tREFUSED: 只允許單一 SELECT\n"); return;
            }
            long t0 = System.currentTimeMillis();
            for (int attempt = 0; attempt < 2; attempt++) {
                boolean started = false;
                java.util.concurrent.ScheduledFuture<?> wd = null; final boolean[] cut = {false};
                try (Statement st = conn().createStatement()) {
                    if (max > 0) st.setMaxRows(max);
                    st.setFetchSize(1000);
                    st.setQueryTimeout(90);   // 單一查詢最多 90 秒（IBM i 上是預估時間上限，不會中途取消）
                    // 2026-12-24：超過 100 秒主動叫 ERP 取消這個查詢（只取消自己送出的這一個），避免逾時後主機端還繼續跑、疊加變慢
                    final Statement fst = st;
                    wd = WATCHDOG.schedule(() -> { cut[0] = true; try { fst.cancel(); } catch (Exception ig) {} }, CANCEL_SEC, java.util.concurrent.TimeUnit.SECONDS);
                    try (ResultSet rs = st.executeQuery(sql)) {
                        ResultSetMetaData m = rs.getMetaData();
                        int n = m.getColumnCount();
                        StringBuilder b = new StringBuilder();
                        for (int i = 1; i <= n; i++) { if (i > 1) b.append('\t'); b.append(m.getColumnLabel(i)); }
                        int rows = 0;
                        while (rs.next()) {
                            if (!started) { out.print(b.toString()); out.print("\n"); b.setLength(0); started = true; }
                            for (int i = 1; i <= n; i++) { if (i > 1) out.print("\t"); out.print(clean(rs.getString(i))); }
                            out.print("\n"); rows++; out.row();
                        }
                        if (!started) { out.print(b.toString()); out.print("\n"); }
                        out.print("\u001eEND\t" + rows + "\t" + (System.currentTimeMillis() - t0) + "\n");
                    }
                    if (wd != null) wd.cancel(false);
                    return;
                } catch (SQLException e) {
                    if (wd != null) wd.cancel(false);
                    if (cut[0]) { if (started) out.print("\n"); out.print("\u001eERR\t查詢超過 " + CANCEL_SEC + " 秒，已通知 ERP 取消（請縮小條件）\n"); return; }
                    String stt = e.getSQLState() == null ? "" : e.getSQLState();
                    boolean lost = stt.startsWith("08") || (conn != null && isClosed(conn));
                    if (lost && attempt == 0 && !started) { close(); continue; }  // 斷線重連一次
                    if (started) out.print("\n");
                    out.print("\u001eERR\t" + clean(e.getMessage()) + "\n");
                    return;
                } catch (Exception e) {
                    if (wd != null) wd.cancel(false);
                    if (attempt == 0 && !started) { close(); continue; }  // 重新登入一次
                    if (started) out.print("\n");
                    out.print("\u001eERR\t" + clean(String.valueOf(e)) + "\n");
                    return;
                }
            }
        }
    }

    static final long CANCEL_SEC = Long.parseLong(System.getenv().getOrDefault("ERP_CANCEL_SEC", "100"));
    static final java.util.concurrent.ScheduledExecutorService WATCHDOG = java.util.concurrent.Executors.newScheduledThreadPool(1, r -> { Thread t = new Thread(r, "cancel-watchdog"); t.setDaemon(true); return t; });

    static boolean isClosed(Connection c) { try { return c.isClosed(); } catch (Exception e) { return true; } }

    static String clean(String v) {
        return v == null ? "" : v.trim().replace('\t', ' ').replace('\n', ' ').replace('\r', ' ');
    }

    public static void main(String[] args) throws Exception {
        if (args.length >= 2 && args[0].equals("mux")) { mux(Integer.parseInt(args[1])); return; }
        single();
    }

    // ---------------- 單通道（舊協定，保留相容）
    static void single() throws Exception {
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        PrintWriter pw = new PrintWriter(new BufferedWriter(new OutputStreamWriter(System.out, StandardCharsets.UTF_8)), false);
        Sink out = new Sink() { public void print(String s) { pw.print(s); } public void row() {} };
        Chan c = new Chan(0);
        try { c.conn(); pw.print("\u001eREADY\n"); } catch (Exception e) { pw.print("\u001eERR\t連線失敗: " + clean(e.getMessage()) + "\n"); }
        pw.flush();
        String line;
        while ((line = in.readLine()) != null) {
            int t = line.indexOf('\t');
            if (t < 0) { pw.print("\u001eERR\t格式錯誤\n"); pw.flush(); continue; }
            c.handle(Integer.parseInt(line.substring(0, t).trim()), line.substring(t + 1).trim(), out);
            pw.flush();
        }
        c.close();
    }

    // ---------------- 多通道
    static OutputStream OUT;

    static void frame(int ch, StringBuilder sb) throws IOException {
        if (sb.length() == 0) return;
        byte[] b = sb.toString().getBytes(StandardCharsets.UTF_8);
        sb.setLength(0);
        synchronized (ErpServer.class) {
            OUT.write((ch + "\t" + b.length + "\n").getBytes(StandardCharsets.US_ASCII));
            OUT.write(b);
            OUT.flush();
        }
    }

    static void mux(int n) throws Exception {
        OUT = new BufferedOutputStream(new FileOutputStream(FileDescriptor.out), 1 << 16);
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        Chan[] ch = new Chan[n];
        for (int i = 0; i < n; i++) ch[i] = new Chan(i);
        // 先登入第 0 條：帳密錯時只失敗一次，避免多條同時登入導致帳號被鎖
        try { ch[0].conn(); OUT.write("\u001eREADY\n".getBytes(StandardCharsets.UTF_8)); OUT.flush(); }
        catch (Exception e) {
            OUT.write(("\u001eERR\t連線失敗: " + clean(e.getMessage()) + "\n").getBytes(StandardCharsets.UTF_8));
            OUT.flush(); System.exit(1);
        }
        @SuppressWarnings("unchecked")
        BlockingQueue<String>[] qs = new BlockingQueue[n];
        for (int i = 0; i < n; i++) {
            final Chan c = ch[i];
            final BlockingQueue<String> q = qs[i] = new LinkedBlockingQueue<>();
            Thread th = new Thread(() -> {
                if (c.id > 0) { try { c.conn(); } catch (Exception ig) { c.close(); } }   // 背景先登入；失敗就等查詢時再連
                final StringBuilder sb = new StringBuilder();
                Sink out = new Sink() {
                    public void print(String s) { sb.append(s); }
                    public void row() throws IOException { if (sb.length() >= 32768) frame(c.id, sb); }
                };
                try {
                    while (true) {
                        String req = q.take();
                        int t = req.indexOf('\t');
                        int max = -1;
                        try { if (t > 0) max = Integer.parseInt(req.substring(0, t).trim()); } catch (NumberFormatException ig) {}
                        if (max < 0) out.print("\u001eERR\t格式錯誤\n");
                        else c.handle(max, req.substring(t + 1).trim(), out);
                        frame(c.id, sb);
                    }
                } catch (Exception e) { /* stdout 關閉或中斷：結束 */ }
            }, "ch" + i);
            th.setDaemon(true);
            th.start();
        }
        String line;
        while ((line = in.readLine()) != null) {
            int t = line.indexOf('\t');
            int c = -1;
            try { if (t > 0) c = Integer.parseInt(line.substring(0, t).trim()); } catch (NumberFormatException ig) {}
            if (c < 0 || c >= n) continue;   // 通道錯誤：無處回應，略過（呼叫端不會送出這種請求）
            qs[c].put(line.substring(t + 1));
        }
        for (Chan c : ch) c.close();
        System.exit(0);
    }
}
