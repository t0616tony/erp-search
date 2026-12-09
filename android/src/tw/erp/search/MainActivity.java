package tw.erp.search;

import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Bundle;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.ResultSetMetaData;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.LinkedBlockingQueue;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * ERP 搜尋（手機版）：畫面與搜尋邏輯在 assets（WebView），這裡只負責
 *  1) 用 jt400 連 AS/400（唯讀，連線池 4 條），2) 帳密以 Android Keystore 加密存在本機，3) 匯出檔案。
 * 只允許單一 SELECT/WITH/VALUES，連線設 readOnly，與桌面版 ErpServer 相同。
 */
public class MainActivity extends Activity {
    static final String DEFAULT_HOST = "192.168.2.8";
    static final int WORKERS = 4;
    static final String KEY_ALIAS = "erp_cred";

    WebView web;
    // 連線池放在 static：畫面重建（旋轉、深色模式切換）時不用重新登入
    static final ExecutorService ex = Executors.newCachedThreadPool();
    static final ConcurrentHashMap<String, String> results = new ConcurrentHashMap<>();
    static volatile LinkedBlockingQueue<Connection> pool;
    static volatile List<Connection> all = new ArrayList<>();
    String pendingSave;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        System.setProperty("com.ibm.as400.access.AS400.guiAvailable", "false");
        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(true);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) { return true; }  // 不開外部網頁
        });
        web.addJavascriptInterface(new Bridge(), "Native");
        web.loadUrl("file:///android_asset/index.html");
        setContentView(web);
    }

    @Override
    public void onBackPressed() {
        web.evaluateJavascript("goBack()", v -> { if (!"true".equals(v)) finish(); });
    }

    @Override
    protected void onDestroy() {
        if (isFinishing()) closeAll();
        web.removeJavascriptInterface("Native");
        web.destroy();
        super.onDestroy();
    }

    void js(String code) { runOnUiThread(() -> { if (!isDestroyed()) web.evaluateJavascript(code, null); }); }

    static String q(String s) {  // 給 JS 的字串常值
        return "'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ").replace("\r", " ").replace("\u2028", " ").replace("\u2029", " ") + "'";
    }

    // ------------------------------------------------------------------ 帳密（Android Keystore AES-GCM）
    SharedPreferences prefs() { return getSharedPreferences("erp", MODE_PRIVATE); }

    SecretKey key() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        if (ks.containsAlias(KEY_ALIAS)) return ((KeyStore.SecretKeyEntry) ks.getEntry(KEY_ALIAS, null)).getSecretKey();
        KeyGenerator kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        kg.init(new KeyGenParameterSpec.Builder(KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        return kg.generateKey();
    }

    void saveCred(String user, String pw) throws Exception {
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.ENCRYPT_MODE, key());
        byte[] ct = c.doFinal((user + "\n" + pw).getBytes(StandardCharsets.UTF_8));
        prefs().edit().putString("user", user)
                .putString("cred", Base64.encodeToString(c.getIV(), Base64.NO_WRAP) + ":" + Base64.encodeToString(ct, Base64.NO_WRAP)).apply();
    }

    String[] loadCred() {
        String v = prefs().getString("cred", null);
        if (v == null) return null;
        try {
            String[] p = v.split(":");
            Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
            c.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, Base64.decode(p[0], Base64.NO_WRAP)));
            String s = new String(c.doFinal(Base64.decode(p[1], Base64.NO_WRAP)), StandardCharsets.UTF_8);
            int i = s.indexOf('\n');
            return i < 0 ? null : new String[]{s.substring(0, i), s.substring(i + 1)};
        } catch (Exception e) {
            return null;
        }
    }

    String host() { return prefs().getString("host", DEFAULT_HOST); }

    // ------------------------------------------------------------------ 連線
    Connection open(String host, String user, String pw) throws Exception {
        com.ibm.as400.access.AS400 sys = new com.ibm.as400.access.AS400(host, user, pw.toCharArray());
        sys.setServicePort(com.ibm.as400.access.AS400.SIGNON, 8476);
        sys.setServicePort(com.ibm.as400.access.AS400.DATABASE, 8471);
        Connection c = new com.ibm.as400.access.AS400JDBCDriver().connect(sys);
        c.setReadOnly(true);
        return c;
    }

    void closeAll() {
        for (Connection c : all) { try { c.close(); } catch (Exception ignored) { } }
        all = new ArrayList<>();
        pool = null;
    }

    static boolean isLoginError(String m) {
        String low = m.toLowerCase();
        return low.contains("password") || low.contains("user id") || low.contains("userid") || m.contains("密碼") || low.contains("disabled");
    }

    void connect() {
        closeAll();
        String[] cred = loadCred();
        if (cred == null) { js("Native_conn('needcred','')"); return; }
        String host = host();
        // 先確認連得到主機（不在公司網路時快速失敗，不要卡很久）
        try (Socket sk = new Socket()) {
            sk.connect(new InetSocketAddress(host, 8476), 5000);
        } catch (Exception e) {
            js("Native_conn('err'," + q("連不上 ERP 主機 " + host + "，請確認手機已連公司 Wi-Fi 或 VPN") + ")");
            return;
        }
        List<Connection> conns = new ArrayList<>();
        try {
            conns.add(open(host, cred[0], cred[1]));   // 先登入一條：帳密錯時只失敗一次，避免帳號被鎖
            List<Future<Connection>> fs = new ArrayList<>();
            for (int i = 1; i < WORKERS; i++) fs.add(ex.submit(() -> open(host, cred[0], cred[1])));
            for (Future<Connection> f : fs) conns.add(f.get());
        } catch (Throwable e) {
            for (Connection c : conns) { try { c.close(); } catch (Exception ignored) { } }
            Throwable t = e.getCause() != null && !(e instanceof SQLException) ? e.getCause() : e;
            String m = String.valueOf(t.getMessage() != null ? t.getMessage() : t);
            js("Native_conn(" + (isLoginError(m) ? "'loginfail'," : "'err',") + q(m) + ")");
            return;
        }
        all = conns;
        pool = new LinkedBlockingQueue<>(conns);
        js("Native_conn('ok','')");
    }

    static String clean(String v) {
        return v == null ? "" : v.trim().replace('\t', ' ').replace('\n', ' ').replace('\r', ' ');
    }

    /** 回傳：欄名列（Tab 分隔）＋每列一行；格式同桌面版 ErpServer。 */
    String runQuery(String sql, int max) throws Exception {
        String low = sql.trim().toLowerCase();
        if (!(low.startsWith("select") || low.startsWith("with") || low.startsWith("values")) || sql.indexOf(';') >= 0)
            throw new Exception("REFUSED: 只允許單一 SELECT");
        LinkedBlockingQueue<Connection> p = pool;
        if (p == null) throw new Exception("尚未連線 ERP");
        Connection c = p.take();
        try {
            for (int attempt = 0; ; attempt++) {
                try (Statement st = c.createStatement()) {
                    if (max > 0) st.setMaxRows(max);
                    st.setFetchSize(500);
                    try (ResultSet rs = st.executeQuery(sql)) {
                        ResultSetMetaData m = rs.getMetaData();
                        int n = m.getColumnCount();
                        StringBuilder b = new StringBuilder();
                        for (int i = 1; i <= n; i++) { if (i > 1) b.append('\t'); b.append(m.getColumnLabel(i)); }
                        while (rs.next()) {
                            b.append('\n');
                            for (int i = 1; i <= n; i++) { if (i > 1) b.append('\t'); b.append(clean(rs.getString(i))); }
                        }
                        return b.toString();
                    }
                } catch (SQLException e) {
                    boolean lost = "08003".equals(e.getSQLState()) || "08S01".equals(e.getSQLState()) || c.isClosed();
                    if (!lost || attempt > 0) throw e;
                    try { c.close(); } catch (Exception ignored) { }   // 斷線（例如手機休眠後）→ 重連一次
                    String[] cred = loadCred();
                    if (cred == null) throw e;
                    Connection nc = open(host(), cred[0], cred[1]);
                    List<Connection> na = new ArrayList<>(all);
                    na.remove(c); na.add(nc); all = na;
                    c = nc;
                }
            }
        } finally {
            p.offer(c);
        }
    }

    // ------------------------------------------------------------------ 匯出（系統「儲存為」）
    @Override
    protected void onActivityResult(int req, int res, Intent data) {
        super.onActivityResult(req, res, data);
        if (req != 7) return;
        String content = pendingSave; pendingSave = null;
        if (res != RESULT_OK || data == null || data.getData() == null || content == null) { js("Native_saved(false,'已取消')"); return; }
        Uri uri = data.getData();
        ex.submit(() -> {
            try (OutputStream o = getContentResolver().openOutputStream(uri)) {
                o.write(new byte[]{(byte) 0xEF, (byte) 0xBB, (byte) 0xBF});   // UTF-8 BOM：Excel 才不會亂碼
                o.write(content.getBytes(StandardCharsets.UTF_8));
                js("Native_saved(true,'')");
            } catch (Exception e) {
                js("Native_saved(false," + q(String.valueOf(e.getMessage())) + ")");
            }
        });
    }

    // ------------------------------------------------------------------ 給 JS 呼叫
    class Bridge {
        @JavascriptInterface public String getUser() { return prefs().getString("user", ""); }
        @JavascriptInterface public String getHost() { return host(); }
        @JavascriptInterface public String version() { try { return getPackageManager().getPackageInfo(getPackageName(), 0).versionName; } catch (Exception e) { return ""; } }

        @JavascriptInterface public void saveCred(String user, String pw, String host) {
            ex.submit(() -> {
                try {
                    String h = host == null || host.trim().isEmpty() ? DEFAULT_HOST : host.trim();
                    prefs().edit().putString("host", h).apply();
                    MainActivity.this.saveCred(user.trim().toUpperCase(), pw);
                    connect();
                } catch (Exception e) {
                    js("Native_conn('err'," + q("帳密儲存失敗：" + e.getMessage()) + ")");
                }
            });
        }

        @JavascriptInterface public void connect() {
            LinkedBlockingQueue<Connection> p = pool;
            if (p != null && !all.isEmpty()) { js("Native_conn('ok','')"); return; }   // 已有連線（畫面重建）→ 直接沿用
            ex.submit(MainActivity.this::connect);
        }

        @JavascriptInterface public void query(String id, String sql, int max) {
            ex.submit(() -> {
                boolean ok;
                try { results.put(id, runQuery(sql, max)); ok = true; }
                catch (Throwable e) { results.put(id, String.valueOf(e.getMessage() != null ? e.getMessage() : e)); ok = false; }
                js("Native_done(" + q(id) + "," + ok + ")");
            });
        }

        @JavascriptInterface public String take(String id) { String v = results.remove(id); return v == null ? "" : v; }

        @JavascriptInterface public void saveFile(String name, String content) {
            runOnUiThread(() -> {
                pendingSave = content;
                Intent i = new Intent(Intent.ACTION_CREATE_DOCUMENT);
                i.addCategory(Intent.CATEGORY_OPENABLE);
                i.setType("text/csv");
                i.putExtra(Intent.EXTRA_TITLE, name);
                startActivityForResult(i, 7);
            });
        }
    }
}
