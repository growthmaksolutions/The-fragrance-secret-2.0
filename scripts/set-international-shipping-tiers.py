#!/usr/bin/env python3
"""International shipping: AED 85 more for every bottle after the first 3.

Rates in Shopify can be conditioned on order weight, not on item count, so this
leans on scripts/set-shipping-weights.py, which gives every variant 500 g. An
order's weight then reads as its bottle count: 1,500 g = 3 bottles.

For each international zone's flat rate this

  1. limits the existing rate (AED 500 USA/Canada, AED 400 Saudi Arabia) to
     orders of up to 3 bottles, so what it charges there does not change;
  2. adds one rate per bottle count from 4 up to MAX_BOTTLES, at
         flat rate + AED 85 x (bottles - 3)
     so 4 bottles = flat + 85, 5 = flat + 170, 6 = flat + 255.

The bands sit half a bottle either side of each weight (a 4-bottle order is
2,000 g, so its band is 1,751-2,250 g), so a little rounding in weights cannot
push an order into the wrong band. Rates are named
"<name> (includes AED 85 per extra bottle)" above 3 bottles, so the surcharge
is visible at checkout. UAE zones are not touched.

An order above MAX_BOTTLES has no matching rate and cannot check out
internationally; the shopper has to contact the store.

Usage
    python3 scripts/set-international-shipping-tiers.py              # dry run
    python3 scripts/set-international-shipping-tiers.py --apply
    python3 scripts/set-international-shipping-tiers.py --revert scripts/intl-shipping-rollback-<stamp>.json --apply
Safe to re-run: bands that already exist are skipped.
"""
import argparse, datetime, importlib.util, json, os, socket, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sop", os.path.join(HERE, "set-offer-prices.py"))
sop = importlib.util.module_from_spec(spec); spec.loader.exec_module(sop)
sct = sop.sct

FREE_BOTTLES, STEP, GRAMS, MAX_BOTTLES = 3, 85, 500, 20
# (profile, zone) pairs whose flat international rate gets the bands.
ZONES = ["North America", "Saudi Arabia"]

READ = """{ deliveryProfiles(first:5){ nodes{ id name profileLocationGroups{ locationGroup{ id }
  locationGroupZones(first:10){ nodes{ zone{ id name }
    methodDefinitions(first:40){ nodes{ id name active rateProvider{ ... on DeliveryRateDefinition{ price{ amount } } }
      methodConditions{ id field operator conditionCriteria{ ... on Weight{ value unit } ... on MoneyV2{ amount } } } } } } } } } } }"""
UPDATE = """mutation($id:ID!, $p:DeliveryProfileInput!){ deliveryProfileUpdate(id:$id, profile:$p){
  profile{ id } userErrors{ field message } } }"""


def client():
    dotenv = sct.load_dotenv()
    store = sct.credential(dotenv, "SHOPIFY_STORE_DOMAIN")
    version = sct.credential(dotenv, "SHOPIFY_API_VERSION") or "2024-10"
    try:
        socket.getaddrinfo(store, 443)
    except OSError:
        sct.pin_host(store, "23.227.38.74")
    return sct.Shopify(store, sop.mint_token(store, dotenv) or sct.credential(dotenv, "SHOPIFY_ADMIN_ACCESS_TOKEN"), version)


def band(n):
    """Inclusive gram limits for an order of n bottles (half a bottle either side)."""
    return GRAMS * n - GRAMS // 2 + 1, GRAMS * n + GRAMS // 2


def targets(c):
    out = []
    for p in c.call(READ)["deliveryProfiles"]["nodes"]:
        for g in p["profileLocationGroups"]:
            for z in g["locationGroupZones"]["nodes"]:
                if z["zone"]["name"] not in ZONES:
                    continue
                for m in z["methodDefinitions"]["nodes"]:
                    if m["methodConditions"]:      # already banded, or a custom rule: leave it
                        continue
                    out.append(dict(profile=p["id"], pname=p["name"], group=g["locationGroup"]["id"],
                                    zone=z["zone"]["id"], zname=z["zone"]["name"], method=m["id"],
                                    name=m["name"], price=float(m["rateProvider"]["price"]["amount"]),
                                    siblings=[x["name"] for x in z["methodDefinitions"]["nodes"]]))
    return out


def plan(t):
    rows = [("<= %d bottles" % FREE_BOTTLES, t["name"], t["price"], None, band(FREE_BOTTLES)[1])]
    for n in range(FREE_BOTTLES + 1, MAX_BOTTLES + 1):
        lo, hi = band(n)
        rows.append(("%d bottles" % n, "%s (includes AED %d per extra bottle)" % (t["name"], STEP),
                     t["price"] + STEP * (n - FREE_BOTTLES), lo, hi))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", metavar="ROLLBACK")
    args = ap.parse_args()
    c = client()

    if args.revert:
        rb = json.load(open(args.revert))
        print("Revert: delete %d created rates and %d conditions" % (sum(len(x["created"]) for x in rb["done"]), len(rb["conditions"])))
        if not args.apply:
            print("Dry run -- re-run with --apply."); return
        for x in rb["done"]:
            r = c.call(UPDATE, {"id": x["profile"], "p": {"methodDefinitionsToDelete": x["created"]}})["deliveryProfileUpdate"]
            print(x["pname"], x["zname"], r["userErrors"] or "created rates deleted")
        if rb["conditions"]:
            by = {}
            for cd in rb["conditions"]:
                by.setdefault(cd["profile"], []).append(cd["id"])
            for pid, ids in by.items():
                r = c.call(UPDATE, {"id": pid, "p": {"conditionsToDelete": ids}})["deliveryProfileUpdate"]
                print("conditions removed", r["userErrors"] or "ok")
        return

    ts = targets(c)
    if not ts:
        print("Nothing to do: every international rate already has conditions."); return
    for t in ts:
        print("\n%s / %s: '%s' flat AED %.0f" % (t["pname"], t["zname"], t["name"], t["price"]))
        for label, name, price, lo, hi in plan(t)[:6]:
            print("   %-14s AED %-6.0f %s  [%s]" % (label, price, name, ("<= %d g" % hi) if lo is None else "%d-%d g" % (lo, hi)))
        print("   ... up to %d bottles (AED %.0f)" % (MAX_BOTTLES, plan(t)[-1][2]))
    if not args.apply:
        print("\nDry run -- re-run with --apply."); return

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    done, conds = [], []
    for t in ts:
        zone_in = {"id": t["zone"],
                   "methodDefinitionsToUpdate": [{"id": t["method"], "weightConditionsToCreate": [
                       {"operator": "LESS_THAN_OR_EQUAL_TO", "criteria": {"value": band(FREE_BOTTLES)[1], "unit": "GRAMS"}}]}],
                   "methodDefinitionsToCreate": []}
        for label, name, price, lo, hi in plan(t)[1:]:
            zone_in["methodDefinitionsToCreate"].append({
                "name": name, "active": True,
                "rateDefinition": {"price": {"amount": "%.2f" % price, "currencyCode": "AED"}},
                "weightConditionsToCreate": [
                    {"operator": "GREATER_THAN_OR_EQUAL_TO", "criteria": {"value": lo, "unit": "GRAMS"}},
                    {"operator": "LESS_THAN_OR_EQUAL_TO", "criteria": {"value": hi, "unit": "GRAMS"}}]})
        r = c.call(UPDATE, {"id": t["profile"], "p": {"locationGroupsToUpdate": [{"id": t["group"], "zonesToUpdate": [zone_in]}]}})["deliveryProfileUpdate"]
        if r["userErrors"]:
            print("ERROR", t["pname"], t["zname"], json.dumps(r["userErrors"])); continue
        print("applied", t["pname"], "/", t["zname"])
        done.append(dict(profile=t["profile"], pname=t["pname"], zname=t["zname"], created=[]))
    # record what was created so --revert can remove exactly that
    after = {p["id"]: p for p in c.call(READ)["deliveryProfiles"]["nodes"]}
    for x in done:
        for g in after[x["profile"]]["profileLocationGroups"]:
            for z in g["locationGroupZones"]["nodes"]:
                if z["zone"]["name"] != x["zname"]:
                    continue
                for m in z["methodDefinitions"]["nodes"]:
                    if "extra bottle" in m["name"]:
                        x["created"].append(m["id"])
                    elif m["methodConditions"] and m["id"] in [t["method"] for t in ts if t["profile"] == x["profile"]]:
                        conds += [{"profile": x["profile"], "id": cd["id"]} for cd in m["methodConditions"]]
    rb = os.path.join(HERE, "intl-shipping-rollback-%s.json" % stamp)
    json.dump({"created": stamp, "done": done, "conditions": conds}, open(rb, "w"), indent=1)
    print("rollback:", rb)
    print("Undo with: python3 scripts/set-international-shipping-tiers.py --revert %s --apply" % rb)


if __name__ == "__main__":
    main()
