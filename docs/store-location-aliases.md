# Store location aliases (Popular tab → provider regions)

_Added 2026-09-13. Code: `STORE_LOCATION_ALIASES` in `esim_access_api.py`.
Tests: `tests/test_store_location_aliases.py`._

## What it is

A small map from a **2-letter alias code** to a **provider region code**:

| Alias | Provider region | Provider name       | Plans (2026-09-13)                     |
|-------|-----------------|---------------------|----------------------------------------|
| `EU`  | `EU-31`         | Europe (31 areas)   | 10 GB / 20 GB / 50 GB, all 31 days     |

When `POST /api/v1/esim-access/packages/query` is called with
`locationCode` equal to an alias, the backend:

1. queries the provider with the **real region code** (`EU-31`),
2. filters and prices the packages exactly as for any other query
   (`_augment_package_list_response` + `_apply_sale_prices`),
3. **then** rewrites every package's `location` field to the alias (`EU`).

Every other code, the real region code included, is passed through unchanged.

## Why it exists

We wanted a regional plan (Europe, 31 areas) in the app's **Popular** tab
**without shipping a new app build**. The released iOS/Android apps (1.1.8)
cannot do that on their own:

- Every Popular row is opened as a **country** page
  (`/esim-store/<code>?name=…`, no `region=1`).
- The country page keeps only packages whose `location` is **exactly one code
  equal to the row's code** (`isSingleCountry` in the app's `src/lib/catalog.ts`).
  All EU-31 packages cover 31 countries, so a Popular row with code `EU-31`
  would open to an **empty plan list** (and show an "EU" text badge instead of
  a flag).
- The app has no over-the-air update channel (`expo-updates` is not installed),
  so fixing the app means a store release.

Relabelling `location` to the alias makes each package look single-location
to those builds, so the country page lists all the region's plans. The Regions
tab keeps querying `EU-31` and still shows the full 31-country coverage list.

## How the Popular row is set up

The Popular tab reads `featured_locations` (public endpoint
`GET /api/v1/featured-locations/public?serviceType=esim`). The alias needs one
row there:

| Field           | Value                |
|-----------------|----------------------|
| `code`          | `EU`                 |
| `name`          | `Europe (31 areas)`  |
| `service_type`  | `esim`               |
| `location_type` | `country` (default)  |
| `is_popular`    | `true`               |
| `enabled`       | `true`               |
| `sort_order`    | your choice          |

Add it from the admin panel: **Admin → Popular destinations → Add**, code
`EU`, display name `Europe (31 areas)`. The current admin screen only accepts
2-letter codes, which is why aliases are 2 letters.

**Order matters:** add the row only **after** this backend change is live.
Before that, the row opens an empty page on every installed app.

What customers see:

- The row shows the **EU flag**. The native app bundles an `eu` flag
  (`src/data/flagSvgs.ts`), and web maps `eu` to `european_union` (`Flag.web.tsx`).
- Tapping it lists the region's plans, priced exactly like the Regions tab.
- Checkout, loyalty and FIB payment work as for any country plan.

## Rules — do not break these

1. **Relabel after pricing.** `_apply_sale_prices` derives a package's country
   from `location` (`_single_country_code`). Pricing first means the alias is
   quoted from the provider's real (multi-country → `None`) coverage, the same
   as the region itself.
2. **Never add a country-scoped pricing or discount rule for an alias code**
   (e.g. `country_code = 'EU'`). Checkout re-quotes with the app's
   `countryCode`, which is the alias (`_verify_fib_payment_for_managed_order`
   and `save_managed_order`), while the catalog quotes with `None`. They only
   agree while no rule targets the alias; a rule for `EU` would make the
   catalog price differ from the charged or verified price. Package-, provider-
   and global-scoped rules are fine: they apply identically to both.
3. **Only mutate the per-request copy.** `provider.get_packages` caches the
   provider response object; the handler relabels the dicts produced by
   `model_dump` + `_augment_package_list_response`, never the cached object.
   The Regions tab (same cache key, `EU-31`) therefore keeps its true coverage.
4. **Aliases are 2 uppercase letters and must not collide with a real country
   code.** `EU` is not an ISO country and not a provider country.

## Known limitations

- The alias page is a country page, so it does **not** show the list of
  covered countries. The row's display name should make it clear it is a
  multi-country plan.
- Orders bought through the alias are stored with `order_items.country_code =
  'EU'` and the display name as `country_name`. Admin reports show `EU`.
- Top-ups are unaffected. They query by ICCID / package code, never by location.

## Adding another alias

1. Add `"<2 letters>": "<provider region code>"` to `STORE_LOCATION_ALIASES`.
   Find region codes with `POST /api/v1/esim-access/locations/query` (`type == 2`).
2. Run `python -m pytest -q` (the alias tests check the map's shape).
3. Deploy, verify (below), then add the Popular row.

## Verifying on production

```bash
curl -s -X POST https://backend.tulipbookings.com/api/v1/esim-access/packages/query \
  -H 'Content-Type: application/json' -d '{"locationCode":"EU"}'
```

Expect the EU-31 packages, each with `"location": "EU"` and a
`salePriceMinor` equal to the same package's price under `{"locationCode":"EU-31"}`.

## Retiring it (after the app supports regions in Popular)

The proper fix is in the app: Popular rows with `location_type = 'region'`
should show a globe and open the region page (`?region=1`), and the admin
screen should accept region codes. Once that ships:

1. Add a Popular row with the **real** region code (`EU-31`,
   `location_type = 'region'`) and remove the `EU` row.
2. Keep the alias entry until no supported build still opens Popular rows as
   country pages. Raise `app_release_info.min_supported_version` past 1.1.8
   first; removing the alias earlier would bring back the empty page for users
   on old builds who still have the `EU` row cached.
3. Then delete the entry from `STORE_LOCATION_ALIASES` along with its tests.

## Rollback

- **Instant:** hide or delete the `EU` Popular row in the admin panel. With no
  row, nothing in the apps requests `EU`.
- **Code:** revert the commit. With the alias gone, an `EU` query returns no
  packages, so hide the row first.
