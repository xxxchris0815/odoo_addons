# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, models
from odoo.exceptions import UserError

from ..lib.zen_payments import (
    ZEN_DEFAULT_API_BASE,
    ZenPaymentConfigError,
    ZenPaymentsClient,
)


class OnlineBankStatementProvider(models.Model):
    _inherit = "online.bank.statement.provider"

    def _zen_payments_client(self):
        """Draft-capable client using the same API key and mTLS cert as the statement import."""
        self.ensure_one()
        if self.service != "zen":
            raise UserError(self.env._("Dieser Provider ist kein ZEN.COM-Provider."))
        try:
            tls = self._zen_tls()
        except UserError as err:
            raise UserError(str(err)) from err
        try:
            return ZenPaymentsClient(
                self.password,
                api_base=self.api_base or ZEN_DEFAULT_API_BASE,
                tls=tls,
            )
        except ZenPaymentConfigError as err:
            raise UserError(str(err)) from err

    @api.model
    def _zen_find_provider(self):
        providers = self.search([("service", "=", "zen")])
        company = self.env.company
        same = providers.filtered(
            lambda p: not p.journal_id.company_id or p.journal_id.company_id == company
        )
        provider = (same or providers)[:1]
        if not provider:
            raise UserError(
                self.env._(
                    "Kein ZEN.COM-Provider gefunden (Buchhaltung > Konfiguration > "
                    "Online-Kontoauszug-Provider)."
                )
            )
        return provider

    @api.model
    def _zen_get_payments_client(self):
        return self._zen_find_provider()._zen_payments_client()

    @api.model
    def _zen_payment_journals(self):
        return self.search([("service", "=", "zen")]).mapped("journal_id")
