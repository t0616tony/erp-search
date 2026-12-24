# -*- coding: utf-8 -*-
# 讓 Node 的 erp.js 查真實 ERP：stdin 一行一個 {"id","sql","mx"}，stdout 回 {"id","rows"|"err"}。只轉唯讀 SELECT。
import sys, os, json
sys.stdin.reconfigure(encoding='utf-8'); sys.stdout.reconfigure(encoding='utf-8')
src, runtime = sys.argv[1:3]
sys.path.insert(0, src)
import erp_client
erp_client.RUNTIME = runtime
E = erp_client.open_erps(1)[0]
for line in sys.stdin:
    j = json.loads(line)
    try: print(json.dumps({'id': j['id'], 'rows': E.q(j['sql'], j.get('mx', 0))}, ensure_ascii=False), flush=True)
    except Exception as e: print(json.dumps({'id': j['id'], 'err': str(e)}, ensure_ascii=False), flush=True)
