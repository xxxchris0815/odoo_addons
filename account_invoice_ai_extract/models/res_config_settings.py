# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    ai_invoice_extract_enabled = fields.Boolean(
        string='KI-Auslesung für Eingangsrechnungen aktivieren',
        config_parameter='account_invoice_ai_extract.enabled',
        default=True,
    )
    ai_invoice_extract_webhook_url = fields.Char(
        string='KI-Webhook-URL (n8n)',
        config_parameter='account_invoice_ai_extract.webhook_url',
    )
    ai_invoice_extract_webhook_token = fields.Char(
        string='KI-Webhook-Token',
        config_parameter='account_invoice_ai_extract.webhook_token',
    )
    ai_invoice_extract_auto_create_partner = fields.Boolean(
        string='Neue Lieferanten automatisch anlegen',
        config_parameter='account_invoice_ai_extract.auto_create_partner',
        default=True,
    )
