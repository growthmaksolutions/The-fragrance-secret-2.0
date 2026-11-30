#!/usr/bin/env python3
"""
Append (and later remove) a holiday notice on the UAE shipping rate names.

Why a shipping rate name, of all places
---------------------------------------
This store is on the "Shopify" plan. checkout.liquid and checkout-step UI
extensions are both Shopify Plus features, so no theme file and no app block
can put a word on the checkout page. The name of the delivery rate is the one
string on that page the Admin API can reach, and it renders at the
delivery-method step, which is exactly where a delivery caveat belongs.

The cart page and cart drawer carry the same message through
snippets/delivery-delay-notice.liquid, which is theme-side and expires on its
own. This does not expire. It is a stored setting and it will still say
"Eid Al Etihad" in January unless somebody runs --revert, which is the whole
reason the rollback file is written and this script can read it back.

Usage
    python3 scripts/set-shipping-rate-notice.py                  # dry run
    python3 scripts/set-shipping-rate-notice.py --apply
    python3 scripts/set-shipping-rate-notice.py --revert <rollback.json>
    python3 scripts/set-shipping-rate-notice.py --revert <rollback.json> --apply

--revert restores each rate to the exact name recorded at the time of the
rename, rather than stripping a suffix by pattern: if someone edited a rate in
the admin in between, putting back a remembered name is honest about what it
is doing, where a blind strip would silently keep their edit and drop ours.
"""

import json, os, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The myshopify domain does not resolve from this network; the CNAME target
# does. Pinned rather than worked around with a proxy, and the Host header
# plus SNI still carry the real domain so TLS and routing are unaffected.
IP = '23.227.38.74'

SUFFIX = ' — allow 1–2 extra days (Eid Al Etihad)'
TARGET_ZONES = {'uae', 'dubai', 'united arab emirates'}
# Same-day was left live deliberately: the merchant confirmed the courier runs
# through the holiday. If that ever changes, the rate wants deactivating for
# those dates, not renaming -- selling a same-day slot that cannot be honoured
# is worse than any wording.
SKIP_SUBSTRING = 'same-day'

# International lanes are left alone. The holiday delays dispatch for them too,
# but against weeks of transit 1-2 days is noise and a rate name is a poor
# place to spend the words.


def load_env():
    env = {}
    with open(os.path.join(ROOT, '.env')) as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                env[k] = v.strip().strip('"').strip("'")
    return env


class Shop:
    def __init__(self):
        e = load_env()
        self.store = e['SHOPIFY_STORE_DOMAIN']
        self.ver = e.get('SHOPIFY_API_VERSION', '2024-10')
        self.token = self._mint(e)

    def _curl(self, path, payload=None, headers=(), method=None):
        cmd = ['curl', '-s', '--resolve', '%s:443:%s' % (self.store, IP),
               'https://%s%s' % (self.store, path)]
        if method:
            cmd += ['-X', method]
        for h in headers:
            cmd += ['-H', h]
        if payload is not None:
            cmd += ['--data-binary', payload]
        out = subprocess.run(cmd, capture_output=True, text=True).stdout
        return json.loads(out) if out.strip() else {}

    def _mint(self, e):
        # client_credentials, because the stored token expires every 24h and a
        # stale one fails as a 401 that looks like a permissions problem.
        r = self._curl('/admin/oauth/access_token', json.dumps({
            'client_id': e['SHOPIFY_CLIENT_ID'],
            'client_secret': e['SHOPIFY_CLIENT_SECRET'],
            'grant_type': 'client_credentials'}),
            ['Content-Type: application/json'], 'POST')
        if 'access_token' not in r:
            sys.exit('could not mint a token: %s' % str(r)[:200])
        return r['access_token']

    def gql(self, query, variables=None):
        r = self._curl('/admin/api/%s/graphql.json' % self.ver,
                       json.dumps({'query': query, 'variables': variables or {}}),
                       ['X-Shopify-Access-Token: %s' % self.token,
                        'Content-Type: application/json'], 'POST')
        if 'errors' in r:
            sys.exit('graphql: %s' % json.dumps(r['errors'], indent=2))
        return r['data']


PROFILES_Q = """
{ deliveryProfiles(first:20){ nodes { id name
    profileLocationGroups { locationGroup { id }
      locationGroupZones(first:20){ nodes { zone { id name }
        methodDefinitions(first:30){ nodes { id name active } } } } } } } }
"""

RENAME_M = """
mutation($id: ID!, $profile: DeliveryProfileInput!) {
  deliveryProfileUpdate(id: $id, profile: $profile) {
    userErrors { field message }
  }
}
"""


def rename(shop, jobs, apply):
    """jobs: list of dicts with profile/locationGroup/zone/method/new_name."""
    for j in jobs:
        print('  [%s / %s]\n    %r\n => %r'
              % (j['profile_name'], j['zone_name'], j['original_name'], j['new_name']))
    if not apply:
        print('\nDRY RUN. pass --apply to write.')
        return False
    for j in jobs:
        res = shop.gql(RENAME_M, {'id': j['profile'], 'profile': {
            'locationGroupsToUpdate': [{'id': j['locationGroup'], 'zonesToUpdate': [
                {'id': j['zone'], 'methodDefinitionsToUpdate': [
                    {'id': j['method'], 'name': j['new_name']}]}]}]}})
        errs = res['deliveryProfileUpdate'].get('userErrors') or []
        print(('  OK   ' if not errs else '  FAIL ') + j['new_name']
              + ('' if not errs else ' -> %s' % errs))
    return True


def main():
    apply = '--apply' in sys.argv
    shop = Shop()

    if '--revert' in sys.argv:
        path = sys.argv[sys.argv.index('--revert') + 1]
        saved = json.load(open(path))
        jobs = [dict(r, new_name=r['original_name'], original_name=r['new_name'])
                for r in saved]
        print('REVERTING from %s\n' % path)
        rename(shop, jobs, apply)
        return

    jobs = []
    for p in shop.gql(PROFILES_Q)['deliveryProfiles']['nodes']:
        for lg in p['profileLocationGroups']:
            for z in lg['locationGroupZones']['nodes']:
                if z['zone']['name'].strip().lower() not in TARGET_ZONES:
                    continue
                for m in z['methodDefinitions']['nodes']:
                    if SKIP_SUBSTRING in m['name'].lower():
                        print('SKIP (left live): %s / %s' % (z['zone']['name'], m['name']))
                        continue
                    if SUFFIX.strip() in m['name']:
                        print('ALREADY DONE: %s' % m['name'])
                        continue
                    jobs.append({
                        'profile': p['id'], 'profile_name': p['name'],
                        'locationGroup': lg['locationGroup']['id'],
                        'zone': z['zone']['id'], 'zone_name': z['zone']['name'],
                        'method': m['id'], 'original_name': m['name'],
                        'new_name': m['name'] + SUFFIX})

    if not jobs:
        print('nothing to do')
        return

    print('\nPLANNED RENAMES')
    if apply:
        rb = os.path.join(ROOT, 'shipping-rate-rollback-%s.json'
                          % time.strftime('%Y%m%d-%H%M%S'))
        json.dump(jobs, open(rb, 'w'), indent=2, ensure_ascii=False)
        print('rollback written: %s\n' % rb)
    rename(shop, jobs, apply)


if __name__ == '__main__':
    main()
