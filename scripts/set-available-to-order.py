#!/usr/bin/env python3
"""Let sold-out sizes be ordered anyway, and undo it.

The theme shows "Available to order" on a size with no stock whose inventory
policy is CONTINUE (Continue selling when out of stock). This sets that policy
on sizes that are tracked, at or below zero, and currently refuse orders. It
changes nothing else: not stock figures, prices or tags.

    python3 scripts/set-available-to-order.py                      # dry run, every sold-out size
    python3 scripts/set-available-to-order.py --handles list.txt   # only these product handles
    python3 scripts/set-available-to-order.py --exclude skip.txt   # every one except these
    python3 scripts/set-available-to-order.py --list out.csv       # write the list for review
    ... --apply                                                    # write
    python3 scripts/set-available-to-order.py --revert <rollback.json> [--apply]

A size that comes back into stock simply reads "In stock" again. A size that
sells out later is NOT picked up until this is run again.
"""
import argparse, csv, datetime, importlib.util, json, os, socket, sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sop", os.path.join(HERE, "set-offer-prices.py"))
sop = importlib.util.module_from_spec(spec); spec.loader.exec_module(sop)
sct = sop.sct

SCAN = """query($after:String,$pub:ID!){ products(first:100, after:$after, query:"status:active"){
  pageInfo{ hasNextPage endCursor }
  nodes{ id title handle vendor publishedOnPublication(publicationId:$pub)
    variants(first:100){ nodes{ id title price inventoryQuantity inventoryPolicy inventoryItem{ tracked } } } } } }"""
SET = """mutation($p:ID!,$v:[ProductVariantsBulkInput!]!){ productVariantsBulkUpdate(productId:$p, variants:$v){
  productVariants{ id inventoryPolicy } userErrors{ field message } } }"""


def lines(path):
    with open(path, encoding="utf-8") as fh:
        return {l.strip() for l in fh if l.strip() and not l.startswith("#")}


def write(client, jobs, policy):
    done = 0
    for j in jobs:
        r = client.call(SET, {"p": j["product_id"], "v": [
            {"id": v["id"], "inventoryPolicy": policy} for v in j["variants"]]})["productVariantsBulkUpdate"]
        if r["userErrors"]:
            print("  FAIL %s: %s" % (j["handle"], json.dumps(r["userErrors"])))
        else:
            done += 1
    return done


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--handles"); ap.add_argument("--exclude"); ap.add_argument("--list")
    ap.add_argument("--revert"); ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    env = sct.load_dotenv(); store = sct.credential(env, "SHOPIFY_STORE_DOMAIN")
    try:
        socket.getaddrinfo(store, 443)
    except OSError:
        sct.pin_host(store, "23.227.38.74")
    token = sop.mint_token(store, env) or sct.credential(env, "SHOPIFY_ADMIN_ACCESS_TOKEN")
    client = sct.Shopify(store, token, sct.credential(env, "SHOPIFY_API_VERSION") or "2024-10")

    if a.revert:
        jobs = json.load(open(a.revert))["changes"]
        print("%d products back to refusing orders when out of stock" % len(jobs))
        print("restored %d" % write(client, jobs, "DENY") if a.apply else "Dry run. Re-run with --apply.")
        return

    pubs = client.call("{ publications(first:20){ nodes{ id name } } }")["publications"]["nodes"]
    pub = [p["id"] for p in pubs if p["name"] == "Online Store"][0]
    only = lines(a.handles) if a.handles else None
    skip = lines(a.exclude) if a.exclude else set()
    jobs, after, seen = [], None, set()
    while True:
        d = client.call(SCAN, {"after": after, "pub": pub})["products"]
        for p in d["nodes"]:
            seen.add(p["handle"])
            if not p["publishedOnPublication"] or p["handle"] in skip or (only is not None and p["handle"] not in only):
                continue
            vs = [v for v in p["variants"]["nodes"] if v["inventoryItem"]["tracked"]
                  and (v["inventoryQuantity"] or 0) <= 0 and v["inventoryPolicy"] == "DENY" and float(v["price"]) > 0]
            if vs:
                jobs.append({"product_id": p["id"], "handle": p["handle"], "title": p["title"],
                             "vendor": p["vendor"], "variants": vs})
        if not d["pageInfo"]["hasNextPage"]:
            break
        after = d["pageInfo"]["endCursor"]
    for h in sorted((only or set()) - seen):
        print("  no active product with handle %r" % h)
    print("%d products, %d sizes would become orderable" % (len(jobs), sum(len(j["variants"]) for j in jobs)))
    if a.list:
        with open(a.list, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh); w.writerow(["handle", "title", "brand", "sizes out of stock", "price AED"])
            for j in sorted(jobs, key=lambda j: (j["vendor"], j["title"])):
                w.writerow([j["handle"], j["title"], j["vendor"], len(j["variants"]), j["variants"][0]["price"]])
        print("list written: %s" % a.list)
    if not a.apply:
        print("Dry run. Re-run with --apply.")
        return
    rb = os.path.join(HERE, "available-to-order-rollback-%s.json" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    json.dump({"changes": jobs}, open(rb, "w"), indent=1)
    print("updated %d products. Undo: --revert %s --apply" % (write(client, jobs, "CONTINUE"), rb))


if __name__ == "__main__":
    main()
