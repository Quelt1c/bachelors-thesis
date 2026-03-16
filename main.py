"""
BotFlow — Головний файл додатку

Запуск:
    pip install -r requirements.txt
    python main.py

Дві бази даних:
    users.db   — User, SocialConnection (авторизація + збережені токени)
    botflow.db — FlowTemplate, FlowNode, FlowEdge, DeployedBot,
                 ConversationSession, PaymentTransaction

Змінні середовища (.env):
    DATABASE_URL_USERS       — users.db (default: sqlite:///users.db)
    DATABASE_URL_BOTFLOW     — botflow.db (default: sqlite:///botflow.db)
    SECRET_KEY               — секретний ключ Flask (обов'язково змінити!)
    BASE_URL                 — публічний URL (ngrok або домен)
    MONOBANK_TOKEN           — токен Monobank Acquiring
    PAYMENT_REDIRECT_URL     — URL після оплати
    FACEBOOK_APP_ID          — ID Facebook App (для OAuth)
    FACEBOOK_APP_SECRET      — Secret Facebook App
    GOOGLE_CLIENT_ID         — Google OAuth Client ID
    GOOGLE_CLIENT_SECRET     — Google OAuth Client Secret
    ADMIN_CHAT_ID            — Telegram chat_id оператора
    FLASK_ENV                — development | production
    ALLOW_TEST_WEBHOOK       — true (дозволяє /webhook/telegram/<id>/test)
    LOG_LEVEL                — DEBUG | INFO | WARNING
"""

import os
import logging
from datetime import timedelta

from flask import Flask, send_from_directory, jsonify, session, redirect
from flask_cors import CORS
from dotenv import load_dotenv

load_dotenv()

# ─────────────────────────────────────
# ЛОГУВАННЯ
# ─────────────────────────────────────
log_level = getattr(logging, os.getenv('LOG_LEVEL', 'INFO').upper(), logging.INFO)
logging.basicConfig(
    level=log_level,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger(__name__)


from extensions import db
from routes import api
from webhook_handlers import webhooks
from auth_routes import auth


def create_app():
    app = Flask(__name__, static_folder='static')

    # ── Конфігурація ──────────────────────────────────────────────────────────
    app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-secret-CHANGE-IN-PRODUCTION')

    # Сесія: зберігається на сервері, термін — 7 днів
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)

    # ── ДВІ БАЗИ ДАНИХ ────────────────────────────────────────────────────────
    #
    #  'users'   → users.db   (User, SocialConnection)
    #  'botflow' → botflow.db (FlowTemplate, Nodes, Edges, DeployedBot, ...)
    #
    #  Якщо DATABASE_URL_USERS / DATABASE_URL_BOTFLOW не вказано —
    #  використовуються SQLite файли в директорії проекту.
    #
    users_db   = os.getenv('DATABASE_URL_USERS',   'sqlite:///users.db')
    botflow_db = os.getenv('DATABASE_URL_BOTFLOW',  'sqlite:///botflow.db')

    app.config['SQLALCHEMY_DATABASE_URI']     = users_db   # default bind
    app.config['SQLALCHEMY_BINDS']            = {
        'users':   users_db,
        'botflow': botflow_db,
    }
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SQLALCHEMY_ENGINE_OPTIONS']      = {'pool_pre_ping': True}

    # ── Розширення ────────────────────────────────────────────────────────────
    db.init_app(app)
    CORS(app, resources={r'/api/*': {'origins': '*'}}, supports_credentials=True)

    # ── Blueprints ────────────────────────────────────────────────────────────
    app.register_blueprint(api)
    app.register_blueprint(webhooks)
    app.register_blueprint(auth)

    # ── Статичні файли ────────────────────────────────────────────────────────
    @app.route('/')
    def index():
        if not session.get('user_id'):
            return redirect('/auth-page')
        return send_from_directory('.', 'flow_builder.html')

    @app.route('/dashboard')
    def dashboard():
        if not session.get('user_id'):
            return redirect('/auth-page')
        return send_from_directory('.', 'dashboard.html')

    @app.route('/conversations')
    def conversations():
        if not session.get('user_id'):
            return redirect('/auth-page')
        return send_from_directory('.', 'conversations.html')

    @app.route('/auth-page')
    def auth_page():
        if session.get('user_id'):
            return redirect('/')
        return send_from_directory('.', 'auth.html')

    @app.errorhandler(404)
    def not_found(e):
        return jsonify({'ok': False, 'error': 'Not found'}), 404

    @app.errorhandler(500)
    def server_error(e):
        logger.exception('Internal error: %s', e)
        return jsonify({'ok': False, 'error': 'Internal server error'}), 500

    # ── Ініціалізація БД ──────────────────────────────────────────────────────
    with app.app_context():
        import models  # noqa: F401
        # db.create_all() автоматично розподіляє таблиці по своїх БД
        # через __bind_key__ у кожній моделі
        db.create_all(bind_key='users')
        db.create_all(bind_key='botflow')
        logger.info('✅ Бази даних готові:')
        logger.info('   users.db   → User, SocialConnection')
        logger.info('   botflow.db → FlowTemplate, Nodes, Edges, Bots, Sessions, Payments')
        _print_routes(app)
        # Автоматична перереєстрація всіх webhook при старті
        reregister_all_webhooks()

    return app


def get_public_url() -> str:
    """
    Визначає публічний URL сервера:
    1. BASE_URL з .env (якщо вказано)
    2. Автоматично через ngrok API (http://localhost:4040/api/tunnels)
    """
    # Пріоритет — явно вказаний URL
    base_url = os.getenv('BASE_URL', '').strip()
    if base_url:
        return base_url

    # Спробуємо взяти з ngrok
    try:
        import requests as req
        resp = req.get('http://localhost:4040/api/tunnels', timeout=3)
        tunnels = resp.json().get('tunnels', [])
        for t in tunnels:
            if t.get('proto') == 'https':
                url = t['public_url']
                logger.info('🌐 Ngrok URL: %s', url)
                return url
    except Exception:
        pass

    logger.warning('⚠️  Не вдалося визначити публічний URL. Запустіть ngrok або вкажіть BASE_URL в .env')
    return ''


def auto_register_webhook(bot_id: int):
    """Реєструє Telegram webhook після деплою."""
    base_url = get_public_url()
    if not base_url:
        return False

    from models import DeployedBot
    from telegram_service import TelegramService

    bot = DeployedBot.query.get(bot_id)
    if not bot or bot.platform not in ('telegram', 'telegram_bot'):
        return False

    webhook_url = f'{base_url.rstrip("/")}/webhook/telegram/{bot_id}'
    ok          = TelegramService(bot.access_token).register_webhook(webhook_url)
    logger.info('%s Webhook: %s', '✅' if ok else '❌', webhook_url)
    return ok


def reregister_all_webhooks():
    """
    Перереєстровує webhook для всіх активних Telegram ботів.
    Викликається автоматично при старті сервера.
    """
    base_url = get_public_url()
    if not base_url:
        return

    from models import DeployedBot
    from telegram_service import TelegramService

    bots = DeployedBot.query.filter(
        DeployedBot.platform.in_(('telegram', 'telegram_bot')),
        DeployedBot.is_active == True
    ).all()
    if not bots:
        return

    logger.info('🔄 Перереєстрація webhook для %d бот(ів)...', len(bots))
    for bot in bots:
        try:
            webhook_url = f'{base_url.rstrip("/")}/webhook/telegram/{bot.id}'
            ok = TelegramService(bot.access_token).register_webhook(webhook_url)
            logger.info('  %s Bot #%d → %s', '✅' if ok else '❌', bot.id, webhook_url)
        except Exception as e:
            logger.error('  ❌ Bot #%d помилка: %s', bot.id, e)


def _print_routes(app):
    logger.info('📡 Маршрути:')
    rules = sorted(app.url_map.iter_rules(), key=lambda r: r.rule)
    for rule in rules:
        if any(rule.rule.startswith(p) for p in ('/api', '/webhook', '/auth', '/')):
            methods = ', '.join(m for m in sorted(rule.methods)
                                if m not in ('HEAD', 'OPTIONS'))
            logger.info('  %-36s %s', methods, rule.rule)


if __name__ == '__main__':
    app  = create_app()
    port = int(os.getenv('PORT', 5000))
    logger.info('🚀 http://localhost:%s', port)
    app.run(debug=os.getenv('FLASK_ENV') == 'development', host='0.0.0.0', port=port)
