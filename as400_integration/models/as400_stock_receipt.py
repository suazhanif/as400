from odoo import fields, models


class As400StockReceipt(models.Model):
    _name = 'as400.stock.receipt'
    _description = 'AS400 Stock Receipt (delivery line)'
    _order = 'delivery_date desc, id desc'
    _rec_name = 'delivery_number'

    company_id = fields.Many2one(
        'res.company', string='Company', required=True, index=True,
        default=lambda self: self.env.company)
    delivery_number = fields.Char(string='Delivery Number', required=True, index=True)
    delivery_date = fields.Date(string='Delivery Date', required=True, index=True)
    lpo_number = fields.Char(string='LPO / PO Number', default='')
    material_code = fields.Char(string='Material Code', required=True, index=True)
    material_name = fields.Char(string='Material Name')
    product_id = fields.Many2one('product.product', string='Product',
                                 required=True, ondelete='restrict', index=True)
    quantity = fields.Float(string='Quantity Received', required=True)
    quantity_before = fields.Float(string='On Hand Before')
    quantity_after = fields.Float(string='On Hand After')
    location_id = fields.Many2one('stock.location', string='Location')
    unit_cost = fields.Float(string='Unit Price Sent')
    product_created = fields.Boolean(string='Product Created by this Delivery')
    move_ids = fields.Many2many('stock.move', string='Stock Moves')
    note = fields.Char(string='Warnings')

    _delivery_line_uniq = models.Constraint(
        'UNIQUE(company_id, delivery_number, material_code, lpo_number)',
        'This delivery line was already received - it cannot be added twice.')