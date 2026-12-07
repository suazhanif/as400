import json
import logging
from datetime import timedelta

from odoo import fields, http
from odoo.http import request

_logger = logging.getLogger(__name__)

DEFAULT_INVOICE_LOOKBACK_DAYS = 35
DEFAULT_ASSET_LOOKBACK_DAYS = 90


class As400Controller(http.Controller):

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_payload(self):
        try:
            return request.get_json_data()
        except Exception:
            try:
                return json.loads(request.httprequest.data or b'{}')
            except Exception:
                return {}

    def _json(self, data, status=200):
        response = request.make_json_response(data)
        response.status_code = status
        return response

    def _authenticate(self):
        api_key = request.httprequest.headers.get('X-API-Key')
        config = request.env['as400.config'].sudo()._get_by_key(api_key)
        if not config:
            return None, self._json({'error': 'Unauthorized: invalid or missing X-API-Key header.'}, 401)
        return config, None

    def _find_product(self, material_code):
        # active_test=False so an archived product is found (and reported) instead
        # of silently creating a duplicate; active products win when both exist.
        Product = request.env['product.product'].sudo().with_context(active_test=False)
        product = Product.search([('as400_material_code', '=', material_code)],
                                 order='active desc, id asc', limit=1)
        if not product:
            product = Product.search(['|', ('default_code', '=', material_code),
                                      ('barcode', '=', material_code)],
                                     order='active desc, id asc', limit=1)
        return product

    def _is_whole_number(self, quantity):
        try:
            return float(quantity) == int(float(quantity))
        except (TypeError, ValueError):
            return False

    def _to_bool(self, value):
        if isinstance(value, str):
            return value.strip().lower() in ('1', 'true', 'yes', 'y')
        return bool(value)

    def _create_product(self, company, item, material_code, name):
        """Creates a new storable product from an inbound AS400 item.
        Returns (product, warnings, category_created). Unresolved optional
        references (unit of measure) are skipped with a warning; a missing
        category is created."""
        warnings = []
        category_created = False
        vals = {
            'name': name,
            'as400_material_code': material_code,
            'type': 'consu',
            'is_storable': True,
            'company_id': company.id,
            'responsible_id': False,
        }
        if item.get('internal_reference'):
            vals['default_code'] = str(item['internal_reference']).strip()
        if item.get('barcode'):
            vals['barcode'] = str(item['barcode']).strip()

        for key, field_name in (('sale_price', 'list_price'), ('cost_price', 'standard_price')):
            if item.get(key) is not None:
                try:
                    vals[field_name] = float(item[key])
                except (TypeError, ValueError):
                    warnings.append(f'{key} "{item[key]}" is not a number - ignored.')

        if item.get('category'):
            categ, category_created = self._get_or_create_category(item['category'])
            if categ:
                vals['categ_id'] = categ.id

        if item.get('uom'):
            uom = request.env['uom.uom'].sudo().search([('name', '=ilike', item['uom'])], limit=1)
            if uom:
                vals['uom_id'] = uom.id
            else:
                warnings.append(f'uom "{item["uom"]}" was not found - default unit of measure used.')

        product = request.env['product.product'].sudo().with_company(company).create(vals)
        # Cost is a per-company value: make sure it is stored for this company.
        if vals.get('standard_price') is not None:
            product_c = product.with_company(company)
            if product_c.standard_price != vals['standard_price']:
                product_c.write({'standard_price': vals['standard_price']})
        return product, warnings, category_created

    def _update_product_prices(self, product, company, item):
        """Applies cost_price / sale_price to an EXISTING product whenever they
        are sent. Returns (warnings, changed). Unchanged values are not written,
        so no needless revaluation is triggered."""
        warnings, vals = [], {}
        for key, field_name in (('sale_price', 'list_price'), ('cost_price', 'standard_price')):
            if item.get(key) is not None:
                try:
                    vals[field_name] = float(item[key])
                except (TypeError, ValueError):
                    warnings.append(f'{key} "{item[key]}" is not a number - ignored.')
        scoped = product.with_company(company)
        vals = {k: v for k, v in vals.items() if abs((scoped[k] or 0.0) - v) > 1e-6}
        if vals:
            scoped.write(vals)
        return warnings, bool(vals)

    def _get_or_create_category(self, path):
        """Finds a product category by name or by 'Parent / Child' path and
        creates whatever is missing. New top-level categories are placed under
        'All'. Returns (category, created)."""
        Categ = request.env['product.category'].sudo()
        parts = [p.strip() for p in str(path).split('/') if p.strip()]
        root = request.env.ref('product.product_category_all', raise_if_not_found=False)
        root = root.sudo() if root else Categ
        if parts and parts[0].lower() == 'all' and root:
            parts = parts[1:]  # a leading "All" is the root, not a new category
        if not parts:
            return root, False

        full = ' / '.join(parts)
        categ = Categ.search(['|', ('complete_name', '=ilike', full),
                              ('complete_name', '=ilike', f'All / {full}')], limit=1)
        if not categ and len(parts) == 1:
            categ = Categ.search([('name', '=ilike', parts[0])], limit=1)
        if categ:
            return categ, False

        parent, created = root, False
        for name in parts:
            child = Categ.search([('name', '=ilike', name),
                                  ('parent_id', '=', parent.id or False)], limit=1)
            if not child:
                child = Categ.create({'name': name, 'parent_id': parent.id or False})
                created = True
            parent = child
        return parent, created

    def _apply_single_stock_update(self, config, company, item, create_default=True, defaults=None):
        """Receives ONE delivery line and ADDS its quantity to stock:
        {delivery_number, delivery_date, material_code, quantity, ...}.
        Creates the product when it does not exist yet, records the delivery in
        as400.stock.receipt, and refuses a delivery line that was already
        received. Returns a per-item result dict; never raises - the caller
        decides whether an individual failure should affect the batch."""
        defaults = defaults or {}
        material_code = item.get('material_code')
        quantity = item.get('quantity')

        if not material_code or quantity is None:
            return {'material_code': material_code, 'status': 'error',
                    'error': '"material_code" and "quantity" are required.'}
        material_code = str(material_code).strip()

        if not self._is_whole_number(quantity):
            return {'material_code': material_code, 'status': 'error',
                    'error': f'Quantity must be a whole number (no decimals). Received: {quantity}.'}
        quantity = int(float(quantity))
        if quantity <= 0:
            return {'material_code': material_code, 'status': 'error',
                    'error': f'Quantity must be greater than zero - every call adds a delivery to '
                             f'stock. Received: {quantity}.'}

        delivery_number = str(item.get('delivery_number') or defaults.get('delivery_number') or '').strip()
        if not delivery_number:
            return {'material_code': material_code, 'status': 'error',
                    'error': '"delivery_number" is required.'}
        raw_date = item.get('delivery_date') or defaults.get('delivery_date')
        if not raw_date:
            return {'material_code': material_code, 'status': 'error',
                    'error': '"delivery_date" is required (format YYYY-MM-DD).'}
        try:
            delivery_date = fields.Date.to_date(str(raw_date).strip())
        except (ValueError, TypeError):
            delivery_date = None
        if not delivery_date:
            return {'material_code': material_code, 'status': 'error',
                    'error': f'"delivery_date" must be a valid date in the format YYYY-MM-DD. '
                             f'Received: {raw_date}.'}
        lpo_number = str(item.get('lpo_number') or defaults.get('lpo_number') or '').strip()

        # The same delivery line must never be added twice (e.g. a retried call).
        Receipt = request.env['as400.stock.receipt'].sudo()
        existing = Receipt.search([
            ('company_id', '=', company.id),
            ('delivery_number', '=', delivery_number),
            ('material_code', '=', material_code),
            ('lpo_number', '=', lpo_number),
        ], limit=1)
        if existing:
            return {'material_code': material_code, 'status': 'error', 'duplicate': True,
                    'receipt_id': existing.id,
                    'error': f'Delivery "{delivery_number}" for material "{material_code}"'
                             f'{f" (LPO {lpo_number})" if lpo_number else ""} was already received '
                             f'- the quantity was NOT added again.'}

        create_if_missing = self._to_bool(item.get('create_if_missing', create_default))
        material_name = (item.get('material_name') or '').strip()

        product = self._find_product(material_code)
        if product and not product.active:
            return {'material_code': material_code, 'status': 'error',
                    'error': f'Product "{product.display_name}" for material_code "{material_code}" '
                             f'is archived in Odoo. Restore it in Odoo before pushing stock, '
                             f'or use a different code.'}
        creating = False
        if not product:
            if not create_if_missing:
                return {'material_code': material_code, 'status': 'error',
                        'error': f'No product found for material_code "{material_code}" and '
                                 f'"create_if_missing" is false.'}
            if not material_name:
                return {'material_code': material_code, 'status': 'error',
                        'error': 'No product exists for this material_code yet - "material_name" '
                                 'is required to create it.'}
            creating = True

        warnings = []
        category_created = False
        price_updated = False
        qty_before = 0.0
        receipt = None

        # Optional verification-only check on existing products: flag a mismatch, never auto-rename.
        if product and material_name and product.name \
                and material_name.lower() != product.name.strip().lower():
            warnings.append(f'Product name mismatch: AS400 sent "{material_name}", Odoo has "{product.name}". '
                            f'Quantity was still added - verify material_code is correct if this is unexpected.')

        location_code = item.get('location_code')
        location = request.env['stock.location'].sudo()
        if location_code:
            location = location.search(
                [('complete_name', '=ilike', location_code), ('company_id', '=', company.id)], limit=1)
        if not location:
            location = config.default_location_id
        if not location:
            return {'material_code': material_code, 'status': 'error',
                    'error': 'No location specified and no default location configured for this company.'}

        try:
            unit_cost = float(item.get('cost_price') or 0.0)
        except (TypeError, ValueError):
            unit_cost = 0.0

        before_move_ids = set()
        if product:
            before_move_ids = set(request.env['stock.move'].sudo().search(
                [('product_id', '=', product.id)]).ids)

        try:
            with request.env.cr.savepoint():
                # Product creation, price update, stock increase and the receipt record
                # share one savepoint: if any step fails, none of them is kept.
                if creating:
                    product, create_warnings, category_created = self._create_product(
                        company, item, material_code, material_name)
                    warnings.extend(create_warnings)
                else:
                    price_warnings, price_updated = self._update_product_prices(
                        product, company, item)
                    warnings.extend(price_warnings)

                quant = request.env['stock.quant'].sudo().with_company(company).search([
                    ('product_id', '=', product.id),
                    ('location_id', '=', location.id),
                    ('company_id', '=', company.id),
                ], limit=1)
                if not quant:
                    quant = request.env['stock.quant'].sudo().with_company(company).create({
                        'product_id': product.id,
                        'location_id': location.id,
                        'company_id': company.id,
                    })
                qty_before = quant.quantity
                quant.inventory_quantity = qty_before + quantity
                quant.action_apply_inventory()

                new_moves = request.env['stock.move'].sudo().search([
                    ('product_id', '=', product.id),
                    ('id', 'not in', list(before_move_ids)),
                ])
                if new_moves:
                    origin = f'Delivery {delivery_number}'
                    if lpo_number:
                        origin += f' / LPO {lpo_number}'
                    new_moves.write({'origin': origin})

                receipt = Receipt.create({
                    'company_id': company.id,
                    'delivery_number': delivery_number,
                    'delivery_date': delivery_date,
                    'lpo_number': lpo_number,
                    'material_code': material_code,
                    'material_name': material_name or product.name,
                    'product_id': product.id,
                    'quantity': quantity,
                    'quantity_before': qty_before,
                    'quantity_after': qty_before + quantity,
                    'location_id': location.id,
                    'unit_cost': unit_cost,
                    'product_created': creating,
                    'move_ids': [(6, 0, new_moves.ids)],
                    'note': ' | '.join(warnings) or False,
                })
        except Exception as exc:
            return {'material_code': material_code, 'status': 'error', 'error': str(exc)}

        def _num(value):
            return int(value) if float(value).is_integer() else value

        result = {
            'material_code': material_code,
            'status': 'ok',
            'product': product.display_name,
            'location': location.complete_name,
            'delivery_number': delivery_number,
            'delivery_date': fields.Date.to_string(delivery_date),
            'quantity_added': quantity,
            'quantity_on_hand': _num(qty_before + quantity),
            'receipt_id': receipt.id,
        }
        if lpo_number:
            result['lpo_number'] = lpo_number
        if creating:
            result['product_created'] = True
            if category_created:
                result['category_created'] = True
        if price_updated:
            result['price_updated'] = True
        if warnings:
            result['warning'] = ' | '.join(warnings)
        return result

    # ------------------------------------------------------------------
    # 1) LS400 -> Odoo : bulk stock quantity update
    # ------------------------------------------------------------------
    @http.route('/api/as400/stock/update', type='http', auth='public',
                methods=['POST'], csrf=False)
    def stock_update(self, **kwargs):
        config, error = self._authenticate()
        if error:
            return error
        company = config.company_id
        payload = self._get_payload()
        Log = request.env['as400.api.log']

        # Accept either {"updates": [...]}  or a single {"material_code": ..., "quantity": ...}
        if isinstance(payload, dict) and 'updates' in payload:
            items = payload.get('updates') or []
        elif isinstance(payload, dict) and 'material_code' in payload:
            items = [payload]
        else:
            items = payload if isinstance(payload, list) else []

        if not items:
            msg = {'error': 'Provide either {"updates": [...]} with one or more items, '
                            'or a single {"material_code": ..., "quantity": ...} object.'}
            Log.log('inbound', '/api/as400/stock/update', company=company,
                    request_payload=payload, status='error', error_message=msg['error'])
            return self._json(msg, 400)

        top = payload if isinstance(payload, dict) else {}
        create_default = self._to_bool(top.get('create_if_missing', True))
        defaults = {k: top.get(k) for k in ('delivery_number', 'delivery_date', 'lpo_number')}
        results = [self._apply_single_stock_update(config, company, item, create_default, defaults)
                   for item in items]
        error_count = sum(1 for r in results if r['status'] == 'error')

        response = {
            'result': 'ok' if error_count == 0 else 'partial' if error_count < len(results) else 'error',
            'total': len(results),
            'success_count': len(results) - error_count,
            'error_count': error_count,
            'results': results,
        }
        overall_status = 'success' if error_count == 0 else 'error'
        Log.log('inbound', '/api/as400/stock/update', company=company,
                request_payload=payload, response_payload=response, status=overall_status)

        http_status = 200 if error_count < len(results) else 400
        return self._json(response, http_status)

    # ------------------------------------------------------------------
    # 2) LS400 -> Odoo : daily pull of consumption (WH/Stock -> Production)
    # ------------------------------------------------------------------
    @http.route('/api/as400/stock/consumption', type='http', auth='public',
                methods=['GET'], csrf=False)
    def stock_consumption(self, **kwargs):
        config, error = self._authenticate()
        if error:
            return error
        company = config.company_id
        Log = request.env['as400.api.log']

        if not config.consumption_location_ids:
            msg = {'error': 'No Consumption Destination Locations configured for this company.'}
            Log.log('inbound', '/api/as400/stock/consumption', company=company,
                    status='error', error_message=msg['error'])
            return self._json(msg, 400)

        date_from = kwargs.get('date_from') or (
            fields.Datetime.to_string(config.last_consumption_sync) if config.last_consumption_sync else False)
        date_to = kwargs.get('date_to') or fields.Datetime.to_string(fields.Datetime.now())

        domain = [
            ('state', '=', 'done'),
            ('company_id', '=', company.id),
            ('location_dest_id', 'in', config.consumption_location_ids.ids),
        ]
        if date_from:
            domain.append(('date', '>=', date_from))
        domain.append(('date', '<=', date_to))

        moves = request.env['stock.move'].sudo().search(domain)

        lines = []
        for move in moves:
            lines.append({
                'move_id': move.id,
                'date': fields.Datetime.to_string(move.date),
                'material_code': move.product_id.as400_material_code
                                 or move.product_id.default_code or '',
                'product_name': move.product_id.display_name,
                'quantity': move.product_uom_qty,
                'uom': move.product_uom.name,
                'source_location': move.location_id.complete_name,
                'destination_location': move.location_dest_id.complete_name,
                'reference': move.reference,
            })

        response = {
            'result': 'ok',
            'period_from': date_from,
            'period_to': date_to,
            'count': len(lines),
            'consumption': lines,
        }

        if not kwargs.get('date_from') and not kwargs.get('date_to'):
            config.last_consumption_sync = date_to

        Log.log('inbound', '/api/as400/stock/consumption', company=company,
                request_payload=dict(kwargs), response_payload=response, status='success')
        return self._json(response, 200)

    # ------------------------------------------------------------------
    # 3) LS400 -> Odoo : pull paid & posted invoices (monthly, or a custom window)
    # ------------------------------------------------------------------
    @http.route('/api/as400/invoices', type='http', auth='public',
                methods=['GET'], csrf=False)
    def invoices_pull(self, **kwargs):
        config, error = self._authenticate()
        if error:
            return error
        company = config.company_id
        Log = request.env['as400.api.log']

        manual_window = bool(kwargs.get('date_from') or kwargs.get('date_to'))

        domain = [
            ('move_type', '=', 'out_invoice'),
            ('state', '=', 'posted'),
            ('payment_state', 'in', ('paid', 'in_payment')),
            ('company_id', '=', company.id),
        ]

        if manual_window:
            # Reconciliation / backfill mode: filter by actual timestamps and
            # allow re-returning invoices already marked as synced.
            date_from = kwargs.get('date_from') or fields.Datetime.to_string(
                fields.Datetime.now() - timedelta(days=DEFAULT_INVOICE_LOOKBACK_DAYS))
            date_to = kwargs.get('date_to') or fields.Datetime.to_string(fields.Datetime.now())
            domain += [('write_date', '>=', date_from), ('write_date', '<=', date_to)]
        else:
            # Automatic mode: anything not yet marked as sent to AS400.
            # Using a flag instead of a timestamp avoids a self-referential bug -
            # marking an invoice synced would otherwise bump its own write_date
            # into the next call's window and cause it to reappear indefinitely.
            date_from = fields.Datetime.to_string(config.last_invoice_sync) if config.last_invoice_sync else False
            date_to = fields.Datetime.to_string(fields.Datetime.now())
            domain += [('as400_synced', '=', False)]

        invoices = request.env['account.move'].sudo().search(domain)
        data = [inv._as400_build_payload() for inv in invoices]

        response = {
            'result': 'ok',
            'period_from': date_from,
            'period_to': date_to,
            'count': len(data),
            'invoices': data,
        }

        if not manual_window:
            if invoices:
                invoices.write({'as400_synced': True, 'as400_synced_date': fields.Datetime.now()})
            config.last_invoice_sync = date_to

        Log.log('inbound', '/api/as400/invoices', company=company,
                request_payload=dict(kwargs), response_payload=response, status='success')
        return self._json(response, 200)

    # ------------------------------------------------------------------
    # 4) LS400 -> Odoo : push a new/updated asset
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 4) LS400 <-> Odoo : push a new/updated asset (POST), or pull current
    #    asset data for a back-sync into LS400 (GET) - same endpoint.
    # ------------------------------------------------------------------
    @http.route('/api/as400/assets', type='http', auth='public',
                methods=['GET', 'POST'], csrf=False)
    def assets_endpoint(self, **kwargs):
        config, error = self._authenticate()
        if error:
            return error
        company = config.company_id

        if request.httprequest.method == 'GET':
            return self._assets_pull(config, company, kwargs)
        return self._assets_push(config, company)

    def _assets_pull(self, config, company, kwargs):
        Log = request.env['as400.api.log']
        Asset = request.env['account.asset'].sudo()

        ref = kwargs.get('as400_asset_ref')
        response = {}

        if ref:
            # Single-asset lookup, e.g. to refresh one record on demand.
            assets = Asset.search([
                ('company_id', '=', company.id),
                ('as400_asset_ref', '=', ref),
            ])
        else:
            if kwargs.get('date_from'):
                date_from = kwargs.get('date_from')
            elif config.last_asset_sync:
                date_from = fields.Datetime.to_string(config.last_asset_sync)
            else:
                date_from = fields.Datetime.to_string(
                    fields.Datetime.now() - timedelta(days=DEFAULT_ASSET_LOOKBACK_DAYS))
            date_to = kwargs.get('date_to') or fields.Datetime.to_string(fields.Datetime.now())

            assets = Asset.search([
                ('company_id', '=', company.id),
                ('as400_asset_ref', '!=', False),
                ('write_date', '>=', date_from),
                ('write_date', '<=', date_to),
            ])

            response['period_from'] = date_from
            response['period_to'] = date_to

            if not kwargs.get('date_from') and not kwargs.get('date_to'):
                config.last_asset_sync = date_to

        data = [a._as400_build_payload() for a in assets]
        response.update({'result': 'ok', 'count': len(data), 'assets': data})

        Log.log('inbound', '/api/as400/assets [GET]', company=company,
                request_payload=dict(kwargs), response_payload=response, status='success')
        return self._json(response, 200)

    def _assets_push(self, config, company):
        payload = self._get_payload()
        Log = request.env['as400.api.log']

        try:
            asset, created, warnings = request.env['account.asset']._as400_create_or_update(payload, company)
        except Exception as exc:
            Log.log('inbound', '/api/as400/assets [POST]', company=company,
                    request_payload=payload, status='error', error_message=str(exc))
            return self._json({'error': str(exc)}, 400)

        response = {
            'result': 'created' if created else 'updated',
            'asset_id': asset.id,
            'asset_name': asset.display_name,
            'warnings': warnings,
        }
        Log.log('inbound', '/api/as400/assets [POST]', company=company,
                request_payload=payload, response_payload=response,
                status='success', res_model='account.asset', res_id=asset.id)
        return self._json(response, 201 if created else 200)
