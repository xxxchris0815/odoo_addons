# account_jeeves_payment

Odoo 19 CE addon integrating Jeeves Payments API (via MCP Streamable HTTP) for vendor bills.

## Features
- **Vendor Form (res.partner)**: Button **In Jeeves anlegen** / **In Jeeves prüfen / aktualisieren** + status badge. Searches existing Jeeves beneficiaries by IBAN (primary) and name before creating a new beneficiary + payment method validated against the corridor schema.
- **Vendor Bill (account.move, in_invoice)**: Button **Mit Jeeves bezahlen** with pre-checks (beneficiary linked, IBAN match, idempotency, policy threshold warning), funding account selector, optional FX quote, receipt PDF upload, status refresh, and cancel while in review.
- **Automated Status Tracking & Reconciliation**: Cron job every 30 minutes polls `get_payment`. On `completed`, reconciles with an existing imported Jeeves bank statement line (BNK6 EUR / BNK7 USD) if already present, or registers an Odoo payment on the matching Jeeves journal to avoid double counting.

## Security
- Reuses the Jeeves MCP Bearer API key stored on `online.bank.statement.provider` (`account_statement_import_jeeves`). No secrets in code.
- Explicit tool allowlist excludes approval tools (`approve_*`, `decline_*`) and card tools.
