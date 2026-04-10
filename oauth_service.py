"""
oauth_service.py — OAuth-клієнти для підключення платформ

Facebook / Instagram:
  Крок 1. Редірект на /auth/facebook або /auth/instagram
  Крок 2. Facebook повертає code на /auth/facebook/callback
  Крок 3. Обмінюємо code → short-lived token → long-lived token (60 днів)
  Крок 4. Зберігаємо Page/Instagram Access Token у SocialConnection

Telegram:
  Немає OAuth для ботів — токен видається @BotFather.
  Сервіс валідує токен через getMe і авторизує webhook.

Google (вхід в BotFlow):
  Стандартний OAuth 2.0 для авторизації користувача.
"""

import os
import logging
import secrets
import requests

logger = logging.getLogger(__name__)

FACEBOOK_API    = 'https://graph.facebook.com/v19.0'
FACEBOOK_OAUTH  = 'https://www.facebook.com/v19.0/dialog/oauth'
GOOGLE_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_URL= 'https://oauth2.googleapis.com/token'
GOOGLE_USER_URL = 'https://www.googleapis.com/oauth2/v3/userinfo'


# ─────────────────────────────────────────────────────────────────────────────
# FACEBOOK / INSTAGRAM OAUTH
# ─────────────────────────────────────────────────────────────────────────────

class FacebookOAuth:
    """
    Підключення Facebook Page або Instagram Business акаунту.

    Обидва використовують однаковий Facebook OAuth —
    різниця лише в scope та методі отримання кінцевого токену.
    """

    def __init__(self):
        self.app_id     = os.getenv('FACEBOOK_APP_ID', '')
        self.app_secret = os.getenv('FACEBOOK_APP_SECRET', '')
        self.base_url   = os.getenv('BASE_URL', '').rstrip('/')

    # ── Крок 1: Генерація URL для редіректу ──────────────────────────────────

    def get_auth_url(self, platform: str = 'facebook', state: str = None) -> str:
        """
        Повертає URL для редіректу користувача на Facebook Login.

        platform: 'facebook' | 'instagram'
        state:    unguessable string для CSRF захисту (зберігати в сесії)
        """
        if not state:
            state = secrets.token_urlsafe(32)

        redirect_uri = f'{self.base_url}/auth/{platform}/callback'

        if platform == 'instagram':
            scope = 'instagram_basic,instagram_manage_messages,pages_show_list,pages_read_engagement'
        else:
            scope = 'pages_show_list,pages_messaging,pages_manage_metadata,pages_read_engagement'

        params = (
            f'?client_id={self.app_id}'
            f'&redirect_uri={redirect_uri}'
            f'&scope={scope}'
            f'&state={state}'
            f'&response_type=code'
        )
        return FACEBOOK_OAUTH + params

    # ── Крок 2: Обмін code → токен ───────────────────────────────────────────

    def exchange_code(self, code: str, platform: str = 'facebook') -> dict:
        """
        Обмінює Authorization Code на short-lived User Access Token,
        потім одразу отримує long-lived token (60 днів).

        Повертає: { 'access_token': '...', 'expires_in': ..., 'token_type': 'bearer' }
        """
        redirect_uri = f'{self.base_url}/auth/{platform}/callback'

        # Short-lived token
        resp = requests.get(
            f'{FACEBOOK_API}/oauth/access_token',
            params={
                'client_id':     self.app_id,
                'redirect_uri':  redirect_uri,
                'client_secret': self.app_secret,
                'code':          code,
            },
            timeout=15,
        )
        data = resp.json()
        if 'error' in data:
            logger.error('FB code exchange error: %s', data['error'])
            return {}

        short_token = data.get('access_token', '')

        # Обмін на long-lived token (60 днів)
        long_resp = requests.get(
            f'{FACEBOOK_API}/oauth/access_token',
            params={
                'grant_type':        'fb_exchange_token',
                'client_id':         self.app_id,
                'client_secret':     self.app_secret,
                'fb_exchange_token': short_token,
            },
            timeout=15,
        )
        return long_resp.json()

    # ── Крок 3: Отримання списку сторінок ────────────────────────────────────

    def get_pages(self, user_token: str) -> list[dict]:
        """
        Повертає список Facebook Pages з page-level access tokens.
        Кожен page token — постійний (не потребує оновлення).

        Формат: [{ 'id': '...', 'name': '...', 'access_token': '...' }, ...]
        """
        resp = requests.get(
            f'{FACEBOOK_API}/me/accounts',
            params={
                'access_token': user_token,
                'fields': 'id,name,access_token,category',
            },
            timeout=15,
        )
        data = resp.json()
        if 'error' in data:
            logger.error('FB get_pages error: %s', data['error'])
            return []
        return data.get('data', [])

    # ── Instagram: отримання акаунтів ─────────────────────────────────────────

    def get_instagram_accounts(self, user_token: str) -> list[dict]:
        """
        Повертає Instagram Business акаунти, пов'язані з Facebook Pages.
        """
        pages = self.get_pages(user_token)
        accounts = []
        for page in pages:
            resp = requests.get(
                f'{FACEBOOK_API}/{page["id"]}/instagram_accounts',
                params={
                    'access_token': page['access_token'],
                    'fields': 'id,username,profile_pic',
                },
                timeout=15,
            )
            data = resp.json()
            for acc in data.get('data', []):
                accounts.append({
                    'id':           acc['id'],
                    'username':     acc.get('username', ''),
                    'page_id':      page['id'],
                    'access_token': page['access_token'],
                })
        return accounts


# ─────────────────────────────────────────────────────────────────────────────
# TELEGRAM BOT VALIDATOR
# ─────────────────────────────────────────────────────────────────────────────

class TelegramBotConnector:
    """
    Валідує bot token і автоматично реєструє webhook.
    Telegram не підтримує OAuth для ботів — токен отримується у @BotFather.
    Але ми робимо цей процес максимально автоматичним з боку нашого сервісу.
    """

    @staticmethod
    def validate_token(token: str) -> dict:
        """
        Перевіряє токен через getMe.
        Повертає: { 'ok': True, 'bot_id': '...', 'username': '...', 'name': '...' }
                  або { 'ok': False, 'error': '...' }
        """
        try:
            resp = requests.get(
                f'https://api.telegram.org/bot{token}/getMe',
                timeout=10,
            )
            data = resp.json()
            if not data.get('ok'):
                return {'ok': False, 'error': 'Невірний токен. Перевірте правильність.'}
            bot = data['result']
            return {
                'ok':       True,
                'bot_id':   str(bot['id']),
                'username': bot.get('username', ''),
                'name':     bot.get('first_name', ''),
            }
        except requests.RequestException as e:
            return {'ok': False, 'error': f'Не вдалося зв\'язатись з Telegram: {e}'}

    @staticmethod
    def register_webhook(token: str, webhook_url: str) -> bool:
        """Реєструє webhook одразу після збереження токену."""
        try:
            resp = requests.post(
                f'https://api.telegram.org/bot{token}/setWebhook',
                json={
                    'url':                  webhook_url,
                    'allowed_updates':      ['message', 'callback_query'],
                    'drop_pending_updates': True,
                },
                timeout=10,
            )
            ok = resp.json().get('ok', False)
            logger.info('Telegram webhook %s → %s', webhook_url, 'OK' if ok else 'FAIL')
            return ok
        except Exception as e:
            logger.error('Webhook register failed: %s', e)
            return False


# ─────────────────────────────────────────────────────────────────────────────
# GOOGLE OAUTH (вхід в BotFlow)
# ─────────────────────────────────────────────────────────────────────────────

class GoogleOAuth:
    """Авторизація самого користувача через Google (не підключення соцмережі)."""

    def __init__(self):
        self.client_id     = os.getenv('GOOGLE_CLIENT_ID', '')
        self.client_secret = os.getenv('GOOGLE_CLIENT_SECRET', '')
        self.base_url      = os.getenv('BASE_URL', '').rstrip('/')

    def get_auth_url(self, state: str = None) -> str:
        if not state:
            state = secrets.token_urlsafe(32)
        redirect_uri = f'{self.base_url}/auth/google/callback'
        params = (
            f'?client_id={self.client_id}'
            f'&redirect_uri={redirect_uri}'
            f'&response_type=code'
            f'&scope=openid+email+profile'
            f'&state={state}'
            f'&access_type=offline'
        )
        return GOOGLE_AUTH_URL + params

    def exchange_code(self, code: str) -> dict:
        redirect_uri = f'{self.base_url}/auth/google/callback'
        resp = requests.post(
            GOOGLE_TOKEN_URL,
            data={
                'code':          code,
                'client_id':     self.client_id,
                'client_secret': self.client_secret,
                'redirect_uri':  redirect_uri,
                'grant_type':    'authorization_code',
            },
            timeout=15,
        )
        return resp.json()

    def get_user_info(self, access_token: str) -> dict:
        resp = requests.get(
            GOOGLE_USER_URL,
            headers={'Authorization': f'Bearer {access_token}'},
            timeout=10,
        )
        return resp.json()
