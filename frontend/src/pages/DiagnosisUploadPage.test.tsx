import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { diagnosisApi } from '../api/client';
import { diagnosisResultFixture, diagnosisUploadFixture } from '../mocks/fixtures';
import type { DiagnosisUploadResult } from '../types/generated-api';
import DiagnosisUploadPage from './DiagnosisUploadPage';

const Location = () => <div data-testid="location">{useLocation().pathname}</div>;
function setup() {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })}>
    <MemoryRouter initialEntries={['/diagnosis/upload']}><Location /><Routes>
      <Route path="/diagnosis/upload" element={<DiagnosisUploadPage />} />
      <Route path="/diagnosis/:id" element={<div>诊断结果页</div>} />
    </Routes></MemoryRouter>
  </QueryClientProvider>);
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (cause: Error) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => { resolve = resolvePromise; reject = rejectPromise; });
  return { promise, resolve, reject };
}
const upload = (name = 'run.zip') => userEvent.upload(document.querySelector<HTMLInputElement>('input[type="file"]')!, new File(['zip'], name, { type: 'application/zip' }));
const runResponse = { request_id: 'req_run', ...diagnosisResultFixture };
const detected = (id: string, roots?: string[]): DiagnosisUploadResult => ({
  ...diagnosisUploadFixture, diagnosis_id: id,
  detected_run: { ...diagnosisUploadFixture.detected_run, root: id },
  ...(roots === undefined ? {} : { candidate_roots: roots }),
});
afterEach(() => vi.restoreAllMocks());

describe('diagnosis upload sample identity and root selection', () => {
  it('automatically selects the only candidate and sends the ZIP root as a dot', async () => {
    vi.spyOn(diagnosisApi, 'upload').mockResolvedValue(detected('root_sample', ['.']));
    const run = vi.spyOn(diagnosisApi, 'run').mockResolvedValue(runResponse);
    setup(); await upload();
    const start = await screen.findByRole('button', { name: /开始诊断/ });
    expect(start).toBeEnabled();
    expect(screen.getByRole('combobox', { name: '本次诊断目录' })).toBeDisabled();
    fireEvent.click(start);
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/diagnosis/root_sample'));
    expect(run).toHaveBeenCalledExactlyOnceWith({ diagnosis_id: 'root_sample', selected_root: '.' });
  });

  it('requires an explicit choice when the ZIP has multiple candidates', async () => {
    vi.spyOn(diagnosisApi, 'upload').mockResolvedValue(detected('multi_sample', ['relax', 'static']));
    const run = vi.spyOn(diagnosisApi, 'run').mockResolvedValue(runResponse);
    setup(); await upload();
    const start = await screen.findByRole('button', { name: /开始诊断/ });
    expect(start).toBeDisabled();
    fireEvent.click(start); expect(run).not.toHaveBeenCalled();
    fireEvent.mouseDown(screen.getByRole('combobox', { name: '本次诊断目录' }));
    await userEvent.click(await screen.findByTitle('static'));
    expect(start).toBeEnabled(); fireEvent.click(start);
    await waitFor(() => expect(run).toHaveBeenCalledExactlyOnceWith({ diagnosis_id: 'multi_sample', selected_root: 'static' }));
  });

  it('keeps the legacy upload response compatible without inventing a selected root', async () => {
    vi.spyOn(diagnosisApi, 'upload').mockResolvedValue(diagnosisUploadFixture);
    const run = vi.spyOn(diagnosisApi, 'run').mockResolvedValue(runResponse);
    setup(); await upload(); fireEvent.click(await screen.findByRole('button', { name: /开始诊断/ }));
    await waitFor(() => expect(run).toHaveBeenCalledExactlyOnceWith('diag_01'));
  });

  it('invalidates the previous upload immediately, ignores a late upload, and stays empty after a new upload fails', async () => {
    const first = deferred<DiagnosisUploadResult>();
    const second = deferred<DiagnosisUploadResult>();
    vi.spyOn(diagnosisApi, 'upload').mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const run = vi.spyOn(diagnosisApi, 'run');
    setup(); await upload('first.zip');
    expect(await screen.findByText('正在扫描文件...')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新上传' }));
    await upload('second.zip');
    await act(async () => first.resolve(detected('old_sample', ['.'])));
    expect(screen.queryByText('old_sample')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /开始诊断/ })).not.toBeInTheDocument();
    await act(async () => second.reject(new Error('新上传失败')));
    expect(await screen.findByText('新上传失败')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /开始诊断/ })).not.toBeInTheDocument();
    expect(run).not.toHaveBeenCalled();
  });

  it.each([false, true])('does not navigate or show an old run receipt after reupload (old run failed=%s)', async oldFailed => {
    const first = deferred<typeof runResponse>();
    const second = deferred<typeof runResponse>();
    vi.spyOn(diagnosisApi, 'upload').mockResolvedValueOnce(detected('old_sample', ['.'])).mockResolvedValueOnce(detected('new_sample', ['static']));
    const run = vi.spyOn(diagnosisApi, 'run').mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    setup(); await upload('old.zip'); fireEvent.click(await screen.findByRole('button', { name: /开始诊断/ }));
    await waitFor(() => expect(run).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: '重新上传' }));
    expect(screen.queryByRole('button', { name: /开始诊断/ })).not.toBeInTheDocument();
    await upload('new.zip'); fireEvent.click(await screen.findByRole('button', { name: /开始诊断/ }));
    await waitFor(() => expect(run).toHaveBeenCalledTimes(2));
    await act(async () => { if (oldFailed) first.reject(new Error('旧样本运行失败')); else first.resolve(runResponse); });
    expect(screen.getByTestId('location')).toHaveTextContent('/diagnosis/upload');
    expect(screen.queryByText('旧样本运行失败')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /开始诊断/ })).toHaveClass('ant-btn-loading');
    await act(async () => second.resolve(runResponse));
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/diagnosis/new_sample'));
    expect(run).toHaveBeenLastCalledWith({ diagnosis_id: 'new_sample', selected_root: 'static' });
  });

  it('cannot run a detected sample after resetting it or rejecting an oversized replacement', async () => {
    const uploadApi = vi.spyOn(diagnosisApi, 'upload').mockResolvedValue(detected('old_sample', ['.']));
    const run = vi.spyOn(diagnosisApi, 'run');
    setup(); await upload(); await screen.findByRole('button', { name: /开始诊断/ });
    fireEvent.click(screen.getByRole('button', { name: '重新上传' }));
    expect(screen.queryByRole('button', { name: /开始诊断/ })).not.toBeInTheDocument();
    const file = new File(['zip'], 'large.zip', { type: 'application/zip' });
    Object.defineProperty(file, 'size', { value: 101 * 1024 * 1024 });
    await userEvent.upload(document.querySelector<HTMLInputElement>('input[type="file"]')!, file);
    expect(await screen.findByText(/文件超过 100MB 上限/)).toBeInTheDocument();
    expect(uploadApi).toHaveBeenCalledTimes(1); expect(run).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: /开始诊断/ })).not.toBeInTheDocument();
  });
});
