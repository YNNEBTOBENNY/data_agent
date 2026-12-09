import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Card, Collapse, Form, Input, Modal, Radio, Select, Space, Switch, Table, Tabs, Tag, Typography } from 'antd'
import { api, ClarifyResult, Datasource, MultiResult, QueryResult } from './api'
import DashboardPage from './components/DashboardPage'
import ResearchPage from './components/ResearchPage'
import DataSourcePage from './components/DataSourcePage'
import SemanticModelPage from './components/SemanticModelPage'

const CUSTOM = '__custom__'

function isMulti(r: QueryResult | MultiResult): r is MultiResult {
  return 'multi' in r && (r as MultiResult).multi === true
}

interface AgentTrajectory {
  step: number
  tool: string
  args: Record<string, unknown>
  observation: Record<string, unknown>
  reasoning?: string
}

interface AgentResult {
  question: string
  answer: string
  steps: number
  trajectory: AgentTrajectory[]
  result: QueryResult | null
}

export default function App() {
  const [token, setToken] = useState(localStorage.getItem('token'))
  const [datasources, setDatasources] = useState<Datasource[]>([])
  const [result, setResult] = useState<QueryResult | MultiResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [research, setResearch] = useState<{ datasourceId: number; question: string } | null>(null)

  useEffect(() => {
    if (token) api.listDatasources().then(setDatasources).catch(() => {})
  }, [token])

  // 令牌过期时（api 层触发 auth-expired 事件）自动回到登录页
  useEffect(() => {
    const onExpired = () => setToken(null)
    window.addEventListener('auth-expired', onExpired)
    return () => window.removeEventListener('auth-expired', onExpired)
  }, [])

  if (!token) return <LoginPage onLogin={setToken} />

  if (research) {
    return (
      <div style={{ maxWidth: 1200, margin: '0 auto', padding: 24 }}>
        <Typography.Title level={4} style={{ marginTop: 0 }}>Data Agent · 研究</Typography.Title>
        <ResearchPage datasources={datasources} seed={research} onBack={() => setResearch(null)} />
      </div>
    )
  }

  return (
    <div style={{ maxWidth: 1200, margin: '0 auto', padding: 24 }}>
      <Typography.Title level={4} style={{ marginTop: 0 }}>
        Data Agent
      </Typography.Title>
      <Tabs
        items={[
          {
            key: 'query',
            label: '查询',
            children: <QueryTab datasources={datasources} result={result} setResult={setResult} loading={loading} setLoading={setLoading} error={error} setError={setError} onResearch={(q, dsId) => setResearch({ datasourceId: dsId, question: q })} />,
          },
          { key: 'dashboard', label: '看板', children: <DashboardPage /> },
          {
            key: 'admin',
            label: '管理',
            children: (
              <Tabs
                size="small"
                items={[
                  { key: 'datasources', label: '数据源', children: <DataSourcePage /> },
                  { key: 'semantic', label: '语义模型', children: <SemanticModelPage /> },
                ]}
              />
            ),
          },
        ]}
      />
    </div>
  )
}

function QueryTab({
  datasources, result, setResult, loading, setLoading, error, setError, onResearch,
}: {
  datasources: Datasource[]
  result: QueryResult | MultiResult | null
  setResult: (r: QueryResult | MultiResult | null) => void
  loading: boolean
  setLoading: (b: boolean) => void
  error: string
  setError: (e: string) => void
  onResearch: (q: string, dsId: number) => void
}) {
  const [agentMode, setAgentMode] = useState(false)
  const [agentResult, setAgentResult] = useState<AgentResult | null>(null)
  const [lastQuery, setLastQuery] = useState<{ question: string; dsId: number } | null>(null)
  const [clarify, setClarify] = useState<ClarifyResult | null>(null)
  const [clarifyAnswers, setClarifyAnswers] = useState<Record<number, string>>({})
  const [customInputs, setCustomInputs] = useState<Record<number, string>>({})
  const [agentClarify, setAgentClarify] = useState<{ question: string; options: string[] } | null>(null)
  const [agentClarifyAnswer, setAgentClarifyAnswer] = useState('')
  const [agentClarifyCustom, setAgentClarifyCustom] = useState('')
  const [streamStatus, setStreamStatus] = useState('')
  const abortRef = useRef<AbortController | null>(null)

  const onQuery = async (question: string, dsId: number, useAgent: boolean) => {
    setLoading(true)
    setError('')
    setAgentResult(null)
    setClarify(null)
    setAgentClarify(null)
    setAgentClarifyAnswer('')
    setStreamStatus('')
    setResult(null)
    setLastQuery({ question, dsId })
    const controller = new AbortController()
    abortRef.current = controller
    try {
      if (useAgent) {
        setAgentResult({ question, answer: '', steps: 0, trajectory: [], result: null })
        await api.agentQueryStream(
          question,
          dsId,
          (type, data) => {
            if (type === 'status') {
              const st = data as { phase?: string }
              if (st.phase === 'start') setStreamStatus('Agent 规划中…')
              else if (st.phase === 'thinking') setStreamStatus('Agent 思考中…')
            } else if (type === 'step') {
              setAgentResult((prev) =>
                prev ? { ...prev, trajectory: [...prev.trajectory, data as AgentTrajectory] } : prev,
              )
            } else if (type === 'result') {
              setStreamStatus('')
              const r = data as AgentResult
              setAgentResult(r)
              setResult(r.result)
            } else if (type === 'clarify') {
              setStreamStatus('')
              setAgentClarify(data as { question: string; options: string[] })
            } else if (type === 'error') {
              setStreamStatus('')
              setError(String(data))
              setResult(null)
            }
          },
          controller.signal,
        )
      } else {
        await api.queryStream(
          question,
          dsId,
          (type, data) => {
            if (type === 'status') {
              const st = data as { phase?: string; reasoning?: string }
              if (st.phase === 'thinking') setStreamStatus('模型思考中…')
              else if (st.phase === 'intent_done') setStreamStatus('正在编译并执行…')
            } else if (type === 'result') {
              setStreamStatus('')
              if ((data as ClarifyResult)?.needs_clarification) {
                setClarify(data as ClarifyResult)
                setResult(null)
              } else {
                setResult(data as QueryResult)
              }
            } else if (type === 'error') {
              setStreamStatus('')
              setError(String(data))
              setResult(null)
            }
          },
          controller.signal,
        )
      }
    } catch (e: any) {
      if (controller.signal.aborted || e?.name === 'AbortError') {
        setStreamStatus('已停止（后台任务可能仍在执行）')
      } else {
        setError(e?.message ?? String(e))
        setResult(null)
      }
    } finally {
      setLoading(false)
      abortRef.current = null
    }
  }

  const stopQuery = () => {
    abortRef.current?.abort()
  }

  const submitClarify = async () => {
    if (!clarify || !lastQuery) return
    const answers = clarify.questions.map((q, i) => {
      const sel = clarifyAnswers[i]
      const val = sel === CUSTOM ? (customInputs[i] || '') : (sel || '（未回答）')
      return `「${q.question}」=${val}`
    })
    const newQuestion = `${lastQuery.question}（澄清：${answers.join('；')}）`
    setClarify(null)
    setClarifyAnswers({})
    setCustomInputs({})
    await onQuery(newQuestion, lastQuery.dsId, agentMode)
  }

  const submitAgentClarify = async () => {
    if (!agentClarify || !lastQuery) return
    const sel = agentClarifyAnswer
    const ans = sel === CUSTOM ? (agentClarifyCustom || '') : (sel || agentClarify.options[0] || '')
    const newQuestion = `${lastQuery.question}（澄清：${agentClarify.question}=${ans}）`
    setAgentClarify(null)
    setAgentClarifyAnswer('')
    setAgentClarifyCustom('')
    await onQuery(newQuestion, lastQuery.dsId, true)
  }

  return (
    <>
      <Card>
        <QueryForm
          datasources={datasources}
          onQuery={onQuery}
          loading={loading}
          onStop={stopQuery}
          agentMode={agentMode}
          setAgentMode={setAgentMode}
        />
      </Card>

      {streamStatus && (
        <Alert type="info" message={streamStatus} style={{ marginTop: 16 }} />
      )}

      {error && <Alert type="error" message={error} style={{ marginTop: 16 }} />}

      {clarify && (
        <Card title="需要澄清" size="small" style={{ marginTop: 16, background: '#fff7e6' }}>
          {clarify.questions.map((q, i) => (
            <div key={i} style={{ marginBottom: 12 }}>
              <Typography.Text strong>{i + 1}. {q.question}</Typography.Text>
              <div style={{ marginTop: 6 }}>
                {q.options && q.options.length > 0 ? (
                  <>
                    <Radio.Group
                      onChange={(e) => setClarifyAnswers((prev) => ({ ...prev, [i]: e.target.value }))}
                      value={clarifyAnswers[i]}
                    >
                      <Space direction="vertical">
                        {q.options.map((opt) => (
                          <Radio key={opt} value={opt}>{opt}</Radio>
                        ))}
                        <Radio value={CUSTOM}>其他（手动填写）</Radio>
                      </Space>
                    </Radio.Group>
                    {clarifyAnswers[i] === CUSTOM && (
                      <Input
                        placeholder="请手动声明具体维度"
                        value={customInputs[i] || ''}
                        onChange={(e) => setCustomInputs((prev) => ({ ...prev, [i]: e.target.value }))}
                        style={{ maxWidth: 420, marginTop: 8 }}
                      />
                    )}
                  </>
                ) : (
                  <Input
                    placeholder="请补充说明"
                    value={clarifyAnswers[i] || ''}
                    onChange={(e) => setClarifyAnswers((prev) => ({ ...prev, [i]: e.target.value }))}
                    style={{ maxWidth: 420 }}
                  />
                )}
              </div>
            </div>
          ))}
          <Button type="primary" onClick={submitClarify} loading={loading}>
            提交澄清
          </Button>
        </Card>
      )}

      <Modal
        open={!!agentClarify}
        title="Agent 需要澄清"
        onOk={submitAgentClarify}
        onCancel={() => { setAgentClarify(null); setAgentClarifyAnswer('') }}
        okText="确认"
        cancelText="取消"
        destroyOnClose
      >
        {agentClarify && (
          <>
            <Typography.Paragraph>{agentClarify.question}</Typography.Paragraph>
            {agentClarify.options && agentClarify.options.length > 0 ? (
              <>
                <Radio.Group onChange={(e) => setAgentClarifyAnswer(e.target.value)} value={agentClarifyAnswer}>
                  <Space direction="vertical">
                    {agentClarify.options.map((opt) => (
                      <Radio key={opt} value={opt}>{opt}</Radio>
                    ))}
                    <Radio value={CUSTOM}>其他（手动填写）</Radio>
                  </Space>
                </Radio.Group>
                {agentClarifyAnswer === CUSTOM && (
                  <Input
                    placeholder="请手动声明具体维度"
                    value={agentClarifyCustom}
                    onChange={(e) => setAgentClarifyCustom(e.target.value)}
                    style={{ marginTop: 8 }}
                  />
                )}
              </>
            ) : (
              <Input
                placeholder="请补充说明"
                value={agentClarifyAnswer}
                onChange={(e) => setAgentClarifyAnswer(e.target.value)}
              />
            )}
          </>
        )}
      </Modal>

      {agentResult && (
        <Card title="Agent 轨迹" size="small" style={{ marginTop: 16, background: '#f0f5ff' }}>
          <Typography.Paragraph>
            <Tag color="blue">共 {agentResult.steps} 步</Tag> {agentResult.answer}
          </Typography.Paragraph>
          {agentResult.trajectory.map((t) => (
            <div key={t.step} style={{ marginBottom: 8 }}>
              <Tag color="geekblue">步骤 {t.step}</Tag>
              <Tag>{t.tool}</Tag>
              {t.observation?.ok === true ? (
                <Typography.Text type="secondary">
                  {t.observation?.row_count != null ? `返回 ${t.observation.row_count} 行` : '成功'}
                </Typography.Text>
              ) : t.observation?.error ? (
                <Typography.Text type="danger">{String(t.observation.error).slice(0, 80)}</Typography.Text>
              ) : t.tool === 'ask_user' ? (
                <Typography.Text>追问：{String(t.observation?.clarify || '')}</Typography.Text>
              ) : null}
              {t.reasoning && (
                <div style={{ marginTop: 4, fontSize: 12, color: '#888' }}>
                  <Typography.Text type="secondary">思考：</Typography.Text>
                  {t.reasoning.slice(0, 200)}
                </div>
              )}
            </div>
          ))}
        </Card>
      )}

      {result && (isMulti(result) ? (
        <Card title={`查询结果（已拆分为 ${result.steps.length} 步）`} style={{ marginTop: 16 }}>
          {result.steps.map((s) => (
            <div key={s.step} style={{ marginBottom: 20, borderBottom: '1px dashed #eee', paddingBottom: 16 }}>
              <Typography.Title level={5} style={{ marginTop: 0 }}>
                第 {s.step} 步 · {s.question} <Tag color="geekblue">{s.op}</Tag>
              </Typography.Title>
              <ResultCard result={s.result} />
            </div>
          ))}
          {lastQuery && (
            <Button type="dashed" style={{ marginTop: 12 }} onClick={() => onResearch(lastQuery.question, lastQuery.dsId)}>
              继续研究这个问题 →
            </Button>
          )}
        </Card>
      ) : (
        <Card title="查询结果" style={{ marginTop: 16 }}>
          <ResultCard result={result} />
          {lastQuery && (
            <Button type="dashed" style={{ marginTop: 12 }} onClick={() => onResearch(lastQuery.question, lastQuery.dsId)}>
              继续研究这个问题 →
            </Button>
          )}
        </Card>
      ))}
    </>
  )
}

function ResultCard({ result }: { result: QueryResult | ClarifyResult }) {
  if ('needs_clarification' in result && result.needs_clarification) {
    return <Alert type="warning" message="需要澄清" description={result.questions.map((q) => q.question).join('；')} />
  }
  const r = result as QueryResult
  if (r.error) {
    return <Alert type="error" message="本步执行失败" description={String(r.error)} />
  }
  return (
    <>
      {r.analysis && (
        <Alert
          type="success"
          style={{ marginBottom: 12 }}
          message="分析结论"
          description={
            <>
              <Typography.Text strong style={{ fontSize: 15 }}>{r.analysis.conclusion}</Typography.Text>
              <div style={{ marginTop: 6, color: '#888' }}>
                {Object.entries(r.analysis.facts).map(([k, v]) => `${k}: ${v}`).join(' · ')}
              </div>
            </>
          }
        />
      )}
      {r.reasoning && (
        <Collapse
          style={{ marginBottom: 12 }}
          items={[
            {
              key: 'reasoning',
              label: <Typography.Text type="secondary">模型思考过程</Typography.Text>,
              children: (
                <pre style={{ whiteSpace: 'pre-wrap', margin: 0, fontSize: 12, color: '#555' }}>
                  {r.reasoning}
                </pre>
              ),
            },
          ]}
        />
      )}
      <Typography.Paragraph>
        语义模型：<Typography.Text code>{r.semantic_model_name}</Typography.Text> v
        {r.semantic_model_version} · 来源：
        <Typography.Text code>{r.source}</Typography.Text> · 口径：
        {r.caliber_source}
        {r.corrected && ` · 已自动纠错 ${r.correction_count} 次`}
      </Typography.Paragraph>
      {r.sql && (
        <>
          <Typography.Text strong>SQL</Typography.Text>
          <pre style={{ background: '#f6f6f6', padding: 12, borderRadius: 6, overflowX: 'auto' }}>
            {r.sql}
          </pre>
        </>
      )}
      {r.analysis ? (
        <Collapse
          style={{ marginTop: 8 }}
          items={[
            {
              key: 'detail',
              label: (
                <Typography.Text strong>
                  明细数据（{r.row_count} 行{r.truncated ? '，已截断' : ''}）
                </Typography.Text>
              ),
              children: (
                <Table
                  size="small"
                  bordered
                  dataSource={r.rows.map((row, i) => ({ key: i, ...rowToObj(r.columns, row) }))}
                  columns={r.columns.map((c) => ({ title: c, dataIndex: c }))}
                  pagination={{ pageSize: 50 }}
                  scroll={{ x: 'max-content' }}
                />
              ),
            },
          ]}
        />
      ) : (
        <>
          <Typography.Text strong>结果（{r.row_count} 行{r.truncated ? '，已截断' : ''}）</Typography.Text>
          <Table
            style={{ marginTop: 8 }}
            size="small"
            bordered
            dataSource={r.rows.map((row, i) => ({ key: i, ...rowToObj(r.columns, row) }))}
            columns={r.columns.map((c) => ({ title: c, dataIndex: c }))}
            pagination={{ pageSize: 50 }}
            scroll={{ x: 'max-content' }}
          />
        </>
      )}
    </>
  )
}

function rowToObj(columns: string[], row: unknown[]) {
  const obj: Record<string, unknown> = {}
  columns.forEach((c, i) => (obj[c] = row[i]))
  return obj
}

function QueryForm({
  datasources,
  onQuery,
  loading,
  onStop,
  agentMode,
  setAgentMode,
}: {
  datasources: Datasource[]
  onQuery: (q: string, dsId: number, useAgent: boolean) => void
  loading: boolean
  onStop: () => void
  agentMode: boolean
  setAgentMode: (b: boolean) => void
}) {
  const [form] = Form.useForm()
  return (
    <Form
      form={form}
      layout="vertical"
      onFinish={(v) => onQuery(v.question, v.datasource_id, agentMode)}
      initialValues={{ datasource_id: datasources[0]?.id }}
    >
      <Form.Item label="数据源" name="datasource_id" rules={[{ required: true }]}>
        <Select
          options={datasources.map((d) => ({ value: d.id, label: `${d.name} (${d.type})` }))}
          placeholder="选择数据源"
        />
      </Form.Item>
      <Form.Item label="用自然语言提问" name="question" rules={[{ required: true }]}>
        <Input.TextArea rows={2} placeholder="例如：各卖家州的营收是多少？" />
      </Form.Item>
      <Space>
        <Button type="primary" htmlType="submit" loading={loading}>
          查询
        </Button>
        {loading && (
          <Button danger onClick={onStop}>
            停止
          </Button>
        )}
        <Space size={4}>
          <Switch checked={agentMode} onChange={setAgentMode} size="small" />
          <Typography.Text type="secondary">Agent 模式（自主决策 + 轨迹可见）</Typography.Text>
        </Space>
      </Space>
    </Form>
  )
}

function LoginPage({ onLogin }: { onLogin: (token: string) => void }) {
  const [err, setErr] = useState('')
  return (
    <div style={{ maxWidth: 400, margin: '120px auto', padding: 24 }}>
      <Typography.Title level={3}>Data Agent 登录</Typography.Title>
      <Space direction="vertical" style={{ width: '100%' }}>
        <Input id="u" placeholder="用户名" />
        <Input.Password id="p" placeholder="密码" />
        {err && <Alert type="error" message={err} />}
        <Button
          type="primary"
          block
          onClick={async () => {
            const u = (document.getElementById('u') as HTMLInputElement).value
            const p = (document.getElementById('p') as HTMLInputElement).value
            try {
              const r = await api.login(u, p)
              localStorage.setItem('token', r.token)
              onLogin(r.token)
            } catch (e: any) {
              setErr(e?.response?.data?.detail ?? String(e))
            }
          }}
        >
          登录
        </Button>
      </Space>
    </div>
  )
}
