# -*- coding: utf-8 -*-
# ERP 即時搜尋：直接查 AS/400 DB2 for i（PRDDTA 現行檔，唯讀 SELECT）。
# 給桌面 GUI（erp_search_gui.py）與命令列（erp-graph.ps1 -Q / -Id）共用。
#
# 速度設計（2026-12-03 實測）：
#  - 一般單據表（2～10 萬筆）直接 %關鍵字% 比對，約 0.5～2 秒。
#  - 庫存異動 IMITHP 52 萬筆，%LIKE% 全表掃描要 10 秒以上，所以只對單號/採購單/料號做「前綴」比對，
#    中文（品名/部門/倉庫/異動別）先在本機主檔快取換成代號再用 IN 查（走索引，0.1～1 秒）。
#  - 名稱解析（廠商/員工/部門/倉庫/異動別/品名）用啟動時載入的主檔快取，不再 JOIN。
#  - 開 N 條連線（ErpServer 常駐，2026-12-17 起 N 條共用一個 JVM）平行查各類別。
import os, re, sys, json, io, math, threading, queue
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from erp_client import Erp, ErpError, open_erps, lit, like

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
    def __init__(self, q, ex=None):
        """q(sql)->rows。有 ex（執行緒池）時各主檔平行載入（2026-12-14）。"""
        SQL = {'party': "SELECT UTOBNO,UTOBCN,UTOBCA FROM PRDDTA.UTOBJP", 'emp': "SELECT HREMNO,HRECNM FROM PRDDTA.HREPMP",
               'dept': "SELECT HRCPCD,HRDEPT,HRDPNM,HRDPAB FROM PRDDTA.HRDPTP", 'wh1': "SELECT PRWHSC,PRWHSD FROM PRDDTA.PRWHSP",
               'wh2': "SELECT IMWHCD,IMWHNM FROM PRDDTA.IMWHSP", 'mv': "SELECT IMTHTX,IMTHTY,IMTXDS FROM PRDDTA.IMTXCP",
               'item': "SELECT IMITNO,IMICDS,IMISPC FROM PRDDTA.IMITMP",
               'leg1': "SELECT HRDEPT,HRDPNM FROM PRDDTA.HRDPTP0620 WHERE HRCPCD='SDTI'", 'leg2': "SELECT HRDEPT,HRDPNM FROM PRDDTA1228.HRDPTP WHERE HRCPCD='SDTI'",
               'leg3': "SELECT HRDEPT,HRDPNM FROM SDTLIB.HRDPTP WHERE HRCPCD='SDTI'"}
        def one(k):
            try: return k, q(SQL[k])
            except Exception:
                if k.startswith('leg'): return k, []   # 舊部門備份檔查不到不影響
                raise
        R = dict(ex.map(one, list(SQL)) if ex else map(one, list(SQL)))
        self.party = {r['UTOBNO']: (r['UTOBCN'], r['UTOBCA']) for r in R['party']}
        self.emp = {r['HREMNO']: r['HRECNM'] for r in R['emp']}
        self.dept_cc, self.dept_code = {}, {}
        for r in R['dept']:
            if not r['HRDEPT']: continue
            self.dept_cc[(r['HRCPCD'], r['HRDEPT'])] = (r['HRDPNM'], r['HRDPAB'])
            if r['HRDPNM']: self.dept_code.setdefault(r['HRDEPT'], {}).setdefault(r['HRDPNM'], r['HRDPAB'])
        self.dept_leg = {}
        for k in ('leg1', 'leg2', 'leg3'):
            for r in R[k]:
                if r['HRDEPT'] and r['HRDPNM']: self.dept_leg.setdefault(r['HRDEPT'], r['HRDPNM'])
        self.wh = {r['PRWHSC']: r['PRWHSD'] for r in R['wh1']}
        for r in R['wh2']:
            if r['IMWHCD'] and not self.wh.get(r['IMWHCD']): self.wh[r['IMWHCD']] = r['IMWHNM']
        self.mv = {(r['IMTHTX'], r['IMTHTY']): r['IMTXDS'] for r in R['mv']}
        self.item = {r['IMITNO']: (r['IMICDS'], r['IMISPC']) for r in R['item']}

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

TRUNC = []   # 比對的代號超過上限被截掉時記一筆，search() 結尾提示「結果可能不完整」（2026-12-24）

def inlist(col, codes, cap=20000, step=1000):
    """col IN (...)；超過 step 個就分成多組 OR（DB2 單一 IN 不宜太長），不再截斷；極端超過 cap 才截並記 TRUNC。"""
    if len(codes) > cap: TRUNC.append(col)
    codes = codes[:cap]
    if not codes: return ''
    ps = [f"{col} IN ({','.join(lit(c) for c in codes[i:i + step])})" for i in range(0, len(codes), step)]
    return ps[0] if len(ps) == 1 else '(' + ' OR '.join(ps) + ')'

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
    sel="D.PRCPCD CP,D.PRPONO NO,D.PRPOSQ SQ,D.PRPODT DT,D.PRPRNO PR,D.PRPRSQ PRSQ,D.PRITMN ITM,D.PRITMD DSC,D.PRITMS SPC,D.PRPOVD VD,D.PRPOPU QTY,D.PRPOUM UM,D.PRPDSO AMT,D.PRPDIU RCV,D.PRPLST ST,D.PRRQDP RQ,H.PRPHDP PH,H.PRCRUR CR,H.PRBUYR BY,D.UTLUSR LU",
    frm="PRDDTA.PRPODP D LEFT JOIN PRDDTA.PRPOHP H ON H.PRCPCD=D.PRCPCD AND H.PRPONO=D.PRPONO WHERE " + NOTVOID.format(a='D', c='PRVVCD'),
    like=['D.PRPONO', 'D.PRITMD', 'D.PRITMN', 'D.PRITMS', 'D.PRPRNO'],
    codes=[('party', 'D.PRPOVD'), ('dept', 'D.PRRQDP'), ('dept', 'H.PRPHDP'), ('item', 'D.PRITMN'), ('emp', 'H.PRCRUR'), ('emp', 'H.PRBUYR'), ('emp', 'D.UTLUSR')]),
 '物料採購': dict(key='MPO', dt='D.POPODT',
    sel="D.POCPCD CP,D.POPONO NO,D.POPSEQ SQ,D.POPODT DT,D.POITEM ITM,D.POITNM DSC,D.POISPC SPC,D.POPOVD VD,D.POPOWH WH,D.POPDPT DP,D.POBUYR BY,D.POPOOQ QTY,D.POPOUM UM,D.PORHAM AMT,D.PODSTQ INQ,D.PORLNO PR,D.PORLSQ PRSQ,D.POPLST ST,H.POCRUR CR,D.UTLUSR LU",
    frm="PRDDTA.POPOLP D LEFT JOIN PRDDTA.POPOHP H ON H.POCPCD=D.POCPCD AND H.POPONO=D.POPONO WHERE " + NOTVOID.format(a='D', c='POVVCD'),
    like=['D.POPONO', 'D.POITNM', 'D.POITEM', 'D.POISPC', 'D.PORLNO'],
    codes=[('party', 'D.POPOVD'), ('emp', 'D.POBUYR'), ('dept', 'D.POPDPT'), ('item', 'D.POITEM'), ('wh', 'D.POPOWH'), ('emp', 'H.POCRUR'), ('emp', 'D.UTLUSR')]),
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
    sel="H.APCPCD CP,H.APPYNO NO,'' SQ,H.APPYDT DT,H.APOBCD OB,H.APCRCD CUR,H.APPTAM AMT,H.APPYTY TY,H.APDEPT DP,H.APVONO VO,H.UTLUSR LU",
    frm="PRDDTA.APPYMP H WHERE 1=1",
    like=[], pref=['H.APPYNO', 'H.APVONO'],
    exists=[("H.APPYNO", "SELECT DISTINCT P.APPYNO K FROM PRDDTA.APPYDP P WHERE P.APNTNO LIKE {v}")],  # 票據號碼
    codes=[('party', 'H.APOBCD'), ('dept', 'H.APDEPT'), ('emp', 'H.UTLUSR')]),
 # 固定資產（2026-12-24）：取得單 FAGETP（一次取得一批，資產編號 FAASNF～FAASNT）→ 資產卡 FAASMP（每個資產一張，FAGTNO 指回取得單）；
 # 兩者都記著請款單號 FAPLNO，所以固定資產經由「請款」往前連到收驗／採購／請購（資產卡本身沒有請購單號）
 '資產取得': dict(key='FAG', dt='D.FAPUDT',
    sel="D.FACPCD CP,D.FAGTNO NO,'' SQ,D.FAPUDT DT,D.FAASCN DSC,D.FASSPC SPC,D.FAPUQT QTY,D.FAPUCS AMT,D.FASUPL VD,D.FAIVNO INV,D.FAPLNO RP,D.FAASNF A1,D.FAASNT A2,D.FAVONO VO,D.FARMTX RMK",
    frm="PRDDTA.FAGETP D WHERE 1=1",
    like=['D.FAGTNO', 'D.FAASCN', 'D.FASSPC', 'D.FAIVNO', 'D.FAPLNO', 'D.FARMTX'],
    codes=[('party', 'D.FASUPL')]),
 '資產卡': dict(key='FAC', dt='D.FAPUDT',
    sel="D.FACPCD CP,D.FAASNO NO,'' SQ,D.FAPUDT DT,D.FAASCN DSC,D.FASSPC SPC,D.FAPUCS AMT,D.FASUPL VD,D.FAIVNO INV,D.FAPLNO RP,D.FAGTNO GT,D.FAMGDE DP,D.FAKEPR KP,D.FAASST ST,D.FASNNO SN,D.FASMDN MD,D.FAVONO VO,D.FARMTX RMK",
    frm="PRDDTA.FAASMP D WHERE 1=1",
    like=['D.FAASNO', 'D.FAASCN', 'D.FASSPC', 'D.FASMDN', 'D.FASNNO', 'D.FAIVNO', 'D.FAPLNO', 'D.FAGTNO', 'D.FARMTX'],
    codes=[('party', 'D.FASUPL'), ('dept', 'D.FAMGDE'), ('emp', 'D.FAKEPR')]),
 '庫存異動': dict(key='IM', dt='D.IMTHDT',
    sel="D.IMCPCD CP,D.IMPLCD PL,D.IMTHNO NO,D.IMTHSQ SQ,D.IMTHDT DT,D.IMTHTX TX,D.IMTHTY TY,D.IMTHPD ITM,D.IMTHWH WH,D.IMTHDM DP,D.IMTHPO PO,D.IMTHPL POSQ,D.IMTSNO SNO,D.IMTHDN DN,D.IMTHUQ QTY",
    frm="PRDDTA.IMITHP D WHERE 1=1",
    like=[], pref=['D.IMTHNO', 'D.IMTHPO', 'D.IMTHPD'],
    codes=[('item', 'D.IMTHPD'), ('dept', 'D.IMTHDM'), ('wh', 'D.IMTHWH'), ('mv', 'D.IMTHTX')]),
}
T = {k: T[k] for k in ('請購', '物料請購', '採購', '物料採購', '採購變更', '收驗', '庫存異動', '請款', '付款', '資產取得', '資產卡')}   # 依流程排序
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

# 本機文字快取（2026-12-14）：把各單據「拿來比對的欄位」整批載入記憶體，搜尋在本機比對完，
# 只用單號向 ERP 撈符合的那幾筆（走索引，約 0.05 秒）。%關鍵字% 不再對 AS/400 全表掃描（原本請款 3～5 秒）。
#  - 新單：另外補查「單號 > 快取最大單號」的資料（約 0.1 秒），剛開的單也查得到。
#  - 改過的舊單：背景每 CACHE_TTL 秒整批重載一次；載入失敗就繼續用舊快取，快取還沒好時走原本的 SQL 比對。
#  - 庫存異動（52 萬筆）、付款、採購變更不快取：本來就只用前綴/IN 查，已經很快。
CACHE_TYPES = ['請購', '物料請購', '採購', '物料採購', '收驗', '請款']
CACHE_TTL = 300

def _sel_map(sel):
    m = {}
    for part in sel.split(','):
        expr, alias = part.strip().rsplit(' ', 1)
        m[alias] = expr
    return m

def cache_spec(t):
    d = T[t]; km = _sel_map(d['sel'])
    cols = list(dict.fromkeys(d.get('like', []) + d.get('pref', []) + [c for _, c in d.get('codes', [])]))
    sql = (f"SELECT {km['CP']} CP,{km['NO']} NO,{km['SQ']} SQ,{d['dt']} DT," + ','.join(f"{c} C{i}" for i, c in enumerate(cols))
           + f" FROM {d['frm']}")
    return dict(cols=cols, sql=sql, cp=km['CP'], no=km['NO'], sq=km['SQ'])

def chunks(xs, n=500):
    xs = list(xs)
    for i in range(0, len(xs), n): yield xs[i:i + n]
# 2026-12-24 採購入庫：物料採購的入庫存在 IMITHP（異動碼 FB 採購入庫確認＝類型 33，退回 GA＝41；21 接收、31 檢驗入庫），
# 用 IMTHPO/IMTHPL 對回採購單。查詢仍走「庫存異動」規格，rec() 依類型與採購單把它標成 ntype『採購入庫』（單號 id 不變）。
RCV_TY = {'21': '接收待檢', '31': '入庫', '33': '入庫', '41': '退回'}
RCV_TYPES = ('庫存異動', '採購入庫')
ALL_TYPES = [t for t in DOC_TYPES if t != '庫存異動'] + ['採購入庫', '庫存異動', '廠商', '品項', '倉庫', '人員', '部門']

NET_ERR = ('timed out', 'timeout', 'establish the connection', 'connection refused', 'connection reset', 'unknownhost', 'no route', 'network')

def _retry(fn, tries=3):
    """開 ERP 連線；AS/400 偶爾連線逾時，最多重試 tries 次（2026-12-14）。
    只重試網路類錯誤；帳密錯誤、密碼過期、帳號停用等**不重試**（重試會讓 ERP 帳號被鎖）。"""
    import time
    for i in range(tries):
        try: return fn()
        except Exception as e:
            if i == tries - 1 or not any(k in str(e).lower() for k in NET_ERR): raise
            time.sleep(1 + 2 * i)

class Live:
    def __init__(self, workers=4, on_status=None, cred=None, cache=True):
        import time
        say = on_status or (lambda s: None)
        say('連線 ERP 中…')
        self._cred = cred
        # 2026-12-17：workers 條連線共用一個 Java 服務。服務先登入一條（帳密錯時只失敗一次，避免帳號被鎖），
        # 其餘在背景登入；某條連不上時，查詢時會再自動連。
        erps = _retry(lambda: open_erps(max(workers, 1), cred))
        self.pool = queue.Queue()
        for e in erps: self.pool.put(e)
        self.erps = erps
        self._erps_lock = threading.Lock()
        self.ex = ThreadPoolExecutor(max(workers * 3, 12))   # 工作數 > 連線數：本機比對與等 ERP 可以重疊
        self.ex2 = ThreadPoolExecutor(8)                     # 給 _search_cached 內部平行用，避免與外層搶同一池而卡住
        self.last_errors, self.notice = {}, ''
        say('載入主檔與備註…')
        self._rmk, self._rmk_at, self._rmk_lock = {}, 0, threading.Lock()
        self._rmk_busy = False
        # 2026-12-24 速度：備註（約 2.5 秒）和主檔（約 1.2 秒）互不相干，同時載入，啟動少等約 1 秒
        rmk_err = []
        def _rmk_first():
            try: self.load_rmk(force=True)
            except Exception as e: rmk_err.append(e)
        th = threading.Thread(target=_rmk_first, daemon=True); th.start()
        self.m = Masters(self.q, self.ex)
        th.join()
        if rmk_err: raise rmk_err[0]
        # 本機文字快取：背景載入，載好前搜尋走原本的 SQL 比對（2026-12-14）
        self._tc, self._tc_lock, self._stop = {}, threading.Lock(), threading.Event()
        if cache:
            threading.Thread(target=self._tc_loop, daemon=True).start()

    def run(self, fn):
        """借一條連線執行；查詢服務掛掉時自動重開一條再試一次（2026-12-14）。"""
        e = self.pool.get()
        try:
            try: return fn(e)
            except ErpError:
                if e.p.poll() is None: raise          # 服務還活著＝SQL 本身的錯誤，不重試
                _retry(e.revive)                      # 共用的服務重開一次（各條連線一起恢復）
                return fn(e)
        finally: self.pool.put(e)

    def q(self, sql, mx=0):
        return self.run(lambda e: e.q(sql, mx))

    def close(self):
        try: self._stop.set()
        except Exception: pass
        for e in list(self.erps):
            try: e.close()
            except Exception: pass

    # ---------------- 條件
    def _kw_cond(self, t, w):
        """單一關鍵字在某類別的 OR 條件。"""
        d = T[t]; parts = []
        if is_code(w):
            # 單號/代號：ERP 存大寫，用「前綴」比對（可走索引；%..% 或 UPPER() 會全表掃描，慢 3～5 倍）
            pre = "'" + w.upper().replace("'", "''").replace('!', '!!').replace('%', '!%').replace('_', '!_') + "%'"
            for c in d.get('like', []) + d.get('pref', []): parts.append(f"{c} LIKE {pre}{ESC}")
            for col, sub in d.get('exists', []):   # 先查子表拿到單號清單再 IN（OR 裡放子查詢 DB2 會變很慢）
                ks = [r['K'] for r in self.q(sub.format(v=pre + ESC) + ' FETCH FIRST 20000 ROWS ONLY')]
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
        # 請款：SQ 用明細項次 APPMSQ，才能標出「第幾項」的小備註（2026-12-14）
        'PRDDTA.APPADP': "SELECT '' FL,APCPCD CP,APPMNO NO,APPMSQ SQ,0 RS,APTPMK RM FROM PRDDTA.APPADP WHERE APTPMK<>'' AND (APVVCD IS NULL OR APVVCD<>'Y')",
    }
    def load_rmk(self, force=False):
        """force=True 同步載入；否則過期（5 分鐘）時在背景更新，搜尋先用舊資料，不卡畫面（2026-12-14）。"""
        import time
        if not force:
            if (self._rmk_at and time.time() - self._rmk_at < 300) or self._rmk_busy: return
            self._rmk_busy = True
            def bgload():
                try: self.load_rmk(force=True)
                except Exception: pass              # 更新失敗就繼續用舊的備註資料
                finally: self._rmk_busy = False
            threading.Thread(target=bgload, daemon=True).start(); return
        def one(tb):
            rows = self.q(self.RMK_SQL[tb])
            rows.sort(key=lambda r: (r['NO'], str(r['SQ']).strip().zfill(5), str(r['RS']).strip().zfill(5)))
            lst, idx, bydoc = [], {}, {}
            for r in rows:
                rm = (r['RM'] or '').strip()
                if not rm: continue
                sq = str(r['SQ']).strip()
                k = (r['FL'], r['CP'], r['NO'], sq)
                lst.append((k, rm.upper())); idx.setdefault(k, []).append(rm)
                bydoc.setdefault((r['FL'], r['CP'], r['NO']), []).append((sq, rm))
            return tb, (lst, idx, bydoc)
        data = dict(self.ex.map(one, list(self.RMK_SQL)))
        with self._rmk_lock: self._rmk = data; self._rmk_at = time.time()

    def _rmk_hits(self, t, w):
        """備註含關鍵字的 (公司, 單號, 序號)；序號 0＝單頭備註（整張單）。
        同一個字在同一份備註資料只掃一次（請購/採購/收驗共用 PRRMKP），結果依檔別再篩。"""
        d = RMK[t]; fls = d[7]; W = w.upper()
        data = self._rmk.get(d[0], ([], {}, {}))
        memo = getattr(self, '_rmk_memo', None)
        if memo is None or memo[0] is not data: memo = self._rmk_memo = (data, {})
        key = (d[0], W)
        allhits = memo[1].get(key)
        if allhits is None:
            allhits = memo[1][key] = [(fl, cp, no, sq) for (fl, cp, no, sq), rm in data[0] if W in rm]
            if len(memo[1]) > 200: memo[1].clear()
        return sorted({(cp, no, sq) for fl, cp, no, sq in allhits if not fls or fl in fls})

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
        """備註分兩層（2026-12-14）：
        meta['大備註']＝單頭備註（備註序號 0，整張單共用）；meta['小備註']＝這一項的明細備註；
        meta['整張小備註']＝同一張單每一項的小備註（兩項以上有小備註時才有）。
        請款的大備註就是摘要欄，小備註是請款明細 APTPMK，整張單列出「第N項：…」。
        標題尾端附〔大備註 …〕〔小備註 …〕各前 20 字。"""
        if t not in RMK or not recs: return recs
        d = RMK[t]; fls = d[7] or ('',)
        _, idx, bydoc = self._rmk.get(d[0], ([], {}, {}))
        def uniq(xs): return list(dict.fromkeys(x for x in xs if x))
        short = lambda v: v[:20] + ('…' if len(v) > 20 else '')
        for r in recs:
            cp = r['raw'].get('CP', ''); no = r['code']; sq = str(r['seq']).strip()
            big, small = [], []
            if d[3] is None:          # 請款：整張單，列出每一項的小備註
                bysq = {}
                for fl in fls:
                    for s, rm in bydoc.get((fl, cp, no), []): bysq.setdefault(rm, []).append(s)
                for rm, ss in bysq.items():
                    ss = sorted(dict.fromkeys(ss), key=lambda x: int(x) if x.isdigit() else 0)
                    small.append(f"第{'、'.join(ss)}項：{rm}")
            else:
                for fl in fls:
                    big += idx.get((fl, cp, no, '0'), [])
                    if sq not in ('', '0'): small += idx.get((fl, cp, no, sq), [])
                # 整張小備註（2026-12-14）：同一張單每一項的小備註都列出來「第1項：…／第2項：…」，
                # 找到其中一項時也看得到其他項寫了什麼（只有一項有小備註時不重複列）。
                bysq = {}
                for fl in fls:
                    for s, rm in bydoc.get((fl, cp, no), []):
                        if s not in ('', '0') and rm not in bysq.setdefault(s, []): bysq[s].append(rm)
                if len(bysq) >= 2:
                    r['meta']['整張小備註'] = ' ／ '.join(f"第{s}項：{'；'.join(v)}" for s, v in sorted(bysq.items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0))
            big, small = uniq(big), uniq(small)
            tag = ''
            if big:
                v = '；'.join(big); r['meta']['大備註'] = v; tag += f"  〔大備註 {short(v)}〕"
            if small:
                v = '；'.join(small); r['meta']['小備註'] = v; tag += f"  〔小備註 {short(v)}〕"
            r['title'] += tag
        return recs

    # ---------------- 本機文字快取
    @staticmethod
    def _tc_parse(src, n, maxno):
        itn = sys.intern; rows = []
        for r in src:
            cp, no = r['CP'], r['NO']
            dt = r['DT'].strip(); dti = int(dt) if dt.isdigit() else 0
            rows.append((itn(cp), no, str(r['SQ']).strip(), dti, tuple(itn(r[f'C{i}']) if len(r[f'C{i}']) <= 12 else r[f'C{i}'] for i in range(n))))
            if no > maxno.get(cp, ''): maxno[cp] = no
        return rows

    def _tc_load(self, t):
        import time
        sp = cache_spec(t); maxno = {}
        src = self._tc_rows_recv(sp) if t == '收驗' else self.q(sp['sql'])
        rows = self._tc_parse(src, len(sp['cols']), maxno)
        rows.sort(key=lambda x: x[3], reverse=True)
        with self._tc_lock: self._tc[t] = dict(sp, rows=rows, maxno=maxno, at=time.time(), delta_at=time.time())

    def _tc_delta(self, t, every=10):
        """把快取之後新開的單（單號 > 快取最大單號）補進快取。只用單號範圍查（走索引，約 0.05 秒），最多每 every 秒一次。"""
        import time
        tc = self._tc.get(t)
        if not tc or not tc['maxno'] or time.time() - tc.get('delta_at', 0) < every: return
        tc['delta_at'] = time.time()
        newer = ' OR '.join(f"({tc['cp']}={lit(cp)} AND {tc['no']}>{lit(mx)})" for cp, mx in tc['maxno'].items())
        maxno = dict(tc['maxno'])
        new = self._tc_parse(self.q(tc['sql'] + f" AND ({newer})"), len(tc['cols']), maxno)
        if new:
            rows = sorted(new + tc['rows'], key=lambda x: x[3], reverse=True)
            with self._tc_lock: self._tc[t] = dict(tc, rows=rows, maxno=maxno)

    def _tc_rows_recv(self, sp):
        """收驗：明細＋單頭＋採購明細三表 JOIN 整檔撈會超過 2 分鐘，改成三個檔分開撈、在本機對起來（各 1～2 秒）。"""
        cols = sp['cols']
        dc = [c for c in cols if c.startswith('D.')]; hc = [c for c in cols if c.startswith('H.')]; pc = [c for c in cols if c.startswith('P.')]
        sel = lambda cs: ''.join(f",{c} X{i}" for i, c in enumerate(cs))
        sqls = [f"SELECT D.PRCPCD CP,D.PRITNO NO,D.PRITSQ SQ,D.PRPONO K1,D.PRPOSQ K2{sel(dc)} FROM PRDDTA.PRRIDP D WHERE " + NOTVOID.format(a='D', c='PRVVCD'),
                f"SELECT H.PRCPCD CP,H.PRITNO NO,H.PRITDT DT{sel(hc)} FROM PRDDTA.PRRIHP H",
                f"SELECT P.PRCPCD CP,P.PRPONO K1,P.PRPOSQ K2{sel(pc)} FROM PRDDTA.PRPODP P"]
        r1, r2, r3 = self.ex.map(self.q, sqls)
        hd = {(r['CP'], r['NO']): r for r in r2}
        pd = {(r['CP'], r['K1'], r['K2'].strip()): r for r in r3}
        out = []
        for r in r1:
            h = hd.get((r['CP'], r['NO']), {}); p = pd.get((r['CP'], r['K1'], r['K2'].strip()), {})
            x = {'CP': r['CP'], 'NO': r['NO'], 'SQ': r['SQ'], 'DT': h.get('DT', '')}
            for i, c in enumerate(cols):
                src, lst = (r, dc) if c.startswith('D.') else (h, hc) if c.startswith('H.') else (p, pc)
                x[f'C{i}'] = src.get(f'X{lst.index(c)}', '') if src else ''
            out.append(x)
        return out

    def _tc_loop(self):
        while not self._stop.is_set():
            for t in CACHE_TYPES:
                if self._stop.is_set(): return
                try: self._tc_load(t)
                except Exception: pass          # 這次載入失敗：保留舊快取（或維持走 SQL），下輪再試
            self._stop.wait(CACHE_TTL)

    def cache_ready(self):
        return [t for t in CACHE_TYPES if t in self._tc]

    def _matcher(self, t, w, cols):
        """回傳 f(row)->bool，邏輯與 _kw_cond 產生的 SQL 相同，只是在本機比對。"""
        d = T[t]; code = is_code(w); W = w.upper()
        ix = {c: i for i, c in enumerate(cols)}
        like_i = [ix[c] for c in d.get('like', [])]
        pref_i = [ix[c] for c in d.get('pref', [])] if code else []
        code_sets = []
        for kind, col in d.get('codes', []):
            if kind == 'item' and code and col.startswith('D.IMTHPD'): continue
            st = set(getattr(self.m, kind + '_codes')(w))
            if st: code_sets.append((ix[col], st))
        ex_keys = set()
        if code:
            pre = "'" + W.replace("'", "''").replace('!', '!!').replace('%', '!%').replace('_', '!_') + "%'"
            for col, sub in d.get('exists', []):
                ex_keys |= {r['K'] for r in self.q(sub.format(v=pre + ESC) + ' FETCH FIRST 20000 ROWS ONLY')}
        docs, lines = set(), set()
        if t in RMK:
            csq = RMK[t][8][2]
            for cp, no, sq in self._rmk_hits(t, w):
                if not csq or str(sq).strip() in ('0', ''): docs.add((cp, no))
                else: lines.add((cp, no, str(sq).strip()))
        txt_i = like_i + pref_i
        def f(r):
            cp, no, sq, dt, v = r
            if code:
                for i in txt_i:
                    if v[i].startswith(W): return True
            else:
                for i in like_i:
                    if w in v[i]: return True
            for i, st in code_sets:
                if v[i] in st: return True
            if ex_keys and no in ex_keys: return True
            if docs and (cp, no) in docs: return True
            if lines and (cp, no, sq) in lines: return True
            return False
        return f

    def _search_cached(self, t, words, excl, d1, d2, lim):
        try: self._tc_delta(t)
        except Exception: pass                  # 補新單失敗不影響（背景整批重載時會補上）
        tc = self._tc[t]; cols = tc['cols']
        ms = [self._matcher(t, w, cols) for w in words]
        xs = [self._matcher(t, w, cols) for w in excl]
        lo = int(d1) if d1 else None; hi = int(d2) if d2 else None
        hits = []
        for r in tc['rows']:                   # 已依日期新→舊排好
            if lo is not None and r[3] < lo: continue
            if hi is not None and r[3] > hi: continue
            if all(m(r) for m in ms) and not any(x(r) for x in xs): hits.append(r)
        take = hits[:lim] if lim else hits
        # 只用單號撈完整資料（走索引）
        want = {(r[0], r[1], r[2]) for r in take}; order = {(r[0], r[1], r[2]): i for i, r in enumerate(take)}
        bycp = {}
        for r in take: bycp.setdefault(r[0], []).append(r[1])
        jobs = [[f"{tc['cp']}={lit(cp)}", inlist(tc['no'], part)] for cp, nos in bycp.items() for part in chunks(sorted(set(nos)), 300)]
        futs = [self.ex2.submit(self.fetch, t, j, 0, '', False) for j in jobs]   # 下面依 order 在本機排序，SQL 不必 ORDER BY
        got = {}
        for f in futs:
            for x in f.result():
                k = (x['raw'].get('CP', ''), x['code'], str(x['seq']).strip())
                if k in want: got[k] = x
        recs = sorted(got.values(), key=lambda x: order[(x['raw'].get('CP', ''), x['code'], str(x['seq']).strip())])
        if lim: recs = recs[:lim]
        return self.attach_rmk(t, recs)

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
        if order != '':   # order='' ＝ 呼叫端自己會排序，不讓 ERP 排（省時間）
            sql += f" ORDER BY {order or d['dt'] + ' DESC'}"
        if limit: sql += f" FETCH FIRST {int(limit)} ROWS ONLY"
        recs = [self.rec(t, r) for r in self.q(sql)]
        return self.attach_rmk(t, recs) if rmk else recs

    # ---------------- 搜尋
    FAST_FIRST = ['付款', '請款', '請購', '採購', '收驗', '物料請購', '物料採購', '採購變更', '庫存異動']   # 送出順序：最快的先、最慢的（請款）緊接著，其餘快的接續；連線只有 2 條，這樣先出畫面又不拖長總時間

    def search(self, text, ntype='全部', excl='', d1='', d2='', limit=300, on_part=None):
        """回傳 (records, more_flag_by_type)。limit=0 不限。
        on_part(類別, 該類筆數已截到上限後的 rows, 該類是否超過上限, 該類是否失敗)：每一類查完就呼叫一次（可在不同執行緒），
        讓畫面先顯示先查到的類別；最後的回傳值與不傳 on_part 時完全相同。"""
        words, ex = text.split(), excl.split()
        types = [x for x in ALL_TYPES if x != '採購入庫'] if ntype == '全部' else ['庫存異動' if ntype == '採購入庫' else ntype]
        self.load_rmk()
        lim = limit + 1 if limit else 0
        errors = {}
        def one(t):
            try:
                if t in T:
                    if not words and not (d1 or d2): return t, []
                    if t in self._tc: return t, self._search_cached(t, words, ex, d1, d2, lim)
                    if ex and not T[t].get('exists'): return t, self._fetch_excl(t, words, ex, d1, d2, lim)
                    c = self.where(t, words, ex, d1, d2)
                    if c is not None and ntype in RCV_TYPES and t == '庫存異動':   # 採購入庫／庫存異動兩個選項共用同一張表，在 SQL 就分開（不然先截筆數會漏）
                        isrcv = "D.IMTHPO<>'' AND D.IMTHTY IN ('21','31','33','41')"
                        c = c + [isrcv if ntype == '採購入庫' else f"NOT ({isrcv})"]
                    return t, ([] if c is None else self.fetch(t, c, lim))
                return t, self.master_search(t, words, ex)
            except Exception as e:            # 某一類查失敗不影響其他類（2026-12-14）
                errors[t] = str(e)[:200]; return t, []
        out, more = [], {}
        def fin(t, rows):
            over = bool(lim and len(rows) > limit)
            return rows[:limit] if over else rows, over
        def part(t, rows):
            rows, over = fin(t, rows)
            if on_part:
                if ntype in RCV_TYPES: rows = [r for r in rows if r['ntype'] == ntype]
                try: on_part(('採購入庫' if ntype == '採購入庫' and t == '庫存異動' else t), rows, over, t in errors)
                except Exception: pass
            return t, rows
        if on_part:
            from concurrent.futures import as_completed
            rank = {t: i for i, t in enumerate(self.FAST_FIRST)}
            futs = [self.ex.submit(one, t) for t in sorted(types, key=lambda t: rank.get(t, -2 if t not in T else 3))]   # 主檔類（廠商、品項…）在本機，排最前面
            res = {}
            for f in as_completed(futs):
                t, rows = f.result(); res[t] = rows; part(t, rows)
            results = [(t, res[t]) for t in types]
        else:
            results = list(self.ex.map(one, types))
        for t, rows in results:
            if lim and len(rows) > limit: more[t] = True; rows = rows[:limit]
            out += rows
        if ntype in RCV_TYPES:   # 採購入庫／庫存異動兩個選項共用同一個查詢，依標示分開
            out = [r for r in out if r['ntype'] == ntype]
            if ntype == '採購入庫' and '庫存異動' in more: more = {'採購入庫': more['庫存異動']}
        out.sort(key=lambda r: r['dt'] or '', reverse=True)
        self.notice = '關鍵字比對到的代號超過 2 萬個，結果可能不完整，請加更精確的字' if TRUNC else ''; TRUNC.clear()
        if ntype == '採購入庫' and '庫存異動' in errors: errors = {'採購入庫': errors['庫存異動']}
        self.last_errors = errors
        return out, more

    def _fetch_excl(self, t, words, ex, d1, d2, lim):
        """有排除字：不讓 ERP 算 NOT（加了 NOT，請購／收驗會從幾秒變成逾時）。
        ERP 只查「不排除」的條件，並把判斷排除要用的欄位一起取回，在本機用同一套比對（_matcher）過濾；
        每類筆數上限在過濾「之後」才算：不夠就加大抓取筆數再查，超過 2 萬仍不夠才退回 NOT 查詢。"""
        base = self.where(t, words, [], d1, d2)
        if base is None: return []
        d = T[t]; sp = cache_spec(t); cols = sp['cols']
        xs = [self._matcher(t, w, cols) for w in ex]
        a2e = {v: k for k, v in _sel_map(d['sel']).items()}   # 判斷排除要用的欄位都已在原本的 SELECT 裡（各類別都是），不多取欄位
        k = max(lim * 3, 600) if lim else 0
        while True:
            recs0 = self.fetch(t, base, k, rmk=False)
            rows = []
            for x in recs0:
                dt = str(x['dt']).replace('-', '').strip()
                rows.append((x['raw'].get('CP', ''), x['code'], str(x['seq']).strip(), int(dt) if dt.isdigit() else 0, tuple(x['raw'].get(a2e[c], '') for c in cols)))
            keep = [i for i, r in enumerate(rows) if not any(f(r) for f in xs)]
            if not lim or len(keep) >= lim or len(recs0) < k: break
            if k >= 20000:
                c = self.where(t, words, ex, d1, d2)
                return [] if c is None else self.fetch(t, c, lim)
            k = min(k * 4, 20000)
        return self.attach_rmk(t, [recs0[i] for i in (keep[:lim] if lim else keep)])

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
        return res[:5000]

    # ---------------- 記錄 → 標題/內容
    def rec(self, t, r):
        m = self.m; cp = r.get('CP', ''); no, sq = r['NO'], r['SQ']
        if t == '庫存異動':
            nid = f"IM|{cp}|{r['PL']}|{r['TX']}|{no}|{sq}"
        elif t == '採購變更':
            nid = f"MPH|{cp}|{no}|{r['VR']}|{sq}"
        else:
            nid = f"{T[t]['key']}|{cp}|{no}|{sq}"
        dt = ymd(r['DT']); meta = {}; nt = t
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
                    '需求部門': rq, '需求部門代號': r['RQ'], '採購部門': ph, '採購部門代號': r['PH'],
                    '建立人': m.ename(r['CR']) or r['CR'], '建立人代號': r['CR'], '採購人員': m.ename(r['BY']) or r['BY'], '採購人員代號': r['BY'],
                    '最後修改者': m.ename(r['LU']) or r['LU'], '最後修改者代號': r['LU'], '公司別': cp}
        elif t == '物料採購':
            dn = m.dname(cp, r['DP'])
            title = f"物料採購 {no}-{sq} {r['DSC']} / 廠商 {m.pname(r['VD'])}({r['VD']})" + (f" 部門 {dn}" if dn else '')
            meta = {'廠商': m.pfull(r['VD']), '廠商代號': r['VD'], '料號': r['ITM'], '品名': r['DSC'], '規格': r['SPC'], '訂單數量': r['QTY'] + ' ' + r['UM'],
                    '入庫數量': r['INQ'], '金額': r['AMT'], '倉庫': m.whname(r['WH']), '採購員': m.ename(r['BY']), '採購部門': dn, '採購部門代號': r['DP'],
                    '請購單': r['PR'] + (f"-{r['PRSQ']}" if r['PR'] else ''), '狀態': r['ST'],
                    '建立人': m.ename(r['CR']) or r['CR'], '建立人代號': r['CR'], '最後修改者': m.ename(r['LU']) or r['LU'], '最後修改者代號': r['LU'], '公司別': cp}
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
                    '部門': dn, '部門代號': r['DP'], '傳票號碼': r['VO'],
                    '最後修改者': m.ename(r['LU']) or r['LU'], '最後修改者代號': r['LU'], '公司別': cp}
        elif t == '庫存異動':
            desc = m.mv.get((r['TX'], r['TY']), ''); inm = m.iname(r['ITM']); dn = m.dname(cp, r['DP'])
            kind = RCV_TY.get(r['TY']) if (r['PO'] and r['TY'] in RCV_TY) else None
            po = r['PO'] + (f"-{r['POSQ']}" if r['PO'] else '')
            if kind:   # 採購入庫（物料採購）：退回另標，不算入庫
                nt = '採購入庫'
                title = f"{'入庫退回' if kind == '退回' else '採購入庫'} {no}-{sq} {desc} 採購單 {po} 料號 {r['ITM']} {inm} 數量 {r['QTY']} 倉 {m.whname(r['WH'])}"
            else:
                title = f"庫存異動 {no}-{sq} {desc} 料號 {r['ITM']} {inm} 倉 {m.whname(r['WH'])}" + (f" 部門 {dn}" if dn else '')
            meta = {**({'入庫性質': kind} if kind else {}), '異動': desc, '料號': r['ITM'], '品名': inm, '倉庫': m.whname(r['WH']), '數量': r['QTY'],
                    '來源採購單': po, '交運單': r['DN'], '送退貨單': r['SNO'],
                    '部門': dn, '部門代號': r['DP'], '廠別': r['PL'], '公司別': cp}
        elif t == '資產取得':
            title = f"資產取得 {no} {r['DSC']} 金額 {r['AMT']} 數量 {r['QTY']} / 供應商 {m.pname(r['VD'])}({r['VD']}) 請款 {r['RP']}"
            meta = {'資產名稱': r['DSC'], '規格': r['SPC'], '取得數量': r['QTY'], '取得原價': r['AMT'], '供應商': m.pfull(r['VD']), '供應商代號': r['VD'],
                    '發票': r['INV'], '請款單': r['RP'], '資產編號範圍': f"{r['A1']}～{r['A2']}" if r['A1'] else '', '傳票號碼': r['VO'], '備註': r['RMK'], '公司別': cp}
        elif t == '資產卡':
            dn = m.dname(cp, r['DP'])
            title = f"資產卡 {no} {r['DSC']} 取得 {r['GT']} 原價 {r['AMT']} / 保管人 {m.ename(r['KP']) or r['KP']}" + (f" 部門 {dn}" if dn else '')
            meta = {'資產名稱': r['DSC'], '規格': r['SPC'], '型號': r['MD'], '製造序號': r['SN'], '取得原價': r['AMT'], '供應商': m.pfull(r['VD']), '供應商代號': r['VD'],
                    '發票': r['INV'], '請款單': r['RP'], '取得單': r['GT'], '管理部門': dn, '管理部門代號': r['DP'], '保管人': m.ename(r['KP']) or r['KP'],
                    '資產狀態': r['ST'], '傳票號碼': r['VO'], '備註': r['RMK'], '公司別': cp}
        return dict(id=nid, ntype=nt, dt=dt, code=no, seq=sq, title=title, meta=meta, raw=r)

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
    def detail(self, nid, head=False):
        """回傳 (record, [(箭頭, 關係, record)])；查無回傳 (None, [])。
        每次都問 ERP（不留快取）。head=True 只查單據本身、不查關聯（先顯示主體用，關聯另外查）。"""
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
            if head: return me, []
            cols = {
                'PARTY': [('物料請購', 'D.PORLSV'), ('採購', 'D.PRPOVD'), ('物料採購', 'D.POPOVD'), ('採購變更', 'L.POPOVD'), ('收驗', 'H.PRVEND'),
                          ('請款', f"H.APOBNO={v} OR H.APPOVD"), ('付款', 'H.APOBCD'), ('資產取得', 'D.FASUPL'), ('資產卡', 'D.FASUPL')],
                'ITEM':  [('請購', 'D.PRITMN'), ('物料請購', 'D.PORLIT'), ('採購', 'D.PRITMN'), ('物料採購', 'D.POITEM'), ('採購變更', 'L.POITEM'),
                          ('收驗', 'D.PRITMN'), ('庫存異動', 'D.IMTHPD')],
                'WH':    [('物料請購', 'D.PORLWH'), ('物料採購', 'D.POPOWH'), ('收驗', 'D.PRWHSC'), ('庫存異動', 'D.IMTHWH')],
                'EMP':   [('請購', 'D.PRPRUR'), ('物料請購', 'D.PORHRQ'), ('採購', f"H.PRCRUR={v} OR H.PRBUYR={v} OR D.UTLUSR"),
                          ('物料採購', f"D.POBUYR={v} OR H.POCRUR={v} OR D.UTLUSR"), ('收驗', 'H.PRRIUR'), ('請款', 'H.APPMRU'),
                          ('付款', 'H.UTLUSR'), ('資產卡', 'D.FAKEPR')],
                'DEPT':  [('請購', 'D.PRRHDP'), ('物料請購', 'H.PORDPT'), ('採購', 'D.PRRQDP'), ('物料採購', 'D.POPDPT'),
                          ('請款', 'H.APMDPT'), ('付款', 'H.APDEPT'), ('庫存異動', 'D.IMTHDM'), ('資產卡', 'D.FAMGDE')],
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
                   '收驗': ('D.PRCPCD', 'D.PRITNO', 'D.PRITSQ'), '請款': ('H.APCPCD', 'H.APPMNO', None), '付款': ('H.APCPCD', 'H.APPYNO', None),
                   '資產取得': ('D.FACPCD', 'D.FAGTNO', None), '資產卡': ('D.FACPCD', 'D.FAASNO', None)}[t]
            c = [f"{cno[0]}={lit(cp)}", f"{cno[1]}={lit(no)}"] + ([f"{cno[2]}={num(sq)}"] if cno[2] else [])
            recs = self.fetch(t, c, 1)
        if not recs: return None, []
        if head: return recs[0], []
        me = recs[0]; seen.add(me['id']); r = me['raw']; cp = r.get('CP', ''); no = r['NO']; sq = r['SQ']; L = lit(cp)
        jobs = []
        def po_job(arrow, rel, po, posq):
            if not po: return
            if po.startswith('GP'):
                jobs.append((arrow, rel, '採購', [f"D.PRCPCD={L}", f"D.PRPONO={lit(po)}", f"D.PRPOSQ={num(posq or 0)}"], 5))
            else:
                jobs.append((arrow, rel, '物料採購', [f"D.POCPCD={L}", f"D.POPONO={lit(po)}", f"D.POPSEQ={num(posq or 0)}"], 5))
        def src_jobs(rpnos):   # 請款單們的來源單據（請款明細 APPADP）→ 找收驗 GI／採購入庫的 jobs；回傳 (jobs, gi, 預付沖銷 rp, 是否完全無來源)
            src = self.q(f"SELECT DISTINCT APTSNC,APPLCD,APTSXC,APTSNO,APTSNL FROM PRDDTA.APPADP WHERE APCPCD={L} AND {inlist('APPMNO', rpnos)} AND APTSNO<>'' FETCH FIRST 300 ROWS ONLY", 0)
            gi = [s for s in src if s['APTSNO'].startswith('GI')]
            rp = [s for s in src if s['APTSNO'].startswith('RP')]
            im = [s for s in src if s['APTSXC'] and s not in gi and s not in rp]
            sj = []
            if gi:
                sj.append(('←', '來源收驗', '收驗', [f"D.PRCPCD={L}", '(' + ' OR '.join(f"(D.PRITNO={lit(s['APTSNO'])} AND D.PRITSQ={num(s['APTSNL'] or 0)})" for s in gi[:100]) + ')'], 100))
            if im:
                sj.append(('←', '來源採購入庫', '庫存異動', [f"D.IMCPCD={L}", '(' + ' OR '.join(
                    "(" + (f"D.IMPLCD={lit(s['APPLCD'])} AND " if s['APPLCD'] else '') +   # 帶廠別才走得到索引（8 秒 → 0.2 秒）
                    f"D.IMTHTX={lit(s['APTSXC'])} AND D.IMTHNO={lit(s['APTSNO'])} AND D.IMTHSQ={num(s['APTSNL'] or 0)})" for s in im[:100]) + ')'], 100))
            return sj, gi, rp, not src
        def asset_jobs(rpnos):   # 請款單 → 固定資產取得單 → 資產卡（2026-12-24；FAGETL02 用請款單號走索引）
            cond = [f"D.FACPCD={L}", inlist('D.FAPLNO', rpnos)]
            return [('→', '固定資產取得', '資產取得', cond, 30),
                    ('→', '資產卡', '資產卡', keys(f"SELECT DISTINCT G.FAGTNO K FROM PRDDTA.FAGETP G WHERE G.FACPCD={L} AND {inlist('G.FAPLNO', rpnos)}", 'D.FAGTNO', [f"D.FACPCD={L}"]), 100)]
        # 請款明細 APPADP 指向某來源單據（收驗 GI／庫存異動 BP、33…）→ 找出請款單
        def rp_by_source(cond):
            return keys(f"SELECT DISTINCT A.APPMNO K FROM PRDDTA.APPADP A WHERE A.APCPCD={L} AND {cond}", 'H.APPMNO', [f"H.APCPCD={L}"])

        if t == '請購':
            po_job('→', '轉採購', r['PO'], r['POSQ'])
            if (r['PO'] or '').startswith('GP'):   # 2026-12-23 請購直接看驗收（請款在第二段）
                jobs.append(('→', '已驗收', '收驗', [f"D.PRCPCD={L}", f"D.PRPONO={lit(r['PO'])}", f"D.PRPOSQ={num(r['POSQ'] or 0)}"], 50))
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
            jobs.append(('→', '採購入庫', '庫存異動', [f"D.IMTHPO={lit(no)}", f"D.IMTHPL={num(sq)}"], 50))
            jobs.append(('→', '變更歷史', '採購變更', [f"L.POCPCD={L}", f"L.POPONO={lit(no)}", f"L.POPSEQ={num(sq)}"], 20))
        elif t == '採購變更':
            jobs.append(('→', '目前的物料採購', '物料採購', [f"D.POCPCD={L}", f"D.POPONO={lit(no)}", f"D.POPSEQ={num(sq)}"], 5))
            jobs.append(('↔', '其他版本', '採購變更', [f"L.POCPCD={L}", f"L.POPONO={lit(no)}", f"L.POPSEQ={num(sq)}"], 20))
            if r['PR']:
                jobs.append(('←', '物料請購', '物料請購', [f"D.POCPCD={L}", f"D.POPRNO={lit(r['PR'])}"] + ([f"D.PORLSQ={num(r['PRSQ'])}"] if r['PRSQ'] else []), 20))
        elif t == '收驗':
            po_job('←', '採購', r['PO'], r['POSQ'])
            if (r['PO'] or '').startswith('GP'):   # 2026-12-23 往前一路到請購
                jobs.append(('←', '請購', '請購', [f"D.PRCPCD={L}", f"D.PRPONO={lit(r['PO'])}", f"D.PRPOSQ={num(r['POSQ'] or 0)}"], 20))
            jobs.append(('→', '請款', '請款', rp_by_source(f"A.APTSNO={lit(no)} AND A.APTSNL={num(sq)}"), 20))
            if r['INV']:
                jobs.append(('→', '請款(同發票)', '請款', [f"EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND C.APCFNO={lit(r['INV'])})"], 20))
        elif t == '庫存異動':
            po_job('←', '來源採購', r['PO'], r['POSQ'])
            if r['PO'] and r['TY'] in RCV_TY:   # 同採購單項次的其他入庫／退回
                jobs.append(('↔', '同採購項次的入庫／退回', '庫存異動', [f"D.IMTHPO={lit(r['PO'])}", f"D.IMTHPL={num(r['POSQ'] or 0)}"], 50))
            jobs.append(('→', '請款', '請款', rp_by_source(f"A.APTSXC={lit(r['TX'])} AND A.APTSNO={lit(no)} AND A.APTSNL={num(sq)}"), 20))
        elif t == '請款':
            # 來源單據：明細 APPADP 的 來源異動代號/單號/行項
            sj, gi, rp, nosrc = src_jobs([no]); jobs += sj
            if nosrc: me['meta']['來源單據'] = '無（請款明細沒有指向收驗或入庫，常見於費用類，不是斷線）'
            jobs += asset_jobs([no])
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
        elif t == '資產取得':
            if r['RP']: jobs.append(('←', '請款', '請款', [f"H.APCPCD={L}", f"H.APPMNO={lit(r['RP'])}"], 5))
            jobs.append(('→', '資產卡', '資產卡', [f"D.FACPCD={L}", f"D.FAGTNO={lit(no)}"], 100))
        elif t == '資產卡':
            if r['GT']: jobs.append(('←', '資產取得', '資產取得', [f"D.FACPCD={L}", f"D.FAGTNO={lit(r['GT'])}"], 5))
            if r['RP']: jobs.append(('←', '請款', '請款', [f"H.APCPCD={L}", f"H.APPMNO={lit(r['RP'])}"], 5))
        run_jobs(jobs)
        # ---- 2026-12-23 整條線 請購↔採購↔驗收↔請款：往下查請款、標明「尚未驗收／尚未請款」、請款往上查採購請購
        def none_rec(txt): return dict(id='', ntype='', dt='', code='', seq='', title=txt, meta={}, raw={})
        def ref(x): return f"{x['NO']}-{x['SQ']}"
        if t in ('請購', '採購') and ((r['PO'] or '').startswith('GP') if t == '請購' else True):
            rc = [x['raw'] for a, rel, x in rels if x['ntype'] == '收驗'][:100]
            if rc:
                cond = '(' + ' OR '.join(f"(A.APTSNO={lit(i['NO'])} AND A.APTSNL={num(i['SQ'])})" for i in rc) + ')'
                j2 = [('→', '請款', '請款', rp_by_source(cond), 20)]
                invs = sorted({i['INV'] for i in rc if i['INV']})
                if invs:
                    j2.append(('→', '請款(同發票)', '請款', [f"EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND {inlist('C.APCFNO', invs)})"], 20))
                run_jobs(j2)
            rp = [x['raw'] for a, rel, x in rels if x['ntype'] == '請款']
            st = {'驗收狀態': (f"已驗收 {len(rc)} 筆：" + '、'.join(ref(i) for i in rc[:10]) + ('…' if len(rc) > 10 else '')) if rc else '尚未驗收',
                  '請款狀態': (f"已請款 {len(rp)} 張：" + '、'.join(x['NO'] for x in rp[:10])) if rp else ('尚未請款（尚未驗收）' if not rc else '尚未請款')}
            me['meta'] = {**st, **me['meta']}
            if not rc: rels.append(('→', '驗收', none_rec('尚未驗收')))
            if not rp: rels.append(('→', '請款', none_rec('尚未請款')))
        elif t == '請購':   # 沒轉採購
            me['meta'] = {'採購狀態': '尚未轉採購', **me['meta']}
            rels.append(('→', '採購', none_rec('尚未轉採購')))
        elif t == '收驗':
            if not any(x['ntype'] == '請款' for a, rel, x in rels): rels.append(('→', '請款', none_rec('尚未請款')))
        def up_chain():   # 請款往前：採購入庫 → 物料採購 → 物料請購；收驗 → 採購 → 請購（付款、資產也共用）
            ri = sorted({(x['raw']['PO'], str(x['raw']['POSQ'] or 0)) for a, rel, x in rels if x['ntype'] == '採購入庫' and x['raw']['PO']})[:100]
            if ri:   # 採購入庫 → 物料採購 → 物料請購
                run_jobs([('←', '物料採購', '物料採購', [f"D.POCPCD={L}", '(' + ' OR '.join(f"(D.POPONO={lit(a)} AND D.POPSEQ={num(b)})" for a, b in ri) + ')'], 100)])
                prs = sorted({(x['raw']['PR'], str(x['raw']['PRSQ'] or 0)) for a, rel, x in rels if x['ntype'] == '物料採購' and x['raw']['PR']})[:100]
                if prs: run_jobs([('←', '物料請購', '物料請購', [f"D.POCPCD={L}", '(' + ' OR '.join(f"(D.POPRNO={lit(a)} AND D.PORLSQ={num(b)})" for a, b in prs) + ')'], 100)])
            rc = [x['raw'] for a, rel, x in rels if x['ntype'] == '收驗' and (x['raw']['PO'] or '').startswith('GP')]
            prs = sorted({(i['PO'], str(i['POSQ'] or 0)) for i in rc})[:100]
            if prs:
                cd = [f"D.PRCPCD={L}", '(' + ' OR '.join(f"(D.PRPONO={lit(a)} AND D.PRPOSQ={num(b)})" for a, b in prs) + ')']
                run_jobs([('←', '採購', '採購', cd, 100), ('←', '請購', '請購', cd, 100)])
        if t == '請款': up_chain()
        def rcv_state(ims, qty):   # 入庫／退回彙總（退回不算入庫）
            def sm(f): return sum(_f(i['QTY']) for i in ims if f(i['TY']))
            g = lambda x: f"{x:.6f}".rstrip('0').rstrip('.')
            a, b, ret = sm(lambda y: y == '33'), sm(lambda y: y == '31'), sm(lambda y: y == '41')
            got = max(a, b) - ret; n_in = sum(1 for i in ims if i['TY'] in ('31', '33'))
            wait = sum(1 for i in ims if i['TY'] == '21')
            txt = (f"已入庫 {n_in} 筆，淨入庫 {g(got)}" + (f"（含退回 {g(ret)}）" if ret else '') + (f" / 訂單 {g(qty)}" if qty else '')) if n_in else \
                  ('已接收待檢、尚未入庫' if wait else ('只有入庫退回、尚未入庫' if ret else '尚未入庫'))
            return txt, bool(n_in), got
        def mpo_status(pos):   # 物料請購／採購：入庫、請款狀態＋「尚未…」提示
            ims = [x['raw'] for _, _, x in rels if x['ntype'] in RCV_TYPES]
            qty = sum(_f(p.get('QTY')) for p in pos)
            txt, has_in, _ = rcv_state(ims, qty)
            rp = [x['raw'] for a, rel, x in rels if x['ntype'] == '請款']
            me['meta'] = {'入庫狀態': txt, '請款狀態': (f"已請款 {len(rp)} 張：" + '、'.join(x['NO'] for x in rp[:10])) if rp else ('尚未請款（尚未入庫）' if not has_in else '尚未請款'), **me['meta']}
            if not has_in: rels.append(('→', '採購入庫', none_rec('尚未入庫')))
            if not rp: rels.append(('→', '請款', none_rec('尚未請款')))
        if t == '物料請購':
            pos = [x['raw'] for _, _, x in rels if x['ntype'] == '物料採購']
            if not pos and not r['PO']:
                me['meta'] = {'採購狀態': '尚未轉採購', **me['meta']}; rels.append(('→', '物料採購', none_rec('尚未轉採購')))
            elif pos:
                run_jobs([('→', '採購入庫', '庫存異動', [f"D.IMCPCD={L}", '(' + ' OR '.join(f"(D.IMTHPO={lit(p['NO'])} AND D.IMTHPL={num(p['SQ'])})" for p in pos[:20]) + ')'], 50)])
        if t in ('物料採購', '物料請購'):   # 第二段：用剛查到的採購入庫／庫存異動，找請款明細指向它們的請款單
            ims = [x['raw'] for _, _, x in rels if x['ntype'] in RCV_TYPES][:100]
            if ims:
                run_jobs([('→', '請款', '請款', rp_by_source('(' + ' OR '.join(
                    f"(A.APTSXC={lit(i['TX'])} AND A.APTSNO={lit(i['NO'])} AND A.APTSNL={num(i['SQ'])})" for i in ims) + ')'), 20)])
            if t == '物料採購' or any(x['ntype'] == '物料採購' for _, _, x in rels):
                mpo_status([r] if t == '物料採購' else [x['raw'] for _, _, x in rels if x['ntype'] == '物料採購'])
        elif t == '庫存異動' and me['ntype'] == '採購入庫':   # 採購入庫往前連到物料採購／物料請購、往後看請款
            pos = [x['raw'] for _, _, x in rels if x['ntype'] == '物料採購']
            prs = sorted({(p['PR'], str(p['PRSQ'] or 0)) for p in pos if p['PR']})[:20]
            if prs:
                run_jobs([('←', '物料請購', '物料請購', [f"D.POCPCD={L}", '(' + ' OR '.join(f"(D.POPRNO={lit(a)} AND D.PORLSQ={num(b)})" for a, b in prs) + ')'], 20)])
            if not any(x['ntype'] == '請款' for _, _, x in rels): rels.append(('→', '請款', none_rec('尚未請款')))
            if r['TY'] == '41': me['meta'] = {'入庫狀態': '入庫退回（不算入庫）', **me['meta']}
        # ---- 2026-12-24 全鏈連動：付款／資產往前連到請款的來源；請購…入庫往後連到付款與固定資產
        rps = [x['raw'] for a, rel, x in rels if x['ntype'] == '請款']
        if t in ('付款', '資產取得', '資產卡') and rps:
            sj, gi_, rp_, nosrc = src_jobs([x['NO'] for x in rps[:20]])
            run_jobs(sj); up_chain()
            if nosrc: me['meta'] = {'請款來源單據': '無（請款明細沒有指向收驗或入庫，常見於費用類，不是斷線）', **me['meta']}
            if t == '付款': run_jobs(asset_jobs([x['NO'] for x in rps[:20]]))
        if rps and t not in ('請款', '付款') and (t in ('請購', '採購', '收驗', '物料請購', '物料採購', '資產取得', '資產卡') or me['ntype'] == '採購入庫'):
            nos = [x['NO'] for x in rps[:50]]
            aps = sorted({x for x in [y['APNO'] for y in rps[:50]] + nos if x})
            run_jobs([('→', '付款', '付款', keys(f"SELECT DISTINCT W.APWONO K FROM PRDDTA.APWODP W WHERE W.APCPCD={L} AND {inlist('W.APVSNO', aps)}", 'H.APPYNO', [f"H.APCPCD={L}"]), 20)]
                     + ([] if t in ('資產取得', '資產卡') else asset_jobs(nos)))
            pays = [x for a, rel, x in rels if x['ntype'] == '付款']
            me['meta'] = {**{'付款狀態': (f"已付款 {len(pays)} 張：" + '、'.join(x['code'] for x in pays[:10])) if pays else '尚未付款（請款後尚無付款紀錄）'}, **me['meta']}
            if not pays: rels.append(('→', '付款', none_rec('尚未付款')))
        # 主檔節點
        for f in ('VD', 'OB'):
            if r.get(f): add('→', '廠商/對象', [self.node('PARTY', r[f])])
        if r.get('ITM'): add('→', '品項', [self.node('ITEM', r['ITM'])])
        if r.get('WH'): add('→', '倉庫', [self.node('WH', r['WH'])])
        for f in ('UR', 'BY', 'KP', 'CR', 'LU'):
            if r.get(f) and r[f] in self.m.emp: add('→', '人員', [self.node('EMP', r[f])])
        for f in ('DP', 'RQ', 'PH'):
            if r.get(f): add('→', '部門', [self.node('DEPT', r[f])])
        return me, rels

def _f(v):
    try: return float(str(v).replace(',', '').strip() or 0)
    except ValueError: return 0.0

# ------------------------------------------------------------------ 匯出：請購→採購→進貨(收驗)→請款 一組一列（2026-12-11）
CHAIN_COLS = ['類型', '請購單號', '請購日期', '請購人', '請購部門', '品名', '規格', '請購數量', '請購大備註', '請購小備註',
              '採購單號', '採購日期', '廠商', '採購數量', '採購金額', '採購大備註', '採購小備註',
              '進貨/收驗單號', '進貨日期', '進貨數量', '入庫性質', '發票', '進貨小備註',
              '請款單號', '請款日期', '請款金額', '請款人', '請款摘要', '請款小備註',
              '付款單號', '付款日期', '本張沖銷金額', '付款單總額', '固定資產取得單', '資產編號', '符合的搜尋結果']

def _chain_rows(L, recs, pay=True):
    """把搜尋結果展開成「請購→採購→進貨/收驗→請款」流程，每組（採購明細×進貨×請款）一列。"""
    m = L.m
    gp, mpo = set(), set()            # (公司, 採購單, 序號)
    hit = {}                          # 流程鍵 → 命中的搜尋結果（類別 單號）
    hit_pay = {}                      # (公司, 請款單) → 命中的付款
    loose = []                        # 接不上採購的單據（只列自己那一段）
    rp_seed = {}                      # 請款種子 (公司, 請款單) → rec
    pay_seed = []                     # 付款種子
    asset_seed = {}                   # (公司, 請款單) → 命中的資產取得／資產卡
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
        elif t in ('收驗', '庫存異動', '採購入庫'):
            if not addpo(cp, R.get('PO'), R.get('POSQ'), r) and t == '收驗': loose.append(r)
        elif t == '請款':
            rp_seed[(cp, R['NO'])] = r
        elif t == '付款':
            pay_seed.append(r)
        elif t in ('資產取得', '資產卡') and R.get('RP'):   # 固定資產 → 請款（再往前連）
            asset_seed.setdefault((cp, R['RP']), []).append(r)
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
    for cp in {k[0] for k in asset_seed}:
        for part in chunks(sorted({k[1] for k in asset_seed if k[0] == cp})):
            for x in L.fetch('請款', [f"H.APCPCD={lit(cp)}", inlist('H.APPMNO', part)]):
                k = (cp, x['code'])
                if k not in rp_seed: rp_seed[k] = x
                for a_ in asset_seed.get(k, []): hit_pay.setdefault(k, set()).add(f"{a_['ntype']} {a_['code']}")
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
    pays = _pay_for_rps(L, [x['_rp'] for x in rows if x['_rp']]) if pay else {}   # 未結清單不需要付款欄（2026-12-24 加速）
    assets = _assets_for_rps(L, [x['_rp'] for x in rows if x['_rp']]) if pay else {}   # 請款 → 固定資產取得單／資產編號範圍
    out, seen = [], set()
    for x in rows:
        rp = x.pop('_rp')
        ps = pays.get((rp['raw'].get('CP', ''), rp['code']), []) if rp else []
        if rp and (rp['raw'].get('CP', ''), rp['code']) in hit_pay:
            x['符合的搜尋結果'] = '、'.join(sorted(set(filter(None, x['符合的搜尋結果'].split('、'))) | hit_pay[(rp['raw'].get('CP', ''), rp['code'])]))
        for p_ in ps or [None]:
            y = dict(x)
            if rp and (rp['raw'].get('CP', ''), rp['code']) in assets:
                y['固定資產取得單'], y['資產編號'] = assets[(rp['raw'].get('CP', ''), rp['code'])]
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

def _assets_for_rps(L, rps):
    """{(公司, 請款單): (取得單號、…, 資產編號範圍、…)}（沒有固定資產的請款不在結果裡）"""
    res, by = {}, {}
    for r in rps: by.setdefault(r['raw'].get('CP', ''), set()).add(r['code'])
    for cp, nos in by.items():
        for part in chunks(sorted(nos)):
            tmp = {}
            for g in L.fetch('資產取得', [f"D.FACPCD={lit(cp)}", inlist('D.FAPLNO', part)], rmk=False):
                a = tmp.setdefault(g['raw']['RP'], ([], []))
                a[0].append(g['code']); a[1].append(f"{g['raw']['A1']}～{g['raw']['A2']}" if g['raw']['A1'] != g['raw']['A2'] else g['raw']['A1'])
            for rp_, (gs, rg) in tmp.items(): res[(cp, rp_)] = ('、'.join(gs), '、'.join(rg))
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
        '請購大備註': one(reqs, lambda x: x['meta'].get('大備註', '')),
        '請購小備註': one(reqs, lambda x: x['meta'].get('小備註', '')),
        '採購單號': po_no, '採購日期': po['dt'] if po else '', '廠商': g(po, '廠商'),
        '採購數量': g(po, '採購數量') or g(po, '訂單數量'), '採購金額': g(po, '金額'), '採購大備註': g(po, '大備註'), '採購小備註': g(po, '小備註'),
        '進貨/收驗單號': nosq(rc) if rc else '', '進貨日期': rc['dt'] if rc else '',
        '進貨數量': (g(rc, '驗收數量') or g(rc, '數量')) if rc else '', '入庫性質': g(rc, '入庫性質') if rc else '', '發票': g(rc, '發票'),
        '進貨小備註': (g(rc, '小備註') or g(rc, '大備註') or (g(rc, '異動') if rc and rc['ntype'] in RCV_TYPES else '')) if rc else '',
        '請款單號': rp['code'] if rp else '', '請款日期': rp['dt'] if rp else '', '請款金額': g(rp, '金額'),
        '請款人': g(rp, '請款人'), '請款摘要': g(rp, '摘要'), '請款小備註': g(rp, '小備註'),
        '付款單號': '', '付款日期': '', '本張沖銷金額': '', '付款單總額': '', '固定資產取得單': '', '資產編號': '', '_rp': rp,
        '符合的搜尋結果': '、'.join(sorted(hits or [])),
    }

Live.chain_rows = _chain_rows

# ------------------------------------------------------------------ 2026-12-24 新功能（手機版 erp.js 同步）
def pending_lists(L, recs):
    """未結清單：把搜尋結果展開成流程後，找出卡在哪一關的列（依搜尋結果推算，非 ERP 結案狀態）。"""
    out = {'未採購': [], '未驗收': [], '未請款': []}
    rows = L.chain_rows(recs, pay=False)   # 分類只看請購／採購／進貨／請款單號，不需要付款
    got = {r['採購單號'] for r in rows if r['進貨/收驗單號'] and r.get('入庫性質') in ('', '入庫')}   # 已有真正入庫／驗收的採購項次
    for r in rows:
        noin = not r['進貨/收驗單號'] or (r.get('入庫性質') in ('退回', '接收待檢') and r['採購單號'] not in got)   # 退回、只接收未入庫都不算入庫
        if r['請購單號'] and not r['採購單號']: out['未採購'].append(r)
        elif r['採購單號'] and noin: out['未驗收'].append(r)
        elif r['進貨/收驗單號'] and not r['請款單號'] and not noin: out['未請款'].append(r)
    return out

def price_history(L, item, limit=60):
    """某料號歷次採購（事務＋物料）：日期、廠商、數量、金額、推算單價（金額÷數量，可能含稅，僅供參考）。"""
    out = []
    for t, col in (('採購', 'D.PRITMN'), ('物料採購', 'D.POITEM')):
        for x in L.fetch(t, [f"{col}={lit(item)}"], limit, rmk=False):
            raw = x['raw']; q, a = _f(raw.get('QTY')), _f(raw.get('AMT'))
            out.append({'dt': x['dt'] or '', 'ntype': t, 'code': x['code'], 'seq': str(x['seq']), 'vendor': x['meta'].get('廠商', ''),
                        'qty': q, 'amt': a, 'unit': math.floor(a / q * 100 + 0.5) / 100 if q else 0,   # 與手機版 Math.round 同樣四捨五入（Python round 是銀行家進位，差 0.01）
                         'rcv': _f(raw.get('INQ') if t == '物料採購' else raw.get('RCV')), 'id': x['id']})
    out.sort(key=lambda r: r['dt'], reverse=True)
    return out[:limit]

def dup_invoices(L, d1='', d2='', limit=60):
    """同一張發票號碼出現在兩張以上有效請款單（分批請款可能正常，僅提示人工確認）。回傳 [{inv, n, rps:[請款記錄], same}]。
    先找出「同發票＋同金額」的組（same，最可疑）排最前面，再依張數，才截 limit 組（v1.12；v1.11 先截再排，會把 same 擠掉）。"""
    cond = ''.join([f" AND H.APPMRD>={int(d1)}" if d1 else '', f" AND H.APPMRD<={int(d2)}" if d2 else ''])
    base = ("FROM PRDDTA.APPACP C JOIN PRDDTA.APPAHP H ON H.APCPCD=C.APCPCD AND H.APPMNO=C.APPMNO "
            "WHERE " + NOTVOID.format(a='H', c='APVVCD') + " AND C.APCFNO<>''" + cond)
    rows = L.q("SELECT C.APCPCD CP,C.APCFNO INV,COUNT(DISTINCT C.APPMNO) N " + base +
               " GROUP BY C.APCPCD,C.APCFNO HAVING COUNT(DISTINCT C.APPMNO)>1")   # 不加 ORDER BY：DB2 會估算逾時（SQL0666）
    same, seen = set(), {}   # 同發票＋同金額：只查候選發票的明細（不用 GROUP BY 多一個鍵，全表會讓 DB2 逾時 SQL0666），在程式裡比
    invs = sorted({r['INV'] for r in rows})
    for i in range(0, len(invs), 200):
        part = ','.join(lit(x) for x in invs[i:i + 200])
        for r in L.q("SELECT C.APCPCD CP,C.APCFNO INV,C.APPMNO NO,H.APMTSO AMT " + base + f" AND C.APCFNO IN ({part})"):
            k = (r['CP'], r['INV'], str(r['AMT']).strip()); seen.setdefault(k, set()).add(r['NO'])
            if len(seen[k]) > 1: same.add((r['CP'], r['INV']))
    rows = sorted(rows, key=lambda r: ((r['CP'], r['INV']) not in same, -int(r['N']), r['INV']))[:int(limit)]
    def one(r):
        recs = L.fetch('請款', [f"H.APCPCD={lit(r['CP'])}", f"EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND C.APCFNO={lit(r['INV'])})"], 20, rmk=False)
        return {'inv': r['INV'], 'n': int(r['N']), 'rps': recs, 'same': (r['CP'], r['INV']) in same}
    return sorted(L.ex.map(one, rows), key=lambda g: (not g['same'], -g['n'], g['inv']))

Live.pending_lists = pending_lists
Live.price_history = price_history
Live.dup_invoices = dup_invoices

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
    widths = {'品名': 28, '規格': 22, '廠商': 22, '請購大備註': 30, '請購小備註': 30, '採購大備註': 30, '採購小備註': 30, '進貨小備註': 30, '請款摘要': 30, '請款小備註': 30, '符合的搜尋結果': 30}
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
    L = Live(workers=4, on_status=lambda s: print(s, file=sys.stderr), cache=False)   # 命令列只查一次，不載入背景快取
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
        if L.last_errors: print('  ※ 這些類別查詢失敗已略過：' + '；'.join(f"{k}: {v}" for k, v in L.last_errors.items()))
        for r in rows:
            print(f"  [{r['ntype']}] {r['dt'] or '':<10} {r['title']}")
            print(f"        id={r['id']}")
    finally:
        L.close()

if __name__ == '__main__':
    main(sys.argv[1:])
