# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
{
    "name": "Jeeves Payments for Vendor Bills",
    "version": "19.0.1.0.0",
    "category": "Accounting/Payment",
    "summary": "Create and track Jeeves Payments API transfers from vendor bills",
    "author": "Expect Magic",
    "license": "AGPL-3",
    "depends": [
        "account",
        "account_statement_import_jeeves",
    ],
    "data": [
        "security/ir.model.access.csv",
        "data/ir_cron.xml",
        "views/res_partner_views.xml",
        "views/account_move_views.xml",
        "wizards/jeeves_payment_wizard_views.xml",
    ],
    "installable": True,
    "application": False,
}
