"""
auth_routes.py — Авторизація та підключення платформ

Маршрути авторизації користувача:
  POST /auth/register              — реєстрація email/password
  POST /auth/login                 — вхід email/password
  POST /auth/logout                — вихід
  GET  /auth/me                    — поточний користувач
  GET  /auth/google                — OAuth редірект
  GET  /auth/google/callback       — OAuth callback

Маршрути підключення платформ (потребують авторизації):
  GET  /auth/connections            — список підключених акаунтів
  DELETE /auth/connections/<id>     — видалити підключення

  GET  /auth/facebook               — OAuth редірект
  GET  /auth/facebook/callback      — після OAuth: повертає список Pages
  POST /auth/facebook/select        — зберегти вибрану Page
  GET  /auth/instagram              — OAuth редірект
  GET  /auth/instagram/callback     — після OAuth: повертає список акаунтів
  POST /auth/instagram/select       — зберегти вибраний акаунт

  POST /auth/telegram-bot/connect   — валідація + збереження bot token
"""

import os
import uuid
import logging
from flask import Blueprint, request, jsonify, session, redirect

from extensions import db
from models import User, SocialConnection
from oauth_service import FacebookOAuth, TelegramBotConnector, GoogleOAuth

logger = logging.getLogger(__name__)
auth   = Blueprint('auth', __name__, url_prefix='/auth')


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def ok(data, status=200):
    return jsonify({'ok': True, 'data': data}), status

def err(message, status=400):
    return jsonify({'ok': False, 'error': message}), status

def get_current_user() -> User | None:
    """Повертає поточного авторизованого користувача з сесії."""
    user_id = session.get('user_id')
    if not user_id:
        return None
    return User.query.filter_by(user_id=user_id).first()

def require_auth():
    """Перевіряє авторизацію. Повертає (user, None) або (None, error_response)."""
    user = get_current_user()
    if not user:
        return None, err('Необхідна авторизація', 401)
    return user, None


# ─────────────────────────────────────────────────────────────────────────────
# РЕЄСТРАЦІЯ / ВХІД
# ─────────────────────────────────────────────────────────────────────────────

@auth.route('/register', methods=['POST'])
def register():
    body     = request.get_json(silent=True) or {}
    email    = (body.get('email') or '').strip().lower()
    password = body.get('password') or ''
    name     = (body.get('full_name') or '').strip()

    if not email or not password:
        return err('Email та пароль обов\'язкові')
    if len(password) < 8:
        return err('Пароль має бути мінімум 8 символів')

    if User.query.filter_by(email=email).first():
        return err('Цей email вже зареєстровано')

    user = User(
        user_id   = f'u_{uuid.uuid4().hex[:12]}',
        email     = email,
        full_name = name,
        status    = 'ACTIVE',
    )
    user.set_password(password)
    db.session.add(user)
    db.session.commit()

    session['user_id'] = user.user_id
    return ok(user.to_dict(), status=201)


@auth.route('/login', methods=['POST'])
def login():
    body     = request.get_json(silent=True) or {}
    email    = (body.get('email') or '').strip().lower()
    password = body.get('password') or ''

    user = User.query.filter_by(email=email).first()
    if not user or not user.check_password(password):
        return err('Невірний email або пароль', 401)
    if user.status != 'ACTIVE':
        return err('Акаунт заблоковано', 403)

    session['user_id'] = user.user_id
    return ok(user.to_dict())


@auth.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return ok({'logged_out': True})


@auth.route('/me', methods=['GET'])
def me():
    user, error = require_auth()
    if error:
        return error
    connections = SocialConnection.query.filter_by(
        user_id=user.id, is_active=True
    ).all()
    data            = user.to_dict()
    data['connections'] = [c.to_dict() for c in connections]
    return ok(data)


# ─────────────────────────────────────────────────────────────────────────────
# GOOGLE OAUTH (вхід в BotFlow)
# ─────────────────────────────────────────────────────────────────────────────

@auth.route('/google', methods=['GET'])
def google_login():
    import secrets
    state              = secrets.token_urlsafe(32)
    session['oauth_state'] = state
    url = GoogleOAuth().get_auth_url(state=state)
    return redirect(url)


@auth.route('/google/callback', methods=['GET'])
def google_callback():
    code  = request.args.get('code')
    state = request.args.get('state')

    if state != session.get('oauth_state'):
        return redirect('/?error=invalid_state')
    if not code:
        return redirect('/?error=no_code')

    g_oauth = GoogleOAuth()
    tokens  = g_oauth.exchange_code(code)
    if 'error' in tokens:
        logger.error('Google OAuth error: %s', tokens)
        return redirect('/?error=oauth_failed')

    user_info = g_oauth.get_user_info(tokens.get('access_token', ''))
    google_id = user_info.get('sub')
    email     = user_info.get('email', '').lower()
    name      = user_info.get('name', '')
    avatar    = user_info.get('picture', '')

    if not google_id:
        return redirect('/?error=no_google_id')

    # Знаходимо або створюємо користувача
    user = User.query.filter_by(email=email).first()
    if not user:
        user = User(
            user_id    = f'g_{uuid.uuid4().hex[:12]}',
            email      = email,
            full_name  = name,
            avatar_url = avatar,
            status     = 'ACTIVE',
        )
        db.session.add(user)
        db.session.flush()

    # Зберігаємо Google connection
    conn = SocialConnection.query.filter_by(
        user_id=user.id, platform='google', platform_id=google_id
    ).first()
    if not conn:
        conn = SocialConnection(
            user_id      = user.id,
            platform     = 'google',
            display_name = name,
            platform_id  = google_id,
            access_token = tokens.get('access_token', ''),
            refresh_token= tokens.get('refresh_token'),
        )
        db.session.add(conn)
    else:
        conn.access_token  = tokens.get('access_token', conn.access_token)
        conn.refresh_token = tokens.get('refresh_token', conn.refresh_token)

    db.session.commit()
    session['user_id'] = user.user_id
    return redirect('/')


# ─────────────────────────────────────────────────────────────────────────────
# ПІДКЛЮЧЕНІ АКАУНТИ
# ─────────────────────────────────────────────────────────────────────────────

@auth.route('/connections', methods=['GET'])
def list_connections():
    user, error = require_auth()
    if error:
        return error
    conns = SocialConnection.query.filter_by(
        user_id=user.id, is_active=True
    ).filter(
        SocialConnection.platform != 'google'  # google — для входу, не для деплою
    ).all()
    return ok([c.to_dict() for c in conns])


@auth.route('/connections/<int:conn_id>', methods=['DELETE'])
def delete_connection(conn_id):
    user, error = require_auth()
    if error:
        return error
    conn = SocialConnection.query.filter_by(id=conn_id, user_id=user.id).first()
    if not conn:
        return err('Підключення не знайдено', 404)
    conn.is_active = False
    db.session.commit()
    return ok({'deleted_id': conn_id})


# ─────────────────────────────────────────────────────────────────────────────
# TELEGRAM BOT ПІДКЛЮЧЕННЯ
# ─────────────────────────────────────────────────────────────────────────────

@auth.route('/telegram-bot/connect', methods=['POST'])
def connect_telegram_bot():
    """
    Крок 1: Користувач вставляє bot token з @BotFather.
    Сервіс автоматично:
      - валідує токен
      - реєструє webhook
      - зберігає в SocialConnection
    """
    user, error = require_auth()
    if error:
        return error

    body  = request.get_json(silent=True) or {}
    token = (body.get('token') or '').strip()
    if not token:
        return err('Токен не може бути порожнім')

    # Перевіряємо, чи цей токен вже підключено
    existing = SocialConnection.query.filter_by(
        user_id=user.id, platform='telegram_bot', is_active=True
    ).filter(SocialConnection.access_token == token).first()
    if existing:
        return err('Цей бот вже підключено')

    # Валідація токену через Telegram API
    connector = TelegramBotConnector()
    result    = connector.validate_token(token)
    if not result['ok']:
        return err(result['error'])

    bot_username = result['username']
    bot_id       = result['bot_id']
    bot_name     = result['name']

    # Реєстрація webhook
    base_url = os.getenv('BASE_URL', '').rstrip('/')
    if base_url:
        # Webhook буде зареєстровано після деплою конкретного шаблону.
        # Тут просто перевіряємо, що бот доступний.
        logger.info('Telegram bot @%s validated, webhook буде після деплою', bot_username)

    # Зберігаємо підключення
    conn = SocialConnection(
        user_id      = user.id,
        platform     = 'telegram_bot',
        display_name = f'@{bot_username} ({bot_name})',
        platform_id  = bot_id,
        access_token = token,
        is_active    = True,
    )
    conn.set_meta({'username': bot_username, 'name': bot_name, 'bot_id': bot_id})
    db.session.add(conn)
    db.session.commit()

    return ok(conn.to_dict(), status=201)


# ─────────────────────────────────────────────────────────────────────────────
# FACEBOOK OAUTH
# ─────────────────────────────────────────────────────────────────────────────

@auth.route('/facebook', methods=['GET'])
def facebook_login():
    user, error = require_auth()
    if error:
        return redirect('/auth-page?error=not_logged_in')

    import secrets
    state = secrets.token_urlsafe(32)
    session['fb_oauth_state'] = state
    url = FacebookOAuth().get_auth_url(platform='facebook', state=state)
    return redirect(url)


@auth.route('/facebook/callback', methods=['GET'])
def facebook_callback():
    """
    Після успішного OAuth повертає список Pages.
    Фронтенд показує модалку з вибором сторінки.
    """
    user, error = require_auth()
    if error:
        return redirect('/?error=not_logged_in')

    code  = request.args.get('code')
    state = request.args.get('state')
    if state != session.get('fb_oauth_state'):
        return redirect('/?error=invalid_state')
    if not code:
        error_msg = request.args.get('error_description', 'cancelled')
        return redirect(f'/?error={error_msg}')

    fb = FacebookOAuth()

    # Обмінюємо code на довгостроковий токен
    token_data = fb.exchange_code(code, platform='facebook')
    if not token_data.get('access_token'):
        return redirect('/?error=token_exchange_failed')

    user_token = token_data['access_token']

    # Отримуємо список Pages
    pages = fb.get_pages(user_token)
    if not pages:
        return redirect('/?error=no_pages_found')

    # Зберігаємо тимчасово в сесії, щоб фронтенд міг вибрати сторінку
    session['fb_pages']      = pages
    session['fb_user_token'] = user_token

    # Редірект на фронтенд з параметром — він відкриє модалку вибору сторінки
    return redirect('/?fb_select=1')


@auth.route('/facebook/pages', methods=['GET'])
def facebook_pages():
    """Повертає список сторінок зі збереженої сесії після OAuth."""
    user, error = require_auth()
    if error:
        return err('Не авторизовано', 401)
    pages = session.get('fb_pages', [])
    return ok(pages)


@auth.route('/facebook/select', methods=['POST'])
def facebook_select_page():
    """Зберігає вибрану Facebook Page як SocialConnection."""
    user, error = require_auth()
    if error:
        return error

    body    = request.get_json(silent=True) or {}
    page_id = body.get('page_id')
    pages   = session.get('fb_pages', [])
    page    = next((p for p in pages if p['id'] == page_id), None)

    if not page:
        return err('Сторінку не знайдено. Спробуйте ще раз.')

    # Перевіряємо, чи вже підключена
    existing = SocialConnection.query.filter_by(
        user_id=user.id, platform='facebook', platform_id=page_id, is_active=True
    ).first()
    if existing:
        return ok(existing.to_dict())

    conn = SocialConnection(
        user_id      = user.id,
        platform     = 'facebook',
        display_name = page['name'],
        platform_id  = page['id'],
        access_token = page['access_token'],
        is_active    = True,
    )
    conn.set_meta({'category': page.get('category', '')})
    db.session.add(conn)
    db.session.commit()

    # Очищаємо тимчасові дані з сесії
    session.pop('fb_pages', None)
    session.pop('fb_user_token', None)

    return ok(conn.to_dict(), status=201)


# ─────────────────────────────────────────────────────────────────────────────
# INSTAGRAM OAUTH
# ─────────────────────────────────────────────────────────────────────────────

@auth.route('/instagram', methods=['GET'])
def instagram_login():
    user, error = require_auth()
    if error:
        return redirect('/auth-page?error=not_logged_in')

    import secrets
    state = secrets.token_urlsafe(32)
    session['ig_oauth_state'] = state
    url = FacebookOAuth().get_auth_url(platform='instagram', state=state)
    return redirect(url)


@auth.route('/instagram/callback', methods=['GET'])
def instagram_callback():
    user, error = require_auth()
    if error:
        return redirect('/?error=not_logged_in')

    code  = request.args.get('code')
    state = request.args.get('state')
    if state != session.get('ig_oauth_state'):
        return redirect('/?error=invalid_state')
    if not code:
        return redirect('/?error=cancelled')

    fb = FacebookOAuth()
    token_data = fb.exchange_code(code, platform='instagram')
    if not token_data.get('access_token'):
        return redirect('/?error=token_exchange_failed')

    accounts = fb.get_instagram_accounts(token_data['access_token'])
    if not accounts:
        return redirect('/?error=no_instagram_accounts')

    session['ig_accounts']   = accounts
    session['ig_user_token'] = token_data['access_token']
    return redirect('/?ig_select=1')


@auth.route('/instagram/select', methods=['POST'])
def instagram_select_account():
    """Зберігає вибраний Instagram акаунт як SocialConnection."""
    user, error = require_auth()
    if error:
        return error

    body    = request.get_json(silent=True) or {}
    acc_id  = body.get('account_id')
    accounts = session.get('ig_accounts', [])
    acc     = next((a for a in accounts if a['id'] == acc_id), None)

    if not acc:
        return err('Акаунт не знайдено. Спробуйте ще раз.')

    existing = SocialConnection.query.filter_by(
        user_id=user.id, platform='instagram', platform_id=acc_id, is_active=True
    ).first()
    if existing:
        return ok(existing.to_dict())

    conn = SocialConnection(
        user_id      = user.id,
        platform     = 'instagram',
        display_name = f'@{acc["username"]}',
        platform_id  = acc['id'],
        access_token = acc['access_token'],
        is_active    = True,
    )
    conn.set_meta({'page_id': acc.get('page_id', ''), 'username': acc['username']})
    db.session.add(conn)
    db.session.commit()

    session.pop('ig_accounts', None)
    session.pop('ig_user_token', None)

    return ok(conn.to_dict(), status=201)
