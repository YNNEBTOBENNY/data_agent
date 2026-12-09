import { useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { api, Datasource, SemanticModel } from '../api'

const YAML_PLACEHOLDER = `model: order_items
table: order_items
measures:
  - business_name: 营收
    expression: SUM(price)
  - business_name: 卖家数
    expression: COUNT(DISTINCT seller_id)
dimensions:
  - business_name: 卖家州
    physical: seller_state
    hierarchy: [卖家州, 卖家城市]
joins:
  - model: sellers
    key: seller_id`

export default function SemanticModelPage() {
  const [models, setModels] = useState<SemanticModel[]>([])
  const [datasources, setDatasources] = useState<Datasource[]>([])
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<SemanticModel | null>(null)
  const [fields, setFields] = useState<{ measures: string[]; dimensions: string[] } | null>(null)
  const [fieldsName, setFieldsName] = useState('')
  const [error, setError] = useState('')
  const [form] = Form.useForm()

  const [skeletonModal, setSkeletonModal] = useState(false)
  const [skeletonGroups, setSkeletonGroups] = useState<{ table: string; yaml: string }[]>([])
  const [dictModal, setDictModal] = useState(false)
  const [dictText, setDictText] = useState('')
  const [dictGroups, setDictGroups] = useState<{ table: string; yaml: string }[]>([])
  const [dictReport, setDictReport] = useState<{ table: string; column: string; status: string; reason: string }[]>([])

  const load = () => {
    api.listSemanticModels().then(setModels)
    api.listDatasources().then(setDatasources)
  }
  useEffect(load, [])

  const onCreate = async (values: any) => {
    setError('')
    try {
      const r = await api.createSemanticModel(values)
      message.success(`已保存「${values.name}」 v${r.version}`)
      setModalOpen(false)
      form.resetFields()
      setEditing(null)
      load()
    } catch (e: any) {
      setError(e?.response?.data?.detail ?? String(e))
    }
  }

  const onEdit = (m: SemanticModel) => {
    setEditing(m)
    form.setFieldsValue({
      name: m.name,
      datasource_id: m.datasource_id,
      table_name: m.table_name,
      yaml_content: m.yaml_content,
    })
    setError('')
    setModalOpen(true)
  }

  const onPreviewFields = async (name: string) => {
    try {
      const f = await api.getModelFields(name)
      setFields(f)
      setFieldsName(name)
    } catch (e: any) {
      message.error(e?.response?.data?.detail ?? String(e))
    }
  }

  const _fillYaml = (table: string, yaml: string) => {
    form.setFieldsValue({ name: table, table_name: table, yaml_content: yaml })
  }

  const onGenerateSkeleton = async () => {
    const dsId = form.getFieldValue('datasource_id')
    if (!dsId) {
      message.warning('请先选择数据源')
      return
    }
    try {
      const r = await api.generateSkeleton(dsId)
      setSkeletonGroups(r.groups || [])
      setSkeletonModal(true)
    } catch (e: any) {
      message.error(e?.response?.data?.detail ?? String(e))
    }
  }

  const onImportDict = async () => {
    const dsId = form.getFieldValue('datasource_id')
    if (!dsId) {
      message.warning('请先选择数据源')
      return
    }
    if (!dictText.trim()) {
      message.warning('请先粘贴字典内容')
      return
    }
    try {
      const r = await api.importDict(dsId, dictText)
      setDictGroups(r.groups || [])
      setDictReport(r.report || [])
    } catch (e: any) {
      message.error(e?.response?.data?.detail ?? String(e))
    }
  }

  const columns = [
    { title: '名称', dataIndex: 'name' },
    {
      title: '版本',
      dataIndex: 'version',
      render: (v: number) => <Tag>v{v}</Tag>,
    },
    {
      title: '状态',
      dataIndex: 'status',
      render: (s: string) => <Tag color={s === 'active' ? 'green' : 'orange'}>{s}</Tag>,
    },
    {
      title: '操作',
      render: (_: any, r: SemanticModel) => (
        <Space>
          <Button size="small" onClick={() => onPreviewFields(r.name)}>字段</Button>
          <Button size="small" onClick={() => onEdit(r)}>编辑</Button>
          <Popconfirm
            title="确定删除？会连带其口径定义一起删除"
            onConfirm={async () => {
              await api.deleteSemanticModel(r.id)
              message.success('已删除')
              load()
            }}
          >
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  return (
    <div>
      <Card
        title="语义模型管理（管理员）"
        size="small"
        extra={
          <Button
            type="primary"
            onClick={() => {
              setEditing(null)
              form.resetFields()
              setError('')
              setModalOpen(true)
            }}
          >
            新建语义模型
          </Button>
        }
      >
        <Table rowKey="id" size="small" columns={columns} dataSource={models} pagination={false} />
        {fields && (
          <div style={{ marginTop: 12, background: '#fafafa', padding: 12, borderRadius: 6 }}>
            <Typography.Text strong>「{fieldsName}」字段预览</Typography.Text>
            <div style={{ marginTop: 4 }}>度量：{fields.measures.join('、') || '（无）'}</div>
            <div>维度：{fields.dimensions.join('、') || '（无）'}</div>
          </div>
        )}
      </Card>

      <Modal
        title={editing ? `编辑语义模型：${editing.name}` : '新建语义模型'}
        open={modalOpen}
        onCancel={() => {
          setModalOpen(false)
          setError('')
        }}
        onOk={() => form.submit()}
        okText="保存"
        width={760}
      >
        <Form form={form} layout="vertical" onFinish={onCreate}>
          <Form.Item label="模型名" name="name" rules={[{ required: true }]}>
            <Input placeholder="须与 YAML 中 model: 一致" />
          </Form.Item>
          <Form.Item label="数据源" name="datasource_id" rules={[{ required: true }]}>
            <Select
              options={datasources.map((d) => ({ value: d.id, label: `${d.name} (${d.type})` }))}
              placeholder="选择数据源"
            />
          </Form.Item>
          <Form.Item label="物理表名" name="table_name">
            <Input placeholder="如 order_items" />
          </Form.Item>
          <Form.Item label="YAML 定义" name="yaml_content" rules={[{ required: true }]}>
            <Input.TextArea rows={14} placeholder={YAML_PLACEHOLDER} style={{ fontFamily: 'monospace' }} />
          </Form.Item>
          <Space style={{ marginBottom: 12 }}>
            <Button size="small" onClick={onGenerateSkeleton}>从数据源生成骨架</Button>
            <Button size="small" onClick={() => setDictModal(true)}>导入字典</Button>
          </Space>
          {editing && (
            <Alert type="info" message="同名模型保存会版本 +1，历史看板仍按保存时的快照编译" style={{ marginBottom: 12 }} />
          )}
          {error && <Alert type="error" message={error} style={{ marginBottom: 12 }} />}
        </Form>
      </Modal>

      <Modal
        title="选择要生成骨架的表"
        open={skeletonModal}
        onCancel={() => setSkeletonModal(false)}
        footer={null}
        width={420}
      >
        <Space direction="vertical" style={{ width: '100%' }}>
          {skeletonGroups.map((g) => (
            <Button
              key={g.table}
              block
              onClick={() => {
                _fillYaml(g.table, g.yaml)
                setSkeletonModal(false)
              }}
            >
              {g.table}
            </Button>
          ))}
          {skeletonGroups.length === 0 && <Typography.Text type="secondary">该数据源还没有采集元数据</Typography.Text>}
        </Space>
      </Modal>

      <Modal
        title="导入字典"
        open={dictModal}
        onCancel={() => setDictModal(false)}
        footer={null}
        width={760}
      >
        <Typography.Paragraph type="secondary">
          从 Excel 复制表格后粘贴（Tab 分隔）。表头：表名、列名、业务名、类型、单位、枚举、度量表达式、层级
        </Typography.Paragraph>
        <Input.TextArea
          rows={8}
          value={dictText}
          onChange={(e) => setDictText(e.target.value)}
          placeholder={'表名\t列名\t业务名\t类型\t单位\t枚举\t度量表达式\t层级\norder_items\tprice\t营收\tdecimal\t元\t\tSUM(price)\t\nsellers\tseller_state\t卖家州\tvarchar\t\t\t\t卖家州→卖家城市'}
          style={{ fontFamily: 'monospace' }}
        />
        <Space style={{ marginTop: 12 }}>
          <Button type="primary" onClick={onImportDict}>生成</Button>
        </Space>
        {dictGroups.length > 0 && (
          <>
            <Typography.Text strong style={{ display: 'block', marginTop: 12 }}>生成的语义模型（点击应用到 YAML）：</Typography.Text>
            {dictGroups.map((g) => (
              <Button
                key={g.table}
                block
                style={{ marginTop: 4 }}
                onClick={() => {
                  _fillYaml(g.table, g.yaml)
                  setDictModal(false)
                  setDictText('')
                }}
              >
                {g.table}
              </Button>
            ))}
          </>
        )}
        {dictReport.filter((r) => r.status !== 'matched').length > 0 && (
          <Alert
            type="warning"
            style={{ marginTop: 12 }}
            message="以下行未匹配到表/列，请检查"
            description={dictReport
              .filter((r) => r.status !== 'matched')
              .map((r) => `${r.table || '?'}.${r.column || '?'}：${r.reason}`)
              .join('；')}
          />
        )}
      </Modal>
    </div>
  )
}
