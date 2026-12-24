// JS 側：載入手機版 erp.js，SQL 經 sqlrelay.py 查真實 ERP；對 pyrun 輸出的同一批單號做 search / detail / chainRows。
// 用法：node jsrun.js <android/assets/erp.js> <src資料夾> <runtime資料夾> <pyrun輸出.json> <輸出.json>
const { spawn } = require('child_process'), path = require('path'), fs = require('fs'), readline = require('readline');
const [erpjs, src, runtime, pyOut, out] = process.argv.slice(2);
const E = require(path.resolve(erpjs));
const cfg = JSON.parse(fs.readFileSync(path.join(__dirname, 'queries.json'), 'utf8'));
const py = spawn('python', [path.join(__dirname, 'sqlrelay.py'), src, runtime], { stdio: ['pipe', 'pipe', 'inherit'], env: { ...process.env, PYTHONUTF8: '1' } });
const pend = new Map(); let n = 0;
readline.createInterface({ input: py.stdout }).on('line', l => { const j = JSON.parse(l), p = pend.get(j.id); pend.delete(j.id); j.err ? p.rej(new Error(j.err)) : p.res(j.rows); });
const q = (sql, mx = 0) => new Promise((res, rej) => { const id = ++n; pend.set(id, { res, rej }); py.stdin.write(JSON.stringify({ id, sql, mx }) + '\n'); });
const slim = r => ({ id: r.id, ntype: r.ntype, dt: r.dt || '', title: r.title, code: r.code, seq: r.seq, meta: r.meta });
(async () => {
  const L = await E.Live.create(q);
  const prev = JSON.parse(fs.readFileSync(pyOut, 'utf8')), res = [];
  for (const qd of cfg.queries) {
    const { rows, more } = await L.search(qd.q, qd.type || '全部', qd.ex || '', qd.d1 || '', qd.d2 || '', qd.limit ?? 300);
    const item = { query: qd, rows: rows.map(slim), more: [...more].sort(), detail: {}, chain: [] };
    const p = prev.find(x => JSON.stringify(x.query) === JSON.stringify(qd));
    for (const id of Object.keys(p ? p.detail : {})) {          // 同一批單號，輸入一致才比得出差異
      const { me, rels } = await L.detail(id);
      item.detail[id] = { me: me ? slim(me) : null, rels: rels.map(([a, rel, x]) => [a, rel, slim(x)]) };
    }
    const sub = p ? p.rows.slice(0, cfg.chain_rows_per_query).map(r => r.id) : [];
    const recs = rows.filter(r => sub.includes(r.id));
    const ch = await L.chainRows(recs);
    item.chain = ch.map(r => Object.fromEntries(E.CHAIN_COLS.map(c => [c, r[c]])));
    const sub2 = rows.slice(0, cfg.chain_rows_per_query), pl = await L.pendingLists(sub2);
    item.pending = Object.fromEntries(Object.entries(pl).map(([k, v]) => [k, v.map(r => Object.fromEntries(E.CHAIN_COLS.map(c => [c, r[c]])))]));
    const itm = (rows.find(r => r.raw.ITM) || { raw: {} }).raw.ITM || '';
    item.price = itm ? await L.priceHistory(itm, 30) : [];
    res.push(item);
  }
  const dup = await L.dupInvoices(cfg.dup.d1, cfg.dup.d2, 10);
  res.push({ query: { q: '(重複發票)', type: '請款' }, rows: [], more: [], detail: {}, chain: [], pending: {}, price: [],
    dup: dup.map(g => ({ inv: g.inv, n: g.n, same: g.same, rps: g.rps.map(slim) })) });
  fs.writeFileSync(out, JSON.stringify(res));
  console.log('js ok', res.reduce((a, i) => a + i.rows.length, 0), 'rows');
  py.stdin.end(); process.exit(0);
})().catch(e => { console.error('js FAIL', e); py.kill(); process.exit(2); });
