import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { PipelineExplorer } from '../components/Pipelines/PipelineExplorer'
import { ApiError, apiClient } from '../services/api'
import type { PipelineSummary } from '../types/api'
import { mockPipelineSummaryList } from './fixtures'

const renderPage = () =>
  render(
    <MemoryRouter>
      <PipelineExplorer />
    </MemoryRouter>
  )

const HOLD = 'Remediation disabled pending verified sandbox implementation'
const held: PipelineSummary = {
  ...mockPipelineSummaryList[0],
  pipeline_id: 'pipe_held_01',
  status: 'failed',
  failure_reason: HOLD,
  diagnosis_id: null,
  proposal_id: null,
  approval_id: null,
}

describe('PipelineExplorer', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('lists pipelines from the API with status, trigger and stage progress', async () => {
    const spy = vi.spyOn(apiClient, 'getPipelines').mockResolvedValue(mockPipelineSummaryList)
    renderPage()
    expect(await screen.findByText('pipe_test_01')).toBeInTheDocument()
    expect(spy).toHaveBeenCalledWith({ limit: 20, offset: 0 })
    expect(screen.getByText('crlabs/backend-service')).toBeInTheDocument()
    expect(screen.getByText('crlabs/data-pipeline')).toBeInTheDocument()
    // Fixture: awaiting approval (stage 5) and completed (stage 6).
    expect(screen.getByRole('img', { name: /Reached stage 5 of 6: Slack approval/ })).toBeInTheDocument()
    expect(screen.getByRole('img', { name: /Reached stage 6 of 6: Guarded PR/ })).toBeInTheDocument()
    expect(screen.getByText('Counts cover the 20 pipelines on this page, not all pipelines.')).toBeInTheDocument()
  })

  it('shows a hold-stopped pipeline as held with its recorded reason, never as failed', async () => {
    vi.spyOn(apiClient, 'getPipelines').mockResolvedValue([held])
    renderPage()
    const row = (await screen.findByText('pipe_held_01')).closest('tr') as HTMLElement
    expect(within(row).getByText('Held')).toBeInTheDocument()
    expect(within(row).queryByText('Failed')).not.toBeInTheDocument()
    expect(within(row).getByRole('img', { name: /then held by ADR-0010/ })).toBeInTheDocument()
    fireEvent.click(within(row).getByRole('button', { name: 'pipe_held_01' }))
    expect(screen.getByRole('region', { name: 'Selected pipeline' })).toHaveTextContent(HOLD)
  })

  it('filters by status with counts from the loaded page', async () => {
    vi.spyOn(apiClient, 'getPipelines').mockResolvedValue([...mockPipelineSummaryList, held])
    renderPage()
    await screen.findByText('pipe_held_01')
    const tab = (name: RegExp) => screen.getByRole('button', { name })
    expect(tab(/^All/)).toHaveTextContent('All3')
    expect(tab(/^Held/)).toHaveTextContent('Held1')
    fireEvent.click(tab(/^Held/))
    expect(tab(/^Held/)).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByText('pipe_test_01')).not.toBeInTheDocument()
    expect(screen.getByText('pipe_held_01')).toBeInTheDocument()
  })

  it('explains an empty workspace and links to repositories', async () => {
    vi.spyOn(apiClient, 'getPipelines').mockResolvedValue([])
    renderPage()
    expect(await screen.findByText('No pipelines yet')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Check connected repositories' })).toHaveAttribute('href', '/app/repositories')
  })

  it('shows a failed request as an error, never as an empty list', async () => {
    vi.spyOn(apiClient, 'getPipelines').mockRejectedValue(new ApiError('down', 0, undefined, 'network'))
    renderPage()
    await waitFor(() => expect(screen.getByText('Backend unreachable')).toBeInTheDocument())
    expect(screen.queryByText('No pipelines yet')).not.toBeInTheDocument()
  })
})
