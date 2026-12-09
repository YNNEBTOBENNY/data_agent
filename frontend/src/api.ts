import axios from 'axios'

const client = axios.create({ baseURL: '/api' })

client.interceptors.request.use((config) => {
  const token = localStorage.getItem('token')
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

// 401 统一处理：令牌过期/无效时，清除本地 token 并跳回登录页
client.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error?.response?.status === 401) {
      localStorage.removeItem('token')
      // 若非登录/注册接口的 401（如口令错误），也一并清理并回到登录
      if (!error.config?.url?.includes('/auth/login') && !error.config?.url?.includes('/auth/register')) {
        window.dispatchEvent(new Event('auth-expired'))
      }
    }
    return Promise.reject(error)
  },
)

export interface QueryResult {
  sql: string
  columns: string[]
  rows: unknown[][]
  row_count: number
  truncated: boolean
  source: string
  caliber_source: string
  semantic_model_name: string
  semantic_model_version: number | null
  join_path: string
  corrected: boolean
  correction_count: number
  reasoning?: string | null
  error?: string
  analysis?: {
    type: string
    conclusion: string
    facts: Record<string, unknown>
    supporting?: Record<string, unknown>
  }
}

export interface MultiStep {
  step: number
  question: string
  op: string
  result: QueryResult | ClarifyResult
}

export interface MultiResult {
  multi: true
  steps: MultiStep[]
}

export interface ClarifyQuestion {
  question: string
  options: string[]
  slot: string
}

export interface ClarifyResult {
  needs_clarification: true
  questions: ClarifyQuestion[]
  reasoning?: string | null
}

export interface Datasource {
  id: number
  name: string
  type: string
  host: string
  port: number
  db_name: string
  timezone?: string
  timezone_verified?: boolean
  status: string
}

export interface SemanticModel {
  id: number
  name: string
  datasource_id: number
  table_name: string
  yaml_content: string
  version: number
  status: string
}

export interface ChartRender {
  id: number
  name: string
  chart_type: string
  status: string
  columns?: string[]
  rows?: unknown[][]
  row_count?: number
  error?: string
}

async function streamSSE(
  path: string,
  body: Record<string, unknown>,
  onEvent: (type: string, data: unknown) => void,
  signal: AbortSignal,
): Promise<void> {
  const token = localStorage.getItem('token')
  const resp = await fetch(`/api${path}`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
    signal,
  })
  if (resp.status === 401) {
    localStorage.removeItem('token')
    window.dispatchEvent(new Event('auth-expired'))
    throw new Error('未登录')
  }
  if (!resp.ok) {
    const text = await resp.text()
    throw new Error(text)
  }
  const reader = resp.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let eventType = 'message'
  const dataLines: string[] = []
  const flush = () => {
    if (dataLines.length) {
      const raw = dataLines.join('\n')
      let data: unknown = raw
      try {
        data = JSON.parse(raw)
      } catch {
        /* 非 JSON 按字符串 */
      }
      onEvent(eventType, data)
      dataLines.length = 0
    }
    eventType = 'message'
  }
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = lines.pop() ?? ''
    for (const line of lines) {
      if (line.startsWith('event:')) {
        flush()
        eventType = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim())
      } else if (line === '') {
        flush()
      }
    }
  }
  flush()
}

export const api = {
  login: (username: string, password: string) =>
    client.post('/auth/login', null, { params: { username, password } }).then((r) => r.data),

  register: (username: string, password: string, role = 'member') =>
    client.post('/auth/register', null, { params: { username, password, role } }).then((r) => r.data),

  listDatasources: () => client.get<Datasource[]>('/datasources').then((r) => r.data),

  createDatasource: (body: Record<string, unknown>) =>
    client.post('/datasources', body).then((r) => r.data),

  deleteDatasource: (id: number) => client.delete(`/datasources/${id}`).then((r) => r.data),

  collectMetadata: (id: number) => client.post(`/datasources/${id}/collect`).then((r) => r.data),

  verifyTimezone: (id: number) => client.post(`/datasources/${id}/verify-timezone`).then((r) => r.data),

  listSemanticModels: () => client.get<SemanticModel[]>('/semantic').then((r) => r.data),

  getModelFields: (name: string) =>
    client.get<{ measures: string[]; dimensions: string[] }>('/semantic/fields', { params: { name } }).then((r) => r.data),

  createSemanticModel: (body: { name: string; datasource_id: number; table_name: string; yaml_content: string }) =>
    client.post('/semantic', body).then((r) => r.data),

  validateSemanticModel: (id: number) =>
    client.get(`/semantic/${id}/validate`).then((r) => r.data),

  deleteSemanticModel: (id: number) => client.delete(`/semantic/${id}`).then((r) => r.data),

  generateSkeleton: (datasourceId: number) =>
    client.post('/semantic/generate-skeleton', { datasource_id: datasourceId }).then((r) => r.data),

  importDict: (datasourceId: number, rawText: string) =>
    client.post('/semantic/import-dict', { datasource_id: datasourceId, raw_text: rawText }).then((r) => r.data),

  query: (question: string, datasourceId: number) =>
    client
      .post<QueryResult | ClarifyResult>('/query', { question, datasource_id: datasourceId, dialect: 'mysql' })
      .then((r) => r.data),

  queryStream: async (
    question: string,
    datasourceId: number,
    onEvent: (type: string, data: unknown) => void,
    signal: AbortSignal,
  ): Promise<void> => {
    await streamSSE('/query/stream', { question, datasource_id: datasourceId, dialect: 'mysql' }, onEvent, signal)
  },

  agentQueryStream: async (
    question: string,
    datasourceId: number,
    onEvent: (type: string, data: unknown) => void,
    signal: AbortSignal,
  ): Promise<void> => {
    await streamSSE('/agent/query/stream', { question, datasource_id: datasourceId }, onEvent, signal)
  },

  agentQuery: (question: string, datasourceId: number) =>
    client
      .post<{
        question: string
        answer: string
        steps: number
        trajectory: { step: number; tool: string; args: Record<string, unknown>; observation: Record<string, unknown>; reasoning?: string }[]
        result: QueryResult | null
      }>('/agent/query', null, { params: { question, datasource_id: datasourceId } })
      .then((r) => r.data),

  previewChart: (chart: {
    name: string
    chart_type: string
    datasource_id: number
    semantic_model_name: string
    intent: Record<string, unknown>
  }) => client.post('/dashboard/chart/preview', chart).then((r) => r.data),

  createDashboard: (body: {
    name: string
    charts: {
      name: string
      chart_type: string
      datasource_id: number
      semantic_model_name: string
      intent: Record<string, unknown>
    }[]
  }) => client.post('/dashboard', body).then((r) => r.data),

  listDashboards: () => client.get<{ id: number; name: string }[]>('/dashboard').then((r) => r.data),

  openDashboard: (id: number) =>
    client.get<{ id: number; name: string; charts: ChartRender[] }>(`/dashboard/${id}`).then((r) => r.data),

  drillChart: (chartId: number, dimension: string, value: string, baseFilters: Record<string, unknown>[]) =>
    client
      .post<{ dimension: string; filters: Record<string, unknown>[]; sql: string; columns: string[]; rows: unknown[][]; row_count: number }>(
        `/dashboard/chart/${chartId}/drill`,
        { dimension, value, base_filters: baseFilters },
      )
      .then((r) => r.data),

  createResearch: (topic: string, datasourceId: number) =>
    client.post('/research', null, { params: { topic, datasource_id: datasourceId } }).then((r) => r.data),

  runResearchRound: (sessionId: number, question: string, action = 'execute') =>
    client
      .post(`/research/${sessionId}/round`, null, { params: { question, action } })
      .then((r) => r.data),

  convergeResearch: (sessionId: number) =>
    client.post(`/research/${sessionId}/converge`).then((r) => r.data),

  getResearch: (sessionId: number) => client.get(`/research/${sessionId}`).then((r) => r.data),

  exportResearch: (sessionId: number, format: 'markdown' | 'word') =>
    client.get(`/research/${sessionId}/export`, { params: { format }, responseType: 'blob' }).then((r) => r.data),
}
