# -*- coding: utf-8 -*-
# ERP 即時搜尋：直接查 AS/400 DB2 for i（PRDDTA 現行檔，唯讀 SELECT）。
# 給桌面 GUI（erp_search_gui.py）與命令列（erp-graph.ps1 -Q / -Id）共用。
#
# 速度設計（2026-12-03 實測）：
#  - 一般單據表（2～10 萬筆）直接 %關鍵字% 比對，約 0.5～2 秒。
#  - 庫存異動 IMITHP 52 萬筆，%LIKE% 全表掃描要 10 秒以上，所以只對單號/採購單/料號做「前綴」比對，
#    中文（品名/部門/倉庫/異動別）先在本機主檔快取換成代號再用 IN 查（走索引，0.1～1 秒）。
#  - 名稱解析（廠商/員工/部門/倉庫/異動別/品名）用啟動時載入的主檔快取，不再 JOIN。
#  - 開 N 條連線（ErpServer 常駐）平行查各類別。
import os, re, sys, json, io, threading, queue
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from erp_client import Erp, ErpError, lit, like

ESC = " ESCAPE '!'"
NOTVOID = "({a}.{c} IS NULL OR {a}.{c}<>'Y')"

def ymd(s):
    s = (s or '').strip()
    return s[0:4] + '/' + s[4:6] + '/' + s[6:8] if len(s) == 8 and s.isdigit() else s

def is_code(w):
    """看起來像單號/代號（英數、- . /），可用前綴比對。"""
    return bool(re.fullmatch(r'[A-Za-z0-9\-./]+', w))

def num(s):
    s = str(s).strip()
    return s if re.fullmatch(r'\d+(\.\d+)?', s) else lit(s)

# ------------------------------------------------------------------ 主檔快取
class Masters:
    def __init__(self, erp):
        q = erp.q
        self.party = {r['UTOBNO']: (r['UTOBCN'], r['UTOBCA']) for r in q("SELECT UTOBNO,UTOBCN,UTOBCA FROM PRDDTA.UTOBJP")}
        self.emp = {r['HREMNO']: r['HRECNM'] for r in q("SELECT HREMNO,HRECNM FROM PRDDTA.HREPMP")}
        self.dept_cc, self.dept_code = {}, {}
        for r in q("SELECT HRCPCD,HRDEPT,HRDPNM,HRDPAB FROM PRDDTA.HRDPTP"):
            if not r['HRDEPT']: continue
            self.dept_cc[(r['HRCPCD'], r['HRDEPT'])] = (r['HRDPNM'], r['HRDPAB'])
            if r['HRDPNM']: self.dept_code.setdefault(r['HRDEPT'], {}).setdefault(r['HRDPNM'], r['HRDPAB'])
        self.dept_leg = {}
        for sql in ("SELECT HRDEPT,HRDPNM FROM PRDDTA.HRDPTP0620 WHERE HRCPCD='SDTI'", "SELECT HRDEPT,HRDPNM FROM PRDDTA1228.HRDPTP WHERE HRCPCD='SDTI'", "SELECT HRDEPT,HRDPNM FROM SDTLIB.HRDPTP WHERE HRCPCD='SDTI'"):
            try:
                for r in q(sql):
                    if r['HRDEPT'] and r['HRDPNM']: self.dept_leg.setdefault(r['HRDEPT'], r['HRDPNM'])
            except Exception: pass
        self.wh = {r['PRWHSC']: r['PRWHSD'] for r in q("SELECT PRWHSC,PRWHSD FROM PRDDTA.PRWHSP")}
        for r in q("SELECT IMWHCD,IMWHNM FROM PRDDTA.IMWHSP"):
            if r['IMWHCD'] and not self.wh.get(r['IMWHCD']): self.wh[r['IMWHCD']] = r['IMWHNM']
        self.mv = {(r['IMTHTX'], r['IMTHTY']): r['IMTXDS'] for r in q("SELECT IMTHTX,IMTHTY,IMTXDS FROM PRDDTA.IMTXCP")}
        self.item = {r['IMITNO']: (r['IMICDS'], r['IMISPC']) for r in q("SELECT IMITNO,IMICDS,IMISPC FROM PRDDTA.IMITMP")}

    # 名稱
    def pname(self, c): t = self.party.get(c); return (t[1] or t[0]) if t else ''
    def pfull(self, c): t = self.party.get(c); return t[0] if t else ''
    def ename(self, c): return self.emp.get(c, '')
    def whname(self, c): return self.wh.get(c, c)
    def iname(self, c): t = self.item.get(c); return t[0] if t else ''
    def dname(self, cp, code):
        """部門名：公司別＋代號 → 只用代號（多名以 / 串接）→ 保留原代號。"""
        if not code: return ''
        t = self.dept_cc.get((cp, code))
        if t and t[0]: return t[0]
        d = self.dept_code.get(code)
        if d: return '/'.join(sorted(d))
        return self.dept_leg.get(code, code)

    # 關鍵字 → 代號清單（給 IN 用）
    def _m(self, w, pairs):
        w = w.upper()
        return sorted({k for k, txt in pairs if w in txt.upper()})
    def party_codes(self, w): return self._m(w, ((k, f"{k} {v[0]} {v[1]}") for k, v in self.party.items()))
    def emp_codes(self, w):   return self._m(w, ((k, f"{k} {v}") for k, v in self.emp.items()))
    def dept_codes(self, w):
        pairs = [((k[1]), f"{v[0]} {v[1]}") for k, v in self.dept_cc.items()]
        return self._m(w, pairs) + ([w.upper()] if is_code(w) else [])
    def wh_codes(self, w):    return self._m(w, ((k, f"{k} {v}") for k, v in self.wh.items()))
    def item_codes(self, w):  return self._m(w, ((k, f"{v[0]} {v[1]}") for k, v in self.item.items()))
    def mv_codes(self, w):    return sorted({k[0] for k, v in self.mv.items() if w in v})

def inlist(col, codes, cap=1000):
    codes = codes[:cap]
    return f"{col} IN ({','.join(lit(c) for c in codes)})" if codes else ''

# ------------------------------------------------------------------ 各類別定義
# key: 節點前綴；sel: 欄位；frm: FROM＋固定條件；dt: 日期欄；like: %比對% 欄；pref: 只做前綴比對的欄（大表）；
# codes: [(主檔種類, 欄位)] 由關鍵字換代號後 IN；order: 排序
T = {
 '請購': dict(key='REQ', dt='D.PRPRDT',
    sel="D.PRCPCD CP,D.PRPRNO NO,D.PRPRSQ SQ,D.PRPRDT DT,D.PRPRUR UR,D.PRRHDP DP,D.PRITMN ITM,D.PRITMD DSC,D.PRITMS SPC,D.PRDRQU QTY,D.PRDIUM UM,D.PRPONO PO,D.PRPOSQ POSQ,D.PRRLST ST",
    frm="PRDDTA.PRPRDP D WHERE " + NOTVOID.format(a='D', c='PRVVCD'),
    like=['D.PRPRNO', 'D.PRITMD', 'D.PRITMN', 'D.PRITMS', 'D.PRPONO'],
    codes=[('emp', 'D.PRPRUR'), ('dept', 'D.PRRHDP'), ('item', 'D.PRITMN')]),
 '物料請購': dict(key='MPR', dt='D.PORLDT',
    sel="D.POCPCD CP,D.POPRNO NO,D.PORLSQ SQ,D.PORLDT DT,D.PORHRQ UR,H.PORDPT DP,D.PORLIT ITM,D.POITNM DSC,D.POISPC SPC,D.PORLQY QTY,D.PORLUM UM,"
        "D.PORHAM AMT,D.PORLWH WH,D.PORLSV VD,D.PORLPO PO,D.PORLPL POSQ,D.PORLPQ POQ,D.PORLST ST,D.PORLDU DU,D.POBGNO BG",
    frm="PRDDTA.POPRLP D LEFT JOIN PRDDTA.POPRHP H ON H.POCPCD=D.POCPCD AND H.POPRNO=D.POPRNO WHERE " + NOTVOID.format(a='D', c='POVVCD'),
    like=['D.POPRNO', 'D.POITNM', 'D.PORLIT', 'D.POISPC', 'D.PORLPO'],
    codes=[('emp', 'D.PORHRQ'), ('dept', 'H.PORDPT'), ('item', 'D.PORLIT'), ('wh', 'D.PORLWH'), ('party', 'D.PORLSV')]),
 '採購': dict(key='PO', dt='D.PRPODT',
    sel="D.PRCPCD CP,D.PRPONO NO,D.PRPOSQ SQ,D.PRPODT DT,D.PRPRNO PR,D.PRPRSQ PRSQ,D.PRITMN ITM,D.PRITMD DSC,D.PRITMS SPC,D.PRPOVD VD,D.PRPOPU QTY,D.PRPOUM UM,D.PRPDSO AMT,D.PRPDIU RCV,D.PRPLST ST,D.PRRQDP RQ,H.PRPHDP PH",
    frm="PRDDTA.PRPODP D LEFT JOIN PRDDTA.PRPOHP H ON H.PRCPCD=D.PRCPCD AND H.PRPONO=D.PRPONO WHERE " + NOTVOID.format(a='D', c='PRVVCD'),
    like=['D.PRPONO', 'D.PRITMD', 'D.PRITMN', 'D.PRITMS', 'D.PRPRNO'],
    codes=[('party', 'D.PRPOVD'), ('dept', 'D.PRRQDP'), ('dept', 'H.PRPHDP'), ('item', 'D.PRITMN')]),
 '物料採購': dict(key='MPO', dt='D.POPODT',
    sel="D.POCPCD CP,D.POPONO NO,D.POPSEQ SQ,D.POPODT DT,D.POITEM ITM,D.POITNM DSC,D.POISPC SPC,D.POPOVD VD,D.POPOWH WH,D.POPDPT DP,D.POBUYR BY,D.POPOOQ QTY,D.POPOUM UM,D.PORHAM AMT,D.PODSTQ INQ,D.PORLNO PR,D.PORLSQ PRSQ,D.POPLST ST",
    frm="PRDDTA.POPOLP D WHERE " + NOTVOID.format(a='D', c='POVVCD'),
    like=['D.POPONO', 'D.POITNM', 'D.POITEM', 'D.POISPC', 'D.PORLNO'],
    codes=[('party', 'D.POPOVD'), ('emp', 'D.POBUYR'), ('dept', 'D.POPDPT'), ('item', 'D.POITEM'), ('wh', 'D.POPOWH')]),
 # 採購變更：物料採購單的變更歷史（POPHLP 明細＋POPHHP 主檔），第 0 版＝原始、第 1 版起＝變更後
 '採購變更': dict(key='MPH', dt='H.POMDDT',
    sel="L.POCPCD CP,L.POPONO NO,L.POPSEQ SQ,L.POVERS VR,H.POMDDT DT,L.POPODT PODT,L.POMDCD MD,L.POITEM ITM,L.POITNM DSC,L.POISPC SPC,L.POPOVD VD,"
        "L.POPOWH WH,L.POPDPT DP,L.POBUYR BY,L.POPOOQ QTY,L.POPOUM UM,L.POPOUP UP,L.PORHAM AMT,L.PORLNO PR,L.PORLSQ PRSQ,L.POPLST ST,L.POMDRS R1,H.POMDRS R2",
    frm="PRDDTA.POPHLP L LEFT JOIN PRDDTA.POPHHP H ON H.POCPCD=L.POCPCD AND H.POPONO=L.POPONO AND H.POVERS=L.POVERS WHERE 1=1",
    like=['L.POPONO', 'L.POITNM', 'L.POITEM', 'L.POISPC', 'L.PORLNO', 'L.POMDRS', 'H.POMDRS'],
    codes=[('party', 'L.POPOVD'), ('emp', 'L.POBUYR'), ('dept', 'L.POPDPT'), ('item', 'L.POITEM'), ('wh', 'L.POPOWH')]),
 '收驗': dict(key='RECV', dt='H.PRITDT',
    sel="D.PRCPCD CP,D.PRITNO NO,D.PRITSQ SQ,H.PRITDT DT,H.PRRIUR UR,H.PRVEND VD,H.PRDLNO DLNO,D.PRITMN ITM,D.PRITMD DSC,D.PRRIWU QTY,D.PRWHSC WH,D.PRINVO INV,D.PRPONO PO,D.PRPOSQ POSQ,P.PRRQDP RQ",
    frm="PRDDTA.PRRIDP D LEFT JOIN PRDDTA.PRRIHP H ON H.PRCPCD=D.PRCPCD AND H.PRITNO=D.PRITNO "
        "LEFT JOIN PRDDTA.PRPODP P ON P.PRCPCD=D.PRCPCD AND P.PRPONO=D.PRPONO AND P.PRPOSQ=D.PRPOSQ WHERE " + NOTVOID.format(a='D', c='PRVVCD'),
    like=['D.PRITNO', 'D.PRITMD', 'D.PRITMN', 'D.PRPONO', 'D.PRINVO', 'H.PRDLNO'],
    codes=[('emp', 'H.PRRIUR'), ('party', 'H.PRVEND'), ('dept', 'P.PRRQDP'), ('item', 'D.PRITMN'), ('wh', 'D.PRWHSC')]),
 # 請款：2026-12-09 起改查請款主檔 APPAHP（一張請款單一筆），發票在憑證檔 APPACP、來源單據在明細 APPADP
 '請款': dict(key='RPV', dt='H.APPMRD',
    sel="H.APCPCD CP,H.APPMNO NO,'' SQ,H.APPMRD DT,H.APPMST ST,H.APRQCD RQC,H.APRPTY TY,H.APOBNO OB,H.APPOVD VD,H.APPMRU UR,H.APMDPT DP,"
        "H.APTXID TAX,H.APCRCD CUR,H.APMTSO AMT,H.APRMK1 R1,H.APRMK2 R2,H.APAPNO APNO,H.APVONO VO,H.APMEPD PAYDT",
    frm="PRDDTA.APPAHP H WHERE " + NOTVOID.format(a='H', c='APVVCD'),
    like=['H.APPMNO', 'H.APRMK1', 'H.APRMK2'], pref=['H.APTXID', 'H.APAPNO', 'H.APVONO'],
    exists=[("H.APPMNO", "SELECT DISTINCT C.APPMNO K FROM PRDDTA.APPACP C WHERE C.APCFNO LIKE {v}")],  # 發票號碼
    codes=[('party', 'H.APOBNO'), ('party', 'H.APPOVD'), ('emp', 'H.APPMRU'), ('dept', 'H.APMDPT')]),
 '付款': dict(key='PAY', dt='H.APPYDT',
    sel="H.APCPCD CP,H.APPYNO NO,'' SQ,H.APPYDT DT,H.APOBCD OB,H.APCRCD CUR,H.APPTAM AMT,H.APPYTY TY,H.APDEPT DP,H.APVONO VO",
    frm="PRDDTA.APPYMP H WHERE 1=1",
    like=[], pref=['H.APPYNO', 'H.APVONO'],
    exists=[("H.APPYNO", "SELECT DISTINCT P.APPYNO K FROM PRDDTA.APPYDP P WHERE P.APNTNO LIKE {v}")],  # 票據號碼
    codes=[('party', 'H.APOBCD'), ('dept', 'H.APDEPT')]),
 '庫存異動': dict(key='IM', dt='D.IMTHDT',
    sel="D.IMCPCD CP,D.IMPLCD PL,D.IMTHNO NO,D.IMTHSQ SQ,D.IMTHDT DT,D.IMTHTX TX,D.IMTHTY TY,D.IMTHPD ITM,D.IMTHWH WH,D.IMTHDM DP,D.IMTHPO PO,D.IMTHPL POSQ,D.IMTSNO SNO,D.IMTHDN DN,D.IMTHUQ QTY",
    frm="PRDDTA.IMITHP D WHERE 1=1",
    like=[], pref=['D.IMTHNO', 'D.IMTHPO', 'D.IMTHPD'],
    codes=[('item', 'D.IMTHPD'), ('dept', 'D.IMTHDM'), ('wh', 'D.IMTHWH'), ('mv', 'D.IMTHTX')]),
}
T = {k: T[k] for k in ('請購', '物料請購', '採購', '物料採購', '採購變更', '收驗', '庫存異動', '請款', '付款')}   # 依流程排序
DOC_TYPES = list(T)

# 備註（2026-12-11）：ERP 的備註放在獨立備註檔，單頭備註序號=0（整張單）、明細備註序號=行號
#   事務：PRDDTA.PRRMKP（PRFLNM：PRD/PRH 請購、POD/POH 採購、RID 收驗）
#   物料：PRDDTA.PORMKP（POFLNM：PRL/PRH 物料請購、POL/POH 物料採購）
#   請款：明細 PRDDTA.APPADP.APTPMK（每行一個備註，整張請款單合併）
# (表, 公司欄, 單號欄, 序號欄, 備註欄, 備註序欄, 檔別欄, 檔別值, (單據公司欄, 單據單號欄, 單據序號欄))
RMK = {
 '請購':     ('PRDDTA.PRRMKP', 'PRCPCD', 'PRNONO', 'PRNOSQ', 'PRREMK', 'PRRMSQ', 'PRFLNM', ('PRD', 'PRH'), ('D.PRCPCD', 'D.PRPRNO', 'D.PRPRSQ')),
 '採購':     ('PRDDTA.PRRMKP', 'PRCPCD', 'PRNONO', 'PRNOSQ', 'PRREMK', 'PRRMSQ', 'PRFLNM', ('POD', 'POH'), ('D.PRCPCD', 'D.PRPONO', 'D.PRPOSQ')),
 '收驗':     ('PRDDTA.PRRMKP', 'PRCPCD', 'PRNONO', 'PRNOSQ', 'PRREMK', 'PRRMSQ', 'PRFLNM', ('RID',), ('D.PRCPCD', 'D.PRITNO', 'D.PRITSQ')),
 '物料請購': ('PRDDTA.PORMKP', 'POCPCD', 'PONONO', 'PONOSQ', 'POREMK', 'PORMSQ', 'POFLNM', ('PRL', 'PRH'), ('D.POCPCD', 'D.POPRNO', 'D.PORLSQ')),
 '物料採購': ('PRDDTA.PORMKP', 'POCPCD', 'PONONO', 'PONOSQ', 'POREMK', 'PORMSQ', 'POFLNM', ('POL', 'POH'), ('D.POCPCD', 'D.POPONO', 'D.POPSEQ')),
 '採購變更': ('PRDDTA.PORMKP', 'POCPCD', 'PONONO', 'PONOSQ', 'POREMK', 'PORMSQ', 'POFLNM', ('POL', 'POH'), ('L.POCPCD', 'L.POPONO', 'L.POPSEQ')),
 '請款':     ('PRDDTA.APPADP', 'APCPCD', 'APPMNO', None, 'APTPMK', 'APPMSQ', None, (), ('H.APCPCD', 'H.APPMNO', None)),
}

def chunks(xs, n=500):
    xs = list(xs)
    for i in range(0, len(xs), n): yield xs[i:i + n]
ALL_TYPES = DOC_TYPES + ['廠商', '品項', '倉庫', '人員', '部門']

class Live:
    def __init__(self, workers=4, on_status=None, cred=None):
        say = on_status or (lambda s: None)
        say('連線 ERP 中…')
        first = Erp(cred)  # 先登入一條：帳密錯時只失敗一次，避免多條同時登入導致帳號被鎖
        erps = [first]
        if workers > 1:
            try:
                with ThreadPoolExecutor(workers - 1) as ex:
                    erps += list(ex.map(lambda _: Erp(cred), range(workers - 1)))
            except Exception:
                for e in erps: e.close()
                raise
        self.pool = queue.Queue()
        for e in erps: self.pool.put(e)
        self.erps = erps
        say('載入主檔（廠商/員工/部門/倉庫/品名）…')
        self.m = self.run(Masters)
        self.ex = ThreadPoolExecutor(workers)
        self._rmk, self._rmk_at, self._rmk_lock = {}, 0, threading.Lock()
        say('載入備註…')
        self.load_rmk(force=True)

    def run(self, fn):
        e = self.pool.get()
        try: return fn(e)
        finally: self.pool.put(e)

    def q(self, sql, mx=0):
        return self.run(lambda e: e.q(sql, mx))

    def close(self):
        for e in self.erps: e.close()

    # ---------------- 條件
    def _kw_cond(self, t, w):
        """單一關鍵字在某類別的 OR 條件。"""
        d = T[t]; parts = []
        if is_code(w):
            # 單號/代號：ERP 存大寫，用「前綴」比對（可走索引；%..% 或 UPPER() 會全表掃描，慢 3～5 倍）
            pre = "'" + w.upper().replace("'", "''").replace('!', '!!').replace('%', '!%').replace('_', '!_') + "%'"
            for c in d.get('like', []) + d.get('pref', []): parts.append(f"{c} LIKE {pre}{ESC}")
            for col, sub in d.get('exists', []):   # 先查子表拿到單號清單再 IN（OR 裡放子查詢 DB2 會變很慢）
                ks = [r['K'] for r in self.q(sub.format(v=pre + ESC) + ' FETCH FIRST 1000 ROWS ONLY')]
                c = inlist(col, ks)
                if c: parts.append(c)
        else:
            lk = like(w)
            for c in d.get('like', []): parts.append(f"{c} LIKE {lk}{ESC}")
        c = self._rmk_cond(t, w)
        if c: parts.append(c)
        for kind, col in d.get('codes', []):
            codes = getattr(self.m, kind + '_codes')(w)
            if kind == 'item' and is_code(w) and col.startswith('D.IMTHPD'): continue  # 已用前綴
            c = inlist(col, codes)
            if c: parts.append(c)
        return '(' + ' OR '.join(parts) + ')' if parts else '(1=0)'

    # 備註整檔載入記憶體（約 10 萬筆、平行約 1 秒），搜尋直接在本機比對；超過 5 分鐘下次搜尋前重抓
    RMK_SQL = {
        'PRDDTA.PRRMKP': "SELECT PRFLNM FL,PRCPCD CP,PRNONO NO,PRNOSQ SQ,PRRMSQ RS,PRREMK RM FROM PRDDTA.PRRMKP WHERE PRREMK<>''",
        'PRDDTA.PORMKP': "SELECT POFLNM FL,POCPCD CP,PONONO NO,PONOSQ SQ,PORMSQ RS,POREMK RM FROM PRDDTA.PORMKP WHERE POREMK<>''",
        'PRDDTA.APPADP': "SELECT '' FL,APCPCD CP,APPMNO NO,0 SQ,APPMSQ RS,APTPMK RM FROM PRDDTA.APPADP WHERE APTPMK<>'' AND (APVVCD IS NULL OR APVVCD<>'Y')",
    }
    def load_rmk(self, force=False):
        import time
        if not force and self._rmk_at and time.time() - self._rmk_at < 300: return
        def one(tb):
            rows = self.q(self.RMK_SQL[tb])
            rows.sort(key=lambda r: (r['NO'], str(r['SQ']).strip().zfill(5), str(r['RS']).strip().zfill(5)))
            lst, idx = [], {}
            for r in rows:
                rm = (r['RM'] or '').strip()
                if not rm: continue
                k = (r['FL'], r['CP'], r['NO'], str(r['SQ']).strip())
                lst.append((k, rm.upper())); idx.setdefault(k, []).append(rm)
            return tb, (lst, idx)
        data = dict(self.ex.map(one, list(self.RMK_SQL)))
        with self._rmk_lock: self._rmk = data; self._rmk_at = time.time()

    def _rmk_hits(self, t, w):
        """備註含關鍵字的 (公司, 單號, 序號)；序號 0＝單頭備註（整張單）。"""
        d = RMK[t]; fls = d[7]; W = w.upper()
        lst = self._rmk.get(d[0], ([], {}))[0]
        return sorted({(cp, no, sq) for (fl, cp, no, sq), rm in lst if W in rm and (not fls or fl in fls)})

    def _rmk_cond(self, t, w):
        if t not in RMK: return ''
        hits = self._rmk_hits(t, w)
        if not hits: return ''
        ccp, cno, csq = RMK[t][8]
        docs = sorted({(cp, no) for cp, no, sq in hits if not csq or str(sq).strip() in ('0', '')})   # 單頭備註＝整張單
        docset = set(docs)
        lines = sorted({(cp, no, sq) for cp, no, sq in hits if csq and str(sq).strip() not in ('0', '') and (cp, no) not in docset})
        parts = []
        bycp = {}
        for cp, no in docs: bycp.setdefault(cp, []).append(no)
        if len(lines) > 400:   # 太多明細就放寬到整張單
            for cp, no, sq in lines: bycp.setdefault(cp, []).append(no)
            lines = []
        for cp, nos in bycp.items():
            parts.append(f"({ccp}={lit(cp)} AND {inlist(cno, sorted(set(nos)))})")
        for cp, no, sq in lines:
            parts.append(f"({ccp}={lit(cp)} AND {cno}={lit(no)} AND {csq}={num(sq)})")
        return '(' + ' OR '.join(parts) + ')' if parts else ''

    def attach_rmk(self, t, recs):
        """把備註放進每筆記錄的 meta['備註']（標題也附上前 24 字）。"""
        if t not in RMK or not recs: return recs
        d = RMK[t]; fls = d[7] or ('',); idx = self._rmk.get(d[0], ([], {}))[1]
        for r in recs:
            cp = r['raw'].get('CP', ''); no = r['code']; sq = str(r['seq']).strip()
            seen = []
            for fl in fls:
                for k in ((fl, cp, no, '0'),) + (((fl, cp, no, sq),) if d[3] and sq not in ('', '0') else ()):
                    for x in idx.get(k, []):
                        if x not in seen: seen.append(x)
            if seen:
                v = '；'.join(seen); r['meta']['備註'] = v
                r['title'] += f"  〔備註 {v[:24]}{'…' if len(v) > 24 else ''}〕"
        return recs

    def where(self, t, words, excl, d1, d2):
        """回傳條件 list；若某個關鍵字在此類別不可能符合，回傳 None（直接跳過，不查 ERP）。"""
        d = T[t]; conds = [self._kw_cond(t, w) for w in words]
        if '(1=0)' in conds: return None
        conds += ['NOT ' + self._kw_cond(t, w) for w in excl]
        if d1: conds.append(f"{d['dt']}>={int(d1)}")
        if d2: conds.append(f"{d['dt']}<={int(d2)}")
        return conds

    def fetch(self, t, conds, limit=0, order=None, rmk=True):
        d = T[t]
        sql = f"SELECT {d['sel']} FROM {d['frm']}" + ''.join(' AND ' + c for c in conds)
        sql += f" ORDER BY {order or d['dt'] + ' DESC'}"
        if limit: sql += f" FETCH FIRST {int(limit)} ROWS ONLY"
        recs = [self.rec(t, r) for r in self.q(sql)]
        return self.attach_rmk(t, recs) if rmk else recs

    # ---------------- 搜尋
    def search(self, text, ntype='全部', excl='', d1='', d2='', limit=300):
        """回傳 (records, more_flag_by_type)。limit=0 不限。"""
        words, ex = text.split(), excl.split()
        types = ALL_TYPES if ntype == '全部' else [ntype]
        self.load_rmk()
        lim = limit + 1 if limit else 0
        def one(t):
            if t in T:
                if not words and not (d1 or d2): return t, []
                c = self.where(t, words, ex, d1, d2)
                return t, ([] if c is None else self.fetch(t, c, lim))
            return t, self.master_search(t, words, ex)
        out, more = [], {}
        for t, rows in self.ex.map(one, types):
            if lim and len(rows) > limit: more[t] = True; rows = rows[:limit]
            out += rows
        out.sort(key=lambda r: r['dt'] or '', reverse=True)
        return out, more

    def master_search(self, t, words, ex):
        if not words: return []
        def ok(txt): return all(w.upper() in txt.upper() for w in words) and not any(w.upper() in txt.upper() for w in ex)
        m = self.m; res = []
        if t == '廠商':
            for k, (cn, ca) in m.party.items():
                if ok(f"{k} {cn} {ca}"): res.append(self.node('PARTY', k))
        elif t == '品項':
            for k, (nm, sp) in m.item.items():
                if ok(f"{k} {nm} {sp}"): res.append(self.node('ITEM', k))
        elif t == '倉庫':
            for k, nm in m.wh.items():
                if ok(f"{k} {nm}"): res.append(self.node('WH', k))
        elif t == '人員':
            for k, nm in m.emp.items():
                if ok(f"{k} {nm}"): res.append(self.node('EMP', k))
        elif t == '部門':
            seen = set()
            for (cp, k), (nm, ab) in m.dept_cc.items():
                if k not in seen and ok(f"{k} {nm} {ab}"): seen.add(k); res.append(self.node('DEPT', k))
        return res[:500]

    # ---------------- 記錄 → 標題/內容
    def rec(self, t, r):
        m = self.m; cp = r.get('CP', ''); no, sq = r['NO'], r['SQ']
        if t == '庫存異動':
            nid = f"IM|{cp}|{r['PL']}|{r['TX']}|{no}|{sq}"
        elif t == '採購變更':
            nid = f"MPH|{cp}|{no}|{r['VR']}|{sq}"
        else:
            nid = f"{T[t]['key']}|{cp}|{no}|{sq}"
        dt = ymd(r['DT']); meta = {}
        if t == '請購':
            dn = m.dname(cp, r['DP'])
            title = f"請購 {no}-{sq} {r['DSC']} / 請購人 {m.ename(r['UR'])}({r['UR']})" + (f" 部門 {dn}" if dn else '')
            meta = {'請購人': m.ename(r['UR']), '請購人代號': r['UR'], '部門': dn, '部門代號': r['DP'], '料號': r['ITM'], '品名': r['DSC'], '規格': r['SPC'],
                    '數量': r['QTY'] + ' ' + r['UM'], '採購單': r['PO'] + (f"-{r['POSQ']}" if r['PO'] else ''), '狀態': r['ST'], '公司別': cp}
        elif t == '物料請購':
            dn = m.dname(cp, r['DP'])
            title = f"物料請購 {no}-{sq} {r['DSC']} / 請購人 {m.ename(r['UR'])}({r['UR']})" + (f" 部門 {dn}" if dn else '')
            meta = {'請購人': m.ename(r['UR']), '請購人代號': r['UR'], '部門': dn, '部門代號': r['DP'], '料號': r['ITM'], '品名': r['DSC'], '規格': r['SPC'],
                    '數量': r['QTY'] + ' ' + r['UM'], '金額': r['AMT'], '倉庫': m.whname(r['WH']), '建議廠商': m.pfull(r['VD']), '建議廠商代號': r['VD'],
                    '需求日期': ymd(r['DU']), '採購單': r['PO'] + (f"-{r['POSQ']}" if r['PO'] else ''), '已轉訂單數': r['POQ'], '狀態': r['ST'],
                    '預算編號': r['BG'], '公司別': cp}
        elif t == '採購':
            rq, ph = m.dname(cp, r['RQ']), m.dname(cp, r['PH'])
            title = f"採購 {no}-{sq} {r['DSC']} / 廠商 {m.pname(r['VD'])}({r['VD']})" + (f" 需求部門 {rq}" if rq else '')
            meta = {'廠商': m.pfull(r['VD']), '廠商代號': r['VD'], '料號': r['ITM'], '品名': r['DSC'], '規格': r['SPC'], '採購數量': r['QTY'] + ' ' + r['UM'],
                    '已驗收': r['RCV'], '金額': r['AMT'], '狀態': r['ST'], '請購單': r['PR'] + (f"-{r['PRSQ']}" if r['PR'] else ''),
                    '需求部門': rq, '需求部門代號': r['RQ'], '採購部門': ph, '採購部門代號': r['PH'], '公司別': cp}
        elif t == '物料採購':
            dn = m.dname(cp, r['DP'])
            title = f"物料採購 {no}-{sq} {r['DSC']} / 廠商 {m.pname(r['VD'])}({r['VD']})" + (f" 部門 {dn}" if dn else '')
            meta = {'廠商': m.pfull(r['VD']), '廠商代號': r['VD'], '料號': r['ITM'], '品名': r['DSC'], '規格': r['SPC'], '訂單數量': r['QTY'] + ' ' + r['UM'],
                    '入庫數量': r['INQ'], '金額': r['AMT'], '倉庫': m.whname(r['WH']), '採購員': m.ename(r['BY']), '採購部門': dn, '採購部門代號': r['DP'],
                    '請購單': r['PR'] + (f"-{r['PRSQ']}" if r['PR'] else ''), '狀態': r['ST'], '公司別': cp}
        elif t == '採購變更':
            dn = m.dname(cp, r['DP']); why = r['R1'] or r['R2']; ver = r['VR']
            tag = '原始' if ver in ('0', '') else f"第{ver}次變更"
            title = f"採購變更 {no}-{sq} [{tag}] {r['DSC']} 單價 {r['UP']} 金額 {r['AMT']} / 廠商 {m.pname(r['VD'])}" + (f" 原因 {why[:30]}" if why else '')
            meta = {'版本': f"{ver}（{tag}）", '變更狀態': r['MD'], '變更原因': why, '廠商': m.pfull(r['VD']), '廠商代號': r['VD'], '料號': r['ITM'],
                    '品名': r['DSC'], '規格': r['SPC'], '訂單數量': r['QTY'] + ' ' + r['UM'], '單價': r['UP'], '金額': r['AMT'],
                    '採購日期': ymd(r['PODT']), '變更日期': ymd(r['DT']), '倉庫': m.whname(r['WH']), '採購員': m.ename(r['BY']),
                    '採購部門': dn, '請購單': r['PR'] + (f"-{r['PRSQ']}" if r['PR'] else ''), '狀態': r['ST'], '公司別': cp}
        elif t == '收驗':
            dn = m.dname(cp, r['RQ'])
            title = f"收驗 {no}-{sq} {r['DSC']} / 收驗人 {m.ename(r['UR'])}({r['UR']}) 廠商 {m.pname(r['VD'])}"
            meta = {'收驗人': m.ename(r['UR']), '收驗人代號': r['UR'], '廠商': m.pfull(r['VD']), '廠商代號': r['VD'], '料號': r['ITM'], '品名': r['DSC'],
                    '驗收數量': r['QTY'], '倉庫': m.whname(r['WH']), '發票': r['INV'], '採購單': r['PO'] + (f"-{r['POSQ']}" if r['PO'] else ''),
                    '廠商交貨單': r['DLNO'], '需求部門(取自採購)': dn, '需求部門代號': r['RQ'], '公司別': cp}
        elif t == '請款':
            ob = r['OB'] or r['VD']; dn = m.dname(cp, r['DP']); rmk = ' '.join(x for x in (r['R1'], r['R2']) if x)
            title = f"請款 {no} {m.pname(ob)}({ob}) 金額 {r['AMT']} {r['CUR']} / 請款人 {m.ename(r['UR'])}" + (f" {rmk[:30]}" if rmk else '')
            meta = {'付款對象': m.pfull(r['OB']), '付款對象代號': r['OB'], '採購廠商': m.pfull(r['VD']), '採購廠商代號': r['VD'],
                    '請款人': m.ename(r['UR']), '請款人代號': r['UR'], '部門': dn, '部門代號': r['DP'], '金額': f"{r['AMT']} {r['CUR']}",
                    '摘要': rmk, '統編': r['TAX'], '請款性質': r['RQC'], '請款類別': r['TY'], '狀態': r['ST'], '應付帳款單號': r['APNO'],
                    '傳票號碼': r['VO'], '預計付款日': ymd(r['PAYDT']), '公司別': cp}
        elif t == '付款':
            dn = m.dname(cp, r['DP'])
            title = f"付款 {no} {m.pname(r['OB'])}({r['OB']}) 金額 {r['AMT']} {r['CUR']}"
            meta = {'付款對象': m.pfull(r['OB']), '付款對象代號': r['OB'], '金額': f"{r['AMT']} {r['CUR']}", '付款類別': r['TY'],
                    '部門': dn, '部門代號': r['DP'], '傳票號碼': r['VO'], '公司別': cp}
        elif t == '庫存異動':
            desc = m.mv.get((r['TX'], r['TY']), ''); inm = m.iname(r['ITM']); dn = m.dname(cp, r['DP'])
            title = f"庫存異動 {no}-{sq} {desc} 料號 {r['ITM']} {inm} 倉 {m.whname(r['WH'])}" + (f" 部門 {dn}" if dn else '')
            meta = {'異動': desc, '料號': r['ITM'], '品名': inm, '倉庫': m.whname(r['WH']), '數量': r['QTY'],
                    '來源採購單': r['PO'] + (f"-{r['POSQ']}" if r['PO'] else ''), '交運單': r['DN'], '送退貨單': r['SNO'],
                    '部門': dn, '部門代號': r['DP'], '廠別': r['PL'], '公司別': cp}
        return dict(id=nid, ntype=t, dt=dt, code=no, seq=sq, title=title, meta=meta, raw=r)

    def node(self, kind, code):
        m = self.m
        if kind == 'PARTY':
            cn, ca = m.party.get(code, ('', ''))
            return dict(id=f"PARTY|{code}", ntype='廠商', dt='', code=code, seq='', title=f"廠商 {ca or cn}({code})", meta={'全名': cn, '簡稱': ca}, raw={})
        if kind == 'ITEM':
            nm, sp = m.item.get(code, ('', ''))
            return dict(id=f"ITEM|{code}", ntype='品項', dt='', code=code, seq='', title=f"品項 {code} {nm} {sp}".strip(), meta={'品名': nm, '規格': sp}, raw={})
        if kind == 'WH':
            return dict(id=f"WH|{code}", ntype='倉庫', dt='', code=code, seq='', title=f"倉庫 {code} {m.wh.get(code, '')}", meta={'名稱': m.wh.get(code, '')}, raw={})
        if kind == 'EMP':
            nm = m.ename(code)
            return dict(id=f"EMP|{code}", ntype='人員', dt='', code=code, seq='', title=f"人員 {nm}({code})", meta={'姓名': nm, '代號': code}, raw={})
        if kind == 'DEPT':
            nm = m.dname('', code)
            return dict(id=f"DEPT|{code}", ntype='部門', dt='', code=code, seq='', title=f"部門 {nm}({code})" if nm != code else f"部門 {code}",
                        meta={'名稱': nm, '代號': code}, raw={})

    # ---------------- 單據內容＋關聯
    def detail(self, nid):
        """回傳 (record, [(箭頭, 關係, record)])；查無回傳 (None, [])。"""
        p = nid.split('|'); kind = p[0]; rels = []; seen = set()
        def add(arrow, rel, recs):
            for x in recs:
                if x and x['id'] not in seen: seen.add(x['id']); rels.append((arrow, rel, x))
        def run_jobs(jobs):   # jobs: (箭頭, 關係, 類別, 條件 list 或 回傳 list/None 的函式, 上限)，平行查
            def one(j):
                c = j[3]() if callable(j[3]) else j[3]
                return [] if c is None else self.fetch(j[2], c, j[4])
            for (a, rel, tt, c, lim), recs in zip(jobs, self.ex.map(one, jobs)):
                add(a, rel, recs)
        def keys(sql, col, extra=()):   # 先查出單號清單 → 回傳條件（查無回傳 None）
            def f():
                ks = sorted({r['K'] for r in self.q(sql + ' FETCH FIRST 500 ROWS ONLY') if r['K']})
                return list(extra) + [inlist(col, ks)] if ks else None
            return f
        key2t = {v['key']: k for k, v in T.items()}

        # ---- 主檔節點：列出相關單據（各類最新 30 筆）
        if kind in ('PARTY', 'ITEM', 'WH', 'EMP', 'DEPT'):
            code = p[1]; me = self.node(kind, code); seen.add(me['id']); v = lit(code)
            cols = {
                'PARTY': [('物料請購', 'D.PORLSV'), ('採購', 'D.PRPOVD'), ('物料採購', 'D.POPOVD'), ('採購變更', 'L.POPOVD'), ('收驗', 'H.PRVEND'),
                          ('請款', f"H.APOBNO={v} OR H.APPOVD"), ('付款', 'H.APOBCD')],
                'ITEM':  [('請購', 'D.PRITMN'), ('物料請購', 'D.PORLIT'), ('採購', 'D.PRITMN'), ('物料採購', 'D.POITEM'), ('採購變更', 'L.POITEM'),
                          ('收驗', 'D.PRITMN'), ('庫存異動', 'D.IMTHPD')],
                'WH':    [('物料請購', 'D.PORLWH'), ('物料採購', 'D.POPOWH'), ('收驗', 'D.PRWHSC'), ('庫存異動', 'D.IMTHWH')],
                'EMP':   [('請購', 'D.PRPRUR'), ('物料請購', 'D.PORHRQ'), ('物料採購', 'D.POBUYR'), ('收驗', 'H.PRRIUR'), ('請款', 'H.APPMRU')],
                'DEPT':  [('請購', 'D.PRRHDP'), ('物料請購', 'H.PORDPT'), ('採購', 'D.PRRQDP'), ('物料採購', 'D.POPDPT'),
                          ('請款', 'H.APMDPT'), ('付款', 'H.APDEPT'), ('庫存異動', 'D.IMTHDM')],
            }[kind]
            run_jobs([('←', f"{t}(最新30)", t, [f"({c}={v})"], 30) for t, c in cols])
            return me, rels

        # ---- 單據節點
        if kind == 'IM':
            cp, pl, tx, no, sq = p[1:6]; t = '庫存異動'
            recs = self.fetch(t, [f"D.IMCPCD={lit(cp)}", f"D.IMPLCD={lit(pl)}", f"D.IMTHTX={lit(tx)}", f"D.IMTHNO={lit(no)}", f"D.IMTHSQ={num(sq)}"], 1)
        elif kind == 'MPH':
            cp, no, vr, sq = p[1:5]; t = '採購變更'
            recs = self.fetch(t, [f"L.POCPCD={lit(cp)}", f"L.POPONO={lit(no)}", f"L.POVERS={num(vr)}", f"L.POPSEQ={num(sq)}"], 1)
        else:
            t = key2t.get(kind)
            if not t: return None, []
            cp, no, sq = (p[1:4] + ['', '', ''])[:3]
            cno = {'請購': ('D.PRCPCD', 'D.PRPRNO', 'D.PRPRSQ'), '物料請購': ('D.POCPCD', 'D.POPRNO', 'D.PORLSQ'),
                   '採購': ('D.PRCPCD', 'D.PRPONO', 'D.PRPOSQ'), '物料採購': ('D.POCPCD', 'D.POPONO', 'D.POPSEQ'),
                   '收驗': ('D.PRCPCD', 'D.PRITNO', 'D.PRITSQ'), '請款': ('H.APCPCD', 'H.APPMNO', None), '付款': ('H.APCPCD', 'H.APPYNO', None)}[t]
            c = [f"{cno[0]}={lit(cp)}", f"{cno[1]}={lit(no)}"] + ([f"{cno[2]}={num(sq)}"] if cno[2] else [])
            recs = self.fetch(t, c, 1)
        if not recs: return None, []
        me = recs[0]; seen.add(me['id']); r = me['raw']; cp = r.get('CP', ''); no = r['NO']; sq = r['SQ']; L = lit(cp)
        jobs = []
        def po_job(arrow, rel, po, posq):
            if not po: return
            if po.startswith('GP'):
                jobs.append((arrow, rel, '採購', [f"D.PRCPCD={L}", f"D.PRPONO={lit(po)}", f"D.PRPOSQ={num(posq or 0)}"], 5))
            else:
                jobs.append((arrow, rel, '物料採購', [f"D.POCPCD={L}", f"D.POPONO={lit(po)}", f"D.POPSEQ={num(posq or 0)}"], 5))
        # 請款明細 APPADP 指向某來源單據（收驗 GI／庫存異動 BP、33…）→ 找出請款單
        def rp_by_source(cond):
            return keys(f"SELECT DISTINCT A.APPMNO K FROM PRDDTA.APPADP A WHERE A.APCPCD={L} AND {cond}", 'H.APPMNO', [f"H.APCPCD={L}"])

        if t == '請購':
            po_job('→', '轉採購', r['PO'], r['POSQ'])
        elif t == '物料請購':
            po_job('→', '轉物料採購', r['PO'], r['POSQ'])
            jobs.append(('→', '轉物料採購', '物料採購', [f"D.POCPCD={L}", f"D.PORLNO={lit(no)}", f"D.PORLSQ={num(sq)}"], 20))
        elif t == '採購':
            jobs.append(('←', '請購', '請購', [f"D.PRCPCD={L}", f"D.PRPONO={lit(no)}", f"D.PRPOSQ={num(sq)}"], 20))
            jobs.append(('→', '已收驗', '收驗', [f"D.PRCPCD={L}", f"D.PRPONO={lit(no)}", f"D.PRPOSQ={num(sq)}"], 50))
            jobs.append(('→', '庫存異動', '庫存異動', [f"D.IMTHPO={lit(no)}", f"D.IMTHPL={num(sq)}"], 50))
        elif t == '物料採購':
            if r['PR']:
                jobs.append(('←', '物料請購', '物料請購', [f"D.POCPCD={L}", f"D.POPRNO={lit(r['PR'])}"] + ([f"D.PORLSQ={num(r['PRSQ'])}"] if r['PRSQ'] else []), 20))
            jobs.append(('←', '物料請購', '物料請購', [f"D.POCPCD={L}", f"D.PORLPO={lit(no)}", f"D.PORLPL={num(sq)}"], 20))
            jobs.append(('→', '進貨/庫存異動', '庫存異動', [f"D.IMTHPO={lit(no)}", f"D.IMTHPL={num(sq)}"], 50))
            jobs.append(('→', '變更歷史', '採購變更', [f"L.POCPCD={L}", f"L.POPONO={lit(no)}", f"L.POPSEQ={num(sq)}"], 20))
        elif t == '採購變更':
            jobs.append(('→', '目前的物料採購', '物料採購', [f"D.POCPCD={L}", f"D.POPONO={lit(no)}", f"D.POPSEQ={num(sq)}"], 5))
            jobs.append(('↔', '其他版本', '採購變更', [f"L.POCPCD={L}", f"L.POPONO={lit(no)}", f"L.POPSEQ={num(sq)}"], 20))
            if r['PR']:
                jobs.append(('←', '物料請購', '物料請購', [f"D.POCPCD={L}", f"D.POPRNO={lit(r['PR'])}"] + ([f"D.PORLSQ={num(r['PRSQ'])}"] if r['PRSQ'] else []), 20))
        elif t == '收驗':
            po_job('←', '採購', r['PO'], r['POSQ'])
            jobs.append(('→', '請款', '請款', rp_by_source(f"A.APTSNO={lit(no)} AND A.APTSNL={num(sq)}"), 20))
            if r['INV']:
                jobs.append(('→', '請款(同發票)', '請款', [f"EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND C.APCFNO={lit(r['INV'])})"], 20))
        elif t == '庫存異動':
            po_job('←', '來源採購', r['PO'], r['POSQ'])
            jobs.append(('→', '請款', '請款', rp_by_source(f"A.APTSXC={lit(r['TX'])} AND A.APTSNO={lit(no)} AND A.APTSNL={num(sq)}"), 20))
        elif t == '請款':
            # 來源單據：明細 APPADP 的 來源異動代號/單號/行項
            src = self.q(f"SELECT DISTINCT APTSNC,APPLCD,APTSXC,APTSNO,APTSNL FROM PRDDTA.APPADP WHERE APCPCD={L} AND APPMNO={lit(no)} AND APTSNO<>'' FETCH FIRST 300 ROWS ONLY", 0)
            gi = [s for s in src if s['APTSNO'].startswith('GI')]
            rp = [s for s in src if s['APTSNO'].startswith('RP')]
            im = [s for s in src if s['APTSXC'] and s not in gi and s not in rp]
            if gi:
                jobs.append(('←', '來源收驗', '收驗', [f"D.PRCPCD={L}", '(' + ' OR '.join(f"(D.PRITNO={lit(s['APTSNO'])} AND D.PRITSQ={num(s['APTSNL'] or 0)})" for s in gi[:100]) + ')'], 100))
            if im:
                jobs.append(('←', '來源進貨/庫存異動', '庫存異動', [f"D.IMCPCD={L}", '(' + ' OR '.join(
                    "(" + (f"D.IMPLCD={lit(s['APPLCD'])} AND " if s['APPLCD'] else '') +   # 帶廠別才走得到索引（8 秒 → 0.2 秒）
                    f"D.IMTHTX={lit(s['APTSXC'])} AND D.IMTHNO={lit(s['APTSNO'])} AND D.IMTHSQ={num(s['APTSNL'] or 0)})" for s in im[:100]) + ')'], 100))
            if rp:
                jobs.append(('←', '沖銷的預付請款', '請款', [f"H.APCPCD={L}", inlist('H.APPMNO', sorted({s['APTSNO'] for s in rp}))], 50))
            jobs.append(('→', '被後續請款沖銷', '請款', rp_by_source(f"A.APTSNO={lit(no)}"), 50))
            ap = [x for x in (r['APNO'], no) if x]
            jobs.append(('→', '付款', '付款', keys(f"SELECT DISTINCT W.APWONO K FROM PRDDTA.APWODP W WHERE W.APCPCD={L} AND {inlist('W.APVSNO', ap)}",
                                                 'H.APPYNO', [f"H.APCPCD={L}"]), 20))
            # 發票（憑證）
            cf = self.q(f"SELECT APCFNO,APCFDT,APCFSO,APCFTY FROM PRDDTA.APPACP WHERE APCPCD={L} AND APPMNO={lit(no)} AND (APVVCD IS NULL OR APVVCD<>'Y') ORDER BY APCFSQ FETCH FIRST 100 ROWS ONLY", 0)
            invs = [c['APCFNO'] for c in cf if c['APCFNO']]
            if cf: me['meta']['發票/憑證'] = '、'.join(f"{c['APCFNO'] or '(無號)'}({ymd(c['APCFDT'])} {c['APCFSO']})" for c in cf)
            if invs and not gi:
                jobs.append(('←', '收驗(同發票)', '收驗', [f"D.PRCPCD={L}", inlist('D.PRINVO', invs)], 50))
        elif t == '付款':
            vs = f"SELECT DISTINCT W.APVSNO K FROM PRDDTA.APWODP W WHERE W.APCPCD={L} AND W.APWONO={lit(no)} AND W.APVSNO<>{lit(no)}"
            jobs.append(('←', '付款的請款', '請款', keys(vs, 'H.APAPNO', [f"H.APCPCD={L}"]), 200))
            jobs.append(('←', '付款的請款', '請款', keys(vs, 'H.APPMNO', [f"H.APCPCD={L}"]), 200))
            pd = self.q(f"SELECT APPYAM,APNTBK,APNTBA,APNTNO,APDUDT,APDPBK,APDPBA FROM PRDDTA.APPYDP WHERE APCPCD={L} AND APPYNO={lit(no)} ORDER BY APPYSQ FETCH FIRST 50 ROWS ONLY", 0)
            if pd: me['meta']['付款明細'] = '；'.join(
                ' '.join(x for x in (d['APPYAM'], f"票號 {d['APNTNO']}" if d['APNTNO'] else '', f"到期 {ymd(d['APDUDT'])}" if d['APDUDT'] not in ('', '0') else '',
                                    f"轉入 {d['APDPBK']} {d['APDPBA']}".strip() if d['APDPBK'] or d['APDPBA'] else '') if x) for d in pd)
        run_jobs(jobs)
        if t == '物料採購':   # 第二段：用剛查到的進貨/庫存異動，找請款明細指向它們的請款單
            ims = [x['raw'] for _, _, x in rels if x['ntype'] == '庫存異動'][:100]
            if ims:
                run_jobs([('→', '請款', '請款', rp_by_source('(' + ' OR '.join(
                    f"(A.APTSXC={lit(i['TX'])} AND A.APTSNO={lit(i['NO'])} AND A.APTSNL={num(i['SQ'])})" for i in ims) + ')'), 20)])
        # 主檔節點
        for f in ('VD', 'OB'):
            if r.get(f): add('→', '廠商/對象', [self.node('PARTY', r[f])])
        if r.get('ITM'): add('→', '品項', [self.node('ITEM', r['ITM'])])
        if r.get('WH'): add('→', '倉庫', [self.node('WH', r['WH'])])
        for f in ('UR', 'BY'):
            if r.get(f) and r[f] in self.m.emp: add('→', '人員', [self.node('EMP', r[f])])
        for f in ('DP', 'RQ', 'PH'):
            if r.get(f): add('→', '部門', [self.node('DEPT', r[f])])
        return me, rels

# ------------------------------------------------------------------ 匯出：請購→採購→進貨(收驗)→請款 一組一列（2026-12-11）
CHAIN_COLS = ['類型', '請購單號', '請購日期', '請購人', '請購部門', '品名', '規格', '請購數量', '請購備註',
              '採購單號', '採購日期', '廠商', '採購數量', '採購金額', '採購備註',
              '進貨/收驗單號', '進貨日期', '進貨數量', '發票', '進貨備註',
              '請款單號', '請款日期', '請款金額', '請款人', '請款摘要', '請款備註',
              '付款單號', '付款日期', '本張沖銷金額', '付款單總額', '符合的搜尋結果']

def _chain_rows(L, recs):
    """把搜尋結果展開成「請購→採購→進貨/收驗→請款」流程，每組（採購明細×進貨×請款）一列。"""
    m = L.m
    gp, mpo = set(), set()            # (公司, 採購單, 序號)
    hit = {}                          # 流程鍵 → 命中的搜尋結果（類別 單號）
    hit_pay = {}                      # (公司, 請款單) → 命中的付款
    loose = []                        # 接不上採購的單據（只列自己那一段）
    rp_seed = {}                      # 請款種子 (公司, 請款單) → rec
    pay_seed = []                     # 付款種子
    def mark(k, r): hit.setdefault(k, set()).add(f"{r['ntype']} {r['code']}" + (f"-{r['seq']}" if r['seq'] not in ('', None) else ''))
    def addpo(cp, po, sq, r):
        if not po: return False
        k = (cp, po, str(sq or 0).strip()); (gp if po.startswith('GP') else mpo).add(k); mark(k, r); return True
    for r in recs:
        R = r['raw']; t = r['ntype']; cp = R.get('CP', '')
        if t in ('請購', '物料請購'):
            if not addpo(cp, R.get('PO'), R.get('POSQ'), r): loose.append(r)
        elif t in ('採購', '物料採購', '採購變更'):
            addpo(cp, R['NO'], R['SQ'], r)
        elif t in ('收驗', '庫存異動'):
            if not addpo(cp, R.get('PO'), R.get('POSQ'), r) and t == '收驗': loose.append(r)
        elif t == '請款':
            rp_seed[(cp, R['NO'])] = r
        elif t == '付款':
            pay_seed.append(r)
    # 付款 → APWODP（APWONO=付款單，APVSNO=應付帳款單 AP 或預付的 RP）→ 請款
    for cp in {x['raw'].get('CP', '') for x in pay_seed}:
        ws = [x for x in pay_seed if x['raw'].get('CP', '') == cp]
        for part in chunks(sorted({x['code'] for x in ws})):
            vs = L.q(f"SELECT DISTINCT APWONO WP,APVSNO VS FROM PRDDTA.APWODP WHERE APCPCD={lit(cp)} AND {inlist('APWONO', part)} AND APVSNO<>APWONO")
            v2wp = {}
            for v in vs: v2wp.setdefault(v['VS'], set()).add(v['WP'])
            for sub in chunks(sorted(v2wp)):
                for x in L.fetch('請款', [f"H.APCPCD={lit(cp)}", f"({inlist('H.APAPNO', sub)} OR {inlist('H.APPMNO', sub)})"]):
                    k = (cp, x['code'])
                    if k not in rp_seed: rp_seed[k] = x
                    for wp in v2wp.get(x['raw'].get('APNO'), set()) | v2wp.get(x['code'], set()):
                        hit_pay.setdefault(k, set()).add(f"付款 {wp}")
    # 請款 → 來源（收驗 GI / 庫存異動）→ 採購
    rp_has_po = set()
    for cp in {k[0] for k in rp_seed}:
        nos = [k[1] for k in rp_seed if k[0] == cp]
        for part in chunks(nos):
            src = L.q(f"SELECT DISTINCT APPMNO RP,APPLCD PL,APTSXC TX,APTSNO NO,APTSNL SQ FROM PRDDTA.APPADP WHERE APCPCD={lit(cp)} AND {inlist('APPMNO', part)} AND APTSNO<>''")
            gi = [x for x in src if x['NO'].startswith('GI')]
            im = [x for x in src if x['TX'] and not x['NO'].startswith(('GI', 'RP'))]
            for g in chunks(sorted({x['NO'] for x in gi})):
                for x in L.q(f"SELECT PRITNO NO,PRITSQ SQ,PRPONO PO,PRPOSQ POSQ FROM PRDDTA.PRRIDP WHERE PRCPCD={lit(cp)} AND {inlist('PRITNO', g)}"):
                    for s_ in gi:
                        if s_['NO'] == x['NO'] and str(s_['SQ']).strip() == str(x['SQ']).strip() and x['PO']:
                            addpo(cp, x['PO'], x['POSQ'], rp_seed[(cp, s_['RP'])]); rp_has_po.add((cp, s_['RP']))
            for g in chunks(im, 100):
                cond = ' OR '.join("(" + (f"IMPLCD={lit(x['PL'])} AND " if x['PL'] else '') +
                                   f"IMTHTX={lit(x['TX'])} AND IMTHNO={lit(x['NO'])} AND IMTHSQ={num(x['SQ'] or 0)})" for x in g)
                for y in L.q(f"SELECT IMTHTX TX,IMTHNO NO,IMTHSQ SQ,IMTHPO PO,IMTHPL POSQ FROM PRDDTA.IMITHP WHERE IMCPCD={lit(cp)} AND ({cond})"):
                    for s_ in g:
                        if (s_['TX'], s_['NO'], str(s_['SQ']).strip()) == (y['TX'], y['NO'], str(y['SQ']).strip()) and y['PO']:
                            addpo(cp, y['PO'], y['POSQ'], rp_seed[(cp, s_['RP'])]); rp_has_po.add((cp, s_['RP']))
    loose += [r for k, r in rp_seed.items() if k not in rp_has_po]

    def fetch_by(t, cpcol, nocol, keys, extra=()):
        out = []
        for cp in sorted({k[0] for k in keys}):
            for part in chunks(sorted({k[1] for k in keys if k[0] == cp})):
                out += L.fetch(t, [f"{cpcol}={lit(cp)}", inlist(nocol, part)] + list(extra))
        return out
    def key3(cp, no, sq): return (cp, no, str(sq or 0).strip())

    rows = []
    # ---- 事務：請購(PRPRDP) → 採購(PRPODP) → 收驗(PRRIDP) → 請款(APPADP→APPAHP)
    if gp:
        jobs = [('採購', 'D.PRCPCD', 'D.PRPONO'), ('請購', 'D.PRCPCD', 'D.PRPONO'), ('收驗', 'D.PRCPCD', 'D.PRPONO')]
        po_r, req_r, rcv_r = L.ex.map(lambda j: fetch_by(j[0], j[1], j[2], gp), jobs)
        po_map = {key3(x['raw']['CP'], x['code'], x['seq']): x for x in po_r}
        req_map, rcv_map = {}, {}
        for x in req_r: req_map.setdefault(key3(x['raw']['CP'], x['raw']['PO'], x['raw']['POSQ']), []).append(x)
        for x in rcv_r: rcv_map.setdefault(key3(x['raw']['CP'], x['raw']['PO'], x['raw']['POSQ']), []).append(x)
        rp_of = _rp_for_sources(L, [(x['raw']['CP'], '', '', x['code'], x['seq'], x['raw'].get('INV', '')) for x in rcv_r])
        for k in sorted(sorted(gp), key=lambda k: (po_map[k]['dt'] if k in po_map else ''), reverse=True):
            rcvs = rcv_map.get(k) or [None]
            for rc in rcvs:
                rps = (rp_of.get((rc['raw']['CP'], rc['code'], str(rc['seq']).strip())) if rc else None) or [None]
                for rp in rps:
                    rows.append(_row('事務', req_map.get(k, []), po_map.get(k), k, rc, rp, hit.get(k)))
    # ---- 物料：物料請購(POPRLP) → 物料採購(POPOLP) → 進貨/庫存異動(IMITHP) → 請款
    if mpo:
        jobs = [('物料採購', 'D.POCPCD', 'D.POPONO', ()), ('物料請購', 'D.POCPCD', 'D.PORLPO', ())]
        po_r, req_r = L.ex.map(lambda j: fetch_by(j[0], j[1], j[2], mpo, j[3]), jobs)
        im_r = []
        for part in chunks(sorted({k[1] for k in mpo})):
            im_r += L.fetch('庫存異動', [inlist('D.IMTHPO', part)])
        po_map = {key3(x['raw']['CP'], x['code'], x['seq']): x for x in po_r}
        req_map, rcv_map = {}, {}
        for x in req_r: req_map.setdefault(key3(x['raw']['CP'], x['raw']['PO'], x['raw']['POSQ']), []).append(x)
        for k, x in po_map.items():   # 物料採購上記的請購單（反查沒對到時補）
            if not req_map.get(k) and x['raw'].get('PR'):
                req_map[k] = L.fetch('物料請購', [f"D.POCPCD={lit(k[0])}", f"D.POPRNO={lit(x['raw']['PR'])}", f"D.PORLSQ={num(x['raw']['PRSQ'] or 0)}"], 5)
        for x in im_r:
            k = key3(x['raw']['CP'], x['raw']['PO'], x['raw']['POSQ'])
            if k in mpo: rcv_map.setdefault(k, []).append(x)
        rp_of = _rp_for_sources(L, [(x['raw']['CP'], x['raw']['PL'], x['raw']['TX'], x['code'], x['seq'], '') for x in rcv_map and sum(rcv_map.values(), [])])
        for k in sorted(sorted(mpo), key=lambda k: (po_map[k]['dt'] if k in po_map else ''), reverse=True):
            for rc in rcv_map.get(k) or [None]:
                rps = (rp_of.get((rc['raw']['CP'], rc['code'], str(rc['seq']).strip())) if rc else None) or [None]
                for rp in rps:
                    rows.append(_row('物料', req_map.get(k, []), po_map.get(k), k, rc, rp, hit.get(k)))
    # ---- 接不上採購的單據
    for r in loose:
        t = r['ntype']; h = {f"{t} {r['code']}"}
        if t in ('請購', '物料請購'): rows.append(_row('事務' if t == '請購' else '物料', [r], None, None, None, None, h))
        elif t == '收驗': rows.append(_row('事務', [], None, None, r, None, h))
        else: rows.append(_row('費用(無採購)', [], None, None, None, r, h))
    # 請款 → 付款（APPAHP.APAPNO 或 RP 本身 = APWODP.APVSNO → APWONO = 付款單）
    pays = _pay_for_rps(L, [x['_rp'] for x in rows if x['_rp']])
    out, seen = [], set()
    for x in rows:
        rp = x.pop('_rp')
        ps = pays.get((rp['raw'].get('CP', ''), rp['code']), []) if rp else []
        if rp and (rp['raw'].get('CP', ''), rp['code']) in hit_pay:
            x['符合的搜尋結果'] = '、'.join(sorted(set(filter(None, x['符合的搜尋結果'].split('、'))) | hit_pay[(rp['raw'].get('CP', ''), rp['code'])]))
        for p_ in ps or [None]:
            y = dict(x)
            if p_:
                pr, amt = p_
                y.update({'付款單號': pr['code'], '付款日期': pr['dt'], '本張沖銷金額': amt, '付款單總額': pr['meta'].get('金額', '')})
            k = tuple(y[c] for c in ('請購單號', '採購單號', '進貨/收驗單號', '請款單號', '付款單號'))
            if k not in seen: seen.add(k); out.append(y)
    return out

def _pay_for_rps(L, rps):
    """{(公司, 請款單): [付款 rec…]}"""
    res, by = {}, {}
    for r in rps: by.setdefault(r['raw'].get('CP', ''), {})[r['code']] = r
    for cp, m in by.items():
        vs2rp = {}
        for rpno, r in m.items():
            for v in (r['raw'].get('APNO'), rpno):
                if v: vs2rp.setdefault(v, set()).add(rpno)
        rp2wp = {}
        for part in chunks(sorted(vs2rp)):
            for w in L.q(f"SELECT APVSNO VS,APWONO WP,SUM(APWOAM) AM FROM PRDDTA.APWODP WHERE APCPCD={lit(cp)} AND {inlist('APVSNO', part)} GROUP BY APVSNO,APWONO"):
                if w['WP'] == w['VS']: continue
                for rpno in vs2rp.get(w['VS'], ()):
                    d = rp2wp.setdefault(rpno, {}); d[w['WP']] = d.get(w['WP'], 0) + float(w['AM'] or 0)
        wps = sorted({w for v in rp2wp.values() for w in v})
        pay = {}
        for part in chunks(wps):
            for x in L.fetch('付款', [f"H.APCPCD={lit(cp)}", inlist('H.APPYNO', part)]): pay[x['code']] = x
        for rpno, ws in rp2wp.items():
            res[(cp, rpno)] = [(pay[w], f"{ws[w]:.2f}") for w in sorted(ws) if w in pay]
    return res

def _rp_for_sources(L, srcs):
    """srcs: [(公司, 廠別, 異動碼, 單號, 序號, 發票)] → {(公司, 單號, 序號): [請款 rec…]}；收驗沒有請款明細時用同發票比對。"""
    res, rpkeys = {}, {}
    by = {}
    for cp, pl, tx, no, sq, inv in srcs: by.setdefault(cp, []).append((pl, tx, no, str(sq).strip(), inv))
    for cp, lst in by.items():
        for part in chunks(sorted({x[2] for x in lst})):
            for a in L.q(f"SELECT DISTINCT APPMNO RP,APTSXC TX,APTSNO NO,APTSNL SQ FROM PRDDTA.APPADP WHERE APCPCD={lit(cp)} AND {inlist('APTSNO', part)} AND (APVVCD IS NULL OR APVVCD<>'Y')"):
                k = (cp, a['NO'], str(a['SQ']).strip()); rpkeys.setdefault(k, set()).add(a['RP'])
        invs = sorted({x[4] for x in lst if x[4] and (cp, x[2], x[3]) not in rpkeys})
        for part in chunks(invs):
            inv_rp = {}
            for a in L.q(f"SELECT DISTINCT APPMNO RP,APCFNO INV FROM PRDDTA.APPACP WHERE APCPCD={lit(cp)} AND {inlist('APCFNO', part)} AND (APVVCD IS NULL OR APVVCD<>'Y')"):
                inv_rp.setdefault(a['INV'], set()).add(a['RP'])
            for pl, tx, no, sq, inv in lst:
                if inv in inv_rp and (cp, no, sq) not in rpkeys: rpkeys[(cp, no, sq)] = inv_rp[inv]
    allrp = {}
    for cp in {k[0] for k in rpkeys}:
        nos = sorted({rp for k, v in rpkeys.items() if k[0] == cp for rp in v})
        for part in chunks(nos):
            for x in L.fetch('請款', [f"H.APCPCD={lit(cp)}", inlist('H.APPMNO', part)]): allrp[(cp, x['code'])] = x
    for k, v in rpkeys.items():
        res[k] = [allrp[(k[0], rp)] for rp in sorted(v) if (k[0], rp) in allrp]
    return res

def _row(kind, reqs, po, pokey, rc, rp, hits):
    g = lambda x, f: (x['meta'].get(f, '') if x else '')
    one = lambda xs, fn: '、'.join(dict.fromkeys(v for v in (fn(x) for x in xs) if v))
    nosq = lambda x: f"{x['code']}-{x['seq']}" if x and x['seq'] not in ('', None) else (x['code'] if x else '')
    item_src = po or (reqs[0] if reqs else None) or rc
    po_no = nosq(po) if po else (f"{pokey[1]}-{pokey[2]}" if pokey else '')
    return {
        '類型': kind,
        '請購單號': one(reqs, nosq), '請購日期': one(reqs, lambda x: x['dt']), '請購人': one(reqs, lambda x: x['meta'].get('請購人', '')),
        '請購部門': one(reqs, lambda x: x['meta'].get('部門', '')),
        '品名': g(item_src, '品名'), '規格': g(item_src, '規格'), '請購數量': one(reqs, lambda x: x['meta'].get('數量', '')),
        '請購備註': one(reqs, lambda x: x['meta'].get('備註', '')),
        '採購單號': po_no, '採購日期': po['dt'] if po else '', '廠商': g(po, '廠商'),
        '採購數量': g(po, '採購數量') or g(po, '訂單數量'), '採購金額': g(po, '金額'), '採購備註': g(po, '備註'),
        '進貨/收驗單號': nosq(rc) if rc else '', '進貨日期': rc['dt'] if rc else '',
        '進貨數量': (g(rc, '驗收數量') or g(rc, '數量')) if rc else '', '發票': g(rc, '發票'),
        '進貨備註': (g(rc, '備註') or (g(rc, '異動') if rc and rc['ntype'] == '庫存異動' else '')) if rc else '',
        '請款單號': rp['code'] if rp else '', '請款日期': rp['dt'] if rp else '', '請款金額': g(rp, '金額'),
        '請款人': g(rp, '請款人'), '請款摘要': g(rp, '摘要'), '請款備註': g(rp, '備註'),
        '付款單號': '', '付款日期': '', '本張沖銷金額': '', '付款單總額': '', '_rp': rp,
        '符合的搜尋結果': '、'.join(sorted(hits or [])),
    }

Live.chain_rows = _chain_rows

def export_xlsx(path, L, recs):
    """Excel：第一頁「請採進請款」一組一列；第二頁「搜尋結果明細」各類別原始欄位。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    chains = L.chain_rows(recs)
    wb = Workbook(); ws = wb.active; ws.title = '請採進請款'
    ws.append(CHAIN_COLS)
    grp = {'請購': 'DDEBF7', '採購': 'E2EFDA', '進貨': 'FFF2CC', '請款': 'FCE4D6', '付款': 'EDE1F5', '本張': 'EDE1F5'}
    for i, c in enumerate(CHAIN_COLS, 1):
        cell = ws.cell(1, i); cell.font = Font(bold=True)
        for k, col in grp.items():
            if c.startswith(k) or (k == '進貨' and c in ('發票',)) or (k == '採購' and c in ('廠商',)) or (k == '請購' and c in ('品名', '規格')):
                cell.fill = PatternFill('solid', fgColor=col)
    band = PatternFill('solid', fgColor='F2F2F2'); last = None; shade = False
    for r in chains:
        ws.append([r[c] for c in CHAIN_COLS])
        key = r['採購單號'] or r['請購單號'] or r['請款單號']
        if key != last: shade = not shade; last = key
        if shade:
            for i in range(1, len(CHAIN_COLS) + 1): ws.cell(ws.max_row, i).fill = band
    widths = {'品名': 28, '規格': 22, '廠商': 22, '請購備註': 30, '採購備註': 30, '進貨備註': 30, '請款摘要': 30, '請款備註': 30, '符合的搜尋結果': 30}
    for i, c in enumerate(CHAIN_COLS, 1): ws.column_dimensions[get_column_letter(i)].width = widths.get(c, 14)
    ws.freeze_panes = 'B2'; ws.auto_filter.ref = ws.dimensions
    # 明細頁
    ws2 = wb.create_sheet('搜尋結果明細')
    keys = []
    for r in recs:
        for k in r['meta']:
            if k not in keys: keys.append(k)
    ws2.append(['類別', '日期', '單號', '序號', '標題'] + keys)
    for c in ws2[1]: c.font = Font(bold=True)
    for r in recs: ws2.append([r['ntype'], r['dt'], r['code'], r['seq'], r['title']] + [r['meta'].get(k, '') for k in keys])
    ws2.freeze_panes = 'A2'; ws2.auto_filter.ref = ws2.dimensions
    wb.save(path)
    return len(chains), len(recs)

# ------------------------------------------------------------------ 命令列
def main(argv):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')
    a = {'--type': '全部', '--limit': '30'}; q = []; i = 0
    while i < len(argv):
        if argv[i] in ('--type', '--limit', '--id', '--exclude', '--from', '--to', '--xlsx'): a[argv[i]] = argv[i + 1]; i += 2
        else: q.append(argv[i]); i += 1
    L = Live(workers=4, on_status=lambda s: print(s, file=sys.stderr))
    try:
        if '--id' in a:
            me, rels = L.detail(a['--id'])
            if not me: print('查無此單據:', a['--id']); return
            print(f"● {me['title']}  [{me['dt']}]")
            for k, v in me['meta'].items():
                if v: print(f"    {k}: {v}")
            print('  關聯:')
            for ar, rel, x in rels: print(f"    {ar} {rel}: {x['title']}  (id={x['id']})")
            return
        text = ' '.join(q)
        if not text: print('用法: erp_live.py <關鍵字...> [--type 類別] [--limit N] [--exclude 字] [--from YYYYMMDD] [--to YYYYMMDD] | --id <id>'); return
        lim = int(a['--limit'])
        if '--xlsx' in a:   # 匯出 Excel（全部符合資料，不受 --limit 限制）
            rows, _ = L.search(text, a['--type'], a.get('--exclude', ''), a.get('--from', ''), a.get('--to', ''), 0)
            nc, nr = export_xlsx(a['--xlsx'], L, rows)
            print(f"已匯出：請採進請款 {nc} 組、搜尋結果 {nr} 筆 → {a['--xlsx']}"); return
        rows, more = L.search(text, a['--type'], a.get('--exclude', ''), a.get('--from', ''), a.get('--to', ''), lim)
        print(f"關鍵字「{text}」{'/' + a['--type'] if a['--type'] != '全部' else ''} 共 {len(rows)} 筆" + (f"（{','.join(more)} 超過 {lim} 筆，只列最新）" if more else '') + "（即時 ERP）")
        for r in rows:
            print(f"  [{r['ntype']}] {r['dt'] or '':<10} {r['title']}")
            print(f"        id={r['id']}")
    finally:
        L.close()

if __name__ == '__main__':
    main(sys.argv[1:])
