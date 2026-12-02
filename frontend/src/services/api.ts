import axios from 'axios';
import type {
  NodeOverview,
  NodeAlertState,
  MetricRecord,
  DataQuality,
  AnomalyScoreRecord,
  NodeAttributionResponse,
  SimulationStatusResponse,
  SimulationMetricRecord,
  ShadowComparisonSummary,
  ShadowScoreRecord,
} from '../types';

// Empty string enables same-origin relative URLs (/api/...) via Nginx in production
// or Vite dev proxy locally when VITE_API_BASE_URL is unset or "".
const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? '';

const api = axios.create({
  baseURL: API_BASE_URL,
});

export const getNodes = async (): Promise<NodeOverview[]> => {
  const { data } = await api.get<NodeOverview[]>('/api/nodes');
  return data;
};

export const getNode = async (nodeId: string): Promise<NodeOverview> => {
  const { data } = await api.get<NodeOverview>(`/api/nodes/${nodeId}`);
  return data;
};

export const getNodeAlert = async (
  nodeId: string,
  threshold: number = 3,
  scoreMargin?: number
): Promise<NodeAlertState> => {
  const params: Record<string, number> = { threshold };
  if (scoreMargin !== undefined) params.score_margin = scoreMargin;
  const { data } = await api.get<NodeAlertState>(`/api/nodes/${nodeId}/alert`, {
    params,
  });
  return data;
};

export const getLatestMetrics = async (nodeId: string): Promise<MetricRecord> => {
  const { data } = await api.get<MetricRecord>(`/api/nodes/${nodeId}/latest`);
  return data;
};

export const getMetricsHistory = async (
  nodeId: string,
  start?: string,
  end?: string,
  limit?: number
): Promise<MetricRecord[]> => {
  const params: Record<string, string | number> = {};
  if (start) params.start = start;
  if (end) params.end = end;
  if (limit) params.limit = limit;

  const { data } = await api.get<MetricRecord[]>(`/api/nodes/${nodeId}/metrics`, { params });
  return data;
};

export const getNodeScores = async (
  nodeId: string,
  limit: number = 100
): Promise<AnomalyScoreRecord[]> => {
  const { data } = await api.get<AnomalyScoreRecord[]>(`/api/nodes/${nodeId}/scores`, {
    params: { limit },
  });
  return data;
};

export const getDataQuality = async (
  nodeId: string,
  windowHours: number = 24
): Promise<DataQuality> => {
  const { data } = await api.get<DataQuality>(`/api/nodes/${nodeId}/quality`, {
    params: { window_hours: windowHours },
  });
  return data;
};

export const getNodeAttributions = async (nodeId: string): Promise<NodeAttributionResponse> => {
  const { data } = await api.get<NodeAttributionResponse>(`/api/nodes/${nodeId}/attributions`);
  return data;
};

export const getSimulationStatus = async (): Promise<SimulationStatusResponse> => {
  const { data } = await api.get<SimulationStatusResponse>('/api/simulation/status');
  return data;
};

export const startSimulation = async (
  scenario: string,
  durationSeconds: number = 120,
  adminToken?: string
): Promise<SimulationStatusResponse> => {
  const headers: Record<string, string> = {};
  if (adminToken && adminToken.trim()) {
    headers['X-Admin-Token'] = adminToken.trim();
  }
  const { data } = await api.post<SimulationStatusResponse>(
    '/api/simulation/start',
    {
      scenario,
      duration_seconds: durationSeconds,
    },
    { headers }
  );
  return data;
};

export const stopSimulation = async (adminToken?: string): Promise<SimulationStatusResponse> => {
  const headers: Record<string, string> = {};
  if (adminToken && adminToken.trim()) {
    headers['X-Admin-Token'] = adminToken.trim();
  }
  const { data } = await api.post<SimulationStatusResponse>(
    '/api/simulation/stop',
    undefined,
    { headers }
  );
  return data;
};

export const getSimulationMetrics = async (): Promise<SimulationMetricRecord[]> => {
  const { data } = await api.get<SimulationMetricRecord[]>('/api/simulation/metrics');
  return data;
};

export const getNodeShadowSummary = async (nodeId: string): Promise<ShadowComparisonSummary> => {
  const { data } = await api.get<ShadowComparisonSummary>(`/api/nodes/${nodeId}/shadow/summary`);
  return data;
};

export const getNodeShadowScores = async (
  nodeId: string,
  limit: number = 50
): Promise<ShadowScoreRecord[]> => {
  const { data } = await api.get<ShadowScoreRecord[]>(`/api/nodes/${nodeId}/shadow/scores`, {
    params: { limit },
  });
  return data;
};
