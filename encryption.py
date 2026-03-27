"""
encryption.py — Шифрування чутливих даних (токенів)

Використовує Fernet (AES-128-CBC + HMAC-SHA256) з бібліотеки cryptography.

Ключ береться з TOKEN_ENCRYPTION_KEY в .env.
Якщо ключа немає — генерується і виводиться в лог з попередженням.

Використання:
    from encryption import EncryptedText

    class MyModel(db.Model):
        token = db.Column(EncryptedText, nullable=False)

    # Запис — шифрується автоматично
    obj.token = "1234567890:AAF..."

    # Читання — дешифрується автоматично
    print(obj.token)  # "1234567890:AAF..."
"""

import os
import base64
import logging
from sqlalchemy import types

logger = logging.getLogger(__name__)

_fernet = None


def _get_fernet():
    """Ледаче ініціалізування Fernet з ключем з .env."""
    global _fernet
    if _fernet is not None:
        return _fernet

    from cryptography.fernet import Fernet

    key = os.getenv('TOKEN_ENCRYPTION_KEY', '').strip()

    if not key:
        # Генеруємо ключ для першого запуску і виводимо підказку
        key = Fernet.generate_key().decode()
        logger.critical(
            '\n'
            '══════════════════════════════════════════════════════\n'
            '⚠️  TOKEN_ENCRYPTION_KEY не знайдено в .env!\n'
            '   Додай цей рядок у .env файл:\n\n'
            '   TOKEN_ENCRYPTION_KEY=%s\n\n'
            '   БЕЗ ЦЬОГО КЛЮЧА ТОКЕНИ НЕ ЗМОЖУТЬ БУТИ РОЗШИФРОВАНІ\n'
            '   ПІСЛЯ ПЕРЕЗАПУСКУ СЕРВЕРА!\n'
            '══════════════════════════════════════════════════════',
            key
        )

    _fernet = Fernet(key.encode() if isinstance(key, str) else key)
    return _fernet


def encrypt_token(plaintext: str) -> str:
    """Шифрує рядок. Повертає base64url рядок з префіксом 'enc:'"""
    if not plaintext:
        return plaintext
    # Якщо вже зашифровано — не шифруємо двічі
    if plaintext.startswith('enc:'):
        return plaintext
    encrypted = _get_fernet().encrypt(plaintext.encode('utf-8'))
    return 'enc:' + encrypted.decode('utf-8')


def decrypt_token(ciphertext: str) -> str:
    """Дешифрує рядок. Якщо без префіксу 'enc:' — повертає як є (legacy)."""
    if not ciphertext:
        return ciphertext
    if not ciphertext.startswith('enc:'):
        # Старий незашифрований токен — повертаємо як є
        return ciphertext
    try:
        raw = ciphertext[4:]  # обрізаємо 'enc:'
        return _get_fernet().decrypt(raw.encode('utf-8')).decode('utf-8')
    except Exception as e:
        logger.error('Помилка дешифрування токена: %s', e)
        return ''


class EncryptedText(types.TypeDecorator):
    """
    SQLAlchemy тип що автоматично шифрує при записі і дешифрує при читанні.

    Використання:
        token = db.Column(EncryptedText, nullable=False)
    """
    impl        = types.Text
    cache_ok    = True

    def process_bind_param(self, value, dialect):
        """Викликається перед записом у БД → шифруємо."""
        if value is None:
            return value
        return encrypt_token(str(value))

    def process_result_value(self, value, dialect):
        """Викликається після читання з БД → дешифруємо."""
        if value is None:
            return value
        return decrypt_token(value)
