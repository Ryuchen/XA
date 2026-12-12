// Use real HTTP and WebSockets across two isolated Daphne processes and Redis.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const input = JSON.parse(fs.readFileSync(0, 'utf8'))
const base = `http://127.0.0.1:${input.httpPort}`
const events = input.tokens.map(() => [])
const sockets = []
const delay = ms => new Promise(resolve => setTimeout(resolve, ms))

async function connect(index) {
  const socket = new WebSocket(`ws://127.0.0.1:${input.socketPort}/ws/orders/?token=${encodeURIComponent(input.tokens[index])}`)
  sockets[index] = socket
  socket.addEventListener('message', event => events[index].push(JSON.parse(event.data)))
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true })
    socket.addEventListener('error', () => reject(new Error('WebSocket connection failed')), { once: true })
  })
}
async function http(index, path, method = 'GET', body) {
  const response = await fetch(base + path, { method, headers: { Authorization: 'Bearer ' + input.tokens[index],
    'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
  const result = await response.json()
  assert.equal(result.code, 0, JSON.stringify(result))
  return result.data
}
async function fetchStatus(index, path, method = 'GET', body) {
  const response = await fetch(base + path, {
    method,
    headers: {
      Authorization: 'Bearer ' + input.tokens[index],
      'Content-Type': 'application/json',
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  return response.status
}
async function eventFor(index, type, predicate = () => true) {
  for (let attempt = 0; attempt < 120; attempt++) {
    const pos = events[index].findIndex(event => event.type === type && predicate(event.data))
    if (pos >= 0) return events[index].splice(pos, 1)[0]
    await delay(25)
  }
  throw new Error(`event ${type} did not reach actor ${index}; received ${JSON.stringify(events[index])}`)
}
async function deliverTo(indices, id) {
  await Promise.all(indices.map(index => eventFor(index, 'chat_message', data => data.message.id === id)))
}
function accountIdOf(token) {
  return JSON.parse(Buffer.from(token.split('.')[1], 'base64url')).account_id
}
function withoutMessage(index, id) {
  assert.ok(
    !events[index].some(event => event.type === 'chat_message' && event.data.message.id === id),
    `actor ${index} unexpectedly received chat_message ${id}`,
  )
}
;(async () => {
  await Promise.all(input.tokens.map((_, index) => connect(index)))
  const session = (await http(0, '/api/chat/session/')).session
  const staffPath = `/api/admin/chat-sessions/${session.id}/`
  const messagesPath = `${staffPath}messages/`
  const staffOneId = accountIdOf(input.tokens[1])
  const staffTwoId = accountIdOf(input.tokens[2])
  const inbox = (index, canRead, predicate = () => true) =>
    eventFor(
      index,
      'chat_session_update',
      data => data.session_id === session.id && data.session.can_read === canRead && predicate(data.session),
    )

  const secretText = '隔离测试：咨询订单'
  const first = await http(0, '/api/chat/send/', 'POST', { content: secretText })
  await deliverTo([0], first.id)
  for (const index of [1, 2]) {
    const update = await inbox(index, false, row => row.claim_version === 0 && row.unread_support === 1)
    assert.equal(update.data.session.claimed_by, null)
    assert.equal('last_message' in update.data.session, false)
    assert.ok(!JSON.stringify(update.data).includes(secretText))
    withoutMessage(index, first.id)
    assert.equal(await fetchStatus(index, messagesPath), 403)
    assert.equal(await fetchStatus(index, `${staffPath}reply/`, 'POST', { content: '未认领不可回复' }), 403)
    assert.equal(await fetchStatus(index, `${staffPath}read/`, 'POST', { through_id: first.id }), 403)
  }
  let firstList = await http(1, '/api/admin/chat-sessions/?only_unread=1')
  const unclaimedRow = firstList.list.find(row => row.id === session.id)
  assert.equal(unclaimedRow.unread_support, 1)
  assert.equal(unclaimedRow.can_read, false)
  assert.equal(unclaimedRow.last_message, '')

  await http(1, `${staffPath}claim/`, 'POST', { expected_version: 0 })
  await inbox(1, true, row => row.claim_version === 1 && row.claimed_by === staffOneId)
  await inbox(2, false, row => row.claim_version === 1 && row.claimed_by === staffOneId)
  assert.deepEqual((await http(1, messagesPath)).list.map(row => row.id), [first.id])
  assert.equal(await fetchStatus(2, messagesPath), 403)

  await http(1, `${staffPath}read/`, 'POST', { through_id: first.id })
  // Socket is an invalidation signal; the staff-visible unread value comes from HTTP.
  await inbox(1, true, row => row.claim_version === 1 && row.unread_support === 0)
  await inbox(2, false, row => row.claim_version === 1 && row.unread_support === 0)
  firstList = await http(2, '/api/admin/chat-sessions/?only_unread=1')
  assert.ok(!firstList.list.some(row => row.id === session.id))

  sockets[0].close()
  await new Promise(resolve => sockets[0].addEventListener('close', resolve, { once: true }))
  const reply = await http(1, `${staffPath}reply/`, 'POST', { content: '隔离测试：客服回复', read_through_id: first.id })
  await deliverTo([1], reply.id)
  await inbox(1, true, row => row.claim_version === 1)
  await inbox(2, false, row => row.claim_version === 1)
  withoutMessage(2, reply.id)
  await connect(0)
  const recovered = await http(0, '/api/chat/session/')
  assert.deepEqual(recovered.messages.map(item => item.id), [first.id, reply.id])
  assert.equal(recovered.session.unread_user, 1)

  await http(1, `${staffPath}transfer/`, 'POST', { expected_version: 1, account_id: staffTwoId })
  await inbox(2, true, row => row.claim_version === 2 && row.claimed_by === staffTwoId)
  await inbox(1, false, row => row.claim_version === 2 && row.claimed_by === staffTwoId)
  assert.equal(await fetchStatus(1, messagesPath), 403)
  assert.deepEqual((await http(2, messagesPath)).list.map(row => row.id), [first.id, reply.id])

  const reply2 = await http(2, `${staffPath}reply/`, 'POST', { content: '隔离测试：另一客服补充', read_through_id: first.id })
  await deliverTo([0, 2], reply2.id)
  await inbox(2, true, row => row.claim_version === 2)
  await inbox(1, false, row => row.claim_version === 2)
  withoutMessage(1, reply2.id)
  await http(0, '/api/chat/read/', 'POST', { through_id: reply.id })
  const remaining = await http(0, '/api/chat/session/')
  assert.equal(remaining.session.unread_user, 1)
  assert.equal(remaining.messages.find(row => row.id === reply2.id).is_read, false)

  // The shared broadcast contains no reader capability. Each socket consumer
  // must issue an image URL bound to its own authenticated account.
  const image = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGMUbulhYGBgYgADAA1VASfFeWKjAAAAAElFTkSuQmCC', 'base64')
  const form = new FormData()
  form.append('image', new Blob([image], { type: 'image/png' }), 'isolated.png')
  const imageResponse = await fetch(base + '/api/chat/send/', { method: 'POST', headers: { Authorization: 'Bearer ' + input.tokens[0] }, body: form })
  const savedImage = await imageResponse.json()
  assert.equal(savedImage.code, 0, JSON.stringify(savedImage))
  const imageId = savedImage.data.id
  const [incomingImage, bossEvent] = await Promise.all([
    eventFor(2, 'chat_message', data => data.message.id === imageId),
    eventFor(0, 'chat_message', data => data.message.id === imageId),
  ])
  await inbox(1, false, row => row.claim_version === 2 && row.unread_support === 1)
  withoutMessage(1, imageId)
  assert.equal(incomingImage.data.message.content_type, 'IMAGE')
  const eventUrl = incomingImage.data.message.image_url
  const bossEventUrl = bossEvent.data.message.image_url
  assert.ok(eventUrl.includes('/api/media/private/'), 'staff receives a private image URL over the socket')
  assert.ok(bossEventUrl.includes('/api/media/private/'), 'boss receives a private image URL over the socket')
  assert.notEqual(bossEventUrl, eventUrl, 'socket capabilities must be issued per account')
  assert.equal((await fetch(new URL(eventUrl, base))).status, 200)
  assert.equal((await fetch(new URL(bossEventUrl, base))).status, 200)
  const staffMessages = await http(2, `${messagesPath}?cursor=1`)
  const staffImage = staffMessages.list.find(message => message.id === imageId)
  assert.ok(staffImage.image_url.includes('/api/media/private/'), 'staff receives a fresh private image URL via HTTP')
  assert.equal((await fetch(new URL(staffImage.image_url, base))).status, 200)
  const bossImage = (await http(0, '/api/chat/session/')).messages.find(message => message.id === imageId)
  assert.ok(bossImage.image_url.includes('/api/media/private/'))
  assert.equal((await fetch(new URL(bossImage.image_url, base))).status, 200)

  await http(2, `${staffPath}transfer/`, 'POST', { expected_version: 2, account_id: staffOneId })
  await inbox(1, true, row => row.claim_version === 3 && row.claimed_by === staffOneId)
  await inbox(2, false, row => row.claim_version === 3 && row.claimed_by === staffOneId)
  assert.equal((await fetch(new URL(eventUrl, base))).status, 404)
  assert.equal((await fetch(new URL(staffImage.image_url, base))).status, 404)
  assert.equal(await fetchStatus(2, messagesPath), 403)
  const transferredMessages = await http(1, `${messagesPath}?cursor=1`)
  const transferredImage = transferredMessages.list.find(message => message.id === imageId)
  assert.ok(transferredImage.image_url.includes('/api/media/private/'), 'new assignee receives a fresh private image URL via HTTP')
  assert.notEqual(transferredImage.image_url, eventUrl)
  assert.notEqual(transferredImage.image_url, bossEventUrl)
  assert.equal((await fetch(new URL(transferredImage.image_url, base))).status, 200)
  assert.equal((await fetch(new URL(bossEventUrl, base))).status, 200)

  await delay(250)
  assert.equal(events[1].filter(event => event.type === 'chat_message').length, 0, 'staff 1 received unexpected chat_message')
  assert.equal(events[2].filter(event => event.type === 'chat_message').length, 0, 'staff 2 received unexpected chat_message')
  assert.equal(events[3].filter(event => event.type === 'chat_message' || event.type === 'chat_session_update').length, 0, 'unrelated boss received chat')
  assert.equal(events[4].filter(event => event.type === 'chat_message' || event.type === 'chat_session_update').length, 0, 'staff without chat:view received chat')
  console.log('real Redis chat: claim, transfer, authority, unread, disconnect, HTTP recovery, and private media verified')
})().catch(error => { console.error(error.stack || error); process.exitCode = 1 })
  .finally(() => sockets.forEach(socket => socket.close()))
