#!/usr/bin/env python3
"""Change the cutoff time shown in the name of the UAE same-day delivery rate.

The checkout offers "Same-day delivery (Order before 5 PM)". The time is only
words in the rate's name: Shopify flat rates have no time-of-day rule, so the
option stays selectable after the cutoff and the team handles late orders.
This rewrites the "(Order before ...)" part of every UAE rate whose name starts
with "Same-day delivery", and nothing else about the rate.

The standard processing cutoff (Shipping policy, and the theme's "Same-day
dispatch cutoff" setting that drives the arrival estimate) is separate and is
not touched here.

Usage
    python3 scripts/set-same-day-cutoff.py --time "9:30 AM"            # dry run
    python3 scripts/set-same-day-cutoff.py --time "9:30 AM" --apply
    python3 scripts/set-same-day-cutoff.py --revert scripts/same-day-cutoff-rollback-<stamp>.json --apply
"""
import argparse, datetime, importlib.util, json, os, re, socket, sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sop", os.path.join(HERE, "set-offer-prices.py"))
sop = importlib.util.module_from_spec(spec); spec.loader.exec_module(sop)
sct = sop.sct

HOME = "AE"
READ = """{ deliveryProfiles(first:10){ nodes{ id name profileLocationGroups{ locationGroup{ id }
  locationGroupZones(first:30){ nodes{ zone{ id name countries{ code{ countryCode } } }
    methodDefinitions(first:60){ nodes{ id name active
      rateProvider{ ... on DeliveryRateDefinition{ price{ amount currencyCode } } } } } } } } } } }"""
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


def same_day_rates(c):
    out = []
    for p in c.call(READ)["deliveryProfiles"]["nodes"]:
        for g in p["profileLocationGroups"]:
            for z in g["locationGroupZones"]["nodes"]:
                if HOME not in {x["code"]["countryCode"] for x in z["zone"]["countries"]}:
                    continue
                for m in z["methodDefinitions"]["nodes"]:
                    if not m["name"].lower().startswith("same-day delivery"):
                        continue
                    price = (m.get("rateProvider") or {}).get("price") or {}
                    out.append(dict(profile=p["id"], pname=p["name"], group=g["locationGroup"]["id"],
                                     zone=z["zone"]["id"], zname=z["zone"]["name"], method=m["id"],
                                     name=m["name"], active=m["active"], price=price.get("amount")))
    return out


def renamed(name, when):
    label = "(Order before %s)" % when
    if re.search(r"\(\s*order before[^)]*\)", name, re.I):
        return re.sub(r"\(\s*order before[^)]*\)", label, name, flags=re.I)
    return "%s %s" % (name.rstrip(), label)


def rename(c, t, new):
    p = {"locationGroupsToUpdate": [{"id": t["group"], "zonesToUpdate": [
        {"id": t["zone"], "methodDefinitionsToUpdate": [{"id": t["method"], "name": new}]}]}]}
    r = c.call(UPDATE, {"id": t["profile"], "p": p})["deliveryProfileUpdate"]
    return r["userErrors"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--time", help='e.g. "9:30 AM"')
    ap.add_argument("--revert", help="rollback file written by an earlier --apply")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if not args.time and not args.revert:
        sys.exit("give --time or --revert")

    c = client()
    rates = same_day_rates(c)
    if not rates:
        sys.exit("No UAE rate named 'Same-day delivery ...' found.")

    if args.revert:
        old = {x["method"]: x["name"] for x in json.load(open(args.revert))["rates"]}
        todo = [(t, old[t["method"]]) for t in rates if t["method"] in old and t["name"] != old[t["method"]]]
    else:
        todo = [(t, renamed(t["name"], args.time)) for t in rates]
        todo = [(t, n) for t, n in todo if n != t["name"]]

    for t, new in todo:
        print("%s / %s  AED %s  active=%s\n   '%s'\n -> '%s'" % (t["pname"], t["zname"], t["price"], t["active"], t["name"], new))
    if not todo:
        print("Nothing to change."); return
    if not args.apply:
        print("\nDry run -- re-run with --apply."); return

    if not args.revert:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = os.path.join(HERE, "same-day-cutoff-rollback-%s.json" % stamp)
        json.dump({"rates": [t for t, _ in todo]}, open(path, "w"), indent=1)
        print("rollback saved:", path)

    for t, new in todo:
        errors = rename(c, t, new)
        print("ERROR" if errors else "renamed", t["pname"], "/", t["zname"], json.dumps(errors) if errors else "")

    # read back: name changed, price and active untouched
    after = {t["method"]: t for t in same_day_rates(c)}
    for t, new in todo:
        a = after.get(t["method"])
        ok = a and a["name"] == new and a["price"] == t["price"] and a["active"] == t["active"]
        print("verify", "OK" if ok else "MISMATCH", (a or {}).get("name"), "AED", (a or {}).get("price"), "active=%s" % (a or {}).get("active"))


if __name__ == "__main__":
    main()
