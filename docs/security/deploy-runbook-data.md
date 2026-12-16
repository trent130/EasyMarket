# Deploy runbook: refund/reversal, draft isolation and search bounds

Covers the four findings from the 2026-12-16 assessment that are fixed in
`main` but were still live on the deployed build:

| Finding | Area | Fix on `main` |
| --- | --- | --- |
| vuln-0002 | Forged M-Pesa reversal callback settles refunds | Conversation-id binding + provider confirmation in `payment/views.py` |
| vuln-0003 | Unlimited duplicate open refund requests | Idempotent `request_refund` + partial unique index (`orders` 0009) |
| vuln-0005 | Draft listings readable via cart/wishlist/reviews | `Product.objects.visible()`, review serializer and review-feed draft checks |
| vuln-0008 | Unbounded `category` -> 500 + DEBUG page | 32-bit bounds in `ProductSearchSerializer` and marketplace `SearchView` |

The deployed build was stale. Restarting the service on current source is the
actual fix; the probes below prove the running process and database are on it.

## 0. Deploy preconditions and sequence

1. Deploy `main` (or a tag containing the four fixes) to the target host.
2. Set the callback allowlist in the environment before restart. Comma-separated
   source IPs; only `REMOTE_ADDR` is trusted, so behind a proxy allowlist the
   proxy address:

   ```bash
   MPESA_CALLBACK_IP_ALLOWLIST=<daraja-egress-ip>[,<proxy-ip>]
   ```

   When empty the check is disabled. Keep `DEBUG=False` in production.
3. Apply migrations (includes the `orders` refund index):

   ```bash
   python manage.py migrate --noinput
   python manage.py migrate --check          # exit 0 = nothing unapplied
   python manage.py makemigrations --check --dry-run   # "No changes detected"
   ```

4. Restart the application service (`systemd`/`gunicorn`/container) so the new
   code is loaded, then smoke-test:

   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' https://<host>/api/products/products/search/
   # 200
   ```

5. Source-level regression proof (from a checkout of the deployed revision):

   ```bash
   SECRET_KEY=ci-only-not-for-deployment \
   JWT_SIGNING_KEY=ci-only-jwt-signing-key-0123456789-abcdefghijklmnopqrstuvwxyz \
   DEBUG=True pytest -q payment orders marketplace products --no-header -p no:cacheprovider
   ```

## 1. vuln-0002 - forged reversal callback

Preconditions: new build running, migration applied, `MPESA_CALLBACK_IP_ALLOWLIST`
set (if callbacks cannot be allowlisted, block the reversal endpoints at the
edge instead), one `refund_pending` transaction with `mpesa_receipt` and
`reversal_conversation_id` populated.

Record the claim before probing:

```bash
python manage.py shell -c "
from payment.models import PaymentAuditLog, Transaction
t = Transaction.objects.filter(status='refund_pending').order_by('-updated_at').first()
print(t.pk, t.mpesa_receipt, t.reversal_conversation_id, t.refunded_amount)
print('confirmed logs:', PaymentAuditLog.objects.filter(transaction=t, action='refund_confirmed').count())
"
```

Probe A - allowlist is active. From a host whose IP is not allowlisted:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
  -H 'Content-Type: application/json' \
  -d '{"Result":{"ResultCode":0,"TransactionID":"<receipt>","ConversationID":"DEPLOY-PROBE"}}' \
  https://<host>/api/payment/webhooks/mpesa/reversal/
# expected: 403
```

Probe B - receipt + forged conversation id changes nothing. From an allowlisted
host, using the in-flight claim's receipt and a bogus `ConversationID`:

```bash
curl -sS -X POST -H 'Content-Type: application/json' \
  -d '{"Result":{"ResultCode":0,"ResultDesc":"Reversal completed","TransactionID":"<receipt>","ConversationID":"FAKE-EXPLOIT","OriginatorConversationID":""}}' \
  https://<host>/api/payment/webhooks/mpesa/reversal/
# expected: 200 {"ResultCode":0,"ResultDesc":"Accepted"}
```

Re-run the shell check: `status` is still `refund_pending`, `refunded_amount`
unchanged, `refund_confirmed` log count unchanged. Repeat with `ResultCode: 1`
and a bogus conversation id: the claim must stay `refund_pending` (no
`refund_failed`/reopen).

Probe C - the running code contains both controls:

```bash
python manage.py shell -c "
import inspect
from payment import views
src = inspect.getsource(views.mpesa_reversal_callback)
assert '_reversal_callback_matches' in src and '_query_reversal_status' in src
print('reversal hardening present')
"
```

A matching callback (stored `ConversationID`/`OriginatorConversationID`) is
still settled only when the provider answers `reversed`; that is covered by
`payment/tests.py::TestReversalCallbackHardening`.

## 2. vuln-0003 - duplicate open refunds

Preconditions: same deploy; migration 0009 applied (step 0).

Before migrating (or from the pre-deploy backup), note the orders that will be
reconciled. The data migration keeps one open refund per order (an approved one
first, else the earliest) and marks the rest rejected with a
`[deduplicated: ...]` suffix; no refund row is deleted:

```bash
python manage.py shell -c "
from django.db.models import Count
from orders.models import Refund
print(list(Refund.objects.filter(status__in=('pending','approved'))
      .values('order_id').annotate(n=Count('id')).filter(n__gt=1)
      .values_list('order_id', 'n')))
"
```

Confirm `django_migrations` reflects the refund migration:

```bash
python manage.py showmigrations orders
# ... [X] 0008_merge_20261214_0046
#     [X] 0009_refund_unique_open_per_order

python manage.py shell -c "
from django.db import connection
c = connection.cursor()
c.execute(\"select app, name from django_migrations where app='orders' order by id desc limit 1\")
print(c.fetchall())
"
# expected: [('orders', '0009_refund_unique_open_per_order')]
```

Confirm the partial unique index exists:

```bash
# SQLite
python manage.py shell -c "
from django.db import connection
c = connection.cursor()
c.execute(\"select name, sql from sqlite_master where type='index' and name='unique_open_refund_per_order'\")
print(c.fetchall())
"
# expected: one row, CREATE UNIQUE INDEX "unique_open_refund_per_order"
#           ON "orders_refund" ("order_id") WHERE "status" IN ('pending', 'approved')

# PostgreSQL
python manage.py shell -c "
from django.db import connection
c = connection.cursor()
c.execute(\"select indexdef from pg_indexes where indexname='unique_open_refund_per_order'\")
print(c.fetchall())
"
# expected: one row containing UNIQUE, (order_id) and a WHERE clause on status
```

API probe - a second request is idempotent. As the buyer of a delivered and paid
order:

```bash
curl -sS -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"reason":"deploy probe"}' \
  https://<host>/api/orders/orders/$ORDER_ID/request_refund/
# first:  200 {"status":"Refund requested.","refund_id":N,"created":true}
# second: 200 {"status":"Refund already open.","refund_id":N,"created":false}

python manage.py shell -c "
from orders.models import Refund
print(list(Refund.objects.filter(order_id=$ORDER_ID, status__in=('pending','approved')).values_list('id', flat=True)))
"
# expected: exactly one id, equal to N
```

A direct duplicate insert is rejected by the database:

```bash
python manage.py shell -c "
from django.db import IntegrityError, transaction
from orders.models import Refund
with transaction.atomic():
    try:
        Refund.objects.create(order_id=$ORDER_ID, reason='probe duplicate')
        print('INSERTED - index missing')
    except IntegrityError:
        print('blocked by unique_open_refund_per_order')
"
# expected: blocked by unique_open_refund_per_order
```

## 3. vuln-0005 - draft listing isolation

Preconditions: same deploy. Need a seller token, a second (attacker) token and a
draft product id.

```bash
DRAFT_ID=$(curl -sS -X POST -H "Authorization: Bearer $SELLER_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"title":"deploy probe draft","description":"probe","price":"1.00","category":1,"condition":"good","stock":1}' \
  https://<host>/api/products/products/my-products/draft/ | jq -r .id)
```

Expected results:

```bash
# hidden from the product endpoint (baseline)
curl -sS -o /dev/null -w '%{http_code}\n' https://<host>/api/products/products/$DRAFT_ID/          # 404

# cart and wishlist refuse it
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: Bearer $ATTACKER_TOKEN" \
  -H 'Content-Type: application/json' -d "{\"product_id\":$DRAFT_ID,\"quantity\":1}" \
  https://<host>/api/marketplace/cart/add/                                                          # 404
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: Bearer $ATTACKER_TOKEN" \
  -H 'Content-Type: application/json' -d "{\"product_id\":$DRAFT_ID}" \
  https://<host>/api/marketplace/wishlist/add/                                                      # 404

# review on a draft is rejected
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: Bearer $ATTACKER_TOKEN" \
  -H 'Content-Type: application/json' -d "{\"product\":$DRAFT_ID,\"rating\":5}" \
  https://<host>/api/marketplace/products/$DRAFT_ID/reviews/                                        # 400

# anonymous review feed is empty
curl -sS https://<host>/api/marketplace/products/$DRAFT_ID/reviews/
# expected: {"count":0,"next":null,"previous":null,"results":[]}
```

## 4. vuln-0008 - unbounded category

Preconditions: same deploy, `DEBUG=False` in production (defence in depth; the
bounds return 400 regardless).

```bash
curl -sS -o /tmp/cat-products.json -w '%{http_code} %{content_type}\n' \
  'https://<host>/api/products/products/search/?category=999999999999999999999999999'
# expected: 400 application/json

curl -sS -o /tmp/cat-market.json -w '%{http_code} %{content_type}\n' \
  -H "Authorization: Bearer $TOKEN" \
  'https://<host>/api/marketplace/search/?category=999999999999999999999999999'
# expected: 400 application/json

grep -E 'OverflowError|Traceback|Exception Type' /tmp/cat-products.json /tmp/cat-market.json \
  || echo 'no DEBUG error page leaked'
# expected: no DEBUG error page leaked
```

Control - an in-range category still returns 200 JSON:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' \
  'https://<host>/api/products/products/search/?category=1'
# 200
```

## 5. Rollback

The refund migration is one-way in the data it changes (duplicate open refunds
are marked rejected with an explanatory reason, never deleted), so rolling the
code back does not need a database rollback. If the deploy must be reverted,
keep the index: it only prevents new duplicate open refunds. Do not reverse
0009 to restore duplicates.
