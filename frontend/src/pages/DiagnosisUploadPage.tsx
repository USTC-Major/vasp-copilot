// ============================================================
// DiagnosisUploadPage — 上传已有计算目录 zip
// ============================================================

import React, { useState, useCallback, useEffect, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button, Alert, Select } from 'antd';
import { PlayCircleOutlined } from '@ant-design/icons';
import DiagnosisUploadPanel from '../components/diagnosis/DiagnosisUploadPanel';
import ErrorAlert from '../components/common/ErrorAlert';
import { useDiagnosisRun } from '../hooks/useApi';
import type { DetectedRun } from '../types/generated-api';
import '../components/diagnosis/scientific-diagnosis.css';

const DiagnosisUploadPage: React.FC = () => {
  const navigate = useNavigate();
  const [diagnosisId, setDiagnosisId] = useState<string | null>(null);
  const [detected, setDetected] = useState<DetectedRun | null>(null);
  const [candidateRoots, setCandidateRoots] = useState<string[] | undefined>();
  const [selectedRoot, setSelectedRoot] = useState<string>();
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState<Error | null>(null);
  const generation = useRef(0);
  const runToken = useRef<number | null>(null);
  const mounted = useRef(true);

  const runMutation = useDiagnosisRun();
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; generation.current += 1; };
  }, []);

  const handleReset = useCallback(() => {
    generation.current += 1;
    runToken.current = null;
    setDiagnosisId(null); setDetected(null); setCandidateRoots(undefined); setSelectedRoot(undefined);
    setRunning(false); setRunError(null); runMutation.reset();
  }, [runMutation]);

  const handleDetected = useCallback((id: string, detectedRun: DetectedRun, roots?: string[]) => {
    const candidates = roots === undefined ? undefined : [...new Set(roots.map(root => root || '.'))];
    setDiagnosisId(id);
    setDetected(detectedRun);
    setCandidateRoots(candidates);
    setSelectedRoot(candidates?.length === 1 ? candidates[0] : undefined);
  }, []);

  const handleStartDiagnosis = useCallback(async () => {
    if (!diagnosisId || !detected || runToken.current !== null ||
        (candidateRoots !== undefined && (!selectedRoot || !candidateRoots.includes(selectedRoot)))) return;
    const current = generation.current;
    runToken.current = current;
    setRunning(true); setRunError(null);
    try {
      await runMutation.mutateAsync(candidateRoots === undefined ? diagnosisId : { diagnosis_id: diagnosisId, selected_root: selectedRoot });
      if (mounted.current && current === generation.current) navigate(`/diagnosis/${diagnosisId}`);
    } catch (cause) {
      if (mounted.current && current === generation.current) setRunError(cause instanceof Error ? cause : new Error('诊断失败，请重试。'));
    } finally {
      if (mounted.current && current === generation.current) { runToken.current = null; setRunning(false); }
    }
  }, [diagnosisId, detected, candidateRoots, selectedRoot, runMutation, navigate]);

  return (
    <div className="diagnosis-page diagnosis-upload-page">
      <header className="diagnosis-heading">
        <h1>诊断计算</h1>
        <p>上传已有计算目录，检查输出文件、问题与诊断证据。</p>
      </header>

      <DiagnosisUploadPanel onDetected={handleDetected} onReset={handleReset} />

      {detected && (
        <div className="diagnosis-start">
          <Alert
            type={candidateRoots?.length === 0 ? 'warning' : 'success'}
            showIcon
            message={candidateRoots?.length === 0 ? '未发现可诊断的计算目录，请重新上传' : candidateRoots && candidateRoots.length > 1 ? '检测到多个计算目录，请先选择本次诊断目录' : '文件检测完成，点击开始诊断'}
            style={{ marginBottom: 16 }}
          />
          {candidateRoots && candidateRoots.length > 0 && <label style={{ display: 'block', marginBottom: 16 }}>
            本次诊断目录
            <Select aria-label="本次诊断目录" style={{ display: 'block', width: '100%', maxWidth: 560 }}
              placeholder="选择一个计算目录" value={selectedRoot} disabled={running || candidateRoots.length === 1}
              onChange={setSelectedRoot} options={candidateRoots.map(root => ({ value: root, label: root === '.' ? '.（ZIP 根目录）' : root }))} />
          </label>}
          <Button
            type="primary"
            size="large"
            icon={<PlayCircleOutlined />}
            onClick={handleStartDiagnosis}
            disabled={candidateRoots !== undefined && (!selectedRoot || !candidateRoots.includes(selectedRoot))}
            loading={running}
          >
            开始诊断
          </Button>
        </div>
      )}

      {runError && (
        <div style={{ marginTop: 16 }}>
          <ErrorAlert error={runError} onRetry={() => setRunError(null)} />
        </div>
      )}
    </div>
  );
};

export default DiagnosisUploadPage;
