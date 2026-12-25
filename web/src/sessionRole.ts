import type { SessionRole, SessionRoleName } from './types';

export const roleLabels: Record<SessionRoleName, string> = {
  operator: '操作员',
  reviewer: '复核员',
  admin: '管理员',
  viewer: '只读查看者',
};

export function isSessionRoleName(value: unknown): value is SessionRoleName {
  return typeof value === 'string' && Object.hasOwn(roleLabels, value);
}

export function workspaceAccess(role: SessionRole | null): 'restricted' | 'readonly' | 'write' {
  if (role === null) return 'restricted';
  // Frontend interaction only. AuthGuard enforces 403 ROLE_FORBIDDEN on the server.
  return role.can_write === true ? 'write' : 'readonly';
}
