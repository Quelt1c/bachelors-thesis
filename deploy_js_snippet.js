// ─────────────────────────────────────
// DEPLOY — нова версія з SocialConnections
// ─────────────────────────────────────

let selectedConnectionId = null;

async function openDeploy() {
  selectedConnectionId = null;
  document.getElementById('btn-confirm-deploy').disabled = true;
  document.getElementById('btn-confirm-deploy').style.opacity = '0.5';
  document.getElementById('deploy-modal').classList.add('active');
  await loadConnections();
}

function closeDeploy() {
  document.getElementById('deploy-modal').classList.remove('active');
  selectedConnectionId = null;
}

async function loadConnections() {
  const list = document.getElementById('connections-list');
  const noConn = document.getElementById('no-connections');

  list.innerHTML = '<div style="text-align:center;padding:20px;color:var(--text2);font-size:13px;">Завантаження...</div>';
  noConn.style.display = 'none';

  try {
    const resp = await fetch('/auth/connections');
    const data = await resp.json();

    if (!data.ok || !data.data.length) {
      list.style.display = 'none';
      noConn.style.display = 'block';
      return;
    }

    list.style.display = 'block';
    noConn.style.display = 'none';

    const platformIcons = {
      telegram_bot: '✈️',
      facebook:     '📘',
      instagram:    '📸',
    };
    const platformNames = {
      telegram_bot: 'Telegram',
      facebook:     'Facebook Page',
      instagram:    'Instagram',
    };

    list.innerHTML = `
      <div style="font-size:10px;font-weight:700;letter-spacing:1px;text-transform:uppercase;color:var(--text2);margin-bottom:10px;">
        Підключені акаунти
      </div>
      ${data.data.map(conn => `
        <div class="platform-card" id="conn-card-${conn.id}"
          onclick="selectConnection(${conn.id})"
          style="display:flex;flex-direction:row;align-items:center;gap:12px;padding:12px 14px;margin-bottom:8px;">
          <span style="font-size:22px;">${platformIcons[conn.platform] || '🔌'}</span>
          <div style="flex:1;">
            <div style="font-size:13px;font-weight:700;">${conn.display_name}</div>
            <div style="font-size:10px;color:var(--text2);">${platformNames[conn.platform] || conn.platform}</div>
          </div>
          <div id="conn-check-${conn.id}" style="font-size:18px;opacity:0;">✅</div>
        </div>
      `).join('')}
      <button class="btn btn-ghost" style="width:100%;margin-top:6px;font-size:11px;"
        onclick="openAddConnection()">+ Підключити ще один акаунт</button>
    `;

  } catch (e) {
    list.innerHTML = '<div style="color:var(--accent2);font-size:12px;text-align:center;padding:16px;">Помилка завантаження. Перевірте авторизацію.</div>';
  }
}

function selectConnection(id) {
  // Знімаємо попередній вибір
  document.querySelectorAll('.platform-card[id^="conn-card-"]').forEach(el => {
    el.classList.remove('selected');
  });
  document.querySelectorAll('[id^="conn-check-"]').forEach(el => {
    el.style.opacity = '0';
  });

  // Встановлюємо новий
  selectedConnectionId = id;
  const card  = document.getElementById('conn-card-' + id);
  const check = document.getElementById('conn-check-' + id);
  if (card)  card.classList.add('selected');
  if (check) check.style.opacity = '1';

  const btn = document.getElementById('btn-confirm-deploy');
  btn.disabled     = false;
  btn.style.opacity = '1';
}

function openAddConnection() {
  closeDeploy();
  // Можна відкрити модалку вибору платформи для підключення
  showAddPlatformMenu();
}

function showAddPlatformMenu() {
  // Простий вибір платформи
  const platform = prompt('Яку платформу підключити?\n1 - Telegram бот\n2 - Facebook Page\n3 - Instagram\n\nВведіть номер:');
  if (platform === '1') connectTelegram();
  else if (platform === '2') window.location.href = '/auth/facebook';
  else if (platform === '3') window.location.href = '/auth/instagram';
}

async function confirmDeploy() {
  if (!selectedConnectionId) {
    showToast('Оберіть акаунт для деплою', 'error');
    return;
  }
  if (!window.currentTemplateId) {
    showToast('Спочатку збережіть шаблон', 'error');
    return;
  }

  const btn = document.getElementById('btn-confirm-deploy');
  btn.textContent = 'Деплоїмо...';
  btn.disabled    = true;

  try {
    const resp = await fetch('/api/deploy', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({
        template_id:   window.currentTemplateId,
        connection_id: selectedConnectionId,
      }),
    });
    const data = await resp.json();

    if (data.ok) {
      closeDeploy();
      showToast(`✓ Задеплоєно: ${data.data.display_name}`, 'success');
    } else {
      showToast(data.error || 'Помилка деплою', 'error');
    }
  } catch (e) {
    showToast('Сервер недоступний', 'error');
  } finally {
    btn.textContent  = '✓ Задеплоїти';
    btn.disabled     = false;
    btn.style.opacity = '1';
  }
}

// ── Telegram підключення ──────────────────────────────────────────────────

function connectTelegram() {
  document.getElementById('tg-connect-modal').classList.add('active');
  document.getElementById('tg-token-input').value = '';
  document.getElementById('tg-token-error').style.display = 'none';
}

function closeTgConnect() {
  document.getElementById('tg-connect-modal').classList.remove('active');
}

async function submitTelegramToken() {
  const token = document.getElementById('tg-token-input').value.trim();
  const errEl = document.getElementById('tg-token-error');
  const btn   = document.getElementById('btn-tg-connect');

  if (!token) {
    errEl.textContent    = 'Введіть токен';
    errEl.style.display  = 'block';
    return;
  }

  btn.textContent  = 'Перевірка...';
  btn.disabled     = true;
  errEl.style.display = 'none';

  try {
    const resp = await fetch('/auth/telegram-bot/connect', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ token }),
    });
    const data = await resp.json();

    if (data.ok) {
      closeTgConnect();
      showToast(`✓ Бот ${data.data.display_name} підключено!`, 'success');
      // Якщо була відкрита модалка деплою — оновлюємо список
      if (document.getElementById('deploy-modal').classList.contains('active')) {
        await loadConnections();
      }
    } else {
      errEl.textContent   = data.error || 'Помилка';
      errEl.style.display = 'block';
    }
  } catch (e) {
    errEl.textContent   = 'Сервер недоступний';
    errEl.style.display = 'block';
  } finally {
    btn.textContent = 'Підключити';
    btn.disabled    = false;
  }
}

// ── Перевірка URL параметрів після OAuth redirect ───────────────────────────
(function checkOAuthRedirect() {
  const params = new URLSearchParams(window.location.search);

  // Facebook Pages вибір
  if (params.get('fb_select') === '1') {
    openFbPageSelector();
    history.replaceState({}, '', '/');
  }

  // Instagram вибір
  if (params.get('ig_select') === '1') {
    openIgAccountSelector();
    history.replaceState({}, '', '/');
  }

  if (params.get('error')) {
    showToast('Помилка підключення: ' + params.get('error'), 'error');
    history.replaceState({}, '', '/');
  }
})();

async function openFbPageSelector() {
  const resp  = await fetch('/auth/connections');
  // Показуємо модалку деплою з оновленим списком
  openDeploy();
}

async function openIgAccountSelector() {
  openDeploy();
}
