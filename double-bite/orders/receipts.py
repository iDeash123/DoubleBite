import hashlib
import hmac
import io
import logging
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config.constants import (
    DEFAULT_RECEIPT_FISCAL_POS_ID,
    DEFAULT_RECEIPT_MERCHANT_NAME,
    DEFAULT_RECEIPT_MERCHANT_TAX_ID,
    DEFAULT_RESTAURANT_ADDRESS,
    DEFAULT_RESTAURANT_HOTLINE,
)
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from .models import Order, OrderStatus, PaymentStatus

logger = logging.getLogger('orders')

_CENT = Decimal('0.01')
_KYIV_TZ = ZoneInfo('Europe/Kyiv')
_RECEIPT_CODE_ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ'
_MAX_RECEIPT_NUMBER_ATTEMPTS = 20
_FONT_LOCK = threading.Lock()
_FONT_REGULAR_NAME = 'DBReceiptMono'
_FONT_BOLD_NAME = 'DBReceiptMonoBold'
_FONTS_REGISTERED = False


@dataclass(frozen=True)
class ReceiptItemData:
    dish_title: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    options_text: str = ''


@dataclass(frozen=True)
class ReceiptData:
    order_number: str
    receipt_number: str
    issued_at_kyiv: str
    fiscal_code: str
    is_fiscal: bool
    merchant_name: str
    merchant_tax_id: str
    fiscal_pos_id: str
    customer_name: str
    delivery_address: str
    payment_method_label: str
    payment_status_label: str
    stripe_payment_intent_id: str
    items: tuple[ReceiptItemData, ...]
    subtotal_amount: Decimal
    discount_amount: Decimal
    promotion_title: str
    delivery_fee_amount: Decimal
    total_amount: Decimal
    tracking_url: str


def _quantize_money(value: Decimal | int | str | None) -> Decimal:
    if value is None:
        return Decimal('0.00')
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    return dec.quantize(_CENT, rounding=ROUND_HALF_UP)


def _to_kyiv(dt: datetime | None) -> datetime:
    current = dt if dt is not None else timezone.now()
    if timezone.is_naive(current):
        return current.replace(tzinfo=_KYIV_TZ)
    return current.astimezone(_KYIV_TZ)


def format_kyiv_timestamp(dt: datetime | None) -> str:
    return _to_kyiv(dt).strftime('%d.%m.%Y %H:%M:%S')


def generate_receipt_number(issued_at: datetime | None = None) -> str:
    kyiv_dt = _to_kyiv(issued_at)
    date_part = kyiv_dt.strftime('%Y%m%d')
    suffix = ''.join(secrets.choice(_RECEIPT_CODE_ALPHABET) for _ in range(6))
    return f'CHK-{date_part}-{suffix}'


def compute_receipt_fiscal_code(
    *,
    order_number: str,
    receipt_number: str,
    total_amount: Decimal,
    issued_at: datetime,
) -> str:
    secret_bytes = str(getattr(settings, 'SECRET_KEY', '') or 'double-bite').encode('utf-8')
    total_str = f'{_quantize_money(total_amount):.2f}'
    kyiv_iso = _to_kyiv(issued_at).strftime('%Y-%m-%dT%H:%M:%S')
    message = f'{order_number}|{receipt_number}|{total_str}|{kyiv_iso}'.encode()
    digest = hmac.new(secret_bytes, message, hashlib.sha256).hexdigest().upper()
    return f'{digest[:4]}-{digest[4:8]}'


def _ensure_pdf_fonts_registered() -> None:
    global _FONTS_REGISTERED
    if _FONTS_REGISTERED:
        return
    with _FONT_LOCK:
        if _FONTS_REGISTERED:
            return
        fonts_dir = Path(settings.BASE_DIR) / 'static' / 'fonts' / 'pdf'
        regular_path = fonts_dir / 'JetBrainsMono-Regular.ttf'
        bold_path = fonts_dir / 'JetBrainsMono-Bold.ttf'
        if not regular_path.is_file() or not bold_path.is_file():
            raise FileNotFoundError(
                f'Local PDF fonts not found in {fonts_dir}'
            )
        registered = set(pdfmetrics.getRegisteredFontNames())
        if _FONT_REGULAR_NAME not in registered:
            pdfmetrics.registerFont(TTFont(_FONT_REGULAR_NAME, str(regular_path)))
        if _FONT_BOLD_NAME not in registered:
            pdfmetrics.registerFont(TTFont(_FONT_BOLD_NAME, str(bold_path)))
        _FONTS_REGISTERED = True


def _wrap_text(text: str, font_name: str, font_size: float, max_width: float) -> list[str]:
    cleaned = ' '.join(str(text or '').split()).strip()
    if not cleaned:
        return []
    if pdfmetrics.stringWidth(cleaned, font_name, font_size) <= max_width:
        return [cleaned]

    lines: list[str] = []
    current = ''
    for word in cleaned.split(' '):
        if not current:
            if pdfmetrics.stringWidth(word, font_name, font_size) <= max_width:
                current = word
                continue
            chunk = ''
            for ch in word:
                candidate = chunk + ch
                if pdfmetrics.stringWidth(candidate, font_name, font_size) <= max_width or not chunk:
                    chunk = candidate
                else:
                    lines.append(chunk)
                    chunk = ch
            current = chunk
            continue

        candidate = f'{current} {word}'
        if pdfmetrics.stringWidth(candidate, font_name, font_size) <= max_width:
            current = candidate
        else:
            lines.append(current)
            if pdfmetrics.stringWidth(word, font_name, font_size) <= max_width:
                current = word
            else:
                chunk = ''
                for ch in word:
                    cand = chunk + ch
                    if pdfmetrics.stringWidth(cand, font_name, font_size) <= max_width or not chunk:
                        chunk = cand
                    else:
                        lines.append(chunk)
                        chunk = ch
                current = chunk
    if current:
        lines.append(current)
    return lines


def _format_options_text(selected_options: Any) -> str:
    if not isinstance(selected_options, list):
        return ''
    names: list[str] = []
    for opt in selected_options:
        if isinstance(opt, dict):
            name = str(opt.get('name') or '').strip()
            if name:
                names.append(name)
    return ', '.join(names)


class ReceiptService:
    @staticmethod
    def get_receipt_filename(order_number: str) -> str:
        safe_code = ''.join(
            ch for ch in str(order_number or 'ORDER') if ch.isalnum() or ch in ('-', '_')
        ) or 'ORDER'
        return f'DoubleBite_Receipt_{safe_code}.pdf'

    @staticmethod
    def is_receipt_available(order: Any) -> bool:
        if getattr(order, 'status', '') == OrderStatus.CANCELLED:
            return False
        if getattr(order, 'is_online_payment', False):
            return bool(
                getattr(order, 'payment_status', '') == PaymentStatus.PAID
                or bool(str(getattr(order, 'receipt_number', '') or '').strip())
            )
        return True

    @classmethod
    def ensure_receipt_metadata(cls, order: Any) -> Any:
        existing_num_attr = str(getattr(order, 'receipt_number', '') or '').strip()
        existing_code_attr = str(getattr(order, 'receipt_fiscal_code', '') or '').strip()
        existing_issued_attr = getattr(order, 'receipt_issued_at', None)
        if existing_num_attr and existing_code_attr and existing_issued_attr is not None:
            return order

        order_pk = getattr(order, 'pk', None)
        if not order_pk:
            issued_at = existing_issued_attr or timezone.now()
            receipt_number = existing_num_attr or generate_receipt_number(issued_at)
            fiscal_code = existing_code_attr or compute_receipt_fiscal_code(
                order_number=str(getattr(order, 'order_number', '') or 'DB-PREVIEW'),
                receipt_number=receipt_number,
                total_amount=_quantize_money(getattr(order, 'total_amount', Decimal('0.00'))),
                issued_at=issued_at,
            )
            order.receipt_number = receipt_number
            order.receipt_issued_at = issued_at
            order.receipt_fiscal_code = fiscal_code
            return order

        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order_pk)
            if (
                (locked_order.receipt_number or '').strip()
                and (locked_order.receipt_fiscal_code or '').strip()
                and locked_order.receipt_issued_at is not None
            ):
                order.receipt_number = locked_order.receipt_number
                order.receipt_issued_at = locked_order.receipt_issued_at
                order.receipt_fiscal_code = locked_order.receipt_fiscal_code
                order.updated_at = locked_order.updated_at
                return locked_order

            issued_at = locked_order.receipt_issued_at or timezone.now()
            existing_num = (locked_order.receipt_number or '').strip()

            if existing_num:
                locked_order.receipt_issued_at = issued_at
                locked_order.receipt_fiscal_code = (
                    (locked_order.receipt_fiscal_code or '').strip()
                    or compute_receipt_fiscal_code(
                        order_number=locked_order.order_number,
                        receipt_number=existing_num,
                        total_amount=_quantize_money(locked_order.total_amount),
                        issued_at=issued_at,
                    )
                )
                locked_order.save(
                    update_fields=[
                        'receipt_issued_at',
                        'receipt_fiscal_code',
                        'updated_at',
                    ]
                )
            else:
                saved = False
                for attempt in range(_MAX_RECEIPT_NUMBER_ATTEMPTS):
                    candidate = generate_receipt_number(issued_at)
                    if Order.objects.filter(receipt_number=candidate).exists():
                        continue
                    fiscal_code = compute_receipt_fiscal_code(
                        order_number=locked_order.order_number,
                        receipt_number=candidate,
                        total_amount=_quantize_money(locked_order.total_amount),
                        issued_at=issued_at,
                    )
                    locked_order.receipt_number = candidate
                    locked_order.receipt_issued_at = issued_at
                    locked_order.receipt_fiscal_code = fiscal_code
                    try:
                        with transaction.atomic():
                            locked_order.save(
                                update_fields=[
                                    'receipt_number',
                                    'receipt_issued_at',
                                    'receipt_fiscal_code',
                                    'updated_at',
                                ]
                            )
                        saved = True
                        break
                    except IntegrityError:
                        locked_order.receipt_number = ''
                        if attempt == _MAX_RECEIPT_NUMBER_ATTEMPTS - 1:
                            raise
                if not saved:
                    raise RuntimeError('Не вдалося згенерувати унікальний номер чека.')

            order.receipt_number = locked_order.receipt_number
            order.receipt_issued_at = locked_order.receipt_issued_at
            order.receipt_fiscal_code = locked_order.receipt_fiscal_code
            order.updated_at = locked_order.updated_at
            return locked_order

    @classmethod
    def build_receipt_data(
        cls,
        order: Any,
        *,
        domain: str | None = None,
        protocol: str | None = None,
    ) -> ReceiptData:
        from .emails import get_tracking_url

        cls.ensure_receipt_metadata(order)

        prefetched = getattr(order, '_prefetched_objects_cache', None)
        items_manager = getattr(order, 'items', None)
        order_pk = getattr(order, 'pk', None)
        if isinstance(prefetched, dict) and 'items' in prefetched and items_manager is not None:
            raw_items = list(items_manager.all())
        elif (order_pk or items_manager is not None) and callable(getattr(items_manager, 'all', None)):
            raw_items = list(items_manager.all())
        else:
            raw_items = []

        receipt_items: list[ReceiptItemData] = []
        items_sum = Decimal('0.00')
        for item in raw_items:
            unit_price = _quantize_money(getattr(item, 'price', Decimal('0.00')))
            qty = max(1, int(getattr(item, 'quantity', 1) or 1))
            line_total = _quantize_money(unit_price * qty)
            items_sum += line_total
            receipt_items.append(
                ReceiptItemData(
                    dish_title=str(getattr(item, 'dish_title', '') or 'Страва').strip(),
                    quantity=qty,
                    unit_price=unit_price,
                    line_total=line_total,
                    options_text=_format_options_text(getattr(item, 'selected_options', None)),
                )
            )

        total_amount = _quantize_money(getattr(order, 'total_amount', Decimal('0.00')))
        discount_amount = _quantize_money(getattr(order, 'discount_amount', Decimal('0.00')))
        delivery_fee_amount = _quantize_money(getattr(order, 'delivery_fee_amount', Decimal('0.00')))
        raw_subtotal = _quantize_money(getattr(order, 'subtotal_amount', Decimal('0.00')))
        if raw_subtotal > Decimal('0.00'):
            subtotal_amount = raw_subtotal
        elif items_sum > Decimal('0.00'):
            subtotal_amount = _quantize_money(items_sum)
        else:
            subtotal_amount = max(
                Decimal('0.00'),
                _quantize_money(total_amount + discount_amount - delivery_fee_amount),
            )

        promotion_title = ''
        if getattr(order, 'applied_promotion_id', None) is not None:
            promo = getattr(order, 'applied_promotion', None)
            if promo is not None:
                promotion_title = str(getattr(promo, 'title', '') or '').strip()

        merchant_name = str(
            getattr(settings, 'RECEIPT_MERCHANT_NAME', '') or DEFAULT_RECEIPT_MERCHANT_NAME
        ).strip()
        merchant_tax_id = str(
            getattr(settings, 'RECEIPT_MERCHANT_TAX_ID', '') or DEFAULT_RECEIPT_MERCHANT_TAX_ID
        ).strip()
        fiscal_pos_id = str(
            getattr(settings, 'RECEIPT_FISCAL_POS_ID', '') or DEFAULT_RECEIPT_FISCAL_POS_ID
        ).strip()

        is_fiscal = bool(
            getattr(order, 'is_online_payment', False)
            and getattr(order, 'payment_status', '') == PaymentStatus.PAID
        )
        tracking_url = get_tracking_url(order, domain=domain, protocol=protocol)

        payment_method_getter = getattr(order, 'get_payment_method_display', None)
        payment_method_label = (
            str(payment_method_getter()) if callable(payment_method_getter) else ''
        )
        payment_status_getter = getattr(order, 'get_payment_status_display', None)
        if callable(payment_status_getter):
            payment_status_label = str(payment_status_getter())
        else:
            status_getter = getattr(order, 'get_status_display', None)
            payment_status_label = str(status_getter()) if callable(status_getter) else ''

        issued_at_dt = getattr(order, 'receipt_issued_at', None) or getattr(order, 'created_at', None)

        return ReceiptData(
            order_number=str(getattr(order, 'order_number', '') or ''),
            receipt_number=str(getattr(order, 'receipt_number', '') or ''),
            issued_at_kyiv=format_kyiv_timestamp(issued_at_dt),
            fiscal_code=str(getattr(order, 'receipt_fiscal_code', '') or ''),
            is_fiscal=is_fiscal,
            merchant_name=merchant_name,
            merchant_tax_id=merchant_tax_id,
            fiscal_pos_id=fiscal_pos_id,
            customer_name=str(getattr(order, 'customer_name', '') or '').strip(),
            delivery_address=str(getattr(order, 'delivery_address', '') or '').strip(),
            payment_method_label=payment_method_label,
            payment_status_label=payment_status_label,
            stripe_payment_intent_id=str(getattr(order, 'stripe_payment_intent_id', '') or '').strip(),
            items=tuple(receipt_items),
            subtotal_amount=subtotal_amount,
            discount_amount=discount_amount,
            promotion_title=promotion_title,
            delivery_fee_amount=delivery_fee_amount,
            total_amount=total_amount,
            tracking_url=tracking_url,
        )

    @classmethod
    def build_receipt_pdf(
        cls,
        order: Order,
        *,
        domain: str | None = None,
        protocol: str | None = None,
        receipt_data: ReceiptData | None = None,
    ) -> bytes:
        _ensure_pdf_fonts_registered()
        data = (
            receipt_data
            if receipt_data is not None
            else cls.build_receipt_data(order, domain=domain, protocol=protocol)
        )

        restaurant_address = str(
            getattr(settings, 'RESTAURANT_ADDRESS', '') or DEFAULT_RESTAURANT_ADDRESS
        ).strip()
        restaurant_hotline = str(
            getattr(settings, 'RESTAURANT_HOTLINE', '') or DEFAULT_RESTAURANT_HOTLINE
        ).strip()

        page_width = 80 * mm
        margin_x = 5 * mm
        margin_top = 6 * mm
        margin_bottom = 6 * mm
        usable_width = page_width - (2 * margin_x)
        qr_size = 28 * mm
        divider = '-' * 32

        ops: list[tuple[str, Any]] = []

        def add_center(text: str, font: str, size: float, leading: float) -> None:
            for line in _wrap_text(text, font, size, usable_width):
                ops.append(('center', (line, font, size, leading)))

        def add_left(text: str, font: str, size: float, leading: float) -> None:
            for line in _wrap_text(text, font, size, usable_width):
                ops.append(('left', (line, font, size, leading)))

        def add_kv(left_text: str, right_text: str, font: str, size: float, leading: float) -> None:
            right_w = pdfmetrics.stringWidth(right_text, font, size)
            gap = 4.0
            avail_left = usable_width - right_w - gap
            if avail_left > 24.0 and pdfmetrics.stringWidth(left_text, font, size) <= avail_left:
                ops.append(('kv', (left_text, right_text, font, size, leading)))
            else:
                add_left(left_text, font, size, leading)
                ops.append(('right', (right_text, font, size, leading)))

        def add_space(points: float) -> None:
            ops.append(('space', points))

        add_center('DOUBLE BITE', _FONT_BOLD_NAME, 12.0, 14.5)
        add_center(data.merchant_name, _FONT_BOLD_NAME, 7.5, 10.0)
        add_center(f'ЄДРПОУ/ІПН: {data.merchant_tax_id}', _FONT_REGULAR_NAME, 7.0, 9.5)
        add_center(restaurant_address, _FONT_REGULAR_NAME, 7.0, 9.5)
        add_center(restaurant_hotline, _FONT_REGULAR_NAME, 7.0, 9.5)
        add_center(f'ФН: {data.fiscal_pos_id}', _FONT_REGULAR_NAME, 7.0, 9.5)
        add_space(4.0)
        add_center(divider, _FONT_REGULAR_NAME, 7.5, 9.0)
        add_space(2.0)

        doc_title = (
            'ФІСКАЛЬНИЙ ЕЛЕКТРОННИЙ ЧЕК'
            if data.is_fiscal
            else 'ТОВАРНИЙ ЧЕК ЗАМОВЛЕННЯ'
        )
        add_center(doc_title, _FONT_BOLD_NAME, 8.5, 11.5)
        add_space(2.0)

        add_left(f'Чек № {data.receipt_number}', _FONT_BOLD_NAME, 7.5, 10.0)
        add_left(f'Замовлення: #{data.order_number}', _FONT_BOLD_NAME, 7.5, 10.0)
        add_left(f'Дата: {data.issued_at_kyiv} (Київ)', _FONT_REGULAR_NAME, 7.0, 9.5)
        if data.customer_name:
            add_left(f'Клієнт: {data.customer_name}', _FONT_REGULAR_NAME, 7.0, 9.5)
        if data.delivery_address:
            add_left(f'Адреса: {data.delivery_address}', _FONT_REGULAR_NAME, 7.0, 9.5)

        add_space(2.0)
        add_center(divider, _FONT_REGULAR_NAME, 7.5, 9.0)
        add_space(2.0)

        if data.items:
            for item in data.items:
                add_left(item.dish_title, _FONT_BOLD_NAME, 7.5, 10.0)
                if item.options_text:
                    add_left(f'+ {item.options_text}', _FONT_REGULAR_NAME, 6.8, 9.0)
                qty_expr = f'{item.quantity} x {item.unit_price:.2f}'
                line_val = f'{item.line_total:.2f} грн'
                add_kv(qty_expr, line_val, _FONT_REGULAR_NAME, 7.2, 9.8)
                add_space(2.0)
        else:
            add_kv(
                f'Замовлення #{data.order_number}',
                f'{data.subtotal_amount:.2f} грн',
                _FONT_REGULAR_NAME,
                7.2,
                9.8,
            )

        add_center(divider, _FONT_REGULAR_NAME, 7.5, 9.0)
        add_space(2.0)

        add_kv('Сума страв:', f'{data.subtotal_amount:.2f} грн', _FONT_REGULAR_NAME, 7.5, 10.5)
        if data.discount_amount > Decimal('0.00'):
            discount_label = (
                f'Знижка ({data.promotion_title}):'
                if data.promotion_title
                else 'Знижка:'
            )
            add_kv(
                discount_label,
                f'-{data.discount_amount:.2f} грн',
                _FONT_REGULAR_NAME,
                7.2,
                10.0,
            )
        delivery_value = (
            'Безкоштовно'
            if data.delivery_fee_amount <= Decimal('0.00')
            else f'{data.delivery_fee_amount:.2f} грн'
        )
        add_kv('Доставка:', delivery_value, _FONT_REGULAR_NAME, 7.5, 10.5)
        add_space(2.0)
        total_label = 'СПЛАЧЕНО:' if data.is_fiscal else 'РАЗОМ ДО СПЛАТИ:'
        add_kv(total_label, f'{data.total_amount:.2f} грн', _FONT_BOLD_NAME, 8.5, 12.0)

        add_space(2.0)
        add_center(divider, _FONT_REGULAR_NAME, 7.5, 9.0)
        add_space(2.0)

        add_left(f'Оплата: {data.payment_method_label}', _FONT_REGULAR_NAME, 7.0, 9.5)
        add_left(f'Статус: {data.payment_status_label}', _FONT_REGULAR_NAME, 7.0, 9.5)
        if data.stripe_payment_intent_id:
            add_left(
                f'Транзакція Stripe: {data.stripe_payment_intent_id}',
                _FONT_REGULAR_NAME,
                6.6,
                9.0,
            )
        add_left(f'ФК: {data.fiscal_code}', _FONT_BOLD_NAME, 7.5, 10.5)
        add_space(6.0)

        qr_block_height = qr_size + 16.0
        ops_height = 0.0
        for kind, payload in ops:
            if kind == 'space':
                ops_height += float(payload)
            elif kind == 'kv':
                ops_height += float(payload[4])
            else:
                ops_height += float(payload[3])

        page_height = margin_top + ops_height + qr_block_height + margin_bottom
        buffer = io.BytesIO()
        pdf_canvas = Canvas(buffer, pagesize=(page_width, page_height))
        pdf_canvas.setTitle(f'Double Bite — Чек #{data.order_number}')
        pdf_canvas.setAuthor(data.merchant_name)
        pdf_canvas.setSubject(f'Чек {data.receipt_number}')

        cursor_y = page_height - margin_top
        for kind, payload in ops:
            if kind == 'space':
                cursor_y -= float(payload)
            elif kind == 'center':
                text, font, size, leading = payload
                pdf_canvas.setFont(font, size)
                cursor_y -= size
                pdf_canvas.drawCentredString(page_width / 2.0, cursor_y, text)
                cursor_y -= leading - size
            elif kind == 'left':
                text, font, size, leading = payload
                pdf_canvas.setFont(font, size)
                cursor_y -= size
                pdf_canvas.drawString(margin_x, cursor_y, text)
                cursor_y -= leading - size
            elif kind == 'right':
                text, font, size, leading = payload
                pdf_canvas.setFont(font, size)
                cursor_y -= size
                pdf_canvas.drawRightString(page_width - margin_x, cursor_y, text)
                cursor_y -= leading - size
            elif kind == 'kv':
                left_text, right_text, font, size, leading = payload
                pdf_canvas.setFont(font, size)
                cursor_y -= size
                pdf_canvas.drawString(margin_x, cursor_y, left_text)
                pdf_canvas.drawRightString(page_width - margin_x, cursor_y, right_text)
                cursor_y -= leading - size

        qr_widget = QrCodeWidget(data.tracking_url)
        min_x, min_y, max_x, max_y = qr_widget.getBounds()
        raw_w = max(1.0, float(max_x - min_x))
        raw_h = max(1.0, float(max_y - min_y))
        drawing = Drawing(
            qr_size,
            qr_size,
            transform=[qr_size / raw_w, 0, 0, qr_size / raw_h, 0, 0],
        )
        drawing.add(qr_widget)
        qr_y = cursor_y - qr_size
        renderPDF.draw(drawing, pdf_canvas, (page_width - qr_size) / 2.0, qr_y)

        caption_y = qr_y - 11.0
        pdf_canvas.setFont(_FONT_REGULAR_NAME, 7.0)
        pdf_canvas.drawCentredString(page_width / 2.0, caption_y, 'Відстежити замовлення')

        pdf_canvas.showPage()
        pdf_canvas.save()
        return buffer.getvalue()
