# -*- coding: utf-8 -*-
# 連動矩陣檢查（需公司內網、唯讀）：給幾個節點 id，列出每個節點「一開就看得到」哪些類別的單據，
# 並算出每個節點與整條鏈上其他節點的直接連動缺口。
# 用法：python chain_check.py <src資料夾> <runtime資料夾> <節點id> [<節點id> ...]
# 節點 id 例：PO|SDTI|GP202611022|1  RECV|SDTI|GI202612008|1  RPV|SDTI|RP26120192|
import sys, time
src, runtime = sys.argv[1:3]
sys.path.insert(0, src)
import erp_client
erp_client.RUNTIME = runtime
import erp_live

L = erp_live.Live(workers=2, cache=False)
MASTER = ('廠商', '品項', '倉庫', '人員', '部門')
ids = [a for a in sys.argv[3:] if a != '--auto']
if '--auto' in sys.argv:   # 從第一個節點把整條鏈撈出來，再逐一檢查
    me0, rels0 = L.detail(ids[0])
    first = {}   # 同一類只取第一筆（資產一批可能上百張卡）
    for a, rel, x in rels0:
        if x['id'] and x['ntype'] not in MASTER: first.setdefault(x['ntype'], x['id'])
    ids += [v for v in first.values() if v not in ids]
res = {}
for nid in ids:
    t0 = time.time()
    me, rels = L.detail(nid)
    dt = time.time() - t0
    if not me:
        print(nid, '查無'); continue
    seen = {}
    for a, rel, x in rels:
        if x['id']: seen.setdefault(x['ntype'], []).append(x['id'])
    res[nid] = (me['ntype'], seen)
    print(f"{me['ntype']:6} {nid}  {dt:.1f}s  直接看得到: " + '、'.join(f"{k}×{len(v)}" for k, v in seen.items() if k not in ('廠商', '品項', '倉庫', '人員', '部門')))
docs = {n: v[0] for n, v in res.items()}
print('\n--- 缺口（同一條鏈內，A 的畫面看不到 B 類）---')
chain_types = {v[0] for v in res.values()}
for nid, (nt, seen) in res.items():
    miss = sorted(x for x in chain_types if x != nt and x not in seen)
    print(f"{nt} {nid}: " + ('完整' if not miss else '缺 ' + '、'.join(miss)))
L.close()
