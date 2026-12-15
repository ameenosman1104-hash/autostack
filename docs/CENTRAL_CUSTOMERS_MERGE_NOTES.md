# Central customers (ddf07ac): notes for the future merge with the development branch

Not resolved yet. Recorded on 2026-12-15 from a dry-run merge (`git merge-tree`, no branch changed) of
`ddf07ac` (central customers, on top of live `6091ab0`) with `feature/job-payments-stage3a` (`c8beb3c`, Stages 2D–4G.1).

## Conflicts that already existed between live and the development branch

These conflict at `6091ab0` already. The customer work does not make them worse, except where noted below.

- `app/routes/dashboard.py`, `app/routes/inventory.py`, `app/routes/pos.py`, `app/services/product_search.py`
- `app/templates/pos_receipt.html`, `app/templates/quotation_form.html`
- `tests/test_pos_product_search.py`, `tests/test_pos_product_search_browser.py`, `tests/test_pos_search_imported_inventory.py`
- `app/routes/job_cards.py`, `app/routes/quotations.py`, `app/templates/job_card_form.html`, `app/templates/pos.html`,
  `app/tenant_db.py`: these also contain customer changes (see below), so they need more care.

## New conflict caused by the customer work

- `app/services/job_cards.py`. The development branch moved the `_resolve_customer_and_vehicle(conn, data)` call
  (Stage 3A/4E transaction refactor) and still imports `refuse_duplicate_phone, validate_new_customer`. The customer
  work changed the same function to call the shared `customer_rules.create_customer(conn=conn, ...,
  require_phone=True, confirm_similar=...)` and to put `.similar` on `JobCardError`.
  Resolution: keep the development branch's transaction structure, and inside `_resolve_customer_and_vehicle` use
  the shared `create_customer` exactly as `ddf07ac` does.

## Files both sides changed that merge cleanly but must be re-checked

- `app/tenant_db.py`: POS credit debtor INSERT (copies the customer's phone and email, `notify_method`),
  `add_debtor` accepting `customer_id`, `search_customers` using the shared search. The development branch has
  debtor replay safeguards (Stage 4E); make sure the credit debtor INSERT on the merged branch still copies the
  contact details and still goes through those safeguards.
- `app/routes/debtors.py`, `app/templates/debtors.html`, `debtors_detail.html`, `debtor_form.html`: the new link and
  create-customer routes, the "Link to customers" review page, and the customer picker on the add form. Stage 3C/4E
  added shop permissions on debtor routes; the new routes (`/debtors/<id>/link-customer`, `/create-customer`,
  `/debtors/customer-links`) must get the same permission checks after the merge.
- `app/routes/quotations.py`, `app/services/quotations.py`: `link-customer` / `create-customer` routes and credit
  conversion (`CONVERSION_PAYMENT_METHODS` now includes `credit`, refused without a linked customer). Check the
  development branch's conversion and payment changes still go through `complete_sale` with the customer.
- `app/templates/pos.html`, `app/templates/job_card_form.html`: the similar-customer prompts on new-customer saves.

## After merging

Run `tests/test_central_customers.py` (38 tests including Chrome) and the full suites for customers, POS, quotations,
job cards and debtors. The development branch's migration numbers are unaffected: the customer work adds no
migration, only the one-time `customer_vehicles_synced` setting.
