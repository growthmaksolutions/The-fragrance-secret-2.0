#!/usr/bin/env python3
"""Put a list of products on offer, and take them off again.

An offer price in Shopify is not a separate field. Price lives on the variant
and is the same number everywhere — the offer page, the grid, search, the
cart. So "offer price" means moving two numbers:

    Compare-at price  <-  what the product costs normally
    Price             <-  what it costs during the offer

The theme reads exactly that: a variant whose compare-at is above its price
renders the original struck through, the new price beside it and a Save %
badge, on every surface the product appears.

── Two ways to say what the offer is ────────────────────────────────────

    handle,offer_price          handle,discount_percent
    9fm-edp-100ml,75            maryam-oil,20
                                dove-oil-ib,20

offer_price sets one exact price, so the product must have ONE variant.

discount_percent works on any product and is the one to use for the oils:
they carry four sizes at four different prices, and "20% off" prices each
size correctly where a single number cannot. Mixing both columns in one CSV
is fine — each row uses whichever cell is filled.

    python3 scripts/set-offer-prices.py offers.csv                  # dry run
    python3 scripts/set-offer-prices.py offers.csv --apply
    python3 scripts/set-offer-prices.py offers.csv --apply --tag sale
    python3 scripts/set-offer-prices.py offers.csv --apply --round 1

Nothing is written without --apply.

Products already priced -- by hand, in admin, or by an app -- can get their
offer-page chip tags without being priced again:

    python3 scripts/set-offer-prices.py --retag uae-national-day-offer          # dry run
    python3 scripts/set-offer-prices.py --retag uae-national-day-offer --apply

That reads each product's live price and compare-at and writes only the
disc-20 / disc-30 / disc-50 / disc-60 tags, adding and removing as depth requires.

--mark TAG also puts TAG on every product in the collection, and takes it
(and the disc-* tags) off any product that has left the collection. That is
how the offer collection is kept out of WELCOME10: the code applies to an
automated "tag is not <TAG>" collection (scripts/scope-welcome-offer.py).
Re-run whenever products are added to or removed from the offer:

    python3 scripts/set-offer-prices.py --retag christmas-perfume-offers \
        --mark christmas-offer --apply

--tag adds a tag as well, which is how a product joins an automatic
collection: Crazy Deals is tag EQUALS sale, so --tag sale puts the product on
that page in the same pass that prices it.

--round snaps percentage results to whole dirhams (--round 1) or to .99
endings (--round 0.99). The default is exact, which can leave prices like
AED 63.20.

── Ending the offer ─────────────────────────────────────────────────────

Every applied run writes scripts/offer-rollback-<timestamp>.json holding each
variant's price, compare-at and tags exactly as they were. Giving that file
back puts them there again:

    python3 scripts/set-offer-prices.py --revert scripts/offer-rollback-<t>.json
    python3 scripts/set-offer-prices.py --revert scripts/offer-rollback-<t>.json --apply

This is the half that bulk pricing usually lacks. Marking 200 products down
takes one run; putting 200 products back without a record of what they cost
is guesswork, because by then the original price has BECOME the compare-at
price — and clearing the compare-at is exactly what ends the offer.

── What it refuses to do ────────────────────────────────────────────────

An offer at or above the current price, which is not an offer and would
render a struck-through number lower than the one beside it. A handle that
matches no product. An offer_price given for a product with several variants,
where "the price" is ambiguous — those are listed and skipped, with a note to
use discount_percent instead, rather than guessed at.

A product already marked down keeps its true original. If 9FM is AED 79 with
a compare-at of 100, a new offer of 75 shows "was 100", not "was 79" — the
first markdown must never become the second one's invented before-price.
"""

import argparse
import csv
import datetime
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "sct", os.path.join(HERE, "set-collection-templates.py"))
sct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sct)

GREEN, YELLOW, RED, DIM, RESET = sct.GREEN, sct.YELLOW, sct.RED, sct.DIM, sct.RESET

LOOKUP = """
query($handle: String!) {
  productByHandle(handle: $handle) {
    id title tags
    variants(first: 100) { nodes { id title price compareAtPrice } }
  }
}
"""

SET_PRICE = """
mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
    productVariants { id price compareAtPrice }
    userErrors { field message }
  }
}
"""

ADD_TAGS = """
mutation($id: ID!, $tags: [String!]!) {
  tagsAdd(id: $id, tags: $tags) { userErrors { field message } }
}
"""

SET_TAGS = """
mutation($input: ProductInput!) {
  productUpdate(input: $input) { product { id } userErrors { field message } }
}
"""


# 60 for the Christmas offer ("up to 60%"). A tier no product reaches tags
# nothing, so the list can carry every chip any offer page uses.
TIERS = (20, 30, 50, 60)


def tier_tags_for(cut):
    """Cumulative depth tags, so "20% off and above" includes the 50% items.

    Storefront filters read tags, options, price and vendor -- never the gap
    between price and compare-at -- so depth has to be written onto the product
    at the moment it is priced. The offer page's chips link to
    /collections/<handle>/<tag>, Shopify's native tag route, which needs no
    Search & Discovery setup.
    """
    cut = round(cut, 2)
    return ["disc-%d" % t for t in TIERS if cut >= t]


def retier(tags, wanted):
    """The product's tags with its disc-* tags replaced by `wanted`.

    Stale depth tags come off as well as new ones going on: a product re-priced
    from 50% to 30% must leave the "50% Off" chip, not stay listed under it.
    Every other tag is left exactly where it was."""
    tier_names = {"disc-%d" % t for t in TIERS}
    return [t for t in tags if t not in tier_names] + list(wanted)


def money(value):
    return "%.2f" % float(value)


def snap(value, step):
    """Round a percentage result to a tidy shelf price."""
    if not step:
        return round(value, 2)
    if abs(step - 0.99) < 1e-9:          # .99 endings: 63.20 -> 62.99
        return max(0.99, float(int(value)) - 0.01 if value % 1 < 0.99 else int(value) + 0.99)
    return round(round(value / step) * step, 2)


def read_csv(path):
    """Rows of (handle, offer_price|None, percent|None)."""
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        cols = {c.lower().strip(): c for c in (reader.fieldnames or [])}
        if "handle" not in cols:
            sys.exit("%sCSV needs a 'handle' column. Found: %s%s"
                     % (RED, reader.fieldnames, RESET))
        pct_col = next((cols[c] for c in cols if "percent" in c or c in ("pct", "discount")), None)
        price_col = next((cols[c] for c in cols
                          if "price" in c and cols[c] != pct_col), None)
        if not pct_col and not price_col:
            sys.exit("%sCSV needs an 'offer_price' or 'discount_percent' column.%s"
                     % (RED, RESET))
        for row in reader:
            handle = (row[cols["handle"]] or "").strip()
            if not handle:
                continue
            raw_pct = (row.get(pct_col) or "").strip() if pct_col else ""
            raw_price = (row.get(price_col) or "").strip() if price_col else ""
            if not raw_pct and not raw_price:
                continue
            rows.append((handle, raw_price or None, raw_pct or None))
    return rows


def original_of(variant):
    """What the variant normally costs, honouring an existing markdown."""
    price = float(variant["price"])
    was = variant.get("compareAtPrice")
    return float(was) if was and float(was) > price else price


def plan_offer(client, rows, step):
    """What each product would become. Nothing is written here."""
    changes, skips = [], []
    for handle, raw_price, raw_pct in rows:
        try:
            offer = float(raw_price) if raw_price else None
            pct = float(raw_pct) if raw_pct else None
        except ValueError:
            skips.append((handle, "price/percent is not a number"))
            continue
        if pct is not None and not 0 < pct < 100:
            skips.append((handle, "discount %g%% is not between 0 and 100" % pct))
            continue

        data = client.call(LOOKUP, {"handle": handle})
        product = data.get("productByHandle")
        if not product:
            skips.append((handle, "no product with this handle"))
            continue

        variants = product["variants"]["nodes"]
        if pct is None and len(variants) != 1:
            skips.append((handle, "%d variants — use discount_percent, not offer_price"
                          % len(variants)))
            continue

        planned, refused = [], None
        for variant in variants:
            current = float(variant["price"])
            original = original_of(variant)
            target = snap(original * (1 - pct / 100.0), step) if pct is not None else offer
            if target >= current:
                refused = ("offer %s is not below the current %s%s"
                           % (money(target), money(current),
                              " (%s)" % variant["title"] if len(variants) > 1 else ""))
                break
            planned.append({
                "variant_id": variant["id"],
                "title": variant["title"],
                "before": {"price": money(current),
                           "compare_at": money(variant["compareAtPrice"])
                           if variant.get("compareAtPrice") else None},
                "after": {"price": money(target), "compare_at": money(original)},
            })
        if refused:
            skips.append((handle, refused))
            continue

        first = planned[0]
        # The shallowest variant decides the tier. A product whose 100g is 50%
        # off but whose 1Kg is 20% off must not appear under "50% Off", or the
        # chip sends shoppers to a page that does not deliver what it promised.
        cuts = []
        for v in planned:
            was = float(v["after"]["compare_at"])
            if was:
                cuts.append((was - float(v["after"]["price"])) / was * 100)
        shallowest = min(cuts) if cuts else 0
        changes.append({
            "tier_tags": tier_tags_for(shallowest),
            "handle": handle,
            "title": product["title"],
            "product_id": product["id"],
            "tags_before": product["tags"],
            "variants": planned,
            "cut": round(shallowest),
        })
    return changes, skips


def write_variants(client, change, key):
    """Push either the 'after' or the 'before' side of a planned change."""
    return client.call(SET_PRICE, {
        "productId": change["product_id"],
        "variants": [{"id": v["variant_id"],
                      "price": v[key]["price"],
                      "compareAtPrice": v[key]["compare_at"]} for v in change["variants"]],
    })["productVariantsBulkUpdate"]


def apply_changes(client, changes, tag, tier_tags):
    done = 0
    for change in changes:
        result = write_variants(client, change, "after")
        if result["userErrors"]:
            print("  %s%s: %s%s" % (RED, change["handle"],
                                    json.dumps(result["userErrors"]), RESET))
            continue
        if tier_tags:
            tags = retier(change["tags_before"], change["tier_tags"])
            if tag and tag not in tags:
                tags.append(tag)
            if sorted(tags) != sorted(change["tags_before"]):
                client.call(SET_TAGS, {"input": {"id": change["product_id"], "tags": tags}})
        elif tag and tag not in change["tags_before"]:
            client.call(ADD_TAGS, {"id": change["product_id"], "tags": [tag]})
        done += 1
    return done


def revert(client, path, apply):
    with open(path, encoding="utf-8") as handle:
        saved = json.load(handle)
    changes = saved["changes"]
    if saved.get("kind") == "retag":
        print("Restoring tags on %d products from %s\n" % (len(changes), os.path.basename(path)))
        for change in changes:
            print("  %-44s %s" % (change["title"][:44], ", ".join(change["tier_tags"]) or "-"))
            if apply:
                client.call(SET_TAGS, {"input": {"id": change["product_id"],
                                                 "tags": change["tags_before"]}})
        print("\n%s%s%s" % ((GREEN, "Restored.", RESET) if apply
                             else (YELLOW, "Dry run — nothing was written. Re-run with --apply.", RESET)))
        return
    print("Restoring %d products from %s\n" % (len(changes), os.path.basename(path)))
    for change in changes:
        first = change["variants"][0]
        print("  %-44s %8s -> %-8s%s" % (change["title"][:44],
                                         first["after"]["price"], first["before"]["price"],
                                         "" if len(change["variants"]) == 1
                                         else "  (+%d more sizes)" % (len(change["variants"]) - 1)))
        if not apply:
            continue
        write_variants(client, change, "before")
        # Tags go back exactly as they were, so a tag the offer added is
        # removed and one the product already had is kept.
        client.call(SET_TAGS, {"input": {"id": change["product_id"],
                                         "tags": change["tags_before"]}})
    if apply:
        print("\n%sRestored.%s" % (GREEN, RESET))
    else:
        print("\n%sDry run — nothing was written. Re-run with --apply.%s" % (YELLOW, RESET))


COLLECTION_PRODUCTS = """
query($handle: String!, $after: String) {
  collectionByHandle(handle: $handle) {
    products(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { id title handle tags
              variants(first: 100) { nodes { price compareAtPrice } } }
    }
  }
}
"""


MARKED_PRODUCTS = """query($q:String!, $after:String){ products(first:100, after:$after, query:$q){
  pageInfo{ hasNextPage endCursor } nodes{ id title handle tags } } }"""


def retag_collection(client, handle, apply, mark=None):
    """Tag every product in a collection by the depth it is ALREADY marked down.

    --tier-tags works out depth from the price it is about to write, so it only
    helps in the same run that does the pricing. Once prices have been set some
    other way -- by hand, in bulk in admin, by an app -- this reads the live
    price and compare-at instead and writes nothing but tags.

    Same rule as a priced run: the shallowest size decides. A variant with no
    markdown at all counts as 0%, so a product discounted in one size and full
    price in another stays out of every chip rather than over-promising."""
    products, after = [], None
    while True:
        data = client.call(COLLECTION_PRODUCTS, {"handle": handle, "after": after})
        coll = data.get("collectionByHandle")
        if not coll:
            sys.exit("No collection with handle %r" % handle)
        page = coll["products"]
        products += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]

    changes, counts = [], {t: 0 for t in TIERS}
    # counts also carries "mark" when --mark is given
    for p in products:
        cuts = []
        for v in p["variants"]["nodes"]:
            price = float(v["price"] or 0)
            was = float(v["compareAtPrice"] or 0)
            cuts.append((was - price) / was * 100 if was > price > 0 else 0)
        shallowest = min(cuts) if cuts else 0
        wanted = tier_tags_for(shallowest)
        for t in TIERS:
            if "disc-%d" % t in wanted:
                counts[t] += 1
        if mark and mark not in p["tags"]:
            counts["mark"] = counts.get("mark", 0) + 1
        new_tags = retier(p["tags"], wanted)
        # --mark: a membership tag on every product in the collection, whatever
        # its depth. A manual collection cannot be excluded from a discount, but
        # a tag can -- an automated "tag is not <mark>" collection is
        # everything except this one. Products added to the collection later
        # need this run again to pick it up.
        if mark and mark not in new_tags:
            new_tags.append(mark)
        if sorted(new_tags) != sorted(p["tags"]):
            changes.append({"product_id": p["id"], "title": p["title"], "handle": p["handle"],
                            "tags_before": p["tags"], "tags_after": new_tags,
                            "tier_tags": wanted, "cut": round(shallowest)})

    # The other direction: a product taken out of the collection still carries
    # the mark (and its depth tags), so it would stay excluded from WELCOME10
    # with no offer price to show for it. Anything marked but no longer in the
    # collection loses both.
    left = 0
    if mark:
        in_coll = {p["id"] for p in products}
        after = None
        while True:
            data = client.call(MARKED_PRODUCTS, {"q": "tag:'%s'" % mark, "after": after})["products"]
            for p in data["nodes"]:
                if p["id"] in in_coll:
                    continue
                new_tags = [t for t in retier(p["tags"], []) if t != mark]
                left += 1
                changes.append({"product_id": p["id"], "title": p["title"], "handle": p["handle"],
                                "tags_before": p["tags"], "tags_after": new_tags,
                                "tier_tags": [], "cut": 0, "left_offer": True})
            if not data["pageInfo"]["hasNextPage"]:
                break
            after = data["pageInfo"]["endCursor"]

    print("%s — %d products, %s\n" % (handle, len(products),
          (GREEN + "APPLY" + RESET) if apply else (YELLOW + "dry run" + RESET)))
    for c in changes[:15]:
        print("  %-48s -%2d%%  %s" % (c["title"][:48], c["cut"], ", ".join(c["tier_tags"] + ([mark] if mark else [])) or "(tier tags removed)"))
    if len(changes) > 15:
        print("  %s… and %d more%s" % (DIM, len(changes) - 15, RESET))
    print()
    for t in TIERS:
        print("%4d products belong under disc-%d" % (counts[t], t))
    if mark:
        print("%4d products need the %r tag added" % (counts.get("mark", 0), mark))
        print("%4d products left the collection and lose %r" % (left, mark))
    print("%4d products need their tags changed" % len(changes))

    if not apply:
        print("\n%sDry run — nothing was written. Re-run with --apply.%s" % (YELLOW, RESET))
        return
    if not changes:
        print("\nNothing to do.")
        return

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    rollback = os.path.join(HERE, "offer-retag-rollback-%s.json" % stamp)
    with open(rollback, "w", encoding="utf-8") as fh:
        json.dump({"created": stamp, "kind": "retag", "collection": handle,
                   "changes": changes}, fh, indent=1)
    failed = 0
    for c in changes:
        res = client.call(SET_TAGS, {"input": {"id": c["product_id"], "tags": c["tags_after"]}})
        errs = (res.get("productUpdate") or {}).get("userErrors") or []
        if errs:
            failed += 1
            print("  %s%s: %s%s" % (RED, c["handle"], json.dumps(errs), RESET))
    print("\n%sTagged %d products.%s" % (GREEN, len(changes) - failed, RESET))
    print("Rollback written to %s" % rollback)
    print("Undo with:\n  python3 scripts/set-offer-prices.py --revert %s --apply" % rollback)


def mint_token(store, dotenv):
    """A fresh Admin API token from the app's client credentials, or None."""
    import urllib.request
    cid = sct.credential(dotenv, "SHOPIFY_CLIENT_ID")
    secret = sct.credential(dotenv, "SHOPIFY_CLIENT_SECRET")
    if not cid or not secret:
        return None
    body = json.dumps({"client_id": cid, "client_secret": secret,
                       "grant_type": "client_credentials"}).encode()
    req = urllib.request.Request("https://%s/admin/oauth/access_token" % store, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=sct.ssl_context()) as r:
            return json.loads(r.read()).get("access_token")
    except Exception as e:
        print("%s(could not mint a fresh token: %s — falling back to .env)%s" % (DIM, e, RESET))
        return None


def main():
    parser = argparse.ArgumentParser(
        description="Bulk offer pricing, with a rollback file so the offer can end.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", nargs="?", help="CSV of handle + offer_price or discount_percent")
    parser.add_argument("--revert", metavar="ROLLBACK", help="restore from a rollback file")
    parser.add_argument("--tag", help="also add this tag (e.g. sale, to join Crazy Deals)")
    parser.add_argument("--round", type=float, default=0, metavar="STEP", dest="step",
                        help="snap percentage results: 1 for whole dirhams, 0.99 for .99 endings")
    parser.add_argument("--tier-tags", action="store_true", dest="tier_tags",
                        help="also tag depth as disc-20/disc-30/disc-50/disc-60 for the offer page chips")
    parser.add_argument("--retag", metavar="COLLECTION",
                        help="tag products already on offer in this collection by their "
                             "current depth; writes tags only, never prices")
    parser.add_argument("--mark", metavar="TAG",
                        help="with --retag: also put this tag on every product in the collection")
    parser.add_argument("--apply", action="store_true",
                        help="write the changes (default is a dry run)")
    parser.add_argument("--token", help="Admin API token (defaults to .env)")
    args = parser.parse_args()

    dotenv = sct.load_dotenv()
    store = sct.credential(dotenv, "SHOPIFY_STORE_DOMAIN")
    version = sct.credential(dotenv, "SHOPIFY_API_VERSION") or "2024-10"
    if not store:
        sys.exit("No SHOPIFY_STORE_DOMAIN in .env")

    # The myshopify hostname has failed to resolve from this network more than
    # once. Pin it to Shopify's edge only when the lookup actually fails --
    # TLS still verifies the certificate against the real hostname.
    try:
        import socket
        socket.getaddrinfo(store, 443)
    except OSError:
        sct.pin_host(store, "23.227.38.74")

    # The stored access token expires after 24 hours and then fails as a 401
    # that reads like a permissions problem. With the app's client id and
    # secret in .env, a fresh one is minted for every run instead; the stored
    # token is only the fallback.
    token = args.token or mint_token(store, dotenv) or sct.credential(
        dotenv, "SHOPIFY_ADMIN_ACCESS_TOKEN", "SHOPIFY_ADMIN_TOKEN")
    if not token:
        sys.exit("No credentials found. Add SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET, "
                 "or SHOPIFY_ADMIN_ACCESS_TOKEN, to .env")

    client = sct.Shopify(store, token, version)

    if args.retag:
        retag_collection(client, args.retag, args.apply, args.mark)
        return

    if args.revert:
        revert(client, args.revert, args.apply)
        return
    if not args.csv:
        parser.error("give a CSV of handle + offer_price/discount_percent, "
                     "or --revert a rollback file")

    rows = read_csv(args.csv)
    print("%s — %d rows, %s\n" % (os.path.basename(args.csv), len(rows),
                                  (GREEN + "APPLY" + RESET) if args.apply
                                  else (YELLOW + "dry run" + RESET)))

    changes, skips = plan_offer(client, rows, args.step)

    for change in changes:
        sizes = "" if len(change["variants"]) == 1 \
            else "%s  (%d sizes)%s" % (DIM, len(change["variants"]), RESET)
        first = change["variants"][0]
        print("  %-42s %8s -> %-8s %s-%d%%%s %s"
              % (change["title"][:42], first["after"]["compare_at"],
                 first["after"]["price"], GREEN, change["cut"], RESET, sizes))
    for handle, why in skips:
        print("  %s%-42s skipped: %s%s" % (YELLOW, handle[:42], why, RESET))

    print("\n%d to price, %d skipped" % (len(changes), len(skips)))
    if args.tag:
        adding = sum(1 for c in changes if args.tag not in c["tags_before"])
        print("%d would also be tagged %r" % (adding, args.tag))
    if args.tier_tags:
        for t in TIERS:
            n = sum(1 for c in changes if ("disc-%d" % t) in c["tier_tags"])
            print("%4d would be tagged disc-%d" % (n, t))

    if not args.apply:
        print("\n%sDry run — nothing was written. Re-run with --apply.%s" % (YELLOW, RESET))
        return
    if not changes:
        print("\nNothing to do.")
        return

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    rollback = os.path.join(HERE, "offer-rollback-%s.json" % stamp)
    with open(rollback, "w", encoding="utf-8") as handle:
        json.dump({"created": stamp, "tag": args.tag, "changes": changes}, handle, indent=1)

    done = apply_changes(client, changes, args.tag, args.tier_tags)
    print("\n%sPriced %d products.%s" % (GREEN, done, RESET))
    print("Rollback written to %s" % rollback)
    print("End the offer with:\n  python3 scripts/set-offer-prices.py --revert %s --apply"
          % rollback)


if __name__ == "__main__":
    main()
