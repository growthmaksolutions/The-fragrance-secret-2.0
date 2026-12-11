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
    python3 scripts/scope-welcome-offer.py --mark christmas-offer            # dry run
    python3 scripts/scope-welcome-offer.py --mark christmas-offer --apply

--mark is the tag that keeps a product out of WELCOME10 (default: the
National Day tag, which is what this was first written for). When the offer
collection is itself an automated "tag is <mark>" collection, the one tag
both lists a product on the offer page and keeps the code off it, so the two
cannot drift apart -- and the exclusion can be set up before any product is
tagged (--allow-unmarked), because a product joins it the moment it is tagged.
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
MARK = "uae-national-day-offer"   # overridden by --mark
ELIGIBLE_HANDLE = "welcome-offer-eligible"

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
    ap.add_argument("--mark", default=MARK, help="tag that excludes a product from the code")
    ap.add_argument("--allow-unmarked", action="store_true",
                    help="set up the exclusion even though no product carries the tag yet")
    args = ap.parse_args()
    mark = args.mark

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
    marked = client.call(MARKED, {"q": "tag:'%s'" % mark})["productsCount"]["count"]
    print("%s now: %s" % (CODE, disc["summary"]))
    print("store products: %d | tagged %r: %d | expected eligible: %d" % (total, mark, marked, total - marked))
    if marked == 0 and not args.allow_unmarked:
        sys.exit("No product carries %r yet. Tag the offer products first, or pass --allow-unmarked." % mark)

    coll = client.call(FIND_COLLECTION, {"h": ELIGIBLE_HANDLE})["collectionByHandle"]
    want_rule = {"column": "TAG", "relation": "NOT_EQUALS", "condition": mark}
    stale = False
    if coll:
        rules = (coll.get("ruleSet") or {}).get("rules") or []
        stale = rules != [want_rule]
        print("eligible collection exists: %s (%d products)%s" % (coll["title"], coll["productsCount"]["count"],
              " -- rule will change to: tag is not %r" % mark if stale else ""))
    else:
        print("will create hidden collection %r: tag is not %r" % (ELIGIBLE_HANDLE, mark))
    if not args.apply:
        print("\nDry run — re-run with --apply.")
        return

    title = "Welcome offer eligible (excludes products tagged %s)" % mark
    desc = ("<p>Internal. Every product except those tagged %s, so WELCOME10 can apply to it. "
            "Not published to the storefront.</p>" % mark)
    if not coll:
        res = client.call(CREATE_COLLECTION, {"input": {
            "title": title, "handle": ELIGIBLE_HANDLE, "descriptionHtml": desc,
            "ruleSet": {"appliedDisjunctively": False, "rules": [want_rule]}}})["collectionCreate"]
        if res["userErrors"]:
            sys.exit("collection create failed: %s" % json.dumps(res["userErrors"]))
        print("created %s" % res["collection"]["handle"])
    elif stale:
        res = client.call("""mutation($input: CollectionInput!){ collectionUpdate(input:$input){
          collection{ id } userErrors{ field message } } }""", {"input": {
            "id": coll["id"], "title": title, "descriptionHtml": desc,
            "ruleSet": {"appliedDisjunctively": False, "rules": [want_rule]}}})["collectionUpdate"]
        if res["userErrors"]:
            sys.exit("collection update failed: %s" % json.dumps(res["userErrors"]))
        print("updated %s to: tag is not %r" % (ELIGIBLE_HANDLE, mark))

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
