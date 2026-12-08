import { render, screen, within } from '@testing-library/react';
import { expect, it } from 'vitest';
import CoverageReasons from './CoverageReasons';

it('explains zero-candidate data gaps and filters each pool without treating missing evidence as failure', () => {
  render(<CoverageReasons pool="B" coverage={{ reason_counts: {
    B: { qualification_unknown: 24, industry_peers_below_20: 12 },
    C: { three_consecutive_disclosed_years_required: 20 },
  } }} />);
  const panel = screen.getByRole('region', { name: '未入选原因概览' });
  expect(within(panel).getByText('资格资料不足')).toBeInTheDocument();
  expect(within(panel).getByText('24 只')).toBeInTheDocument();
  expect(within(panel).getByText('同行样本不足 20 只')).toBeInTheDocument();
  expect(within(panel).queryByText('缺少连续三年已公开年报')).not.toBeInTheDocument();
  expect(within(panel).getByText(/计数不可相加/)).toBeInTheDocument();
});
