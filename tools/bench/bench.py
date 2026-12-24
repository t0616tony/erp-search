# -*- coding: utf-8 -*-
# 速度基準（需公司內網、唯讀）：量啟動、搜尋、開單據、整條鏈、未結清單的秒數。查詢只用通用關鍵字，單號由搜尋結果動態取。
# 用法：python bench.py <src資料夾> <runtime資料夾> [--cache]   （--cache：等本機快取載完再量，約多 60 秒）
import sys, time, json
src, runtime = sys.argv[1:3]
sys.path.insert(0, src)
import erp_client
erp_client.RUNTIME = runtime
import erp_live
res = {}
def tm(name, fn):
    t0 = time.time(); r = fn(); res[name] = round(time.time() - t0, 2); print(f"{name}: {res[name]}s", flush=True); return r
cache = '--cache' in sys.argv
L = tm('啟動(連線+主檔+備註)', lambda: erp_live.Live(workers=2, cache=cache))
if cache:
    t0 = time.time()
    while not L.cache_ready() and time.time() - t0 < 180: time.sleep(2)
    res['快取載入(額外等待)'] = round(time.time() - t0, 1); print('快取載入', res['快取載入(額外等待)'], flush=True)
tm('搜尋 全部「電梯」', lambda: L.search('電梯', '全部', '', '', '', 300))
tm('搜尋 收驗 12/1-12/10', lambda: L.search('', '收驗', '', '20261201', '20261210', 300))
tm('搜尋 收驗「電梯」', lambda: L.search('電梯', '收驗', '', '', '', 300))
tm('搜尋 請款「保養」', lambda: L.search('保養', '請款', '', '', '', 300))
tm('搜尋 採購「清潔」', lambda: L.search('清潔', '採購', '', '', '', 300))
rows, _ = L.search('', '收驗', '', '20261201', '20261210', 30)
rq, _ = L.search('', '請購', '', '20261201', '20261210', 30)
for nm, rs in (('收驗', rows), ('請購', rq)):
    if rs: tm(f'開單據 {nm}', lambda: L.detail(rs[0]['id']))
sub = (rq + rows)[:20]
tm('整條鏈匯出 20 筆', lambda: L.chain_rows(sub))
tm('未結清單 20 筆', lambda: L.pending_lists(sub))
L.close()
json.dump(res, sys.stdout.buffer if False else open(sys.argv[-1] if sys.argv[-1].endswith('.json') else 'bench.json', 'w', encoding='utf-8'), ensure_ascii=False)
