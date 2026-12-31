# -*- coding: utf-8 -*-
{
    'name': 'KI-Rechnungsauslesung (Eingangsrechnungen)',
    'version': '19.0.1.0.0',
    'category': 'Accounting/Accounting',
    'summary': 'Automatisches KI-Auslesen von Eingangsrechnungen aus E-Mails (PDF, Bild, Word, E-Mail-Text)',
    'author': 'EXPECT MAGIC LLC',
    'license': 'LGPL-3',
    'depends': ['account', 'mail'],
    'data': [
        'data/ir_cron_data.xml',
        'views/account_move_views.xml',
        'views/res_config_settings_views.xml',
    ],
    'installable': True,
    'application': False,
}
