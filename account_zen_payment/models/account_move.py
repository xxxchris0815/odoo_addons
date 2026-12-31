# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..lib.zen_payments import ZenPaymentError

_logger = logging.getLogger(__name__)

ZEN_STATUSES = [
    ("draft", "Entwurf – Freigabe in my.zen.com offen"),
    ("in_progress", "Freigegeben – in Ausführung"),
    ("settled", "Ausgeführt (SETTLED)"),
    ("rejected", "Abgelehnt (REJECTED)"),
    ("deleted", "Entwurf gelöscht"),
    ("error", "Fehler"),
]
ZEN_ACTIVE_STATUSES = ("draft", "in_progress")
ZEN_BLOCKING_STATUSES = ("draft", "in_progress", "settled")


class AccountMove(models.Model):
    _inherit = "account.move"

    zen_draft_id = fields.Char(string="ZEN Entwurfs-/Zahlungs-ID", index=True, copy=False, readonly=True)
    zen_external_id = fields.Char(string="ZEN externalId", index=True, copy=False, readonly=True)
    zen_draft_seq = fields.Integer(string="ZEN Entwurfszähler", copy=False, readonly=True)
    zen_status = fields.Selection(selection=ZEN_STATUSES, string="ZEN Status", copy=False, readonly=True)
    zen_account_id = fields.Char(string="ZEN Quellkonto-ID", copy=False, readonly=True)
    zen_account_label = fields.Char(string="ZEN Quellkonto", copy=False, readonly=True)
    zen_amount = fields.Monetary(string="ZEN Betrag", currency_field="currency_id", copy=False, readonly=True)
    zen_charge_type = fields.Char(string="ZEN Charge Type", copy=False, readonly=True)
    zen_channel = fields.Char(string="ZEN Kanal", copy=False, readonly=True)
    zen_fee = fields.Char(string="ZEN Gebühr (Vorberechnung)", copy=False, readonly=True)
    zen_title = fields.Char(string="ZEN Verwendungszweck", copy=False, readonly=True)
    zen_error = fields.Text(string="ZEN Fehler / Hinweis", copy=False, readonly=True)
    zen_created_at = fields.Datetime(string="ZEN Entwurf erstellt", copy=False, readonly=True)
    zen_synced_at = fields.Datetime(string="ZEN Status geprüft", copy=False, readonly=True)
    zen_odoo_payment_id = fields.Many2one("account.payment", string="Odoo Zahlung (ZEN)", copy=False, readonly=True)
    zen_statement_line_id = fields.Many2one(
        "account.bank.statement.line", string="ZEN Kontoauszugszeile", copy=False, readonly=True
    )

    # ------------------------------------------------------------------
    def _zen_validate_bill_payable(self):
        self.ensure_one()
        if self.move_type != "in_invoice":
            raise UserError("ZEN-Zahlungsentwürfe sind nur für Lieferantenrechnungen möglich.")
        if self.state != "posted":
            raise UserError("Bitte die Lieferantenrechnung zuerst buchen.")
        if self.payment_state in ("paid", "in_payment", "reversed") or self.amount_residual <= 0:
            raise UserError("Diese Rechnung ist bereits bezahlt oder hat keinen offenen Restbetrag.")
        if self.zen_draft_id and self.zen_status in ZEN_BLOCKING_STATUSES:
            raise UserError(
                "Für diese Rechnung existiert bereits ein ZEN-Zahlungsentwurf bzw. eine ZEN-Zahlung "
                "(%s, Status: %s)." % (self.zen_draft_id, dict(ZEN_STATUSES).get(self.zen_status, self.zen_status))
            )
        if (
            ("jeeves_payment_id" in self._fields and self.jeeves_payment_id)
            and "jeeves_payment_status" in self._fields
            and self.jeeves_payment_status in ("accepted", "in-review", "scheduled", "in-progress", "completed")
        ):
            raise UserError(
                "Für diese Rechnung läuft bereits eine Jeeves-Zahlung (%s, Status: %s)."
                % (self.jeeves_payment_id, self.jeeves_payment_status)
            )

    def _zen_next_external_id(self):
        self.ensure_one()
        return "odoo-bill-%s-%s" % (self.id, (self.zen_draft_seq or 0) + 1)

    def action_open_zen_draft_wizard(self):
        self.ensure_one()
        self._zen_validate_bill_payable()
        return {
            "type": "ir.actions.act_window",
            "name": "ZEN-Zahlungsentwurf erstellen",
            "res_model": "zen.payment.draft.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_move_id": self.id},
        }

    # ------------------------------------------------------------------
    # status tracking
    # ------------------------------------------------------------------
    def _zen_sync_single_draft(self, client=None):
        """Return new status. Draft -> approved keeps the same paymentId."""
        self.ensure_one()
        if not self.zen_draft_id:
            return None
        if client is None:
            client = self.env["online.bank.statement.provider"]._zen_get_payments_client()
        old = self.zen_status
        draft = client.get_draft(self.zen_draft_id)
        payment = None
        if draft is not None:
            new = "draft"
        else:
            payment = client.get_payment(self.zen_draft_id)
            if payment is None:
                new = "deleted"
            else:
                pstatus = (payment.get("status") or "").upper()
                new = {"SETTLED": "settled", "REJECTED": "rejected"}.get(pstatus, "in_progress")
        vals = {"zen_status": new, "zen_synced_at": fields.Datetime.now()}
        if new != "error":
            vals["zen_error"] = False
        self.write(vals)
        if new != old:
            labels = dict(ZEN_STATUSES)
            self.message_post(
                body="ZEN-Status geändert: %s → %s." % (labels.get(old, old or "neu"), labels.get(new, new))
            )
        if new == "settled":
            self._zen_register_or_reconcile_settled_payment(payment or {})
        return new

    def action_zen_refresh_status(self):
        self.ensure_one()
        if not self.zen_draft_id:
            raise UserError("Für diese Rechnung gibt es keinen ZEN-Zahlungsentwurf.")
        try:
            status = self._zen_sync_single_draft()
        except (ZenPaymentError, UserError) as err:
            raise UserError(self.env._("ZEN-Status konnte nicht abgerufen werden: %s", err)) from err
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "ZEN Status",
                "message": "Aktueller Status: %s" % dict(ZEN_STATUSES).get(status, status or "unbekannt"),
                "type": "success" if status == "settled" else "info",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    def action_zen_delete_draft(self):
        self.ensure_one()
        if not self.zen_draft_id:
            raise UserError("Für diese Rechnung gibt es keinen ZEN-Zahlungsentwurf.")
        client = self.env["online.bank.statement.provider"]._zen_get_payments_client()
        try:
            status = self._zen_sync_single_draft(client=client)
            if status != "draft":
                raise UserError(
                    "Der ZEN-Entwurf kann nicht mehr gelöscht werden (Status: %s)."
                    % dict(ZEN_STATUSES).get(status, status)
                )
            client.delete_draft(self.zen_draft_id)
        except ZenPaymentError as err:
            raise UserError(self.env._("ZEN-Entwurf konnte nicht gelöscht werden: %s", err)) from err
        self.write({"zen_status": "deleted", "zen_synced_at": fields.Datetime.now()})
        self.message_post(body="ZEN-Zahlungsentwurf %s (%s) wurde gelöscht." % (self.zen_draft_id, self.zen_external_id))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "ZEN-Entwurf gelöscht",
                "message": "Entwurf %s wurde in ZEN gelöscht." % self.zen_draft_id,
                "type": "warning",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    @api.model
    def _cron_zen_sync_draft_status(self, client=None):
        bills = self.search([
            ("move_type", "=", "in_invoice"),
            ("zen_draft_id", "!=", False),
            "|",
            ("zen_status", "in", list(ZEN_ACTIVE_STATUSES)),
            "&", "&",
            ("zen_status", "=", "settled"),
            ("zen_odoo_payment_id", "!=", False),
            ("zen_statement_line_id", "=", False),
        ])
        if not bills:
            return 0
        if client is None:
            try:
                client = self.env["online.bank.statement.provider"]._zen_get_payments_client()
            except Exception as err:
                _logger.warning("ZEN draft status cron skipped: %s", err)
                return 0
        synced = 0
        for bill in bills:
            try:
                with self.env.cr.savepoint():
                    bill._zen_sync_single_draft(client=client)
                synced += 1
            except Exception as err:
                _logger.warning("Failed syncing ZEN draft %s on move %s: %s", bill.zen_draft_id, bill.id, err)
                bill.write({"zen_error": str(err)[:500], "zen_synced_at": fields.Datetime.now()})
        return synced

    # ------------------------------------------------------------------
    # booking after settlement
    # ------------------------------------------------------------------
    def _zen_journal(self):
        journals = self.env["online.bank.statement.provider"]._zen_payment_journals()
        company = self.company_id or self.env.company
        journals = journals.filtered(lambda j: j.company_id == company) or journals
        return journals[:1] or self.env["account.journal"].browse(17).exists()

    def _zen_find_matching_statement_line(self, journal, payment=None):
        """Find the imported ZEN statement line of this transfer to avoid double counting."""
        self.ensure_one()
        StLine = self.env["account.bank.statement.line"]
        if not journal:
            return StLine
        payment = payment or {}
        ids = {self.zen_draft_id or ""}
        for key in ("id", "paymentId", "originalTransactionId"):
            if payment.get(key):
                ids.add(str(payment[key]))
        ids.discard("")
        base = [("journal_id", "=", journal.id), ("amount", "<", 0)]
        for pid in ids:
            found = StLine.search(
                base + ["|", "|",
                        ("unique_import_id", "ilike", "zen:pay:" + pid),
                        ("ref", "=", pid),
                        ("move_id.narration", "ilike", "zen=" + pid)],
            )
            found = found.filtered(lambda l: not l.is_reconciled or l == self.zen_statement_line_id)
            if found:
                return found[:1]
        # Fallback: same amount + vendor/reference within a window around draft creation
        base_date = self.zen_created_at.date() if self.zen_created_at else fields.Date.context_today(self)
        candidates = StLine.search(base + [
            ("is_reconciled", "=", False),
            ("date", ">=", base_date - timedelta(days=1)),
            ("date", "<=", base_date + timedelta(days=30)),
        ])
        target = -round(self.zen_amount or self.amount_residual, 2)
        refs = [r.strip().lower() for r in (self.zen_title, self.ref) if r and r.strip()]
        partner = self.commercial_partner_id or self.partner_id
        _b, iban, _bic = partner._zen_bank_account(bank=self.partner_bank_id)
        matches = StLine
        for line in candidates:
            if abs(round(line.amount, 2) - target) > 0.01:
                continue
            text = ((line.payment_ref or "") + " " + (line.move_id.narration or "")).lower()
            ref_match = any(r in text for r in refs)
            partner_match = bool(line.partner_id and line.partner_id.commercial_partner_id == partner)
            iban_match = bool(iban and iban.lower() in text.replace(" ", ""))
            if ref_match or partner_match or iban_match:
                matches |= line
        return matches[:1] if len(matches) == 1 else StLine

    def _zen_reconcile_with_statement_line(self, st_line):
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
        partner = self.commercial_partner_id or self.partner_id
        st_line.move_id.button_draft()
        suspense_line.write({"account_id": payable_lines[0].account_id.id, "partner_id": partner.id})
        st_line.move_id.action_post()
        (payable_lines + suspense_line).reconcile()
        self.write({"zen_statement_line_id": st_line.id})
        self.message_post(
            body="ZEN-Zahlung %s ausgeführt und direkt mit Kontoauszugszeile #%s (%s) abgeglichen."
            % (self.zen_draft_id, st_line.id, st_line.journal_id.code)
        )
        return True

    def _zen_payment_liquidity_lines(self):
        """Liquidity lines of the registered payment (empty while the payment has no journal entry)."""
        self.ensure_one()
        pay = self.zen_odoo_payment_id
        if not pay or not pay.move_id:
            return self.env["account.move.line"]
        _liq, _counterpart, liquidity_lines = pay._seek_for_lines()
        return liquidity_lines.filtered(lambda l: not l.reconciled)

    def _zen_match_late_statement_line(self):
        """Statement line imported after we registered the payment: reconcile without double booking."""
        self.ensure_one()
        journal = self._zen_journal()
        st_line = self._zen_find_matching_statement_line(journal)
        if not st_line:
            return False
        liquidity = self._zen_payment_liquidity_lines()
        if liquidity:
            suspense = st_line.move_id.line_ids.filtered(
                lambda l: l.account_id == st_line.journal_id.suspense_account_id and not l.reconciled
            )
            if not suspense:
                return False
            st_line.move_id.button_draft()
            suspense.write({"account_id": liquidity[0].account_id.id, "partner_id": liquidity[0].partner_id.id})
            st_line.move_id.action_post()
            (liquidity + suspense).reconcile()
        else:
            # Payment without journal entry: the statement line books the bank movement once.
            if not self._zen_reconcile_with_statement_line(st_line):
                return False
            self.write({"zen_statement_line_id": st_line.id})
            return True
        self.write({"zen_statement_line_id": st_line.id})
        self.message_post(
            body="Importierte ZEN-Kontoauszugszeile #%s mit der Odoo-Zahlung %s abgeglichen."
            % (st_line.id, self.zen_odoo_payment_id.name)
        )
        return True

    def _zen_register_or_reconcile_settled_payment(self, payment=None):
        self.ensure_one()
        if self.zen_statement_line_id:
            return False
        if self.zen_odoo_payment_id:
            return self._zen_match_late_statement_line()
        if self.payment_state in ("paid", "reversed"):
            self.message_post(
                body="ZEN-Zahlung %s ist ausgeführt, aber die Rechnung ist in Odoo bereits bezahlt. "
                "Bitte Kontoauszug prüfen (keine doppelte Verbuchung)." % self.zen_draft_id
            )
            return False
        journal = self._zen_journal()
        if not journal:
            self.message_post(body="ZEN-Zahlung ausgeführt, aber kein ZEN-Bankjournal gefunden. Bitte manuell verbuchen.")
            return False
        st_line = self._zen_find_matching_statement_line(journal, payment)
        if st_line:
            try:
                with self.env.cr.savepoint():
                    if self._zen_reconcile_with_statement_line(st_line):
                        return True
            except Exception as err:
                _logger.warning("ZEN statement reconciliation failed for move %s: %s", self.id, err)
        outbound = journal.outbound_payment_method_line_ids.filtered(
            lambda l: l.payment_method_id.code == "manual"
        )[:1] or journal.outbound_payment_method_line_ids[:1]
        vals = {
            "journal_id": journal.id,
            "amount": min(self.zen_amount or self.amount_residual, self.amount_residual),
            "currency_id": self.currency_id.id,
            "payment_date": fields.Date.context_today(self),
            "communication": self.zen_title or self.ref or self.name,
        }
        if outbound:
            vals["payment_method_line_id"] = outbound.id
        reg = self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=self.ids
        ).create(vals)
        payments = reg._create_payments()
        payment_rec = payments[:1]
        if payment_rec:
            self.write({"zen_odoo_payment_id": payment_rec.id})
            self.message_post(
                body="ZEN-Zahlung %s ausgeführt. Odoo-Zahlung %s auf Journal %s erstellt."
                % (self.zen_draft_id, payment_rec.name, journal.code)
            )
            return True
        return False
