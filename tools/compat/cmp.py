# -*- coding: utf-8 -*-
# 比對 pyrun 與 jsrun 輸出。有差異就列出並以 exit 1 結束（發版前閘門）。
import sys, json
sys.stdout.reconfigure(encoding='utf-8')
a = json.load(open(sys.argv[1], encoding='utf-8')); b = json.load(open(sys.argv[2], encoding='utf-8'))
bad = 0
def rep(msg):
    global bad; bad += 1; print('差異:', msg)
def dd(x, y, path):
    if x == y: return
    if isinstance(x, dict) and isinstance(y, dict):
        for k in sorted(set(x) | set(y)):
            if k not in x: rep(f'{path}.{k} 只有 JS（{str(y[k])[:60]}）')
            elif k not in y: rep(f'{path}.{k} 只有 Python（{str(x[k])[:60]}）')
            else: dd(x[k], y[k], f'{path}.{k}')
    else: rep(f'{path}: Python={str(x)[:80]} | JS={str(y)[:80]}')
for ia, ib in zip(a, b):
    tag = ia['query']['q'] or ia['query'].get('d1', '') + '~' + ia['query'].get('d2', '')
    tag += '/' + ia['query'].get('type', '全部')
    ra, rb = [r['id'] for r in ia['rows']], [r['id'] for r in ib['rows']]
    if ra != rb:
        if set(ra) == set(rb): rep(f'[{tag}] 搜尋結果同筆數同內容但排序不同')
        else: rep(f'[{tag}] 搜尋結果不同：只有Python {sorted(set(ra)-set(rb))[:5]} 只有JS {sorted(set(rb)-set(ra))[:5]}')
    ma = {r['id']: r for r in ia['rows']}; mb = {r['id']: r for r in ib['rows']}
    for i in ma.keys() & mb.keys(): dd(ma[i], mb[i], f'[{tag}] 列 {i}')
    dd(ia['more'], ib['more'], f'[{tag}] more')
    for i in ia['detail']:
        da, db = ia['detail'][i], ib['detail'].get(i)
        if not db: rep(f'[{tag}] 明細 {i} JS 沒有'); continue
        dd(da['me'], db['me'], f'[{tag}] 明細 {i}.me')
        ka = sorted(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in da['rels'])
        kb = sorted(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in db['rels'])
        if ka != kb: rep(f'[{tag}] 明細 {i} 關聯不同：Python {len(ka)} 筆／JS {len(kb)} 筆，只有Python {len(set(ka)-set(kb))} 只有JS {len(set(kb)-set(ka))}')
        elif [r[2]['id'] for r in da['rels']] != [r[2]['id'] for r in db['rels']]: print(f'提醒: [{tag}] 明細 {i} 關聯內容一致但順序不同')
    key = lambda r: json.dumps(r, ensure_ascii=False, sort_keys=True)
    ca, cb = sorted(map(key, ia['chain'])), sorted(map(key, ib['chain']))
    if ca != cb: rep(f'[{tag}] 匯出整條線不同：Python {len(ca)} 列／JS {len(cb)} 列，只有Python {len(set(ca)-set(cb))} 只有JS {len(set(cb)-set(ca))}')
    # 新功能：未結清單、品項歷史單價、重複發票（順序也要一致）
    dd(ia.get('pending'), ib.get('pending'), f'[{tag}] 未結清單')
    dd(ia.get('price'), ib.get('price'), f'[{tag}] 歷史單價')
    dd(ia.get('dup'), ib.get('dup'), f'[{tag}] 重複發票')
print(f'比對 {len(a)} 組查詢：', '全部一致 OK' if not bad else f'{bad} 項差異 NG')
sys.exit(1 if bad else 0)
