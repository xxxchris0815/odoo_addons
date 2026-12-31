# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..lib.zen_payments import ZenPaymentError, choose_default_option, fee_total, sanitize_title

_logger = logging.getLogger(__name__)


class ZenPaymentAccountOption(models.TransientModel):
    _name = "zen.payment.account.option"
    _description = "ZEN Quellkonto"

    wizard_id = fields.Many2one("zen.payment.draft.wizard", ondelete="cascade")
    account_id = fields.Char(required=True)
    currency_code = fields.Char(required=True)
    name = fields.Char(required=True)
    available_balance = fields.Char()

    def _compute_display_name(self):
        for rec in self:
            rec.display_name = "%s (%s, verfügbar: %s)" % (
                rec.name, rec.currency_code, rec.available_balance or "?",
            )


class ZenPaymentChargeOption(models.TransientModel):
    _name = "zen.payment.charge.option"
    _description = "ZEN Überweisungsart"

    wizard_id = fields.Many2one("zen.payment.draft.wizard", ondelete="cascade")
    charge_type = fields.Char(required=True)
    channel = fields.Char()
    fee = fields.Float()
    fee_currency = fields.Char()
    limit_exceeded = fields.Boolean()

    def _compute_display_name(self):
        for rec in self:
            rec.display_name = "%s / %s – Gebühr %.2f %s%s" % (
                rec.channel or "?", rec.charge_type, rec.fee, rec.fee_currency or "",
                " (Limit überschritten)" if rec.limit_exceeded else "",
            )


class ZenPaymentDraftWizard(models.TransientModel):
    _name = "zen.payment.draft.wizard"
    _description = "ZEN-Zahlungsentwurf erstellen"

    move_id = fields.Many2one("account.move", string="Lieferantenrechnung", required=True, readonly=True)
    partner_id = fields.Many2one("res.partner", string="Lieferant", readonly=True)
    currency_id = fields.Many2one("res.currency", string="Währung", readonly=True)
    amount = fields.Monetary(string="Betrag", currency_field="currency_id", required=True)
    reference = fields.Char(string="Verwendungszweck", required=True)
    external_id = fields.Char(string="externalId", readonly=True)

    receiver_name = fields.Char(string="Empfänger", readonly=True)
    receiver_type = fields.Char(string="Empfängertyp", readonly=True)
    receiver_account = fields.Char(string="IBAN / Konto", readonly=True)
    receiver_bic = fields.Char(string="BIC", readonly=True)
    receiver_route = fields.Char(string="Vermuteter Zahlungsweg", readonly=True)

    account_option_ids = fields.One2many("zen.payment.account.option", "wizard_id")
    account_option_id = fields.Many2one(
        "zen.payment.account.option", string="ZEN Quellkonto", domain="[('wizard_id', '=', id)]"
    )
    charge_option_ids = fields.One2many("zen.payment.charge.option", "wizard_id")
    charge_option_id = fields.Many2one(
        "zen.payment.charge.option", string="Überweisungsart", domain="[('wizard_id', '=', id)]"
    )
    precalc_summary = fields.Text(string="Vorberechnung (Gebühren)", readonly=True)
    precheck_error = fields.Text(string="Prüfhinweis", readonly=True)
    warning = fields.Text(string="Hinweis", readonly=True)
    can_confirm = fields.Boolean(compute="_compute_can_confirm")

    @api.depends("precheck_error", "account_option_id", "charge_option_id", "amount")
    def _compute_can_confirm(self):
        for wiz in self:
            wiz.can_confirm = bool(
                not wiz.precheck_error and wiz.account_option_id and wiz.charge_option_id and wiz.amount > 0
            )

    def _zen_client(self):
        return self.env["online.bank.statement.provider"]._zen_get_payments_client()

    @api.model
    def default_get(self, fields_list):
        vals = super().default_get(fields_list)
        move_id = vals.get("move_id") or self.env.context.get("default_move_id")
        if not move_id:
            return vals
        move = self.env["account.move"].browse(move_id)
        move._zen_validate_bill_payable()
        partner = move.commercial_partner_id or move.partner_id
        vals.update({
            "move_id": move.id,
            "partner_id": partner.id,
            "currency_id": move.currency_id.id,
            "amount": move.amount_residual,
            "reference": sanitize_title(move.ref or move.name or ""),
            "external_id": move._zen_next_external_id(),
        })
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if not self.env.context.get("zen_skip_auto_populate"):
            for rec in records:
                rec._populate(client=self.env.context.get("zen_client"))
        return records

    def _receiver(self):
        self.ensure_one()
        move = self.move_id
        partner = move.commercial_partner_id or move.partner_id
        return partner._zen_receiver_data(bank=move.partner_bank_id, currency=move.currency_id.name)

    def _populate(self, client=None):
        self.ensure_one()
        move = self.move_id
        data = self._receiver()
        rec = data["receiver"]
        self.write({
            "receiver_name": rec.get("companyName") or " ".join(
                p for p in (rec.get("firstName"), rec.get("lastName")) if p
            ),
            "receiver_type": "Firma" if rec.get("type") == "BUSINESS" else "Privatperson",
            "receiver_account": data["account"],
            "receiver_bic": data["bic"],
            "receiver_route": data["route"],
            "warning": "\n".join(data["warnings"]) or False,
        })
        if data["missing"]:
            self.precheck_error = (
                "Empfängerdaten unvollständig. Bitte am Lieferanten ergänzen:\n- " + "\n- ".join(data["missing"])
            )
            return
        if client is None:
            try:
                client = self._zen_client()
            except UserError as err:
                self.precheck_error = str(err)
                return
        try:
            accounts = client.list_accounts()
        except ZenPaymentError as err:
            self.precheck_error = "ZEN-Konten konnten nicht geladen werden: %s" % err
            return
        self.account_option_ids.unlink()
        options = self.env["zen.payment.account.option"]
        for acc in accounts:
            options |= self.env["zen.payment.account.option"].create({
                "wizard_id": self.id,
                "account_id": acc.get("accountId") or acc.get("id") or "",
                "currency_code": (acc.get("currencyCode") or acc.get("currency") or "").upper(),
                "name": acc.get("alias") or acc.get("productName") or "ZEN Konto",
                "available_balance": str(acc.get("availableBalance") or acc.get("balance") or ""),
            })
        bill_curr = (move.currency_id.name or "").upper()
        match = options.filtered(lambda o: o.currency_code == bill_curr)[:1]
        if not match:
            self.precheck_error = (
                "Kein ZEN-Konto in der Rechnungswährung %s vorhanden (vorhanden: %s)."
                % (bill_curr, ", ".join(sorted(set(options.mapped("currency_code")))) or "keine")
            )
            return
        self.account_option_id = match
        self._precalculate(client=client)

    def _precalculate(self, client=None):
        self.ensure_one()
        if client is None:
            client = self._zen_client()
        data = self._receiver()
        rec = data["receiver"]
        self.charge_option_ids.unlink()
        self.charge_option_id = False
        try:
            calc = client.precalculate(
                amount=self.amount,
                currency=self.currency_id.name,
                account_number=data["account"],
                receiver_type=rec["type"],
                bic=data["bic"] or None,
            )
        except ZenPaymentError as err:
            self.precheck_error = "ZEN-Vorberechnung fehlgeschlagen: %s" % err
            return
        code = (calc.get("code") or "").upper()
        if code != "OK":
            hints = {
                "BIC_REQUIRED": "Bitte BIC am Bankkonto des Lieferanten ergänzen.",
                "BIC_OR_ROUTING_CODE_REQUIRED": "Bitte BIC am Bankkonto des Lieferanten ergänzen.",
                "NO_CHANNELS_AVAILABLE": "ZEN bietet für diese Empfängerdaten keinen Zahlungsweg an.",
            }
            self.precheck_error = "ZEN-Vorberechnung: %s. %s" % (code or "unbekannt", hints.get(code, ""))
            return
        options = calc.get("chargeTypesData") or []
        created = self.env["zen.payment.charge.option"]
        lines = []
        for opt in options:
            fee_cur = ""
            for fee in opt.get("fees") or []:
                fee_cur = (fee.get("amount") or {}).get("currency") or fee_cur
            limit_exceeded = bool((opt.get("singleTransactionLimit") or {}).get("limitExceeded"))
            created |= self.env["zen.payment.charge.option"].create({
                "wizard_id": self.id,
                "charge_type": opt.get("name") or "",
                "channel": opt.get("channel") or "",
                "fee": fee_total(opt),
                "fee_currency": fee_cur or self.currency_id.name,
                "limit_exceeded": limit_exceeded,
            })
            lines.append("%s / %s: Gebühr %.2f %s%s" % (
                opt.get("channel") or "?", opt.get("name") or "?", fee_total(opt),
                fee_cur or self.currency_id.name, " (Limit überschritten)" if limit_exceeded else "",
            ))
        periodic = calc.get("periodicLimit") or {}
        if periodic.get("limitExceeded"):
            self.precheck_error = "Das periodische ZEN-Limit ist überschritten."
            return
        default = choose_default_option(options)
        if default:
            self.charge_option_id = created.filtered(
                lambda c: c.charge_type == default.get("name") and c.channel == (default.get("channel") or "")
            )[:1]
        self.precalc_summary = "\n".join(lines) or "Keine Überweisungsart verfügbar."
        if not created:
            self.precheck_error = "ZEN hat keine Überweisungsart zurückgegeben."
            return
        self.precheck_error = False
        # SWIFT needs address: check against the actual channel
        if self.charge_option_id and (self.charge_option_id.channel or "").upper() == "SWIFT":
            addr = rec.get("address") or {}
            if not all(addr.get(k) for k in ("addressLine", "postCode", "city", "country")):
                self.precheck_error = "SWIFT-Überweisung: Die Adresse des Lieferanten (Straße, PLZ, Ort, Land) ist erforderlich."

    def action_recalculate(self):
        self.ensure_one()
        if self.amount <= 0:
            raise UserError("Der Betrag muss größer als 0 sein.")
        if self.amount > self.move_id.amount_residual + 0.001:
            raise UserError("Der Betrag darf den offenen Restbetrag nicht überschreiten.")
        self._precalculate()
        return self._reopen()

    def _reopen(self):
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def _build_body(self):
        self.ensure_one()
        data = self._receiver()
        receiver = dict(data["receiver"])
        channel = (self.charge_option_id.channel or "").upper()
        if channel != "SWIFT" and data["route"] != "SWIFT":
            # address optional for SEPA; keep it only if complete
            addr = receiver.get("address")
            if addr and not all(addr.get(k) for k in ("addressLine", "postCode", "city", "country")):
                receiver.pop("address", None)
        return {
            "accountId": self.account_option_id.account_id,
            "externalId": self.external_id,
            "amount": {"value": round(self.amount, 2), "currency": self.currency_id.name},
            "title": sanitize_title(self.reference),
            "chargeType": self.charge_option_id.charge_type,
            "receiver": receiver,
        }

    def action_create_draft(self, client=None):
        self.ensure_one()
        move = self.move_id
        # Reserve the sequence number in its own committed transaction: ZEN keeps every
        # externalId forever (also of deleted/rejected drafts and failed requests), so a
        # number must never be handed out twice, even if this request fails later.
        with self.env.registry.cursor() as cr:
            cr.execute(
                "UPDATE account_move SET zen_draft_seq = COALESCE(zen_draft_seq, 0) + 1 "
                "WHERE id = %s RETURNING zen_draft_seq",
                (move.id,),
            )
            row = cr.fetchone()
        if row is None:
            # Bill not committed yet (e.g. created in the same transaction): reserve locally.
            self.env.cr.execute(
                "UPDATE account_move SET zen_draft_seq = COALESCE(zen_draft_seq, 0) + 1 "
                "WHERE id = %s RETURNING zen_draft_seq",
                (move.id,),
            )
            row = self.env.cr.fetchone()
        seq = row[0]
        external_id = "odoo-bill-%s-%s" % (move.id, seq)
        self.external_id = external_id
        # lock the bill row so concurrent clicks cannot create two drafts
        self.env.cr.execute("SELECT id FROM account_move WHERE id = %s FOR UPDATE", (move.id,))
        move.invalidate_recordset()
        move._zen_validate_bill_payable()
        if not self.can_confirm:
            raise UserError(self.precheck_error or "Bitte Quellkonto und Überweisungsart wählen.")
        if self.amount <= 0 or self.amount > move.amount_residual + 0.001:
            raise UserError("Der Betrag muss größer als 0 sein und darf den Restbetrag nicht überschreiten.")
        if self.account_option_id.currency_code != (self.currency_id.name or "").upper():
            raise UserError("Die Währung des ZEN-Quellkontos muss der Rechnungswährung entsprechen.")
        data = self._receiver()
        if data["missing"]:
            raise UserError("Empfängerdaten unvollständig:\n- " + "\n- ".join(data["missing"]))
        body = self._build_body()
        if client is None:
            client = self._zen_client()
        try:
            result = client.create_draft(body)
        except ZenPaymentError as err:
            raise UserError(self.env._("ZEN-Zahlungsentwurf konnte nicht erstellt werden: %s", err)) from err
        draft_id = result["paymentId"]
        move.write({
            "zen_draft_id": draft_id,
            "zen_external_id": external_id,
            "zen_status": "draft",
            "zen_account_id": self.account_option_id.account_id,
            "zen_account_label": self.account_option_id.display_name,
            "zen_amount": self.amount,
            "zen_charge_type": self.charge_option_id.charge_type,
            "zen_channel": self.charge_option_id.channel,
            "zen_fee": "%.2f %s" % (self.charge_option_id.fee, self.charge_option_id.fee_currency or ""),
            "zen_title": body["title"],
            "zen_error": False,
            "zen_created_at": fields.Datetime.now(),
            "zen_synced_at": fields.Datetime.now(),
        })
        move.message_post(
            body=(
                "ZEN-Zahlungsentwurf erstellt: %s (externalId %s), %.2f %s an %s, %s, Quellkonto %s. "
                "Der Entwurf muss in my.zen.com unter Überweisungen > Überweisungen zur Freigabe freigegeben werden. "
                "Es wurde kein Geld bewegt."
            ) % (
                draft_id, external_id, self.amount, self.currency_id.name, self.receiver_name or "",
                "%s/%s" % (self.charge_option_id.channel, self.charge_option_id.charge_type),
                self.account_option_id.display_name,
            )
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "ZEN-Zahlungsentwurf erstellt",
                "message": "Entwurf %s wartet auf Freigabe in my.zen.com." % draft_id,
                "type": "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }
