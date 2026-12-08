import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import App from './App';
import type { Dashboard, Event } from './domain';

vi.mock('klinecharts', () => ({ init: vi.fn(() => ({ applyNewData: vi.fn(), resize: vi.fn() })), dispose: vi.fn() }));

const identity = { owner: 'test-owner', csrf_token: 'test-csrf', auth_mode: 'local-bearer' };
const empty: Dashboard = { latest_run: null, coverage: {}, pools: { B: [], C: [] }, highlights: [], events: [], data_status: { status: 'missing' }, budget: { limit_cny: 300, used_cny: 0, reserved_cny: 0, remaining_cny: 300 }, agent_status: 'not_reviewed' };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
let fetchMock: ReturnType<typeof vi.fn>;
beforeEach(() => {
  window.history.replaceState(null, '', '/');
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
});
function normal() {
  fetchMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/me') return json(identity);
    if (url === '/api/v1/dashboard') return json(empty);
    return json({ items: [] });
  });
}

describe('Workstation behavior', () => {
  it('opens a linked stock without a snapshot and retains the draft when a note version conflicts', async () => {
    window.history.replaceState(null, '', '/?stock=600066.SH&run_id=run-old');
    const stockPath = '/api/v1/stocks/600066.SH';
    const notePath = `${stockPath}/research-note`;
    const updated_at = '2026-11-27T03:00:00Z';
    let note = { text: '原有笔记', updated_at, version: 1 };
    const posts: { text: string; expected_version: number }[] = [];
    fetchMock.mockImplementation(async (url: string, options: RequestInit) => {
      if (url === '/api/v1/me') return json(identity);
      if (url === '/api/v1/dashboard') return json(empty);
      if (url === `${stockPath}?run_id=run-old`) return json({ detail: 'Not found' }, 404);
      if (url !== notePath) throw new Error(`Unexpected request ${url}`);
      if (options.method !== 'POST') return json(note);
      const payload = JSON.parse(String(options.body));
      posts.push(payload);
      if (posts.length === 1) {
        note = { text: '另一页面的更新', updated_at, version: 2 };
        return json({ detail: 'Conflict' }, 409);
      }
      note = { text: payload.text, updated_at, version: 3 };
      return json(note);
    });
    render(<App />);
    expect(await screen.findByRole('heading', { name: '600066.SH 暂无筛选证据' })).toBeInTheDocument();
    await userEvent.click(await screen.findByRole('button', { name: '编辑笔记' }));
    const draft = '宇通客车 ¥2.00/股\nhttps://www.cninfo.com.cn/ javascript:alert(1)';
    fireEvent.change(screen.getByLabelText('笔记正文'), { target: { value: draft } });
    await userEvent.click(screen.getByRole('button', { name: '保存笔记' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('草稿已保留');
    expect(screen.getByLabelText('笔记正文')).toHaveValue(draft);
    expect(screen.getByRole('button', { name: '保存笔记' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: '读取最新版本' }));
    expect(await screen.findByText('另一页面的更新')).toBeInTheDocument();
    expect(screen.getByLabelText('笔记正文')).toHaveValue(draft);
    await userEvent.click(screen.getByRole('button', { name: '保存笔记' }));
    expect(await screen.findByText('研究笔记已保存')).toBeInTheDocument();
    expect(posts).toEqual([{ text: draft, expected_version: 1 }, { text: draft, expected_version: 2 }]);
    expect(screen.getByRole('link', { name: 'https://www.cninfo.com.cn/' })).toHaveAttribute('href', 'https://www.cninfo.com.cn/');
    expect(screen.queryByRole('link', { name: 'javascript:alert(1)' })).not.toBeInTheDocument();
  });

  it('shows an honest empty workspace and a data-import action without invented stocks', async () => {
    normal(); render(<App />);
    expect(await screen.findByRole('heading', { name: '从一份真实快照开始' })).toBeInTheDocument();
    expect(screen.getByText('数据为空时不生成行情、候选或 AI 结论。')).toBeInTheDocument();
    expect(screen.getByText('个人研究者')).toBeInTheDocument();
    expect(screen.queryByText(identity.owner)).not.toBeInTheDocument();
    expect(screen.queryByText(/600000\.SH/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: '导入研究数据' }));
    expect(screen.getByRole('dialog', { name: '导入研究数据' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '校验并导入' })).toBeDisabled();
  });

  it('asks for an existing token after 401 and keeps it only in memory', async () => {
    const localWrite = vi.spyOn(Storage.prototype, 'setItem');
    fetchMock.mockImplementation(async (url: string, options: RequestInit) => {
      if (url === '/api/v1/me') return options.headers && (options.headers as Record<string, string>).Authorization === 'Bearer existing-secret' ? json(identity) : json({ detail: 'Unauthorized' }, 401);
      return json(empty);
    });
    render(<App />);
    const token = await screen.findByLabelText('访问令牌');
    await userEvent.type(token, 'existing-secret');
    await userEvent.click(screen.getByRole('button', { name: '连接工作台' }));
    expect(await screen.findByRole('heading', { name: '从一份真实快照开始' })).toBeInTheDocument();
    expect(localWrite).not.toHaveBeenCalled();
    expect(screen.queryByDisplayValue('existing-secret')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: '断开连接' }));
    expect(screen.getByLabelText('访问令牌')).toHaveValue('');
  });

  it('uses the Casdoor session for login recovery and logout in OIDC mode', async () => {
    const authMode = document.createElement('meta');
    authMode.name = 'stock-auth-mode';
    authMode.content = 'oidc';
    document.head.append(authMode);
    try {
      fetchMock.mockResolvedValueOnce(json({}, 401));
      fetchMock.mockImplementation(async (url: string) => {
        if (url === '/api/v1/me') return json({ ...identity, auth_mode: 'oidc' });
        if (url === '/api/v1/dashboard') return json(empty);
        return json({}, 401);
      });
      render(<App />);
      expect(await screen.findByRole('link', { name: '重新登录' })).toHaveAttribute('href', '/oauth2/start');
      expect(screen.queryByLabelText('访问令牌')).not.toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(fetchMock).toHaveBeenCalledWith('/api/v1/me', expect.objectContaining({
        credentials: 'same-origin', headers: { Accept: 'application/json' },
      }));

      await userEvent.click(screen.getByRole('button', { name: '重试' }));
      expect(await screen.findByRole('link', { name: '退出登录' })).toHaveAttribute('href', '/oauth2/sign_out');
      await userEvent.click(screen.getByRole('button', { name: /^候选池/ }));
      expect(await screen.findByRole('link', { name: '重新登录' })).toHaveAttribute('href', '/oauth2/start');
      expect(screen.getByRole('alert')).toHaveTextContent('登录已失效，请通过 Casdoor 重新登录。');
    } finally {
      authMode.remove();
    }
  });

  it('keeps a failed fetch visible and lets the user retry', async () => {
    let dashboards = 0;
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/me') return json(identity);
      dashboards += 1;
      return dashboards === 1 ? json({ detail: '资料暂时无法读取' }, 503) : json(empty);
    });
    render(<App />);
    expect(await screen.findByRole('alert')).toHaveTextContent('资料暂时无法读取');
    await userEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByRole('heading', { name: '从一份真实快照开始' })).toBeInTheDocument();
    expect(dashboards).toBe(2);
  });

  it('labels previously published changes with their date when the scheduled source is delayed', async () => {
    const previous = { id: 'previous', status: 'succeeded', trade_date: '2026-11-25' };
    fetchMock.mockImplementation(async (url: string) => url === '/api/v1/me' ? json(identity) : json({
      ...empty, latest_run: previous, last_successful_run: previous,
      data_status: { status: 'delayed', expected_trade_date: '2026-11-26', trade_date: '2026-11-25' },
    }));
    render(<App />);
    expect(await screen.findByRole('heading', { name: '上次发布的重点变化' })).toBeInTheDocument();
    expect(screen.getByText('2026-11-26 收盘更新 · 数据延迟。上次发布于交易日 2026-11-25。')).toBeInTheDocument();
  });

  it('shows forward archives separately from candidate runs', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/me') return json(identity);
      if (url === '/api/v1/dashboard') return json(empty);
      if (url === '/api/v1/status') return json({source_observations: [{
        id: 'evidence', trade_date: '2026-11-26', observed_at: '2026-11-26T10:49:00Z',
        source_count: 4, same_day_bar_count: 2, status: 'partial_source',
      }]});
      return json({ items: [] });
    });
    render(<App />);
    await userEvent.click(await screen.findByRole('button', { name: /规则与数据/ }));
    const archive = await screen.findByRole('region', { name: '前瞻资料归档' });
    expect(within(archive).getByRole('cell', { name: '2026-11-26' })).toBeInTheDocument();
    expect(within(archive).getByRole('cell', { name: '部分资料' })).toBeInTheDocument();
    expect(within(archive).getByRole('button', { name: '下载报告' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '还没有运行记录' })).toBeInTheDocument();
  });

  it('submits one CSRF-protected import, polls its original run and refreshes results', async () => {
    let runReads = 0;
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/me') return json(identity);
      if (url === '/api/v1/dashboard') return json(empty);
      if (url === '/api/v1/snapshots') return json({ run_id: 'run-1', status: 'queued' }, 202);
      if (url === '/api/v1/runs/run-1') return json({ id: 'run-1', status: ++runReads === 1 ? 'running' : 'succeeded' });
      return json({}, 404);
    });
    render(<App />);
    await userEvent.click(await screen.findByRole('button', { name: '导入研究数据' }));
    const file = new File([JSON.stringify({ schema_version: 'stock-feature-snapshot.v1', stocks: [] })], 'real-source.json', { type: 'application/json' });
    fireEvent.change(screen.getByLabelText('选择股票特征快照'), { target: { files: [file] } });
    await waitFor(() => expect(screen.getByRole('button', { name: '校验并导入' })).toBeEnabled(), { timeout: 3000 });
    await userEvent.click(screen.getByRole('button', { name: '校验并导入' }));
    expect(await screen.findByText('数据导入与规则计算完成，候选池和变化记录已更新。', {}, { timeout: 4000 })).toBeInTheDocument();
    const submissions = fetchMock.mock.calls.filter(([url]) => url === '/api/v1/snapshots');
    expect(submissions).toHaveLength(1);
    const options = submissions[0][1] as RequestInit;
    expect(options.credentials).toBe('same-origin');
    expect(options.headers).toMatchObject({ 'X-CSRF-Token': 'test-csrf', 'Content-Type': 'application/json' });
    expect((options.headers as Record<string, string>)['Idempotency-Key']).toBeTruthy();
    expect(runReads).toBe(2);
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => url === '/api/v1/dashboard').length).toBeGreaterThan(1));
  });

  it('limits highlights to five distinct stocks without hiding the complete event list', async () => {
    const events: Event[] = Array.from({ length: 8 }, (_, index) => ({ id: index, code: `60000${index}.SH`, name: `测试股票${index}`, pool: 'B', type: 'entered', trade_date: '2026-11-25' }));
    const highlighted = [
      { ...events[0], review_status: 'budget_paused' }, { ...events[0], pool: 'C' },
      { ...events[1], review_status: 'data_missing' }, { ...events[2], review_status: 'review_unavailable' },
      ...events.slice(3),
    ];
    fetchMock.mockImplementation(async (url: string) => url === '/api/v1/me' ? json(identity) : json({ ...empty, latest_run: { id: 'run-1', trade_date: '2026-11-25', snapshot_id: 'source-1', rule_version: 'stock-rules.v1' }, highlights: highlighted, events }));
    render(<App />);
    const highlights = await screen.findByLabelText('今日重点股票');
    expect(within(highlights).getAllByRole('button')).toHaveLength(5);
    expect(within(highlights).getAllByText('测试股票0')).toHaveLength(1);
    expect(within(highlights).getByRole('button', { name: /测试股票0.*新入池.*预算不足/ })).toBeInTheDocument();
    expect(within(highlights).getByRole('button', { name: /测试股票1.*新入池.*资料待补/ })).toBeInTheDocument();
    expect(within(highlights).getByRole('button', { name: /测试股票2.*新入池.*核查暂不可用/ })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '测试股票7' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: '查看全部 8 条' }));
    expect(screen.getByRole('button', { name: '测试股票7' })).toBeInTheDocument();
    expect(within(highlights).getAllByRole('button')).toHaveLength(5);
  });

  it('does not send malformed files or retry an uncertain failed submission automatically', async () => {
    normal(); render(<App />);
    await userEvent.click(await screen.findByRole('button', { name: '导入研究数据' }));
    fireEvent.change(screen.getByLabelText('选择股票特征快照'), { target: { files: [new File(['not-json'], 'invalid.json', { type: 'application/json' })] } });
    expect(await screen.findByRole('alert')).toHaveTextContent('JSON 格式无法解析');
    expect(screen.getByRole('button', { name: '校验并导入' })).toBeDisabled();
    expect(fetchMock.mock.calls.some(([, options]) => options?.method === 'POST')).toBe(false);
  });

  it('keeps publication unknown when only a fetched timestamp exists and labels documentation links', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/me') return json(identity);
      if (url === '/api/v1/dashboard') return json(empty);
      return json({ code: '600000.SH', name: '测试股票', features: { source_id: 'universe-source', input_source_ids: ['universe-source', 'financial-source'] }, bars: [], sources: [{ source_id: 'financial-source', title: '财报采集接口', url: 'https://example.test/docs/financials', reference_kind: 'documentation', fetched_at: '2026-11-25T10:00:00+08:00', published_at: null }], reviews: [], events: [] });
    });
    render(<App />);
    await screen.findByRole('heading', { name: '从一份真实快照开始' });
    await userEvent.click(screen.getByRole('button', { name: /个股证据/ }));
    await userEvent.type(screen.getByLabelText('股票代码'), '600000.SH');
    await userEvent.click(screen.getByRole('button', { name: '查阅证据' }));
    expect(await screen.findByText('公开时间：未提供')).toBeInTheDocument();
    expect(screen.getByText(/^可得时间：/)).toHaveTextContent('2026/11/25 10:00');
    expect(screen.getByText('接口说明')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: '财报采集接口' })).toHaveAttribute('href', 'https://example.test/docs/financials');
    expect(screen.getByText('来源标识：financial-source')).toBeInTheDocument();
    expect(screen.getByText('universe-source、financial-source')).toBeInTheDocument();
  });

  it('renders source text as text and ignores unsafe source URLs', async () => {
    const title = '<img src=x onerror=alert(1)>';
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/me') return json(identity);
      if (url === '/api/v1/dashboard') return json(empty);
      return json({ code: '600000.SH', name: '测试股票', features: {}, bars: [], sources: [{ title, url: 'javascript:alert(1)' }], reviews: [], events: [] });
    });
    render(<App />);
    await screen.findByRole('heading', { name: '从一份真实快照开始' });
    await userEvent.click(screen.getByRole('button', { name: /个股证据/ }));
    await userEvent.type(screen.getByLabelText('股票代码'), '600000.SH');
    await userEvent.click(screen.getByRole('button', { name: '查阅证据' }));
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(document.querySelector('img')).toBeNull();
    expect(document.querySelector('a[href^="javascript:"]')).toBeNull();
  });

  it('opens the research run behind a historical event and downloads its exact source record', async () => {
    const historicalStock = {
      code: '600000.SH', run_id: 'run-old', snapshot_id: 'old-snapshot', trade_date: '2026-02-25',
      rule_version: 'stock-rules.v1', config_sha256: 'config-digest',
      sources: [{ source_id: 'source:old', title: '归档公告', artifact_available: true, raw_sha256: 'source-digest' }],
    };
    fetchMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/me') return json(identity);
      if (url === '/api/v1/dashboard') return json({
        ...empty, last_successful_run: { id: 'run-latest', status: 'succeeded' },
        events: [{ code: '600000.SH', name: '归档股票', type: 'entered', run_id: 'run-old' }],
      });
      if (url === '/api/v1/stocks/600000.SH?run_id=run-old') return json(historicalStock);
      if (url === '/api/v1/stocks/600000.SH/sources/source%3Aold?run_id=run-old') return json({ raw_content: '原始资料' });
      return json({ items: [] });
    });
    const createObjectURL = vi.fn(() => 'blob:source-download');
    const revokeObjectURL = vi.fn();
    const createUrl = URL.createObjectURL;
    const revokeUrl = URL.revokeObjectURL;
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    try {
      render(<App />);
      await userEvent.click(await screen.findByRole('button', { name: '归档股票' }));
      expect(await screen.findByRole('heading', { name: '历史研究快照' })).toBeInTheDocument();
      expect(screen.getByText('old-snapshot')).toBeInTheDocument();
      expect(screen.getByText('已保存材料并核对文件摘要')).toBeInTheDocument();
      await userEvent.click(screen.getByRole('button', { name: '下载来源记录' }));
      expect(await screen.findByText('已下载本次研究快照的来源记录。')).toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledWith('/api/v1/stocks/600000.SH/sources/source%3Aold?run_id=run-old',
        expect.objectContaining({ method: 'GET', credentials: 'same-origin' }));
      expect(createObjectURL).toHaveBeenCalledOnce();
      expect(click).toHaveBeenCalledOnce();
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:source-download');
      await userEvent.click(screen.getByRole('button', { name: '查看最新证据' }));
      expect(fetchMock).toHaveBeenCalledWith('/api/v1/stocks/600000.SH', expect.anything());
    } finally {
      URL.createObjectURL = createUrl;
      URL.revokeObjectURL = revokeUrl;
      click.mockRestore();
    }
  });
});
