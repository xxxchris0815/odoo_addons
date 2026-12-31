# -*- coding: utf-8 -*-
import base64
import io
import logging
import re
import zipfile
from datetime import datetime
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup
from markupsafe import Markup, escape
from PIL import Image

from odoo import Command, api, fields, models, _
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

IMAGE_ALLOWED_MIMES = {
    'image/jpeg',
    'image/jpg',
    'image/png',
    'image/webp',
    'image/tiff',
    'image/heic',
    'image/heif',
}
IMAGE_REJECTED_MIMES = {
    'image/gif',
    'image/svg+xml',
    'image/x-icon',
    'image/vnd.microsoft.icon',
}
LOGO_NAME_RE = re.compile(
    r'(logo|icon|signatur|signature|banner|facebook|instagram|linkedin|twitter|whatsapp|youtube|xing|tiktok|pinterest|footer|header|badge|avatar)',
    re.IGNORECASE,
)
LEGAL_SUFFIX_RE = re.compile(
    r'\b(gmbh\s*&\s*co\.?\s*kg|gmbh|ug\s*\(haftungsbeschr[äa]nkt\)|ug|ag|kg|ohg|gbr|e\.?\s*k\.?|llc|l\.l\.c\.|inc\.?|ltd\.?|limited|corp\.?|corporation|s\.l\.|s\.a\.|b\.v\.|s\.r\.l\.|sarl|sas|co\.?)\b',
    re.IGNORECASE,
)
INTERNAL_EMAIL_DOMAINS = {'alexandrawennmacher.de', 'orgasmic.live'}
DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
DOC_MIME = 'application/msword'


class AccountMove(models.Model):
    _inherit = 'account.move'

    ai_extract_state = fields.Selection(
        selection=[
            ('none', 'Nicht ausgelesen'),
            ('pending', 'Wird ausgelesen'),
            ('done', 'Ausgelesen'),
            ('failed', 'Fehlgeschlagen'),
        ],
        string='KI-Status',
        default='none',
        copy=False,
        readonly=True,
    )
    ai_extract_error = fields.Text(
        string='KI-Fehler',
        copy=False,
        readonly=True,
    )
    ai_extract_confidence = fields.Float(
        string='KI-Sicherheit (%)',
        copy=False,
        readonly=True,
    )
    ai_extract_last_run = fields.Datetime(
        string='Letzte KI-Auslesung',
        copy=False,
        readonly=True,
    )
    ai_extract_source = fields.Char(
        string='KI-Quelle',
        copy=False,
        readonly=True,
    )

    # -------------------------------------------------------------------------
    # Attachment filtering & email intake hooks
    # -------------------------------------------------------------------------

    @api.model
    def _is_likely_invoice_image(self, attachment):
        """Filter out email logos, social icons, tracking pixels and signature banners."""
        mime = (attachment.mimetype or '').lower()
        name = (attachment.name or '').lower()
        if mime in IMAGE_REJECTED_MIMES or name.endswith(('.gif', '.svg', '.ico')):
            return False
        if mime not in IMAGE_ALLOWED_MIMES and not name.endswith(('.jpg', '.jpeg', '.png', '.webp', '.tif', '.tiff', '.heic', '.heif')):
            return False

        raw = attachment.raw or b''
        size = len(raw)
        if size < 10000:  # < 10 KB is almost certainly an icon/pixel/logo
            return False
        if LOGO_NAME_RE.search(name) and size < 120000:
            return False

        if mime in ('image/heic', 'image/heif') or name.endswith(('.heic', '.heif')):
            return size >= 15000

        try:
            with Image.open(io.BytesIO(raw)) as img:
                w, h = img.size
            if min(w, h) < 250:
                return False
            ratio = max(w, h) / float(max(min(w, h), 1))
            if ratio > 5.0:  # narrow banner / signature strip
                return False
        except Exception:
            # If Pillow cannot inspect it, fall back to size check
            return size >= 20000
        return True


    @api.model
    def _routing_check_route(self, message, message_dict, route, raise_exception=True):
        """Allow attachment-less incoming vendor bill emails so AI can extract invoices from the email body."""
        if (
            route
            and route[0] == 'account.move'
            and isinstance(route[2], dict)
            and route[2].get('move_type') in ('in_invoice', 'in_refund')
            and len(message_dict.get('attachments') or []) < 1
        ):
            ICP = self.env['ir.config_parameter'].sudo()
            enabled = str(ICP.get_param('account_invoice_ai_extract.enabled', 'True')).lower() in ('1', 'true', 'yes')
            body_txt = self._ai_html_to_text(message_dict.get('body') or '')
            if enabled and len(body_txt) >= 20:
                return self.env['mail.thread']._routing_check_route(
                    message, message_dict, route, raise_exception=raise_exception
                )
        return super()._routing_check_route(message, message_dict, route, raise_exception=raise_exception)

    def _should_attach_to_record(self, attachment):
        """Allow invoice images (filtering out logos/signatures) and Word/PDF even as octet-stream."""
        if not attachment or attachment.res_field:
            return False

        mime = (attachment.mimetype or '').lower()
        name = (attachment.name or '').lower()

        if self.env.context.get('from_email'):
            if mime.startswith('image/') or name.endswith(('.jpg', '.jpeg', '.png', '.webp', '.tif', '.tiff', '.heic', '.heif')):
                return self._is_likely_invoice_image(attachment)
            if mime == 'application/octet-stream' and name.endswith(('.pdf', '.docx', '.doc')):
                return True

        return super()._should_attach_to_record(attachment)

    def _extend_with_attachments(self, files_data, new=False):
        res = super()._extend_with_attachments(files_data, new=new)
        if new:
            for move in self:
                if move.move_type in ('in_invoice', 'in_refund') and move.state == 'draft':
                    move._ai_queue_extraction()
        return res

    def _message_post_after_hook(self, new_message, message_values):
        res = super()._message_post_after_hook(new_message, message_values)
        if self.env.context.get('from_alias'):
            for move in self:
                if (
                    move.move_type in ('in_invoice', 'in_refund')
                    and move.state == 'draft'
                    and move.ai_extract_state == 'none'
                ):
                    move._ai_queue_extraction()
        return res

    def _ai_queue_extraction(self):
        """Mark draft vendor bill(s) as pending and trigger async cron."""
        ICP = self.env['ir.config_parameter'].sudo()
        enabled = str(ICP.get_param('account_invoice_ai_extract.enabled', 'True')).lower() in ('1', 'true', 'yes')
        if not enabled:
            return
        eligible = self.filtered(lambda m: m.state == 'draft' and m.move_type in ('in_invoice', 'in_refund'))
        if not eligible:
            return
        eligible.sudo().write({
            'ai_extract_state': 'pending',
            'ai_extract_error': False,
        })
        cron = self.env.ref('account_invoice_ai_extract.ir_cron_ai_extract_invoices', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    # -------------------------------------------------------------------------
    # Cron & manual button
    # -------------------------------------------------------------------------

    @api.model
    def _cron_ai_extract_pending_invoices(self, limit=10):
        pending = self.search(
            [
                ('ai_extract_state', '=', 'pending'),
                ('state', '=', 'draft'),
                ('move_type', 'in', ('in_invoice', 'in_refund')),
            ],
            order='id asc',
            limit=limit,
        )
        for move in pending:
            self.env.cr.execute(
                "SELECT id FROM account_move WHERE id = %s AND ai_extract_state = 'pending' AND state = 'draft' FOR UPDATE SKIP LOCKED",
                (move.id,),
            )
            if not self.env.cr.fetchone():
                continue
            try:
                move._ai_extract_single(manual=False)
                self.env.cr.commit()
            except Exception as exc:
                self.env.cr.rollback()
                _logger.exception("AI invoice extraction failed for move %s", move.id)
                move.sudo().write({
                    'ai_extract_state': 'failed',
                    'ai_extract_error': str(exc)[:2000],
                    'ai_extract_last_run': fields.Datetime.now(),
                })
                move.message_post(
                    body=Markup("<p><strong>⚠️ KI-Rechnungsauslesung fehlgeschlagen:</strong> %s</p>") % escape(str(exc)),
                    subtype_xmlid='mail.mt_note',
                )
                self.env.cr.commit()

    def action_ai_extract_invoice(self):
        """Manual button 'Daten neu auslesen' on draft vendor bills."""
        self.ensure_one()
        if self.state != 'draft':
            raise UserError(_('Daten können nur bei Rechnungsentwürfen neu ausgelesen werden.'))
        if self.move_type not in ('in_invoice', 'in_refund'):
            raise UserError(_('Die KI-Auslesung ist nur für Eingangsrechnungen vorgesehen.'))
        try:
            self._ai_extract_single(manual=True)
        except Exception as exc:
            _logger.exception("Manual AI invoice extraction failed for move %s", self.id)
            self.sudo().write({
                'ai_extract_state': 'failed',
                'ai_extract_error': str(exc)[:2000],
                'ai_extract_last_run': fields.Datetime.now(),
            })
            self.message_post(
                body=Markup("<p><strong>⚠️ KI-Rechnungsauslesung fehlgeschlagen:</strong> %s</p>") % escape(str(exc)),
                subtype_xmlid='mail.mt_note',
            )
        return True

    # -------------------------------------------------------------------------
    # Payload preparation (PDF, Images, DOCX, DOC, Email Body)
    # -------------------------------------------------------------------------

    def _ai_extract_docx_text(self, raw_bytes):
        """Pure-Python extraction of paragraphs, tables, headers and footers from .docx."""
        parts = []
        w_ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            xml_names = [
                n for n in zf.namelist()
                if re.match(r'^word/(header\d*|document|footer\d*)\.xml$', n)
            ]
            # Order: headers, document, footers
            def _order(name):
                if 'header' in name:
                    return (0, name)
                if name == 'word/document.xml':
                    return (1, name)
                return (2, name)

            for name in sorted(xml_names, key=_order):
                try:
                    root = ET.fromstring(zf.read(name))
                except Exception:
                    continue
                body = root.find(f'{w_ns}body') if name == 'word/document.xml' else root
                if body is None:
                    continue
                for child in body:
                    if child.tag == f'{w_ns}p':
                        texts = [t.text for t in child.iter(f'{w_ns}t') if t.text]
                        line = ''.join(texts).strip()
                        if line:
                            parts.append(line)
                    elif child.tag == f'{w_ns}tbl':
                        for row in child.findall(f'.//{w_ns}tr'):
                            cells = []
                            for cell in row.findall(f'{w_ns}tc'):
                                cell_txt = ' '.join(
                                    ''.join(t.text for t in p.iter(f'{w_ns}t') if t.text).strip()
                                    for p in cell.findall(f'.//{w_ns}p')
                                ).strip()
                                cells.append(cell_txt)
                            if any(cells):
                                parts.append(' | '.join(cells))
        return '\n'.join(parts)

    def _ai_extract_legacy_doc_text(self, raw_bytes):
        """Best-effort text extraction from legacy binary .doc files."""
        # Try UTF-16LE runs (Word 97-2003 stores Unicode text in UTF-16LE)
        chunks = []
        for match in re.finditer(rb'(?:[\x20-\x7e\xa0-\xff]\x00){4,}', raw_bytes):
            try:
                txt = match.group(0).decode('utf-16le', errors='ignore').strip()
                if txt and not re.match(r'^(Root Entry|WordDocument|1Table|0Table|SummaryInformation|DocumentSummaryInformation|CompObj|Microsoft Word)', txt):
                    chunks.append(txt)
            except Exception:
                continue
        if len('\n'.join(chunks)) < 80:
            # Fallback to ASCII/Latin-1 runs
            for match in re.finditer(rb'[\x20-\x7e\xc0-\xff]{5,}', raw_bytes):
                txt = match.group(0).decode('latin-1', errors='ignore').strip()
                if txt:
                    chunks.append(txt)
        return '\n'.join(chunks)[:30000]

    def _ai_html_to_text(self, html_str):
        if not html_str:
            return ''
        soup = BeautifulSoup(str(html_str), 'lxml')
        for tag in soup(['script', 'style']):
            tag.decompose()
        # Preserve table row structure
        for tr in soup.find_all('tr'):
            cells = [td.get_text(' ', strip=True) for td in tr.find_all(['td', 'th'])]
            if any(cells):
                tr.replace_with(soup.new_string('\n' + ' | '.join(cells) + '\n'))
        text = soup.get_text('\n', strip=True)
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()

    def _ai_get_email_context(self):
        self.ensure_one()
        msgs = self.env['mail.message'].sudo().search(
            [
                ('model', '=', 'account.move'),
                ('res_id', '=', self.id),
                ('message_type', 'in', ('email', 'comment')),
            ],
            order='id asc',
            limit=5,
        )
        email_msg = msgs.filtered(lambda m: m.message_type == 'email')[:1] or msgs[:1]
        if not email_msg:
            return '', '', ''
        subject = email_msg.subject or ''
        email_from = email_msg.email_from or ''
        body_text = self._ai_html_to_text(email_msg.body or '')
        return subject, email_from, body_text

    def _ai_select_attachment(self):
        self.ensure_one()
        atts = self.env['ir.attachment'].sudo().search([
            ('res_model', '=', 'account.move'),
            ('res_id', '=', self.id),
            ('res_field', '=', False),
        ])
        if self.message_main_attachment_id and self.message_main_attachment_id in atts:
            ordered = self.message_main_attachment_id | (atts - self.message_main_attachment_id)
        else:
            ordered = atts

        def _priority(att):
            mime = (att.mimetype or '').lower()
            name = (att.name or '').lower()
            if mime == 'application/pdf' or name.endswith('.pdf'):
                return 0
            if mime == DOCX_MIME or name.endswith('.docx'):
                return 1
            if mime == DOC_MIME or name.endswith('.doc'):
                return 2
            if (mime in IMAGE_ALLOWED_MIMES or name.endswith(('.jpg', '.jpeg', '.png', '.webp', '.tif', '.tiff', '.heic', '.heif'))) and self._is_likely_invoice_image(att):
                return 3
            return 99

        candidates = [a for a in ordered if _priority(a) < 99]
        if not candidates:
            return self.env['ir.attachment']
        candidates.sort(key=_priority)
        return candidates[0]

    def _ai_prepare_payload(self):
        self.ensure_one()
        subject, email_from, body_text = self._ai_get_email_context()
        att = self._ai_select_attachment()

        payload = {
            'move_id': self.id,
            'email_subject': subject,
            'email_from': email_from,
            'email_body_text': body_text[:4000],
            'company_currency': self.company_id.currency_id.name or 'EUR',
        }

        if att:
            mime = (att.mimetype or '').lower()
            name = att.name or 'attachment'
            lname = name.lower()
            raw = att.raw or b''
            if not raw:
                raise UserError(_('Der Anhang "%s" ist leer.', name))

            if mime == 'application/pdf' or lname.endswith('.pdf'):
                if len(raw) > 15 * 1024 * 1024:
                    raise UserError(_('Die PDF-Datei "%s" ist größer als 15 MB.', name))
                payload.update({
                    'source_type': 'binary',
                    'filename': name,
                    'mimetype': 'application/pdf',
                    'file_base64': base64.b64encode(raw).decode('ascii'),
                })
                return payload, name, None

            if mime == DOCX_MIME or lname.endswith('.docx'):
                docx_text = self._ai_extract_docx_text(raw)
                if not docx_text.strip():
                    raise UserError(_('Aus der Word-Datei "%s" konnte kein Text extrahiert werden.', name))
                payload.update({
                    'source_type': 'text',
                    'filename': name,
                    'mimetype': DOCX_MIME,
                    'extracted_text': docx_text[:30000],
                })
                return payload, name, None

            if mime == DOC_MIME or lname.endswith('.doc'):
                doc_text = self._ai_extract_legacy_doc_text(raw)
                if not doc_text.strip():
                    raise UserError(_('Aus der alten Word-Datei (.doc) "%s" konnte kein Text extrahiert werden.', name))
                payload.update({
                    'source_type': 'text',
                    'filename': name,
                    'mimetype': DOC_MIME,
                    'extracted_text': doc_text[:30000],
                })
                return payload, name, 'Hinweis: Altes .doc-Format wurde heuristisch als Text ausgelesen — bitte genau prüfen.'

            # Image attachment
            send_mime = mime if mime in ('image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif') else 'image/jpeg'
            send_bytes = raw
            if mime in ('image/tiff',) or lname.endswith(('.tif', '.tiff')) or len(raw) > 4 * 1024 * 1024:
                try:
                    with Image.open(io.BytesIO(raw)) as img:
                        img = img.convert('RGB')
                        img.thumbnail((2400, 2400))
                        buf = io.BytesIO()
                        img.save(buf, format='JPEG', quality=88)
                        send_bytes = buf.getvalue()
                        send_mime = 'image/jpeg'
                except Exception:
                    pass
            elif send_mime == 'image/jpg':
                send_mime = 'image/jpeg'

            payload.update({
                'source_type': 'binary',
                'filename': name,
                'mimetype': send_mime,
                'file_base64': base64.b64encode(send_bytes).decode('ascii'),
            })
            return payload, name, None

        # Fallback: email body text
        full_email_text = ''
        if subject:
            full_email_text += f'Betreff: {subject}\n'
        if email_from:
            full_email_text += f'Absender: {email_from}\n\n'
        full_email_text += body_text
        if not full_email_text.strip():
            raise UserError(_('Weder ein unterstützter Anhang noch E-Mail-Text zum Auslesen vorhanden.'))
        payload.update({
            'source_type': 'text',
            'filename': 'E-Mail-Text',
            'mimetype': 'text/plain',
            'extracted_text': full_email_text[:30000],
        })
        return payload, 'E-Mail-Text', None

    # -------------------------------------------------------------------------
    # Webhook call & applying data
    # -------------------------------------------------------------------------

    def _ai_extract_single(self, manual=False):
        self.ensure_one()
        if self.state != 'draft':
            return

        ICP = self.env['ir.config_parameter'].sudo()
        webhook_url = (ICP.get_param('account_invoice_ai_extract.webhook_url') or '').strip()
        webhook_token = (ICP.get_param('account_invoice_ai_extract.webhook_token') or '').strip()
        if not webhook_url:
            raise UserError(_('Keine KI-Webhook-URL in den Buchhaltungs-Einstellungen hinterlegt.'))

        payload, source_label, format_hint = self._ai_prepare_payload()

        headers = {'Content-Type': 'application/json'}
        if webhook_token:
            headers['X-Invoice-AI-Token'] = webhook_token

        resp = requests.post(webhook_url, headers=headers, json=payload, timeout=95)
        if resp.status_code != 200:
            raise UserError(_('KI-Webhook meldete HTTP %s: %s', resp.status_code, resp.text[:300]))

        body = resp.json()
        if not body.get('ok') or not isinstance(body.get('data'), dict):
            raise UserError(_('KI-Antwort ungültig: %s', body.get('error') or str(body)[:300]))

        self._ai_apply_extracted_data(body['data'], source_label, format_hint=format_hint, manual=manual)

    @api.model
    def _ai_norm_str(self, val):
        return re.sub(r'[^A-Z0-9]', '', (val or '').upper())

    @api.model
    def _ai_norm_name(self, name):
        s = LEGAL_SUFFIX_RE.sub('', (name or '').strip())
        s = re.sub(r'[^a-zA-Z0-9äöüÄÖÜß]+', ' ', s).strip().lower()
        return s

    @api.model
    def _ai_parse_date(self, val):
        if not val:
            return False
        s = str(val).strip()[:10]
        try:
            datetime.strptime(s, '%Y-%m-%d')
            return s
        except ValueError:
            return False

    def _ai_find_or_create_partner(self, vendor):
        """Match partner by VAT, IBAN, Email, Name; optionally create new vendor."""
        Partner = self.env['res.partner'].sudo()
        vendor = vendor or {}
        name = (vendor.get('name') or '').strip()
        vat = (vendor.get('vat') or '').strip()
        iban = self._ai_norm_str(vendor.get('iban'))
        email = (vendor.get('email') or '').strip().lower()
        if email and any(email.endswith('@' + d) for d in INTERNAL_EMAIL_DOMAINS):
            email = ''

        matched = Partner
        match_by = None

        # 1. VAT
        norm_vat = self._ai_norm_str(vat)
        if norm_vat and len(norm_vat) >= 6:
            cands = Partner.search([('vat', '!=', False), ('active', '=', True)])
            for p in cands:
                if self._ai_norm_str(p.vat) == norm_vat:
                    matched = p
                    match_by = 'USt-IdNr.'
                    break

        # 2. IBAN
        if not matched and iban and len(iban) >= 12:
            banks = self.env['res.partner.bank'].sudo().search([('partner_id.active', '=', True)])
            for b in banks:
                if self._ai_norm_str(b.sanitized_acc_number or b.acc_number) == iban:
                    matched = b.partner_id
                    match_by = 'IBAN'
                    break

        # 3. Email
        if not matched and email:
            matched = Partner.search([('email', '=ilike', email), ('active', '=', True)], limit=1)
            if matched:
                match_by = 'E-Mail'

        # 4. Name (exact then normalized)
        if not matched and name:
            matched = Partner.search([('name', '=ilike', name), ('active', '=', True)], limit=1)
            if matched:
                match_by = 'Name'
            else:
                norm_target = self._ai_norm_name(name)
                if len(norm_target) >= 3:
                    for p in Partner.search([('active', '=', True)]):
                        if self._ai_norm_name(p.name) == norm_target:
                            matched = p
                            match_by = 'Name (normalisiert)'
                            break

        if matched:
            return matched, False, match_by, None

        ICP = self.env['ir.config_parameter'].sudo()
        auto_create = str(ICP.get_param('account_invoice_ai_extract.auto_create_partner', 'True')).lower() in ('1', 'true', 'yes')
        if not auto_create or not name:
            return Partner, False, None, None

        country = self.env['res.country']
        cc = (vendor.get('country_code') or '').strip().upper()
        if cc and len(cc) == 2:
            country = country.sudo().search([('code', '=', cc)], limit=1)

        vals = {
            'name': name,
            'is_company': True,
            'supplier_rank': 1,
            'vat': norm_vat or False,
            'email': email or False,
            'street': (vendor.get('street') or '').strip() or False,
            'zip': (vendor.get('zip') or '').strip() or False,
            'city': (vendor.get('city') or '').strip() or False,
            'country_id': country.id or False,
        }
        vat_warning = None
        try:
            with self.env.cr.savepoint():
                new_partner = Partner.create(vals)
        except ValidationError as exc:
            _logger.warning("Partner VAT validation failed for %s (%s): %s — retrying without VAT", name, norm_vat, exc)
            vals_no_vat = dict(vals, vat=False)
            new_partner = Partner.create(vals_no_vat)
            vat_warning = f'USt-IdNr. „{norm_vat}“ konnte von Odoo nicht validiert werden und wurde nicht gespeichert — bitte prüfen.'
        if iban and len(iban) >= 12:
            try:
                with self.env.cr.savepoint():
                    self.env['res.partner.bank'].sudo().create({
                        'acc_number': iban,
                        'partner_id': new_partner.id,
                    })
            except Exception as exc:
                _logger.warning("Could not create bank account %s for partner %s: %s", iban, new_partner.id, exc)
        return new_partner, True, ('Neu angelegt' if not vat_warning else 'Neu angelegt (ohne USt-IdNr.)'), vat_warning

    def _ai_default_expense_account(self, partner):
        self.ensure_one()
        if partner:
            last_line = self.env['account.move.line'].sudo().search(
                [
                    ('move_id.move_type', '=', 'in_invoice'),
                    ('move_id.partner_id', '=', partner.id),
                    ('move_id.company_id', '=', self.company_id.id),
                    ('move_id.state', '=', 'posted'),
                    ('display_type', '=', 'product'),
                    ('account_id.account_type', 'in', ('expense', 'expense_direct_cost')),
                ],
                order='id desc',
                limit=1,
            )
            if last_line:
                return last_line.account_id
        if self.journal_id.default_account_id:
            return self.journal_id.default_account_id
        return self.env['account.account'].sudo().search(
            [('account_type', 'in', ('expense', 'expense_direct_cost'))],
            limit=1,
        )

    def _ai_find_purchase_tax(self, rate):
        self.ensure_one()
        if rate is None or rate == '':
            return self.env['account.tax']
        try:
            rate_f = float(rate)
        except (TypeError, ValueError):
            return self.env['account.tax']
        taxes = self.env['account.tax'].sudo().search([
            ('type_tax_use', '=', 'purchase'),
            ('amount_type', '=', 'percent'),
            ('company_id', '=', self.company_id.id),
            ('active', '=', True),
        ])
        for tax in taxes:
            if abs(tax.amount - rate_f) < 0.05:
                return tax
        return self.env['account.tax']

    def _ai_apply_extracted_data(self, data, source_label, format_hint=None, manual=False):
        self.ensure_one()
        if self.state != 'draft':
            return

        confidence = float(data.get('confidence') or 0.0)
        if confidence <= 1.0:
            confidence_pct = round(confidence * 100.0, 1)
        else:
            confidence_pct = round(min(confidence, 100.0), 1)

        if data.get('is_invoice') is False:
            self.sudo().write({
                'ai_extract_state': 'done',
                'ai_extract_error': False,
                'ai_extract_confidence': confidence_pct,
                'ai_extract_last_run': fields.Datetime.now(),
                'ai_extract_source': source_label,
            })
            note = data.get('notes') or 'Dokument wurde nicht als Rechnung erkannt.'
            self.message_post(
                body=Markup(
                    "<p><strong>ℹ️ KI-Auslesung (%s):</strong> Kein Rechnungsdokument erkannt (Sicherheit: %.0f%%).<br/>%s</p>"
                ) % (escape(source_label), confidence_pct, escape(note)),
                subtype_xmlid='mail.mt_note',
            )
            return

        warnings = []
        if format_hint:
            warnings.append(format_hint)
        if data.get('is_credit_note'):
            warnings.append('Hinweis: Dokument wirkt wie eine Gutschrift/Stornorechnung — bitte Belegart prüfen.')

        vendor = data.get('vendor') or {}
        partner, partner_created, match_by, vat_warning = self._ai_find_or_create_partner(vendor)
        if vat_warning:
            warnings.append(vat_warning)
        if partner_created:
            warnings.append(f'Neuer Lieferant „{partner.name}“ wurde automatisch angelegt — bitte Stammdaten prüfen.')
        elif not partner:
            warnings.append('Kein Lieferant erkannt oder zugeordnet — bitte manuell auswählen.')

        # Currency
        currency = self.company_id.currency_id
        cur_code = (data.get('currency') or '').strip().upper()
        if cur_code:
            found_cur = self.env['res.currency'].sudo().search([('name', '=', cur_code), ('active', '=', True)], limit=1)
            if found_cur:
                currency = found_cur
            else:
                warnings.append(f'Währung „{cur_code}“ ist in Odoo nicht aktiv — Standardwährung {currency.name} verwendet.')

        inv_date = self._ai_parse_date(data.get('invoice_date'))
        due_date = self._ai_parse_date(data.get('due_date'))
        inv_ref = (data.get('invoice_number') or '').strip() or False
        pay_ref = (data.get('payment_reference') or '').strip() or False

        # Build invoice lines
        expense_acc = self._ai_default_expense_account(partner)
        prices_include_tax = bool(data.get('prices_include_tax'))
        raw_lines = data.get('lines') or []
        line_cmds = [Command.clear()]
        unmatched_taxes = set()

        for item in raw_lines:
            if not isinstance(item, dict):
                continue
            desc = (item.get('description') or '').strip() or (vendor.get('name') or 'Rechnungsposition')
            try:
                qty = float(item.get('quantity') if item.get('quantity') is not None else 1.0)
            except (TypeError, ValueError):
                qty = 1.0
            try:
                unit_price = float(item.get('unit_price') if item.get('unit_price') is not None else (item.get('line_total') or 0.0))
            except (TypeError, ValueError):
                unit_price = 0.0

            rate = item.get('tax_rate')
            tax = self._ai_find_purchase_tax(rate)
            if rate is not None and rate != '' and not tax:
                try:
                    if abs(float(rate)) > 0.01:
                        unmatched_taxes.add(f'{float(rate):g}%')
                except (TypeError, ValueError):
                    pass

            if prices_include_tax and tax and tax.amount > 0:
                unit_price = round(unit_price / (1.0 + tax.amount / 100.0), 4)

            line_vals = {
                'name': desc[:500],
                'quantity': qty,
                'price_unit': unit_price,
                'account_id': expense_acc.id if expense_acc else False,
                'tax_ids': [Command.set(tax.ids)] if tax else [Command.clear()],
            }
            line_cmds.append(Command.create(line_vals))

        if len(line_cmds) == 1:
            # Fallback single line from totals
            try:
                net_val = float(data.get('net_amount') or 0.0)
                tax_val = float(data.get('tax_amount') or 0.0)
                tot_val = float(data.get('total_amount') or 0.0)
            except (TypeError, ValueError):
                net_val = tax_val = tot_val = 0.0
            base_val = net_val if net_val else tot_val
            inferred_tax = self.env['account.tax']
            if net_val > 0 and tax_val > 0:
                inferred_rate = round((tax_val / net_val) * 100.0, 1)
                inferred_tax = self._ai_find_purchase_tax(inferred_rate)
            if base_val:
                line_cmds.append(Command.create({
                    'name': f"Rechnung {inv_ref or ''} {vendor.get('name') or ''}".strip() or 'Eingangsrechnung',
                    'quantity': 1.0,
                    'price_unit': base_val,
                    'account_id': expense_acc.id if expense_acc else False,
                    'tax_ids': [Command.set(inferred_tax.ids)] if inferred_tax else [Command.clear()],
                }))

        if unmatched_taxes:
            warnings.append('Steuersatz nicht in Odoo gefunden: ' + ', '.join(sorted(unmatched_taxes)) + ' — bitte Steuer manuell prüfen.')

        write_vals = {
            'partner_id': partner.id if partner else self.partner_id.id,
            'ref': inv_ref or self.ref,
            'invoice_date': inv_date or self.invoice_date,
            'invoice_date_due': due_date or self.invoice_date_due,
            'payment_reference': pay_ref or self.payment_reference,
            'currency_id': currency.id,
            'ai_extract_state': 'done',
            'ai_extract_error': False,
            'ai_extract_confidence': confidence_pct,
            'ai_extract_last_run': fields.Datetime.now(),
            'ai_extract_source': source_label,
        }
        if len(line_cmds) > 1:
            write_vals['invoice_line_ids'] = line_cmds

        self.with_context(skip_is_manually_modified=True).write(write_vals)

        # Total verification
        extracted_total = None
        try:
            if data.get('total_amount') is not None:
                extracted_total = float(data.get('total_amount'))
        except (TypeError, ValueError):
            extracted_total = None

        total_status_html = ''
        if extracted_total is not None:
            diff = abs(self.amount_total - extracted_total)
            if diff <= 0.02:
                total_status_html = Markup('<span style="color:green;">✅ Stimmt überein</span>')
            else:
                total_status_html = Markup('<span style="color:#c0392b;"><strong>⚠️ Abweichung: %.2f %s</strong></span>') % (diff, escape(currency.name))
                warnings.append(f'Summenabweichung: Ausgelesen {extracted_total:.2f} {currency.name} vs. Odoo {self.amount_total:.2f} {currency.name}.')

        # Duplicate check (same vendor + invoice ref)
        if partner and inv_ref:
            dups = self.env['account.move'].sudo().search([
                ('id', '!=', self.id),
                ('move_type', 'in', ('in_invoice', 'in_refund')),
                ('state', '!=', 'cancel'),
                ('partner_id', '=', partner.id),
                ('ref', '=', inv_ref),
            ], limit=5)
            if dups:
                dup_names = ', '.join(f'{d.name} (ID {d.id}, {d.state})' for d in dups)
                warnings.append(f'Mögliches Duplikat gefunden: gleicher Lieferant & Rechnungsnummer ({dup_names}).')

        # Build German chatter summary
        mode_label = 'manuell neu ausgelesen' if manual else 'automatisch ausgelesen'
        rows = [
            ('Quelle', source_label),
            ('Sicherheit', f'{confidence_pct:.0f} %'),
            ('Lieferant', f'{partner.name} ({match_by})' if partner else (vendor.get('name') or '—')),
            ('Rechnungsnummer', inv_ref or '—'),
            ('Rechnungsdatum', inv_date or '—'),
            ('Fälligkeitsdatum', due_date or '—'),
            ('IBAN', vendor.get('iban') or '—'),
            ('Betrag (KI)', f"{extracted_total:.2f} {currency.name}" if extracted_total is not None else '—'),
            ('Betrag (Odoo)', f"{self.amount_total:.2f} {currency.name}"),
        ]
        summary_lines = [
            Markup('<li><strong>%s:</strong> %s</li>') % (escape(k), escape(str(v)))
            for k, v in rows
        ]
        if total_status_html:
            summary_lines.append(Markup('<li><strong>Summenprüfung:</strong> %s</li>') % total_status_html)
        if data.get('notes'):
            summary_lines.append(Markup('<li><strong>KI-Hinweis:</strong> %s</li>') % escape(str(data.get('notes'))))

        warn_html = Markup('')
        if warnings:
            warn_items = Markup('').join(Markup('<li>⚠️ %s</li>') % escape(w) for w in warnings)
            warn_html = Markup('<p><strong>Hinweise zur Prüfung:</strong></p><ul>%s</ul>') % warn_items

        body = (
            Markup('<p><strong>🤖 KI-Rechnungsauslesung (%s)</strong> — Entwurf befüllt (nicht gebucht).</p><ul>%s</ul>%s')
            % (escape(mode_label), Markup('').join(summary_lines), warn_html)
        )
        self.message_post(body=body, subtype_xmlid='mail.mt_note')
