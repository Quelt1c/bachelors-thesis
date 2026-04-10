"""
bot_engine.py — Ядро BotFlow: інтерпретатор схеми

Режими сесії:
  'bot'     → бот відповідає автоматично по схемі (default)
  'pending' → чекаємо оператора, бот тримає юзера
  'human'   → оператор відповідає вручну, бот мовчить

Вузол COLLECT (Збір даних):
  1. Перший вхід → надсилає question, ставить state['waiting_collect']
  2. Наступне повідомлення → валідує (email/phone/name/none)
  3. Якщо ок → зберігає у state['collected'][var_name], переходить на out-0
  4. Якщо невалідно → надсилає error_text, залишається на вузлі

Вузол CATALOG:
  1. Перший вхід → надсилає title + підказку і чекає (waiting_catalog)
  2. Наступне повідомлення → шукає збіг по keywords
  3. Якщо знайдено → опис + media + кнопка → порт "found"
  4. Якщо не знайдено → no_match_text → порт "not_found"

Змінні з COLLECT підставляються у повідомленнях через {var_name}
  Напр: "Ваша пошта: {email}" → "Ваша пошта: user@example.com"
"""

import os
import json
import logging
import re
from datetime import datetime

from extensions import db
from models import FlowNode, FlowEdge, DeployedBot, ConversationSession, PaymentTransaction, Product, ConversationMessage
from telegram_service import TelegramService

logger = logging.getLogger(__name__)

AUTO_ADVANCE_TYPES = {'start'}


def log_message(session_id: int, sender: str, text: str):
    """Зберігає повідомлення в лог. Тихо ігнорує помилки."""
    try:
        msg = ConversationMessage(session_id=session_id, sender=sender, text=text[:2000])
        db.session.add(msg)
        db.session.flush()
    except Exception as e:
        logger.warning('log_message error: %s', e)

# Regex для розпізнавання YouTube / Vimeo URL
YOUTUBE_RE = re.compile(
    r'(https?://)?(www\.)?(youtube\.com/watch\?v=|youtu\.be/)([A-Za-z0-9_\-]{11})',
    re.IGNORECASE
)
VIMEO_RE = re.compile(r'vimeo\.com/(\d+)', re.IGNORECASE)


class BotEngine:
    def __init__(self, bot: DeployedBot):
        self.bot = bot
        self.tg  = TelegramService(bot.access_token)

    # ─────────────────────────────────────
    # ГОЛОВНА ТОЧКА ВХОДУ
    # ─────────────────────────────────────

    def process(self, update: dict):
        chat_id = update.get('chat_id')
        if not chat_id:
            return

        if update.get('callback_query_id'):
            self.tg.answer_callback(update['callback_query_id'])

        session = self._get_or_create_session(chat_id)
        text    = (update.get('text') or '').strip()

        # Логуємо повідомлення від користувача
        if text and update.get('type') != 'callback':
            log_message(session.id, 'user', text)

        if session.mode == 'human':
            self._forward_to_operator(session, update)
            return

        if session.mode == 'pending':
            self.tg.send_text(chat_id, 'Оператор скоро підключиться. Зачекайте, будь ласка.')
            log_message(session.id, 'bot', 'Оператор скоро підключиться. Зачекайте, будь ласка.')
            db.session.commit()
            return

        if text.lower() in ('/start', '/restart') or session.current_node_id is None:
            self._restart_session(session, update)
            return

        self._advance(session, update)

    # ─────────────────────────────────────
    # ОПЕРАТОР
    # ─────────────────────────────────────

    def _forward_to_operator(self, session: ConversationSession, update: dict):
        admin_chat_id = os.getenv('ADMIN_CHAT_ID')
        text = update.get('text', '')
        # Повідомлення вже залоговано в process() як 'user'
        if not admin_chat_id:
            return
        self.tg.send_text(
            admin_chat_id,
            f"Покупець {session.customer_id}:\n{text}\n\n"
            f"Відповісти: /reply_{session.id} текст\n"
            f"Закрити: /close_{session.id}"
        )

    def process_operator_command(self, text: str, operator_chat_id: str):
        admin_tg = TelegramService(self.bot.access_token)

        if text.strip() == '/sessions':
            sessions = ConversationSession.query.filter(
                ConversationSession.deployed_bot_id == self.bot.id,
                ConversationSession.mode.in_(['pending', 'human'])
            ).all()
            if not sessions:
                admin_tg.send_text(operator_chat_id, 'Активних розмов немає.')
                return
            lines = ['Активні розмови:\n']
            for s in sessions:
                icon = 'Очікує' if s.mode == 'pending' else 'Активна'
                lines.append(
                    f"{icon} | Сесія #{s.id} | Покупець: {s.customer_id}\n"
                    f"  /take_{s.id} — прийняти   /close_{s.id} — закрити"
                )
            admin_tg.send_text(operator_chat_id, '\n'.join(lines))
            return

        if text.startswith('/take_'):
            session_id = self._extract_id(text, '/take_')
            session    = ConversationSession.query.get(session_id)
            if not session:
                admin_tg.send_text(operator_chat_id, 'Сесію не знайдено.')
                return
            session.mode        = 'human'
            session.operator_id = operator_chat_id
            db.session.commit()
            self.tg.send_text(session.customer_id, 'Оператор підключився! Ви можете писати.')
            admin_tg.send_text(
                operator_chat_id,
                f"Ви прийняли розмову з покупцем {session.customer_id}.\n"
                f"Відповісти: /reply_{session.id} текст\n"
                f"Закрити: /close_{session.id}"
            )
            return

        if text.startswith('/reply_'):
            parts      = text.split(' ', 1)
            session_id = self._extract_id(parts[0], '/reply_')
            reply_text = parts[1] if len(parts) > 1 else ''
            session    = ConversationSession.query.get(session_id)
            if not session or not reply_text:
                admin_tg.send_text(operator_chat_id, 'Помилка. Формат: /reply_<id> текст')
                return
            self.tg.send_text(session.customer_id, f"Оператор:\n{reply_text}")
            admin_tg.send_text(operator_chat_id, 'Надіслано.')
            return

        if text.startswith('/close_'):
            session_id = self._extract_id(text, '/close_')
            session    = ConversationSession.query.get(session_id)
            if not session:
                admin_tg.send_text(operator_chat_id, 'Сесію не знайдено.')
                return
            session.mode        = 'bot'
            session.operator_id = None
            db.session.commit()
            self.tg.send_text(
                session.customer_id,
                'Розмову з оператором завершено. Якщо потрібна допомога — напишіть /start.'
            )
            admin_tg.send_text(operator_chat_id, f'Розмову #{session_id} закрито.')
            return

    def _extract_id(self, text: str, prefix: str) -> int:
        try:
            return int(text.replace(prefix, '').strip().split()[0])
        except (ValueError, IndexError):
            return 0

    # ─────────────────────────────────────
    # СЕСІЯ
    # ─────────────────────────────────────

    def _get_or_create_session(self, chat_id: str) -> ConversationSession:
        session = ConversationSession.query.filter_by(
            deployed_bot_id=self.bot.id,
            customer_id=chat_id
        ).first()
        if not session:
            session = ConversationSession(
                deployed_bot_id=self.bot.id,
                customer_id=chat_id,
                current_node_id=None,
                mode='bot',
                state_json='{}'
            )
            db.session.add(session)
            db.session.commit()
        return session

    def _restart_session(self, session: ConversationSession, update: dict):
        start_node = FlowNode.query.filter_by(
            template_id=self.bot.template_id,
            node_type='start'
        ).first()
        if not start_node:
            self.tg.send_text(session.customer_id, 'Схему ще не налаштовано.')
            return
        session.current_node_id = start_node.id
        session.mode            = 'bot'
        session.operator_id     = None
        session.set_state({})
        db.session.commit()
        self._execute_node(start_node, session, update)

    # ─────────────────────────────────────
    # ВИКОНАННЯ ВУЗЛА
    # ─────────────────────────────────────

    def _advance(self, session: ConversationSession, update: dict):
        node = FlowNode.query.get(session.current_node_id)
        if not node:
            self._restart_session(session, update)
            return
        self._execute_node(node, session, update)

    def _execute_node(self, node: FlowNode, session: ConversationSession, update: dict):
        config  = json.loads(node.config_json or '{}')
        logger.info('Execute [%s] %s -> chat=%s', node.node_type, node.id, session.customer_id)

        handlers = {
            'start':         self._handle_start,
            'message':       self._handle_message,
            'collect':       self._handle_collect,
            'condition':     self._handle_condition,
            'catalog':       self._handle_catalog,
            'product':       self._handle_product,
            'payment':       self._handle_payment,
            'check_payment': self._handle_check_payment,
            'send_link':     self._handle_send_link,
            'handoff':       self._handle_handoff,
        }
        handler = handlers.get(node.node_type)
        if not handler:
            return

        next_port = handler(node, config, session, update)

        if next_port is not None:
            next_node = self._follow_edge(node, next_port)
            if next_node:
                session.current_node_id = next_node.id
                session.updated_at      = datetime.utcnow()
                db.session.commit()
                if next_node.node_type in AUTO_ADVANCE_TYPES:
                    self._execute_node(next_node, session, update)
        else:
            db.session.commit()

    # ─────────────────────────────────────
    # ПІДСТАНОВКА ЗМІННИХ
    # ─────────────────────────────────────

    def _substitute(self, text: str, session: ConversationSession) -> str:
        """Замінює {var_name} у тексті на збережені відповіді юзера."""
        collected = session.get_state().get('collected', {})
        for key, value in collected.items():
            text = text.replace(f'{{{key}}}', str(value))
        return text

    # ─────────────────────────────────────
    # СТАНДАРТНІ HANDLERS
    # ─────────────────────────────────────

    def _handle_start(self, node, config, session, update):
        welcome = config.get('welcomeText', 'Привіт!')
        self.tg.send_text(session.customer_id, welcome)
        log_message(session.id, 'bot', welcome)
        return 'out-0'

    def _handle_message(self, node, config, session, update):
        text    = self._substitute(config.get('text', ''), session)
        buttons = config.get('buttons', [])
        if buttons:
            self.tg.send_buttons(session.customer_id, text, buttons)
            log_message(session.id, 'bot', text + '\n' + ' | '.join(buttons))
            state = session.get_state()
            state['waiting_node']    = node.id
            state['waiting_buttons'] = buttons
            session.set_state(state)
            session.current_node_id = node.id
            return None
        else:
            self.tg.send_text(session.customer_id, text)
            log_message(session.id, 'bot', text)
            return 'out-0'

    # ─────────────────────────────────────
    # ЗБІР ДАНИХ
    # ─────────────────────────────────────

    def _handle_collect(self, node, config, session, update):
        """
        Перший вхід: задає питання і чекає відповідь.
        Наступний вхід: валідує, зберігає, переходить далі.
        """
        state    = session.get_state()
        var_name = config.get('var_name', 'value')
        question = self._substitute(config.get('question', 'Ваша відповідь?'), session)

        # Перша поява — питаємо
        if state.get('waiting_collect') != node.id:
            self.tg.send_text(session.customer_id, question)
            state['waiting_collect'] = node.id
            session.set_state(state)
            session.current_node_id = node.id
            db.session.commit()
            return None

        # Отримали відповідь — валідуємо
        user_text = (update.get('text') or '').strip()
        if not user_text:
            return None

        validation  = config.get('validation', 'none')
        error_text  = config.get('error_text', 'Невірний формат. Спробуйте ще раз:')
        is_valid    = True

        if validation == 'email':
            is_valid = bool(re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$', user_text))
        elif validation == 'phone':
            digits = re.sub(r'\D', '', user_text)
            is_valid = 9 <= len(digits) <= 15
        elif validation == 'name':
            is_valid = len(user_text.strip()) >= 2

        if not is_valid:
            self.tg.send_text(session.customer_id, error_text)
            return None  # залишаємось на вузлі

        # Зберігаємо відповідь
        if 'collected' not in state:
            state['collected'] = {}
        state['collected'][var_name] = user_text
        state.pop('waiting_collect', None)
        session.set_state(state)

        logger.info('Collected %s=%s for session %s', var_name, user_text, session.id)
        return 'out-0'

    def _handle_condition(self, node, config, session, update):
        conditions = config.get('conditions', [])
        user_text  = (update.get('text') or '').strip()
        if not user_text:
            return None
        for idx, cond in enumerate(conditions):
            if user_text.lower() == cond.lower():
                return f'out-{idx}'
        for idx, cond in enumerate(conditions):
            if cond.lower() in user_text.lower():
                return f'out-{idx}'
        return 'out-0'

    # ─────────────────────────────────────
    # CATALOG — КЛЮЧОВА ЛОГІКА
    # ─────────────────────────────────────

    def _handle_catalog(self, node, config, session, update):
        """
        Два стани:

        1. ПЕРШИЙ ВХІД (waiting_catalog != node.id у state):
           - Надсилаємо title + список доступних сценаріїв (ключові слова як кнопки)
           - Зберігаємо state['waiting_catalog'] = node.id
           - Залишаємось на цьому вузлі (return None)

        2. ВІДПОВІДЬ ЮЗЕРА (waiting_catalog == node.id):
           - Шукаємо збіг по keywords серед Product
           - Якщо знайдено: _send_scenario(product) → порт 'found'
           - Якщо ні: no_match_text → порт 'not_found'
        """
        state      = session.get_state()
        user_text  = (update.get('text') or '').strip()
        title      = config.get('title', 'Напишіть назву свята або події:')
        no_match   = config.get('no_match_text', 'На жаль, такого сценарію не знайдено. Спробуйте ще раз.')
        show_hints = config.get('show_hints', True)   # показувати підказки-кнопки

        # ── Стан очікування вже встановлено ──────────────────────────────────
        if state.get('waiting_catalog') == node.id and user_text:
            # Очищаємо стан очікування
            state.pop('waiting_catalog', None)
            session.set_state(state)

            # Шукаємо відповідний сценарій
            product = self._find_product_by_keyword(user_text, config)

            if product:
                # Зберігаємо знайдений продукт у state для подальших вузлів (оплата тощо)
                state['product'] = {
                    'id':          product.id,
                    'name':        product.name,
                    'price':       product.price,
                    'currency':    product.currency,
                    'description': product.description or '',
                }
                session.set_state(state)

                self._send_scenario(product, session)
                return 'found'
            else:
                self.tg.send_text(session.customer_id, no_match)
                # Повертаємось у стан очікування (можна ввести ще раз)
                state['waiting_catalog'] = node.id
                session.set_state(state)
                session.current_node_id = node.id
                return None

        # ── Перший вхід у вузол: надсилаємо запит ────────────────────────────
        state['waiting_catalog'] = node.id
        session.set_state(state)
        session.current_node_id = node.id

        # Будуємо список підказок
        products = self._get_catalog_products(config)
        hint_buttons = []
        if show_hints and products:
            for p in products:
                kws = p.get_keywords()
                if kws:
                    hint_buttons.append(kws[0])   # перше ключове слово як кнопка

        if hint_buttons:
            self.tg.send_buttons(session.customer_id, title, hint_buttons)
        else:
            self.tg.send_text(session.customer_id, title)

        return None

    def _find_product_by_keyword(self, text: str, config: dict):
        """
        Шукає Product що відповідає введеному тексту.
        Спочатку серед product_ids з config (якщо show_all_active=False),
        потім серед усіх активних.
        """
        show_all   = config.get('show_all_active', True)
        product_ids = config.get('product_ids', [])

        if show_all or not product_ids:
            products = Product.query.filter_by(
                is_active=True
            ).order_by(Product.sort_order, Product.name).all()
        else:
            products = Product.query.filter(
                Product.id.in_(product_ids),
                Product.is_active == True
            ).all()

        for product in products:
            if product.matches_keyword(text):
                return product
        return None

    def _get_catalog_products(self, config: dict):
        """Повертає список Product для відображення підказок."""
        show_all    = config.get('show_all_active', True)
        product_ids = config.get('product_ids', [])
        if show_all or not product_ids:
            return Product.query.filter_by(is_active=True).order_by(Product.sort_order).all()
        return Product.query.filter(
            Product.id.in_(product_ids), Product.is_active == True
        ).all()

    def _send_scenario(self, product: Product, session: ConversationSession):
        """
        Послідовно надсилає:
          1. Опис товару (текст з ціною якщо є)
          2. Кожен медіа-елемент (image → sendPhoto, video → sendVideo, youtube → посилання)
          3. Кнопку "Замовити" якщо price > 0
        """
        chat_id = session.customer_id

        # 1. Опис
        desc_parts = [f"🎉 <b>{product.name}</b>"]
        if product.description:
            desc_parts.append(f"\n{product.description}")
        if product.price and product.price > 0:
            desc_parts.append(f"\n\n💰 <b>Вартість: {product.price} {product.currency}</b>")

        self.tg.send_text(chat_id, '\n'.join(desc_parts))

        # 2. Медіа
        media_items = product.get_media()
        for item in media_items:
            url     = (item.get('url') or '').strip()
            caption = item.get('caption', '')
            mtype   = item.get('type', 'image')

            if not url:
                continue

            if mtype == 'image':
                self._send_media_image(chat_id, url, caption)

            elif mtype == 'video':
                self._send_media_video(chat_id, url, caption)

            elif mtype in ('youtube', 'vimeo', 'link'):
                self._send_media_link(chat_id, url, caption or '▶️ Переглянути відео')

            else:
                # Автовизначення типу за URL
                if YOUTUBE_RE.search(url) or VIMEO_RE.search(url):
                    self._send_media_link(chat_id, url, caption or '▶️ Переглянути відео')
                elif any(url.lower().endswith(ext) for ext in ('.mp4', '.mov', '.avi', '.mkv', '.webm')):
                    self._send_media_video(chat_id, url, caption)
                else:
                    self._send_media_image(chat_id, url, caption)

        # 3. Кнопка замовлення
        if product.price and product.price > 0:
            self.tg.send_buttons(
                chat_id,
                f"Бажаєте замовити <b>{product.name}</b>?",
                ['✅ Замовити', '◀️ Назад до каталогу']
            )

    def _send_media_image(self, chat_id: str, url: str, caption: str):
        """Надсилає фото. Якщо помилка — надсилає посилання текстом."""
        try:
            result = self.tg._post('sendPhoto', {
                'chat_id':   chat_id,
                'photo':     url,
                'caption':   caption,
                'parse_mode': 'HTML',
            })
            if not result.get('ok'):
                # Telegram не зміг завантажити — надсилаємо як посилання
                self.tg.send_text(chat_id,
                    f"🖼 {caption}\n<a href='{url}'>Переглянути фото</a>" if caption
                    else f"🖼 <a href='{url}'>Переглянути фото</a>"
                )
        except Exception as e:
            logger.error('sendPhoto failed: %s', e)

    def _send_media_video(self, chat_id: str, url: str, caption: str):
        """Надсилає відео файл. Якщо помилка — посилання текстом."""
        try:
            result = self.tg._post('sendVideo', {
                'chat_id':            chat_id,
                'video':              url,
                'caption':            caption,
                'parse_mode':         'HTML',
                'supports_streaming': True,
            })
            if not result.get('ok'):
                self._send_media_link(chat_id, url, caption or '▶️ Переглянути відео')
        except Exception as e:
            logger.error('sendVideo failed: %s', e)
            self._send_media_link(chat_id, url, caption or '▶️ Відео')

    def _send_media_link(self, chat_id: str, url: str, caption: str):
        """Надсилає посилання на відео (YouTube тощо) з inline-кнопкою."""
        # Отримуємо thumbnail для YouTube
        yt_match = YOUTUBE_RE.search(url)
        text = f"🎬 <b>{caption}</b>" if caption else "🎬 Відео"

        keyboard = {'inline_keyboard': [[
            {'text': caption or '▶️ Дивитись відео', 'url': url}
        ]]}

        if yt_match:
            video_id = yt_match.group(4)
            thumb_url = f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"
            # Спробуємо надіслати thumbnail з кнопкою
            result = self.tg._post('sendPhoto', {
                'chat_id':      chat_id,
                'photo':        thumb_url,
                'caption':      text,
                'parse_mode':   'HTML',
                'reply_markup': keyboard,
            })
            if result.get('ok'):
                return

        # Fallback — просте повідомлення з кнопкою
        self.tg._post('sendMessage', {
            'chat_id':      chat_id,
            'text':         text,
            'parse_mode':   'HTML',
            'reply_markup': keyboard,
        })

    # ─────────────────────────────────────
    # ІНШІ HANDLERS
    # ─────────────────────────────────────

    def _handle_product(self, node, config, session, update):
        """Показує картку одного товару (з каталогу або ручна)."""
        state   = session.get_state()
        prod_id = config.get('product_id')

        if prod_id:
            product = Product.query.get(prod_id)
            if product:
                state['product'] = {
                    'id': product.id, 'name': product.name,
                    'price': product.price, 'currency': product.currency,
                }
                session.set_state(state)
                self.tg.send_product_card(
                    session.customer_id, product.name,
                    product.description or '', str(product.price), product.image_url or ''
                )
                return 'out-0'

        # Ручна картка
        name  = config.get('name', 'Товар')
        price = config.get('price', '0')
        desc  = config.get('description', '')
        img   = config.get('imageUrl', '')
        self.tg.send_product_card(session.customer_id, name, desc, price, img)
        state['product'] = {'name': name, 'price': price, 'description': desc}
        session.set_state(state)
        return 'out-0'

    def _handle_payment(self, node, config, session, update):
        from monobank_service import MonobankService
        state = session.get_state()
        if state.get('invoice_id'):
            tx = PaymentTransaction.query.filter_by(invoice_id=state['invoice_id']).first()
            if tx and tx.status == 'pending':
                self.tg.send_text(session.customer_id, 'Ваш рахунок ще активний.')
                return None

        amount_uah  = config.get('amount') or state.get('product', {}).get('price', '0')
        description = config.get('description', 'Оплата замовлення')
        try:
            amount_kopecks = int(float(amount_uah) * 100)
        except (ValueError, TypeError):
            self.tg.send_text(session.customer_id, 'Помилка: невірна сума.')
            return None

        invoice = MonobankService().create_invoice(
            amount=amount_kopecks,
            order_id=f'session_{session.id}_{node.id}',
            description=description,
            webhook_url=f'/webhook/monobank/{session.id}',
        )
        if not invoice.get('invoice_id'):
            self.tg.send_text(session.customer_id, 'Не вдалося створити рахунок.')
            return None

        tx = PaymentTransaction(
            session_id=session.id, invoice_id=invoice['invoice_id'],
            amount=amount_kopecks, status='pending',
            product_json=json.dumps(state.get('product', {}), ensure_ascii=False)
        )
        db.session.add(tx)
        state['invoice_id']  = invoice['invoice_id']
        state['invoice_url'] = invoice['page_url']
        session.set_state(state)
        db.session.commit()
        self.tg.send_payment_link(session.customer_id, invoice['page_url'], amount_uah, description)
        return 'out-0'

    def _handle_check_payment(self, node, config, session, update):
        state      = session.get_state()
        invoice_id = state.get('invoice_id')
        if not invoice_id:
            return 'unpaid'
        tx = PaymentTransaction.query.filter_by(invoice_id=invoice_id).first()
        if tx and tx.status == 'paid':
            self.tg.send_text(session.customer_id, 'Оплату підтверджено! Дякуємо!')
            return 'paid'
        user_text = (update.get('text') or '')
        if user_text == 'check_payment' or update.get('type') == 'callback':
            from monobank_service import MonobankService
            status = MonobankService().check_status(invoice_id)
            if status == 'success':
                if tx:
                    tx.status  = 'paid'
                    tx.paid_at = datetime.utcnow()
                    db.session.commit()
                self.tg.send_text(session.customer_id, 'Оплату підтверджено! Дякуємо!')
                return 'paid'
            self.tg.send_text(session.customer_id, 'Оплата ще не надійшла. Спробуйте ще раз.')
            return 'unpaid'
        self.tg.send_text(session.customer_id, 'Очікуємо оплату. Натисніть "Я вже оплатив".')
        return None

    def _handle_send_link(self, node, config, session, update):
        url     = config.get('url', '')
        message = self._substitute(config.get('message', 'Ось ваш доступ:'), session)
        if not url:
            self.tg.send_text(session.customer_id, 'Посилання ще не налаштовано.')
            return None

        # Зберігаємо access_link у транзакцію
        state      = session.get_state()
        invoice_id = state.get('invoice_id')
        if invoice_id:
            tx = PaymentTransaction.query.filter_by(invoice_id=invoice_id).first()
            if tx:
                tx.access_link = url
                db.session.commit()

        self.tg.send_link(session.customer_id, message, url)

        # Якщо в схемі є вихід out-0 — переходимо туди (наприклад назад до каталогу)
        # Якщо немає — м'який скид: очищаємо стейт оплати і повертаємо на Старт
        next_node = self._follow_edge(node, 'out-0')
        if next_node:
            return 'out-0'

        # Немає виходу — скидаємо платіжний стан, залишаємо collected (пошта і т.д.)
        collected = state.get('collected', {})
        session.set_state({'collected': collected})
        start_node = FlowNode.query.filter_by(
            template_id=self.bot.template_id, node_type='start'
        ).first()
        if start_node:
            session.current_node_id = start_node.id
            db.session.commit()
            self.tg.send_text(
                session.customer_id,
                '✅ Готово! Якщо хочете замовити ще — просто напишіть назву товару.'
            )
        return None

    def _handle_handoff(self, node, config, session, update):
        message = config.get('message', 'Передаю вас оператору підтримки...')
        self.tg.send_text(
            session.customer_id,
            f"{message}\n\nОчікуйте — оператор підключиться найближчим часом."
        )
        session.mode = 'pending'
        db.session.commit()

        admin_chat_id = os.getenv('ADMIN_CHAT_ID')
        if admin_chat_id:
            state       = session.get_state()
            product     = state.get('product', {})
            product_str = f"\nСценарій: {product['name']} — {product['price']} {product.get('currency','грн')}" if product else ''
            self.tg.send_buttons(
                admin_chat_id,
                f"🔔 Новий запит!\n\nПокупець: {session.customer_id}\nСесія: #{session.id}{product_str}\n\nПрийміть розмову:",
                [f'/take_{session.id}']
            )
        else:
            logger.warning('ADMIN_CHAT_ID не встановлено в .env')
        return None

    def _follow_edge(self, node: FlowNode, port_id: str):
        edge = FlowEdge.query.filter_by(source_node_id=node.id, port_id=port_id).first()
        if not edge:
            return None
        return FlowNode.query.get(edge.target_node_id)
