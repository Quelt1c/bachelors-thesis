"""
routes.py — REST API маршрути

Ключова зміна: деплой тепер використовує SocialConnection,
а не ручне введення токену. Користувач спочатку підключає акаунт
через /auth/*, а потім вибирає його при деплої.
"""

import json
import logging
from datetime import datetime
from flask import Blueprint, request, jsonify, session
from extensions import db
from models import (User, SocialConnection, FlowTemplate, FlowNode, FlowEdge,
                    DeployedBot, ConversationSession, PaymentTransaction, Product)

logger = logging.getLogger(__name__)
api    = Blueprint('api', __name__, url_prefix='/api')


# ─────────────────────────────────────
# HELPERS
# ─────────────────────────────────────

def ok(data, status=200):
    return jsonify({'ok': True, 'data': data}), status

def err(message, status=400):
    return jsonify({'ok': False, 'error': message}), status

def get_current_user() -> User | None:
    """Повертає авторизованого користувача з сесії або створює дефолтного (dev)."""
    user_id = session.get('user_id')
    if user_id:
        return User.query.filter_by(user_id=user_id).first()

    # Режим розробки: якщо немає сесії — використовуємо першого користувача
    import os
    if os.getenv('FLASK_ENV') == 'development':
        user = User.query.first()
        if not user:
            user = User(user_id='dev_admin', email='admin@botflow.dev', status='ACTIVE')
            user.set_password('dev_password_change_me')
            db.session.add(user)
            db.session.commit()
        return user
    return None

def require_user():
    user = get_current_user()
    if not user:
        return None, err('Необхідна авторизація', 401)
    return user, None


# ─────────────────────────────────────
# TEMPLATES
# ─────────────────────────────────────

@api.route('/templates', methods=['GET'])
def list_templates():
    user, error = require_user()
    if error:
        return error
    templates = FlowTemplate.query.filter_by(
        owner_user_id=user.user_id
    ).order_by(FlowTemplate.updated_at.desc()).all()
    return ok([t.to_dict() for t in templates])


@api.route('/templates', methods=['POST'])
def create_template():
    user, error = require_user()
    if error:
        return error
    body     = request.get_json(silent=True) or {}
    template = FlowTemplate(
        name          = body.get('name', 'Новий шаблон'),
        description   = body.get('description', ''),
        owner_user_id = user.user_id,
    )
    db.session.add(template)
    db.session.commit()
    return ok(template.to_dict(), status=201)


@api.route('/templates/<int:template_id>', methods=['GET'])
def get_template(template_id):
    user, error = require_user()
    if error:
        return error
    template = FlowTemplate.query.filter_by(
        id=template_id, owner_user_id=user.user_id
    ).first_or_404()
    return ok(template.to_dict(include_flow=True))


@api.route('/templates/<int:template_id>', methods=['PUT'])
def save_template(template_id):
    user, error = require_user()
    if error:
        return error
    template = FlowTemplate.query.filter_by(
        id=template_id, owner_user_id=user.user_id
    ).first_or_404()

    body = request.get_json(silent=True)
    if not body:
        return err('Порожнє тіло запиту')

    if 'name' in body:
        template.name = body['name']
    if 'description' in body:
        template.description = body['description']
    template.updated_at = datetime.utcnow()

    FlowEdge.query.filter_by(template_id=template_id).delete()
    FlowNode.query.filter_by(template_id=template_id).delete()
    db.session.flush()

    client_to_server = {}
    for node_data in body.get('nodes', []):
        node = FlowNode(
            template_id = template_id,
            node_type   = node_data.get('node_type', 'message'),
            pos_x       = float(node_data.get('x', 100)),
            pos_y       = float(node_data.get('y', 100)),
            config_json = json.dumps(node_data.get('config', {}), ensure_ascii=False),
        )
        db.session.add(node)
        db.session.flush()
        client_to_server[str(node_data.get('id'))] = node.id

    for edge_data in body.get('edges', []):
        from_id = client_to_server.get(str(edge_data.get('from')))
        to_id   = client_to_server.get(str(edge_data.get('to')))
        if not from_id or not to_id:
            continue
        edge = FlowEdge(
            template_id    = template_id,
            source_node_id = from_id,
            target_node_id = to_id,
            port_id        = edge_data.get('portId', 'out-0'),
        )
        db.session.add(edge)

    db.session.commit()
    return ok(template.to_dict(include_flow=True))


@api.route('/templates/<int:template_id>', methods=['DELETE'])
def delete_template(template_id):
    user, error = require_user()
    if error:
        return error
    template = FlowTemplate.query.filter_by(
        id=template_id, owner_user_id=user.user_id
    ).first_or_404()
    db.session.delete(template)
    db.session.commit()
    return ok({'deleted_id': template_id})


# ─────────────────────────────────────
# DEPLOY — використовує SocialConnection
# ─────────────────────────────────────

@api.route('/deploy', methods=['GET'])
def list_deployments():
    user, error = require_user()
    if error:
        return error
    template_ids = [t.id for t in FlowTemplate.query.filter_by(owner_user_id=user.user_id).all()]
    if not template_ids:
        return ok([])
    bots = DeployedBot.query.filter(
        DeployedBot.template_id.in_(template_ids),
        DeployedBot.is_active == True,
    ).all()
    return ok([b.to_dict() for b in bots])


@api.route('/deploy', methods=['POST'])
def deploy_template():
    """
    Деплой шаблону через збережений SocialConnection.

    Тіло запиту:
      template_id:   int     — ID шаблону
      connection_id: int     — ID підключеного акаунту (SocialConnection)

    Токен береться автоматично з SocialConnection — користувач не вводить його.
    """
    user, error = require_user()
    if error:
        return error

    body          = request.get_json(silent=True) or {}
    template_id   = body.get('template_id')
    connection_id = body.get('connection_id')

    if not template_id or not connection_id:
        return err('Обов\'язкові поля: template_id, connection_id')

    # Перевіряємо, що шаблон належить користувачу
    template = FlowTemplate.query.filter_by(
        id=template_id, owner_user_id=user.user_id
    ).first()
    if not template:
        return err('Шаблон не знайдено', 404)

    # Беремо токен і мета-дані з SocialConnection (users.db)
    conn = SocialConnection.query.filter_by(
        id=connection_id, user_id=user.id, is_active=True
    ).first()
    if not conn:
        return err('Підключений акаунт не знайдено. Підключіть платформу у налаштуваннях.', 404)

    platform = conn.platform
    meta     = conn.get_meta()

    # Маппінг назви платформи для DeployedBot
    platform_map = {
        'telegram_bot': 'telegram',
        'facebook':     'facebook',
        'instagram':    'instagram',
    }
    deploy_platform = platform_map.get(platform, platform)

    # Оновлюємо або створюємо DeployedBot
    existing = DeployedBot.query.filter_by(
        template_id=template_id,
        connection_id=connection_id,
        is_active=True,
    ).first()

    if existing:
        existing.access_token = conn.access_token
        existing.page_id      = conn.platform_id
        db.session.commit()
        bot = existing
    else:
        bot = DeployedBot(
            template_id   = template_id,
            platform      = deploy_platform,
            connection_id = connection_id,
            access_token  = conn.access_token,
            page_id       = conn.platform_id,
            is_active     = True,
        )
        db.session.add(bot)
        db.session.commit()

    # Автоматична реєстрація webhook для Telegram
    if deploy_platform == 'telegram':
        try:
            from main import auto_register_webhook
            auto_register_webhook(bot.id)
        except Exception as e:
            logger.warning('Webhook auto-register failed: %s', e)

    result = bot.to_dict()
    result['webhook_url']   = f'/webhook/telegram/{bot.id}'
    result['display_name']  = conn.display_name
    return ok(result, status=201)


@api.route('/deploy/<int:bot_id>', methods=['DELETE'])
def undeploy(bot_id):
    user, error = require_user()
    if error:
        return error
    bot = DeployedBot.query.get_or_404(bot_id)
    # Перевіряємо право власності через template
    template = FlowTemplate.query.filter_by(
        id=bot.template_id, owner_user_id=user.user_id
    ).first()
    if not template:
        return err('Доступ заборонено', 403)
    bot.is_active = False
    db.session.commit()
    return ok({'deactivated_id': bot_id})


# ─────────────────────────────────────
# CONVERSATIONS
# ─────────────────────────────────────

@api.route('/conversations', methods=['GET'])
def list_conversations():
    bot_id = request.args.get('bot_id', type=int)
    mode   = request.args.get('mode')
    limit  = request.args.get('limit', 50, type=int)
    query  = ConversationSession.query
    if bot_id:
        query = query.filter_by(deployed_bot_id=bot_id)
    if mode:
        query = query.filter_by(mode=mode)
    sessions = query.order_by(ConversationSession.updated_at.desc()).limit(limit).all()
    return ok([s.to_dict() for s in sessions])


@api.route('/conversations/<int:session_id>', methods=['GET'])
def get_conversation(session_id):
    session_obj = ConversationSession.query.get_or_404(session_id)
    return ok(session_obj.to_dict())


@api.route('/conversations/<int:session_id>/messages', methods=['GET'])
def get_messages(session_id):
    """Повертає лог повідомлень для сесії."""
    from models import ConversationMessage
    msgs = ConversationMessage.query.filter_by(
        session_id=session_id
    ).order_by(ConversationMessage.created_at.asc()).limit(200).all()
    return ok([m.to_dict() for m in msgs])


@api.route('/conversations/<int:session_id>/takeover', methods=['POST'])
def takeover(session_id):
    sess        = ConversationSession.query.get_or_404(session_id)
    body        = request.get_json(silent=True) or {}
    operator_id = body.get('operator_id', 'api_operator')
    bot         = DeployedBot.query.get(sess.deployed_bot_id)
    if bot:
        from telegram_service import TelegramService
        TelegramService(bot.access_token).send_text(
            sess.customer_id, 'Оператор підключився! Ви можете писати.')
    sess.mode        = 'human'
    sess.operator_id = operator_id
    db.session.commit()
    return ok(sess.to_dict())


@api.route('/conversations/<int:session_id>/reply', methods=['POST'])
def reply_to_customer(session_id):
    sess = ConversationSession.query.get_or_404(session_id)
    body = request.get_json(silent=True) or {}
    text = body.get('text', '').strip()
    if not text:
        return err('Текст не може бути порожнім')
    bot = DeployedBot.query.get(sess.deployed_bot_id)
    if bot:
        from telegram_service import TelegramService
        TelegramService(bot.access_token).send_text(sess.customer_id, f"Оператор:\n{text}")
    # Логуємо відповідь оператора
    from models import ConversationMessage
    db.session.add(ConversationMessage(session_id=session_id, sender='operator', text=text))
    db.session.commit()
    return ok({'sent': True})


@api.route('/conversations/<int:session_id>/close', methods=['POST'])
def close_conversation(session_id):
    sess = ConversationSession.query.get_or_404(session_id)
    bot  = DeployedBot.query.get(sess.deployed_bot_id)
    if bot:
        from telegram_service import TelegramService
        TelegramService(bot.access_token).send_text(
            sess.customer_id,
            'Розмову з оператором завершено. Якщо потрібна допомога — напишіть /start.')
    sess.mode        = 'bot'
    sess.operator_id = None
    db.session.commit()
    return ok(sess.to_dict())


# ─────────────────────────────────────
# PAYMENTS
# ─────────────────────────────────────

@api.route('/payments', methods=['GET'])
def list_payments():
    status       = request.args.get('status')
    limit        = request.args.get('limit', 50, type=int)
    query        = PaymentTransaction.query
    if status:
        query = query.filter_by(status=status)
    transactions = query.order_by(PaymentTransaction.created_at.desc()).limit(limit).all()
    return ok([t.to_dict() for t in transactions])


@api.route('/payments/<int:payment_id>', methods=['GET'])
def get_payment(payment_id):
    tx = PaymentTransaction.query.get_or_404(payment_id)
    return ok(tx.to_dict())


# ─────────────────────────────────────
# HEALTH
# ─────────────────────────────────────

@api.route('/health', methods=['GET'])
def health():
    return ok({'status': 'ok', 'timestamp': datetime.utcnow().isoformat()})


# ─────────────────────────────────────
# MONOBANK
# ─────────────────────────────────────

@api.route('/monobank/save-token', methods=['POST'])
def monobank_save_token():
    """
    Зберігає Monobank токен у .env файл.
    Токен шифрується перед збереженням.
    """
    body  = request.get_json(silent=True) or {}
    token = body.get('token', '').strip()

    # Знаходимо .env файл
    import pathlib, re
    env_path = pathlib.Path('.env')
    if not env_path.exists():
        env_path = pathlib.Path('env.env')
    if not env_path.exists():
        return err('.env файл не знайдено. Додайте MONOBANK_TOKEN вручну.')

    content = env_path.read_text(encoding='utf-8')

    if token:
        # Шифруємо токен
        from encryption import encrypt_token
        encrypted = encrypt_token(token)
        new_line  = f'MONOBANK_TOKEN={encrypted}'
    else:
        new_line = 'MONOBANK_TOKEN='

    # Замінюємо або додаємо рядок
    if re.search(r'^MONOBANK_TOKEN=', content, re.MULTILINE):
        content = re.sub(r'^MONOBANK_TOKEN=.*$', new_line, content, flags=re.MULTILINE)
    else:
        content += f'\n{new_line}\n'

    env_path.write_text(content, encoding='utf-8')

    # Оновлюємо os.environ без перезапуску
    import os
    if token:
        os.environ['MONOBANK_TOKEN'] = token
    else:
        os.environ.pop('MONOBANK_TOKEN', None)

    logger.info('Monobank token %s', 'saved' if token else 'cleared')
    return ok({'saved': True})


@api.route('/monobank/validate', methods=['POST'])
def monobank_validate():
    """Перевіряє Monobank токен і повертає дані мерчанта."""
    body  = request.get_json(silent=True) or {}
    token = body.get('token', '').strip()
    if not token:
        return err('Токен не вказано')
    from monobank_service import MonobankService
    result = MonobankService(token).validate_token()
    if result['ok']:
        return ok(result)
    return err(result.get('error', 'Невірний токен'), 400)


@api.route('/monobank/status', methods=['GET'])
def monobank_status():
    """Повертає поточний статус Monobank підключення."""
    import os
    token = os.getenv('MONOBANK_TOKEN', '').strip()
    if not token:
        return ok({'connected': False, 'merchant_name': None})
    from monobank_service import MonobankService
    result = MonobankService(token).validate_token()
    return ok({
        'connected':     result['ok'],
        'merchant_name': result.get('merchant_name'),
        'merchant_id':   result.get('merchant_id'),
        'error':         result.get('error'),
    })

# ─────────────────────────────────────
# PRODUCTS (Catalog)
# ─────────────────────────────────────

@api.route('/products', methods=['GET'])
def list_products():
    user, error = require_user()
    if error:
        return error
    category   = request.args.get('category')
    only_active= request.args.get('active', 'false').lower() == 'true'
    q = Product.query.filter_by(owner_user_id=user.user_id)
    if category:
        q = q.filter_by(category=category)
    if only_active:
        q = q.filter_by(is_active=True)
    products = q.order_by(Product.sort_order, Product.name).all()
    return ok([p.to_dict() for p in products])


@api.route('/products', methods=['POST'])
def create_product():
    user, error = require_user()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    if not body.get('name'):
        return err('Назва сценарію обов\'язкова')
    p = Product(
        owner_user_id = user.user_id,
        name          = body['name'].strip(),
        description   = body.get('description', ''),
        price         = float(body.get('price', 0) or 0),
        currency      = body.get('currency', 'UAH'),
        image_url     = body.get('image_url', ''),
        category      = body.get('category', ''),
        sku           = body.get('sku', ''),
        keywords_json = json.dumps(body.get('keywords', []), ensure_ascii=False),
        media_json    = json.dumps(body.get('media', []), ensure_ascii=False),
        is_active     = bool(body.get('is_active', True)),
        sort_order    = int(body.get('sort_order', 0) or 0),
    )
    db.session.add(p)
    db.session.commit()
    return ok(p.to_dict(), status=201)


@api.route('/products/<int:product_id>', methods=['PUT'])
def update_product(product_id):
    user, error = require_user()
    if error:
        return error
    p = Product.query.filter_by(id=product_id, owner_user_id=user.user_id).first_or_404()
    body = request.get_json(silent=True) or {}
    for field in ('name', 'description', 'image_url', 'category', 'sku', 'currency'):
        if field in body:
            setattr(p, field, body[field])
    if 'price'      in body: p.price      = float(body['price'] or 0)
    if 'is_active'  in body: p.is_active  = bool(body['is_active'])
    if 'sort_order' in body: p.sort_order = int(body['sort_order'] or 0)
    if 'keywords'   in body: p.keywords_json = json.dumps(body['keywords'], ensure_ascii=False)
    if 'media'      in body: p.media_json    = json.dumps(body['media'], ensure_ascii=False)
    p.updated_at = datetime.utcnow()
    db.session.commit()
    return ok(p.to_dict())


@api.route('/products/<int:product_id>', methods=['DELETE'])
def delete_product(product_id):
    user, error = require_user()
    if error:
        return error
    p = Product.query.filter_by(id=product_id, owner_user_id=user.user_id).first_or_404()
    db.session.delete(p)
    db.session.commit()
    return ok({'deleted_id': product_id})


@api.route('/products/categories', methods=['GET'])
def list_categories():
    """Унікальні категорії товарів поточного юзера."""
    user, error = require_user()
    if error:
        return error
    rows = db.session.query(Product.category).filter_by(
        owner_user_id=user.user_id
    ).distinct().all()
    cats = sorted(set(r[0] for r in rows if r[0]))
    return ok(cats)
