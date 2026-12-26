# Paid-but-unprovisioned FIB payments

**Status:** CLOSED (2026-08-26), after reopening. First closed 2026-07-20; a real
customer was charged with nothing delivered on **2026-08-25** anyway. See
[Round two](#round-two--the-2026-08-25-incident) for why the first fix did not
hold and what now covers it. **Was:** a customer could be charged and receive no
eSIM, with no refunds.

## The payment → purchase flow

The pay-then-buy gating is correct and hardened. For the record:

1. **Payment not successful → the service is never bought.**
   - Frontend only places the order when the FIB poll outcome is `paid`
     (`tulip-booking/src/screens/payment/useFibPayment.ts:110`).
   - Backend backstop: the order endpoint returns **HTTP 402** unless FIB confirms
     `paid` (`Backend/esim_access_api.py`, `_verify_fib_payment_for_managed_order`).

2. **Payment successful → confirmed by FIB server-to-server → then bought.**
   - "FIB confirms" is authoritative and server-side, never the client's claim or
     the deep link: `GET /protected/v1/payments/{id}/status`
     (`Backend/fib_payment_api.py:281`); only PAID/SUCCESS/COMPLETED/SETTLED map
     to `paid` (`Backend/fib_payment_api.py:387`).
   - `/api/v1/esim-access/orders/managed` re-verifies with FIB and only then calls
     `order_profiles` (the real provider spend). It also enforces amount-match,
     account ownership, and single-use replay protection.

The `tulip://payment/result` deep link carries **no authority** — it only returns
the user to the app.

## The gap (now closed)

Provisioning used to be **entirely client-driven**: `order_profiles` was only ever
called from `create_managed_order`, i.e. only when the app called
`/orders/managed`. The FIB webhook recorded the payment as `paid` but never
provisioned, and there was no finalizer. So if the app was killed / backgrounded /
timed out (180s poll) after paying but before `/orders/managed`, the customer was
**charged with no eSIM and no refund**.

## The fix

**1. The app persists its order intent up front.**
`useCheckout.ts` mints the provider `transactionId` *before* payment starts and
sends it, plus everything needed to place the order (package code, period,
provider price, country, package name, currency), as an `orderIntent` inside the
FIB checkout metadata. That metadata already rides the checkout context onto the
`payment_attempts` row when the payment turns paid
(`fib_payment_api._upsert_successful_attempt_from_provider_status`, the
`metadata=` argument), so **no checkout-create change was required**.

The shared `transactionId` is what makes the app and the finalizer converge
instead of racing: `_ensure_attempt_free_for_order` treats a matching id as an
idempotent resubmit, and the provider dedupes the order by it. The customer can
never end up with two eSIMs — or a stuck 409 — for one charge.

> **Corrected 2026-08-26.** That last claim was too strong. "Treats a matching id
> as an idempotent resubmit" cuts both ways: the client and the finalizer share
> one id, so BOTH passed the guard and both could reach `order_profiles`. What
> prevented a double provider spend was the grace window, not the id. See
> [Recovery runs in-process](#recovery-runs-in-process-the-github-cron-is-only-a-backstop).

**2. A server-side finalizer** (`Backend/esim_access_api.py`):
- `finalize_paid_fib_order(...)` provisions ONE confirmed-paid, unbound payment.
- `sweep_unprovisioned_fib_orders(...)` recovers all of them; one stuck payment
  never aborts the sweep.

It reuses the **same** gate as the client path — `_verify_fib_payment_for_managed_order`
(re-verify against FIB, server-recomputed amount match, account ownership,
single-use claim) and `_release_order_claim` on provider failure. The
`create_managed_order` endpoint was deliberately **not** refactored: those guards
were already module-level, so the finalizer calls them directly and cannot
diverge, with zero blast radius on the working client path.

Additional protections:
- PII for the order comes from the authenticated owner row, never from metadata.
- A payment already bound to an order (`customer_order_id` / `order_item_id` set)
  is skipped — re-provisioning would place a second provider order.
- A payment with no `provider_payment_id` is never provisioned on our row alone.
- **Grace window** (default 300s, `DEFAULT_ORDER_FINALIZE_GRACE_SECONDS`): a
  just-paid payment is left alone so a live app finishing its own checkout is
  never raced.

**3. Triggers.**
- `POST /api/v1/internal/cron/finalize-unprovisioned-orders` (`admin.py`), gated by
  the shared `CRON_TOKEN` like the existing usage-refresh cron, driven by
  `.github/workflows/finalize-unprovisioned-orders.yml` (every 15 minutes then;
  every 5 since 2026-08-26; hourly since 2026-12-05 as a backup to the in-process
  worker, which runs every 5 minutes and is the primary path).
- `POST /api/v1/esim-access/orders/finalize-unprovisioned` for manual ops
  (admin, `can_manage_orders`).

A webhook-triggered immediate finalize was considered and rejected: within the
grace window it would race the live client, and an in-process delayed task would
not survive a restart. The webhook's real contribution is already there — it flips
the attempt to `paid`, which is what makes it sweep-eligible.

> **Superseded 2026-08-26.** The webhook never once flipped an attempt to `paid`
> in production, and has been deleted — see [The webhook is gone](#the-webhook-is-gone).

**4. Top-ups get the same treatment.** A top-up is "buying again" from the
customer's point of view (choose eSIM → choose plan → FIB payment window → pay →
applied), so it abandons exactly the same way. `finalize_paid_fib_topup(...)`
mirrors the order finalizer and the sweep tries both, each self-selecting on the
intent the app persisted (`topupIntent` vs `orderIntent`) so a payment is only
ever delivered once and never as the wrong kind. Differences:

- a top-up never binds to a `customer_order`, so the completion marker is the
  `topupClaim` in the payment metadata rather than `order_item_id`;
- the price is **re-quoted from the provider's own TOPUP catalog** at recovery
  time (same recipe as the client endpoint), so no client number is trusted —
  the intent deliberately carries no price;
- ownership is checked against the topped-up profile (it must belong to the
  payer), mirroring `_require_topup_profile_access`.

`useTopUp.ts` mints the top-up `transactionId` before payment and ships it in the
`topupIntent`, exactly like the order path.

**5. Tests.** `Backend/tests/test_unprovisioned_order_finalizer.py` (20 cases)
pins both paths: recovery delivers exactly once and binds/claims the payment; a
second run is a no-op; the grace window defers a live checkout; already-bound,
already-claimed, unpaid, intent-less and wrong-owner payments are skipped;
FIB-says-not-paid and underpayment never reach the provider; an `orderIntent`
payment is never delivered as a top-up (and vice versa); the sweep recovers
eligible payments and reports failures without aborting.

## Deployment note

The recovery only applies to checkouts that carry an `orderIntent`, i.e. app
builds shipped **after** this change. Older builds in the wild still have the old
behavior until users update; those payments are visible as `payment_attempts` rows
with `status='paid'` and `order_item_id IS NULL` and must be handled manually.

## Out of scope

- **Cancel / refunds** — the purchase flow never calls cancel or refund. The
  dormant backend endpoints are unused by the app. "Cancelled" as a poll outcome
  (user backs out in the FIB app) is expected behavior.

---

# Round two — the 2026-08-25 incident

The fix above was correct and still stands. It just rested on an assumption that
turned out to be false: that a confirmed charge would always *reach* us.

**What happened.** A customer paid 1,000 IQD for a Turkey eSIM
(`675d1818-3a9f-4e7f-be46-fb418f140f99`, PAID at 11:10:18Z) and received
nothing. He was then given the eSIM on loyalty instead, so the charge stands
un-delivered.

```
11:10:09  app creates the checkout
11:10:10  app polls status  -> not paid yet
11:10:18  customer pays in the FIB app
11:10:20  app polls status  -> STILL not paid (FIB's status API had not flipped)
11:10:23  FIB calls our webhook -> 503     <-- x10 over the next 31 seconds
11:10:33  user navigates away; the poll is cancelled and never runs again
```

**Why the finalizer did not save him.** `sweep_unprovisioned_fib_orders` selects
from `payment_attempts WHERE payment_method='fib' AND status='paid'`. Only two
things ever wrote that row — the webhook, and a client poll that observed PAID —
and **both are outside our control**. Both missed. No row was written, so the
sweep had nothing to find. It ran on schedule at 11:09:45 and did its job
perfectly against an empty candidate set. A safety net whose input is the thing
that failed is not a safety net.

Two independent causes, either of which alone would have been survivable:

1. **The webhook was dead in production, and had been for months.**
   `FIB_PAYMENT_WEBHOOK_SECRET` was never set on the Koyeb service, and
   `receive_webhook` answers **503** without it. Evidence: across 46 recorded
   checkouts, `payment_provider_events` contains **zero** FIB success events
   ever — only `checkout_created` rows we wrote ourselves and `fib.declined`
   rows that stop in April.
2. **Client polling is inherently unreliable at exactly the wrong moment.**
   Paying happens in the FIB app, so the poll spends the decisive seconds
   backgrounded, where the OS throttles timers — the observed interval stretched
   from 3s to 10s. The one poll that did land arrived two seconds early, and the
   loop was then cancelled by the screen unmounting.

## What now covers it

**1. Recovery no longer depends on anyone calling us.**
`reconcile_unrecorded_fib_checkouts` (`fib_payment_api.py`) walks the checkouts
**we** recorded — every checkout already writes a
`checkout_payment:<id>` event carrying the owner and the app's
`orderIntent`/`topupIntent` — asks FIB the status of each, and writes the paid
`payment_attempts` row itself. That is the row the finalizer was always waiting
for. FIB never has to reach us, and the app never has to survive.

It only reconciles; delivery stays with the existing finalizers, so it inherits
their re-verification, amount match, ownership check and single-use claim, and
cannot double-provision. `sweep_unprovisioned_fib_orders` runs it first, so both
existing triggers (the 15-minute cron and the admin endpoint) got it for free.

Bounded on both ends: checkouts inside the grace window are skipped so a live
app is never raced, and checkouts older than
`DEFAULT_CHECKOUT_RECONCILE_MAX_AGE_SECONDS` (30 days) are left to ops. Every
terminal answer — paid, declined, or a 404 once FIB drops the payment from
retention — is stamped onto the checkout event, so a resolved checkout is asked
about exactly once no matter how often the sweep runs.

**2. `paid_at` is now FIB's, not ours.** `apply_payment_status_transition` is a
no-op when the row is already in the target state, so a row *created* as paid
never received the provider's `paidAt` and silently fell back to "now". Since
the finalizer's grace window is measured against `paid_at`, every recovered
charge looked brand new and waited out another full window — the opposite of
what a customer already charged and waiting needs.

**3. The client credentials are stripped.** Production ran for months with
`FIB_PAYMENT_CLIENT_ID = " pg-tulip-booking"` — a leading space, invisible in the
dashboard field. FIB's Keycloak compares the raw string and answers
`invalid_client`, which would take down token acquisition and with it checkout
create, status polling *and* this new recovery, all while the deployment looks
healthy. `FIBPaymentAPI.__init__` now strips both credentials.

**4. The app polls again the moment the user returns.** `pollFibPayment` takes a
`wakeOn` subscription and `useFibPayment` wires it to AppState, so coming back
from the FIB app triggers an immediate re-check instead of a wait on a throttled
timer. This is a real improvement to the common path, but it is explicitly *not*
load-bearing — the server-side reconciler is what makes the charge safe.

**5. Checkout lands on the eSIM, not the list.** Buying is only half of what the
customer came to do; the bundle is useless until it is installed. `/orders/managed`
already returned `database.orderItemId` and profiles now serialize `orderItemId`,
so `useCheckout` resolves the profile it just bought and navigates to
`/esim/<id>` — the screen that polls for the activation code and offers
Activate / QR / manual entry. It falls back to the list when the provider has not
materialized the profile yet, and never guesses at "the newest one".

**6. Tests.** `Backend/tests/test_fib_checkout_reconciler.py` (15 cases) pins the
reconciler: the incident itself recovers end-to-end and delivers exactly once; a
second sweep is a no-op; unpaid, ownerless and already-recorded checkouts never
produce a payment; terminal answers are remembered and never re-asked; the grace
and age bounds hold; one unreachable payment never aborts the pass; and a
reconciler that cannot run never blocks delivery.

## The webhook is gone

Deleted 2026-08-26, not disabled. `POST /api/v1/payments/fib/webhook` and its
legacy alias, the webhook secret and its plaintext-fallback flag, and the
`statusCallbackUrl` we used to register on every checkout are all removed, along
with `FIB_PAYMENT_WEBHOOK_SECRET` / `FIB_PAYMENT_STATUS_CALLBACK_URL` in config.

The reason is not just that it was broken. **FIB does not sign its status
callbacks** — `app.py` already said so, and every `fib.declined` row we ever
recorded has `signature_valid: null`. An unsigned callback is an unauthenticated
POST that moves money-adjacent state; there was never a version of this we could
trust. Setting the secret would only have turned 503 into 401.

Removing the registration is the part that matters: FIB now has nothing to call,
so it stops retrying ten times per payment against an endpoint that cannot act on
it. Verified against FIB's production API before removing — `POST
/protected/v1/payments` returns 201 with the full QR and app links when
`statusCallbackUrl` is omitted. `redirectUri` is unrelated and stays; that is what
brings the customer back to the app.

Confirmation is now exactly two things, both ours: the client polling
`GET /payments/fib/{id}`, and the reconciler above. If FIB ever offers a signed
callback contract, `git log` has the implementation.

## Recovery runs in-process; the GitHub cron is only a backstop

**Do not rely on the GitHub Action.** It is not a 15-minute (or 5-minute) timer.
Measured over 41.6 hours on the `*/15` schedule, GitHub ran the job **40 times
where the expression asks for 166** — median gap 52 minutes, worst **304**. A
customer charged for an eSIM they never received cannot wait on that.

So the sweep also runs inside the backend, which is already up 24/7:
`PURCHASE_RECOVERY_*` in `esim_access_api.register_esim_access_routes`, started
and stopped from `app.py`'s lifespan next to the usage-sync worker. Default
interval 300s, initial delay 60s, and **enabled by default** — unlike the usage
sync, because the failure mode here is a charged customer with nothing
delivered, so a deployment that configures nothing must still be covered. The
Action stays as a backstop and the manual admin endpoint is unchanged.

Overlap between the two triggers (and between workers, if `WEB_CONCURRENCY`
rises) is safe by construction, using guards the client path already relies on:
a duplicate reconcile is stopped by `uq_payment_attempts_provider_payment_id`,
and a duplicate finalize by the live-claim yield below. A slow pass never stacks
on itself (`purchase_recovery_lock`), and a failing pass never kills the loop.

The Action's own expression went 15 -> 5 minutes anyway, which costs nothing.

Tightening the schedule needed a real fix first, not just a smaller number.
`_ensure_attempt_free_for_order` treats a claim carrying the SAME order id as
"free to claim" — correct for a customer retrying their own checkout, but the
client and the finalizer *deliberately share one order id*, so both sailed
through the guard and both could reach `order_profiles`. Nothing downstream
catches that in time: the unique constraint on
`order_items.provider_transaction_id` only fires after the provider has already
been billed. The 5-minute grace window was the only thing standing between a live
client and a double spend — which is exactly the margin you would want to cut to
make recovery faster.

So the finalizer now yields (`yield_to_live_claim=True`, `LiveOrderClaimError`)
to a claim that is still live, inside the same locked transaction that takes it,
and retries next cycle. A claim older than `STALE_ORDER_CLAIM_SECONDS` (15 min)
is taken anyway, so a process that died between claiming and provisioning cannot
wedge a payment forever. The client path is unchanged — it must keep letting a
customer retry their own failed checkout.

Top-ups get the same treatment. Their finalizer already bailed on any existing
claim at eligibility time, but that check runs *before* the FIB round-trip, so
the same window existed between it and the claim.

## Worth a look separately

**21 of the first 23 FIB checkouts expired unpaid** (`PAYMENT_EXPIRATION`, 15
minute window). That is a conversion problem, not a correctness one, but the
ratio is stark enough to be worth understanding.
