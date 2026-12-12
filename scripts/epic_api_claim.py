#!/usr/bin/env python3
"""Epic 免费游戏领取 · 纯 HTTP 版本

不启动浏览器、不调用任何大模型、不需要账号密码。
凭据来自一次设备授权换来的 refresh_token（存于 GitHub Secrets）。

流程：刷新令牌 -> 拉免费清单 -> 查已拥有 -> 官方下单接口领取 -> 复查入库。
对"仅限兑换码"的商品（圣诞神秘游戏属于此类）API 会拒绝，脚本改为输出直达链接。
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

CLIENT_ID = '34a02cf8f4414e29b15921876da36f9a'
CLIENT_SECRET = 'daafbccc737745039dffe53d94fc76cf'
UA = 'UELauncher/18.0.0'

ACCOUNT = 'https://account-public-service-prod.ol.epicgames.com'
FREE_GAMES = 'https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions'
ENTITLEMENTS = 'https://entitlement-public-service-prod08.ol.epicgames.com'
ORDERS = 'https://orderprocessor-public-service-ecomprod01.ol.epicgames.com'

COUNTRY = os.getenv('EPIC_COUNTRY', 'US')
LOCALE = os.getenv('EPIC_LOCALE', 'en-US')

BASIC = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode()).decode()

lines = []


def log(msg=''):
    print(msg)
    lines.append(msg)


def http(url, method='GET', data=None, headers=None, timeout=45):
    h = {'User-Agent': UA}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode() if isinstance(data, (dict, list)) else data
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {'raw': raw[:300]}


def refresh_session(rt):
    st, d = http(f'{ACCOUNT}/account/api/oauth/token', 'POST',
                 urllib.parse.urlencode({
                     'grant_type': 'refresh_token',
                     'refresh_token': rt,
                     'token_type': 'eg1',
                 }).encode(),
                 {'Authorization': f'Basic {BASIC}',
                  'Content-Type': 'application/x-www-form-urlencoded'})
    if 'access_token' not in d:
        log(f'❌ 刷新令牌失败 HTTP {st}: {d.get("errorCode")} {d.get("errorMessage")}')
        log('   refresh_token 可能已被撤销或过期，需要重新授权一次。')
        return None
    return d


def list_free():
    q = urllib.parse.urlencode({'locale': LOCALE, 'country': COUNTRY, 'allowCountries': COUNTRY})
    st, d = http(f'{FREE_GAMES}?{q}')
    els = (d.get('data') or {}).get('Catalog', {}).get('searchStore', {}).get('elements') or []
    return els


def pick_current(els, now_iso):
    out = []
    for e in els:
        for grp in (e.get('promotions') or {}).get('promotionalOffers') or []:
            for p in grp.get('promotionalOffers') or []:
                if (p.get('discountSetting') or {}).get('discountPercentage') != 0:
                    continue
                if not (p.get('startDate', '') <= now_iso < p.get('endDate', 'zzz')):
                    continue
                slug = (e.get('productSlug') or '').replace('/home', '') or e.get('urlSlug')
                out.append({
                    'title': e.get('title'),
                    'namespace': e.get('namespace'),
                    'offer_id': e.get('id'),
                    'catalog_ids': [x.get('id') for x in (e.get('items') or []) if x.get('id')],
                    'code_only': bool(e.get('isCodeRedemptionOnly')),
                    'slug': slug,
                    'end': p.get('endDate'),
                })
                break
            else:
                continue
            break
    return out


def entitlements(tok, acc):
    all_items = []
    start = 0
    while True:
        q = urllib.parse.urlencode({'start': start, 'count': 1000})
        st, d = http(f'{ENTITLEMENTS}/entitlement/api/account/{acc}/entitlements?{q}',
                     headers={'Authorization': f'bearer {tok}'})
        if st != 200 or not isinstance(d, list):
            log(f'⚠️ 读取已拥有列表失败 HTTP {st}')
            return all_items
        all_items.extend(d)
        if len(d) < 1000:
            return all_items
        start += 1000


def owned(offer, ents):
    ids = {offer['offer_id'], *offer['catalog_ids']}
    return any(e.get('namespace') == offer['namespace']
               and e.get('catalogItemId') in ids
               and e.get('status') != 'REVOKED' for e in ents)


def quick_purchase(tok, acc, offer):
    q = urllib.parse.urlencode({'country': COUNTRY, 'locale': LOCALE})
    body = {
        'salesChannel': 'Launcher-purchase-client',
        'entitlementSource': 'Launcher-purchase-client',
        'returnSplitPaymentItems': False,
        'lineOffers': [{'offerId': offer['offer_id'], 'quantity': 1,
                        'namespace': offer['namespace']}],
    }
    return http(f'{ORDERS}/orderprocessor/api/shared/accounts/{acc}/orders/quickPurchase?{q}',
                'POST', body,
                {'Authorization': f'bearer {tok}', 'Content-Type': 'application/json'})


def notify(text):
    token = os.getenv('TELEGRAM_BOT_TOKEN')
    chat = os.getenv('TELEGRAM_CHAT_ID')
    if not token or not chat:
        return
    try:
        http(f'https://api.telegram.org/bot{token}/sendMessage', 'POST',
             urllib.parse.urlencode({'chat_id': chat, 'text': text,
                                     'disable_web_page_preview': 'true'}).encode(),
             {'Content-Type': 'application/x-www-form-urlencoded'}, timeout=20)
    except Exception as e:
        log(f'（Telegram 推送失败: {e}）')


def main():
    rt = os.getenv('EPIC_REFRESH_TOKEN', '').strip()
    if not rt:
        log('❌ 缺少 EPIC_REFRESH_TOKEN')
        return 1

    s = refresh_session(rt)
    if not s:
        return 1
    tok, acc = s['access_token'], s['account_id']
    log(f'✅ 登录成功：{s.get("displayName")}（{s.get("country")}）')

    now_iso = __import__('datetime').datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.000Z')
    offers = pick_current(list_free(), now_iso)
    log(f'📋 当前免费游戏：{len(offers)} 款')

    if not offers:
        log('本周暂无免费游戏。')
        return 0

    ents = entitlements(tok, acc)
    log(f'📚 账号已拥有：{len(ents)} 项')

    claimed, manual, failed = [], [], []
    for o in offers:
        if owned(o, ents):
            log(f'· 已拥有，跳过：{o["title"]}')
            continue
        if o['code_only']:
            manual.append(o)
            log(f'· 需手动领取（兑换码类商品）：{o["title"]}')
            continue
        st, d = quick_purchase(tok, acc, o)
        if st in (200, 201) and not d.get('errorCode'):
            claimed.append(o)
            log(f'· 已下单：{o["title"]}')
        else:
            failed.append((o, st, d.get('errorCode')))
            log(f'· 下单失败：{o["title"]} → HTTP {st} {d.get("errorCode")}')

    # 复查入库
    if claimed:
        import time
        time.sleep(8)
        ents2 = entitlements(tok, acc)
        verified, unverified = [], []
        for o in claimed:
            (verified if owned(o, ents2) else unverified).append(o)
        log(f'🔎 复查：{len(verified)} 款已确认入库')
        claimed = verified
        for o in unverified:
            failed.append((o, 0, '未在库中找到'))

    # 汇总
    log('')
    log(f'结果：领取 {len(claimed)} · 需手动 {len(manual)} · 失败 {len(failed)}')
    for o in manual:
        log(f'  手动 → {o["title"]}  https://store.epicgames.com/p/{o["slug"]}')

    summary = '\n'.join(lines)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write('### Epic 免费游戏 · 自动领取结果\n\n```\n' + summary + '\n```\n')

    short = f'Epic：领取 {len(claimed)} 款'
    if manual:
        short += f'，{len(manual)} 款需手动：' + '、'.join(o['title'] for o in manual)
    if failed:
        short += f'，失败 {len(failed)}'
    notify(short)
    return 0


if __name__ == '__main__':
    sys.exit(main())
