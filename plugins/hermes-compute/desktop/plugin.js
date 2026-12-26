// Target: Hermes Desktop 1.0.7. Its pluginRest and focusedSessionOwner share $focusedAgentOwner.
import { host, useValue, useQuery } from '@hermes/plugin-sdk'
import { createElement as h, useEffect, useLayoutEffect, useRef, useState } from 'react'

const id = 'hermes-compute'

const ownerKey = (owner) =>
  owner?.connectionId && owner.profile ? JSON.stringify([owner.connectionId, owner.profile]) : null
const current = () => ownerKey(host.state.focusedSessionOwner?.get())
const css = `
.hc-panel {
  --edge: var(--ui-stroke-secondary);
  --sub: var(--ui-text-secondary);
  --ink: var(--ui-text-primary);
  --blue: color-mix(in srgb, var(--ui-blue) 74%, var(--ink));
  --green: color-mix(in srgb, var(--ui-green) 75%, var(--ink));
  --wash: color-mix(in srgb, var(--ui-blue) 7%, transparent);
  --soft: color-mix(in srgb, var(--ink) 3%, transparent);
  container-type: inline-size;
  height: 100%;
  overflow: auto;
  color: var(--ink);
  font: inherit;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  line-height: 1.45;
  overflow-wrap: anywhere;
  user-select: text;
}
.hc-panel * {
  box-sizing: border-box;
}
.hc-panel :is(h2, h3, p, summary) {
  margin: 0;
}
.hc-panel :is(button, select) {
  font: inherit;
  cursor: pointer;
  min-height: 32px;
  padding: 5px 10px;
  border: 1px solid var(--edge);
  border-radius: 8px;
  color: inherit;
  background: var(--ui-bg-primary);
  font-weight: 550;
  min-width: 0;
  max-width: 100%;
}
.hc-panel button:disabled {
  opacity: 0.55;
  cursor: default;
}
.hc-panel :is(button, select, summary):focus-visible {
  outline: 2px solid var(--blue);
  outline-offset: 2px;
}
.hc-panel :is(button, select):hover:not(:disabled) {
  border-color: var(--blue);
}
.hc-panel button:hover:not(:disabled) {
  background: var(--wash);
}
/* Native popup rows need an opaque surface, even while the field is hovered. */
.hc-panel select,
.hc-panel select option {
  background-color: var(--ui-bg-elevated, var(--ui-bg-editor, Canvas));
  color: var(--ui-base, var(--ink));
  font: inherit;
  font-weight: 500;
}
.hc-panel select option:disabled {
  color: var(--sub);
}
.hc-panel button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
}
.hc-panel svg {
  flex: none;
}
.hc-panel .hc-body {
  padding: 14px;
  max-width: 980px;
  margin: auto;
}
.hc-panel h2 {
  font-size: 16px;
  line-height: 1.26;
  letter-spacing: -0.3px;
  font-weight: 640;
}
.hc-panel h3 {
  font-size: 14px;
  font-weight: 620;
}
.hc-row,
.hc-left,
.hc-badge {
  display: flex;
  align-items: center;
  gap: 7px;
}
.hc-row {
  justify-content: space-between;
  flex-wrap: wrap;
}
.hc-left {
  min-width: 0;
}
.hc-panel small,
.hc-sub {
  color: var(--sub);
  font-size: 12px;
}
.hc-invite { margin-top: 9px; }
.hc-invite .hc-meta { margin-top: 9px; }
.hc-invite select { width: 100%; margin-top: 8px; }
.hc-invite p { margin-block: 6px; }
.hc-invite button + button { margin-inline-start: 7px; }
.hc-panel .hc-title {
  margin: 18px 0 8px;
}
.hc-panel .hc-box {
  border: 1px solid var(--edge);
  border-radius: 12px;
  min-width: 0;
}
.hc-name {
  font-weight: 620;
  letter-spacing: -0.15px;
}
.hc-icon {
  color: var(--blue);
  display: flex;
}
.hc-badge {
  font-size: 11.5px;
  line-height: 1.45;
  font-weight: 560;
  padding: 3px 8px;
  border-radius: 20px;
  gap: 5px;
  color: var(--tone, var(--sub));
  background: color-mix(in srgb, currentColor 10%, transparent);
  width: fit-content;
}
.hc-badge:before {
  content: '';
  background: currentColor;
  border-radius: 50%;
  height: 6px;
  width: 6px;
  flex: none;
}
.hc-good {
  --tone: var(--green);
}
.hc-warn {
  --tone: var(--ui-status-warning);
}
.hc-accent {
  --tone: var(--blue);
}
.hc-map {
  display: grid;
  padding: 10px;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  gap: 8px;
}
.hc-machine {
  padding: 11px;
  background: var(--soft);
  border: 1px solid var(--edge);
  border-radius: 9px;
  min-width: 0;
}
.hc-machines {
  display: grid;
  gap: 8px;
  min-width: 0;
}
.hc-node-title {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.hc-node-title > div {
  min-width: 0;
}
.hc-panel .hc-loads {
  margin-top: 9px;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 13px;
}
.hc-meter {
  display: flex;
  justify-content: space-between;
  gap: 4px;
  align-items: baseline;
  color: var(--sub);
  font-size: 12px;
}
.hc-meter b {
  color: var(--ink);
  font-weight: 550;
}
.hc-track {
  background: color-mix(in srgb, var(--ink) 10%, transparent);
  border-radius: 3px;
  height: 4px;
  margin-top: 4px;
  overflow: hidden;
}
.hc-fill {
  height: 100%;
  background: var(--tone, var(--blue));
  border-radius: 3px;
}
.hc-facts {
  margin-top: 9px;
  color: var(--sub);
  font-size: 12px;
  display: flex;
  gap: 3px 12px;
  flex-wrap: wrap;
}
.hc-panel summary {
  cursor: pointer;
  font-size: 12px;
  color: var(--sub);
  padding: 4px 0;
}
.hc-panel summary:hover {
  color: var(--blue);
}
.hc-panel details {
  margin-top: 5px;
}
.hc-panel .hc-history > summary {
  font-size: 13px;
  font-weight: 600;
  padding: 10px 0;
  color: inherit;
  border-top: 1px solid var(--edge);
}
.hc-panel summary::marker {
  color: var(--blue);
}
.hc-panel .hc-note {
  padding: 9px 12px;
  color: var(--sub);
  font-size: 12px;
  border-top: 1px solid var(--edge);
}
.hc-inset {
  padding: 12px;
}
.hc-primary {
  color: var(--blue) !important;
  background: var(--wash) !important;
  border-color: color-mix(in srgb, var(--blue) 40%, var(--edge)) !important;
}
.hc-panel .hc-primary:hover:not(:disabled) {
  background: color-mix(in srgb, var(--blue) 16%, transparent) !important;
}
.hc-panel .hc-job {
  padding: 11px 12px;
}
.hc-job + .hc-job {
  border-top: 1px solid var(--edge);
}
.hc-job[open],
.hc-job:focus-within {
  background: var(--soft);
}
.hc-panel code {
  font:
    12px/1.5 ui-monospace,
    monospace;
  white-space: normal;
  overflow-wrap: anywhere;
}
.hc-panel .hc-meta {
  margin-top: 5px;
}
.hc-panel .hc-state {
  padding: 14px 0;
  font-size: 12px;
  color: var(--sub);
}
.hc-panel .hc-help {
  margin-top: 14px;
  padding-top: 7px;
  border-top: 1px solid var(--edge);
}
.hc-panel .hc-help p {
  margin: 5px 0;
}
.hc-panel .hc-server small {
  display: block;
}
.hc-panel .hc-heading {
  margin-bottom: 3px;
}
.hc-panel .hc-step {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 9px;
  flex-wrap: wrap;
}
.hc-panel .hc-step strong {
  font-weight: 600;
}
.hc-panel .hc-clock {
  font-size: 11.5px;
  color: var(--sub);
}
@container (min-width:550px) {
  .hc-map {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1.14fr);
    padding: 14px;
  }
  .hc-machine {
    padding: 14px;
  }
  .hc-panel .hc-body {
    padding: 19px;
  }
  .hc-panel h2 {
    font-size: 19px;
  }
  .hc-panel .hc-title {
    margin-top: 20px;
  }
}
@container (max-width:320px) {
  .hc-panel .hc-body {
    padding: 10px;
  }
  .hc-panel .hc-inset,
  .hc-panel .hc-machine {
    padding: 9px;
  }
  .hc-panel .hc-reload span {
    display: none;
  }
  .hc-panel .hc-map {
    padding: 8px;
  }
}
`
const paths = {
  pc: 'M3 4H21V17H3ZM12 17V21M7 21H17',
  server: 'M2 3H22V10H2ZM2 14H22V21H2ZM6 6.5H6.5M6 17.5H6.5M13 6.5H18M13 17.5H18',
  refresh: 'M20 5V11H14M20 11A8 8 0 1 0 19 16',
  network: 'M8 2H16V8H8ZM12 8V12M5 16V12H19V16M2 16H8V22H2ZM16 16H22V22H16Z'
}
const icon = (name, size = 18) =>
  h(
    'svg',
    {
      width: size,
      height: size,
      viewBox: '0 0 24 24',
      fill: 'none',
      stroke: 'currentColor',
      strokeWidth: 1.7,
      strokeLinecap: 'round',
      strokeLinejoin: 'round',
      'aria-hidden': true
    },
    h('path', { d: paths[name] })
  )
const badge = (text, tone = '') => h('span', { className: 'hc-badge ' + tone }, text)
const sub = (text) => h('p', { className: 'hc-sub' }, text)
const heading = (text, end) => h('div', { className: 'hc-row hc-title' }, h('h3', null, text), end)
const when = (t, parts = { hour: '2-digit', minute: '2-digit', second: '2-digit' }) =>
  new Date(t * 1000).toLocaleTimeString('ru-RU', parts)
const names = {
  'android-release': 'Сборка APK',
  analysis: 'Анализ текста · Hermes Agent',
  java: 'Компиляция Java',
  pycheck: 'Проверка Python',
  'py-test': 'Тесты Python'
}
const jobs = { ready: 'В очереди', running: 'В работе', blocked: 'Нужна проверка', done: 'Готово' }
const title = (name, op) => `${names[op] || 'Задание'} · ${name}`
const display = (node) => node.host || node.id
const gb = (n) => `${(n / 2 ** 30).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} ГиБ`
const format = (n) =>
  n < 1048576
    ? `${n.toLocaleString('ru-RU')} байт`
    : `${(n / 1048576).toLocaleString('ru-RU', { maximumFractionDigits: 1 })} МиБ`
const agentChecks = {
  detected: 'Hermes найден · Запуск не проверен',
  prepared: 'Hermes Agent · Проверка запуска пройдена',
  no_model: 'Hermes найден · Нужная модель сервера недоступна',
  unavailable: 'Hermes найден · Запуск сейчас недоступен',
  unverified: 'Hermes Agent · Нет подтверждения готовности'
}
function modelStatus(inventory) {
  const { names, state, running, approved, busy } = inventory
  if (running) return 'Модель выполняет поручение Compute'
  if (state === 'offline') return 'Сервер модели не отвечает'
  if (state === 'empty') return 'Сервер не сообщил о загруженных моделях'
  if (state !== 'online' || !names?.length) return 'Модель не удалось проверить'
  const suffix = [busy === true && 'Активность модели', !approved && 'Нет разрешения на передачу']
  return [names.join(', '), ...suffix].filter(Boolean).join(' · ')
}
function Meter({ name, value }) {
  const known = Number.isFinite(value)
  return h(
    'div',
    null,
    h('div', { className: 'hc-meter' }, name, h('b', null, known ? Math.round(value) + '%' : '—')),
    h(
      'div',
      { className: 'hc-track' },
      known &&
        h('div', {
          className: 'hc-fill ' + (value >= 80 ? 'hc-warn' : ''),
          style: { width: Math.min(value, 100) + '%' }
        })
    )
  )
}
function AddDevice({ pending, enrollments, nearby, lan, lanUnavailable, control, updating, refresh, searching }) {
  const [open, setOpen] = useState(false),
    [selected, select] = useState(''),
    [proof, confirm] = useState(null)
  const entries = [...pending, ...(enrollments || [])]
  const entry = entries.find((n) => n.id === selected) || entries[0]
  const staged = entry && !pending.includes(entry)
  const verified = entry && !staged && proof?.id === entry.id && proof?.previous === entry.revision
  const windows = verified && entry.os === 'windows'
  const consent = windows && (proof.consent || 'unsupported')
  const checked = verified && (!windows || consent === 'approved')
  const [heading, button] = checked
    ? ['Подтвердите подключение', 'Подтвердить подключение']
    : consent === 'waiting'
      ? ['Нужно согласие на компьютере', 'Проверить ответ Windows']
      : consent === 'denied'
        ? ['В подключении отказано', 'Проверить подключение']
        : consent === 'unsupported'
          ? ['Нужно обновить Worker', 'Проверить подключение']
          : staged
            ? ['Выберите подготовленный компьютер', 'Добавить и проверить']
            : entry
              ? ['Проверьте подключение', 'Проверить подключение']
              : ['Как подготовить компьютер', '']
  async function next() {
    if (!entry || updating) return
    if (!checked) {
      select(entry.id)
      confirm(null)
      // Never check an unrelated entry after refresh, or activate without a second click.
      const target = staged ? await control(entry, 'import-staged') : entry
      if (!target || target.id !== entry.id) return
      const result = await control(target, 'check')
      if (result) confirm({ ...result, previous: target.revision })
    } else {
      const completed = await control(proof, 'activate')
      confirm(null)
      if (completed) setOpen(false)
    }
  }
  return h(
    'div',
    { className: 'hc-invite' },
    h(
      'div',
      { className: 'hc-row' },
      h(
        'button',
        {
          className: 'hc-primary',
          type: 'button',
          'aria-expanded': open,
          disabled: updating,
          onClick: () => {
            setOpen(!open)
            confirm(null)
          }
        },
        open ? 'Закрыть' : 'Подключить компьютер'
      ),
      entries.length > 0 && badge(`Ожидают: ${entries.length}`, 'hc-accent')
    ),
    open &&
      h(
        'div',
        { className: 'hc-box hc-inset hc-meta' },
        h(
          'div',
          { className: 'hc-row' },
          h('strong', null, heading),
          entry && h('span', { className: 'hc-sub' }, checked ? '2 из 2' : '1 из 2')
        ),
        !entry
          ? h(
              'div',
              { className: 'hc-help' },
              h('strong', null, 'Доверенное подключение уже настроено'),
              sub('Обновите список, выберите компьютер, проверьте связь и подтвердите подключение. Файл регистрации не нужен.'),
              h('button', { type: 'button', disabled: updating || searching, onClick: refresh },
                searching ? 'Проверяю список…' : 'Найти подготовленные компьютеры'),
              h('div', { className: 'hc-meta' },
                h('strong', null, 'Компьютер ещё не подготовлен'),
                sub('На другом ПК запустите Hermes Compute Worker. Нажмите «Создать приглашение» и выберите адрес доверенной сети.'),
                sub('Владелец сервера открывает файл .hc-connect в мастере подключения Linux и сверяет код с экраном Worker. Затем обновите список.'),
                sub('Мастер не настраивает SSH-службу. Для входа нужны действующие права. Не передавайте приватную регистрацию.')
              ),
              !enrollments && sub('Сервер не вернул список. Проверьте связь с сервером.')
            )
          : h(
              'div',
              null,
              entries.length > 1 &&
                h(
                  'select',
                  {
                    'aria-label': 'Новый компьютер',
                    value: entry.id,
                    disabled: updating,
                    onChange: (e) => {
                      select(e.target.value)
                      confirm(null)
                    }
                  },
                  entries.map((n) =>
                    h('option', { key: n.id, value: n.id },
                      `${n.host} · ${n.id} · ${pending.includes(n) ? 'ожидает проверки' : 'новый'}`)
                  )
                ),
              h(
                'div',
                { className: 'hc-node-title hc-meta' },
                icon('pc', 19),
                h(
                  'div',
                  null,
                  h('strong', null, entry.host),
                  sub(entry.os === 'windows' ? 'Windows' : 'Linux')
                )
              ),
              windows && h('div', { className: 'hc-meta', role: 'status' },
                consent === 'unsupported'
                  ? sub('Обновите Worker через установщик Windows. Нужна версия с подтверждением подключения.')
                  : consent === 'denied'
                    ? sub('Windows отклонила запрос. Компьютер не подключён. Чтобы запросить согласие снова, нажмите «Проверить подключение».')
                    : consent === 'approved'
                      ? sub('Windows подтвердила запрос. Осталось подтвердить подключение здесь. Изначально доступно только наблюдение.')
                      : h('div', null,
                          h('strong', null, `Номер: ${proof.number} · Сервер: ${proof.server}`),
                          sub('На подключаемом ПК откройте Hermes Compute Worker → «Запрос подключения». Сверьте номер и сервер, дайте согласие, затем нажмите «Проверить ответ Windows». Запрос действует пять минут.')
                        )
              ),
              checked
                ? h(
                    'div',
                    { className: 'hc-meta' },
                    badge('Связь подтверждена', 'hc-good'),
                    sub('Сверьте название компьютера. Подключение не открывает доступ к файлам проекта.'),
                    h('details', null,
                      h('summary', null, 'Сведения о компьютере'),
                      sub(`Идентификатор: ${entry.id}`),
                      proof.route && sub(`Проверенный маршрут: ${routeLabel(proof.route)}`),
                      sub(proof.operations.length
                        ? `Возможности: ${proof.operations.map((op) => names[op] || op).join(', ')}`
                        : 'Пока доступен только просмотр состояния.')
                    )
                  )
                : windows ? null : staged
                  ? entry.source === 'trusted'
                    ? sub('Без файла регистрации. Сервер проверит Worker через уже настроенное доверенное подключение.')
                    : sub('Сервер добавит компьютер в список ожидания и проверит связь. Это ещё не подключение.')
                  : sub('Компьютер уже в списке ожидания. Проверьте связь перед подтверждением.'),
              h(
                'button',
                { type: 'button', className: 'hc-primary hc-meta', disabled: updating, onClick: next },
                updating ? 'Жду сервер…' : button
              ),
              checked &&
                h(
                  'button',
                  { type: 'button', className: 'hc-meta', disabled: updating, onClick: () => confirm(null) },
                  'Назад'
                )
            ),
        !checked && lanUnavailable && sub('Сервер не смог проверить локальную сеть.'),
        !checked && [['В локальной сети', lan], ['В сети Tailscale', nearby]].map(([label, items]) =>
          Array.isArray(items) && items.length > 0 && h(
            'div', { className: 'hc-meta', key: label },
            h('strong', null, label),
            sub('Нужна настройка SSH. Эти компьютеры пока не получают задания.'),
            items.map((n) => h('div', { key: n.host, className: 'hc-sub' },
              `${n.host} · ${n.os === 'windows' ? 'Windows' : 'Linux'}`))
          )
        )
      )
  )
}

const deviceBadges = {
  ready: ['В сети', 'hc-good'],
  limited: ['Ограничен', 'hc-warn'],
  busy: ['Занят', 'hc-warn'],
  reserved: ['Нужна сверка', 'hc-warn'],
  paused: ['На паузе', 'hc-warn'],
  offline: ['Нет связи', 'hc-warn'],
  unchecked: ['Не проверен', 'hc-warn'],
  stale: ['Нет свежих данных', 'hc-warn'],
  monitor: ['Только мониторинг', 'hc-accent'],
  inference: ['Только модель', 'hc-accent']
}

const linkFields = ['connect_ms', 'rtt_ms', 'upload_mbps', 'download_mbps', 'bytes_each', 'measured_at']
const validLink = (link) => typeof link?.route === 'string' && !!link.route.trim() &&
  linkFields.every((key) => Number.isSafeInteger(link[key]) && link[key] >= 0) &&
  Number.isFinite(new Date(link.measured_at * 1000).getTime())
const hasRevision = (node) => typeof node?.revision === 'string' && !!node.revision.trim()
const canCheckSpeed = (node, running) => !!node?.id && hasRevision(node) && !running &&
  (node.state == null || node.state === 'active') &&
  !['paused', 'pending', 'busy', 'reserved', 'inference', 'inference-only'].includes(node.status) &&
  !['inference', 'inference-only'].includes(node.mode)
const routeLabels = new Map([['lan', 'Локальная сеть'], ['cable', 'Кабель'], ['wifi', 'Wi-Fi'], ['tailscale', 'Tailscale']])
const routeLabel = (route) => routeLabels.get(route) || route

function LinkResult({ link }) {
  return h('div', { className: 'hc-meta' },
    sub(`Передача на компьютер: ${link.upload_mbps} Мбит/с`),
    sub(`Передача обратно: ${link.download_mbps} Мбит/с`),
    sub(`Задержка (RTT): ${link.rtt_ms || '<1'} мс · Маршрут: ${routeLabel(link.route)}`),
    sub(`Замер: ${new Date(link.measured_at * 1000).toLocaleString('ru-RU')}`)
  )
}

function JobPermissions({ node, control, updating, fresh }) {
  const types = [['compute', 'вычисления'], ['agent', 'анализ']]
  const allowed = types.filter(([key]) => typeof node.permissions?.[key] === 'boolean')
  if (!control || !node.revision || !allowed.length) return null
  const paused = node.status === 'paused'
  return h(
    'div', { className: 'hc-meta' },
    sub(paused ? 'Сначала возобновите работу компьютера.' : 'Пауза касается только новых заданий.'),
    allowed.map(([kind, label]) => {
      const enabled = node.permissions[kind]
      return h('div', { key: kind, className: 'hc-meta' },
        h('button', {
          type: 'button',
          disabled: paused || !fresh || updating,
          onClick: () => control(node, `${enabled ? 'pause' : 'resume'}-${kind}`)
        }, `${enabled ? 'Приостановить' : 'Возобновить'} ${label}`)
      )
    })
  )
}

function Machine({ node, server = false, running, control, updating, fresh, checkSpeed, speed }) {
  const stats = fresh ? node.metrics || {} : {}
  const inventory = fresh && node.model_inventory
  const model = fresh && !inventory && node.local_model
  const working = running || inventory?.running === true || model?.running === true
  const status = !fresh && ['ready', 'limited', 'busy'].includes(node.status) ? 'stale' : node.status
  const [label, tone] = server
    ? ['Сервер', 'hc-accent']
    : working
      ? ['В работе', 'hc-accent']
      : deviceBadges[status] || deviceBadges.unchecked
  const os = node.os === 'windows' ? 'Windows' : 'Linux'
  const link = !server && validLink(node.link) ? node.link : null
  const connectMs = link?.connect_ms ?? node.connect_ms
  const details = server ? 'Linux · диспетчер' : [os, routeLabel(node.route),
    node.id !== display(node) && node.id].filter(Boolean).join(' · ')
  return h(
    'article',
    { className: 'hc-machine' },
    h(
      'div',
      { className: 'hc-row' },
      h(
        'div',
        { className: 'hc-node-title' },
        h('span', { className: 'hc-icon' }, icon(server ? 'server' : 'pc', 20)),
        h('h3', null, display(node))
      ),
      badge(label, tone)
    ),
    inventory && sub(modelStatus(inventory)),
    model && sub(model.running ? 'Выполняет поручение Compute' : model.available ? model.name : 'Модель не подтверждена'),
    fresh && agentChecks[node.agent_check] && sub(agentChecks[node.agent_check]),
    running && sub(`Сейчас: ${title(running.recipe, running.operation)}`),
    (Number.isFinite(stats.cpu_pct) || Number.isFinite(stats.gpu_pct)) && h('div',
      { className: 'hc-loads' },
      h(Meter, { name: 'Процессор', value: stats.cpu_pct }),
      h(Meter, { name: 'Видеокарта', value: stats.gpu_pct })
    ),
    Number.isFinite(stats.ram_free) && sub(`Свободно ОЗУ: ${gb(stats.ram_free)}`),
    !server && !link && node.route && sub(routeLabel(node.route)),
    node.status === 'inference' &&
      sub('Compute не проверяет доступность модели на этом компьютере.'),
    !server && node.status === 'offline' && sub('Проверьте питание ПК и подключение к сети.'),
    link && h(LinkResult, { link }),
    speed?.text && h('p', { className: 'hc-sub hc-meta', role: 'status' }, speed.text),
    h(
      'details',
      null,
      h('summary', null, server ? 'О сервере' : 'Разрешения и подробности'),
      sub(details),
      !server && node.mode && sub(
        `Разрешения · Вычисления: ${['compute', 'hybrid', 'compute-agent'].includes(node.mode) ? 'да' : 'нет'} · ` +
        `Анализ: ${['agent', 'compute-agent'].includes(node.mode) ? 'да' : 'нет'}`
      ),
      !server && h(JobPermissions, { node, control, updating, fresh }),
      server ? sub('Сервер выбирает исполнителя, передаёт разрешённые файлы и принимает результат.')
        : node.operations?.length > 0 && sub(node.operations.map((x) => names[x] || x).join(' · ')),
      Number.isFinite(connectMs) && sub(`Подключение: ${connectMs} мс`),
      link && sub(`Объём теста в каждую сторону: ${format(link.bytes_each)}`),
      link?.variation && sub(`Разброс скорости: ${link.variation.spread_pct}% · Замеров: ${link.variation.samples}`),
      Number.isFinite(stats.disk_free) && sub(`На диске: ${gb(stats.disk_free)}`),
      (Number.isFinite(stats.cpu_c) || Number.isFinite(stats.gpu_c)) &&
        sub([
          ['CPU', stats.cpu_c],
          ['GPU', stats.gpu_c]
        ].filter(([, n]) => Number.isFinite(n)).map(([k, n]) => `${k} ${Math.round(n)} °C`).join(' · '))
    ),
    control &&
      node.revision &&
      h(
        'div',
        { className: 'hc-row hc-meta' },
        h(
          'button',
          {
            type: 'button',
            disabled: updating,
            title: 'Пауза касается только новых заданий',
            onClick: () => control(node, node.status === 'paused' ? 'resume' : 'pause')
          },
          node.status === 'paused' ? 'Возобновить' : 'Приостановить'
        ),
        (checkSpeed && (speed?.pending || canCheckSpeed(node, working))) && h('button', {
          type: 'button',
          disabled: updating,
          onClick: () => checkSpeed(node)
        }, speed?.pending ? 'Проверяю скорость…' : 'Проверить скорость')
      )
  )
}

function Job({ row, device, plan }) {
  const done = row.status === 'done' && row.clean === true,
    active = row.status === 'running',
    seconds = row.finished - row.started
  const duration =
    Number.isFinite(seconds) && seconds >= 0 ? `${Math.floor(seconds / 60)} мин ${seconds % 60} с` : null
  const detail = done
    ? row.operation === 'analysis'
      ? `${format(row.size)} · сервер сохранил ответ агента`
      : `${format(row.size)} · рабочие файлы удалены`
    : active
      ? 'Исполнитель обрабатывает задание.'
      : row.status === 'ready'
        ? row.reason === 'no_online_device'
          ? 'Нет связи с разрешёнными ПК. Задание остаётся в очереди.'
          : 'Диспетчер ждёт свободный ПК.'
        : 'Проверьте попытку перед повтором.'
  return h(
    'article',
    { className: 'hc-job' },
    h(
      'div',
      { className: 'hc-row' },
      h('strong', null, title(row.recipe, row.operation || plan?.operation)),
      badge(jobs[row.status] || row.status, done ? 'hc-good' : active ? 'hc-accent' : 'hc-warn')
    ),
    h(
      'p',
      { className: 'hc-meta hc-sub' },
      [
        device ? display(device) : row.device,
        duration,
        row.finished
          ? new Date(row.finished * 1000).toLocaleString('ru-RU', {
              day: 'numeric',
              month: 'short',
              hour: '2-digit',
              minute: '2-digit'
            })
          : row.started
            ? `Старт ${when(row.started)}`
            : null
      ]
        .filter(Boolean)
        .join(' · ')
    ),
    h('p', { className: 'hc-sub' }, detail),
    h(
      'details',
      null,
      h('summary', null, `Подробности · ${row.task_id}`),
      sub(`Задание: ${row.recipe}`),
      done && sub(`${row.size.toLocaleString('ru-RU')} байт`),
      done && row.sha256 && h('code', null, `SHA-256: ${row.sha256}`)
    )
  )
}
function Queue({ ctx, scope, speedChecks }) {
  const help = useRef(null)
  async function get(path) {
    if (current() !== scope) throw Error('owner')
    const data = await ctx.rest(path, { timeoutMs: 15000 })
    if (current() !== scope || !data) throw Error('queue')
    if (
      path === '/queue' &&
      (typeof data.watching !== 'boolean' || !Array.isArray(data.tasks) || !Array.isArray(data.recipes))
    )
      throw Error('queue')
    if (
      path === '/devices' &&
      (!data.server || !Array.isArray(data.devices) || !data.plans || !Number.isFinite(data.checked))
    )
      throw Error('inventory')
    return data
  }
  // The selected chat, not the window's default connection, owns ctx.rest.
  const missingLocalQueue = (error) =>
    JSON.parse(scope)[0] === 'local' && (error?.status === 404 || /\b404\b/.test(error?.message || ''))
  const queue = useQuery({
    queryKey: [id, scope, 'queue'],
    queryFn: () => get('/queue'),
    retry: (count, error) => count < 1 && !missingLocalQueue(error),
    retryDelay: 400,
    gcTime: 0,
    refetchInterval: (query) => missingLocalQueue(query.state.error) ? false : 10000,
    refetchOnWindowFocus: true
  })
  const devices = useQuery({
    queryKey: [id, scope, 'devices'],
    queryFn: () => get('/devices'),
    enabled: !!queue.data && !queue.isError,
    retry: false,
    gcTime: 0,
    refetchInterval: 45000,
    refetchOnWindowFocus: true,
    staleTime: 12000
  })
  const data = queue.isError ? null : queue.data,
    info = devices.isError ? null : devices.data
  const jobs = data?.tasks || [],
    nodes = info?.devices || [],
    running = jobs.filter((r) => r.status === 'running'),
    waiting = jobs.filter((r) => r.status === 'ready')
  const fresh = info && (ctx.snapshot || Date.now() / 1000 - info.checked < 65)
  const refresh = async () => {
    if (current() !== scope || ctx.snapshot) return
    const refreshed = await queue.refetch()
    if (current() === scope && refreshed.isSuccess) await devices.refetch()
  }
  const changing = useRef(false),
    [updating, setUpdating] = useState(false),
    [note, setNote] = useState(''),
    [speed, setSpeed] = useState(null)
  const canManage = info?.management === true && !ctx.snapshot
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const ownsSpeedCheck = () => mounted.current && current() === scope
  async function checkSpeed(node) {
    if (!canManage || !ownsSpeedCheck() || changing.current) return
    const target = nodes.find((entry) => entry.id === node.id && entry.revision === node.revision)
    if (!canCheckSpeed(target, running.some((row) => row.device === node.id))) return
    const { id, revision } = target
    if (speedChecks.has(scope)) {
      setSpeed({ id, text: 'Проверка скорости уже выполняется.' })
      return
    }
    speedChecks.add(scope)
    changing.current = true
    setUpdating(true)
    setSpeed({ id, pending: true })
    try {
      let reply
      try {
        reply = await ctx.rest('/device-link', { method: 'POST', body: { id, revision }, timeoutMs: 30000 })
      } catch {
        // A timeout may leave a saved result. Read the inventory, never repeat the POST.
      }
      if (!ownsSpeedCheck()) return
      const refreshed = await devices.refetch()
      if (!ownsSpeedCheck()) return
      const saved = refreshed.data?.devices.find((entry) => entry.id === id)
      if (reply?.id !== id || reply.revision !== revision || !validLink(reply) ||
          refreshed.isError || refreshed.data?.management !== true || saved?.revision !== reply.revision ||
          !validLink(saved.link) || saved.link.route !== reply.route ||
          !linkFields.every((key) => saved.link[key] === reply[key])) throw Error('speed not read back')
      setSpeed({ id, text: 'Скорость проверена.' })
    } catch {
      if (ownsSpeedCheck()) setSpeed({ id, text: 'Результат проверки скорости не подтверждён.' })
    } finally {
      speedChecks.delete(scope)
      changing.current = false
      if (mounted.current) {
        setUpdating(false)
        setSpeed((previous) => previous?.pending ? null : previous)
      }
    }
  }
  async function control(node, action) {
    if (!canManage || current() !== scope || changing.current || !node?.revision) return
    changing.current = true
    setUpdating(true)
    setNote('')
    try {
      const importing = action === 'import-staged'
      const body = { id: node.id, revision: node.revision }
      const result = await ctx.rest(importing ? '/device-import' : '/device-control', {
        method: 'POST',
        body: importing ? body : { ...body, action },
        timeoutMs: action === 'activate' ? 25000 : 15000
      })
      if (current() !== scope) return
      const roleChange = action.match(/^(pause|resume)-(compute|agent)$/)
      const expected = roleChange ? 'active' : {
        check: 'pending', activate: 'active', pause: 'paused', resume: 'active', 'import-staged': 'pending'
      }[action]
      if (
        result?.id !== node.id ||
        result.state !== expected ||
        !/^[a-f0-9]{32}$/.test(result.revision) ||
        (action === 'check' && (!Array.isArray(result.operations) ||
          (result.consent != null && result.consent !== 'unsupported' && (
            !['waiting', 'approved', 'denied'].includes(result.consent) ||
            !/^[a-f0-9]{8}$/.test(result.number) || !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$/.test(result.server)
          ))))
      )
        throw Error('invalid response')
      if (action !== 'check') {
        const refreshed = await devices.refetch()
        if (current() !== scope) return
        const entries = importing ? refreshed.data?.pending : refreshed.data?.devices
        const saved = entries?.find((entry) => entry.id === node.id)
        if (refreshed.isError || !refreshed.data?.management || !saved ||
            saved.revision !== result.revision ||
            (roleChange && saved.permissions?.[roleChange[2]] !== (roleChange[1] === 'resume')) ||
            (!importing && (saved.status === 'paused') !== (action === 'pause')))
          throw Error('updated device not confirmed')
        setNote(
          `${saved.host || node.id} · ` +
            {
              'pause-compute': 'Диспетчер не назначит новые вычисления.',
              'resume-compute': 'Компьютер снова принимает вычисления.',
              'pause-agent': 'Диспетчер не назначит новый анализ.',
              'resume-agent': 'Диспетчер снова может поручать анализ разрешённых файлов.',
              activate: 'Сервер добавил компьютер',
              'import-staged': 'Сервер добавил запись. Проверяю связь.',
              pause: 'Диспетчер не назначит новые задания. Текущие продолжатся.',
              resume: 'Компьютер снова участвует в выборе'
            }[action]
        )
      }
      return result
    } catch {
      if (current() === scope)
        setNote(action === 'import-staged'
          ? 'Импорт не подтверждён. Обновите список. Если записи нет, попросите владельца проверить подготовку.'
          : 'Сервер не подтвердил действие. Проверьте подключение и обновите список.')
    } finally {
      changing.current = false
      setUpdating(false)
    }
  }
  const progress = running.length
    ? `В работе: ${running.length} · В очереди: ${waiting.length}`
    : waiting.length
      ? `Ожидают запуска: ${waiting.length}`
      : 'Очередь пуста'
  return h(
    'section',
    { className: 'hc-panel', 'aria-label': 'Hermes Compute' },
    h('style', null, css),
    h(
      'div',
      { className: 'hc-body' },
      h(
        'div',
        { className: 'hc-row hc-heading' },
        h(
          'div',
          { className: 'hc-left' },
          h('span', { className: 'hc-icon' }, icon('network', 22)),
          h('h2', null, 'Распределение задач')
        ),
        h(
          'div',
          { className: 'hc-left' },
          h(
            'button',
            {
              type: 'button',
              'aria-label': 'Как пользоваться Compute?',
              title: 'Как пользоваться Compute?',
              onClick: () => {
                const el = help.current
                if (el) {
                  el.open = true
                  el.scrollIntoView?.({ block: 'nearest' })
                  el.querySelector('summary')?.focus({ preventScroll: true })
                }
              }
            },
            '?'
          ),
          !ctx.snapshot &&
            h(
              'button',
              {
                className: 'hc-reload',
                type: 'button',
                'aria-label': 'Обновить устройства и очередь',
                disabled: devices.isFetching || queue.isFetching,
                onClick: refresh
              },
              icon('refresh', 15),
              h('span', null, 'Обновить')
            )
        )
      ),
      !data
        ? h(
            'p',
            { className: 'hc-state', role: 'status' },
            missingLocalQueue(queue.error)
              ? 'В этом чате вы работаете на локальном подключении. Оно не предоставляет очередь Compute. В списке агентов найдите сервер с Compute и нажмите «Новый чат с этим агентом».'
              : queue.isError
                ? 'Это подключение не вернуло очередь. Проверьте связь или откройте чат на сервере с Hermes Compute.'
                : 'Загружаю очередь…'
          )
        : h(
            'div',
            null,
            h(
              'div',
              { className: 'hc-row hc-meta' },
              badge(
                data.watching ? 'Диспетчер активен' : 'Диспетчер остановлен',
                data.watching ? 'hc-good' : 'hc-warn'
              ),
              h('span', { className: 'hc-clock' }, progress)
            ),
            heading(
              'Устройства',
              info &&
                h(
                  'span',
                  { className: 'hc-clock' },
                  fresh ? `В списке: ${nodes.length}` : 'Данные устарели'
                )
            ),
            h(
              'div',
              { className: 'hc-box' },
              !info
                ? h(
                    'p',
                    { className: 'hc-inset', role: 'status' },
                    devices.isError
                      ? 'Не удалось проверить устройства. Очередь доступна отдельно.'
                      : 'Проверяю подключение к компьютерам…'
                  )
                : h(
                    'div',
                    null,
                    h(
                      'div',
                      { className: 'hc-map' },
                      h(Machine, { node: info.server, server: true, fresh }),
                      h(
                        'div',
                        { className: 'hc-machines' },
                        nodes.length
                          ? nodes.map((node) =>
                              h(Machine, {
                                key: node.id,
                                control: canManage ? control : null,
                                checkSpeed: canManage ? checkSpeed : null,
                                speed: speed?.id === node.id ? speed : null,
                                updating,
                                node,
                                fresh,
                                running: running.find((r) => r.device === node.id)
                              })
                            )
                          : sub(
                              info.pending?.length
                                ? 'Новый компьютер ожидает подтверждения. Завершите подключение ниже.'
                                : 'Нет подключённых компьютеров.'
                            )
                      )
                    ),
                    h(
                      'div',
                      { className: 'hc-note hc-row' },
                      h('span', null, 'Только разрешённые ПК'),
                      h('span', null, `${ctx.snapshot ? 'Снимок' : 'Проверка'} · ${when(info.checked)}`)
                    )
                  )
            ),
            canManage && h(AddDevice, { pending: info.pending || [], enrollments: info.enrollments, nearby: info.nearby, lan: info.lan, lanUnavailable: info.lan_unavailable, control, updating, refresh, searching: devices.isFetching }),
            canManage && note && h('p', { role: 'status', className: 'hc-meta hc-sub' }, note),
            h(
              'details',
              { className: 'hc-history' },
              h('summary', null, 'История заданий'),
              jobs.length
                ? h(
                    'div',
                    { className: 'hc-box' },
                    jobs.map((row) =>
                      h(Job, {
                        key: row.task_id,
                        row,
                        plan: info?.plans[row.recipe],
                        device: nodes.find((n) => n.id === row.device)
                      })
                    )
                  )
                : sub('Нет заданий.')
            ),
            h(
              'details',
              { className: 'hc-help', ref: help },
              h('summary', null, 'Как пользоваться Compute?'),
              sub('В «Устройствах» видно, какие компьютеры на связи. «Проверить скорость» запускает разовый замер; автоматически замеры не запускаются.'),
              sub('Дайте агенту задание в чате. Он выберет доступный компьютер с учётом разрешений и нагрузки.'),
              sub('Результаты доступны в «Истории заданий». Пауза запрещает новые задания, но не останавливает текущую работу.')
            )
          )
    )
  )
}
function Pane({ ctx, speedChecks }) {
  const scope = ownerKey(useValue(host.state.focusedSessionOwner || host.state.profile))
  return scope
    ? h(Queue, { ctx, scope, speedChecks, key: scope })
    : h(
        'p',
        { style: { color: 'var(--ui-text-secondary)', padding: 14 } },
        'Выберите чат с доступным подключением.'
      )
}
export default {
  id,
  name: 'Hermes Compute',
  defaultEnabled: false,
  register(ctx) {
    // Keep an in-flight check locked even if the focused owner's pane remounts.
    const speedChecks = new Set()
    ctx.register({
      id: 'queue',
      title: 'Compute',
      area: 'panes',
      data: { placement: 'right', width: '420px' },
      render: () => h(Pane, { ctx, speedChecks })
    })
  }
}
