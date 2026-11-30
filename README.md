# iBands

## Catalog release checks

### First release

The redesigned catalog uses server-rendered GET navigation at the existing URLs. Public product cards have no stock label or availability filter. Legacy `in_stock` query parameters have no effect and are omitted from generated URLs. Variant availability and pricing remain visible on product pages and are validated in the cart and checkout.

Keep `CATALOG_COMPATIBILITY_ROOTS` empty until the catalog owner verifies the device, size, inventory and price-delta data for the families to be enabled. Enter the verified root IDs as a comma-separated list. Keep `CATALOG_INDEXABLE_ALL_PATHS` empty until the existing organic landing pages are confirmed. Enter the approved category paths as a comma-separated list.

The release checks cover publication and staff previews, category placements and counts, search and suggestion relevance, canonical URLs, pricing and promotions, private session state, and the complete journey with JavaScript disabled. Before rollout, judge at least 40 real catalog searches. Require an accepted result in the top three for at least 90% of positive searches, exact SKU matches first, and all generation and model-suffix exclusions to pass.

### Verification and budgets

Use an isolated PostgreSQL development or test database with external integrations mocked. Run the application suite and browser checks:

```sh
python manage.py test customer store userauths ibands_site
python -m pip install -r requirements-browser.txt
python -m playwright install chromium webkit firefox
CATALOG_TEST_BROWSERS=chromium,webkit,firefox python manage.py test store.catalog_browser_checks
```

| Request | SQL guest / established | p95 | App-issued Redis commands |
| --- | --- | --- | --- |
| Full shop page or history restoration | 10 / 14 | 250 ms | 2 warm / 5 cold |
| Catalog fragment | 8 / 11 | 200 ms | 0 |
| Suggestion JSON | 3 | 100 ms | 0 |

Allow one additional query for category editorial content and two for enabled compatibility counts. Keep uncompressed fragments within 96 KiB and suggestion JSON within 4 KiB. Rehearse traffic on representative staging data at 10 requests per second for five minutes. Include signed-in and guest sessions, broad and exact searches, combinations, deep pages, cold cache and Redis failure. Check Upstash metering separately from app-issued commands. Verify the published assets and real iPhone Safari.

### Schema and rollout

1. Check current production catalog prices in a read-only transaction. Development can contain placeholder prices. Have the catalog owner review any missing or nonpositive live prices before enabling the catalog. Also verify sale flags, promotions, SKU and stock coverage, and redirects needed to preserve organic URLs. Rehearse payment and delivery in staging with test credentials.
2. Push a release branch for verification. If `main` can trigger deployment, keep it on the running revision until the schema and assets are ready. From the release revision, review the migration plan and apply schema before starting new workers. Rehearse the lock window on a representative copy, make a restorable backup, and schedule a low-traffic window. The commands below are for the authorized production release.

   ```sh
   ENVIRONMENT=prod python manage.py showmigrations store customer
   ENVIRONMENT=prod python manage.py migrate --plan
   ENVIRONMENT=prod python manage.py migrate store 0071_catalog_search_tokens --noinput
   ENVIRONMENT=prod python manage.py migrate customer 0017_wishlist_unique_owners --noinput
   ENVIRONMENT=prod python manage.py migrate store 0072_catalog_sku_indexes --noinput
   ```

   These commands also apply any pending prerequisites, including the pickup migrations. Review them in the plan. `store.0071` backfills both stored vectors with one exclusive-lock table rewrite. `customer.0017` keeps the oldest wishlist row per owner and product and adds uniqueness constraints. Both use a 2-second lock timeout and a 30-second statement timeout. If either aborts, confirm the migration record and resolve contention before retrying. `store.0072` builds three indexes concurrently with a 60-second statement timeout. Confirm all three are valid. If the migration is unapplied after a partial build, inspect and remove its partial indexes concurrently before retrying. If any environment already applied an earlier draft of `0071`, compare the stored column expressions with the release definition and reconcile any drift before rollout.
3. Publish assets from the release revision with `ENVIRONMENT=prod python manage.py collectstatic --noinput`. Preserve the existing asset keys for old workers and rollback by running without `--clear`. Verify the public URLs for `catalog-v1.css`, `catalog-v1.js`, `htmx-4.0.2.min.js`, `styles-v2.css`, `function-v2.js`, and `sku_price_stock-v2.js`. Deploy workers with the matching templates and scripts. Start with `CATALOG_ROUTES` empty and `CATALOG_ENHANCED=False` and smoke-test the legacy paths, cart, and wishlist. Shoppers with an older page open may need to reload before changing their cart or wishlist.
4. Enroll `CATALOG_ROUTES=shop` first and verify server-rendered navigation. Next enable `CATALOG_ENHANCED=True` and verify keyboard, history, Redis usage, and live error rates. Add `sale` and then `category,category_all_sub` only after the previous phase passes. Observe each phase for at least 24 hours. Keep the legacy endpoint and handlers until its traffic shows they are unused. Follow the repository [static publishing](.cursor/rules/collectstatic.mdc) rules and add the [staff update](.cursor/rules/whats-new.mdc) when the change is live.

Roll back immediately for account exposure, incorrect prices, private products becoming public, or broken navigation. Turn off HTMX and suggestions with `CATALOG_ENHANCED=False`. The requested URL continues through server rendering. To roll a route back to its legacy listing, remove its entry from `CATALOG_ROUTES`. Reload workers and verify the affected URL and cart and wishlist writes. Keep the wishlist and cart ownership changes, the corresponding assets, and the additive schema in place. Use a code rollback build that retains ownership and POST protections.

Old anonymous wishlist rows are retained for recovery. Their former cart identifiers cannot establish ownership, so the release only claims server-issued guest wishlist IDs at sign-in. Existing account-owned wishlists are preserved.
