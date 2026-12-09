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
const inlist = (col, codes, cap = 1000) => { codes = codes.slice(0, cap); return codes.length ? `${col} IN (${codes.map(lit).join(',')})` : ''; };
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
    sel: 'D.PRCPCD CP,D.PRPONO NO,D.PRPOSQ SQ,D.PRPODT DT,D.PRPRNO PR,D.PRPRSQ PRSQ,D.PRITMN ITM,D.PRITMD DSC,D.PRITMS SPC,D.PRPOVD VD,D.PRPOPU QTY,D.PRPOUM UM,D.PRPDSO AMT,D.PRPDIU RCV,D.PRPLST ST,D.PRRQDP RQ,H.PRPHDP PH',
    frm: 'PRDDTA.PRPODP D LEFT JOIN PRDDTA.PRPOHP H ON H.PRCPCD=D.PRCPCD AND H.PRPONO=D.PRPONO WHERE ' + notvoid('D', 'PRVVCD'),
    like: ['D.PRPONO', 'D.PRITMD', 'D.PRITMN', 'D.PRITMS', 'D.PRPRNO'],
    codes: [['party', 'D.PRPOVD'], ['dept', 'D.PRRQDP'], ['dept', 'H.PRPHDP'], ['item', 'D.PRITMN']] },
 '物料採購': { key: 'MPO', dt: 'D.POPODT',
    sel: 'D.POCPCD CP,D.POPONO NO,D.POPSEQ SQ,D.POPODT DT,D.POITEM ITM,D.POITNM DSC,D.POISPC SPC,D.POPOVD VD,D.POPOWH WH,D.POPDPT DP,D.POBUYR BY,D.POPOOQ QTY,D.POPOUM UM,D.PORHAM AMT,D.PODSTQ INQ,D.PORLNO PR,D.PORLSQ PRSQ,D.POPLST ST',
    frm: 'PRDDTA.POPOLP D WHERE ' + notvoid('D', 'POVVCD'),
    like: ['D.POPONO', 'D.POITNM', 'D.POITEM', 'D.POISPC', 'D.PORLNO'],
    codes: [['party', 'D.POPOVD'], ['emp', 'D.POBUYR'], ['dept', 'D.POPDPT'], ['item', 'D.POITEM'], ['wh', 'D.POPOWH']] },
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
    sel: "H.APCPCD CP,H.APPYNO NO,'' SQ,H.APPYDT DT,H.APOBCD OB,H.APCRCD CUR,H.APPTAM AMT,H.APPYTY TY,H.APDEPT DP,H.APVONO VO",
    frm: 'PRDDTA.APPYMP H WHERE 1=1',
    like: [], pref: ['H.APPYNO', 'H.APVONO'],
    exists: [['H.APPYNO', 'SELECT DISTINCT P.APPYNO K FROM PRDDTA.APPYDP P WHERE P.APNTNO LIKE {v}']],
    codes: [['party', 'H.APOBCD'], ['dept', 'H.APDEPT']] },
 '庫存異動': { key: 'IM', dt: 'D.IMTHDT',
    sel: 'D.IMCPCD CP,D.IMPLCD PL,D.IMTHNO NO,D.IMTHSQ SQ,D.IMTHDT DT,D.IMTHTX TX,D.IMTHTY TY,D.IMTHPD ITM,D.IMTHWH WH,D.IMTHDM DP,D.IMTHPO PO,D.IMTHPL POSQ,D.IMTSNO SNO,D.IMTHDN DN,D.IMTHUQ QTY',
    frm: 'PRDDTA.IMITHP D WHERE 1=1',
    like: [], pref: ['D.IMTHNO', 'D.IMTHPO', 'D.IMTHPD'],
    codes: [['item', 'D.IMTHPD'], ['dept', 'D.IMTHDM'], ['wh', 'D.IMTHWH'], ['mv', 'D.IMTHTX']] },
};
const DOC_TYPES = ['請購', '物料請購', '採購', '物料採購', '採購變更', '收驗', '庫存異動', '請款', '付款'];   // 依流程排序
const T = {}; for (const k of DOC_TYPES) T[k] = T0[k];
const ALL_TYPES = DOC_TYPES.concat(['廠商', '品項', '倉庫', '人員', '部門']);
const KEY2T = {}; for (const k of DOC_TYPES) KEY2T[T[k].key] = k;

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
        const ks = (await this.q(sub.replace('{v}', pre + ESC) + ' FETCH FIRST 1000 ROWS ONLY')).map(r => r.K);
        const c = inlist(col, ks); if (c) parts.push(c);
      }
    } else {
      const lk = like(w);
      for (const c of d.like || []) parts.push(`${c} LIKE ${lk}${ESC}`);
    }
    for (const [kind, col] of d.codes || []) {
      if (kind === 'item' && isCode(w) && col.startsWith('D.IMTHPD')) continue;   // 已用前綴
      const c = inlist(col, this.m.codes[kind](w)); if (c) parts.push(c);
    }
    return parts.length ? '(' + parts.join(' OR ') + ')' : '(1=0)';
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

  async fetch(t, conds, limit = 0, order = null) {
    const d = T[t];
    let sql = `SELECT ${d.sel} FROM ${d.frm}` + conds.map(c => ' AND ' + c).join('');
    sql += ` ORDER BY ${order || d.dt + ' DESC'}`;
    if (limit) sql += ` FETCH FIRST ${parseInt(limit, 10)} ROWS ONLY`;
    return (await this.q(sql)).map(r => this.rec(t, r));
  }

  // ---------------- 搜尋：回傳 {rows, more}；limit=0 不限
  async search(text, ntype = '全部', excl = '', d1 = '', d2 = '', limit = 300) {
    const words = text.split(/\s+/).filter(Boolean), ex = excl.split(/\s+/).filter(Boolean);
    const types = ntype === '全部' ? ALL_TYPES : [ntype];
    const lim = limit ? limit + 1 : 0;
    const one = async t => {
      if (T[t]) {
        if (!words.length && !(d1 || d2)) return [];
        const c = await this.where(t, words, ex, d1, d2);
        return c === null ? [] : this.fetch(t, c, lim);
      }
      return this.masterSearch(t, words, ex);
    };
    const res = await Promise.all(types.map(one));
    let out = []; const more = [];
    types.forEach((t, i) => { let rows = res[i]; if (lim && rows.length > limit) { more.push(t); rows = rows.slice(0, limit); } out = out.concat(rows); });
    out.sort((a, b) => (b.dt || '').localeCompare(a.dt || ''));
    return { rows: out, more };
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
    return res.slice(0, 500);
  }

  // ---------------- 記錄 → 標題/內容
  rec(t, r) {
    const m = this.m, cp = r.CP || '', no = r.NO, sq = r.SQ;
    let nid;
    if (t === '庫存異動') nid = `IM|${cp}|${r.PL}|${r.TX}|${no}|${sq}`;
    else if (t === '採購變更') nid = `MPH|${cp}|${no}|${r.VR}|${sq}`;
    else nid = `${T[t].key}|${cp}|${no}|${sq}`;
    const dt = ymd(r.DT); let title = '', meta = {};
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
        '需求部門': rq, '需求部門代號': r.RQ, '採購部門': ph, '採購部門代號': r.PH, '公司別': cp };
    } else if (t === '物料採購') {
      const dn = m.dname(cp, r.DP);
      title = `物料採購 ${no}-${sq} ${r.DSC} / 廠商 ${m.pname(r.VD)}(${r.VD})` + (dn ? ` 部門 ${dn}` : '');
      meta = { '廠商': m.pfull(r.VD), '廠商代號': r.VD, '料號': r.ITM, '品名': r.DSC, '規格': r.SPC, '訂單數量': r.QTY + ' ' + r.UM,
        '入庫數量': r.INQ, '金額': r.AMT, '倉庫': m.whname(r.WH), '採購員': m.ename(r.BY), '採購部門': dn, '採購部門代號': r.DP,
        '請購單': withSq(r.PR, r.PRSQ), '狀態': r.ST, '公司別': cp };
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
        '部門': dn, '部門代號': r.DP, '傳票號碼': r.VO, '公司別': cp };
    } else if (t === '庫存異動') {
      const desc = m.mv.get(K(r.TX, r.TY)) || '', inm = m.iname(r.ITM), dn = m.dname(cp, r.DP);
      title = `庫存異動 ${no}-${sq} ${desc} 料號 ${r.ITM} ${inm} 倉 ${m.whname(r.WH)}` + (dn ? ` 部門 ${dn}` : '');
      meta = { '異動': desc, '料號': r.ITM, '品名': inm, '倉庫': m.whname(r.WH), '數量': r.QTY,
        '來源採購單': withSq(r.PO, r.POSQ), '交運單': r.DN, '送退貨單': r.SNO, '部門': dn, '部門代號': r.DP, '廠別': r.PL, '公司別': cp };
    }
    return { id: nid, ntype: t, dt, code: no, seq: sq, title, meta, raw: r };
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
  async detail(nid) {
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
      const cols = {
        PARTY: [['物料請購', 'D.PORLSV'], ['採購', 'D.PRPOVD'], ['物料採購', 'D.POPOVD'], ['採購變更', 'L.POPOVD'], ['收驗', 'H.PRVEND'],
                ['請款', `H.APOBNO=${v} OR H.APPOVD`], ['付款', 'H.APOBCD']],
        ITEM: [['請購', 'D.PRITMN'], ['物料請購', 'D.PORLIT'], ['採購', 'D.PRITMN'], ['物料採購', 'D.POITEM'], ['採購變更', 'L.POITEM'],
               ['收驗', 'D.PRITMN'], ['庫存異動', 'D.IMTHPD']],
        WH: [['物料請購', 'D.PORLWH'], ['物料採購', 'D.POPOWH'], ['收驗', 'D.PRWHSC'], ['庫存異動', 'D.IMTHWH']],
        EMP: [['請購', 'D.PRPRUR'], ['物料請購', 'D.PORHRQ'], ['物料採購', 'D.POBUYR'], ['收驗', 'H.PRRIUR'], ['請款', 'H.APPMRU']],
        DEPT: [['請購', 'D.PRRHDP'], ['物料請購', 'H.PORDPT'], ['採購', 'D.PRRQDP'], ['物料採購', 'D.POPDPT'],
               ['請款', 'H.APMDPT'], ['付款', 'H.APDEPT'], ['庫存異動', 'D.IMTHDM']],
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
        '收驗': ['D.PRCPCD', 'D.PRITNO', 'D.PRITSQ'], '請款': ['H.APCPCD', 'H.APPMNO', null], '付款': ['H.APCPCD', 'H.APPYNO', null] }[t];
      const c = [`${cno[0]}=${lit(cp)}`, `${cno[1]}=${lit(no)}`].concat(cno[2] ? [`${cno[2]}=${num(sq)}`] : []);
      recs = await this.fetch(t, c, 1);
    }
    if (!recs.length) return { me: null, rels: [] };
    const me = recs[0]; seen.add(me.id); const r = me.raw, cp = r.CP || '', no = r.NO, sq = r.SQ, L = lit(cp);
    const jobs = [];
    const poJob = (arrow, rel, po, posq) => {
      if (!po) return;
      if (po.startsWith('GP')) jobs.push([arrow, rel, '採購', [`D.PRCPCD=${L}`, `D.PRPONO=${lit(po)}`, `D.PRPOSQ=${num(posq || 0)}`], 5]);
      else jobs.push([arrow, rel, '物料採購', [`D.POCPCD=${L}`, `D.POPONO=${lit(po)}`, `D.POPSEQ=${num(posq || 0)}`], 5]);
    };
    // 請款明細 APPADP 指向某來源單據（收驗 GI／庫存異動 BP、33…）→ 找出請款單
    const rpBySource = cond => keys(`SELECT DISTINCT A.APPMNO K FROM PRDDTA.APPADP A WHERE A.APCPCD=${L} AND ${cond}`, 'H.APPMNO', [`H.APCPCD=${L}`]);
    const prJob = () => [`D.POCPCD=${L}`, `D.POPRNO=${lit(r.PR)}`].concat(r.PRSQ ? [`D.PORLSQ=${num(r.PRSQ)}`] : []);

    if (t === '請購') {
      poJob('→', '轉採購', r.PO, r.POSQ);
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
      jobs.push(['→', '進貨/庫存異動', '庫存異動', [`D.IMTHPO=${lit(no)}`, `D.IMTHPL=${num(sq)}`], 50]);
      jobs.push(['→', '變更歷史', '採購變更', [`L.POCPCD=${L}`, `L.POPONO=${lit(no)}`, `L.POPSEQ=${num(sq)}`], 20]);
    } else if (t === '採購變更') {
      jobs.push(['→', '目前的物料採購', '物料採購', [`D.POCPCD=${L}`, `D.POPONO=${lit(no)}`, `D.POPSEQ=${num(sq)}`], 5]);
      jobs.push(['↔', '其他版本', '採購變更', [`L.POCPCD=${L}`, `L.POPONO=${lit(no)}`, `L.POPSEQ=${num(sq)}`], 20]);
      if (r.PR) jobs.push(['←', '物料請購', '物料請購', prJob(), 20]);
    } else if (t === '收驗') {
      poJob('←', '採購', r.PO, r.POSQ);
      jobs.push(['→', '請款', '請款', rpBySource(`A.APTSNO=${lit(no)} AND A.APTSNL=${num(sq)}`), 20]);
      if (r.INV) jobs.push(['→', '請款(同發票)', '請款', [`EXISTS (SELECT 1 FROM PRDDTA.APPACP C WHERE C.APCPCD=H.APCPCD AND C.APPMNO=H.APPMNO AND C.APCFNO=${lit(r.INV)})`], 20]);
    } else if (t === '庫存異動') {
      poJob('←', '來源採購', r.PO, r.POSQ);
      jobs.push(['→', '請款', '請款', rpBySource(`A.APTSXC=${lit(r.TX)} AND A.APTSNO=${lit(no)} AND A.APTSNL=${num(sq)}`), 20]);
    } else if (t === '請款') {
      const src = await this.q(`SELECT DISTINCT APTSNC,APPLCD,APTSXC,APTSNO,APTSNL FROM PRDDTA.APPADP WHERE APCPCD=${L} AND APPMNO=${lit(no)} AND APTSNO<>'' FETCH FIRST 300 ROWS ONLY`);
      const gi = src.filter(s => s.APTSNO.startsWith('GI'));
      const rp = src.filter(s => s.APTSNO.startsWith('RP'));
      const im = src.filter(s => s.APTSXC && !gi.includes(s) && !rp.includes(s));
      if (gi.length) jobs.push(['←', '來源收驗', '收驗', [`D.PRCPCD=${L}`, '(' + gi.slice(0, 100).map(s => `(D.PRITNO=${lit(s.APTSNO)} AND D.PRITSQ=${num(s.APTSNL || 0)})`).join(' OR ') + ')'], 100]);
      if (im.length) jobs.push(['←', '來源進貨/庫存異動', '庫存異動', [`D.IMCPCD=${L}`, '(' + im.slice(0, 100).map(s =>
        '(' + (s.APPLCD ? `D.IMPLCD=${lit(s.APPLCD)} AND ` : '') +   // 帶廠別才走得到索引（8 秒 → 0.2 秒）
        `D.IMTHTX=${lit(s.APTSXC)} AND D.IMTHNO=${lit(s.APTSNO)} AND D.IMTHSQ=${num(s.APTSNL || 0)})`).join(' OR ') + ')'], 100]);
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
    }
    await runJobs(jobs);
    if (t === '物料採購') {   // 第二段：用剛查到的進貨/庫存異動，找請款明細指向它們的請款單
      const ims = rels.filter(x => x[2].ntype === '庫存異動').map(x => x[2].raw).slice(0, 100);
      if (ims.length) await runJobs([['→', '請款', '請款', rpBySource('(' + ims.map(i =>
        `(A.APTSXC=${lit(i.TX)} AND A.APTSNO=${lit(i.NO)} AND A.APTSNL=${num(i.SQ)})`).join(' OR ') + ')'), 20]]);
    }
    // 主檔節點
    for (const f of ['VD', 'OB']) if (r[f]) add('→', '廠商/對象', [this.node('PARTY', r[f])]);
    if (r.ITM) add('→', '品項', [this.node('ITEM', r.ITM)]);
    if (r.WH) add('→', '倉庫', [this.node('WH', r.WH)]);
    for (const f of ['UR', 'BY']) if (r[f] && this.m.emp.has(r[f])) add('→', '人員', [this.node('EMP', r[f])]);
    for (const f of ['DP', 'RQ', 'PH']) if (r[f]) add('→', '部門', [this.node('DEPT', r[f])]);
    return { me, rels };
  }
}

const api = { Live, ALL_TYPES, DOC_TYPES, ymd };
if (typeof module !== 'undefined' && module.exports) module.exports = api; else root.ErpLive = api;
})(typeof window !== 'undefined' ? window : globalThis);
