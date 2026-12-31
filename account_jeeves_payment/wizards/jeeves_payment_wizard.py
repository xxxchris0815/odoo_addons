# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import base64
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..lib.jeeves_payments_mcp import (
    JeevesPaymentMCPError,
    find_matching_payment_method,
    iban_last4,
    normalize_iban,
)
from ..models.account_move import ACTIVE_JEEVES_STATUSES, JEEVES_PAYMENT_STATUSES

_logger = logging.getLogger(__name__)

PURPOSE_CODE_SELECTION = [
    ("business_expenses", "Geschäftsausgaben (business_expenses)"),
    ("professional_business_services", "Professionelle Dienstleistungen (professional_business_services)"),
    ("technical_services", "Technische Dienstleistungen (technical_services)"),
    ("audio_visual_services", "Audiovisuelle Dienste (audio_visual_services)"),
    ("education_training", "Bildung & Training (education_training)"),
    ("goods_purchased", "Wareneinkauf (goods_purchased)"),
    ("wages_salary", "Löhne & Gehälter (wages_salary)"),
    ("taxes", "Steuern (taxes)"),
    ("travel", "Reisen (travel)"),
    ("other_services", "Sonstige Dienstleistungen (other_services)"),
]


class JeevesPaymentFundingOption(models.TransientModel):
    _name = "jeeves.payment.funding.option"
    _description = "Jeeves Funding Account Option"

    wizard_id = fields.Many2one("jeeves.payment.wizard", ondelete="cascade")
    product_account_id = fields.Char(required=True)
    product_account_type = fields.Char(default="self-funded")
    currency_code = fields.Char(required=True)
    name = fields.Char(required=True)
    balance = fields.Char()
    display_label = fields.Char(compute="_compute_display_label")

    @api.depends("name", "currency_code", "balance")
    def _compute_display_label(self):
        for rec in self:
            rec.display_label = f"{rec.name} ({rec.currency_code} — Saldo: {rec.balance or '0.00'})"

    def _compute_display_name(self):
        for rec in self:
            rec.display_name = rec.display_label or rec.name


class JeevesPaymentWizard(models.TransientModel):
    _name = "jeeves.payment.wizard"
    _description = "Mit Jeeves bezahlen"

    move_id = fields.Many2one("account.move", string="Lieferantenrechnung", required=True, readonly=True)
    partner_id = fields.Many2one("res.partner", string="Lieferant", readonly=True)
    currency_id = fields.Many2one("res.currency", string="Rechnungswährung", readonly=True)
    amount = fields.Monetary(string="Betrag (Zielwährung)", currency_field="currency_id", required=True)
    reference = fields.Char(string="Verwendungszweck", required=True)
    purpose_code = fields.Selection(
        selection=PURPOSE_CODE_SELECTION,
        string="Zahlungszweck (Purpose Code)",
        required=True,
        default="business_expenses",
    )
    attach_pdf = fields.Boolean(string="Rechnungs-PDF als Beleg anhängen", default=True)

    # Pre-check info
    bill_iban = fields.Char(string="IBAN (Rechnung/Lieferant)", readonly=True)
    jeeves_beneficiary_id = fields.Char(string="Jeeves Empfänger-ID", readonly=True)
    jeeves_payment_method_id = fields.Char(string="Jeeves Zahlungsmethode-ID", readonly=True)
    jeeves_account_masked = fields.Char(string="Jeeves Konto", readonly=True)
    vendor_missing = fields.Boolean(readonly=True)
    precheck_error = fields.Text(string="Prüfhinweis", readonly=True)
    policy_warning = fields.Text(string="Freigaberegel-Hinweis", readonly=True)
    can_confirm = fields.Boolean(compute="_compute_can_confirm")

    # Funding accounts
    funding_option_ids = fields.One2many("jeeves.payment.funding.option", "wizard_id")
    funding_option_id = fields.Many2one(
        "jeeves.payment.funding.option",
        string="Jeeves Quellkonto",
        domain="[('wizard_id', '=', id)]",
    )
    funding_currency = fields.Char(related="funding_option_id.currency_code", readonly=True)
    needs_fx_quote = fields.Boolean(compute="_compute_needs_fx_quote")

    # FX Quote
    quote_id = fields.Char(string="Quote-ID", readonly=True)
    quote_rate = fields.Char(string="Wechselkurs", readonly=True)
    quote_source_amount = fields.Char(string="Abbuchung (Quellwährung)", readonly=True)
    quote_destination_amount = fields.Char(string="Empfängerbetrag", readonly=True)
    quote_expires_at = fields.Char(string="Gültig bis", readonly=True)

    @api.depends("funding_option_id", "funding_option_id.currency_code", "currency_id")
    def _compute_needs_fx_quote(self):
        for wiz in self:
            src = (wiz.funding_option_id.currency_code or "").upper()
            dst = (wiz.currency_id.name or "").upper()
            wiz.needs_fx_quote = bool(src and dst and src != dst)

    @api.depends("precheck_error", "vendor_missing", "funding_option_id", "needs_fx_quote", "quote_id")
    def _compute_can_confirm(self):
        for wiz in self:
            if wiz.vendor_missing or wiz.precheck_error or not wiz.funding_option_id:
                wiz.can_confirm = False
            elif wiz.needs_fx_quote and not wiz.quote_id:
                wiz.can_confirm = False
            else:
                wiz.can_confirm = True

    @api.onchange("funding_option_id", "amount")
    def _onchange_clear_quote(self):
        self.quote_id = False
        self.quote_rate = False
        self.quote_source_amount = False
        self.quote_destination_amount = False
        self.quote_expires_at = False

    def _jeeves_get_client(self):
        return self.env["online.bank.statement.provider"]._jeeves_get_payments_client()

    @api.model
    def _jeeves_evaluate_policy_warning(self, client, amount):
        try:
            pol = client.list_policies("PR")
        except JeevesPaymentMCPError:
            return "Hinweis: Jeeves-Freigaberegeln konnten nicht geprüft werden."
        policies = pol.get("approvalPolicies") or [] if isinstance(pol, dict) else []
        if not policies:
            return (
                "Achtung: In Jeeves ist aktuell keine Payment-Release-Freigaberegel aktiv. "
                "Die Zahlung wird möglicherweise sofort ohne Freigabe ausgeführt!"
            )
        thresholds = []
        for p in policies:
            criteria = (p.get("configuration") or {}).get("criteria") or {}
            for cond in criteria.get("value") or []:
                if cond.get("field") == "amount" and cond.get("value") is not None:
                    thresholds.append((p.get("name") or "Regel", cond.get("op"), cond.get("value")))
        if thresholds:
            parts = [f"{name} (amount {op} {val})" for name, op, val in thresholds]
            return (
                f"Hinweis zu Jeeves-Freigaberegeln: Aktiv sind {', '.join(parts)}. "
                f"Zahlungen unterhalb der Schwelle werden von Jeeves möglicherweise direkt ausgeführt."
            )
        return False

    @api.model
    def default_get(self, fields_list):
        vals = super().default_get(fields_list)
        move_id = vals.get("move_id") or self.env.context.get("default_move_id")
        if not move_id:
            return vals
        move = self.env["account.move"].browse(move_id)
        move._jeeves_validate_bill_payable()
        partner = move.commercial_partner_id or move.partner_id
        _bank, bill_iban, _bic = partner._jeeves_primary_bank(bank=move.partner_bank_id)
        vals.update(
            {
                "move_id": move.id,
                "partner_id": partner.id,
                "currency_id": move.currency_id.id,
                "amount": move.amount_residual,
                "reference": (move.ref or move.name or "")[:140],
                "bill_iban": bill_iban or "",
            }
        )
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if not self.env.context.get("jeeves_skip_auto_populate"):
            for rec in records:
                rec._populate_from_jeeves()
        return records

    def _populate_from_jeeves(self, client=None):
        self.ensure_one()
        move = self.move_id
        partner = move.commercial_partner_id or move.partner_id
        if client is None:
            client = self._jeeves_get_client()

        _bank, bill_iban, _bic = partner._jeeves_primary_bank(bank=move.partner_bank_id)
        self.bill_iban = bill_iban

        # Load funding accounts
        try:
            accounts = client.list_funding_accounts()
        except JeevesPaymentMCPError as err:
            self.precheck_error = f"Jeeves Quellkonten konnten nicht geladen werden: {err}"
            return

        self.funding_option_ids.unlink()
        eligible = [a for a in accounts if a.get("fundingEligible") and a.get("status") == "active"]
        created_opts = self.env["jeeves.payment.funding.option"]
        for acc in eligible:
            created_opts |= self.env["jeeves.payment.funding.option"].create(
                {
                    "wizard_id": self.id,
                    "product_account_id": acc.get("productAccountId") or "",
                    "product_account_type": acc.get("productAccountType") or "self-funded",
                    "currency_code": (acc.get("currency") or "").upper(),
                    "name": acc.get("name") or acc.get("currency") or "Account",
                    "balance": str(acc.get("balance") or "0.00"),
                }
            )
        bill_curr = (move.currency_id.name or "EUR").upper()
        matched_opt = created_opts.filtered(lambda o: o.currency_code == bill_curr)[:1]
        self.funding_option_id = matched_opt or created_opts[:1]

        # Evaluate PR policy warning
        self.policy_warning = self._jeeves_evaluate_policy_warning(client, self.amount)

        # Check vendor beneficiary + IBAN match
        if not (partner.jeeves_beneficiary_id or "").strip():
            self.vendor_missing = True
            self.jeeves_beneficiary_id = False
            self.jeeves_payment_method_id = False
            self.jeeves_account_masked = False
            self.precheck_error = (
                f"Der Lieferant '{partner.name}' ist noch nicht mit einem Jeeves-Empfänger verknüpft. "
                f"Klicke unten auf „Lieferant in Jeeves prüfen / anlegen“."
            )
            return

        self.vendor_missing = False
        try:
            ben = client.get_beneficiary(partner.jeeves_beneficiary_id)
        except JeevesPaymentMCPError as err:
            self.precheck_error = f"Jeeves-Empfänger {partner.jeeves_beneficiary_id} konnte nicht geprüft werden: {err}"
            return

        if not bill_iban:
            self.precheck_error = "Auf der Rechnung und am Lieferanten ist keine IBAN hinterlegt."
            return

        pm = find_matching_payment_method(ben, bill_iban)
        if not pm:
            existing_accts = ", ".join(
                (m.get("accountNumber") or "?") for m in (ben.get("paymentMethods") or [])
            ) or "keine"
            self.jeeves_beneficiary_id = ben.get("beneficiaryId") or partner.jeeves_beneficiary_id
            self.jeeves_payment_method_id = False
            self.jeeves_account_masked = existing_accts
            self.precheck_error = (
                f"IBAN-Abweichung! Rechnung/Lieferant hat IBAN ••••{iban_last4(bill_iban)}, "
                f"aber der Jeeves-Empfänger hat: {existing_accts}. "
                f"Bitte Bankverbindung vor der Zahlung abgleichen."
            )
            return

        self.jeeves_beneficiary_id = ben.get("beneficiaryId") or partner.jeeves_beneficiary_id
        self.jeeves_payment_method_id = pm.get("paymentMethodId") or ""
        self.jeeves_account_masked = pm.get("accountNumber") or f"••••{iban_last4(bill_iban)}"
        self.precheck_error = False

    def action_sync_vendor(self, client=None):
        self.ensure_one()
        partner = self.move_id.commercial_partner_id or self.move_id.partner_id
        partner._jeeves_sync_or_create_beneficiary(
            client=client,
            bank=self.move_id.partner_bank_id,
            currency_code=self.currency_id.name,
        )
        self._populate_from_jeeves(client=client)
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def action_request_quote(self, client=None):
        self.ensure_one()
        if not self.funding_option_id:
            raise UserError("Bitte zuerst ein Jeeves-Quellkonto auswählen.")
        if self.amount <= 0:
            raise UserError("Der Betrag muss größer als 0 sein.")
        if client is None:
            client = self._jeeves_get_client()
        try:
            q = client.create_quote(
                amount=f"{self.amount:.2f}",
                source_currency=self.funding_option_id.currency_code,
                destination_currency=self.currency_id.name,
                product_account_type=self.funding_option_id.product_account_type or "self-funded",
            )
        except JeevesPaymentMCPError as err:
            raise UserError(self.env._("FX-Quote konnte nicht abgerufen werden: %s", err)) from err
        self.write(
            {
                "quote_id": q.get("quoteId") or q.get("id") or "",
                "quote_rate": str(q.get("rate") or q.get("exchangeRate") or ""),
                "quote_source_amount": f"{q.get('sourceAmount', '')} {self.funding_option_id.currency_code}".strip(),
                "quote_destination_amount": f"{q.get('destinationAmount', '')} {self.currency_id.name}".strip(),
                "quote_expires_at": str(q.get("expiresAt") or ""),
            }
        )
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def _jeeves_get_bill_pdf(self):
        self.ensure_one()
        move = self.move_id
        att = self.env["ir.attachment"].search(
            [
                ("res_model", "=", "account.move"),
                ("res_id", "=", move.id),
                ("mimetype", "=", "application/pdf"),
            ],
            order="id desc",
            limit=1,
        )
        if att and att.datas:
            fname = att.name or f"{move.name or 'invoice'}.pdf"
            if not fname.lower().endswith(".pdf"):
                fname += ".pdf"
            return fname, base64.b64decode(att.datas)
        return None, None

    def action_confirm_payment(self, client=None):
        self.ensure_one()
        move = self.move_id
        move._jeeves_validate_bill_payable()
        if self.vendor_missing or self.precheck_error:
            raise UserError(self.precheck_error or "Vorprüfung nicht bestanden.")
        if not self.funding_option_id:
            raise UserError("Bitte ein Jeeves-Quellkonto auswählen.")
        if not self.jeeves_beneficiary_id or not self.jeeves_payment_method_id:
            raise UserError("Jeeves-Empfänger oder Zahlungsmethode fehlt.")
        if self.amount <= 0:
            raise UserError("Der Zahlungsbetrag muss größer als 0 sein.")
        if not (self.reference or "").strip():
            raise UserError("Bitte einen Verwendungszweck angeben.")
        if self.needs_fx_quote and not self.quote_id:
            raise UserError("Bei abweichender Währung bitte zuerst einen Wechselkurs (Quote) anfragen.")

        if client is None:
            client = self._jeeves_get_client()

        try:
            res = client.create_payment(
                product_account_id=self.funding_option_id.product_account_id,
                beneficiary_id=self.jeeves_beneficiary_id,
                beneficiary_payment_method_id=self.jeeves_payment_method_id,
                purpose_code=self.purpose_code,
                reference=self.reference.strip()[:140],
                amount=None if self.quote_id else f"{self.amount:.2f}",
                quote_id=self.quote_id or None,
                on_quote_expiry="fail" if self.quote_id else None,
            )
        except JeevesPaymentMCPError as err:
            raise UserError(self.env._("Jeeves-Zahlung fehlgeschlagen: %s", err)) from err

        payment_id = res.get("paymentId") or res.get("id") or ""
        status = (res.get("status") or "accepted").strip().lower()
        valid_codes = {code for code, _label in JEEVES_PAYMENT_STATUSES}
        move.write(
            {
                "jeeves_payment_id": payment_id,
                "jeeves_payment_status": status if status in valid_codes else "accepted",
                "jeeves_payment_funding_account_id": self.funding_option_id.product_account_id,
                "jeeves_payment_funding_currency": self.funding_option_id.currency_code,
                "jeeves_payment_quote_id": self.quote_id or False,
                "jeeves_payment_error": False,
                "jeeves_payment_created_at": fields.Datetime.now(),
                "jeeves_payment_synced_at": fields.Datetime.now(),
            }
        )

        receipt_note = ""
        if self.attach_pdf and payment_id:
            fname, pdf_bytes = self._jeeves_get_bill_pdf()
            if pdf_bytes:
                try:
                    up = client.upload_receipt_bytes(
                        payment_id=payment_id,
                        filename=fname,
                        file_bytes=pdf_bytes,
                    )
                    receipt_id = (up or {}).get("receiptId") or (up or {}).get("id") or ""
                    if receipt_id:
                        move.write({"jeeves_payment_receipt_id": receipt_id})
                    receipt_note = f" Beleg '{fname}' angehängt (ID: {receipt_id or 'ok'})."
                except JeevesPaymentMCPError as err:
                    _logger.warning("Receipt upload failed for Jeeves payment %s: %s", payment_id, err)
                    receipt_note = f" Hinweis: Beleg-Upload fehlgeschlagen ({err})."
            else:
                receipt_note = " Kein PDF-Anhang an der Rechnung gefunden."

        move.message_post(
            body=(
                f"Jeeves-Zahlung erstellt: ID {payment_id}, Betrag {self.amount:.2f} {self.currency_id.name}, "
                f"Quellkonto {self.funding_option_id.name} ({self.funding_option_id.currency_code}), "
                f"Verwendungszweck '{self.reference.strip()}', Status: {status}.{receipt_note}"
            )
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Jeeves-Zahlung erstellt",
                "message": f"Zahlung {payment_id} erstellt (Status: {status}).{receipt_note}",
                "type": "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }
