"""
monobank_service.py — Клієнт Monobank Acquiring API

Документація: https://api.monobank.ua/docs/acquiring.html

Отримання токена:
  1. Зайдіть на https://web.monobank.ua
  2. Бізнес → Еквайринг → Отримати токен
  3. Додайте в .env: MONOBANK_TOKEN=...

Статуси рахунку:
  created    → створено, ще не відкривали
  processing → юзер відкрив сторінку оплати
  hold       → кошти заблоковані (для 2-step)
  success    → оплата пройшла ✅
  failure    → оплата відхилена ❌
  reversed   → повернення
  expired    → час вийшов
"""

import os
import logging
import requests

logger = logging.getLogger(__name__)

MONOBANK_API = 'https://api.monobank.ua'


class MonobankService:
    def __init__(self, token: str = None):
        self.token = token or os.getenv('MONOBANK_TOKEN', '')
        if not self.token:
            logger.warning('MONOBANK_TOKEN не встановлено')

    def _headers(self) -> dict:
        return {'X-Token': self.token, 'Content-Type': 'application/json'}

    # ─────────────────────────────────────
    # ПЕРЕВІРКА ТОКЕНА
    # ─────────────────────────────────────

    def validate_token(self) -> dict:
        """
        Перевіряє токен через Monobank merchant info API.
        Повертає: { 'ok': bool, 'merchant_name': str, 'error': str }
        """
        if not self.token:
            return {'ok': False, 'error': 'Токен не вказано'}
        try:
            resp = requests.get(
                f'{MONOBANK_API}/api/merchant/details',
                headers=self._headers(),
                timeout=10,
            )
            data = resp.json()
            if resp.status_code == 200:
                return {
                    'ok': True,
                    'merchant_name': data.get('merchantName', ''),
                    'merchant_id':   data.get('merchantId', ''),
                }
            return {'ok': False, 'error': data.get('errText', 'Невірний токен')}
        except requests.RequestException as e:
            return {'ok': False, 'error': str(e)}

    # ─────────────────────────────────────
    # СТВОРЕННЯ РАХУНКУ
    # ─────────────────────────────────────

    def create_invoice(self, amount: int, order_id: str,
                       description: str, webhook_url: str) -> dict:
        """
        Створює рахунок на оплату.

        Параметри:
          amount      — сума в копійках (100 грн = 10000)
          order_id    — унікальний ID замовлення
          description — призначення платежу
          webhook_url — відносний URL (/webhook/monobank/...)

        Повертає:
          { 'invoice_id': '...', 'page_url': 'https://pay.monobank.ua/...' }
        """
        base_url = os.getenv('BASE_URL', 'https://yourdomain.com')
        full_webhook = f"{base_url.rstrip('/')}{webhook_url}"

        payload = {
            'amount': amount,
            'ccy': 980,  # UAH
            'merchantPaymInfo': {
                'reference':   order_id,
                'destination': description,
            },
            'redirectUrl':  os.getenv('PAYMENT_REDIRECT_URL', base_url),
            'webHookUrl':   full_webhook,
            'validity':     3600,  # 1 година
        }

        try:
            resp = requests.post(
                f'{MONOBANK_API}/api/merchant/invoice/create',
                json=payload,
                headers=self._headers(),
                timeout=15,
            )
            data = resp.json()
            if resp.status_code == 200 and 'invoiceId' in data:
                return {
                    'invoice_id': data['invoiceId'],
                    'page_url':   data['pageUrl'],
                }
            logger.error('Monobank create_invoice error: %s', data)
            return {'error': data.get('errText', 'Помилка створення рахунку')}
        except requests.RequestException as e:
            logger.error('Monobank request failed: %s', e)
            return {'error': str(e)}

    # ─────────────────────────────────────
    # ПЕРЕВІРКА СТАТУСУ
    # ─────────────────────────────────────

    def check_status(self, invoice_id: str) -> str:
        """
        Перевіряє поточний статус рахунку.
        Повертає: 'success' | 'failure' | 'processing' | 'created' | 'expired' | 'error'
        """
        try:
            resp = requests.get(
                f'{MONOBANK_API}/api/merchant/invoice/status',
                params={'invoiceId': invoice_id},
                headers=self._headers(),
                timeout=10,
            )
            data = resp.json()
            status = data.get('status', 'error')
            logger.info('Monobank status [%s]: %s', invoice_id, status)
            return status
        except requests.RequestException as e:
            logger.error('Monobank status check failed: %s', e)
            return 'error'

    # ─────────────────────────────────────
    # СКАСУВАННЯ РАХУНКУ
    # ─────────────────────────────────────

    def cancel_invoice(self, invoice_id: str) -> bool:
        """Скасовує рахунок (якщо ще не оплачений)."""
        try:
            resp = requests.post(
                f'{MONOBANK_API}/api/merchant/invoice/cancel',
                json={'invoiceId': invoice_id},
                headers=self._headers(),
                timeout=10,
            )
            return resp.status_code == 200
        except Exception as e:
            logger.error('Monobank cancel failed: %s', e)
            return False

    # ─────────────────────────────────────
    # ІНФОРМАЦІЯ ПРО РАХУНОК
    # ─────────────────────────────────────

    def get_invoice_info(self, invoice_id: str) -> dict:
        """Повна інформація про рахунок включно з деталями транзакції."""
        try:
            resp = requests.get(
                f'{MONOBANK_API}/api/merchant/invoice/info',
                params={'invoiceId': invoice_id},
                headers=self._headers(),
                timeout=10,
            )
            return resp.json()
        except Exception as e:
            logger.error('Monobank get_invoice_info failed: %s', e)
            return {}
