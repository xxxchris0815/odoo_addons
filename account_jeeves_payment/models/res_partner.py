# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

from ..lib.jeeves_payments_mcp import (
    SEPA_COUNTRIES,
    JeevesPaymentMCPError,
    beneficiary_display_name,
    country_alpha2_to_alpha3,
    find_matching_payment_method,
    format_phone_for_jeeves,
    iban_country,
    iban_last4,
    match_beneficiary,
    normalize_iban,
    validate_against_schema,
)

_logger = logging.getLogger(__name__)


class ResPartner(models.Model):
    _inherit = "res.partner"

    jeeves_beneficiary_id = fields.Char(
        string="Jeeves Empfänger-ID",
        index=True,
        copy=False,
        help="UUID des Zahlungsempfängers (Beneficiary) in der Jeeves Payments API.",
    )
    jeeves_beneficiary_name = fields.Char(
        string="Jeeves Empfängername",
        copy=False,
        readonly=True,
    )
    jeeves_payment_method_id = fields.Char(
        string="Jeeves Zahlungsmethode-ID",
        copy=False,
        readonly=True,
    )
    jeeves_payment_method_type = fields.Char(
        string="Jeeves Zahlungsweg",
        copy=False,
        readonly=True,
    )
    jeeves_payment_method_iban_last4 = fields.Char(
        string="Jeeves Konto (letzte 4)",
        copy=False,
        readonly=True,
    )
    jeeves_beneficiary_synced_at = fields.Datetime(
        string="Jeeves zuletzt geprüft",
        copy=False,
        readonly=True,
    )
    jeeves_beneficiary_status = fields.Selection(
        selection=[
            ("not_linked", "Nicht verknüpft"),
            ("linked", "Verknüpft"),
            ("iban_mismatch", "IBAN abweichend"),
        ],
        string="Jeeves Status",
        compute="_compute_jeeves_beneficiary_status",
    )

    @api.depends(
        "jeeves_beneficiary_id",
        "jeeves_payment_method_id",
        "jeeves_payment_method_iban_last4",
        "bank_ids.acc_number",
        "bank_ids.sanitized_acc_number",
    )
    def _compute_jeeves_beneficiary_status(self):
        for partner in self:
            if not (partner.jeeves_beneficiary_id or "").strip():
                partner.jeeves_beneficiary_status = "not_linked"
                continue
            saved_last4 = (partner.jeeves_payment_method_iban_last4 or "").strip().upper()
            partner_last4s = {
                iban_last4(b.sanitized_acc_number or b.acc_number)
                for b in partner.bank_ids
                if (b.sanitized_acc_number or b.acc_number)
            }
            if saved_last4 and partner_last4s and saved_last4 not in partner_last4s:
                partner.jeeves_beneficiary_status = "iban_mismatch"
            elif not (partner.jeeves_payment_method_id or "").strip():
                partner.jeeves_beneficiary_status = "iban_mismatch"
            else:
                partner.jeeves_beneficiary_status = "linked"

    def _jeeves_primary_bank(self, bank=None):
        self.ensure_one()
        partner = self.commercial_partner_id or self
        chosen = bank if bank and (bank.sanitized_acc_number or bank.acc_number) else None
        if not chosen:
            chosen = partner.bank_ids.filtered(
                lambda b: bool((b.sanitized_acc_number or b.acc_number or "").strip())
            )[:1]
        iban = normalize_iban(chosen.sanitized_acc_number or chosen.acc_number) if chosen else ""
        bic = ((chosen.bank_bic or (chosen.bank_id.bic if chosen.bank_id else "")) or "").strip().upper() if chosen else ""
        return chosen, iban, bic

    def _jeeves_split_individual_name(self, name):
        parts = (name or "").strip().split()
        if len(parts) >= 2:
            return parts[0], " ".join(parts[1:])
        if len(parts) == 1:
            return parts[0], ""
        return "", ""

    def _jeeves_link_from_beneficiary(self, ben, preferred_iban=""):
        self.ensure_one()
        pm = find_matching_payment_method(ben, preferred_iban) if preferred_iban else None
        if not pm and ben.get("paymentMethods"):
            pm = ben["paymentMethods"][0]
        vals = {
            "jeeves_beneficiary_id": ben.get("beneficiaryId") or "",
            "jeeves_beneficiary_name": beneficiary_display_name(ben),
            "jeeves_payment_method_id": (pm or {}).get("paymentMethodId") or "",
            "jeeves_payment_method_type": (pm or {}).get("paymentMethod") or "",
            "jeeves_payment_method_iban_last4": iban_last4((pm or {}).get("accountNumber")),
            "jeeves_beneficiary_synced_at": fields.Datetime.now(),
        }
        self.write(vals)
        return pm

    def _jeeves_pick_schema(self, schemas, dest_country, dest_currency):
        if not schemas:
            return None
        preferred = []
        if dest_currency == "EUR" and dest_country in SEPA_COUNTRIES:
            preferred = ["SEPA", "sepa"]
        elif dest_currency == "USD" and dest_country == "US":
            preferred = ["ACH", "WIRE", "SWIFT"]
        for pref in preferred:
            for sch in schemas:
                if (sch.get("paymentMethod") or "").upper() == pref.upper():
                    return sch
        return schemas[0]

    def _jeeves_build_corridor_payloads(self, partner, iban, bic, pm_schema):
        account_name = (partner.name or "").strip()
        banking_info = {}
        for fdef in pm_schema.get("fields") or []:
            fname = fdef.get("fieldName")
            if fname == "accountName":
                banking_info[fname] = account_name
            elif fname == "iban":
                banking_info[fname] = iban
            elif fname in ("bic", "swiftCode", "swift"):
                if bic:
                    banking_info[fname] = bic
            elif fname == "accountNumber":
                banking_info[fname] = iban

        street = " ".join(
            p for p in [(partner.street or "").strip(), (partner.street2 or "").strip()] if p
        )
        country_a3 = country_alpha2_to_alpha3(partner.country_id.code if partner.country_id else "")
        state_val = ""
        if partner.state_id:
            state_val = (partner.state_id.code or partner.state_id.name or "").strip()
        raw_phone = (partner.phone or "").strip()
        if not raw_phone and "mobile" in partner._fields:
            raw_phone = (partner.mobile or "").strip()
        phone_val = format_phone_for_jeeves(raw_phone)
        contact_map = {
            "streetAddress": street,
            "countryCode": country_a3,
            "state": state_val,
            "city": (partner.city or "").strip(),
            "postcode": (partner.zip or "").strip(),
            "phoneNumber": phone_val,
            "emailAddress": (partner.email or "").strip(),
        }
        contact_info = {}
        for fdef in pm_schema.get("contactFields") or []:
            fname = fdef.get("fieldName")
            if fname in contact_map and contact_map[fname]:
                contact_info[fname] = contact_map[fname]
        return banking_info, contact_info

    def _jeeves_sync_or_create_beneficiary(self, client=None, bank=None, currency_code=None):
        """Find existing Jeeves beneficiary (IBAN first, then name) or create one."""
        self.ensure_one()
        partner = self.commercial_partner_id or self
        if client is None:
            client = self.env["online.bank.statement.provider"]._jeeves_get_payments_client()

        chosen_bank, norm_iban, bic = partner._jeeves_primary_bank(bank=bank)
        dest_country = (
            iban_country(norm_iban)
            or (partner.country_id.code.upper() if partner.country_id and partner.country_id.code else "")
        )
        dest_currency = (
            (currency_code or "").upper()
            or (chosen_bank.currency_id.name.upper() if chosen_bank and chosen_bank.currency_id else "")
            or (partner.company_id.currency_id.name.upper() if partner.company_id else "EUR")
        )

        # 1. Always search existing beneficiaries first (IBAN primary, then name)
        try:
            beneficiaries = client.list_beneficiaries()
        except JeevesPaymentMCPError as err:
            raise UserError(self.env._("Jeeves-Empfänger konnten nicht geladen werden: %s", err)) from err

        matched_ben, _matched_pm, match_kind = match_beneficiary(
            beneficiaries,
            iban=norm_iban,
            name=partner.name,
            bank_country=dest_country,
        )
        if matched_ben:
            ben_id = matched_ben.get("beneficiaryId")
            try:
                fresh = client.get_beneficiary(ben_id) if ben_id else matched_ben
            except JeevesPaymentMCPError:
                fresh = matched_ben
            linked_pm = partner._jeeves_link_from_beneficiary(fresh, preferred_iban=norm_iban)
            iban_ok = bool(norm_iban and linked_pm and iban_last4(linked_pm.get("accountNumber")) == iban_last4(norm_iban))
            if match_kind == "iban":
                msg = (
                    f"Bestehender Jeeves-Empfänger anhand der IBAN verknüpft: "
                    f"{partner.jeeves_beneficiary_name} ({partner.jeeves_beneficiary_id})."
                )
                notif_type = "success"
            elif iban_ok:
                msg = (
                    f"Bestehender Jeeves-Empfänger anhand des Namens und der IBAN verknüpft: "
                    f"{partner.jeeves_beneficiary_name} ({partner.jeeves_beneficiary_id})."
                )
                notif_type = "success"
            else:
                msg = (
                    f"Bestehender Jeeves-Empfänger per Name gefunden und verknüpft "
                    f"({partner.jeeves_beneficiary_name}), aber die IBAN in Odoo stimmt "
                    f"nicht mit der Zahlungsmethode in Jeeves ({(linked_pm or {}).get('accountNumber') or 'keine'}) überein. "
                    f"Bitte Bankverbindung prüfen!"
                )
                notif_type = "warning"
            partner.message_post(body=msg)
            return {
                "action": "linked",
                "match_kind": match_kind,
                "iban_matches": iban_ok,
                "message": msg,
                "notification_type": notif_type,
            }

        # 2. No existing beneficiary -> validate required data against corridor schema
        pre_errors = []
        if not (partner.name or "").strip():
            pre_errors.append("Name des Lieferanten fehlt")
        if not norm_iban:
            pre_errors.append("Bankverbindung / IBAN am Lieferanten fehlt")
        if not dest_country:
            pre_errors.append("Land (aus IBAN oder Adresse) fehlt")

        entity_type = "business" if partner.is_company else "individual"
        first_name, last_name = ("", "")
        if entity_type == "individual":
            first_name, last_name = partner._jeeves_split_individual_name(partner.name)
            if not first_name or not last_name:
                pre_errors.append("Für Privatpersonen werden Vor- und Nachname benötigt")

        if pre_errors:
            raise UserError(
                "Lieferant kann nicht in Jeeves angelegt werden. Folgende Angaben fehlen:\n- "
                + "\n- ".join(pre_errors)
            )

        try:
            schemas = client.list_beneficiary_schemas(
                source_currency=dest_currency,
                product_account_type="self-funded",
                destination_country=dest_country,
                destination_currency=dest_currency,
                entity_type=entity_type,
            )
        except JeevesPaymentMCPError as err:
            raise UserError(
                self.env._("Jeeves-Schema für Korridor %s/%s konnte nicht geladen werden: %s", dest_country, dest_currency, err)
            ) from err

        pm_schema = partner._jeeves_pick_schema(schemas, dest_country, dest_currency)
        if not pm_schema:
            raise UserError(
                self.env._("Jeeves unterstützt keinen Zahlungsweg für %s/%s (%s).", dest_country, dest_currency, entity_type)
            )

        banking_info, contact_info = partner._jeeves_build_corridor_payloads(
            partner, norm_iban, bic, pm_schema
        )
        schema_errors = validate_against_schema(pm_schema, banking_info, contact_info)
        if schema_errors:
            pm_label = pm_schema.get("paymentMethod") or "?"
            raise UserError(
                f"Lieferant kann nicht in Jeeves angelegt werden ({pm_label}, {dest_country}/{dest_currency}). "
                f"Bitte fehlende oder ungültige Felder ergänzen:\n- "
                + "\n- ".join(schema_errors)
            )

        # 3. Create beneficiary, then attach payment method
        try:
            created_ben = client.create_beneficiary(
                entity_type=entity_type,
                bank_country=dest_country,
                bank_currency=dest_currency,
                name=partner.name.strip() if entity_type == "business" else None,
                first_name=first_name if entity_type == "individual" else None,
                last_name=last_name if entity_type == "individual" else None,
            )
            ben_id = created_ben.get("beneficiaryId")
            if not ben_id:
                raise JeevesPaymentMCPError(f"Keine beneficiaryId in Antwort: {created_ben}")
            created_pm = client.create_payment_method(
                beneficiary_id=ben_id,
                payment_method=pm_schema.get("paymentMethod"),
                banking_information=banking_info,
                contact_information=contact_info,
            )
        except JeevesPaymentMCPError as err:
            raise UserError(self.env._("Fehler beim Anlegen in Jeeves: %s", err)) from err

        pm_id = created_pm.get("paymentMethodId") or ""
        pm_type = created_pm.get("paymentMethod") or pm_schema.get("paymentMethod") or ""
        partner.write(
            {
                "jeeves_beneficiary_id": ben_id,
                "jeeves_beneficiary_name": partner.name.strip(),
                "jeeves_payment_method_id": pm_id,
                "jeeves_payment_method_type": pm_type,
                "jeeves_payment_method_iban_last4": iban_last4(norm_iban),
                "jeeves_beneficiary_synced_at": fields.Datetime.now(),
            }
        )
        msg = (
            f"Neuer Empfänger in Jeeves angelegt: {partner.name} "
            f"(Beneficiary-ID: {ben_id}, Zahlungsweg: {pm_type}, Konto ••••{iban_last4(norm_iban)})."
        )
        partner.message_post(body=msg)
        return {
            "action": "created",
            "match_kind": "none",
            "iban_matches": True,
            "message": msg,
            "notification_type": "success",
        }

    def action_jeeves_sync_or_create_beneficiary(self):
        self.ensure_one()
        result = self._jeeves_sync_or_create_beneficiary()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Jeeves Empfänger",
                "message": result["message"],
                "type": result["notification_type"],
                "sticky": result["notification_type"] != "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }
