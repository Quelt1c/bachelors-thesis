"""
models.py — Моделі бази даних

Дві бази даних:
  'users'   → users.db    — User, SocialConnection (авторизація)
  'botflow' → botflow.db  — FlowTemplate, FlowNode, FlowEdge,
                             DeployedBot, ConversationSession, PaymentTransaction

Зв'язок між БД — через user.user_id (рядок), не через FK (cross-DB FK неможливі).
"""

from datetime import datetime
from extensions import db
from encryption import EncryptedText


# ═══════════════════════════════════════════════════════════════════════════
#  USERS DB
# ═══════════════════════════════════════════════════════════════════════════

class User(db.Model):
    """Зареєстрований користувач BotFlow."""
    __tablename__ = 'user'
    __bind_key__  = 'users'

    id            = db.Column(db.Integer, primary_key=True)
    user_id       = db.Column(db.String(50), unique=True, nullable=False)
    email         = db.Column(db.String(120), unique=True, nullable=True)
    password_hash = db.Column(db.String(255), nullable=True)   # None → тільки OAuth
    full_name     = db.Column(db.String(150), nullable=True)
    avatar_url    = db.Column(db.String(512), nullable=True)
    status        = db.Column(db.String(20), default='ACTIVE')
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    # Відносини всередині users.db
    connections   = db.relationship('SocialConnection', backref='user',
                                    lazy=True, cascade='all, delete-orphan')

    def set_password(self, password: str):
        import bcrypt
        self.password_hash = bcrypt.hashpw(
            password.encode(), bcrypt.gensalt()
        ).decode()

    def check_password(self, password: str) -> bool:
        if not self.password_hash:
            return False
        import bcrypt
        return bcrypt.checkpw(password.encode(), self.password_hash.encode())

    def to_dict(self):
        return {
            'id':         self.id,
            'user_id':    self.user_id,
            'email':      self.email,
            'full_name':  self.full_name,
            'avatar_url': self.avatar_url,
            'status':     self.status,
            'created_at': self.created_at.isoformat(),
        }


class SocialConnection(db.Model):
    """
    Підключений акаунт у соцмережі.

    Платформи:
      'telegram_bot' → bot_token від @BotFather
      'facebook'     → Page Access Token (довгостроковий)
      'instagram'    → Instagram Business Token
      'google'       → Google OAuth token (для входу в BotFlow)

    meta_json зберігає: bot_username, page_name, page_id тощо.
    """
    __tablename__ = 'social_connection'
    __bind_key__  = 'users'

    id              = db.Column(db.Integer, primary_key=True)
    user_id         = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    platform        = db.Column(db.String(30), nullable=False)   # telegram_bot | facebook | instagram | google
    display_name    = db.Column(db.String(150), nullable=True)   # "@MyBot", "My Page"
    platform_id     = db.Column(db.String(200), nullable=True)   # bot_id, page_id, instagram_id
    access_token    = db.Column(EncryptedText, nullable=False)         # зашифрований токен (AES-128)
    refresh_token   = db.Column(db.Text, nullable=True)
    token_expires   = db.Column(db.DateTime, nullable=True)
    is_active       = db.Column(db.Boolean, default=True)
    meta_json       = db.Column(db.Text, default='{}')
    connected_at    = db.Column(db.DateTime, default=datetime.utcnow)

    def get_meta(self) -> dict:
        import json
        return json.loads(self.meta_json or '{}')

    def set_meta(self, data: dict):
        import json
        self.meta_json = json.dumps(data, ensure_ascii=False)

    def to_dict(self):
        return {
            'id':           self.id,
            'platform':     self.platform,
            'display_name': self.display_name,
            'platform_id':  self.platform_id,
            'is_active':    self.is_active,
            'meta':         self.get_meta(),
            'connected_at': self.connected_at.isoformat(),
        }


# ═══════════════════════════════════════════════════════════════════════════
#  BOTFLOW DB
# ═══════════════════════════════════════════════════════════════════════════

class FlowTemplate(db.Model):
    """
    Шаблон (сценарій) бота.
    owner_user_id — рядок user.user_id (не FK через різні БД).
    """
    __tablename__ = 'flow_template'
    __bind_key__  = 'botflow'

    id             = db.Column(db.Integer, primary_key=True)
    name           = db.Column(db.String(120), nullable=False, default='Новий шаблон')
    description    = db.Column(db.Text, nullable=True)
    owner_user_id  = db.Column(db.String(50), nullable=False)   # user.user_id
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at     = db.Column(db.DateTime, default=datetime.utcnow,
                               onupdate=datetime.utcnow)

    nodes       = db.relationship('FlowNode',   backref='template', lazy=True,
                                  cascade='all, delete-orphan')
    edges       = db.relationship('FlowEdge',   backref='template', lazy=True,
                                  cascade='all, delete-orphan')
    deployments = db.relationship('DeployedBot', backref='template', lazy=True,
                                  cascade='all, delete-orphan')

    def to_dict(self, include_flow=False):
        data = {
            'id':            self.id,
            'name':          self.name,
            'description':   self.description,
            'owner_user_id': self.owner_user_id,
            'created_at':    self.created_at.isoformat(),
            'updated_at':    self.updated_at.isoformat(),
        }
        if include_flow:
            data['nodes'] = [n.to_dict() for n in self.nodes]
            data['edges'] = [e.to_dict() for e in self.edges]
        return data


class FlowNode(db.Model):
    __tablename__ = 'flow_node'
    __bind_key__  = 'botflow'

    id          = db.Column(db.Integer, primary_key=True)
    template_id = db.Column(db.Integer, db.ForeignKey('flow_template.id'), nullable=False)
    node_type   = db.Column(db.String(30), nullable=False)
    pos_x       = db.Column(db.Float, default=100)
    pos_y       = db.Column(db.Float, default=100)
    config_json = db.Column(db.Text, default='{}')

    def to_dict(self):
        import json
        return {
            'id':          self.id,
            'template_id': self.template_id,
            'node_type':   self.node_type,
            'x':           self.pos_x,
            'y':           self.pos_y,
            'config':      json.loads(self.config_json or '{}'),
        }


class FlowEdge(db.Model):
    __tablename__ = 'flow_edge'
    __bind_key__  = 'botflow'

    id             = db.Column(db.Integer, primary_key=True)
    template_id    = db.Column(db.Integer, db.ForeignKey('flow_template.id'), nullable=False)
    source_node_id = db.Column(db.Integer, db.ForeignKey('flow_node.id'), nullable=False)
    target_node_id = db.Column(db.Integer, db.ForeignKey('flow_node.id'), nullable=False)
    port_id        = db.Column(db.String(20), default='out-0')

    def to_dict(self):
        return {
            'id':     self.id,
            'from':   self.source_node_id,
            'to':     self.target_node_id,
            'portId': self.port_id,
        }


class DeployedBot(db.Model):
    """
    Задеплоєний бот.
    connection_id → SocialConnection.id (з users.db, без FK).
    """
    __tablename__ = 'deployed_bot'
    __bind_key__  = 'botflow'

    id            = db.Column(db.Integer, primary_key=True)
    template_id   = db.Column(db.Integer, db.ForeignKey('flow_template.id'), nullable=False)
    platform      = db.Column(db.String(20), nullable=False)
    connection_id = db.Column(db.Integer, nullable=True)   # SocialConnection.id (users.db)
    # Кеш токену — оновлюється автоматично з SocialConnection, зберігається зашифрованим
    access_token  = db.Column(EncryptedText, nullable=False)
    page_id       = db.Column(db.String(100), nullable=True)
    webhook_secret= db.Column(db.String(100), nullable=True)
    is_active     = db.Column(db.Boolean, default=True)
    deployed_at   = db.Column(db.DateTime, default=datetime.utcnow)

    sessions = db.relationship('ConversationSession', backref='bot',
                               lazy=True, cascade='all, delete-orphan')

    def to_dict(self):
        return {
            'id':            self.id,
            'template_id':   self.template_id,
            'platform':      self.platform,
            'connection_id': self.connection_id,
            'is_active':     self.is_active,
            'deployed_at':   self.deployed_at.isoformat(),
        }


class ConversationSession(db.Model):
    __tablename__ = 'conversation_session'
    __bind_key__  = 'botflow'

    id              = db.Column(db.Integer, primary_key=True)
    deployed_bot_id = db.Column(db.Integer, db.ForeignKey('deployed_bot.id'), nullable=False)
    customer_id     = db.Column(db.String(100), nullable=False)
    current_node_id = db.Column(db.Integer, db.ForeignKey('flow_node.id'), nullable=True)
    mode            = db.Column(db.String(20), default='bot')  # bot | pending | human
    operator_id     = db.Column(db.String(100), nullable=True)
    state_json      = db.Column(db.Text, default='{}')
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at      = db.Column(db.DateTime, default=datetime.utcnow,
                                onupdate=datetime.utcnow)

    transactions = db.relationship('PaymentTransaction', backref='session', lazy=True)

    def get_state(self) -> dict:
        import json
        return json.loads(self.state_json or '{}')

    def set_state(self, data: dict):
        import json
        self.state_json = json.dumps(data, ensure_ascii=False)

    def to_dict(self):
        return {
            'id':              self.id,
            'customer_id':     self.customer_id,
            'current_node_id': self.current_node_id,
            'mode':            self.mode,
            'operator_id':     self.operator_id,
            'state':           self.get_state(),
            'updated_at':      self.updated_at.isoformat(),
        }


class Product(db.Model):
    """
    Сценарій / товар у каталозі.
    owner_user_id — user.user_id з users.db (string, не FK).

    keywords_json  — список ключових слів для пошуку:
        ["випускний", "graduation", "11 клас"]

    media_json     — впорядкований список медіа:
        [
          {"type": "image",   "url": "https://...", "caption": ""},
          {"type": "video",   "url": "https://...", "caption": "Привітання"},
          {"type": "youtube", "url": "https://youtu.be/...", "caption": ""}
        ]
    """
    __tablename__ = 'product'
    __bind_key__  = 'botflow'

    id            = db.Column(db.Integer, primary_key=True)
    owner_user_id = db.Column(db.String(50), nullable=False)
    name          = db.Column(db.String(200), nullable=False)
    description   = db.Column(db.Text, nullable=True)
    price         = db.Column(db.Float, nullable=False, default=0)
    currency      = db.Column(db.String(10), default='UAH')
    image_url     = db.Column(db.String(512), nullable=True)   # обкладинка (перше фото)
    category      = db.Column(db.String(100), nullable=True)
    sku           = db.Column(db.String(100), nullable=True)

    # Ключові слова-тригери (JSON-масив рядків)
    keywords_json = db.Column(db.Text, default='[]')

    # Медіа-галерея сценарію (JSON-масив об'єктів)
    media_json    = db.Column(db.Text, default='[]')

    is_active     = db.Column(db.Boolean, default=True)
    sort_order    = db.Column(db.Integer, default=0)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at    = db.Column(db.DateTime, default=datetime.utcnow,
                              onupdate=datetime.utcnow)

    def get_keywords(self) -> list:
        import json
        try:
            return json.loads(self.keywords_json or '[]')
        except Exception:
            return []

    def get_media(self) -> list:
        import json
        try:
            return json.loads(self.media_json or '[]')
        except Exception:
            return []

    def matches_keyword(self, text: str) -> bool:
        """Перевіряє чи текст збігається з будь-яким ключовим словом."""
        text_lower = text.strip().lower()
        for kw in self.get_keywords():
            if kw.strip().lower() in text_lower or text_lower in kw.strip().lower():
                return True
        return False

    def to_dict(self):
        return {
            'id':          self.id,
            'name':        self.name,
            'description': self.description,
            'price':       self.price,
            'currency':    self.currency,
            'image_url':   self.image_url,
            'category':    self.category,
            'sku':         self.sku,
            'keywords':    self.get_keywords(),
            'media':       self.get_media(),
            'is_active':   self.is_active,
            'sort_order':  self.sort_order,
            'created_at':  self.created_at.isoformat(),
            'updated_at':  self.updated_at.isoformat(),
        }


class PaymentTransaction(db.Model):
    __tablename__ = 'payment_transaction'
    __bind_key__  = 'botflow'

    id           = db.Column(db.Integer, primary_key=True)
    session_id   = db.Column(db.Integer, db.ForeignKey('conversation_session.id'), nullable=False)
    invoice_id   = db.Column(db.String(100), unique=True, nullable=False)
    amount       = db.Column(db.Integer, nullable=False)
    status       = db.Column(db.String(20), default='pending')
    product_json = db.Column(db.Text, default='{}')
    access_link  = db.Column(db.Text, nullable=True)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    paid_at      = db.Column(db.DateTime, nullable=True)

    def to_dict(self):
        import json
        return {
            'id':          self.id,
            'invoice_id':  self.invoice_id,
            'amount':      self.amount,
            'status':      self.status,
            'product':     json.loads(self.product_json or '{}'),
            'access_link': self.access_link,
            'created_at':  self.created_at.isoformat(),
            'paid_at':     self.paid_at.isoformat() if self.paid_at else None,
        }


class ConversationMessage(db.Model):
    """
    Лог повідомлень розмови.

    sender:
      'user'     → повідомлення від клієнта
      'bot'      → автовідповідь бота
      'operator' → відповідь оператора
      'system'   → системне (передача оператору тощо)
    """
    __tablename__ = 'conversation_message'
    __bind_key__  = 'botflow'

    id         = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey('conversation_session.id'), nullable=False)
    sender     = db.Column(db.String(20), nullable=False)   # user | bot | operator | system
    text       = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id':         self.id,
            'session_id': self.session_id,
            'sender':     self.sender,
            'text':       self.text,
            'created_at': self.created_at.isoformat(),
        }
