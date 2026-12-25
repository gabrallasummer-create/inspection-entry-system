import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { URL, URLSearchParams } from 'node:url';
import {
  auditEventLabels, auditFilters, auditPageControls, auditSearchParams,
} from '../src/auditLogs.ts';
import { roleLabels, workspaceAccess } from '../src/sessionRole.ts';

const { FormData, Headers, Response } = globalThis;

// Match Vite's extensionless local imports while loading the actual API client in Node.
const sourcePath = new URL('../src/', import.meta.url).href;
const hooks = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith(sourcePath) && /^\.\/\w+$/.test(specifier)) {
      return nextResolve(`${specifier}.ts`, context);
    }
    return nextResolve(specifier, context);
  },
});
const { getSession, getAuditLogs } = await import('../src/api.ts');
hooks.deregister();

const identity = { id: 'fixture-user', company_id: 'fixture-company', csrf_token: 'fixture-token' };
const role = { role: 'viewer', can_write: false, user_id: identity.id, company_id: identity.company_id };

function form(fields = {}) {
  const values = new FormData();
  for (const [field, value] of Object.entries(fields)) values.set(field, value);
  return values;
}

test('role labels and workbench access follow the resolved role response', () => {
  assert.deepEqual(roleLabels, {
    operator: '操作员', reviewer: '复核员', admin: '管理员', viewer: '只读查看者',
  });
  assert.equal(workspaceAccess(null), 'restricted');
  for (const name of ['operator', 'reviewer']) {
    assert.equal(workspaceAccess({ ...role, role: name, can_write: true }), 'write');
  }
  for (const name of ['admin', 'viewer']) {
    assert.equal(workspaceAccess({ ...role, role: name }), 'readonly');
  }
  assert.equal(workspaceAccess({ ...role, role: 'operator' }), 'readonly');
});

test('audit filters encode six event types, literal UTC times and an exact resource ID', () => {
  assert.deepEqual(Object.keys(auditEventLabels), [
    'login', 'model_confirm', 'field_edit', 'judgment_recalc', 'wps_writeback', 'alert_push',
  ]);
  const filters = auditFilters(form({
    event_type: 'field_edit', resource_id: ' 批次 &/?=1 ',
    from_time: '2026-11-28T01:05', to_time: '2026-11-29T14:25',
  }));
  assert.deepEqual(Object.fromEntries(auditSearchParams({ ...filters, page: 2 })), {
    event_type: 'field_edit', resource_id: '批次 &/?=1',
    from_time: '2026-11-28T01:05:00.000Z', to_time: '2026-11-29T14:25:00.000Z',
    page: '2', page_size: '50',
  });
  assert.deepEqual(Object.fromEntries(auditSearchParams(auditFilters(form()))), {
    page: '1', page_size: '50',
  });
  assert.throws(() => auditFilters(form({ from_time: '2026-02-30T00:00' })), /有效/);
  assert.throws(() => auditFilters(form({
    from_time: '2026-11-29T00:00', to_time: '2026-11-28T00:00',
  })), /晚于/);
});

test('audit pagination handles first, full, short, empty and maximum pages', () => {
  const controls = (page, itemCount) => auditPageControls({
    page, page_size: 50, items: Array.from({ length: itemCount }),
  });
  assert.deepEqual(controls(1, 0), { previous: false, next: false });
  assert.deepEqual(controls(1, 50), { previous: false, next: true });
  assert.deepEqual(controls(2, 50), { previous: true, next: true });
  assert.deepEqual(controls(2, 1), { previous: true, next: false });
  assert.deepEqual(controls(2, 0), { previous: true, next: false });
  assert.deepEqual(controls(1_000_000, 50), { previous: true, next: false });
});

test('authenticated role and audit reads send only allowed query parameters and no role headers', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push({ url, init });
    if (url === '/auth/wps/me') return Response.json(identity);
    if (url === '/api/v1/auth/role') return Response.json(role);
    return Response.json({ page: 2, page_size: 10, items: [] });
  });
  const session = await getSession();
  assert.equal(session.phase, 'authenticated');
  assert.deepEqual(session.role, role);
  await getAuditLogs({
    page: 2, page_size: 10, event_type: 'login', resource_id: 'R & D',
    from_time: '2026-11-28T00:00:00Z', to_time: '2026-11-29T00:00:00Z',
    role: 'admin', company_id: 'another-company',
  });
  assert.deepEqual(requests.map(({ url }) => url.split('?')[0]), [
    '/auth/wps/me', '/api/v1/auth/role', '/api/v1/audit-logs',
  ]);
  for (const { init } of requests) {
    assert.equal(init.method ?? 'GET', 'GET');
    assert.equal(init.credentials, 'same-origin');
    assert.equal(init.cache, 'no-store');
    assert.deepEqual([...new Headers(init.headers)], []);
  }
  assert.deepEqual(Object.fromEntries(new URLSearchParams(requests[2].url.split('?')[1])), {
    event_type: 'login', resource_id: 'R & D', from_time: '2026-11-28T00:00:00Z',
    to_time: '2026-11-29T00:00:00Z', page: '2', page_size: '10',
  });
});

test('role failure or mismatch after a writer session leaves the workbench restricted', async t => {
  let roleResponse;
  t.mock.method(globalThis, 'fetch', async url =>
    url === '/auth/wps/me' ? Response.json(identity) : roleResponse());
  roleResponse = () => Response.json({ ...role, role: 'operator', can_write: true });
  assert.equal(workspaceAccess((await getSession()).role), 'write');
  for (const response of [
    () => Response.json({ code: 'ROLE_FORBIDDEN' }, { status: 403 }),
    () => Response.json({ ...role, can_write: 'true' }),
    () => Response.json({ ...role, user_id: 'another' }),
    () => { throw new Error('offline'); },
  ]) {
    roleResponse = response;
    const session = await getSession();
    assert.equal(session.phase, 'authenticated');
    assert.equal(workspaceAccess(session.role), 'restricted');
    assert.match(session.message, /未获角色授权|访问受限/);
  }
  roleResponse = () => Response.json({}, { status: 401 });
  assert.equal((await getSession()).phase, 'anonymous');
});
