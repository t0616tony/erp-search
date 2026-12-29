// ERP 即時搜尋邏輯（手機版）。由 src/erp_live.py 逐行移植，兩邊要一起改。
// 只產生唯讀 SELECT；實際連線由 Android 端（MainActivity 的 Native 介面）或測試用的 Node 端提供 q(sql, max)。
(function (root) {
'use strict';
const ESC = " ESCAPE '!'";
const notvoid = (a, c) => `(${a}.${c} IS NULL OR ${a}.${c}<>'Y')`;
const lit = s => "'" + String(s).replace(/'/g, "''") + "'";
const like = s => "'%" + String(s).replace(/!/g, '!!').replace(/%/g, '!%').replace(/_/g, '!_').replace(/'/g, "''") + "%'";
const ymd = s => { s = (s || '').trim(); return /^\d{8}$/.test(s) ? s.slice(0, 4) + '/' + s.slice(4, 6) + '/' + s.slice(6, 8) : s; };
const isCode = w => /^[A-Za-z0-9\-./]+$/.test(w);
const num = s => { s = String(s).trim(); return /^\d+(\.\d+)?$/.test(s) ? s : lit(s); };
const uniqSorted = a => [...new Set(a)].sort();
const K = (...a) => a.join('\u0001');
const TRUNC = [];   // 代號超過上限被截掉時記一筆，search() 結尾提示（2026-12-24）
const inlist = (col, codes, cap = 20000, step = 1000) => {   // 超過 step 個分成多組 OR，不再截斷（2026-12-24）
  if (codes.length > cap) TRUNC.push(col); codes = codes.slice(0, cap);
  if (!codes.length) return '';
  const ps = []; for (let i = 0; i < codes.length; i += step) ps.push(`${col} IN (${codes.slice(i, i + step).map(lit).join(',')})`);
  return ps.length === 1 ? ps[0] : '(' + ps.join(' OR ') + ')';
};
const withSq = (no, sq) => no + (no ? `-${sq}` : '');

// ------------------------------------------------------------------ 主檔快取
async function loadMasters(q) {
  const m = { party: new Map(), emp: new Map(), deptCc: new Map(), deptCode: new Map(), deptLeg: new Map(), wh: new Map(), mv: new Map(), item: new Map() };
  const [party, emp, dept, wh1, wh2, mv, item] = await Promise.all([
    q('SELECT UTOBNO,UTOBCN,UTOBCA FROM PRDDTA.UTOBJP'),
    q('SELECT HREMNO,HRECNM FROM PRDDTA.HREPMP'),
    q('SELECT HRCPCD,HRDEPT,HRDPNM,HRDPAB FROM PRDDTA.HRDPTP'),
    q('SELECT PRWHSC,PRWHSD FROM PRDDTA.PRWHSP'),
    q('SELECT IMWHCD,IMWHNM FROM PRDDTA.IMWHSP'),
    q('SELECT IMTHTX,IMTHTY,IMTXDS FROM PRDDTA.IMTXCP'),
    q('SELECT IMITNO,IMICDS,IMISPC FROM PRDDTA.IMITMP'),
  ]);
  for (const r of party) m.party.set(r.UTOBNO, [r.UTOBCN, r.UTOBCA]);
  for (const r of emp) m.emp.set(r.HREMNO, r.HRECNM);
  for (const r of dept) {
    if (!r.HRDEPT) continue;
    m.deptCc.set(K(r.HRCPCD, r.HRDEPT), { cp: r.HRCPCD, k: r.HRDEPT, nm: r.HRDPNM, ab: r.HRDPAB });
    if (r.HRDPNM) {
      if (!m.deptCode.has(r.HRDEPT)) m.deptCode.set(r.HRDEPT, new Map());
      const d = m.deptCode.get(r.HRDEPT); if (!d.has(r.HRDPNM)) d.set(r.HRDPNM, r.HRDPAB);
    }
  }
  for (const sql of ["SELECT HRDEPT,HRDPNM FROM PRDDTA.HRDPTP0620 WHERE HRCPCD='SDTI'", "SELECT HRDEPT,HRDPNM FROM PRDDTA1228.HRDPTP WHERE HRCPCD='SDTI'", "SELECT HRDEPT,HRDPNM FROM SDTLIB.HRDPTP WHERE HRCPCD='SDTI'"]) {
    try { for (const r of await q(sql)) if (r.HRDEPT && r.HRDPNM && !m.deptLeg.has(r.HRDEPT)) m.deptLeg.set(r.HRDEPT, r.HRDPNM); } catch (e) { /* 舊庫不一定存在 */ }
  }
  for (const r of wh1) m.wh.set(r.PRWHSC, r.PRWHSD);
  for (const r of wh2) if (r.IMWHCD && !m.wh.get(r.IMWHCD)) m.wh.set(r.IMWHCD, r.IMWHNM);
  for (const r of mv) m.mv.set(K(r.IMTHTX, r.IMTHTY), r.IMTXDS);
  for (const r of item) m.item.set(r.IMITNO, [r.IMICDS, r.IMISPC]);

  m.pname = c => { const t = m.party.get(c); return t ? (t[1] || t[0]) : ''; };
  m.pfull = c => { const t = m.party.get(c); return t ? t[0] : ''; };
  m.ename = c => m.emp.get(c) || '';
  m.whname = c => m.wh.has(c) ? m.wh.get(c) : c;
  m.iname = c => { const t = m.item.get(c); return t ? t[0] : ''; };
  m.dname = (cp, code) => {
    if (!code) return '';
    const t = m.deptCc.get(K(cp, code)); if (t && t.nm) return t.nm;
    const d = m.deptCode.get(code); if (d) return [...d.keys()].sort().join('/');
    return m.deptLeg.has(code) ? m.deptLeg.get(code) : code;
  };
  const match = (w, pairs) => { w = w.toUpperCase(); const out = []; for (const [k, txt] of pairs) if (txt.toUpperCase().includes(w)) out.push(k); return uniqSorted(out); };
  function* map2(mp, f) { for (const [k, v] of mp) yield [k, f(k, v)]; }
  m.codes = {
    party: w => match(w, map2(m.party, (k, v) => `${k} ${v[0]} ${v[1]}`)),
    emp: w => match(w, map2(m.emp, (k, v) => `${k} ${v}`)),
    dept: w => match(w, [...m.deptCc.values()].map(d => [d.k, `${d.nm} ${d.ab}`])).concat(isCode(w) ? [w.toUpperCase()] : []),
    wh: w => match(w, map2(m.wh, (k, v) => `${k} ${v}`)),
    item: w => match(w, map2(m.item, (k, v) => `${v[0]} ${v[1]}`)),
    mv: w => { const out = []; for (const [k, v] of m.mv) if (v.includes(w)) out.push(k.split('\u0001')[0]); return uniqSorted(out); },
  };
  return m;
}

// ------------------------------------------------------------------ 各類別定義（同 erp_live.py 的 T）
const T0 = {
 '請購': { key: 'REQ', dt: 'D.PRPRDT',
    sel: 'D.PRCPCD CP,D.PRPRNO NO,D.PRPRSQ SQ,D.PRPRDT DT,D.PRPRUR UR,D.PRRHDP DP,D.PRITMN ITM,D.PRITMD DSC,D.PRITMS SPC,D.PRDRQU QTY,D.PRDIUM UM,D.PRPONO PO,D.PRPOSQ POSQ,D.PRRLST ST',
    frm: 'PRDDTA.PRPRDP D WHERE ' + notvoid('D', 'PRVVCD'),
    like: ['D.PRPRNO', 'D.PRITMD', 'D.PRITMN', 'D.PRITMS', 'D.PRPONO'],
    codes: [['emp', 'D.PRPRUR'], ['dept', 'D.PRRHDP'], ['item', 'D.PRITMN']] },
 '物料請購': { key: 'MPR', dt: 'D.PORLDT',
    sel: 'D.POCPCD CP,D.POPRNO NO,D.PORLSQ SQ,D.PORLDT DT,D.PORHRQ UR,H.PORDPT DP,D.PORLIT ITM,D.POITNM DSC,D.POISPC SPC,D.PORLQY QTY,D.PORLUM UM,' +
         'D.PORHAM AMT,D.PORLWH WH,D.PORLSV VD,D.PORLPO PO,D.PORLPL POSQ,D.PORLPQ POQ,D.PORLST ST,D.PORLDU DU,D.POBGNO BG',
    frm: 'PRDDTA.POPRLP D LEFT JOIN PRDDTA.POPRHP H ON H.POCPCD=D.POCPCD AND H.POPRNO=D.POPRNO WHERE ' + notvoid('D', 'POVVCD'),
    like: ['D.POPRNO', 'D.POITNM', 'D.PORLIT', 'D.POISPC', 'D.PORLPO'],
    codes: [['emp', 'D.PORHRQ'], ['dept', 'H.PORDPT'], ['item', 'D.PORLIT'], ['wh', 'D.PORLWH'], ['party', 'D.PORLSV']] },
 '採購': { key: 'PO', dt: 'D.PRPODT',
    sel: 'D.PRCPCD CP,D.PRPONO NO,D.PRPOSQ SQ,D.PRPODT DT,D.PRPRNO PR,D.PRPRSQ PRSQ,D.PRITMN ITM,D.PRITMD DSC,D.PRITMS SPC,D.PRPOVD VD,D.PRPOPU QTY,D.PRPOUM UM,D.PRPDSO AMT,D.PRPDIU RCV,D.PRPLST ST,D.PRRQDP RQ,H.PRPHDP PH,H.PRCRUR CR,H.PRBUYR BY,D.UTLUSR LU',
    frm: 'PRDDTA.PRPODP D LEFT JOIN PRDDTA.PRPOHP H ON H.PRCPCD=D.PRCPCD AND H.PRPONO=D.PRPONO WHERE ' + notvoid('D', 'PRVVCD'),
    like: ['D.PRPONO', 'D.PRITMD', 'D.PRITMN', 'D.PRITMS', 'D.PRPRNO'],
    codes: [['party', 'D.PRPOVD'], ['dept', 'D.PRRQDP'], ['dept', 'H.PRPHDP'], ['item', 'D.PRITMN'], ['emp', 'H.PRCRUR'], ['emp', 'H.PRBUYR'], ['emp', 'D.UTLUSR']] },
 '物料採購': { key: 'MPO', dt: 'D.POPODT',
    sel: 'D.POCPCD CP,D.POPONO NO,D.POPSEQ SQ,D.POPODT DT,D.POITEM ITM,D.POITNM DSC,D.POISPC SPC,D.POPOVD VD,D.POPOWH WH,D.POPDPT DP,D.POBUYR BY,D.POPOOQ QTY,D.POPOUM UM,D.PORHAM AMT,D.PODSTQ INQ,D.PORLNO PR,D.PORLSQ PRSQ,D.POPLST ST,H.POCRUR CR,D.UTLUSR LU',
    frm: 'PRDDTA.POPOLP D LEFT JOIN PRDDTA.POPOHP H ON H.POCPCD=D.POCPCD AND H.POPONO=D.POPONO WHERE ' + notvoid('D', 'POVVCD'),
    like: ['D.POPONO', 'D.POITNM', 'D.POITEM', 'D.POISPC', 'D.PORLNO'],
    codes: [['party', 'D.POPOVD'], ['emp', 'D.POBUYR'], ['dept', 'D.POPDPT'], ['item', 'D.POITEM'], ['wh', 'D.POPOWH'], ['emp', 'H.POCRUR'], ['emp', 'D.UTLUSR']] },
 '採購變更': { key: 'MPH', dt: 'H.POMDDT',
    sel: 'L.POCPCD CP,L.POPONO NO,L.POPSEQ SQ,L.POVERS VR,H.POMDDT DT,L.POPODT PODT,L.POMDCD MD,L.POITEM ITM,L.POITNM DSC,L.POISPC SPC,L.POPOVD VD,' +
         'L.POPOWH WH,L.POPDPT DP,L.POBUYR BY,L.POPOOQ QTY,L.POPOUM UM,L.POPOUP UP,L.PORHAM AMT,L.PORLNO PR,L.PORLSQ PRSQ,L.POPLST ST,L.POMDRS R1,H.POMDRS R2',
    frm: 'PRDDTA.POPHLP L LEFT JOIN PRDDTA.POPHHP H ON H.POCPCD=L.POCPCD AND H.POPONO=L.POPONO AND H.POVERS=L.POVERS WHERE 1=1',
    like: ['L.POPONO', 'L.POITNM', 'L.POITEM', 'L.POISPC', 'L.PORLNO', 'L.POMDRS', 'H.POMDRS'],
    codes: [['party', 'L.POPOVD'], ['emp', 'L.POBUYR'], ['dept', 'L.POPDPT'], ['item', 'L.POITEM'], ['wh', 'L.POPOWH']] },
 '收驗': { key: 'RECV', dt: 'H.PRITDT',
    sel: 'D.PRCPCD CP,D.PRITNO NO,D.PRITSQ SQ,H.PRITDT DT,H.PRRIUR UR,H.PRVEND VD,H.PRDLNO DLNO,D.PRITMN ITM,D.PRITMD DSC,D.PRRIWU QTY,D.PRWHSC WH,D.PRINVO INV,D.PRPONO PO,D.PRPOSQ POSQ,P.PRRQDP RQ',
    frm: 'PRDDTA.PRRIDP D LEFT JOIN PRDDTA.PRRIHP H ON H.PRCPCD=D.PRCPCD AND H.PRITNO=D.PRITNO ' +
         'LEFT JOIN PRDDTA.PRPODP P ON P.PRCPCD=D.PRCPCD AND P.PRPONO=D.PRPONO AND P.PRPOSQ=D.PRPOSQ WHERE ' + notvoid('D', 'PRVVCD'),
    like: ['D.PRITNO', 'D.PRITMD', 'D.PRITMN', 'D.PRPONO', 'D.PRINVO', 'H.PRDLNO'],
    codes: [['emp', 'H.PRRIUR'], ['party', 'H.PRVEND'], ['dept', 'P.PRRQDP'], ['item', 'D.PRITMN'], ['wh', 'D.PRWHSC']] },
 '請款': { key: 'RPV', dt: 'H.APPMRD',
    sel: "H.APCPCD CP,H.APPMNO NO,'' SQ,H.APPMRD DT,H.APPMST ST,H.APRQCD RQC,H.APRPTY TY,H.APOBNO OB,H.APPOVD VD,H.APPMRU UR,H.APMDPT DP," +
         'H.APTXID TAX,H.APCRCD CUR,H.APMTSO AMT,H.APRMK1 R1,H.APRMK2 R2,H.APAPNO APNO,H.APVONO VO,H.APMEPD PAYDT',
    frm: 'PRDDTA.APPAHP H WHERE ' + notvoid('H', 'APVVCD'),
    like: ['H.APPMNO', 'H.APRMK1', 'H.APRMK2'], pref: ['H.APTXID', 'H.APAPNO', 'H.APVONO'],
    exists: [['H.APPMNO', 'SELECT DISTINCT C.APPMNO K FROM PRDDTA.APPACP C WHERE C.APCFNO LIKE {v}']],
    codes: [['party', 'H.APOBNO'], ['party', 'H.APPOVD'], ['emp', 'H.APPMRU'], ['dept', 'H.APMDPT']] },
 '付款': { key: 'PAY', dt: 'H.APPYDT',
    sel: "H.APCPCD CP,H.APPYNO NO,'' SQ,H.APPYDT DT,H.APOBCD OB,H.APCRCD CUR,H.APPTAM AMT,H.APPYTY TY,H.APDEPT DP,H.APVONO VO,H.UTLUSR LU",
    frm: 'PRDDTA.APPYMP H WHERE 1=1',
    like: [], pref: ['H.APPYNO', 'H.APVONO'],
    exists: [['H.APPYNO', 'SELECT DISTINCT P.APPYNO K FROM PRDDTA.APPYDP P WHERE P.APNTNO LIKE {v}']],
    codes: [['party', 'H.APOBCD'], ['dept', 'H.APDEPT'], ['emp', 'H.UTLUSR']] },
 // 固定資產（2026-12-24，同 erp_live.py）：取得單 FAGETP → 資產卡 FAASMP；兩者都記請款單號 FAPLNO，經由請款往前連
 '資產取得': { key: 'FAG', dt: 'D.FAPUDT',
    sel: "D.FACPCD CP,D.FAGTNO NO,'' SQ,D.FAPUDT DT,D.FAASCN DSC,D.FASSPC SPC,D.FAPUQT QTY,D.FAPUCS AMT,D.FASUPL VD,D.FAIVNO INV,D.FAPLNO RP,D.FAASNF A1,D.FAASNT A2,D.FAVONO VO,D.FARMTX RMK",
    frm: 'PRDDTA.FAGETP D WHERE 1=1',
    like: ['D.FAGTNO', 'D.FAASCN', 'D.FASSPC', 'D.FAIVNO', 'D.FAPLNO', 'D.FARMTX'],
    codes: [['party', 'D.FASUPL']] },
 '資產卡': { key: 'FAC', dt: 'D.FAPUDT',
    sel: "D.FACPCD CP,D.FAASNO NO,'' SQ,D.FAPUDT DT,D.FAASCN DSC,D.FASSPC SPC,D.FAPUCS AMT,D.FASUPL VD,D.FAIVNO INV,D.FAPLNO RP,D.FAGTNO GT,D.FAMGDE DP,D.FAKEPR KP,D.FAASST ST,D.FASNNO SN,D.FASMDN MD,D.FAVONO VO,D.FARMTX RMK",
    frm: 'PRDDTA.FAASMP D WHERE 1=1',
    like: ['D.FAASNO', 'D.FAASCN', 'D.FASSPC', 'D.FASMDN', 'D.FASNNO', 'D.FAIVNO', 'D.FAPLNO', 'D.FAGTNO', 'D.FARMTX'],
    codes: [['party', 'D.FASUPL'], ['dept', 'D.FAMGDE'], ['emp', 'D.FAKEPR']] },
 '庫存異動': { key: 'IM', dt: 'D.IMTHDT',
    sel: 'D.IMCPCD CP,D.IMPLCD PL,D.IMTHNO NO,D.IMTHSQ SQ,D.IMTHDT DT,D.IMTHTX TX,D.IMTHTY TY,D.IMTHPD ITM,D.IMTHWH WH,D.IMTHDM DP,D.IMTHPO PO,D.IMTHPL POSQ,D.IMTSNO SNO,D.IMTHDN DN,D.IMTHUQ QTY',
    frm: 'PRDDTA.IMITHP D WHERE 1=1',
    like: [], pref: ['D.IMTHNO', 'D.IMTHPO', 'D.IMTHPD'],
    codes: [['item', 'D.IMTHPD'], ['dept', 'D.IMTHDM'], ['wh', 'D.IMTHWH'], ['mv', 'D.IMTHTX']] },
};
const DOC_TYPES = ['請購', '物料請購', '採購', '物料採購', '採購變更', '收驗', '庫存異動', '請款', '付款', '資產取得', '資產卡'];   // 依流程排序
const T = {}; for (const k of DOC_TYPES) T[k] = T0[k];
// 2026-12-24 採購入庫：物料採購的入庫存在 IMITHP（FB 採購入庫確認＝類型 33，退回 GA＝41；21 接收、31 檢驗入庫），用 IMTHPO/IMTHPL 對回採購單。
// 查詢仍走「庫存異動」規格，rec() 依類型與採購單把它標成 ntype『採購入庫』（單號 id 不變）。
const RCV_TY = { '21': '接收待檢', '31': '入庫', '33': '入庫', '41': '退回' };
const isRcv = nt => nt === '庫存異動' || nt === '採購入庫';
const ALL_TYPES = DOC_TYPES.filter(t => t !== '庫存異動').concat(['採購入庫', '庫存異動', '廠商', '品項', '倉庫', '人員', '部門']);
const KEY2T = {}; for (const k of DOC_TYPES) KEY2T[T[k].key] = k;

// 備註（同 erp_live.py 的 RMK）：單頭備註序號=0（整張單）、明細備註序號=行號
// [表, 公司欄, 單號欄, 序號欄, 備註欄, 備註序欄, 檔別欄, 檔別值, [單據公司欄, 單據單號欄, 單據序號欄]]
const RMK = {
 '請購':     ['PRDDTA.PRRMKP', 'PRCPCD', 'PRNONO', 'PRNOSQ', 'PRREMK', 'PRRMSQ', 'PRFLNM', ['PRD', 'PRH'], ['D.PRCPCD', 'D.PRPRNO', 'D.PRPRSQ']],
 '採購':     ['PRDDTA.PRRMKP', 'PRCPCD', 'PRNONO', 'PRNOSQ', 'PRREMK', 'PRRMSQ', 'PRFLNM', ['POD', 'POH'], ['D.PRCPCD', 'D.PRPONO', 'D.PRPOSQ']],
 '收驗':     ['PRDDTA.PRRMKP', 'PRCPCD', 'PRNONO', 'PRNOSQ', 'PRREMK', 'PRRMSQ', 'PRFLNM', ['RID'], ['D.PRCPCD', 'D.PRITNO', 'D.PRITSQ']],
 '物料請購': ['PRDDTA.PORMKP', 'POCPCD', 'PONONO', 'PONOSQ', 'POREMK', 'PORMSQ', 'POFLNM', ['PRL', 'PRH'], ['D.POCPCD', 'D.POPRNO', 'D.PORLSQ']],
 '物料採購': ['PRDDTA.PORMKP', 'POCPCD', 'PONONO', 'PONOSQ', 'POREMK', 'PORMSQ', 'POFLNM', ['POL', 'POH'], ['D.POCPCD', 'D.POPONO', 'D.POPSEQ']],
 '採購變更': ['PRDDTA.PORMKP', 'POCPCD', 'PONONO', 'PONOSQ', 'POREMK', 'PORMSQ', 'POFLNM', ['POL', 'POH'], ['L.POCPCD', 'L.POPONO', 'L.POPSEQ']],
 '請款':     ['PRDDTA.APPADP', 'APCPCD', 'APPMNO', null, 'APTPMK', 'APPMSQ', null, [], ['H.APCPCD', 'H.APPMNO', null]],
};
const rmkBase = tb => tb === 'PRDDTA.APPADP' ? "APTPMK<>'' AND (APVVCD IS NULL OR APVVCD<>'Y')" : (tb === 'PRDDTA.PRRMKP' ? "PRREMK<>''" : "POREMK<>''");
const chunks = (xs, n = 500) => { const out = []; for (let i = 0; i < xs.length; i += n) out.push(xs.slice(i, i + n)); return out; };
const sqs = v => String(v == null || v === '' ? 0 : v).trim();

class Live {
  // q(sql, max) → Promise<[{欄名: 字串值}]>；連線池與平行查詢由 q 的提供者處理
  constructor(q, masters) { this.q = (sql, mx = 0) => q(sql.split(/\s+/).join(' ').trim(), mx); this.m = masters; }
  static async create(q, say = () => {}) {
    say('載入主檔（廠商/員工/部門/倉庫/品名）…');
    return new Live(q, await loadMasters((sql, mx = 0) => q(sql, mx)));
  }

  // ---------------- 條件
  async kwCond(t, w) {
    const d = T[t], parts = [];
    if (isCode(w)) {
      const pre = "'" + w.toUpperCase().replace(/'/g, "''").replace(/!/g, '!!').replace(/%/g, '!%').replace(/_/g, '!_') + "%'";
      for (const c of (d.like || []).concat(d.pref || [])) parts.push(`${c} LIKE ${pre}${ESC}`);
      for (const [col, sub] of d.exists || []) {
        const ks = (await this.q(sub.replace('{v}', pre + ESC) + ' FETCH FIRST 20000 ROWS ONLY')).map(r => r.K);
        const c = inlist(col, ks); if (c) parts.push(c);
      }
    } else {
      const lk = like(w);
      for (const c of d.like || []) parts.push(`${c} LIKE ${lk}${ESC}`);
    }
    { const c = await this.rmkCond(t, w); if (c) parts.push(c); }
    for (const [kind, col] of d.codes || []) {
      if (kind === 'item' && isCode(w) && col.startsWith('D.IMTHPD')) continue;   // 已用前綴
      const c = inlist(col, this.m.codes[kind](w)); if (c) parts.push(c);
    }
    return parts.length ? '(' + parts.join(' OR ') + ')' : '(1=0)';
  }

  // ---------------- 備註（手機版：直接在 ERP 用 SQL 比對，同一次搜尋同表同字只查一次；結果同電腦版的記憶體比對）
  rmkTableHits(tb, w) {
    const key = tb + '\u0001' + w;
    if (!this._rmk) this._rmk = new Map();
    if (!this._rmk.has(key)) {
      const d = Object.values(RMK).find(v => v[0] === tb), [, ccp, cno, csq, crm, , cfl] = d;
      this._rmk.set(key, this.q(`SELECT DISTINCT ${cfl || "''"} FL,${ccp} CP,${cno} NO,${csq || '0'} SQ FROM ${tb} WHERE ${rmkBase(tb)} AND UPPER(${crm}) LIKE ${like(w.toUpperCase())}${ESC}`)
        .then(rows => rows.map(r => [r.FL, r.CP, r.NO, sqs(r.SQ)])));
    }
    return this._rmk.get(key);
  }
  async rmkCond(t, w) {
    if (!RMK[t]) return '';
    const d = RMK[t], fls = d[7], [ccp, cno, csq] = d[8];
    const hits = (await this.rmkTableHits(d[0], w)).filter(([fl]) => !fls.length || fls.includes(fl));
    if (!hits.length) return '';
    const docs = new Map(), lines = new Map();
    for (const [, cp, no, sq] of hits) if (!csq || sq === '0' || sq === '') docs.set(K(cp, no), [cp, no]);
    for (const [, cp, no, sq] of hits) if (csq && sq !== '0' && sq !== '' && !docs.has(K(cp, no))) lines.set(K(cp, no, sq), [cp, no, sq]);
    const bycp = new Map(), add = (cp, no) => { if (!bycp.has(cp)) bycp.set(cp, new Set()); bycp.get(cp).add(no); };
    for (const [cp, no] of docs.values()) add(cp, no);
    let ln = [...lines.values()];
    if (ln.length > 400) { for (const [cp, no] of ln) add(cp, no); ln = []; }   // 太多明細就放寬到整張單
    const parts = [];
    for (const [cp, nos] of bycp) parts.push(`(${ccp}=${lit(cp)} AND ${inlist(cno, [...nos].sort())})`);
    for (const [cp, no, sq] of ln) parts.push(`(${ccp}=${lit(cp)} AND ${cno}=${lit(no)} AND ${csq}=${num(sq)})`);
    return parts.length ? '(' + parts.join(' OR ') + ')' : '';
  }
  async attachRmk(t, recs) {
    if (!RMK[t] || !recs.length) return recs;
    const [tb, ccp, cno, csq, crm, cseq, cfl, fls0] = RMK[t], fls = fls0.length ? fls0 : [''];
    const flt = cfl ? `${cfl} IN (${fls0.map(lit).join(',')})` : '1=1';
    const by = new Map();
    for (const r of recs) { const cp = r.raw.CP || ''; if (!by.has(cp)) by.set(cp, new Set()); by.get(cp).add(r.code); }
    const idx = new Map(), jobs = [];
    for (const [cp, nos] of by) for (const part of chunks([...nos].sort()))
      jobs.push(this.q(`SELECT ${cfl || "''"} FL,${cno} NO,${csq || cseq} SQ,${crm} RM FROM ${tb} WHERE ${rmkBase(tb)} AND ${flt} AND ${ccp}=${lit(cp)} AND ${inlist(cno, part)} ORDER BY ${cno},` + (csq ? `${csq},` : '') + cseq)
        .then(rows => { for (const x of rows) { const k = K(x.FL, cp, x.NO, sqs(x.SQ)), rm = (x.RM || '').trim(); if (!rm) continue; if (!idx.has(k)) idx.set(k, []); idx.get(k).push(rm); } }));
    await Promise.all(jobs);
    // 備註分兩層（同 erp_live.py attach_rmk，2026-12-14）：大備註＝單頭（序號 0）、小備註＝這一項；
    // 請款：大備註就是摘要欄，小備註是請款明細 APTPMK，整張單列「第N項：…」（相同內容合併）。
    const uniq = xs => [...new Set(xs.filter(Boolean))], short = v => v.slice(0, 20) + (v.length > 20 ? '…' : '');
    for (const r of recs) {
      const cp = r.raw.CP || '', no = r.code, sq = String(r.seq ?? '').trim();
      let big = [], small = [];
      if (!csq) {
        const bysq = new Map();
        for (const fl of fls) for (const [k, rms] of idx) {
          const [kfl, kcp, kno, ksq] = k.split('\u0001');
          if (kfl !== fl || kcp !== cp || kno !== no) continue;
          for (const rm of rms) { if (!bysq.has(rm)) bysq.set(rm, []); bysq.get(rm).push(ksq); }
        }
        for (const [rm, ss] of bysq) small.push(`第${[...new Set(ss)].sort((a, b) => (parseInt(a, 10) || 0) - (parseInt(b, 10) || 0)).join('、')}項：${rm}`);
      } else {
        for (const fl of fls) {
          big = big.concat(idx.get(K(fl, cp, no, '0')) || []);
          if (sq !== '' && sq !== '0') small = small.concat(idx.get(K(fl, cp, no, sq)) || []);
        }
        // 整張小備註（同 erp_live.py）：同一張單每一項的小備註「第1項：…／第2項：…」，兩項以上才列
        const bysq = new Map();
        for (const fl of fls) for (const [k, rms] of idx) {
          const [kfl, kcp, kno, ksq] = k.split('\u0001');
          if (kfl !== fl || kcp !== cp || kno !== no || ksq === '' || ksq === '0') continue;
          if (!bysq.has(ksq)) bysq.set(ksq, []);
          for (const rm of rms) if (!bysq.get(ksq).includes(rm)) bysq.get(ksq).push(rm);
        }
        if (bysq.size >= 2) r.meta['整張小備註'] = [...bysq].sort((x, y) => (parseInt(x[0], 10) || 0) - (parseInt(y[0], 10) || 0))
          .map(([s, v]) => `第${s}項：${v.join('；')}`).join(' ／ ');
      }
      big = uniq(big); small = uniq(small);
      let tag = '';
      if (big.length) { const v = big.join('；'); r.meta['大備註'] = v; tag += `  〔大備註 ${short(v)}〕`; }
      if (small.length) { const v = small.join('；'); r.meta['小備註'] = v; tag += `  〔小備註 ${short(v)}〕`; }
      r.title += tag;
    }
    return recs;
  }

  async where(t, words, excl, d1, d2) {
    const d = T[t];
    const conds = await Promise.all(words.map(w => this.kwCond(t, w)));
    if (conds.includes('(1=0)')) return null;
    for (const w of excl) conds.push('NOT ' + await this.kwCond(t, w));
    if (d1) conds.push(`${d.dt}>=${parseInt(d1, 10)}`);
    if (d2) conds.push(`${d.dt}<=${parseInt(d2, 10)}`);
    return conds;
  }

  async fetch(t, conds, limit = 0, order = null, rmk = true) {
    const d = T[t];
    let sql = `SELECT ${d.sel} FROM ${d.frm}` + conds.map(c => ' AND ' + c).join('');
    sql += ` ORDER BY ${order || d.dt + ' DESC'}`;
    if (limit) sql += ` FETCH FIRST ${parseInt(limit, 10)} ROWS ONLY`;
    const recs = (await this.q(sql)).map(r => this.rec(t, r));
    return rmk ? this.attachRmk(t, recs) : recs;
  }

  // 有排除字：不讓 ERP 算 NOT（加了 NOT，請購／收驗會從幾秒變成逾時）。ERP 只查「不排除」的條件，
  // 用原本就取回的欄位在手機上過濾（邏輯同 kwCond 的比對）；每類筆數上限在過濾後才算，不夠就加大抓取筆數，超過 2 萬才退回 NOT 查詢。
  async excMatcher(t, w, cols, a2e) {
    const d = T[t], code = isCode(w), W = w.toUpperCase();
    const likeC = d.like || [], prefC = code ? (d.pref || []) : [];
    const sets = [];
    for (const [kind, col] of d.codes || []) {
      if (kind === 'item' && code && col.startsWith('D.IMTHPD')) continue;
      const st = new Set(this.m.codes[kind](w)); if (st.size) sets.push([col, st]);
    }
    const docs = new Set(), lines = new Set();
    if (RMK[t]) {
      const dd = RMK[t], fls = dd[7], csq = dd[8][2];
      for (const [fl, cp, no, sq] of await this.rmkTableHits(dd[0], w)) {
        if (fls.length && !fls.includes(fl)) continue;
        if (!csq || sq === '0' || sq === '') docs.add(K(cp, no)); else lines.add(K(cp, no, sq));
      }
    }
    return x => {
      const g = c => x.raw[a2e[c]] ?? '';
      if (code) { for (const c of likeC.concat(prefC)) if (g(c).startsWith(W)) return true; }
      else for (const c of likeC) if (g(c).includes(w)) return true;
      for (const [c, st] of sets) if (st.has(g(c))) return true;
      const cp = x.raw.CP || '', no = x.code, sq = String(x.seq).trim();
      return docs.has(K(cp, no)) || lines.has(K(cp, no, sq));
    };
  }
  async fetchExcl(t, words, ex, d1, d2, lim) {
    const d = T[t], base = await this.where(t, words, [], d1, d2);
    if (base === null) return [];
    const cols = [...new Set([...(d.like || []), ...(d.pref || []), ...(d.codes || []).map(c => c[1])])];
    const a2e = {}; for (const p of d.sel.split(',')) { const q = p.trim(), i = q.lastIndexOf(' '); a2e[q.slice(0, i)] = q.slice(i + 1); }
    const fallback = async () => { const c = await this.where(t, words, ex, d1, d2); return c === null ? [] : this.fetch(t, c, lim); };
    if (!cols.every(c => a2e[c] !== undefined)) return fallback();
    const ms = []; for (const w of ex) ms.push(await this.excMatcher(t, w, cols, a2e));
    let k = lim ? Math.max(lim * 3, 600) : 0, recs0, keep;
    for (;;) {
      recs0 = await this.fetch(t, base, k, null, false);
      keep = recs0.filter(x => !ms.some(f => f(x)));
      if (!lim || keep.length >= lim || recs0.length < k) break;
      if (k >= 20000) return fallback();
      k = Math.min(k * 4, 20000);
    }
    return this.attachRmk(t, lim ? keep.slice(0, lim) : keep);
  }

  // ---------------- 搜尋：回傳 {rows, more}；limit=0 不限
  // onPart(類別, 該類截到上限後的 rows, 是否超過上限, 是否失敗)：每一類查完就呼叫，畫面先顯示；最後回傳值與不傳 onPart 時相同。
  async search(text, ntype = '全部', excl = '', d1 = '', d2 = '', limit = 300, onPart = null) {
    const words = text.split(/\s+/).filter(Boolean), ex = excl.split(/\s+/).filter(Boolean);
    const types = ntype === '全部' ? ALL_TYPES.filter(x => x !== '採購入庫') : [ntype === '採購入庫' ? '庫存異動' : ntype];
    this._rmk = new Map();
    const lim = limit ? limit + 1 : 0;
    const errors = [];
    const one = async t => {
      try {
        if (T[t]) {
          if (!words.length && !(d1 || d2)) return [];
          if (ex.length && !T[t].exists) return await this.fetchExcl(t, words, ex, d1, d2, lim);
          let c = await this.where(t, words, ex, d1, d2);
          if (c !== null && isRcv(ntype) && t === '庫存異動') {   // 採購入庫／庫存異動兩個選項共用同一張表，在 SQL 就分開（不然先截筆數會漏）
            const isrcv = "D.IMTHPO<>'' AND D.IMTHTY IN ('21','31','33','41')";
            c = c.concat([ntype === '採購入庫' ? isrcv : `NOT (${isrcv})`]);
          }
          return c === null ? [] : await this.fetch(t, c, lim);
        }
        return this.masterSearch(t, words, ex);
      } catch (e) { errors.push(t); return []; }   // 某一類查失敗不影響其他類，但要讓使用者知道這類沒查完
    };
    const FAST = ['付款', '請購', '採購', '物料請購', '物料採購', '採購變更', '庫存異動', '收驗', '請款'];   // 平常較快的類別先送出去查
    const rankOf = t => { const i = FAST.indexOf(t); return i >= 0 ? i : (T[t] ? 3 : -2); };
    const resMap = new Map();
    await Promise.all(types.slice().sort((a, b) => rankOf(a) - rankOf(b)).map(async t => {
      const rows = await one(t); resMap.set(t, rows);
      if (onPart) {
        const over = !!(lim && rows.length > limit); let part = over ? rows.slice(0, limit) : rows;
        if (isRcv(ntype)) part = part.filter(r => r.ntype === ntype);
        try { onPart(ntype === '採購入庫' && t === '庫存異動' ? '採購入庫' : t, part, over, errors.includes(t)); } catch (e) {}
      }
    }));
    const res = types.map(t => resMap.get(t));
    let out = []; const more = [];
    types.forEach((t, i) => { let rows = res[i]; if (lim && rows.length > limit) { more.push(t); rows = rows.slice(0, limit); } out = out.concat(rows); });
    if (ntype === '採購入庫' || ntype === '庫存異動') {   // 兩個選項共用同一個查詢，依標示分開
      out = out.filter(r => r.ntype === ntype);
      if (ntype === '採購入庫') for (let i = 0; i < more.length; i++) if (more[i] === '庫存異動') more[i] = '採購入庫';
    }
    out.sort((a, b) => (b.dt || '').localeCompare(a.dt || ''));
    const notice = TRUNC.length ? '關鍵字比對到的代號超過 2 萬個，結果可能不完整，請加更精確的字' : ''; TRUNC.length = 0;
    if (ntype === '採購入庫') for (let i = 0; i < errors.length; i++) if (errors[i] === '庫存異動') errors[i] = '採購入庫';
    return { rows: out, more, notice, errors };
  }

  masterSearch(t, words, ex) {
    if (!words.length) return [];
    const W = words.map(w => w.toUpperCase()), X = ex.map(w => w.toUpperCase());
    const ok = txt => { txt = txt.toUpperCase(); return W.every(w => txt.includes(w)) && !X.some(w => txt.includes(w)); };
    const m = this.m, res = [];
    if (t === '廠商') { for (const [k, [cn, ca]] of m.party) if (ok(`${k} ${cn} ${ca}`)) res.push(this.node('PARTY', k)); }
    else if (t === '品項') { for (const [k, [nm, sp]] of m.item) if (ok(`${k} ${nm} ${sp}`)) res.push(this.node('ITEM', k)); }
    else if (t === '倉庫') { for (const [k, nm] of m.wh) if (ok(`${k} ${nm}`)) res.push(this.node('WH', k)); }
    else if (t === '人員') { for (const [k, nm] of m.emp) if (ok(`${k} ${nm}`)) res.push(this.node('EMP', k)); }
    else if (t === '部門') {
      const seen = new Set();
      for (const d of m.deptCc.values()) if (!seen.has(d.k) && ok(`${d.k} ${d.nm} ${d.ab}`)) { seen.add(d.k); res.push(this.node('DEPT', d.k)); }
    }
    return res.slice(0, 5000);
  }

  // ---------------- 記錄 → 標題/內容
  rec(t, r) {
    const m = this.m, cp = r.CP || '', no = r.NO, sq = r.SQ;
    let nid;
    if (t === '庫存異動') nid = `IM|${cp}|${r.PL}|${r.TX}|${no}|${sq}`;
    else if (t === '採購變更') nid = `MPH|${cp}|${no}|${r.VR}|${sq}`;
    else nid = `${T[t].key}|${cp}|${no}|${sq}`;
    const dt = ymd(r.DT); let title = '', meta = {}, nt = t;
    if (t === '請購') {
      const dn = m.dname(cp, r.DP);
      title = `請購 ${no}-${sq} ${r.DSC} / 請購人 ${m.ename(r.UR)}(${r.UR})` + (dn ? ` 部門 ${dn}` : '');
      meta = { '請購人': m.ename(r.UR), '請購人代號': r.UR, '部門': dn, '部門代號': r.DP, '料號': r.ITM, '品名': r.DSC, '規格': r.SPC,
        '數量': r.QTY + ' ' + r.UM, '採購單': withSq(r.PO, r.POSQ), '狀態': r.ST, '公司別': cp };
    } else if (t === '物料請購') {
      const dn = m.dname(cp, r.DP);
      title = `物料請購 ${no}-${sq} ${r.DSC} / 請購人 ${m.ename(r.UR)}(${r.UR})` + (dn ? ` 部門 ${dn}` : '');
      meta = { '請購人': m.ename(r.UR), '請購人代號': r.UR, '部門': dn, '部門代號': r.DP, '料號': r.ITM, '品名': r.DSC, '規格': r.SPC,
        '數量': r.QTY + ' ' + r.UM, '金額': r.AMT, '倉庫': m.whname(r.WH), '建議廠商': m.pfull(r.VD), '建議廠商代號': r.VD,
        '需求日期': ymd(r.DU), '採購單': withSq(r.PO, r.POSQ), '已轉訂單數': r.POQ, '狀態': r.ST, '預算編號': r.BG, '公司別': cp };
    } else if (t === '採購') {
      const rq = m.dname(cp, r.RQ), ph = m.dname(cp, r.PH);
      title = `採購 ${no}-${sq} ${r.DSC} / 廠商 ${m.pname(r.VD)}(${r.VD})` + (rq ? ` 需求部門 ${rq}` : '');
      meta = { '廠商': m.pfull(r.VD), '廠商代號': r.VD, '料號': r.ITM, '品名': r.DSC, '規格': r.SPC, '採購數量': r.QTY + ' ' + r.UM,
        '已驗收': r.RCV, '金額': r.AMT, '狀態': r.ST, '請購單': withSq(r.PR, r.PRSQ),
        '需求部門': rq, '需求部門代號': r.RQ, '採購部門': ph, '採購部門代號': r.PH,
        '建立人': m.ename(r.CR) || r.CR, '建立人代號': r.CR, '採購人員': m.ename(r.BY) || r.BY, '採購人員代號': r.BY,
        '最後修改者': m.ename(r.LU) || r.LU, '最後修改者代號': r.LU, '公司別': cp };
    } else if (t === '物料採購') {
      const dn = m.dname(cp, r.DP);
      title = `物料採購 ${no}-${sq} ${r.DSC} / 廠商 ${m.pname(r.VD)}(${r.VD})` + (dn ? ` 部門 ${dn}` : '');
      meta = { '廠商': m.pfull(r.VD), '廠商代號': r.VD, '料號': r.ITM, '品名': r.DSC, '規格': r.SPC, '訂單數量': r.QTY + ' ' + r.UM,
        '入庫數量': r.INQ, '金額': r.AMT, '倉庫': m.whname(r.WH), '採購員': m.ename(r.BY), '採購部門': dn, '採購部門代號': r.DP,
        '請購單': withSq(r.PR, r.PRSQ), '狀態': r.ST,
        '建立人': m.ename(r.CR) || r.CR, '建立人代號': r.CR, '最後修改者': m.ename(r.LU) || r.LU, '最後修改者代號': r.LU, '公司別': cp };
    } else if (t === '採購變更') {
      const dn = m.dname(cp, r.DP), why = r.R1 || r.R2, ver = r.VR;
      const tag = (ver === '0' || ver === '') ? '原始' : `第${ver}次變更`;
      title = `採購變更 ${no}-${sq} [${tag}] ${r.DSC} 單價 ${r.UP} 金額 ${r.AMT} / 廠商 ${m.pname(r.VD)}` + (why ? ` 原因 ${why.slice(0, 30)}` : '');
      meta = { '版本': `${ver}（${tag}）`, '變更狀態': r.MD, '變更原因': why, '廠商': m.pfull(r.VD), '廠商代號': r.VD, '料號': r.ITM,
        '品名': r.DSC, '規格': r.SPC, '訂單數量': r.QTY + ' ' + r.UM, '單價': r.UP, '金額': r.AMT,
        '採購日期': ymd(r.PODT), '變更日期': ymd(r.DT), '倉庫': m.whname(r.WH), '採購員': m.ename(r.BY),
        '採購部門': dn, '請購單': withSq(r.PR, r.PRSQ), '狀態': r.ST, '公司別': cp };
    } else if (t === '收驗') {
      const dn = m.dname(cp, r.RQ);
      title = `收驗 ${no}-${sq} ${r.DSC} / 收驗人 ${m.ename(r.UR)}(${r.UR}) 廠商 ${m.pname(r.VD)}`;
      meta = { '收驗人': m.ename(r.UR), '收驗人代號': r.UR, '廠商': m.pfull(r.VD), '廠商代號': r.VD, '料號': r.ITM, '品名': r.DSC,
        '驗收數量': r.QTY, '倉庫': m.whname(r.WH), '發票': r.INV, '採購單': withSq(r.PO, r.POSQ),
        '廠商交貨單': r.DLNO, '需求部門(取自採購)': dn, '需求部門代號': r.RQ, '公司別': cp };
    } else if (t === '請款') {
      const ob = r.OB || r.VD, dn = m.dname(cp, r.DP), rmk = [r.R1, r.R2].filter(Boolean).join(' ');
      title = `請款 ${no} ${m.pname(ob)}(${ob}) 金額 ${r.AMT} ${r.CUR} / 請款人 ${m.ename(r.UR)}` + (rmk ? ` ${rmk.slice(0, 30)}` : '');
      meta = { '付款對象': m.pfull(r.OB), '付款對象代號': r.OB, '採購廠商': m.pfull(r.VD), '採購廠商代號': r.VD,
        '請款人': m.ename(r.UR), '請款人代號': r.UR, '部門': dn, '部門代號': r.DP, '金額': `${r.AMT} ${r.CUR}`,
        '摘要': rmk, '統編': r.TAX, '請款性質': r.RQC, '請款類別': r.TY, '狀態': r.ST, '應付帳款單號': r.APNO,
        '傳票號碼': r.VO, '預計付款日': ymd(r.PAYDT), '公司別': cp };
    } else if (t === '付款') {
      const dn = m.dname(cp, r.DP);
      title = `付款 ${no} ${m.pname(r.OB)}(${r.OB}) 金額 ${r.AMT} ${r.CUR}`;
      meta = { '付款對象': m.pfull(r.OB), '付款對象代號': r.OB, '金額': `${r.AMT} ${r.CUR}`, '付款類別': r.TY,
        '部門': dn, '部門代號': r.DP, '傳票號碼': r.VO,
        '最後修改者': m.ename(r.LU) || r.LU, '最後修改者代號': r.LU, '公司別': cp };
    } else if (t === '庫存異動') {
      const desc = m.mv.get(K(r.TX, r.TY)) || '', inm = m.iname(r.ITM), dn = m.dname(cp, r.DP);
      const kind = (r.PO && RCV_TY[r.TY]) ? RCV_TY[r.TY] : null, po = withSq(r.PO, r.POSQ);
      if (kind) { nt = '採購入庫'; title = `${kind === '退回' ? '入庫退回' : '採購入庫'} ${no}-${sq} ${desc} 採購單 ${po} 料號 ${r.ITM} ${inm} 數量 ${r.QTY} 倉 ${m.whname(r.WH)}`; }
      else title = `庫存異動 ${no}-${sq} ${desc} 料號 ${r.ITM} ${inm} 倉 ${m.whname(r.WH)}` + (dn ? ` 部門 ${dn}` : '');
      meta = { ...(kind ? { '入庫性質': kind } : {}), '異動': desc, '料號': r.ITM, '品名': inm, '倉庫': m.whname(r.WH), '數量': r.QTY,
        '來源採購單': po, '交運單': r.DN, '送退貨單': r.SNO, '部門': dn, '部門代號': r.DP, '廠別': r.PL, '公司別': cp };
    } else if (t === '資產取得') {
      title = `資產取得 ${no} ${r.DSC} 金額 ${r.AMT} 數量 ${r.QTY} / 供應商 ${m.pname(r.VD)}(${r.VD}) 請款 ${r.RP}`;
      meta = { '資產名稱': r.DSC, '規格': r.SPC, '取得數量': r.QTY, '取得原價': r.AMT, '供應商': m.pfull(r.VD), '供應商代號': r.VD,
        '發票': r.INV, '請款單': r.RP, '資產編號範圍': r.A1 ? `${r.A1}～${r.A2}` : '', '傳票號碼': r.VO, '備註': r.RMK, '公司別': cp };
    } else if (t === '資產卡') {
      const dn = m.dname(cp, r.DP);
      title = `資產卡 ${no} ${r.DSC} 取得 ${r.GT} 原價 ${r.AMT} / 保管人 ${m.ename(r.KP) || r.KP}` + (dn ? ` 部門 ${dn}` : '');
      meta = { '資產名稱': r.DSC, '規格': r.SPC, '型號': r.MD, '製造序號': r.SN, '取得原價': r.AMT, '供應商': m.pfull(r.VD), '供應商代號': r.VD,
        '發票': r.INV, '請款單': r.RP, '取得單': r.GT, '管理部門': dn, '管理部門代號': r.DP, '保管人': m.ename(r.KP) || r.KP,
        '資產狀態': r.ST, '傳票號碼': r.VO, '備註': r.RMK, '公司別': cp };
    }
    return { id: nid, ntype: nt, dt, code: no, seq: sq, title, meta, raw: r };
  }

  node(kind, code) {
    const m = this.m;
    if (kind === 'PARTY') {
      const [cn, ca] = m.party.get(code) || ['', ''];
      return { id: `PARTY|${code}`, ntype: '廠商', dt: '', code, seq: '', title: `廠商 ${ca || cn}(${code})`, meta: { '全名': cn, '簡稱': ca }, raw: {} };
    }
    if (kind === 'ITEM') {
      const [nm, sp] = m.item.get(code) || ['', ''];
      return { id: `ITEM|${code}`, ntype: '品項', dt: '', code, seq: '', title: `品項 ${code} ${nm} ${sp}`.trim(), meta: { '品名': nm, '規格': sp }, raw: {} };
    }
    if (kind === 'WH') return { id: `WH|${code}`, ntype: '倉庫', dt: '', code, seq: '', title: `倉庫 ${code} ${m.wh.get(code) || ''}`, meta: { '名稱': m.wh.get(code) || '' }, raw: {} };
    if (kind === 'EMP') { const nm = m.ename(code); return { id: `EMP|${code}`, ntype: '人員', dt: '', code, seq: '', title: `人員 ${nm}(${code})`, meta: { '姓名': nm, '代號': code }, raw: {} }; }
    if (kind === 'DEPT') {
      const nm = m.dname('', code);
      return { id: `DEPT|${code}`, ntype: '部門', dt: '', code, seq: '', title: nm !== code ? `部門 ${nm}(${code})` : `部門 ${code}`, meta: { '名稱': nm, '代號': code }, raw: {} };
    }
  }

  // ---------------- 單據內容＋關聯：回傳 {me, rels:[[箭頭, 關係, record]]}；查無 me=null
  // head=true：只查單據本身、不查關聯（先顯示主體用）。每次都問 ERP，不留快取。
  async detail(nid, head = false) {
    const p = nid.split('|'), kind = p[0], rels = [], seen = new Set();
    const add = (arrow, rel, recs) => { for (const x of recs) if (x && !seen.has(x.id)) { seen.add(x.id); rels.push([arrow, rel, x]); } };
    const runJobs = async jobs => {   // jobs: [箭頭, 關係, 類別, 條件 list 或 回傳 list/null 的 async 函式, 上限]，平行查
      const res = await Promise.all(jobs.map(async j => {
        const c = typeof j[3] === 'function' ? await j[3]() : j[3];
        return c === null ? [] : this.fetch(j[2], c, j[4]);
      }));
      jobs.forEach((j, i) => add(j[0], j[1], res[i]));
    };
    const keys = (sql, col, extra = []) => async () => {   // 先查出單號清單 → 回傳條件（查無回傳 null）
      const ks = uniqSorted((await this.q(sql + ' FETCH FIRST 500 ROWS ONLY')).map(r => r.K).filter(Boolean));
      return ks.length ? extra.concat([inlist(col, ks)]) : null;
    };

    // ---- 主檔節點：列出相關單據（各類最新 30 筆）
    if (['PARTY', 'ITEM', 'WH', 'EMP', 'DEPT'].includes(kind)) {
      const code = p[1], me = this.node(kind, code); seen.add(me.id); const v = lit(code);
      if (head) return { me, rels: [] };
      const cols = {
        PARTY: [['物料請購', 'D.PORLSV'], ['採購', 'D.PRPOVD'], ['物料採購', 'D.POPOVD'], ['採購變更', 'L.POPOVD'], ['收驗', 'H.PRVEND'],
                ['請款', `H.APOBNO=${v} OR H.APPOVD`], ['付款', 'H.APOBCD'], ['資產取得', 'D.FASUPL'], ['資產卡', 'D.FASUPL']],
        ITEM: [['請購', 'D.PRITMN'], ['物料請購', 'D.PORLIT'], ['採購', 'D.PRITMN'], ['物料採購', 'D.POITEM'], ['採購變更', 'L.POITEM'],
               ['收驗', 'D.PRITMN'], ['庫存異動', 'D.IMTHPD']],
        WH: [['物料請購', 'D.PORLWH'], ['物料採購', 'D.POPOWH'], ['收驗', 'D.PRWHSC'], ['庫存異動', 'D.IMTHWH']],
        EMP: [['請購', 'D.PRPRUR'], ['物料請購', 'D.PORHRQ'],
               ['採購', `H.PRCRUR=${v} OR H.PRBUYR=${v} OR D.UTLUSR`], ['物料採購', `D.POBUYR=${v} OR H.POCRUR=${v} OR D.UTLUSR`],
               ['收驗', 'H.PRRIUR'], ['請款', 'H.APPMRU'], ['付款', 'H.UTLUSR'], ['資產卡', 'D.FAKEPR']],
        DEPT: [['請購', 'D.PRRHDP'], ['物料請購', 'H.PORDPT'], ['採購', 'D.PRRQDP'], ['物料採購', 'D.POPDPT'],
               ['請款', 'H.APMDPT'], ['付款', 'H.APDEPT'], ['庫存異動', 'D.IMTHDM'], ['資產卡', 'D.FAMGDE']],
      }[kind];
      await runJobs(cols.map(([t, c]) => ['←', `${t}(最新30)`, t, [`(${c}=${v})`], 30]));
      return { me, rels };
    }

    // ---- 單據節點
    let t, recs;
    if (kind === 'IM') {
      const [cp, pl, tx, no, sq] = p.slice(1, 6); t = '庫存異動';
      recs = await this.fetch(t, [`D.IMCPCD=${lit(cp)}`, `D.IMPLCD=${lit(pl)}`, `D.IMTHTX=${lit(tx)}`, `D.IMTHNO=${lit(no)}`, `D.IMTHSQ=${num(sq)}`], 1);
    } else if (kind === 'MPH') {
      const [cp, no, vr, sq] = p.slice(1, 5); t = '採購變更';
      recs = await this.fetch(t, [`L.POCPCD=${lit(cp)}`, `L.POPONO=${lit(no)}`, `L.POVERS=${num(vr)}`, `L.POPSEQ=${num(sq)}`], 1);
    } else {
      t = KEY2T[kind];
      if (!t) return { me: null, rels: [] };
      const [cp, no, sq] = p.slice(1, 4).concat(['', '', '']).slice(0, 3);
      const cno = { '請購': ['D.PRCPCD', 'D.PRPRNO', 'D.PRPRSQ'], '物料請購': ['D.POCPCD', 'D.POPRNO', 'D.PORLSQ'],
        '採購': ['D.PRCPCD', 'D.PRPONO', 'D.PRPOSQ'], '物料採購': ['D.POCPCD', 'D.POPONO', 'D.POPSEQ'],
        '收驗': ['D.PRCPCD', 'D.PRITNO', 'D.PRITSQ'], '請款': ['H.APCPCD', 'H.APPMNO', null], '付款': ['H.APCPCD', 'H.APPYNO', null],
        '資產取得': ['D.FACPCD', 'D.FAGTNO', null], '資產卡': ['D.FACPCD', 'D.FAASNO', null] }[t];
      const c = [`${cno[0]}=${lit(cp)}`, `${cno[1]}=${lit(no)}`].concat(cno[2] ? [`${cno[2]}=${num(sq)}`] : []);
      recs = await this.fetch(t, c, 1);
    }
    if (!recs.length) return { me: null, rels: [] };
    if (head) return { me: recs[0], rels: [] };
    const me = recs[0]; seen.add(me.id); const r = me.raw, cp = r.CP || '', no = r.NO, sq = r.SQ, L = lit(cp);
    const jobs = [];
    const poJob = (arrow, rel, po, posq) => {
      if (!po) return;
      if (po.startsWith('GP')) jobs.push([arrow, rel, '採購', [`D.PRCPCD=${L}`, `D.PRPONO=${lit(po)}`, `D.PRPOSQ=${num(posq || 0)}`], 5]);
      else jobs.push([arrow, rel, '物料採購', [`D.POCPCD=${L}`, `D.POPONO=${lit(po)}`, `D.POPSEQ=${num(posq || 0)}`], 5]);
    };
    const srcJobs = async rpnos => {   // 請款單們的來源單據（請款明細 APPADP）→ 找收驗 GI／採購入庫的 jobs；回傳 [jobs, gi, 預付沖銷 rp, 是否完全無來源]
      const src = await this.q(`SELECT DISTINCT APTSNC,APPLCD,APTSXC,APTSNO,APTSNL FROM PRDDTA.APPADP WHERE APCPCD=${L} AND ${inlist('APPMNO', rpnos)} AND APTSNO<>'' FETCH FIRST 300 ROWS ONLY`);
      const gi = src.filter(s => s.APTSNO.startsWith('GI'));
      const rp = src.filter(s => s.APTSNO.startsWith('RP'));
      const im = src.filter(s => s.APTSXC && !gi.includes(s) && !rp.includes(s));
      const sj = [];
      if (gi.length) sj.push(['←', '來源收驗', '收驗', [`D.PRCPCD=${L}`, '(' + gi.slice(0, 100).map(s => `(D.PRITNO=${lit(s.APTSNO)} AND D.PRITSQ=${num(s.APTSNL || 0)})`).join(' OR ') + ')'], 100]);
      if (im.length) sj.push(['←', '來源採購入庫', '庫存異動', [`D.IMCPCD=${L}`, '(' + im.slice(0, 100).map(s =>
        '(' + (s.APPLCD ? `D.IMPLCD=${lit(s.APPLCD)} AND ` : '') +   // 帶廠別才走得到索引（8 秒 → 0.2 秒）
        `D.IMTHTX=${lit(s.APTSXC)} AND D.IMTHNO=${lit(s.APTSNO)} AND D.IMTHSQ=${num(s.APTSNL || 0)})`).join(' OR ') + ')'], 100]);
      return [sj, gi, rp, !src.length];
    };
    const assetJobs = rpnos => [   // 請款單 → 固定資產取得單 → 資產卡（FAGETL02 用請款單號走索引）
      ['→', '固定資產取得', '資產取得', [`D.FACPCD=${L}`, inlist('D.FAPLNO', rpnos)], 30],
      ['→', '資產卡', '資產卡', keys(`SELECT DISTINCT G.FAGTNO K FROM PRDDTA.FAGETP G WHERE G.FACPCD=${L} AND ${inlist('G.FAPLNO', rpnos)}`, 'D.FAGTNO', [`D.FACPCD=${L}`]), 100]];
    const NOSRC = '無（請款明細沒有指向收驗或入庫，常見於費用類，不是斷線）';
    // 請款明細 APPADP 指向某來源單據（收驗 GI／庫存異動 BP、33…）→ 找出請款單
    const rpBySource = cond => keys(`SELECT DISTINCT A.APPMNO K FROM PRDDTA.APPADP A WHERE A.APCPCD=${L} AND ${cond}`, 'H.APPMNO', [`H.APCPCD=${L}`]);
    const prJob = () => [`D.POCPCD=${L}`, `D.POPRNO=${lit(r.PR)}`].concat(r.PRSQ ? [`D.PORLSQ=${num(r.PRSQ)}`] : []);

    if (t === '請購') {
      poJob('→', '轉採購', r.PO, r.POSQ);
      if ((r.PO || '').startsWith('GP')) jobs.push(['→', '已驗收', '收驗', [`D.PRCPCD=${L}`, `D.PRPONO=${lit(r.PO)}`, `D.PRPOSQ=${num(r.POSQ || 0)}`], 50]);   // 2026-12-23 請購直接看驗收
    } else if (t === '物料請購') {
      poJob('→', '轉物料採購', r.PO, r.POSQ);
      jobs.push(['→', '轉物料採購', '物料採購', [`D.POCPCD=${L}`, `D.PORLNO=${lit(no)}`, `D.PORLSQ=${num(sq)}`], 20]);
    } else if (t === '採購') {
      jobs.push(['←', '請購', '請購', [`D.PRCPCD=${L}`, `D.PRPONO=${lit(no)}`, `D.PRPOSQ=${num(sq)}`], 20]);
      jobs.push(['→', '已收驗', '收驗', [`D.PRCPCD=${L}`, `D.PRPONO=${lit(no)}`, `D.PRPOSQ=${num(sq)}`], 50]);
      jobs.push(['→', '庫存異動', '庫存異動', [`D.IMTHPO=${lit(no)}`, `D.IMTHPL=${num(sq)}`], 50]);
    } else if (t === '物料採購') {
      if (r.PR) jobs.push(['←', '物料請購', '物料請購', prJob(), 20]);
      jobs.push(['←', '物料請購', '物料請購', [`D.POCPCD=${L}`, `D.PORLPO=${lit(no)}`, `D.PORLPL=${num(sq)}`], 20]);
      jobs.push(['→', '採購入庫', '庫存異動', [`D.IMTHPO=${lit(no)}`, `D.IMTHPL=${num(sq)}`], 50]);
      jobs.push(['→', '變更歷史', '採購變更', [`L.POCPCD=${L}`, `L.POPONO=${lit(no)}`, `L.POPSEQ=${num(sq)}`], 20]);
    } else if (t === '採購變更') {
      jobs.push(['→', '目前的物料採購', '物料採購', [`D.POCPCD=${L}`, `D.POPONO=${lit(no)}`, `D.POPSEQ=${num(sq)}`], 5]);
      jobs.push(['↔', '其他版本', '採購變更', [`L.POCPCD=${L}`, `L.POPONO=${lit(no)}`, `L.POPSEQ=${num(sq)}`], 20]);
      if (r.PR) jobs.push(['←', '物料請購', '物料請購', prJob(), 20]);
    } else if (t === '收驗') {
      poJob('←', '採購', r.PO, r.POSQ);
      if ((r.PO || '').startsWith('GP')) jobs.push(['←', '請購', '請購', [`D.PRCPCD=${L}`, `D.PRPONO=${lit(r.PO)}`, `D.PRPOSQ=${num(r.POSQ || 0)}`], 20]);   // 2026-12-23
      jobs.push(['→', '請款', '請款', rpBySource(`A.APTSNO=${lit(no)} AND A.APTSNL=${num(sq)}`), 20]);
      if (r.INV) jobs.push(['→', '請款(同發票)', '請款', [`EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND C.APCFNO=${lit(r.INV)})`], 20]);
    } else if (t === '庫存異動') {
      poJob('←', '來源採購', r.PO, r.POSQ);
      if (r.PO && RCV_TY[r.TY]) jobs.push(['↔', '同採購項次的入庫／退回', '庫存異動', [`D.IMTHPO=${lit(r.PO)}`, `D.IMTHPL=${num(r.POSQ || 0)}`], 50]);
      jobs.push(['→', '請款', '請款', rpBySource(`A.APTSXC=${lit(r.TX)} AND A.APTSNO=${lit(no)} AND A.APTSNL=${num(sq)}`), 20]);
    } else if (t === '請款') {
      const [sj, gi, rp, nosrc] = await srcJobs([no]); jobs.push(...sj);
      if (nosrc) me.meta['來源單據'] = NOSRC;
      jobs.push(...assetJobs([no]));
      if (rp.length) jobs.push(['←', '沖銷的預付請款', '請款', [`H.APCPCD=${L}`, inlist('H.APPMNO', uniqSorted(rp.map(s => s.APTSNO)))], 50]);
      jobs.push(['→', '被後續請款沖銷', '請款', rpBySource(`A.APTSNO=${lit(no)}`), 50]);
      const ap = [r.APNO, no].filter(Boolean);
      jobs.push(['→', '付款', '付款', keys(`SELECT DISTINCT W.APWONO K FROM PRDDTA.APWODP W WHERE W.APCPCD=${L} AND ${inlist('W.APVSNO', ap)}`,
        'H.APPYNO', [`H.APCPCD=${L}`]), 20]);
      // 發票（憑證）
      const cf = await this.q(`SELECT APCFNO,APCFDT,APCFSO,APCFTY FROM PRDDTA.APPACP WHERE APCPCD=${L} AND APPMNO=${lit(no)} AND (APVVCD IS NULL OR APVVCD<>'Y') ORDER BY APCFSQ FETCH FIRST 100 ROWS ONLY`);
      const invs = cf.map(c => c.APCFNO).filter(Boolean);
      if (cf.length) me.meta['發票/憑證'] = cf.map(c => `${c.APCFNO || '(無號)'}(${ymd(c.APCFDT)} ${c.APCFSO})`).join('、');
      if (invs.length && !gi.length) jobs.push(['←', '收驗(同發票)', '收驗', [`D.PRCPCD=${L}`, inlist('D.PRINVO', invs)], 50]);
    } else if (t === '付款') {
      const vs = `SELECT DISTINCT W.APVSNO K FROM PRDDTA.APWODP W WHERE W.APCPCD=${L} AND W.APWONO=${lit(no)} AND W.APVSNO<>${lit(no)}`;
      jobs.push(['←', '付款的請款', '請款', keys(vs, 'H.APAPNO', [`H.APCPCD=${L}`]), 200]);
      jobs.push(['←', '付款的請款', '請款', keys(vs, 'H.APPMNO', [`H.APCPCD=${L}`]), 200]);
      const pd = await this.q(`SELECT APPYAM,APNTBK,APNTBA,APNTNO,APDUDT,APDPBK,APDPBA FROM PRDDTA.APPYDP WHERE APCPCD=${L} AND APPYNO=${lit(no)} ORDER BY APPYSQ FETCH FIRST 50 ROWS ONLY`);
      if (pd.length) me.meta['付款明細'] = pd.map(d => [d.APPYAM, d.APNTNO ? `票號 ${d.APNTNO}` : '', !['', '0'].includes(d.APDUDT) ? `到期 ${ymd(d.APDUDT)}` : '',
        (d.APDPBK || d.APDPBA) ? `轉入 ${d.APDPBK} ${d.APDPBA}`.trim() : ''].filter(Boolean).join(' ')).join('；');
    } else if (t === '資產取得') {
      if (r.RP) jobs.push(['←', '請款', '請款', [`H.APCPCD=${L}`, `H.APPMNO=${lit(r.RP)}`], 5]);
      jobs.push(['→', '資產卡', '資產卡', [`D.FACPCD=${L}`, `D.FAGTNO=${lit(no)}`], 100]);
    } else if (t === '資產卡') {
      if (r.GT) jobs.push(['←', '資產取得', '資產取得', [`D.FACPCD=${L}`, `D.FAGTNO=${lit(r.GT)}`], 5]);
      if (r.RP) jobs.push(['←', '請款', '請款', [`H.APCPCD=${L}`, `H.APPMNO=${lit(r.RP)}`], 5]);
    }
    await runJobs(jobs);
    // ---- 2026-12-23 整條線 請購↔採購↔驗收↔請款：往下查請款、標明「尚未驗收／尚未請款」、請款往上查採購請購
    const noneRec = txt => ({ id: '', ntype: '', dt: '', code: '', seq: '', title: txt, meta: {}, raw: {} });
    const refNo = x => `${x.NO}-${x.SQ}`;
    if ((t === '請購' && (r.PO || '').startsWith('GP')) || t === '採購') {
      const rc = rels.filter(x => x[2].ntype === '收驗').map(x => x[2].raw).slice(0, 100);
      if (rc.length) {
        const cond = '(' + rc.map(i => `(A.APTSNO=${lit(i.NO)} AND A.APTSNL=${num(i.SQ)})`).join(' OR ') + ')';
        const j2 = [['→', '請款', '請款', rpBySource(cond), 20]];
        const invs = [...new Set(rc.map(i => i.INV).filter(Boolean))].sort();
        if (invs.length) j2.push(['→', '請款(同發票)', '請款', [`EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND ${inlist('C.APCFNO', invs)})`], 20]);
        await runJobs(j2);
      }
      const rp = rels.filter(x => x[2].ntype === '請款').map(x => x[2].raw);
      const st = {
        '驗收狀態': rc.length ? `已驗收 ${rc.length} 筆：` + rc.slice(0, 10).map(refNo).join('、') + (rc.length > 10 ? '…' : '') : '尚未驗收',
        '請款狀態': rp.length ? `已請款 ${rp.length} 張：` + rp.slice(0, 10).map(x => x.NO).join('、') : (rc.length ? '尚未請款' : '尚未請款（尚未驗收）'),
      };
      me.meta = Object.assign({}, st, me.meta);
      if (!rc.length) rels.push(['→', '驗收', noneRec('尚未驗收')]);
      if (!rp.length) rels.push(['→', '請款', noneRec('尚未請款')]);
    } else if (t === '請購') {
      me.meta = Object.assign({ '採購狀態': '尚未轉採購' }, me.meta);
      rels.push(['→', '採購', noneRec('尚未轉採購')]);
    } else if (t === '收驗') {
      if (!rels.some(x => x[2].ntype === '請款')) rels.push(['→', '請款', noneRec('尚未請款')]);
    }
    const upChain = async () => {   // 請款往前：採購入庫 → 物料採購 → 物料請購；收驗 → 採購 → 請購（付款、資產也共用）
      const ri = [...new Set(rels.filter(x => x[2].ntype === '採購入庫' && x[2].raw.PO).map(x => `${x[2].raw.PO}\u0001${String(x[2].raw.POSQ || 0)}`))].sort().slice(0, 100).map(k => k.split('\u0001'));
      if (ri.length) {   // 採購入庫 → 物料採購 → 物料請購
        await runJobs([['←', '物料採購', '物料採購', [`D.POCPCD=${L}`, '(' + ri.map(([a, b]) => `(D.POPONO=${lit(a)} AND D.POPSEQ=${num(b)})`).join(' OR ') + ')'], 100]]);
        const prs = [...new Set(rels.filter(x => x[2].ntype === '物料採購' && x[2].raw.PR).map(x => `${x[2].raw.PR}\u0001${String(x[2].raw.PRSQ || 0)}`))].sort().slice(0, 100).map(k => k.split('\u0001'));
        if (prs.length) await runJobs([['←', '物料請購', '物料請購', [`D.POCPCD=${L}`, '(' + prs.map(([a, b]) => `(D.POPRNO=${lit(a)} AND D.PORLSQ=${num(b)})`).join(' OR ') + ')'], 100]]);
      }
      const rc = rels.filter(x => x[2].ntype === '收驗' && (x[2].raw.PO || '').startsWith('GP')).map(x => x[2].raw);
      const prs = [...new Set(rc.map(i => `${i.PO}\u0001${String(i.POSQ || 0)}`))].sort().slice(0, 100).map(k => k.split('\u0001'));
      if (prs.length) {
        const cd = [`D.PRCPCD=${L}`, '(' + prs.map(([a, b]) => `(D.PRPONO=${lit(a)} AND D.PRPOSQ=${num(b)})`).join(' OR ') + ')'];
        await runJobs([['←', '採購', '採購', cd, 100], ['←', '請購', '請購', cd, 100]]);
      }
    };
    if (t === '請款') await upChain();
    const rcvState = (ims, qty) => {   // 入庫／退回彙總（退回不算入庫）
      const sm = f => ims.filter(i => f(i.TY)).reduce((x, i) => x + fnum(i.QTY), 0);
      const a = sm(y => y === '33'), b = sm(y => y === '31'), ret = sm(y => y === '41');
      const got = Math.max(a, b) - ret, nIn = ims.filter(i => i.TY === '31' || i.TY === '33').length, wait = ims.filter(i => i.TY === '21').length;
      const g = n => String(Math.round(n * 1e6) / 1e6);
      const txt = nIn ? `已入庫 ${nIn} 筆，淨入庫 ${g(got)}` + (ret ? `（含退回 ${g(ret)}）` : '') + (qty ? ` / 訂單 ${g(qty)}` : '')
        : (wait ? '已接收待檢、尚未入庫' : (ret ? '只有入庫退回、尚未入庫' : '尚未入庫'));
      return [txt, nIn > 0, got];
    };
    const mpoStatus = pos => {   // 物料請購／採購：入庫、請款狀態＋「尚未…」提示
      const ims = rels.filter(x => isRcv(x[2].ntype)).map(x => x[2].raw);
      const qty = pos.reduce((x, p) => x + fnum(p.QTY), 0);
      const [txt, hasIn] = rcvState(ims, qty);
      const rp = rels.filter(x => x[2].ntype === '請款').map(x => x[2].raw);
      me.meta = Object.assign({ '入庫狀態': txt, '請款狀態': rp.length ? `已請款 ${rp.length} 張：` + rp.slice(0, 10).map(x => x.NO).join('、') : (hasIn ? '尚未請款' : '尚未請款（尚未入庫）') }, me.meta);
      if (!hasIn) rels.push(['→', '採購入庫', noneRec('尚未入庫')]);
      if (!rp.length) rels.push(['→', '請款', noneRec('尚未請款')]);
    };
    if (t === '物料請購') {
      const pos = rels.filter(x => x[2].ntype === '物料採購').map(x => x[2].raw);
      if (!pos.length && !r.PO) { me.meta = Object.assign({ '採購狀態': '尚未轉採購' }, me.meta); rels.push(['→', '物料採購', noneRec('尚未轉採購')]); }
      else if (pos.length) await runJobs([['→', '採購入庫', '庫存異動', [`D.IMCPCD=${L}`, '(' + pos.slice(0, 20).map(p => `(D.IMTHPO=${lit(p.NO)} AND D.IMTHPL=${num(p.SQ)})`).join(' OR ') + ')'], 50]]);
    }
    if (t === '物料採購' || t === '物料請購') {   // 第二段：用剛查到的採購入庫／庫存異動，找請款明細指向它們的請款單
      const ims = rels.filter(x => isRcv(x[2].ntype)).map(x => x[2].raw).slice(0, 100);
      if (ims.length) await runJobs([['→', '請款', '請款', rpBySource('(' + ims.map(i =>
        `(A.APTSXC=${lit(i.TX)} AND A.APTSNO=${lit(i.NO)} AND A.APTSNL=${num(i.SQ)})`).join(' OR ') + ')'), 20]]);
      const pp = t === '物料採購' ? [r] : rels.filter(x => x[2].ntype === '物料採購').map(x => x[2].raw);
      if (t === '物料採購' || pp.length) mpoStatus(pp);
    } else if (t === '庫存異動' && me.ntype === '採購入庫') {   // 採購入庫往前連到物料採購／物料請購、往後看請款
      const pos = rels.filter(x => x[2].ntype === '物料採購').map(x => x[2].raw);
      const prs = [...new Set(pos.filter(p => p.PR).map(p => `${p.PR}\u0001${String(p.PRSQ || 0)}`))].sort().slice(0, 20).map(k => k.split('\u0001'));
      if (prs.length) await runJobs([['←', '物料請購', '物料請購', [`D.POCPCD=${L}`, '(' + prs.map(([a, b]) => `(D.POPRNO=${lit(a)} AND D.PORLSQ=${num(b)})`).join(' OR ') + ')'], 20]]);
      if (!rels.some(x => x[2].ntype === '請款')) rels.push(['→', '請款', noneRec('尚未請款')]);
      if (r.TY === '41') me.meta = Object.assign({ '入庫狀態': '入庫退回（不算入庫）' }, me.meta);
    }
    // ---- 2026-12-24 全鏈連動：付款／資產往前連到請款的來源；請購…入庫往後連到付款與固定資產
    const rps = rels.filter(x => x[2].ntype === '請款').map(x => x[2].raw);
    if (['付款', '資產取得', '資產卡'].includes(t) && rps.length) {
      const [sj, , , nosrc] = await srcJobs(rps.slice(0, 20).map(x => x.NO));
      await runJobs(sj); await upChain();
      if (nosrc) me.meta = Object.assign({ '請款來源單據': NOSRC }, me.meta);
      if (t === '付款') await runJobs(assetJobs(rps.slice(0, 20).map(x => x.NO)));
    }
    if (rps.length && t !== '請款' && t !== '付款' && (['請購', '採購', '收驗', '物料請購', '物料採購', '資產取得', '資產卡'].includes(t) || me.ntype === '採購入庫')) {
      const nos = rps.slice(0, 50).map(x => x.NO);
      const aps = uniqSorted(rps.slice(0, 50).map(y => y.APNO).concat(nos).filter(Boolean));
      await runJobs([['→', '付款', '付款', keys(`SELECT DISTINCT W.APWONO K FROM PRDDTA.APWODP W WHERE W.APCPCD=${L} AND ${inlist('W.APVSNO', aps)}`, 'H.APPYNO', [`H.APCPCD=${L}`]), 20]]
        .concat(['資產取得', '資產卡'].includes(t) ? [] : assetJobs(nos)));
      const pays = rels.filter(x => x[2].ntype === '付款').map(x => x[2]);
      me.meta = Object.assign({ '付款狀態': pays.length ? `已付款 ${pays.length} 張：` + pays.slice(0, 10).map(x => x.code).join('、') : '尚未付款（請款後尚無付款紀錄）' }, me.meta);
      if (!pays.length) rels.push(['→', '付款', noneRec('尚未付款')]);
    }
    // 主檔節點
    for (const f of ['VD', 'OB']) if (r[f]) add('→', '廠商/對象', [this.node('PARTY', r[f])]);
    if (r.ITM) add('→', '品項', [this.node('ITEM', r.ITM)]);
    if (r.WH) add('→', '倉庫', [this.node('WH', r.WH)]);
    for (const f of ['UR', 'BY', 'KP', 'CR', 'LU']) if (r[f] && this.m.emp.has(r[f])) add('→', '人員', [this.node('EMP', r[f])]);
    for (const f of ['DP', 'RQ', 'PH']) if (r[f]) add('→', '部門', [this.node('DEPT', r[f])]);
    return { me, rels };
  }
}

// ------------------------------------------------------------------ 匯出：請購→採購→進貨(收驗)→請款→付款 一組一列（同 erp_live.py 的 _chain_rows）
const CHAIN_COLS = ['類型', '請購單號', '請購日期', '請購人', '請購部門', '品名', '規格', '請購數量', '請購大備註', '請購小備註',
  '採購單號', '採購日期', '廠商', '採購數量', '採購金額', '採購大備註', '採購小備註',
  '進貨/收驗單號', '進貨日期', '進貨數量', '入庫性質', '發票', '進貨小備註',
  '請款單號', '請款日期', '請款金額', '請款人', '請款摘要', '請款小備註',
  '付款單號', '付款日期', '本張沖銷金額', '付款單總額', '固定資產取得單', '資產編號', '符合的搜尋結果'];

async function chainRows(L, recs, pay = true) {
  const gp = new Map(), mpo = new Map();       // K(公司,採購單,序號) → [公司,採購單,序號]
  const hit = new Map(), hitPay = new Map(), loose = [], rpSeed = new Map(), paySeed = [], assetSeed = new Map();
  const addTo = (m, k, v) => { if (!m.has(k)) m.set(k, new Set()); m.get(k).add(v); };
  const mark = (k, r) => addTo(hit, k, `${r.ntype} ${r.code}` + (r.seq !== '' && r.seq != null ? `-${r.seq}` : ''));
  const addpo = (cp, po, sq, r) => {
    if (!po) return false;
    const t = [cp, po, sqs(sq)], k = K(...t); (po.startsWith('GP') ? gp : mpo).set(k, t); mark(k, r); return true;
  };
  for (const r of recs) {
    const R = r.raw, t = r.ntype, cp = R.CP || '';
    if (t === '請購' || t === '物料請購') { if (!addpo(cp, R.PO, R.POSQ, r)) loose.push(r); }
    else if (t === '採購' || t === '物料採購' || t === '採購變更') addpo(cp, R.NO, R.SQ, r);
    else if (t === '收驗' || t === '庫存異動' || t === '採購入庫') { if (!addpo(cp, R.PO, R.POSQ, r) && t === '收驗') loose.push(r); }
    else if (t === '請款') rpSeed.set(K(cp, R.NO), r);
    else if (t === '付款') paySeed.push(r);
    else if ((t === '資產取得' || t === '資產卡') && R.RP) { const k = K(cp, R.RP); if (!assetSeed.has(k)) assetSeed.set(k, []); assetSeed.get(k).push(r); }   // 固定資產 → 請款（再往前連）
  }
  // 付款 → APWODP → 請款
  for (const cp of [...new Set(paySeed.map(x => x.raw.CP || ''))]) {
    const ws = paySeed.filter(x => (x.raw.CP || '') === cp);
    for (const part of chunks([...new Set(ws.map(x => x.code))].sort())) {
      const vs = await L.q(`SELECT DISTINCT APWONO WP,APVSNO VS FROM PRDDTA.APWODP WHERE APCPCD=${lit(cp)} AND ${inlist('APWONO', part)} AND APVSNO<>APWONO`);
      const v2wp = new Map(); for (const v of vs) addTo(v2wp, v.VS, v.WP);
      for (const sub of chunks([...v2wp.keys()].sort())) {
        for (const x of await L.fetch('請款', [`H.APCPCD=${lit(cp)}`, `(${inlist('H.APAPNO', sub)} OR ${inlist('H.APPMNO', sub)})`])) {
          const k = K(cp, x.code);
          if (!rpSeed.has(k)) rpSeed.set(k, x);
          for (const wp of new Set([...(v2wp.get(x.raw.APNO) || []), ...(v2wp.get(x.code) || [])])) addTo(hitPay, k, `付款 ${wp}`);
        }
      }
    }
  }
  for (const cp of [...new Set([...assetSeed.keys()].map(k => k.split('\u0001')[0]))]) {
    const nos = [...new Set([...assetSeed.entries()].filter(([k]) => k.split('\u0001')[0] === cp).map(([k, v]) => v[0].raw.RP))].sort();
    for (const part of chunks(nos)) {
      for (const x of await L.fetch('請款', [`H.APCPCD=${lit(cp)}`, inlist('H.APPMNO', part)])) {
        const k = K(cp, x.code);
        if (!rpSeed.has(k)) rpSeed.set(k, x);
        for (const a of assetSeed.get(k) || []) addTo(hitPay, k, `${a.ntype} ${a.code}`);
      }
    }
  }
  // 請款 → 來源（收驗 GI／庫存異動）→ 採購
  const rpHasPo = new Set();
  for (const cp of [...new Set([...rpSeed.values()].map(r => r.raw.CP || ''))]) {
    const nos = [...rpSeed.values()].filter(r => (r.raw.CP || '') === cp).map(r => r.raw.NO);
    for (const part of chunks(nos)) {
      const src = await L.q(`SELECT DISTINCT APPMNO RP,APPLCD PL,APTSXC TX,APTSNO NO,APTSNL SQ FROM PRDDTA.APPADP WHERE APCPCD=${lit(cp)} AND ${inlist('APPMNO', part)} AND APTSNO<>''`);
      const gi = src.filter(x => x.NO.startsWith('GI')), im = src.filter(x => x.TX && !x.NO.startsWith('GI') && !x.NO.startsWith('RP'));
      for (const g of chunks([...new Set(gi.map(x => x.NO))].sort())) {
        for (const x of await L.q(`SELECT PRITNO NO,PRITSQ SQ,PRPONO PO,PRPOSQ POSQ FROM PRDDTA.PRRIDP WHERE PRCPCD=${lit(cp)} AND ${inlist('PRITNO', g)}`))
          for (const s of gi) if (s.NO === x.NO && String(s.SQ).trim() === String(x.SQ).trim() && x.PO) { addpo(cp, x.PO, x.POSQ, rpSeed.get(K(cp, s.RP))); rpHasPo.add(K(cp, s.RP)); }
      }
      for (const g of chunks(im, 100)) {
        const cond = g.map(x => '(' + (x.PL ? `IMPLCD=${lit(x.PL)} AND ` : '') + `IMTHTX=${lit(x.TX)} AND IMTHNO=${lit(x.NO)} AND IMTHSQ=${num(x.SQ || 0)})`).join(' OR ');
        for (const y of await L.q(`SELECT IMTHTX TX,IMTHNO NO,IMTHSQ SQ,IMTHPO PO,IMTHPL POSQ FROM PRDDTA.IMITHP WHERE IMCPCD=${lit(cp)} AND (${cond})`))
          for (const s of g) if (s.TX === y.TX && s.NO === y.NO && String(s.SQ).trim() === String(y.SQ).trim() && y.PO) { addpo(cp, y.PO, y.POSQ, rpSeed.get(K(cp, s.RP))); rpHasPo.add(K(cp, s.RP)); }
      }
    }
  }
  for (const [k, r] of rpSeed) if (!rpHasPo.has(k)) loose.push(r);

  const fetchBy = async (t, cpcol, nocol, keys) => {
    let out = [];
    const cps = [...new Set([...keys.values()].map(k => k[0]))].sort();
    for (const cp of cps) for (const part of chunks([...new Set([...keys.values()].filter(k => k[0] === cp).map(k => k[1]))].sort()))
      out = out.concat(await L.fetch(t, [`${cpcol}=${lit(cp)}`, inlist(nocol, part)]));
    return out;
  };
  const key3 = (cp, no, sq) => K(cp, no, sqs(sq));
  const push = (m, k, x) => { if (!m.has(k)) m.set(k, []); m.get(k).push(x); };
  const order = (keys, poMap) => [...keys.keys()].sort().sort((a, b) => (poMap.has(b) ? poMap.get(b).dt : '').localeCompare(poMap.has(a) ? poMap.get(a).dt : ''));
  const rows = [];
  // ---- 事務
  if (gp.size) {
    const [poR, reqR, rcvR] = await Promise.all([fetchBy('採購', 'D.PRCPCD', 'D.PRPONO', gp), fetchBy('請購', 'D.PRCPCD', 'D.PRPONO', gp), fetchBy('收驗', 'D.PRCPCD', 'D.PRPONO', gp)]);
    const poMap = new Map(poR.map(x => [key3(x.raw.CP, x.code, x.seq), x])), reqMap = new Map(), rcvMap = new Map();
    for (const x of reqR) push(reqMap, key3(x.raw.CP, x.raw.PO, x.raw.POSQ), x);
    for (const x of rcvR) push(rcvMap, key3(x.raw.CP, x.raw.PO, x.raw.POSQ), x);
    const rpOf = await rpForSources(L, rcvR.map(x => [x.raw.CP, '', '', x.code, x.seq, x.raw.INV || '']));
    for (const k of order(gp, poMap)) for (const rc of rcvMap.get(k) || [null]) {
      const rps = (rc ? rpOf.get(K(rc.raw.CP, rc.code, String(rc.seq).trim())) : null) || [null];
      for (const rp of rps.length ? rps : [null]) rows.push(chainRow('事務', reqMap.get(k) || [], poMap.get(k), gp.get(k), rc, rp, hit.get(k)));
    }
  }
  // ---- 物料
  if (mpo.size) {
    const [poR, reqR] = await Promise.all([fetchBy('物料採購', 'D.POCPCD', 'D.POPONO', mpo), fetchBy('物料請購', 'D.POCPCD', 'D.PORLPO', mpo)]);
    let imR = [];
    for (const part of chunks([...new Set([...mpo.values()].map(k => k[1]))].sort())) imR = imR.concat(await L.fetch('庫存異動', [inlist('D.IMTHPO', part)]));
    const poMap = new Map(poR.map(x => [key3(x.raw.CP, x.code, x.seq), x])), reqMap = new Map(), rcvMap = new Map();
    for (const x of reqR) push(reqMap, key3(x.raw.CP, x.raw.PO, x.raw.POSQ), x);
    for (const [k, x] of poMap) if (!(reqMap.get(k) || []).length && x.raw.PR) {
      const kk = mpo.get(k) || [x.raw.CP];
      reqMap.set(k, await L.fetch('物料請購', [`D.POCPCD=${lit(kk[0])}`, `D.POPRNO=${lit(x.raw.PR)}`, `D.PORLSQ=${num(x.raw.PRSQ || 0)}`], 5));
    }
    for (const x of imR) { const k = key3(x.raw.CP, x.raw.PO, x.raw.POSQ); if (mpo.has(k)) push(rcvMap, k, x); }
    const rpOf = await rpForSources(L, [...rcvMap.values()].flat().map(x => [x.raw.CP, x.raw.PL, x.raw.TX, x.code, x.seq, '']));
    for (const k of order(mpo, poMap)) for (const rc of rcvMap.get(k) || [null]) {
      const rps = (rc ? rpOf.get(K(rc.raw.CP, rc.code, String(rc.seq).trim())) : null) || [null];
      for (const rp of rps.length ? rps : [null]) rows.push(chainRow('物料', reqMap.get(k) || [], poMap.get(k), mpo.get(k), rc, rp, hit.get(k)));
    }
  }
  // ---- 接不上採購的單據
  for (const r of loose) {
    const t = r.ntype, h = new Set([`${t} ${r.code}`]);
    if (t === '請購' || t === '物料請購') rows.push(chainRow(t === '請購' ? '事務' : '物料', [r], null, null, null, null, h));
    else if (t === '收驗') rows.push(chainRow('事務', [], null, null, r, null, h));
    else rows.push(chainRow('費用(無採購)', [], null, null, null, r, h));
  }
  // ---- 請款 → 付款
  const pays = pay ? await payForRps(L, rows.map(x => x._rp).filter(Boolean)) : new Map();   // 未結清單不需要付款（2026-12-24 加速）
  const assets = pay ? await assetsForRps(L, rows.map(x => x._rp).filter(Boolean)) : new Map();   // 請款 → 固定資產取得單／資產編號範圍
  const out = [], seen = new Set();
  for (const x of rows) {
    const rp = x._rp; delete x._rp;
    const rk = rp ? K(rp.raw.CP || '', rp.code) : null, ps = rp ? (pays.get(rk) || []) : [];
    if (rp && hitPay.has(rk)) x['符合的搜尋結果'] = [...new Set([...x['符合的搜尋結果'].split('、').filter(Boolean), ...hitPay.get(rk)])].sort().join('、');
    for (const p of ps.length ? ps : [null]) {
      const y = Object.assign({}, x);
      if (rp && assets.has(rk)) { const [g, rg] = assets.get(rk); y['固定資產取得單'] = g; y['資產編號'] = rg; }
      if (p) Object.assign(y, { '付款單號': p[0].code, '付款日期': p[0].dt, '本張沖銷金額': p[1], '付款單總額': p[0].meta['金額'] || '' });
      const k = K(...['請購單號', '採購單號', '進貨/收驗單號', '請款單號', '付款單號'].map(c => y[c]));
      if (!seen.has(k)) { seen.add(k); out.push(y); }
    }
  }
  return out;
}

// 請款 → {K(公司,請款單) → [取得單號、…, 資產編號範圍、…]}（沒有固定資產的請款不在結果裡）
async function assetsForRps(L, rps) {
  const res = new Map(), by = new Map();
  for (const r of rps) { const cp = r.raw.CP || ''; if (!by.has(cp)) by.set(cp, new Set()); by.get(cp).add(r.code); }
  for (const [cp, nos] of by) for (const part of chunks([...nos].sort())) {
    const tmp = new Map();
    for (const g of await L.fetch('資產取得', [`D.FACPCD=${lit(cp)}`, inlist('D.FAPLNO', part)], 0, null, false)) {
      if (!tmp.has(g.raw.RP)) tmp.set(g.raw.RP, [[], []]);
      const a = tmp.get(g.raw.RP); a[0].push(g.code); a[1].push(g.raw.A1 !== g.raw.A2 ? `${g.raw.A1}～${g.raw.A2}` : g.raw.A1);
    }
    for (const [rp, [gs, rg]] of tmp) res.set(K(cp, rp), [gs.join('、'), rg.join('、')]);
  }
  return res;
}

// srcs: [[公司, 廠別, 異動碼, 單號, 序號, 發票]] → Map(K(公司,單號,序號) → [請款 rec…])；收驗沒有請款明細時用同發票比對
async function rpForSources(L, srcs) {
  const rpkeys = new Map(), by = new Map(), res = new Map();
  const addTo = (m, k, v) => { if (!m.has(k)) m.set(k, new Set()); m.get(k).add(v); };
  for (const [cp, pl, tx, no, sq, inv] of srcs) { if (!by.has(cp)) by.set(cp, []); by.get(cp).push([pl, tx, no, String(sq).trim(), inv]); }
  for (const [cp, lst] of by) {
    for (const part of chunks([...new Set(lst.map(x => x[2]))].sort()))
      for (const a of await L.q(`SELECT DISTINCT APPMNO RP,APTSXC TX,APTSNO NO,APTSNL SQ FROM PRDDTA.APPADP WHERE APCPCD=${lit(cp)} AND ${inlist('APTSNO', part)} AND (APVVCD IS NULL OR APVVCD<>'Y')`))
        addTo(rpkeys, K(cp, a.NO, String(a.SQ).trim()), a.RP);
    const invs = [...new Set(lst.filter(x => x[4] && !rpkeys.has(K(cp, x[2], x[3]))).map(x => x[4]))].sort();
    for (const part of chunks(invs)) {
      const invRp = new Map();
      for (const a of await L.q(`SELECT DISTINCT APPMNO RP,APCFNO INV FROM PRDDTA.APPACP WHERE APCPCD=${lit(cp)} AND ${inlist('APCFNO', part)} AND (APVVCD IS NULL OR APVVCD<>'Y')`)) addTo(invRp, a.INV, a.RP);
      for (const [, , no, sq, inv] of lst) if (invRp.has(inv) && !rpkeys.has(K(cp, no, sq))) rpkeys.set(K(cp, no, sq), invRp.get(inv));
    }
  }
  const allrp = new Map();
  const cps = [...new Set([...rpkeys.keys()].map(k => k.split('\u0001')[0]))];
  for (const cp of cps) {
    const nos = [...new Set([...rpkeys].filter(([k]) => k.split('\u0001')[0] === cp).flatMap(([, v]) => [...v]))].sort();
    for (const part of chunks(nos)) for (const x of await L.fetch('請款', [`H.APCPCD=${lit(cp)}`, inlist('H.APPMNO', part)])) allrp.set(K(cp, x.code), x);
  }
  for (const [k, v] of rpkeys) { const cp = k.split('\u0001')[0]; res.set(k, [...v].sort().filter(rp => allrp.has(K(cp, rp))).map(rp => allrp.get(K(cp, rp)))); }
  return res;
}

// Map(K(公司, 請款單) → [[付款 rec, 本張沖銷金額]…])
async function payForRps(L, rps) {
  const res = new Map(), by = new Map();
  for (const r of rps) { const cp = r.raw.CP || ''; if (!by.has(cp)) by.set(cp, new Map()); by.get(cp).set(r.code, r); }
  for (const [cp, m] of by) {
    const vs2rp = new Map();
    for (const [rpno, r] of m) for (const v of [r.raw.APNO, rpno]) if (v) { if (!vs2rp.has(v)) vs2rp.set(v, new Set()); vs2rp.get(v).add(rpno); }
    const rp2wp = new Map();
    for (const part of chunks([...vs2rp.keys()].sort()))
      for (const w of await L.q(`SELECT APVSNO VS,APWONO WP,SUM(APWOAM) AM FROM PRDDTA.APWODP WHERE APCPCD=${lit(cp)} AND ${inlist('APVSNO', part)} GROUP BY APVSNO,APWONO`)) {
        if (w.WP === w.VS) continue;
        for (const rpno of vs2rp.get(w.VS) || []) { if (!rp2wp.has(rpno)) rp2wp.set(rpno, new Map()); const d = rp2wp.get(rpno); d.set(w.WP, (d.get(w.WP) || 0) + parseFloat(w.AM || 0)); }
      }
    const wps = [...new Set([...rp2wp.values()].flatMap(d => [...d.keys()]))].sort(), pay = new Map();
    for (const part of chunks(wps)) for (const x of await L.fetch('付款', [`H.APCPCD=${lit(cp)}`, inlist('H.APPYNO', part)])) pay.set(x.code, x);
    for (const [rpno, ws] of rp2wp) res.set(K(cp, rpno), [...ws.keys()].sort().filter(w => pay.has(w)).map(w => [pay.get(w), ws.get(w).toFixed(2)]));
  }
  return res;
}

function chainRow(kind, reqs, po, pokey, rc, rp, hits) {
  const g = (x, f) => x ? (x.meta[f] || '') : '';
  const one = (xs, fn) => [...new Set(xs.map(fn).filter(Boolean))].join('、');
  const nosq = x => x ? (x.seq !== '' && x.seq != null ? `${x.code}-${x.seq}` : x.code) : '';
  const itemSrc = po || reqs[0] || rc;
  return {
    '類型': kind,
    '請購單號': one(reqs, nosq), '請購日期': one(reqs, x => x.dt), '請購人': one(reqs, x => x.meta['請購人'] || ''),
    '請購部門': one(reqs, x => x.meta['部門'] || ''),
    '品名': g(itemSrc, '品名'), '規格': g(itemSrc, '規格'), '請購數量': one(reqs, x => x.meta['數量'] || ''),
    '請購大備註': one(reqs, x => x.meta['大備註'] || ''), '請購小備註': one(reqs, x => x.meta['小備註'] || ''),
    '採購單號': po ? nosq(po) : (pokey ? `${pokey[1]}-${pokey[2]}` : ''), '採購日期': po ? po.dt : '', '廠商': g(po, '廠商'),
    '採購數量': g(po, '採購數量') || g(po, '訂單數量'), '採購金額': g(po, '金額'), '採購大備註': g(po, '大備註'), '採購小備註': g(po, '小備註'),
    '進貨/收驗單號': rc ? nosq(rc) : '', '進貨日期': rc ? rc.dt : '',
    '進貨數量': rc ? (g(rc, '驗收數量') || g(rc, '數量')) : '', '入庫性質': rc ? g(rc, '入庫性質') : '', '發票': g(rc, '發票'),
    '進貨小備註': rc ? (g(rc, '小備註') || g(rc, '大備註') || (isRcv(rc.ntype) ? g(rc, '異動') : '')) : '',
    '請款單號': rp ? rp.code : '', '請款日期': rp ? rp.dt : '', '請款金額': g(rp, '金額'),
    '請款人': g(rp, '請款人'), '請款摘要': g(rp, '摘要'), '請款小備註': g(rp, '小備註'),
    '付款單號': '', '付款日期': '', '本張沖銷金額': '', '付款單總額': '', '固定資產取得單': '', '資產編號': '', _rp: rp,
    '符合的搜尋結果': [...(hits || [])].sort().join('、'),
  };
}
Live.prototype.chainRows = function (recs) { return chainRows(this, recs); };

// ------------------------------------------------------------------ 2026-12-24 新功能（由 src/erp_live.py 移植）
async function pendingLists(L, recs) {
  const out = { '未採購': [], '未驗收': [], '未請款': [] };
  const rows = await chainRows(L, recs, false);
  const got = new Set(rows.filter(r => r['進貨/收驗單號'] && ['', '入庫'].includes(r['入庫性質'] || '')).map(r => r['採購單號']));   // 已有真正入庫／驗收的採購項次
  for (const r of rows) {
    const noin = !r['進貨/收驗單號'] || (['退回', '接收待檢'].includes(r['入庫性質']) && !got.has(r['採購單號']));   // 退回、只接收未入庫都不算入庫
    if (r['請購單號'] && !r['採購單號']) out['未採購'].push(r);
    else if (r['採購單號'] && noin) out['未驗收'].push(r);
    else if (r['進貨/收驗單號'] && !r['請款單號'] && !noin) out['未請款'].push(r);
  }
  return out;
}
const fnum = v => { const x = parseFloat(String(v ?? '').replace(/,/g, '').trim() || '0'); return isNaN(x) ? 0 : x; };
async function priceHistory(L, item, limit = 60) {
  const out = [];
  for (const [t, col] of [['採購', 'D.PRITMN'], ['物料採購', 'D.POITEM']]) {
    for (const x of await L.fetch(t, [`${col}=${lit(item)}`], limit, null, false)) {
      const q = fnum(x.raw.QTY), a = fnum(x.raw.AMT);
      out.push({ dt: x.dt || '', ntype: t, code: x.code, seq: String(x.seq), vendor: x.meta['廠商'] || '', qty: q, amt: a, unit: q ? Math.round(a / q * 100) / 100 : 0, rcv: fnum(t === '物料採購' ? x.raw.INQ : x.raw.RCV), id: x.id });
    }
  }
  out.sort((a, b) => a.dt < b.dt ? 1 : a.dt > b.dt ? -1 : 0);
  return out.slice(0, limit);
}
async function dupInvoices(L, d1 = '', d2 = '', limit = 60) {
  // 先找出「同發票＋同金額」的組（same，最可疑）排最前面，再依張數，才截 limit 組（v1.12，與 Python 版一致）
  const cond = (d1 ? ` AND H.APPMRD>=${parseInt(d1, 10)}` : '') + (d2 ? ` AND H.APPMRD<=${parseInt(d2, 10)}` : '');
  const base = 'FROM PRDDTA.APPACP C JOIN PRDDTA.APPAHP H ON H.APCPCD=C.APCPCD AND H.APPMNO=C.APPMNO WHERE ' + notvoid('H', 'APVVCD') + " AND C.APCFNO<>''" + cond;
  let rows = await L.q('SELECT C.APCPCD CP,C.APCFNO INV,COUNT(DISTINCT C.APPMNO) N ' + base + ' GROUP BY C.APCPCD,C.APCFNO HAVING COUNT(DISTINCT C.APPMNO)>1');
  const same = new Set(), seen = new Map(), invs = [...new Set(rows.map(r => r.INV))].sort();   // 同發票＋同金額：只查候選發票明細，在程式裡比（全表多一個分組鍵會讓 DB2 逾時）
  for (let i = 0; i < invs.length; i += 200) {
    const part = invs.slice(i, i + 200).map(lit).join(',');
    for (const r of await L.q('SELECT C.APCPCD CP,C.APCFNO INV,C.APPMNO NO,H.APMTSO AMT ' + base + ` AND C.APCFNO IN (${part})`)) {
      const k = r.CP + '\u0001' + r.INV + '\u0001' + String(r.AMT).trim(); if (!seen.has(k)) seen.set(k, new Set()); seen.get(k).add(r.NO);
      if (seen.get(k).size > 1) same.add(r.CP + '\u0001' + r.INV);
    }
  }
  const sm = r => same.has(r.CP + '\u0001' + r.INV);
  rows = rows.sort((a, b) => (Number(!sm(a)) - Number(!sm(b))) || (parseInt(b.N, 10) - parseInt(a.N, 10)) || (a.INV < b.INV ? -1 : a.INV > b.INV ? 1 : 0)).slice(0, limit);
  const gs = await Promise.all(rows.map(async r => {
    const recs = await L.fetch('請款', [`H.APCPCD=${lit(r.CP)}`, `EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND C.APCFNO=${lit(r.INV)})`], 20, null, false);
    return { inv: r.INV, n: parseInt(r.N, 10), rps: recs, same: sm(r) };
  }));
  return gs.sort((a, b) => (Number(!a.same) - Number(!b.same)) || (b.n - a.n) || (a.inv < b.inv ? -1 : a.inv > b.inv ? 1 : 0));
}
Live.prototype.pendingLists = function (recs) { return pendingLists(this, recs); };
Live.prototype.priceHistory = function (item, limit) { return priceHistory(this, item, limit); };
Live.prototype.dupInvoices = function (d1, d2, limit) { return dupInvoices(this, d1, d2, limit); };

const api = { Live, ALL_TYPES, DOC_TYPES, ymd, CHAIN_COLS };
if (typeof module !== 'undefined' && module.exports) module.exports = api; else root.ErpLive = api;
})(typeof window !== 'undefined' ? window : globalThis);
