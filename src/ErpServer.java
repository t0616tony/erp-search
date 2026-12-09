import java.sql.*;
import java.io.*;
import java.nio.charset.StandardCharsets;

// 常駐唯讀查詢服務（給 ERP 搜尋 GUI 用），保持一條 JDBC 連線，省掉每次啟動 JVM＋登入的時間。
// 通訊協定（stdin/stdout，UTF-8，一行一個請求）：
//   請求：<最多列數>\t<SQL（單行）>
//   回應：欄名列(Tab 分隔)、資料列…，最後一行 "\u001eEND\t<列數>\t<毫秒>"；錯誤時回 "\u001eERR\t<訊息>"
// 只允許 SELECT/WITH/VALUES、不得含分號；連線設 readOnly。帳密由環境變數 ERPUSER/ERPPW 傳入，不輸出。
public class ErpServer {
    static Connection conn;

    static Connection conn() throws Exception {
        if (conn != null && !conn.isClosed()) return conn;
        String host = System.getenv().getOrDefault("ERPHOST", "192.168.2.8");
        com.ibm.as400.access.AS400 sys = new com.ibm.as400.access.AS400(host, System.getenv("ERPUSER"), System.getenv("ERPPW").toCharArray());
        sys.setGuiAvailable(false);
        sys.setServicePort(com.ibm.as400.access.AS400.SIGNON, 8476);
        sys.setServicePort(com.ibm.as400.access.AS400.DATABASE, 8471);
        conn = new com.ibm.as400.access.AS400JDBCDriver().connect(sys);
        conn.setReadOnly(true);
        return conn;
    }

    static String clean(String v) {
        return v == null ? "" : v.trim().replace('\t', ' ').replace('\n', ' ').replace('\r', ' ');
    }

    public static void main(String[] args) throws Exception {
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        PrintWriter out = new PrintWriter(new BufferedWriter(new OutputStreamWriter(System.out, StandardCharsets.UTF_8)), false);
        try { conn(); out.println("\u001eREADY"); } catch (Exception e) { out.println("\u001eERR\t連線失敗: " + clean(e.getMessage())); }
        out.flush();
        String line;
        while ((line = in.readLine()) != null) {
            int t = line.indexOf('\t');
            if (t < 0) { out.println("\u001eERR\t格式錯誤"); out.flush(); continue; }
            int max = Integer.parseInt(line.substring(0, t).trim());
            String sql = line.substring(t + 1).trim();
            String low = sql.toLowerCase();
            if (!(low.startsWith("select") || low.startsWith("with") || low.startsWith("values")) || sql.indexOf(';') >= 0) {
                out.println("\u001eERR\tREFUSED: 只允許單一 SELECT"); out.flush(); continue;
            }
            long t0 = System.currentTimeMillis();
            for (int attempt = 0; attempt < 2; attempt++) {
                try (Statement st = conn().createStatement()) {
                    if (max > 0) st.setMaxRows(max);
                    st.setFetchSize(500);
                    try (ResultSet rs = st.executeQuery(sql)) {
                        ResultSetMetaData m = rs.getMetaData();
                        int n = m.getColumnCount();
                        StringBuilder h = new StringBuilder();
                        for (int i = 1; i <= n; i++) { if (i > 1) h.append('\t'); h.append(m.getColumnLabel(i)); }
                        out.println(h);
                        int rows = 0;
                        while (rs.next()) {
                            StringBuilder b = new StringBuilder();
                            for (int i = 1; i <= n; i++) { if (i > 1) b.append('\t'); b.append(clean(rs.getString(i))); }
                            out.println(b); rows++;
                        }
                        out.println("\u001eEND\t" + rows + "\t" + (System.currentTimeMillis() - t0));
                    }
                    break;
                } catch (SQLException e) {
                    boolean lost = "08003".equals(e.getSQLState()) || "08S01".equals(e.getSQLState()) || (conn != null && conn.isClosed());
                    if (lost && attempt == 0) { try { conn.close(); } catch (Exception ig) {} conn = null; continue; }  // 斷線重連一次
                    out.println("\u001eERR\t" + clean(e.getMessage()));
                    break;
                } catch (Exception e) {
                    out.println("\u001eERR\t" + clean(String.valueOf(e)));
                    break;
                }
            }
            out.flush();
        }
        if (conn != null) conn.close();
    }
}
