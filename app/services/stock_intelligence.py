"""Stock Intelligence Engine - deterministic stock metrics for physical products.

Pure calculation: no AI, no writes. Every figure comes from the tenant's own database.

What counts:
- Only physical products. Services filed as products (category "service"/"services") and products the owner
  marked as non-stock are left out (see stock_classification); otherwise a wheel alignment row with 0 stock
  is reported as out of stock forever.
- Sales are units on COMPLETED invoices only, dated by the shop's business date.

Stock states, kept distinct so the wording is never "0 units below reorder level":
- out_of_stock   current stock <= 0
- below_reorder  0 < stock < reorder level (reorder level set)
- at_reorder     stock == reorder level (reorder level set)
- ok             otherwise

Severity (shown as High / Medium / Low):
- high    out of stock but sold in the last 30 days, or less than 7 days of stock left at the 30-day rate
- medium  below the reorder level, or out of stock and sold in the last 90 days (but not the last 30)
- low     at the reorder level, out of stock with no sale in 90 days, slow, dormant, never sold, no reorder level

Movement classification is relative to the shop's own sales (top 25% fast, and so on); dormant means no
sale in 90+ days.
"""

from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Any

from . import shop_time
from .stock_classification import is_physical, non_stock_codes

SEVERITY_ORDER = {"high": 3, "medium": 2, "low": 1}


def _qty(value):
    """A stock or sales quantity for display: 4 not 4.0, 2.5 stays 2.5."""
    value = float(value or 0)
    return f"{value:g}"


def _date_label(iso):
    try:
        d = date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):
        return ""
    return f"{d.day} {d.strftime('%b %Y')}"


class StockIntelligenceEngine:
    """Deterministic stock analysis engine with tenant-relative classification."""

    def __init__(self, tenant_id: str, get_conn_func, today: Optional[date] = None):
        """get_conn_func(tenant_id) returns a connection to that tenant's database (read-only is enough)."""
        self.tenant_id = tenant_id
        self.get_conn = get_conn_func
        self._today = today

    # ── public ────────────────────────────────────────────────────────────────

    def analyze_inventory(self, include_all: bool = False) -> Dict[str, Any]:
        """Summary and the products needing attention; include_all adds metrics for every physical product."""
        conn = self.get_conn(self.tenant_id)
        try:
            if self._today is None:
                try:
                    self._today = date.fromisoformat(shop_time.today_business_date(conn))
                except Exception:
                    self._today = date.today()
            all_products = self._get_products_with_sales_data(conn)
            codes = non_stock_codes(conn)
        finally:
            conn.close()

        products_data = [p for p in all_products if is_physical(p, codes)]
        excluded = len(all_products) - len(products_data)
        velocity_distribution = self._calculate_velocity_distribution(products_data)

        all_metrics = [self._calculate_product_metrics(p, velocity_distribution) for p in products_data]
        attention_items = [m for m in all_metrics if m['flags']]
        attention_items.sort(key=lambda x: self._urgency_score(x), reverse=True)

        summary = self._generate_summary(products_data, attention_items)
        summary['excluded_non_stock'] = excluded
        result = {
            'summary': summary,
            'attention_items': attention_items,
            'generated_at': datetime.now().isoformat(),
            'business_date': self._today.isoformat(),
        }
        if include_all:
            result['products'] = all_metrics
            result['velocity_distribution'] = velocity_distribution
        return result

    # ── data ──────────────────────────────────────────────────────────────────

    def _get_products_with_sales_data(self, conn) -> List[Dict]:
        """All non-deleted products with units sold on completed invoices in the last 7/30/90 days."""
        today = self._today or date.today()
        d7, d30, d90 = ((today - timedelta(days=n)).isoformat() for n in (7, 30, 90))
        day = "substr(COALESCE(i.business_date, i.sale_date), 1, 10)"
        query = f"""
            SELECT
                p.id, p.code, p.name, p.category, p.brand, p.tyre_size, p.pattern, p.condition,
                p.current_stock, p.reorder_level, p.last_cost_price, p.selling_price, p.supplier,
                p.created_at, p.updated_at,
                COALESCE(SUM(CASE WHEN {day} >= ? AND i.status = 'completed' THEN ii.quantity END), 0) AS qty_sold_7d,
                COALESCE(SUM(CASE WHEN {day} >= ? AND i.status = 'completed' THEN ii.quantity END), 0) AS qty_sold_30d,
                COALESCE(SUM(CASE WHEN {day} >= ? AND i.status = 'completed' THEN ii.quantity END), 0) AS qty_sold_90d,
                MAX(CASE WHEN ii.product_id IS NOT NULL AND i.status = 'completed' THEN {day} END) AS last_sold_date,
                COUNT(DISTINCT CASE WHEN ii.product_id IS NOT NULL AND i.status = 'completed' THEN i.id END) AS sale_count
            FROM products p
            LEFT JOIN invoice_items ii ON ii.product_id = p.id
            LEFT JOIN invoices i ON i.id = ii.invoice_id
            WHERE (p.deleted = 0 OR p.deleted IS NULL)
            GROUP BY p.id
            ORDER BY p.name
        """
        rows = conn.execute(query, (d7, d30, d90)).fetchall()
        return [dict(r) for r in rows]

    def _calculate_velocity_distribution(self, products_data: List[Dict]) -> Dict[str, Any]:
        velocities = sorted(float(p['qty_sold_30d']) / 30.0 for p in products_data if float(p['qty_sold_30d']) > 0)
        if not velocities:
            return {'has_sales_data': False, 'product_count_with_sales': 0,
                    'p25': 0.0, 'p50': 0.0, 'p75': 0.0, 'classification_method': 'no_data'}
        n = len(velocities)
        return {
            'has_sales_data': True,
            'product_count_with_sales': n,
            'p25': velocities[max(0, int(n * 0.25) - 1)],
            'p50': velocities[max(0, int(n * 0.50) - 1)],
            'p75': velocities[max(0, int(n * 0.75) - 1)],
            'classification_method': 'relative_percentile',
        }

    # ── per product ───────────────────────────────────────────────────────────

    @staticmethod
    def stock_state(current_stock: float, reorder_level: float) -> str:
        if current_stock <= 0:
            return 'out_of_stock'
        if reorder_level > 0 and current_stock < reorder_level:
            return 'below_reorder'
        if reorder_level > 0 and current_stock == reorder_level:
            return 'at_reorder'
        return 'ok'

    def _calculate_product_metrics(self, product_data: Dict, velocity_dist: Dict) -> Dict[str, Any]:
        current_stock = float(product_data['current_stock'] or 0)
        reorder_level = float(product_data['reorder_level'] or 0)
        qty_7d = float(product_data['qty_sold_7d'])
        qty_30d = float(product_data['qty_sold_30d'])
        qty_90d = float(product_data['qty_sold_90d'])
        last_sold_date = product_data['last_sold_date']
        sale_count = int(product_data['sale_count'])

        avg_daily_30d = qty_30d / 30.0 if qty_30d > 0 else 0
        avg_daily_90d = qty_90d / 90.0 if qty_90d > 0 else 0
        days_since_last_sale = self._calculate_days_since(last_sold_date)
        stock_cover_30d = self._calculate_stock_cover(current_stock, avg_daily_30d, 30)
        stock_cover_90d = self._calculate_stock_cover(current_stock, avg_daily_90d, 90)
        state = self.stock_state(current_stock, reorder_level)

        flags = self._determine_flags(product_data, current_stock, reorder_level, qty_7d, qty_30d, qty_90d,
                                      days_since_last_sale, avg_daily_30d, stock_cover_30d, sale_count)
        classification_fast = self._classify_fast_moving(avg_daily_30d, velocity_dist, product_data['created_at'])
        classification_slow = self._classify_slow_moving(avg_daily_30d, qty_30d, days_since_last_sale, sale_count,
                                                         velocity_dist, product_data['created_at'])
        metrics = {
            'product_id': product_data['id'],
            'product_code': product_data['code'],
            'product_name': product_data['name'],
            'category': product_data.get('category') or '',
            'brand': product_data.get('brand') or '',
            'tyre_size': product_data.get('tyre_size') or '',
            'pattern': product_data.get('pattern') or '',
            'condition': product_data.get('condition') or '',
            'supplier': product_data.get('supplier') or '',
            'last_cost_price': float(product_data.get('last_cost_price') or 0),
            'selling_price': (float(product_data['selling_price'])
                              if product_data.get('selling_price') is not None else None),
            'created_at': product_data.get('created_at'),

            'current_stock': current_stock,
            'reorder_level': reorder_level,
            'stock_vs_reorder': current_stock - reorder_level,
            'units_below_reorder': max(0.0, reorder_level - current_stock) if state in ('below_reorder', 'out_of_stock') else 0.0,
            'is_reorder_level_set': reorder_level > 0,
            'stock_state': state,

            'units_sold_7d': qty_7d,
            'units_sold_30d': qty_30d,
            'units_sold_90d': qty_90d,
            'average_daily_sales_30d': round(avg_daily_30d, 4),
            'average_daily_sales_90d': round(avg_daily_90d, 4),
            'total_sales_transactions': sale_count,
            'last_sold_date': last_sold_date,
            'days_since_last_sale': days_since_last_sale,
            'has_ever_sold': sale_count > 0,
            'estimated_days_remaining_30d': stock_cover_30d,
            'estimated_days_remaining_90d': stock_cover_90d,
            'stock_cover_reliability_30d': 'high' if qty_30d > 0 else 'insufficient',
            'stock_cover_reliability_90d': 'high' if qty_90d > 0 else 'insufficient',

            'fast_moving_status': classification_fast['status'],
            'fast_moving_reason': classification_fast['reason'],
            'slow_moving_status': classification_slow['status'],
            'slow_moving_reason': classification_slow['reason'],
            'dormant_status': 'dormant' if (days_since_last_sale and days_since_last_sale > 90) else 'active',
            'flags': flags,
        }
        metrics['severity'] = self.severity(metrics)
        metrics['reason'] = self.describe(metrics)
        return metrics

    def _determine_flags(self, product: Dict, current_stock: float, reorder_level: float, qty_7d: float,
                         qty_30d: float, qty_90d: float, days_since_last: Optional[int], avg_daily_30d: float,
                         stock_cover_30d: Optional[float], sale_count: int) -> List[str]:
        flags = []
        state = self.stock_state(current_stock, reorder_level)
        if state == 'out_of_stock':
            flags.append('OUT_OF_STOCK')
        elif state == 'below_reorder':
            flags.append('BELOW_REORDER_LEVEL')
        elif state == 'at_reorder':
            flags.append('AT_REORDER_LEVEL')

        # Selling at least 0.5 a day while stock is under twice the reorder level.
        if (reorder_level > 0 and current_stock < reorder_level * 2 and qty_30d > 0 and avg_daily_30d >= 0.5):
            flags.append('LOW_STOCK_FAST_MOVING')

        # Less than a week of stock left at the 30-day rate (only for products that are still in stock).
        if current_stock > 0 and stock_cover_30d is not None and stock_cover_30d < 7:
            flags.append('STOCK_COVER_LOW')

        newly_created = self._is_newly_created(product['created_at'])
        # Stock on hand that sold fewer than 1 in 30 days but did sell in the last 90 (dormant covers older).
        if (current_stock > 0 and current_stock > reorder_level * 2 and qty_30d < 1 and sale_count > 0
                and not (days_since_last is not None and days_since_last > 90) and not newly_created):
            flags.append('SLOW_MOVING_STOCK')
        if sale_count == 0 and current_stock > 0 and not newly_created:
            flags.append('NEVER_SOLD')
        if reorder_level <= 0 and not newly_created:
            flags.append('NO_REORDER_LEVEL')
        if days_since_last is not None and days_since_last > 90 and sale_count > 0 and current_stock > 0:
            flags.append('DORMANT')
        return flags

    @staticmethod
    def severity(m: Dict) -> str:
        state = m['stock_state']
        if state == 'out_of_stock':
            if m['units_sold_30d'] > 0:
                return 'high'
            return 'medium' if m['units_sold_90d'] > 0 else 'low'
        if 'STOCK_COVER_LOW' in m['flags'] and m['units_sold_30d'] > 0:
            return 'high'
        if state == 'below_reorder':
            return 'medium'
        return 'low'

    @staticmethod
    def describe(m: Dict) -> str:
        """One specific sentence built only from the calculated figures."""
        stock, reorder = m['current_stock'], m['reorder_level']
        sold30, sold90 = m['units_sold_30d'], m['units_sold_90d']
        cover = m['estimated_days_remaining_30d']
        last = _date_label(m['last_sold_date'])
        state = m['stock_state']
        if state == 'out_of_stock':
            if sold30 > 0:
                return f"Out of stock. Sold {_qty(sold30)} in the last 30 days (last sale {last})."
            if sold90 > 0:
                return f"Out of stock. Sold {_qty(sold90)} in the last 90 days, none in the last 30."
            if m['has_ever_sold']:
                return f"Out of stock. No sale in the last 90 days (last sale {last}), so reordering is not urgent."
            return "Out of stock and no sales recorded in AutoStack, so reordering is not urgent."
        if sold30 > 0:
            sales = f"Sold {_qty(sold30)} in 30 days" + (f", about {cover:g} days of stock left." if cover else ".")
        elif sold90 > 0:
            sales = f"Sold {_qty(sold90)} in 90 days, none in the last 30."
        else:
            sales = "No sales in 90 days."
        if state == 'below_reorder':
            return (f"{_qty(stock)} in stock, {_qty(m['units_below_reorder'])} below the reorder level of "
                    f"{_qty(reorder)}. {sales}")
        if state == 'at_reorder':
            return f"{_qty(stock)} in stock, at the reorder level of {_qty(reorder)}. {sales}"
        if 'STOCK_COVER_LOW' in m['flags']:
            return f"{_qty(stock)} in stock. {sales}"
        if 'DORMANT' in m['flags']:
            return f"{_qty(stock)} in stock; last sale {m['days_since_last_sale']} days ago ({last})."
        if 'NEVER_SOLD' in m['flags']:
            since = _date_label(m.get('created_at'))
            return (f"{_qty(stock)} in stock; no sales recorded in AutoStack"
                    + (f" since it was added on {since}." if since else "."))
        if 'SLOW_MOVING_STOCK' in m['flags']:
            return f"{_qty(stock)} in stock. {sales}"
        if 'NO_REORDER_LEVEL' in m['flags']:
            return f"{_qty(stock)} in stock; no reorder level set. {sales}"
        return f"{_qty(stock)} in stock. {sales}"

    # ── classification ────────────────────────────────────────────────────────

    def _classify_fast_moving(self, avg_daily: float, velocity_dist: Dict, created_at: str) -> Dict[str, str]:
        if self._is_newly_created(created_at):
            return {'status': 'insufficient_data', 'reason': 'Product created < 30 days ago'}
        if avg_daily == 0:
            return {'status': 'never_sold', 'reason': 'No sales in the last 30 days'}
        if not velocity_dist['has_sales_data']:
            return {'status': 'insufficient_data', 'reason': 'Tenant has no sales history yet'}
        if avg_daily >= velocity_dist['p75']:
            return {'status': 'fast_moving', 'reason': f'Top 25% in this shop ({avg_daily:.2f} units/day)'}
        if avg_daily >= velocity_dist['p50']:
            return {'status': 'normal_moving', 'reason': f'Top 50% in this shop ({avg_daily:.2f} units/day)'}
        if avg_daily >= velocity_dist['p25']:
            return {'status': 'slow_moving', 'reason': f'Bottom 50% in this shop ({avg_daily:.2f} units/day)'}
        return {'status': 'very_slow_moving', 'reason': f'Bottom 25% in this shop ({avg_daily:.2f} units/day)'}

    def _classify_slow_moving(self, avg_daily: float, qty_30d: float, days_since_last: Optional[int],
                              sale_count: int, velocity_dist: Dict, created_at: str) -> Dict[str, str]:
        if self._is_newly_created(created_at):
            return {'status': 'insufficient_data', 'reason': 'Product created < 30 days ago'}
        if days_since_last is not None and days_since_last > 90 and sale_count > 0:
            return {'status': 'dormant', 'reason': f'No sales for {days_since_last} days'}
        if sale_count == 0:
            return {'status': 'never_sold', 'reason': 'No sales recorded'}
        if days_since_last is None:
            return {'status': 'insufficient_data', 'reason': 'Cannot determine last sale date'}
        if qty_30d < 0.5:
            return {'status': 'slow_moving', 'reason': f'Only {_qty(qty_30d)} units in last 30 days'}
        return {'status': 'not_slow_moving', 'reason': f'Regular activity ({_qty(qty_30d)} units in 30 days)'}

    # ── helpers ───────────────────────────────────────────────────────────────

    def _calculate_stock_cover(self, current_stock: float, avg_daily: float, period_days: int) -> Optional[float]:
        if current_stock <= 0:
            return 0
        if avg_daily == 0:
            return None
        return round(current_stock / avg_daily, 1)

    def _calculate_days_since(self, date_str: Optional[str]) -> Optional[int]:
        if not date_str:
            return None
        try:
            last_date = datetime.fromisoformat(str(date_str)[:10]).date()
        except (ValueError, TypeError, AttributeError):
            return None
        return ((self._today or date.today()) - last_date).days

    def _is_newly_created(self, created_at: str) -> bool:
        try:
            created_date = datetime.fromisoformat(str(created_at)).date()
        except (ValueError, TypeError, AttributeError):
            return False
        return ((self._today or date.today()) - created_date).days < 30

    def _urgency_score(self, item: Dict) -> float:
        score = SEVERITY_ORDER.get(item.get('severity'), 0) * 10000.0
        weights = {'OUT_OF_STOCK': 1000, 'BELOW_REORDER_LEVEL': 500, 'LOW_STOCK_FAST_MOVING': 400,
                   'STOCK_COVER_LOW': 200, 'AT_REORDER_LEVEL': 100, 'DORMANT': 50, 'NO_REORDER_LEVEL': 10,
                   'SLOW_MOVING_STOCK': 5, 'NEVER_SOLD': 5}
        score += sum(weights.get(flag, 0) for flag in item['flags'])
        return score + float(item.get('units_sold_30d') or 0)

    def _generate_summary(self, all_products: List[Dict], attention_items: List[Dict]) -> Dict[str, Any]:
        total_products = len(all_products)
        states = [self.stock_state(float(p['current_stock'] or 0), float(p['reorder_level'] or 0))
                  for p in all_products]
        out_of_stock = states.count('out_of_stock')
        below = states.count('below_reorder')
        at = states.count('at_reorder')
        # Legacy count kept for existing callers: every product at or under a set reorder level, including
        # products that are out of stock. The page uses the three separate counts instead.
        low_stock = sum(1 for p in all_products if float(p['reorder_level'] or 0) > 0
                        and float(p['current_stock'] or 0) <= float(p['reorder_level'] or 0))
        severities = [i['severity'] for i in attention_items
                      if i['stock_state'] != 'ok' or 'STOCK_COVER_LOW' in i['flags']]
        return {
            'total_products': total_products,
            'active_products': sum(1 for p in all_products if int(p['sale_count']) > 0),
            'dormant_products': sum(1 for p in all_products if int(p['sale_count']) == 0),
            'out_of_stock_count': out_of_stock,
            'below_reorder_count': below,
            'at_reorder_count': at,
            'low_stock_count': low_stock,
            'high_priority_count': severities.count('high'),
            'products_needing_attention': len(attention_items),
            'total_stock_units': round(sum(max(0.0, float(p['current_stock'] or 0)) for p in all_products), 2),
            'status': self._compute_overall_status(out_of_stock, low_stock, total_products),
        }

    def _compute_overall_status(self, out_of_stock: int, low_stock: int, total: int) -> str:
        if total == 0:
            return 'no_products'
        if out_of_stock > 0:
            return 'critical'
        low_pct = (low_stock / total) * 100
        if low_pct > 20:
            return 'warning'
        if low_pct > 5:
            return 'caution'
        return 'healthy'


def get_stock_intelligence(tenant_id: str, get_conn_func) -> StockIntelligenceEngine:
    return StockIntelligenceEngine(tenant_id, get_conn_func)
