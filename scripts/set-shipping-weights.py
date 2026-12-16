#!/usr/bin/env python3
"""Give every product variant the same shipping weight, so order weight counts bottles.

Shopify shipping rates can be conditioned on order weight or order price, never
on the number of items. The international surcharge (AED 85 for every bottle
after the first 3) is a count, so the store gives every variant one standard
weight and the rates read the total: 500 g a bottle means 3 bottles = 1,500 g,
4 bottles = 2,000 g, and so on. scripts/set-international-shipping-tiers.py
builds the rates on top of this.

Only the weight is written, and nothing else on the variant. Every variant's
previous weight is saved first so --revert puts them back.

Usage
    python3 scripts/set-shipping-weights.py                 # dry run
    python3 scripts/set-shipping-weights.py --apply
    python3 scripts/set-shipping-weights.py --revert scripts/shipping-weights-rollback-<stamp>.json --apply
Safe to stop and re-run: variants already at the standard weight are skipped.
"""
import argparse, importlib.util, json, os, socket, sys, time, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sop", os.path.join(HERE, "set-offer-prices.py"))
sop = importlib.util.module_from_spec(spec); spec.loader.exec_module(sop)
sct = sop.sct

GRAMS = 500

QUERY = """query($after:String){ productVariants(first:250, after:$after){
  pageInfo{ hasNextPage endCursor }
  nodes{ id product{ id } inventoryItem{ measurement{ weight{ value unit } } } } } }"""
UPDATE = """mutation($pid:ID!, $v:[ProductVariantsBulkInput!]!){
  productVariantsBulkUpdate(productId:$pid, variants:$v){ userErrors{ field message } } }"""


def client():
    dotenv = sct.load_dotenv()
    store = sct.credential(dotenv, "SHOPIFY_STORE_DOMAIN")
    version = sct.credential(dotenv, "SHOPIFY_API_VERSION") or "2024-10"
    try:
        socket.getaddrinfo(store, 443)
    except OSError:
        sct.pin_host(store, "23.227.38.74")
    return sct.Shopify(store, sop.mint_token(store, dotenv) or sct.credential(dotenv, "SHOPIFY_ADMIN_ACCESS_TOKEN"), version)


def call(c, q, v=None):
    for i in range(5):
        try:
            return c.call(q, v)
        except Exception as e:
            if i == 4:
                raise
            time.sleep(2 * (i + 1))


def to_grams(w):
    return {"GRAMS": 1, "KILOGRAMS": 1000, "OUNCES": 28.3495, "POUNDS": 453.592}[w["unit"]] * w["value"]


def all_variants(c):
    out, after = [], None
    while True:
        r = call(c, QUERY, {"after": after})["productVariants"]
        out += r["nodes"]
        if not r["pageInfo"]["hasNextPage"]:
            return out
        after = r["pageInfo"]["endCursor"]


def push(c, by_product, grams_for, rollback_path, saved):
    done = failed = 0
    for n, (pid, vs) in enumerate(by_product.items(), 1):
        payload = [{"id": v["id"], "inventoryItem": {"measurement": {"weight": {"value": grams_for(v), "unit": "GRAMS"}}}} for v in vs]
        res = call(c, UPDATE, {"pid": pid, "v": payload})["productVariantsBulkUpdate"]
        if res["userErrors"]:
            failed += 1
            print("  error", pid, res["userErrors"], flush=True)
        else:
            done += len(vs)
        if n % 100 == 0:
            print("  %d/%d products, %d variants" % (n, len(by_product), done), flush=True)
    return done, failed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", metavar="ROLLBACK")
    args = ap.parse_args()
    c = client()

    if args.revert:
        saved = json.load(open(args.revert))["variants"]
        by = {}
        for vid, s in saved.items():
            by.setdefault(s["product"], []).append({"id": vid, "g": s["grams"]})
        print("Restore %d variants in %d products" % (len(saved), len(by)))
        if not args.apply:
            print("Dry run -- re-run with --apply."); return
        done, failed = push(c, by, lambda v: v["g"], None, None)
        print("Restored %d variants, %d products failed" % (done, failed)); return

    vs = all_variants(c)
    todo = [v for v in vs if round(to_grams(v["inventoryItem"]["measurement"]["weight"])) != GRAMS]
    print("variants: %d | already %d g: %d | to set: %d" % (len(vs), GRAMS, len(vs) - len(todo), len(todo)))
    before = {}
    for v in todo:
        g = round(to_grams(v["inventoryItem"]["measurement"]["weight"]))
        before[g] = before.get(g, 0) + 1
    print("current weights of those (g: count):", dict(sorted(before.items(), key=lambda x: -x[1])[:10]))
    if not args.apply:
        print("Dry run -- re-run with --apply."); return
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    rb = os.path.join(HERE, "shipping-weights-rollback-%s.json" % stamp)
    json.dump({"created": stamp, "standard_grams": GRAMS,
               "variants": {v["id"]: {"product": v["product"]["id"], "grams": round(to_grams(v["inventoryItem"]["measurement"]["weight"]))} for v in todo}},
              open(rb, "w"), indent=0)
    print("rollback saved:", rb, flush=True)
    by = {}
    for v in todo:
        by.setdefault(v["product"]["id"], []).append(v)
    done, failed = push(c, by, lambda v: GRAMS, rb, None)
    print("DONE: %d variants set, %d products failed" % (done, failed))
    print("Undo with: python3 scripts/set-shipping-weights.py --revert %s --apply" % rb)


if __name__ == "__main__":
    main()
