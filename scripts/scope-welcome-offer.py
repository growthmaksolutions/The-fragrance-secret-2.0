#!/usr/bin/env python3
"""Keep WELCOME10 off one collection's products, and put it back afterwards.

A discount code in Shopify can apply to all products, or to chosen products
or collections. It cannot exclude a collection. So the exclusion is built the
other way round:

  1. every product in the excluded collection carries a marker tag
     (set-offer-prices.py --retag <handle> --mark <tag> does this, and must be
     re-run when products are added to that collection);
  2. a hidden automated collection holds every product WITHOUT that tag;
  3. the code applies to that collection only.

Side effects, both inherent to Shopify rather than this script:
  · The code's AED 150 minimum then counts only eligible items. A first order
    of AED 200 that is AED 120 of offer products does not qualify.
  · The discount becomes a product discount spread across the eligible items,
    rather than an amount off the whole order. The shopper sees the same
    AED 10 off.

Usage
    python3 scripts/scope-welcome-offer.py                 # dry run
    python3 scripts/scope-welcome-offer.py --apply
    python3 scripts/scope-welcome-offer.py --revert <rollback.json> [--apply]

--revert sets the code back to exactly the products it applied to before. The
hidden collection is left in place: it is unpublished, harmless, and saves
rebuilding it for the next offer.
"""

import argparse, datetime, importlib.util, json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sop", os.path.join(HERE, "set-offer-prices.py"))
sop = importlib.util.module_from_spec(spec); spec.loader.exec_module(sop)
sct = sop.sct

CODE = "WELCOME10"
MARK = "uae-national-day-offer"
ELIGIBLE_HANDLE = "welcome-offer-eligible"
ELIGIBLE_TITLE = "Welcome offer eligible (excludes National Day offer)"

FIND_COLLECTION = """query($h:String!){ collectionByHandle(handle:$h){ id title productsCount{count}
  ruleSet{ rules{ column relation condition } } } }"""
CREATE_COLLECTION = """mutation($input: CollectionInput!){ collectionCreate(input:$input){
  collection{ id handle } userErrors{ field message } } }"""
TOTAL = """{ productsCount { count } }"""
MARKED = """query($q:String!){ productsCount(query:$q){ count } }"""
DISCOUNT = """query($c:String!){ codeDiscountNodeByCode(code:$c){ id codeDiscount{ ... on DiscountCodeBasic {
  title summary customerGets{ value{ __typename ... on DiscountAmount{ amount{ amount } appliesOnEachItem }
                                    ... on DiscountPercentage{ percentage } }
    items{ __typename ... on AllDiscountItems{ allItems }
           ... on DiscountCollections{ collections(first:50){ nodes{ id handle } } }
           ... on DiscountProducts{ products(first:250){ nodes{ id } } productVariants(first:250){ nodes{ id } } } } } } } } }"""
UPDATE = """mutation($id:ID!, $d: DiscountCodeBasicInput!){ discountCodeBasicUpdate(id:$id, basicCodeDiscount:$d){
  codeDiscountNode{ id } userErrors{ field message code } } }"""


def value_input(v):
    if v["__typename"] == "DiscountAmount":
        return {"discountAmount": {"amount": v["amount"]["amount"], "appliesOnEachItem": v["appliesOnEachItem"]}}
    return {"percentage": v["percentage"]}


def items_input(items):
    t = items["__typename"]
    if t == "AllDiscountItems":
        return {"all": True}
    if t == "DiscountCollections":
        return {"collections": {"add": [n["id"] for n in items["collections"]["nodes"]]}}
    return {"products": {"productsToAdd": [n["id"] for n in items["products"]["nodes"]],
                         "productVariantsToAdd": [n["id"] for n in items["productVariants"]["nodes"]]}}


def load_discount(client):
    node = client.call(DISCOUNT, {"c": CODE})["codeDiscountNodeByCode"]
    if not node:
        sys.exit("No discount with code %s" % CODE)
    return node["id"], node["codeDiscount"]


def update(client, did, d):
    res = client.call(UPDATE, {"id": did, "d": d})["discountCodeBasicUpdate"]
    if res["userErrors"]:
        sys.exit("discount update failed: %s" % json.dumps(res["userErrors"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", metavar="ROLLBACK")
    args = ap.parse_args()

    dotenv = sct.load_dotenv()
    store = sct.credential(dotenv, "SHOPIFY_STORE_DOMAIN")
    version = sct.credential(dotenv, "SHOPIFY_API_VERSION") or "2024-10"
    try:
        import socket; socket.getaddrinfo(store, 443)
    except OSError:
        sct.pin_host(store, "23.227.38.74")
    token = sop.mint_token(store, dotenv) or sct.credential(dotenv, "SHOPIFY_ADMIN_ACCESS_TOKEN")
    client = sct.Shopify(store, token, version)

    did, disc = load_discount(client)

    if args.revert:
        saved = json.load(open(args.revert))
        print("Restore %s to: %s" % (CODE, saved["items_before"]["__typename"]))
        if args.apply:
            update(client, did, {"customerGets": {"value": value_input(saved["value_before"]),
                                                  "items": items_input(saved["items_before"])}})
            print("Restored. Now: %s" % load_discount(client)[1]["summary"])
        else:
            print("Dry run — re-run with --apply.")
        return

    total = client.call(TOTAL)["productsCount"]["count"]
    marked = client.call(MARKED, {"q": "tag:'%s'" % MARK})["productsCount"]["count"]
    print("%s now: %s" % (CODE, disc["summary"]))
    print("store products: %d | tagged %r: %d | expected eligible: %d" % (total, MARK, marked, total - marked))
    if marked == 0:
        sys.exit("No product carries %r yet. Run set-offer-prices.py --retag ... --mark %s --apply first." % (MARK, MARK))

    coll = client.call(FIND_COLLECTION, {"h": ELIGIBLE_HANDLE})["collectionByHandle"]
    if coll:
        print("eligible collection exists: %s (%d products)" % (coll["title"], coll["productsCount"]["count"]))
    else:
        print("will create hidden collection %r: tag is not %r" % (ELIGIBLE_HANDLE, MARK))
    if not args.apply:
        print("\nDry run — re-run with --apply.")
        return

    if not coll:
        res = client.call(CREATE_COLLECTION, {"input": {
            "title": ELIGIBLE_TITLE, "handle": ELIGIBLE_HANDLE,
            "descriptionHtml": "<p>Internal. Every product except the National Day offer, so WELCOME10 "
                               "can apply to it. Not published to the storefront.</p>",
            "ruleSet": {"appliedDisjunctively": False,
                        "rules": [{"column": "TAG", "relation": "NOT_EQUALS", "condition": MARK}]}}})["collectionCreate"]
        if res["userErrors"]:
            sys.exit("collection create failed: %s" % json.dumps(res["userErrors"]))
        print("created %s" % res["collection"]["handle"])

    # Automated collections fill in the background. Wait until the count
    # settles so the discount is not pointed at a half-built collection.
    last = -1
    for _ in range(30):
        coll = client.call(FIND_COLLECTION, {"h": ELIGIBLE_HANDLE})["collectionByHandle"]
        n = coll["productsCount"]["count"]
        if n == last and n > 0:
            break
        last = n
        time.sleep(4)
    print("eligible collection: %d products" % n)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    rb = os.path.join(HERE, "welcome-scope-rollback-%s.json" % stamp)
    json.dump({"code": CODE, "discount_id": did, "summary_before": disc["summary"],
               "value_before": disc["customerGets"]["value"], "items_before": disc["customerGets"]["items"],
               "eligible_collection": coll["id"]}, open(rb, "w"), indent=1)

    update(client, did, {"customerGets": {"value": value_input(disc["customerGets"]["value"]),
                                          "items": {"collections": {"add": [coll["id"]]}}}})
    print("\n%s now: %s" % (CODE, load_discount(client)[1]["summary"]))
    print("Rollback: %s" % rb)
    print("Undo with:\n  python3 scripts/scope-welcome-offer.py --revert %s --apply" % rb)


if __name__ == "__main__":
    main()
