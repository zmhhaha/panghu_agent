import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it } from 'vitest';
import EvaluationView from './EvaluationView';

it('retains mature-but-unobservable signals in coverage and keeps rule versions separate', async () => {
  const base = { pool: 'B', horizon: 20, rule_version: 'v1', entered_on: '2026-10-01', as_of: '2026-11-25T20:30:00+08:00', snapshot_id: 'snapshot-a', source_ids: ['source-a'], benchmark: { coverage_ratio: 0.5 } };
  const items = [
    { ...base, signal_id: 'a', code: '600001.SH', status: 'evaluated', return: -0.1, max_drawdown: 0.2, reasons: [] },
    { ...base, signal_id: 'b', code: '600002.SH', status: 'not_evaluable', reasons: ['start_price_missing'] },
    { ...base, signal_id: 'c', code: '600001.SH', status: 'unmatured', reasons: ['horizon_not_reached'] },
    { ...base, signal_id: 'd', code: '600004.SH', rule_version: 'v2', status: 'evaluated', return: 0.8 },
  ];
  const all = { event_count: 3, unique_stock_count: 2, matured_count: 2, not_evaluable_count: 1, unmatured_count: 1, evaluation_coverage_ratio: 0.5, mean_return: -0.1 };
  const summary = { groups: [{ pool: 'B', horizon: 20, rule_version: 'v1', all_events: all, monthly_first_entries: { ...all, event_count: 2, unmatured_count: 0 }, repeated_month_entries: 1, monthly_first_signal_ids: ['a', 'b'] }] };
  render(<EvaluationView data={{ items, summary }} onStock={() => {}} />);
  expect(screen.getByText('其中不可评估 1 条')).toBeInTheDocument();
  expect(screen.getByText('独立股票 2 只')).toBeInTheDocument();
  expect(screen.getByText('同月重复入池 1 条，重叠观察不视为独立样本。')).toBeInTheDocument();
  expect(screen.getByRole('combobox', { name: '评估规则版本' })).toHaveValue('v1');
  expect(screen.queryByText('80.00%')).not.toBeInTheDocument();
  expect(within(screen.getByRole('table')).getAllByText('-10.00%')).toHaveLength(1);
  expect(screen.getByText('不可评估')).toBeInTheDocument();
  expect(screen.getByText('缺少起点行情')).toBeInTheDocument();
  expect(screen.getAllByText('来源 source-a')).toHaveLength(3);
  await userEvent.click(screen.getByRole('checkbox', { name: '每股票每月首次入池' }));
  expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(3);
  expect(screen.getByText('不可评估')).toBeInTheDocument();
});

it('selects the newest observation by its instant across time zones', () => {
  const base = { signal_id: 'signal-a', code: '600001.SH', pool: 'B', horizon: 20, rule_version: 'v1', status: 'evaluated' };
  render(<EvaluationView data={{ items: [
    { ...base, as_of: '2026-11-25T23:00:00+08:00', return: 0.1 },
    { ...base, as_of: '2026-11-25T16:00:00Z', return: -0.2 },
  ] }} onStock={() => {}} />);
  expect(screen.getByText('-20.00%')).toBeInTheDocument();
  expect(screen.queryByText('10.00%')).not.toBeInTheDocument();
  expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(2);
});
