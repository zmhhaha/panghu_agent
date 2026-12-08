import { render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import ReviewPanel, { ReviewServiceStatus } from './ReviewPanel';

it('reports unknown pricing even if the review service is configured', () => {
  render(<ReviewServiceStatus review={{ configured: true, ready: true, reason: 'pricing_unknown' }} />);
  expect(screen.getByText('尚未就绪')).toBeInTheDocument();
  expect(screen.getByText('核查费用尚未确定。')).toBeInTheDocument();
});

it('renders verified review findings and keeps rejected output out of view', () => {
  render(<ReviewPanel reviews={[
    {
      id: 'review-a', code: '600001.SH', status: 'accepted', snapshot_id: 'snapshot-a',
      output: {
        schema_version: 'stock-research-review.v1', run_id: 'run-a', snapshot_id: 'snapshot-a', code: '600001.SH',
        conclusion: '部分来源尚待核实。',
        findings: [
          { kind: 'counterpoint', summary: '原始公告尚不完整。', source_ids: ['source-a'] },
          { kind: 'gap', summary: '缺少后续版本。', source_ids: [] },
        ],
      },
    },
    { id: 'review-b', status: 'rejected', output: { conclusion: '无效结论' } },
  ]} />);
  expect(screen.getByText('部分来源尚待核实。')).toBeInTheDocument();
  expect(screen.getByText('反面证据')).toBeInTheDocument();
  expect(screen.getByText('来源 source-a')).toBeInTheDocument();
  expect(screen.getByText('待补资料')).toBeInTheDocument();
  expect(screen.getByText('核查结果未通过检查')).toBeInTheDocument();
  expect(screen.queryByText('无效结论')).not.toBeInTheDocument();
  expect(screen.queryByRole('button')).not.toBeInTheDocument();
});
