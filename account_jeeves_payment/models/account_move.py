# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import timedelta
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..lib.jeeves_payments_mcp import JeevesPaymentMCPError

_logger = logging.getLogger(__name__)

JEEVES_PAYMENT_STATUSES = [
    ("accepted", "Akzeptiert"),
    ("in-review", "In Prüfung (Freigabe nötig)"),
    ("scheduled", "Geplant"),
    ("in-progress", "In Ausführung"),
    ("completed", "Abgeschlossen"),
    ("rejected", "Abgelehnt"),
    ("failed", "Fehlgeschlagen"),
    ("canceled", "Storniert"),
    ("refunded", "Erstattet"),
]

ACTIVE_JEEVES_STATUSES = ("accepted", "in-review", "scheduled", "in-progress")
CANCELABLE_JEEVES_STATUSES = ("in-review", "scheduled")


class AccountMove(models.Model):
    _inherit = "account.move"

    jeeves_payment_id = fields.Char(
        string="Jeeves Zahlungs-ID",
        index=True,
        copy=False,
        readonly=True,
    )
    jeeves_payment_status = fields.Selection(
        selection=JEEVES_PAYMENT_STATUSES,
        string="Jeeves Zahlungsstatus",
        copy=False,
        readonly=True,
    )
    jeeves_payment_funding_account_id = fields.Char(
        string="Jeeves Quellkonto-ID",
        copy=False,
        readonly=True,
    )
    jeeves_payment_funding_currency = fields.Char(
        string="Jeeves Quellwährung",
        copy=False,
        readonly=True,
    )
    jeeves_payment_quote_id = fields.Char(
        string="Jeeves Quote-ID",
        copy=False,
        readonly=True,
    )
    jeeves_payment_receipt_id = fields.Char(
        string="Jeeves Beleg-ID",
        copy=False,
        readonly=True,
    )
    jeeves_payment_error = fields.Text(
        string="Jeeves Fehler / Hinweis",
        copy=False,
        readonly=True,
    )
    jeeves_payment_created_at = fields.Datetime(
        string="Jeeves Zahlung erstellt",
        copy=False,
        readonly=True,
    )
    jeeves_payment_synced_at = fields.Datetime(
        string="Jeeves Status geprüft",
        copy=False,
        readonly=True,
    )
    jeeves_odoo_payment_id = fields.Many2one(
        comodel_name="account.payment",
        string="Odoo Zahlung (Jeeves)",
        copy=False,
        readonly=True,
    )

    def _jeeves_validate_bill_payable(self):
        self.ensure_one()
        if self.move_type != "in_invoice":
            raise UserError("Jeeves-Zahlungen sind nur für Lieferantenrechnungen möglich.")
        if self.state != "posted":
            raise UserError("Bitte die Lieferantenrechnung zuerst buchen.")
        if self.payment_state in ("paid", "in_payment", "reversed") or self.amount_residual <= 0:
            raise UserError("Diese Rechnung ist bereits bezahlt oder hat keinen offenen Restbetrag.")
        if self.jeeves_payment_id and self.jeeves_payment_status in (*ACTIVE_JEEVES_STATUSES, "completed"):
            raise UserError(
                f"Für diese Rechnung existiert bereits eine Jeeves-Zahlung "
                f"({self.jeeves_payment_id}, Status: {self.jeeves_payment_status})."
            )

    def action_open_jeeves_payment_wizard(self):
        self.ensure_one()
        self._jeeves_validate_bill_payable()
        return {
            "type": "ir.actions.act_window",
            "name": "Mit Jeeves bezahlen",
            "res_model": "jeeves.payment.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_move_id": self.id},
        }

    def _jeeves_find_matching_statement_line(self, journal):
        """Find an already-imported unreconciled Jeeves bank statement line to avoid double counting."""
        self.ensure_one()
        if not journal:
            return self.env["account.bank.statement.line"]
        StLine = self.env["account.bank.statement.line"]
        # 1. Exact match by jeeves_payment_id inside unique_import_id or payment_ref
        if self.jeeves_payment_id:
            by_id = StLine.search(
                [
                    ("journal_id", "=", journal.id),
                    ("is_reconciled", "=", False),
                    "|",
                    ("unique_import_id", "ilike", self.jeeves_payment_id),
                    ("payment_ref", "ilike", self.jeeves_payment_id),
                ],
                limit=1,
            )
            if by_id:
                return by_id

        # 2. Match by exact negative amount + partner/reference within +/- 7 days
        base_date = (self.jeeves_payment_created_at.date() if self.jeeves_payment_created_at else fields.Date.context_today(self))
        date_from = base_date - timedelta(days=2)
        date_to = base_date + timedelta(days=10)
        candidates = StLine.search(
            [
                ("journal_id", "=", journal.id),
                ("is_reconciled", "=", False),
                ("date", ">=", date_from),
                ("date", "<=", date_to),
            ]
        )
        target_amount = -round(self.amount_residual, 2)
        bill_ref = (self.ref or "").strip().lower()
        partner = self.commercial_partner_id or self.partner_id
        for line in candidates:
            if abs(round(line.amount, 2) - target_amount) > 0.01:
                continue
            ref_match = bool(bill_ref and bill_ref in (line.payment_ref or "").lower())
            partner_match = bool(line.partner_id and line.partner_id.commercial_partner_id == partner)
            if ref_match or partner_match:
                return line
        return StLine

    def _jeeves_reconcile_with_statement_line(self, st_line):
        """Reconcile the bill's payable line directly with an existing bank statement line."""
        self.ensure_one()
        payable_lines = self.line_ids.filtered(
            lambda l: l.account_id.account_type == "liability_payable" and not l.reconciled
        )
        suspense_lines = st_line.move_id.line_ids.filtered(
            lambda l: l.account_id == st_line.journal_id.suspense_account_id and not l.reconciled
        )
        if not payable_lines or not suspense_lines:
            return False
        suspense_line = suspense_lines[0]
        payable_account = payable_lines[0].account_id
        partner = self.commercial_partner_id or self.partner_id
        st_line.move_id.button_draft()
        suspense_line.write({"account_id": payable_account.id, "partner_id": partner.id})
        st_line.move_id.action_post()
        (payable_lines + suspense_line).reconcile()
        self.message_post(
            body=(
                f"Jeeves-Zahlung {self.jeeves_payment_id} abgeschlossen und direkt mit "
                f"Kontoauszugszeile #{st_line.id} ({st_line.journal_id.code}) abgeglichen."
            )
        )
        return True

    def _jeeves_register_or_reconcile_completed_payment(self):
        """When Jeeves status is completed, reconcile existing statement line or register Odoo payment."""
        self.ensure_one()
        if self.payment_state in ("paid", "in_payment", "reversed") or self.jeeves_odoo_payment_id:
            return False
        if self.amount_residual <= 0:
            return False

        Provider = self.env["online.bank.statement.provider"]
        journal = Provider._jeeves_find_journal_for_funding_account(
            funding_account_id=self.jeeves_payment_funding_account_id or "",
            currency_code=self.jeeves_payment_funding_currency or self.currency_id.name,
        )
        if not journal:
            self.message_post(
                body=(
                    f"Jeeves-Zahlung {self.jeeves_payment_id} ist abgeschlossen, aber kein passendes "
                    f"Jeeves-Bankjournal gefunden. Bitte Zahlung manuell verbuchen."
                )
            )
            return False

        # Avoid double counting: if the bank statement line was already imported, reconcile directly
        existing_st_line = self._jeeves_find_matching_statement_line(journal)
        if existing_st_line:
            try:
                if self._jeeves_reconcile_with_statement_line(existing_st_line):
                    return True
            except Exception as err:
                _logger.warning(
                    "Direct statement line reconciliation failed for move %s / st_line %s: %s",
                    self.id,
                    existing_st_line.id,
                    err,
                )

        # Otherwise register an Odoo payment on the Jeeves journal (uses Outstanding Payments -> matches bank line later)
        outbound_method = journal.outbound_payment_method_line_ids.filtered(
            lambda l: l.payment_method_id.code == "manual"
        )[:1] or journal.outbound_payment_method_line_ids[:1]

        wizard_vals = {
            "journal_id": journal.id,
            "amount": self.amount_residual,
            "currency_id": self.currency_id.id,
            "payment_date": fields.Date.context_today(self),
            "communication": self.ref or self.name,
        }
        if outbound_method:
            wizard_vals["payment_method_line_id"] = outbound_method.id

        reg_wizard = (
            self.env["account.payment.register"]
            .with_context(active_model="account.move", active_ids=self.ids)
            .create(wizard_vals)
        )
        payments = reg_wizard._create_payments()
        payment = payments[:1]
        if payment:
            self.write({"jeeves_odoo_payment_id": payment.id})
            self.message_post(
                body=(
                    f"Jeeves-Zahlung {self.jeeves_payment_id} abgeschlossen. "
                    f"Odoo-Zahlung {payment.name} auf Journal {journal.code} erstellt."
                )
            )
            return True
        return False

    def _jeeves_sync_single_payment_status(self, client=None):
        self.ensure_one()
        if not self.jeeves_payment_id:
            return None
        if client is None:
            client = self.env["online.bank.statement.provider"]._jeeves_get_payments_client()
        data = client.get_payment(self.jeeves_payment_id)
        new_status = (data.get("status") or "").strip().lower()
        failure_reason = (data.get("failureReason") or "").strip()
        old_status = self.jeeves_payment_status
        valid_codes = {code for code, _label in JEEVES_PAYMENT_STATUSES}
        vals = {
            "jeeves_payment_synced_at": fields.Datetime.now(),
            "jeeves_payment_error": failure_reason or False,
        }
        if new_status in valid_codes:
            vals["jeeves_payment_status"] = new_status
        self.write(vals)
        if new_status and new_status != old_status:
            note = f"Jeeves-Zahlungsstatus geändert: {old_status or 'neu'} → {new_status}."
            if failure_reason:
                note += f" Grund: {failure_reason}"
            self.message_post(body=note)
        if new_status == "completed":
            self._jeeves_register_or_reconcile_completed_payment()
        return new_status

    def action_jeeves_refresh_payment_status(self):
        self.ensure_one()
        if not self.jeeves_payment_id:
            raise UserError("Für diese Rechnung gibt es noch keine Jeeves-Zahlung.")
        try:
            status = self._jeeves_sync_single_payment_status()
        except JeevesPaymentMCPError as err:
            raise UserError(self.env._("Jeeves-Status konnte nicht abgerufen werden: %s", err)) from err
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Jeeves Zahlungsstatus",
                "message": f"Aktueller Status: {status or 'unbekannt'}",
                "type": "success" if status == "completed" else "info",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    def action_jeeves_cancel_payment(self):
        self.ensure_one()
        if not self.jeeves_payment_id:
            raise UserError("Für diese Rechnung gibt es keine Jeeves-Zahlung.")
        if self.jeeves_payment_status not in CANCELABLE_JEEVES_STATUSES:
            raise UserError(
                f"Zahlung im Status '{self.jeeves_payment_status}' kann nicht storniert werden "
                f"(nur 'in-review' oder 'scheduled')."
            )
        client = self.env["online.bank.statement.provider"]._jeeves_get_payments_client()
        try:
            res = client.cancel_payment(self.jeeves_payment_id)
        except JeevesPaymentMCPError as err:
            raise UserError(self.env._("Jeeves-Zahlung konnte nicht storniert werden: %s", err)) from err
        new_status = (res.get("status") or "canceled").strip().lower()
        self.write(
            {
                "jeeves_payment_status": new_status if new_status in dict(JEEVES_PAYMENT_STATUSES) else "canceled",
                "jeeves_payment_synced_at": fields.Datetime.now(),
            }
        )
        self.message_post(body=f"Jeeves-Zahlung {self.jeeves_payment_id} wurde storniert.")
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Jeeves Zahlung storniert",
                "message": f"Zahlung {self.jeeves_payment_id} wurde storniert.",
                "type": "warning",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    @api.model
    def _cron_jeeves_sync_payment_status(self, client=None):
        bills = self.search(
            [
                ("move_type", "=", "in_invoice"),
                ("state", "=", "posted"),
                ("jeeves_payment_id", "!=", False),
                "|",
                ("jeeves_payment_status", "in", list(ACTIVE_JEEVES_STATUSES)),
                ("jeeves_payment_status", "=", False),
            ]
        )
        if not bills:
            return 0
        if client is None:
            try:
                client = self.env["online.bank.statement.provider"]._jeeves_get_payments_client()
            except Exception as err:
                _logger.warning("Jeeves payment status cron skipped: %s", err)
                return 0
        synced = 0
        for bill in bills:
            try:
                bill._jeeves_sync_single_payment_status(client=client)
                synced += 1
            except Exception as err:
                _logger.warning(
                    "Failed syncing Jeeves payment %s on move %s: %s",
                    bill.jeeves_payment_id,
                    bill.id,
                    err,
                )
        return synced
