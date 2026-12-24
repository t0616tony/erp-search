# -*- coding: utf-8 -*-
# 視窗版（Tkinter）新功能用的小工具：進度時間軸、分享短版、卡了幾天、單價走勢、最近搜尋／追蹤名單的存檔。
# 邏輯與網頁版、手機版相同（android/assets/index.html 與 erp_search_web.py 裡的 STG／tlHtml／shortText）。
import os, re, json, datetime

# 流程階段 → 屬於這個階段的單據類別（要新增類別時改這裡）
STG = [('請購', ('請購', '物料請購')), ('採購', ('採購', '物料採購', '採購變更')), ('驗收', ('收驗', '採購入庫', '庫存異動')),
       ('請款', ('請款',)), ('付款', ('付款',)), ('資產', ('資產取得', '資產卡'))]


def d8(s):
    m = re.sub(r'\D', '', str(s or ''))
    if len(m) != 8: return None
    try: return datetime.date(int(m[:4]), int(m[4:6]), int(m[6:]))
    except ValueError: return None


def days_since(s):
    d = s if isinstance(s, datetime.date) else d8(s)
    return max(0, (datetime.date.today() - d).days) if d else None


def stages(docs):
    out = []
    for name, types in STG:
        mine = [x for x in docs if x.get('ntype') in types]
        ds = sorted(d for d in (d8(x.get('dt')) for x in mine) if d)
        codes = []
        for x in mine:
            c = x.get('code')
            if c and c not in codes: codes.append(c)
        out.append({'n': name, 'd': ds[0] if ds else None, 'has': bool(mine), 'codes': codes})
    return out


def _last(S):
    idx = [i for i, s in enumerate(S) if s['has']]
    return idx[-1] if idx else -1


def timeline_text(docs):
    """例：請購 12/1 → 採購 12/4 (+3天) → 驗收 12/10 (+6天) → 請款 尚無（已 14 天）"""
    S = stages(docs); last = _last(S)
    if last < 0: return ''
    parts, prev = [], None
    for i, s in enumerate(S[:last + 1]):
        if not s['has']: parts.append(f"{s['n']} 無"); continue
        t = s['n'] + (f" {s['d'].month}/{s['d'].day}" if s['d'] else '')
        if prev and s['d']: t += f" (+{(s['d'] - prev).days}天)"
        if s['d']: prev = s['d']
        parts.append(t)
    if last < 3 and S[last]['d']:
        parts.append(f"{S[last + 1]['n']} 尚無（已 {days_since(S[last]['d'])} 天）")
    return ' → '.join(parts)


def short_text(docs):
    """分享用短版：請購 G… → 採購 P… → 驗收 R… → （尚無請款）"""
    S = stages(docs); last = _last(S)
    if last < 0: return ''
    parts = []
    for s in S[:last + 1]:
        if s['has']:
            c = s['codes']
            parts.append(f"{s['n']} {'、'.join(c[:3])}" + (f" 等{len(c)}張" if len(c) > 3 else ''))
        else:
            parts.append(f"（{s['n']}：無）")
    if last < 3: parts.append(f"（尚無{S[last + 1]['n']}）")
    return ' → '.join(parts)


def price_summary(rows):
    """歷史單價摘要（rows 已依日期新→舊）。回傳文字，沒有有效單價回傳 ''。"""
    us = [r for r in rows if r['unit'] > 0]
    if not us: return ''
    u = [r['unit'] for r in us]; cur = us[0]; pre = us[1] if len(us) > 1 else None
    fm = lambda n: f'{n:,.2f}'.rstrip('0').rstrip('.')
    s = f"上次：{cur['dt']} {cur['vendor'] or cur['code']}　單價 {fm(cur['unit'])}"
    if pre: s += f"（比前一次 {(cur['unit'] - pre['unit']) / pre['unit'] * 100:+.1f}%）"
    return s + f"\n最低 {fm(min(u))}　最高 {fm(max(u))}　平均 {fm(sum(u) / len(u))}（{len(us)} 筆）"


class Store:
    """存在 %APPDATA%\\ERP搜尋\\<名稱>.json 的小清單（最近搜尋、追蹤名單）。壞掉或讀不到就當空的。"""
    def __init__(self, name, limit):
        self.path = os.path.join(os.environ.get('APPDATA', '.'), 'ERP搜尋', name + '.json'); self.limit = limit

    def load(self):
        try:
            with open(self.path, encoding='utf-8') as f: v = json.load(f)
            return v if isinstance(v, list) else []
        except Exception:
            return []

    def save(self, items):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, 'w', encoding='utf-8') as f: json.dump(items[:self.limit], f, ensure_ascii=False)
        except Exception:
            pass
