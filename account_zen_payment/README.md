# account_zen_payment

Odoo 19 CE addon: create ZEN.COM transfer **drafts** from posted vendor bills.
A draft never moves money; a person approves it in my.zen.com under
Transfers > Transfers for approval. The client has no method for
`POST /payments/v1.0` (immediate transfer).

## Features
- Vendor form, tab Accounting: **ZEN-Daten prüfen** validates receiver data
  (IBAN checksum, BIC, address, company vs individual) for SEPA vs SWIFT.
- Vendor bill (posted, unpaid): **ZEN-Zahlungsentwurf erstellen** opens a wizard
  with source account (same currency), amount, reference, precalculation
  (channels, charge types, fees) and creates the draft via
  `POST /payments/v1.0/drafts` with externalId `odoo-bill-<bill id>-<n>`.
- **ZEN-Entwurf löschen** while the draft is still waiting for approval.
- Cron every 30 minutes: draft still pending / approved (same paymentId,
  IN_PROGRESS, SETTLED, REJECTED) / deleted. On SETTLED the bill is reconciled
  with the imported ZEN statement line on BNK5 if present, otherwise an Odoo
  payment is registered on BNK5.

## Credentials
Reuses API key + mTLS certificate of the ZEN online statement provider
(`account_statement_import_online_zen`). No secrets in code.
