import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, expect, it, vi } from 'vitest';
import RuleManager from './RuleManager';
import { clearSession, setCsrf } from './api';
import type { Rules } from './domain';

const rules: Rules = { current: { rule_version: 'v1', base: {} }, revision: 3, adoption_available: true, versions: [{ id: 'candidate-a', rule_version: 'v2', status: 'draft', config: {} }] };
const runs = [{ id: 'run-a', status: 'succeeded', trade_date: '2026-02-25' }, { id: 'failed-run', status: 'failed' }];
const reload = vi.fn(); const unauthorized = vi.fn();
const props = { rules, runs, loading: false, error: '', onReload: reload, unauthorized };
beforeEach(() => { clearSession(); setCsrf('real-csrf'); reload.mockReset(); unauthorized.mockReset(); vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { headers: { 'content-type': 'application/json' } }))); });

it('rejects malformed JSON locally and retries an uncertain create with the same idempotency key', async () => {
  render(<RuleManager {...props} />);
  await userEvent.click(screen.getByText('新建候选规则 · 高级配置'));
  fireEvent.change(screen.getByLabelText('规则配置 JSON'), { target: { value: 'not-json' } });
  await userEvent.click(screen.getByRole('button', { name: '保存候选规则' }));
  expect(screen.getByRole('alert')).toHaveTextContent('规则 JSON 无法解析');
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText('规则配置 JSON'), { target: { value: '{"rule_version":"v2","base":{}}' } });
  vi.mocked(fetch).mockResolvedValueOnce(new Response('{}', { status: 503 }));
  await userEvent.click(screen.getByRole('button', { name: '保存候选规则' }));
  await screen.findByRole('alert');
  await userEvent.click(screen.getByRole('button', { name: '保存候选规则' }));
  await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
  const [first, second] = vi.mocked(fetch).mock.calls;
  expect(first[0]).toBe('/api/v1/rules/candidates');
  expect(JSON.parse(first[1]!.body as string)).toMatchObject({ expected_revision: 3, config: { rule_version: 'v2' } });
  expect((first[1]!.headers as Record<string, string>)['Idempotency-Key']).toBe((second[1]!.headers as Record<string, string>)['Idempotency-Key']);
});

it('retains insufficient-evidence reasons and forbids adoption without server validation', () => {
  const insufficient = { ...rules, versions: [{ ...rules.versions![0], status: 'validated', validation: { id: 'check-a', validationPassed: false, expected_revision: 3, reasons: ['source_qualification_missing'] } }] };
  render(<RuleManager {...props} rules={insufficient} />);
  expect(screen.getByText('缺少原始来源核验记录')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: '采用此版本' })).toBeDisabled();
  expect(screen.getByText(/策略表现仍需持续观察/)).toBeInTheDocument();
  expect(fetch).not.toHaveBeenCalled();
});

it('adopts only on an explicit click and refreshes on a revision conflict', async () => {
  const validated = { ...rules, versions: [{ ...rules.versions![0], status: 'validated', validation: { id: 'check-a', validationPassed: true, expected_revision: 3, reasons: [] } }] };
  const view = render(<RuleManager {...props} rules={validated} />);
  expect(screen.getByRole('button', { name: '采用此版本' })).toBeEnabled();
  expect(fetch).not.toHaveBeenCalled();
  vi.mocked(fetch).mockResolvedValueOnce(new Response('{}', { status: 409 }));
  await userEvent.click(screen.getByRole('button', { name: '采用此版本' }));
  await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
  expect(screen.getByRole('alert')).toHaveTextContent('规则版本已变化');
  expect(screen.getByRole('button', { name: '采用此版本' })).toBeDisabled();
  const call = vi.mocked(fetch).mock.calls[0];
  expect(call[0]).toBe('/api/v1/rules/candidates/candidate-a/adopt');
  expect(JSON.parse(call[1]!.body as string)).toEqual({ expected_revision: 3, validation_id: 'check-a' });
  view.rerender(<RuleManager {...props} rules={{ ...validated, revision: 4 }} />);
  expect(screen.getByRole('button', { name: '采用此版本' })).toBeDisabled();
});

it('requires a completed snapshot inside the validation interval', async () => {
  render(<RuleManager {...props} />);
  expect(screen.queryByRole('option', { name: /failed-run/ })).not.toBeInTheDocument();
  for (const [name, value] of [['选型期开始', '2026-01-01'], ['选型期结束', '2026-02-01'], ['验证期开始', '2026-02-01'], ['验证期结束', '2026-03-01']]) fireEvent.change(screen.getByLabelText(name), { target: { value } });
  await userEvent.click(screen.getByRole('button', { name: '验证此候选' }));
  expect(screen.getByRole('alert')).toHaveTextContent('两个区间不能重叠');
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText('验证期开始'), { target: { value: '2026-02-02' } });
  fireEvent.change(screen.getByLabelText('验证期结束'), { target: { value: '2026-02-20' } });
  await userEvent.click(screen.getByRole('button', { name: '验证此候选' }));
  expect(screen.getByRole('alert')).toHaveTextContent('验证快照的交易日须在验证期内');
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText('验证期结束'), { target: { value: '2026-03-01' } });
  await userEvent.click(screen.getByRole('button', { name: '验证此候选' }));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  expect(JSON.parse(vi.mocked(fetch).mock.calls[0][1]!.body as string)).toEqual({ expected_revision: 3, snapshot_run_id: 'run-a', selection_interval: { start: '2026-01-01', end: '2026-02-01' }, validation_interval: { start: '2026-02-02', end: '2026-03-01' } });
});

it('submits both endpoints of a multi-day validation and explains missing dates', async () => {
  const withGap = { ...rules, versions: [{ ...rules.versions![0], validation: {
    validationPassed: false, snapshots: [{ run_id: 'run-a', trade_date: '2026-02-25' },
      { run_id: 'run-b', trade_date: '2026-02-27' }],
    missing_snapshot_dates: ['2026-02-26'],
  } }] };
  render(<RuleManager {...props} rules={withGap}
    runs={[...runs, { id: 'run-b', status: 'succeeded', trade_date: '2026-02-27' }]} />);
  expect(screen.getByText('验证快照 2 个交易日')).toBeInTheDocument();
  expect(screen.getByText('缺少快照 2026-02-26')).toBeInTheDocument();
  await userEvent.selectOptions(screen.getByLabelText('结束快照'), 'run-b');
  for (const [name, value] of [['选型期开始', '2026-01-01'], ['选型期结束', '2026-02-01'], ['验证期开始', '2026-02-02'], ['验证期结束', '2026-03-01']]) {
    fireEvent.change(screen.getByLabelText(name), { target: { value } });
  }
  await userEvent.click(screen.getByRole('button', { name: '验证此候选' }));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  expect(JSON.parse(vi.mocked(fetch).mock.calls[0][1]!.body as string)).toMatchObject({
    snapshot_run_id: 'run-a', snapshot_run_end_id: 'run-b',
  });
});

it('renders the server validation denominators and previously adopted version', async () => {
  const adopted = { ...rules, active_candidate_id: 'candidate-a', versions: [{
    ...rules.versions![0], status: 'adopted', adopted_at: '2026-03-02T10:00:00+08:00',
    validation: {
      id: 'record-a', validationPassed: true, expected_revision: 2, snapshot_run_id: 'run-a',
      selection_interval: { start: '2026-01-01', end: '2026-02-01' },
      validation_interval: { start: '2026-02-02', end: '2026-03-01' },
      summary: { groups: [{ pool: 'B', horizon: 20, all_events: { evaluated_count: 7, event_count: 7, mean_return: 0.02, mean_excess_return: 0.01, mean_max_drawdown: 0.035 } }] },
    },
  }] };
  render(<RuleManager {...props} rules={adopted} />);
  expect(screen.getByText(/当前使用/)).toBeInTheDocument();
  expect(screen.getByText('验证快照 run-a')).toBeInTheDocument();
  expect(screen.queryByText(/采用前请重新验证/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByText('查看验证区间的信号统计'));
  expect(screen.getByRole('cell', { name: '7 / 7' })).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: '3.50%' })).toBeInTheDocument();
});
