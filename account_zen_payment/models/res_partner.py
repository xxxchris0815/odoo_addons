# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, fields, models

from ..lib.zen_payments import (
    PURPOSE_CODE_COUNTRIES,
    SEPA_COUNTRIES,
    bic_is_valid,
    iban_country,
    iban_is_valid,
    looks_like_iban,
    normalize_account,
    split_person_name,
)


class ResPartner(models.Model):
    _inherit = "res.partner"

    zen_receiver_status = fields.Selection(
        selection=[
            ("unchecked", "Nicht geprüft"),
            ("ok", "Vollständig"),
            ("incomplete", "Unvollständig"),
        ],
        string="ZEN-Daten",
        default="unchecked",
        copy=False,
        readonly=True,
    )
    zen_receiver_checked_at = fields.Datetime(
        string="ZEN-Daten geprüft am", copy=False, readonly=True
    )
    zen_receiver_note = fields.Text(string="ZEN-Daten Hinweis", copy=False, readonly=True)

    def _zen_partner(self):
        self.ensure_one()
        return self.commercial_partner_id or self

    def _zen_bank_account(self, bank=None):
        self.ensure_one()
        partner = self._zen_partner()
        chosen = bank if bank and (bank.sanitized_acc_number or bank.acc_number) else None
        if not chosen and self != partner:
            chosen = self.bank_ids.filtered(lambda b: b.sanitized_acc_number or b.acc_number)[:1]
        if not chosen:
            chosen = partner.bank_ids.filtered(lambda b: b.sanitized_acc_number or b.acc_number)[:1]
        account = normalize_account(chosen.sanitized_acc_number or chosen.acc_number) if chosen else ""
        bic = ""
        if chosen:
            bic = (chosen.bank_bic or (chosen.bank_id.bic if chosen.bank_id else "") or "")
            bic = bic.replace(" ", "").upper()
        return chosen, account, bic

    def _zen_receiver_data(self, bank=None, currency=None):
        """Build the ZEN receiver object from Odoo vendor data and list problems.

        Returns dict(receiver, missing, warnings, route, account, bic, bank).
        route is a local hint ("SEPA"/"SWIFT"); ZEN's precalculation is authoritative.
        """
        self.ensure_one()
        partner = self._zen_partner()
        chosen, account, bic = partner._zen_bank_account(bank=bank)
        missing: list[str] = []
        warnings: list[str] = []

        is_company = bool(partner.is_company)
        name = (partner.name or "").strip()
        if not name:
            missing.append("Name des Lieferanten fehlt")

        if not account:
            missing.append("Bankverbindung (IBAN/Kontonummer) am Lieferanten fehlt")
        elif looks_like_iban(account) and not iban_is_valid(account):
            missing.append("IBAN %s hat eine ungültige Prüfziffer" % account)
        elif not looks_like_iban(account) and not (6 <= len(account) <= 34 and account.isalnum()):
            missing.append("Kontonummer %s hat ein ungültiges Format (6-34 Buchstaben/Ziffern)" % account)

        country = iban_country(account) or (partner.country_id.code or "").upper()
        currency = (currency or "").upper()
        sepa = bool(country in SEPA_COUNTRIES and (not currency or currency == "EUR") and looks_like_iban(account))
        route = "SEPA" if sepa else "SWIFT"

        if bic and not bic_is_valid(bic):
            missing.append("BIC %s hat ein ungültiges Format" % bic)
        if not bic:
            if route == "SWIFT" or not looks_like_iban(account):
                missing.append("BIC der Empfängerbank fehlt (für SWIFT erforderlich)")
            else:
                warnings.append("BIC fehlt (für SEPA meist nicht nötig, ZEN meldet es bei Bedarf)")

        street = " ".join(p for p in [(partner.street or "").strip(), (partner.street2 or "").strip()] if p)
        address = {
            "addressLine": street,
            "postCode": (partner.zip or "").strip(),
            "city": (partner.city or "").strip(),
            "country": (partner.country_id.code or "").upper(),
        }
        address_missing = [
            label for key, label in (
                ("addressLine", "Straße"),
                ("postCode", "PLZ"),
                ("city", "Ort"),
                ("country", "Land"),
            ) if not address[key]
        ]
        if address_missing:
            if route == "SWIFT":
                missing.append("Adresse unvollständig (für SWIFT erforderlich): " + ", ".join(address_missing))
            else:
                warnings.append("Adresse unvollständig: " + ", ".join(address_missing) + " (nur für SWIFT nötig)")

        if country in PURPOSE_CODE_COUNTRIES:
            warnings.append("Überweisungen nach %s benötigen einen Purpose Code (derzeit nicht unterstützt)" % country)

        receiver = {
            "type": "BUSINESS" if is_company else "INDIVIDUAL",
            "accountNumber": account,
        }
        if is_company:
            receiver["companyName"] = name[:150]
        else:
            first, last = split_person_name(name)
            if not first or not last:
                missing.append("Für Privatpersonen werden Vor- und Nachname benötigt")
            receiver["firstName"] = first
            receiver["lastName"] = last
        if bic:
            receiver["bic"] = bic
        if not address_missing or route == "SWIFT":
            if any(address.values()):
                receiver["address"] = address
        return {
            "receiver": receiver,
            "missing": missing,
            "warnings": warnings,
            "route": route,
            "account": account,
            "bic": bic,
            "bank": chosen,
            "partner": partner,
        }

    def action_zen_check_receiver(self):
        self.ensure_one()
        data = self._zen_receiver_data()
        partner = data["partner"]
        ok = not data["missing"]
        lines = []
        if ok:
            lines.append("ZEN-Daten vollständig (%s, %s)." % (
                data["route"], "Firma" if data["receiver"]["type"] == "BUSINESS" else "Privatperson"))
        else:
            lines.append("ZEN-Daten unvollständig:")
            lines.extend("- " + m for m in data["missing"])
        if data["warnings"]:
            lines.append("Hinweise:")
            lines.extend("- " + w for w in data["warnings"])
        lines.append("Empfängerkonto: %s%s" % (data["account"] or "-", (" / BIC " + data["bic"]) if data["bic"] else ""))
        note = "\n".join(lines)
        partner.write({
            "zen_receiver_status": "ok" if ok else "incomplete",
            "zen_receiver_checked_at": fields.Datetime.now(),
            "zen_receiver_note": note,
        })
        partner.message_post(body=note.replace("\n", "<br/>"))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "ZEN-Daten prüfen",
                "message": note,
                "type": "success" if ok and not data["warnings"] else ("warning" if ok else "danger"),
                "sticky": not ok or bool(data["warnings"]),
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }
