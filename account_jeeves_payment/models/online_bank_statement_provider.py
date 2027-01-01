# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, models
from odoo.exceptions import UserError

from ..lib.jeeves_payments_mcp import (
    JEEVES_MCP_URL,
    JeevesPaymentsMCPClient,
    default_http_request,
)


class OnlineBankStatementProvider(models.Model):
    _inherit = "online.bank.statement.provider"

    def _jeeves_payments_client(self):
        self.ensure_one()
        if not self.password:
            raise UserError(
                self.env._("Auf dem Jeeves-Bankprovider ist kein MCP API-Key hinterlegt.")
            )
        return JeevesPaymentsMCPClient(
            self.password,
            mcp_url=self.api_base or JEEVES_MCP_URL,
            http_request=default_http_request,
        )

    @api.model
    def _jeeves_get_payments_client(self):
        provider = self._jeeves_find_provider()
        return provider._jeeves_payments_client()

    @api.model
    def _jeeves_find_journal_for_funding_account(self, funding_account_id="", currency_code=""):
        """Return the Odoo bank journal mapped to a Jeeves funding account / currency."""
        company = self.env.company
        providers = self.search([("service", "=", "jeeves")])
        company_providers = providers.filtered(
            lambda p: not p.journal_id.company_id or p.journal_id.company_id == company
        )
        if funding_account_id:
            by_acct = company_providers.filtered(
                lambda p: (p.username or "").strip() == funding_account_id.strip()
            )
            if by_acct:
                return by_acct[0].journal_id
        if currency_code:
            code = currency_code.strip().upper()
            by_curr = company_providers.filtered(
                lambda p: p._jeeves_journal_currency().upper() == code
            )
            if by_curr:
                return by_curr[0].journal_id
        return company_providers[:1].journal_id if company_providers else self.env["account.journal"]
