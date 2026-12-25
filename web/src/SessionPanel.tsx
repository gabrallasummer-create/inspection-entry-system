import { useState, useSyncExternalStore } from 'react';
import { Alert, Button, Card } from 'antd';
import { errorText, getSession, listSyntheticPages, logoutSession } from './api';
import type { SessionSnapshot } from './api';
import type { SyntheticPageMeta } from './types';
import { roleLabels } from './sessionRole';
import { batchLinkTarget } from './batchLink';

function subscribeHash(listener: () => void) {
  window.addEventListener('hashchange', listener);
  return () => window.removeEventListener('hashchange', listener);
}

export default function SessionPanel({ session }: { session: SessionSnapshot }) {
  const [previews, setPreviews] = useState<SyntheticPageMeta[]>([]);
  const [previewError, setPreviewError] = useState('');
  const hash = useSyncExternalStore(subscribeHash, () => window.location.hash, () => '');
  const batchId = batchLinkTarget(hash);
  const loginPath = batchId === null
    ? '/auth/wps/start' : `/auth/wps/start?return_batch=${encodeURIComponent(batchId)}`;
  const busy = session.phase === 'checking' || session.phase === 'logging-out';
  const preview = async () => {
    setPreviewError('');
    try { setPreviews(await listSyntheticPages()); }
    catch (error) { setPreviewError(errorText(error)); }
  };
  return (
    <Card className="session-panel" title="登录状态" aria-label="登录状态面板">
      <div role="status" aria-live="polite"><p>{session.message}</p></div>
      {session.id && <p>用户：{session.id} 企业：{session.companyId}</p>}
      {session.role && <p>角色：{roleLabels[session.role.role]} · 权限：{session.role.can_write ? '读写' : '只读'}</p>}
      <Button disabled={busy} onClick={() => { void getSession(); }}>检查登录状态</Button>
      {session.phase === 'anonymous' && <Button href={loginPath}>使用 WPS 登录</Button>}
      {session.phase === 'authenticated' && (
        <Button onClick={() => { void logoutSession(); }}>退出登录</Button>
      )}
      <details><summary>公共合成页预览（无需登录）</summary>
        <Button onClick={() => { void preview(); }}>查看合成演示页</Button>
        {previewError && <Alert type="error" message={previewError} />}
        <ul>{previews.map((page) => <li key={page.key}>
          <a href={`/api/v1/synthetic-pages/${encodeURIComponent(page.key)}/bytes`}
            target="_blank" rel="noopener noreferrer">{page.file_name}</a>
        </li>)}</ul>
      </details>
    </Card>
  );
}
