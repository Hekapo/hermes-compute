// Run with Node 26 and the matching Hermes Desktop dependency directory.
import { createRequire } from 'node:module'
import { readFileSync, existsSync } from 'node:fs'
import assert from 'node:assert/strict'
const require = createRequire(process.argv[2] + '/package.json')
const { JSDOM } = require('jsdom')
const dom = new JSDOM('<div id="root"></div>', { url: 'https://test.invalid/' })
Object.assign(globalThis, {
  window: dom.window,
  document: dom.window.document,
  HTMLElement: dom.window.HTMLElement
})
const React = require('react'),
  { createRoot } = require('react-dom/client'),
  { QueryClient, QueryClientProvider, useQuery } = require('@tanstack/react-query')
const source = new URL('../../plugins/hermes-compute/desktop/plugin.js', import.meta.url)
assert.ok(existsSync(source), 'missing pane')
const code = require('esbuild').transformSync(readFileSync(source, 'utf8'), {
  format: 'cjs',
  target: 'es2022'
}).code
let owner = { connectionId: 'remote', profile: 'default' }
const ownerListeners = new Set(), savedListeners = new Set()
const atom = {
  get: () => owner,
  listen(fn) {
    ownerListeners.add(fn)
    return () => ownerListeners.delete(fn)
  }
}
function focusOwner(value) {
  owner = value
  for (const listener of [...ownerListeners]) listener(value)
}
let storedSession = null
const savedChat = {
  get: () => storedSession,
  listen(fn) {
    savedListeners.add(fn)
    return () => savedListeners.delete(fn)
  }
}
function focusSavedChat(value) {
  storedSession = value
  for (const listener of [...savedListeners]) listener(value)
}
const state = { focusedSessionOwner: atom, focusedStoredSessionId: savedChat,
  focusedSessionId: { get: () => 'runtime-not-stored' } }
const sdk = { host: { state }, useValue: (a) => React.useSyncExternalStore(a.listen || (() => () => {}), a.get), useQuery }
const module = { exports: {} }
new Function('module', 'exports', 'require', code)(module, module.exports, (k) =>
  k === '@hermes/plugin-sdk' ? sdk : require(k)
)
const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
let pane
const calls = []
const link = { route: 'lan', connect_ms: 17, rtt_ms: 3, upload_mbps: 80, download_mbps: 95,
  bytes_each: 524288, measured_at: 1700000000, variation: {samples: 3, spread_pct: 15} }
let rows = [],
  inventory = {
    checked: Math.floor(Date.now() / 1000),
    server: { host: 'lab-controller', metrics: { cpu_pct: 0, gpu_pct: 3 } },
    devices: [
      {
        id: 'pc',
        host: 'Test station',
        local_model: { name: 'qwen-test', available: true, running: false },
        os: 'windows',
        status: 'ready',
        operations: ['java'],
        route: 'lan',
        link,
        metrics: { cpu_pct: 11, gpu_pct: 28, cpu_c: 45, ram_free: 2 ** 30, disk_free: 3 * 2 ** 30 },
        logs: ['internal device log']
      }
    ],
    plans: {
      hello: {
        operation: 'java',
        files: 1,
        selected: 'pc',
        assignment: 'pc',
        reasons: {},
        pinned: true,
        existing: null
      }
    }
  }
let recipes = ['hello']
const controller = []
let windowsDecision = null
const invite = { id: 'portable', host: 'Travel laptop', os: 'linux', route: 'wifi', revision: 'a'.repeat(32) }
const imports = []
let mismatchReadback = false
const linkRevision = '6'.repeat(32)
let sendLink
const ctx = {
  register: (p) => {
    if (p.area === 'panes') pane = p
  },
  rest: async (path, o) => {
    calls.push(path)
    if (path === '/devices') return owner?.connectionId === 'other'
      ? { ...inventory, server: { ...inventory.server, host: 'Other test server' } } : inventory
    if (path === '/device-link') {
      assert.deepEqual(o, { method: 'POST', body: { id: 'portable', revision: linkRevision }, timeoutMs: 30000 })
      return sendLink()
    }
    if (path === '/device-import') {
      assert.equal(o.method, 'POST')
      assert.deepEqual(o.body, { id: 'portable', revision: invite.revision })
      imports.push(o.body)
      const pending = { ...invite, revision: 'f'.repeat(32) }
      inventory = { ...inventory, enrollments: [], pending: [pending] }
      return { id: invite.id, state: 'pending', revision: pending.revision }
    }
    if (path === '/device-control') {
      assert.equal(o.method, 'POST')
      assert.deepEqual(Object.keys(o.body).sort(), ['action', 'id', 'revision'])
      controller.push(o.body)
      const { id, action, revision } = o.body
      assert.equal(o.timeoutMs, action === 'activate' ? 25000 : 15000)
      assert.equal(id, 'portable')
      const ops = ['pycheck']
      if (action === 'check') {
        assert.equal(revision, 'f'.repeat(32))
        if (windowsDecision) return { id, state: 'pending', revision: 'b'.repeat(32), route: 'cable',
          operations: [], consent: windowsDecision, number: 'cab012ab', server: 'lab' }
        return { id, state: 'pending', revision: 'b'.repeat(32), route: 'cable', operations: ops }
      }
      if (action === 'activate') {
        assert.equal(revision, 'b'.repeat(32))
        inventory = {
          ...inventory,
          pending: [],
          devices: [
            ...inventory.devices,
            { ...invite, revision: 'c'.repeat(32), operations: ops, metrics: {}, status: 'ready' }
          ]
        }
        return { id, state: 'active', revision: 'c'.repeat(32) }
      }
      const match = action.match(/^(pause|resume)-(compute|agent)$/)
      if (match) {
        const node = inventory.devices.find((x) => x.id === id)
        assert.equal(revision, node.revision)
        const [, verb, kind] = match
        assert.equal(node.permissions[kind], verb === 'pause')
        const permissions = { ...node.permissions, [kind]: verb === 'resume' }
        const mode = permissions.compute ? (permissions.agent ? 'compute-agent' : 'compute')
          : permissions.agent ? 'agent' : 'monitor'
        const next = String(controller.length).padStart(32, '0')
        inventory = { ...inventory, devices: inventory.devices.map((x) => x.id === id
          ? { ...x, permissions, mode, revision: next } : x) }
        return { id, revision: next, state: 'active' }
      }
      assert.ok(['pause', 'resume'].includes(action))
      assert.equal(revision, (action === 'pause' ? 'c' : 'd').repeat(32))
      const paused = action === 'pause'
      const revision2 = (paused ? 'd' : 'e').repeat(32)
      inventory = {
        ...inventory,
        devices: inventory.devices.map((node) =>
          node.id !== id ? node : { ...node, status: paused ? 'paused' : 'ready', revision: revision2 }
        )
      }
      return { id, state: paused ? 'paused' : 'active', revision: mismatchReadback ? '0'.repeat(32) : revision2 }
    }
    assert.equal(path, '/queue')
    return { watching: true, recipes, tasks: rows }
  }
}
module.exports.default.register(ctx)
assert.equal(pane.data.placement, 'right')
const root = createRoot(document.querySelector('#root'))
function render() {
  root.render(React.createElement(QueryClientProvider, { client }, pane.render()))
}
async function wait(fn) {
  for (let i = 0; i < 80; i++) {
    if (fn()) return
    await new Promise((r) => setTimeout(r, 15))
  }
  throw Error(document.querySelector('.hc-body')?.textContent || document.body.textContent)
}
function assertSimplePane() {
  assert.ok(document.querySelector('.hc-panel'))
  assert.ok(!document.querySelector('.hc-chat-access, .hc-manual, .hc-placement'), 'no chat grants or manual forms')
  assert.doesNotMatch(document.querySelector('.hc-body').textContent,
    /Доступ этого чата|Проекты и ручной запуск|План запуска|Ручной выбор исполнителя|Подходит для задания/)
  assert.ok(!document.querySelector('select[aria-label="Исполнитель проекта"], select[aria-label="Выберите задание"]'))
  assert.ok(![...document.querySelectorAll('button')].some((el) => el.textContent === 'В очередь'))
  assert.deepEqual(calls.filter((path) => ['/chat-access', '/chat-permission', '/project-assignment', '/submit'].includes(path)), [])
}
render()
await wait(() => document.querySelector('.hc-machines .hc-machine'))
assertSimplePane()
const history = () => document.querySelector('.hc-history')
assert.equal(history()?.open, false, 'history is closed by default')
assert.match(document.body.textContent, /Нет заданий/)
assert.match(document.body.textContent, /Устройства/)
assert.match(document.body.textContent, /Test station/)
assert.equal(document.querySelector('.hc-machines .hc-machine h3').textContent, 'Test station')
assert.ok([...document.querySelectorAll('.hc-machine h3')].some(h => h.textContent === 'lab-controller'))
assert.ok(document.body.textContent.includes('0%'))
assert.ok(calls.includes('/devices'))
const cards = () => [...document.querySelectorAll('.hc-machines .hc-machine')]
const deviceDetails = cards()[0].querySelector('details')
assert.equal(deviceDetails.open, false)
const summary = cards()[0].cloneNode(true)
summary.querySelector('details').remove()
assert.match(summary.textContent, /11%.*28%.*Свободно ОЗУ: 1 ГиБ/)
assert.match(summary.textContent, /qwen-test/)
assert.match(deviceDetails.textContent, /Windows.*Локальная сеть.*На диске.*45 °C/)
assert.doesNotMatch(cards()[0].textContent, /internal device log/)
assert.match(cards()[0].textContent, /Передача на компьютер: 80 Мбит\/с/, 'render the saved result even in read-only inventory')
assert.doesNotMatch(cards()[0].textContent, /Проверить скорость/)
const guide = document.querySelector('details.hc-help')
assert.match(guide.textContent, /задание в чате/)
const badges = () => cards().map((node) => node.querySelector('.hc-badge').textContent)
const original = inventory
recipes = ['hello', 'laptop-check']
inventory = {
  ...original,
  management: true,
  devices: [...original.devices, { ...original.devices[0], id: 'laptop', host: 'Test laptop', operations: ['pycheck'],
    link: { ...link, upload_mbps: '80' } }],
  plans: {
    hello: { ...original.plans.hello, reasons: { laptop: ['not_assigned'] },
      placement: { device: 'auto', devices: ['pc'], revision: '1'.repeat(32) } },
    'laptop-check': { operation: 'pycheck', files: 1, selected: 'laptop', reasons: { pc: ['not_assigned'] },
      placement: { device: 'auto', devices: ['laptop'], revision: '2'.repeat(32) } }
  }
}
await client.refetchQueries()
await wait(() => cards().length === 2)
inventory.devices[0] = { ...inventory.devices[0], local_model: { name: 'qwen-test', available: true, running: true } }
await client.refetchQueries()
await wait(() => cards()[0].textContent.includes('Выполняет поручение'))
assert.doesNotMatch(cards()[0].textContent, /Проверить скорость/)
inventory = { ...inventory, devices: [original.devices[0], inventory.devices[1]] }
await client.refetchQueries()
await wait(() => !cards()[0].textContent.includes('Выполняет поручение'))
assert.deepEqual(badges(), ['В сети', 'В сети'])
assert.doesNotMatch(cards()[1].textContent, /Замер:/, 'do not render malformed persisted metrics')
assertSimplePane()
assert.match(document.body.textContent, /В списке: 2/)
const observedInventory = inventory
const observed = { names: ['changed-model'], approved: false, state: 'online', running: false, busy: null }
const changeProbe = async (probe) => {
  inventory = { ...observedInventory, devices: [{ ...observedInventory.devices[0], ...probe }, observedInventory.devices[1]] }
  await client.refetchQueries()
}
await changeProbe({ model_inventory: observed, agent_check: 'detected' })
await wait(() => cards()[0].textContent.includes('changed-model'))
assert.match(cards()[0].textContent, /нет разрешения/i)
assert.match(cards()[0].textContent, /Hermes найден/)
assert.doesNotMatch(cards()[0].textContent, /qwen-test|Готов к запуску|Свободен/)
await changeProbe({ model_inventory: { ...observed, approved: true, busy: true }, agent_check: 'prepared' })
await wait(() => cards()[0].textContent.includes('Активность модели'))
assert.match(cards()[0].textContent, /Hermes Agent · Проверка запуска пройдена/)
await changeProbe({ model_inventory: { ...observed, state: 'offline', names: [] }, agent_check: 'unverified' })
await wait(() => cards()[0].textContent.includes('Сервер модели не отвечает'))
assert.doesNotMatch(cards()[0].textContent, /qwen-test|changed-model|Проверка запуска пройдена/)
inventory = observedInventory
inventory = {
  ...inventory,
  devices: inventory.devices.map((node) => node.id === 'laptop'
    ? { ...node, mode: 'agent', operations: ['analysis'] } : node),
  plans: { ...inventory.plans, 'laptop-check': { ...inventory.plans['laptop-check'], operation: 'analysis',
    reasons: { pc: ['agent_not_allowed'] } } }
}
await client.refetchQueries()
await wait(() => cards()[1].textContent.includes('Анализ: да'))
assert.doesNotMatch(cards()[1].textContent, /Вычисления и Hermes Agent|Только Hermes Agent|Проверка запуска пройдена/)
assert.match(cards()[1].textContent, /Вычисления: нет · Анализ: да/)
assertSimplePane()
assert.match(document.body.textContent, /Анализ текста/)
recipes = ['hello']
inventory = original
await client.refetchQueries()
await wait(() => cards().length === 1)
const first = owner
rows = [{ recipe: 'hello', task_id: 't_01234567', status: 'ready', reason: 'no_online_device' }]
await client.refetchQueries()
await wait(() => document.querySelector('.hc-job'))
assert.match(document.querySelector('.hc-job').textContent, /Нет связи с разрешёнными ПК/)
rows = [{ recipe: 'hello', task_id: 't_01234567', status: 'blocked' }]
await client.refetchQueries()
await wait(() => document.querySelector('.hc-job')?.textContent.includes('Нужна проверка'))
assert.doesNotMatch(document.querySelector('.hc-job').textContent, /Нет связи с разрешёнными ПК/)
rows = [
  {
    recipe: 'hello',
    task_id: 't_01234567',
    status: 'done',
    device: 'pc',
    operation: 'java',
    size: 717,
    sha256: 'c'.repeat(64),
    clean: true
  }
]
inventory = { ...inventory, plans: { hello: { ...inventory.plans.hello, existing: 't_01234567' } } }
await client.refetchQueries()
await wait(() => history().querySelector('.hc-job'))
assertSimplePane()
history().querySelector('summary').click()
history().querySelector('.hc-job summary').click()
await wait(() => history().open && history().querySelector('details[open]')?.textContent.includes('SHA-256'))
assert.ok(history().textContent.includes('c'.repeat(64)))
history().querySelector('summary').click()
assertSimplePane()
rows = []
inventory = {
  ...inventory,
  devices: [{ ...inventory.devices[0], status: 'offline', metrics: {} }],
  plans: {
    hello: { operation: 'java', files: 1, pinned: true, selected: null, reasons: { pc: ['unavailable'] } }
  }
}
await client.refetchQueries()
await wait(() => document.body.textContent.includes('Нет связи'))
assert.deepEqual(badges(), ['Нет связи'])
inventory = { ...inventory, devices: [{ ...inventory.devices[0], status: 'unchecked' }] }
await client.refetchQueries()
await wait(() => badges()[0] === 'Не проверен')
assert.doesNotMatch(cards()[0].textContent, /Нет связи|Проверьте питание/)
assertSimplePane()
inventory = { ...inventory, devices: [] }
await client.refetchQueries()
await wait(() => document.body.textContent.includes('Нет подключённых'))
assertSimplePane()
inventory = {
  ...inventory,
  devices: [
    {
      id: 'pc',
      host: 'Test station',
      os: 'windows',
      status: 'limited',
      metrics: { gpu_pct: 95 },
      route: 'lan',
      operations: ['java']
    }
  ],
  plans: {
    hello: { operation: 'java', files: 1, pinned: true, selected: null, reasons: { pc: ['gpu_high'] } }
  }
}
await client.refetchQueries()
await wait(() => badges()[0] === 'Ограничен')
assert.deepEqual(badges(), ['Ограничен'])
rows = [{ recipe: 'hello', task_id: 't_01234567', device: 'pc', status: 'running' }]
await client.refetchQueries()
await wait(() => document.body.textContent.includes('В работе: 1'))
assert.match(cards()[0].textContent, /Сейчас: .*hello/)
assertSimplePane()
const find = (label) => Array.from(document.querySelectorAll('button')).find((b) => b.textContent === label)
assert.ok(!find('Подключить компьютер'), 'disabled by default')
assert.ok(!document.querySelector('select[aria-label="Исполнитель проекта"]'))
rows = []
inventory = {
  ...inventory,
  devices: [{ ...inventory.devices[0], mode: 'monitor', status: 'monitor', operations: [] }],
  plans: {
    hello: { operation: 'java', files: 1, selected: null, reasons: { pc: ['profile_compute_disabled'] } }
  }
}
await client.refetchQueries()
await new Promise((r) => setTimeout(r, 45))
assert.match(document.body.textContent, /Только мониторинг/)
assertSimplePane()
inventory = {
  ...inventory,
  devices: [{ ...inventory.devices[0], mode: 'inference', status: 'inference', metrics: {} }]
}
await client.refetchQueries()
await new Promise((r) => setTimeout(r, 45))
assert.match(document.body.textContent, /Только модель/)
assertSimplePane()
recipes = []
inventory = { ...inventory, devices: [], management: true, pending: [], enrollments: [],
  nearby: [{ host: 'linux-remote', os: 'linux' }], lan: [{ host: 'office', os: 'windows' }] }
await client.refetchQueries()
await new Promise((r) => setTimeout(r, 50))
assert.ok(find('Подключить компьютер'), 'no registration wizard')
find('Подключить компьютер').click()
await wait(() => document.body.textContent.includes('Найти подготовленные компьютеры'))
const wizard = () => document.querySelector('.hc-invite')
assert.match(wizard().textContent, /Доверенное подключение уже настроено.*Найти подготовленные компьютеры/)
assert.match(wizard().textContent, /Компьютер ещё не подготовлен.*запустите Hermes Compute Worker.*Мастер не настраивает SSH/)
assert.match(wizard().textContent, /Создать приглашение.*hc-connect.*код/)
assert.doesNotMatch(document.body.textContent, /fleet\.py|FLEET\.md|пароли в чат/)
assert.ok(!document.querySelector('input[type="file"], textarea'))
assert.match(document.body.textContent, /linux-remote · Linux/)
assert.match(document.body.textContent, /В локальной сети/)
assert.match(document.body.textContent, /office · Windows/)
assert.match(document.body.textContent, /Нужна настройка SSH/)
assert.ok(!find('Добавить и проверить'), 'unverified peers cannot be enrolled')
// Local Windows approval and the server's final click are different actions.
const beforeWindows = inventory
inventory = { ...inventory, pending: [{ ...invite, os: 'windows', revision: 'f'.repeat(32) }] }
await client.refetchQueries()
await wait(() => find('Проверить подключение'))
windowsDecision = 'waiting'
find('Проверить подключение').click()
await wait(() => document.body.textContent.includes('cab012ab'))
assert.ok(!find('Подтвердить подключение'))
assert.match(document.body.textContent, /Запрос подключения/)
assert.match(wizard().textContent, /Нужно согласие на компьютере/)
windowsDecision = 'denied'
find('Проверить ответ Windows').click()
await wait(() => document.body.textContent.includes('Windows отклонила запрос'))
assert.ok(!find('Подтвердить подключение'))
assert.match(wizard().textContent, /В подключении отказано/)
assert.doesNotMatch(wizard().textContent, /Нужно согласие на компьютере/)
windowsDecision = 'unsupported'
find('Проверить подключение').click()
await wait(() => document.body.textContent.includes('Обновите Worker'))
assert.ok(!find('Подтвердить подключение'))
windowsDecision = 'approved'
find('Проверить подключение').click()
await wait(() => find('Подтвердить подключение'))
assert.match(document.body.textContent, /Windows подтвердила/)
assert.equal(controller.length, 4)
assert.ok(controller.every(x => x.action === 'check'))
find('Назад').click()
controller.length = 0
windowsDecision = null
inventory = beforeWindows
await client.refetchQueries()
await wait(() => find('Найти подготовленные компьютеры'))
inventory = { ...inventory, enrollments: [{ ...invite, source: 'trusted' }] }
find('Найти подготовленные компьютеры').click()
await wait(() => find('Добавить и проверить'))
assert.match(document.body.textContent, /Без файла регистрации/)
assert.equal(imports.length, 0, 'discovery must never enroll')
assert.equal(controller.length, 0, 'discovery must never connect')
owner = { connectionId: 'different', profile: 'default' }
find('Добавить и проверить').click()
assert.equal(imports.length, 0)
owner = first
find('Добавить и проверить').click()
find('Добавить и проверить').click()
await wait(() => find('Подтвердить подключение'))
assert.equal(imports.length, 1)
assert.equal(controller.length, 1, 'a successful check must not activate')
assert.match(document.body.textContent, /Travel laptop/)
assert.match(document.body.textContent, /Проверенный маршрут: Кабель/)
assert.match(wizard().textContent, /Подключение не открывает доступ к файлам проекта/)
assert.doesNotMatch(document.body.textContent, /Зарегистрируйте ПК на сервере|Выберите проект и нажмите/)
assert.match(document.body.textContent, /ожидает подтверждения/)
find('Назад').click()
await wait(() => find('Проверить подключение'))
owner = { connectionId: 'different', profile: 'default' }
find('Проверить подключение').click()
assert.equal(controller.length, 1)
owner = first
find('Проверить подключение').click()
find('Проверить подключение').click()
await wait(() => find('Подтвердить подключение'))
assert.equal(controller.length, 2)
assert.match(document.body.textContent, /Проверка Python/)
find('Подтвердить подключение').click()
await wait(() => find('Приостановить'))
assert.equal(controller.length, 3)
mismatchReadback = true
find('Приостановить').click()
await wait(() => find('Возобновить'))
await wait(() => document.body.textContent.includes('Сервер не подтвердил действие'))
mismatchReadback = false
assert.match(document.body.textContent, /На паузе/)
find('Возобновить').click()
await wait(() => find('Приостановить'))
assert.deepEqual(
  controller.map((x) => x.action),
  ['check', 'check', 'activate', 'pause', 'resume']
)
assertSimplePane()
assert.equal(find('Приостановить анализ'), undefined, 'legacy device has no implicit permission')
inventory = { ...inventory, devices: inventory.devices.map(x => ({ ...x,
  mode: 'compute', permissions: { compute: true } })) }
await client.refetchQueries()
await wait(() => find('Приостановить вычисления'))
assert.ok(!find('Возобновить анализ'), 'cannot grant analysis from Desktop')
assert.ok(!find('Приостановить анализ'))
inventory = { ...inventory, devices: inventory.devices.map(x => ({ ...x,
  mode: 'compute-agent', permissions: { compute: true, agent: true } })) }
await client.refetchQueries()
await wait(() => find('Приостановить анализ'))
owner = { connectionId: 'other', profile: 'default' }
find('Приостановить анализ').click()
assert.equal(controller.length, 5)
owner = first
find('Приостановить анализ').click()
find('Приостановить анализ').click()
await wait(() => find('Возобновить анализ') && !find('Приостановить вычисления').disabled)
assert.equal(controller.length, 6)
find('Приостановить вычисления').click()
await wait(() => find('Возобновить вычисления') && !find('Возобновить анализ').disabled)
find('Возобновить анализ').click()
await wait(() => find('Приостановить анализ') && !find('Возобновить вычисления').disabled)
find('Возобновить вычисления').click()
await wait(() => find('Приостановить вычисления') && !find('Приостановить анализ').disabled)
assert.deepEqual(controller.slice(5).map((r) => r.action),
  ['pause-agent', 'pause-compute', 'resume-agent', 'resume-compute'])
assertSimplePane()
recipes = ['hello']
inventory = {
  ...inventory,
  devices: [...inventory.devices, { ...invite, id: 'foreign', host: 'No project permission', status: 'ready' }],
  plans: { hello: { operation: 'java', files: 1, assignment: 'auto', placement: {
    device: 'auto', devices: ['portable'], revision: '1'.repeat(32)
  } } }
}
await client.refetchQueries()
await wait(() => cards().some((card) => card.textContent.includes('No project permission')))
assertSimplePane()

const portableCard = () => cards().find((card) => card.querySelector('h3').textContent === invite.host)
const speedButton = () => [...portableCard().querySelectorAll('button')].find((b) => b.textContent === 'Проверить скорость')
const linkCalls = () => calls.filter((path) => path === '/device-link').length
const setLinkDevice = (patch, extra = {}) => {
  inventory = { ...inventory, ...extra, devices: inventory.devices.map((node) => node.id === 'portable'
    ? { ...node, ...patch } : node) }
}
setLinkDevice({ revision: linkRevision, status: 'limited' })
await client.refetchQueries()
await wait(() => portableCard().querySelector('.hc-badge').textContent === 'Ограничен')
assert.equal(linkCalls(), 0, 'loading and polling must not measure speed')
assert.ok(speedButton(), 'a managed, idle, active device can measure speed')
assert.equal(speedButton().disabled, false)
owner = { connectionId: 'other', profile: 'default' }
speedButton().click()
assert.equal(linkCalls(), 0, 'an old card cannot send to a different owner')
owner = first
let finishLink
sendLink = () => new Promise((resolve) => { finishLink = resolve })
speedButton().click()
speedButton().click()
assert.equal(linkCalls(), 1)
await wait(() => portableCard().textContent.includes('Проверяю скорость…'))
assert.ok([...portableCard().querySelectorAll('button')].find((b) => b.textContent === 'Проверяю скорость…').disabled)
assert.doesNotMatch(portableCard().textContent, /80 Мбит\/с/)
setLinkDevice({ revision: linkRevision, link })
finishLink({ id: 'portable', revision: linkRevision, ...link })
await wait(() => portableCard().textContent.includes('Скорость проверена.'))
assert.deepEqual(calls.slice(calls.lastIndexOf('/device-link')), ['/device-link', '/devices'])
assert.match(portableCard().textContent, /Передача на компьютер: 80 Мбит\/с/)
assert.match(portableCard().textContent, /Передача обратно: 95 Мбит\/с/)
assert.match(portableCard().textContent, /Задержка \(RTT\): 3 мс/)
assert.match(portableCard().textContent, /Маршрут: Локальная сеть/)
assert.match(portableCard().textContent, /Замер: .*2023/)
assert.match(portableCard().textContent, /Разброс скорости: 15% · Замеров: 3/)
assert.match(portableCard().querySelector('details:not([open])').textContent, /Подключение: 17 мс.*524/)

const mark = (card = portableCard()) => card.querySelector('[role="status"]')?.textContent
const unconfirmed = 'Результат проверки скорости не подтверждён.'
const idle = { revision: linkRevision, status: 'ready', mode: 'compute-agent', state: 'active', link }
const trySpeed = async (send, readback = {}) => {
  const count = linkCalls()
  setLinkDevice(idle)
  await client.refetchQueries()
  await wait(() => speedButton() && !speedButton().disabled &&
    portableCard().querySelector('.hc-badge').textContent === 'В сети' && portableCard().textContent.includes('80 Мбит/с'))
  sendLink = () => new Promise((resolve, reject) => {
    finishLink = () => { setLinkDevice(readback); send(resolve, reject) }
  })
  speedButton().click()
  await wait(() => mark() == null && portableCard().textContent.includes('Проверяю скорость…'))
  finishLink()
  await wait(() => mark() === unconfirmed)
  assert.equal(linkCalls(), count + 1, 'a refusal or ambiguous result is never retried')
}
const differentLink = { ...link, upload_mbps: 81 }
await trySpeed((resolve) => resolve({ id: 'foreign', revision: linkRevision, ...differentLink }))
assert.doesNotMatch(portableCard().textContent, /81 Мбит\/с/)
await trySpeed((resolve) => resolve({ id: 'portable', revision: '8'.repeat(32), ...link }))
await trySpeed((resolve) => resolve({ id: 'portable', revision: '8'.repeat(32), ...link }),
  { revision: '8'.repeat(32), status: 'limited' })
await wait(() => portableCard().querySelector('.hc-badge').textContent === 'Ограничен')
await trySpeed((resolve) => resolve({ id: 'portable', revision: linkRevision, ...differentLink }))
await trySpeed((resolve) => resolve({ id: 'portable', revision: linkRevision, ...link, rtt_ms: '3' }))
await trySpeed((resolve, reject) => reject(Error('test log must never leak')))
assert.deepEqual(calls.slice(calls.lastIndexOf('/device-link')), ['/device-link', '/devices'],
  'an unknown POST outcome permits readback, not a second POST')
assert.doesNotMatch(document.body.textContent, /test log must never leak/)

const beforeBlocked = linkCalls()
for (const [label, patch, extra] of [
  ...['paused', 'pending', 'busy', 'reserved', 'inference', 'inference-only'].map((status) => [status, { status }]),
  ['inference mode', { mode: 'inference' }], ['pending entry', { state: 'pending' }],
  ['missing revision', { revision: undefined }], ['read-only', {}, { management: false }]
]) {
  setLinkDevice(idle, { management: true })
  await client.refetchQueries()
  await wait(() => speedButton() && !speedButton().disabled)
  setLinkDevice(patch, extra)
  await client.refetchQueries()
  await wait(() => !speedButton())
  assert.equal(linkCalls(), beforeBlocked, label)
}

setLinkDevice(idle, { management: true })
await client.refetchQueries()
await wait(() => speedButton() && !speedButton().disabled)
rows = [{ recipe: 'hello', task_id: 't_01234567', device: 'portable', status: 'running' }]
await client.refetchQueries()
await wait(() => portableCard().textContent.includes('Сейчас:'))
assert.ok(!speedButton(), 'queue running on this device blocks measuring')
rows = []
await client.refetchQueries()
await wait(() => speedButton() && !speedButton().disabled)
sendLink = () => new Promise((resolve) => { finishLink = resolve })
speedButton().click()
assert.equal(linkCalls(), beforeBlocked + 1)
await wait(() => portableCard().textContent.includes('Проверяю скорость…'))
owner = { connectionId: 'other', profile: 'default' }
const afterSend = calls.length
finishLink({ id: 'portable', revision: linkRevision, ...differentLink })
await wait(() => speedButton() && !speedButton().disabled)
assert.equal(calls.length, afterSend, 'a late reply cannot read back from another owner')
assert.doesNotMatch(portableCard().textContent, /81 Мбит\/с|Скорость проверена/)
owner = first
speedButton().click()
await wait(() => portableCard().textContent.includes('Проверяю скорость…'))
const pendingReply = finishLink
const afterPending = linkCalls()
owner = { connectionId: 'other', profile: 'default' }
render()
await wait(() => document.body.textContent.includes('Other test server') && speedButton() && !speedButton().disabled)
owner = first
render()
await wait(() => !document.body.textContent.includes('Other test server') && speedButton() && !speedButton().disabled)
speedButton().click()
assert.equal(linkCalls(), afterPending, 'returning to the owner cannot duplicate an in-flight POST')
const beforeLateReply = calls.length
pendingReply({ id: 'portable', revision: linkRevision, ...link })
await wait(() => mark() === 'Проверка скорости уже выполняется.')
await new Promise((resolve) => setTimeout(resolve, 25))
assert.equal(calls.length, beforeLateReply, 'a discarded pane cannot read back a late reply even after returning to its owner')
const before = calls.length
owner = null
render()
await wait(() => !document.querySelector('.hc-panel'))
assert.equal(calls.length, before)
// Desktop can display a local chat while its main connection is remote.
// Never switch servers behind the user's back, including on an HTTP error.
const localRequests = []
state.connectionId = { get: () => 'remote' }
owner = { connectionId: 'local', profile: 'default' }
const originalRest = ctx.rest
ctx.rest = async (path, opts) => {
  localRequests.push([owner.connectionId, path, opts.method || 'GET'])
  throw Error('HTTP 404: Not Found')
}
render()
await wait(() => !document.body.textContent.includes('Загружаю очередь') && document.querySelector('.hc-state'))
assert.match(document.body.textContent, /локальном подключении/i, 'local 404 must explain which chat owns the queue')
assert.match(document.body.textContent, /Новый чат с этим агентом/)
assert.deepEqual(localRequests, [['local', '/queue', 'GET']])
assert.equal(cards().length, 0)
ctx.rest = originalRest
owner = first
render()
await wait(() => cards().length > 0 && !document.body.textContent.includes('Новый чат с этим агентом'))

// Even a saved chat with owner permissions must not trigger grant requests or show manual controls.
focusSavedChat('saved-test')
await client.refetchQueries()
await wait(() => find('Подключить компьютер'))
assertSimplePane()
assert.equal(savedListeners.size, 0)
focusOwner({ connectionId: 'other', profile: first.profile })
await wait(() => document.body.textContent.includes('Other test server'))
assertSimplePane()
ctx.snapshot = true
render()
await wait(() => !find('Подключить компьютер'))
assertSimplePane()
ctx.snapshot = false
inventory = { ...inventory, management: false }
await client.refetchQueries()
render()
await wait(() => !find('Подключить компьютер'))
assertSimplePane()
console.log('OK: devices, current job, saved history, offline, wizard, consent, pause/resume, speed, owner switch, no manual launch or chat controls')
root.unmount()
client.clear()
dom.window.close()
