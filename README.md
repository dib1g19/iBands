# iBands

## Catalog

### Architecture

Shop, sale, category, and category `/all/` listings share the Django views in `store/catalog/` and the templates in `templates/store/catalog/`. The listing URLs serve full pages for ordinary GET requests and result fragments for HTMX requests. Search, filters, sorting, and pagination work through GET forms and links with JavaScript disabled. Autocomplete uses the scoped `/catalog/suggestions/` JSON endpoint, displays up to 10 suggestions on desktop and 7 on mobile, and lets shoppers submit their typed search from the dropdown.

Device and size facets use existing `ProductVariant` combinations. Each facet counts distinct products matching the listing, search, and other selected filters. A combined device and size selection must match one variant. Stock quantity does not affect compatibility. Public product cards have no stock label or availability filter, and old `in_stock` parameters are ignored. Variant availability and pricing remain visible on product pages and are validated in the cart and checkout.

Keep `CATALOG_INDEXABLE_ALL_PATHS` empty until the existing organic landing pages are confirmed. Enter the approved category paths as a comma-separated list.

The release checks cover publication and staff previews, category placements and counts, search and suggestion relevance, canonical URLs, pricing and promotions, private session state, and the complete journey with JavaScript disabled. When changing search relevance, judge at least 40 real catalog searches. Require an accepted result in the top three for at least 90% of positive searches, exact SKU matches first, and all generation and model-suffix exclusions to pass.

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

The listing SQL budgets allow two additional queries for device and size counts and one for category editorial content. Keep uncompressed fragments within 96 KiB and suggestion JSON within 4 KiB. Rehearse traffic on representative staging data at 10 requests per second for five minutes. Include signed-in and guest sessions, broad and exact searches, combinations, deep pages, cold cache and Redis failure. Check Upstash metering separately from app-issued commands. Verify the published assets and real iPhone Safari.

### Schema and rollout

1. For releases that affect pricing, publication, or purchasing, check current production catalog prices in a read-only transaction. Development can contain placeholder prices. Have the catalog owner review any missing or nonpositive live prices. Also verify sale flags, promotions, SKU and stock coverage, and redirects needed to preserve organic URLs. Rehearse payment and delivery in staging with test credentials.
2. Push a release branch for verification. If `main` can trigger deployment, keep it on the running revision until the schema and assets are ready. From the release revision, review the migration plan and apply schema before starting new workers. Rehearse the lock window on a representative copy, make a restorable backup, and schedule a low-traffic window. The production baseline already includes these migrations. Use the commands below for an environment that still needs them.

   ```sh
   ENVIRONMENT=prod python manage.py showmigrations store customer
   ENVIRONMENT=prod python manage.py migrate --plan
   ENVIRONMENT=prod python manage.py migrate store 0071_catalog_search_tokens --noinput
   ENVIRONMENT=prod python manage.py migrate customer 0017_wishlist_unique_owners --noinput
   ENVIRONMENT=prod python manage.py migrate store 0072_catalog_sku_indexes --noinput
   ```

   These commands also apply any pending prerequisites, including the pickup migrations. Review them in the plan. `store.0071` backfills both stored vectors with one exclusive-lock table rewrite. `customer.0017` keeps the oldest wishlist row per owner and product and adds uniqueness constraints. Both use a 2-second lock timeout and a 30-second statement timeout. If either aborts, confirm the migration record and resolve contention before retrying. `store.0072` builds three indexes concurrently with a 60-second statement timeout. Confirm all three are valid. If the migration is unapplied after a partial build, inspect and remove its partial indexes concurrently before retrying. If any environment already applied an earlier draft of `0071`, compare the stored column expressions with the release definition and reconcile any drift before rollout.
3. Verify the public catalog CSS, JavaScript, and vendored HTMX URLs before deploying. When a push changes static files, follow the [static publishing rules](.cursor/rules/collectstatic.mdc). Run collection without `--clear` to keep rollback assets available.
4. Push to `main` through the existing Render workflow. Verify all four listing scopes, including autocomplete, filtering, sorting, pagination, history, and ordinary GET navigation. Monitor errors and performance after deployment. For changes visible to staff or shoppers, follow the [staff update rule](.cursor/rules/whats-new.mdc).

For a storefront regression, redeploy the last verified Render revision. For the catalog cleanup, that revision is `70c464e`. Keep the applied migrations and published assets in place. After rollback, verify the listings and cart, wishlist, and checkout flows.

Old anonymous wishlist rows are retained for recovery. Their former cart identifiers cannot establish ownership, so the release only claims server-issued guest wishlist IDs at sign-in. Existing account-owned wishlists are preserved.
