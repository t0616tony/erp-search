# -*- coding: utf-8 -*-
# Python 側：用「要發版的 src」真的跑 Live，輸出 search / detail / 匯出整條線的 JSON。
# 用法：python pyrun.py <src資料夾> <runtime資料夾> <輸出.json> [--cache]
import sys, os, json
src, runtime, out = sys.argv[1:4]
sys.path.insert(0, src)
import erp_client
erp_client.RUNTIME = runtime          # src 資料夾沒有 runtime，借用 dist 裡的 JRE 與 jt400
import erp_live
cfg = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'queries.json'), encoding='utf-8'))
L = erp_live.Live(workers=2, cache='--cache' in sys.argv)
if '--cache' in sys.argv:
    import time; time.sleep(60)       # 等本機快取載完，才會走快取路徑
def slim(r): return {'id': r['id'], 'ntype': r['ntype'], 'dt': r['dt'] or '', 'title': r['title'], 'code': r['code'], 'seq': r['seq'], 'meta': r['meta']}
res = []
for qd in cfg['queries']:
    rows, more = L.search(qd['q'], qd.get('type', '全部'), qd.get('ex', ''), qd.get('d1', ''), qd.get('d2', ''), qd.get('limit', 300))
    item = {'query': qd, 'rows': [slim(r) for r in rows], 'more': sorted(more), 'detail': {}, 'chain': []}
    for r in rows[:cfg['detail_per_query']]:
        me, rels = L.detail(r['id'])
        item['detail'][r['id']] = {'me': slim(me) if me else None, 'rels': [[a, rel, slim(x)] for a, rel, x in rels]}
    ch = L.chain_rows(rows[:cfg['chain_rows_per_query']])
    item['chain'] = [{c: r[c] for c in erp_live.CHAIN_COLS} for r in ch]
    sub = rows[:cfg['chain_rows_per_query']]
    item['pending'] = {k: [{c: r[c] for c in erp_live.CHAIN_COLS} for r in v] for k, v in L.pending_lists(sub).items()}
    itm = next((r['raw'].get('ITM') for r in rows if r['raw'].get('ITM')), '')
    item['price'] = L.price_history(itm, 30) if itm else []
    res.append(item)
dup = L.dup_invoices(cfg['dup']['d1'], cfg['dup']['d2'], 10)
res.append({'query': {'q': '(重複發票)', 'type': '請款'}, 'rows': [], 'more': [], 'detail': {}, 'chain': [], 'pending': {}, 'price': [],
            'dup': [{'inv': g['inv'], 'n': g['n'], 'same': g['same'], 'rps': [slim(x) for x in g['rps']]} for g in dup]})
json.dump(res, open(out, 'w', encoding='utf-8'), ensure_ascii=False)
L.close()
print('py ok', sum(len(i['rows']) for i in res), 'rows')
