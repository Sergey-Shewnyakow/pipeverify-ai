import { memo, useMemo } from 'react'
import { ReactFlow, Background, BackgroundVariant, Controls, Handle, Position, type Edge, type Node, type NodeProps } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { Braces, Calculator, Database, Filter, GitMerge, Layers3, Sigma, Table2, WandSparkles } from 'lucide-react'
import type { PipelineSpec, VerificationCheck, VerificationReport } from '../types'
import { StatusBadge } from './StatusBadge'

type TaskNodeData = { label: string; kind: string; subtitle: string; status: string | null; isTarget: boolean }
type TaskNodeType = Node<TaskNodeData, 'task'>

const iconByKind = {
  source: Database, read: Database, select: Table2, filter: Filter, compare: Filter,
  join: GitMerge, calculate: Calculator, aggregate: Sigma, cast: Braces,
  project: Table2, distinct: Layers3,
} as const

const operationLabels: Record<string, string> = {
  source: 'CSV источник', read: 'Чтение данных', select: 'Выбор столбцов',
  filter: 'Отбор строк', compare: 'Сравнение с порогом', join: 'Связь таблиц',
  calculate: 'Вычисление', aggregate: 'Группировка', cast: 'Изменение типа',
  project: 'Столбцы результата', distinct: 'Уникальные строки',
}

function TaskNode({ data, selected }: NodeProps<TaskNodeType>) {
  const Icon = iconByKind[data.kind as keyof typeof iconByKind] || Layers3
  return <div className={`flow-node ${selected ? 'flow-node-selected' : ''} ${data.status === 'violation' ? 'flow-node-danger' : ''}`}>
    <Handle type="target" position={Position.Left} className="flow-handle" />
    <div className="flow-node-icon"><Icon size={17} /></div>
    <div className="flow-node-text">
      <span className="flow-node-kind">{operationLabels[data.kind] || data.kind}{data.isTarget ? ' · результат' : ''}</span>
      <strong title={data.label}>{data.label}</strong>
      <small>{data.subtitle}</small>
    </div>
    {data.status && <StatusBadge status={data.status} compact />}
    <Handle type="source" position={Position.Right} className="flow-handle" />
  </div>
}

const nodeTypes = { task: memo(TaskNode) }

export function buildGraph(spec: PipelineSpec, report?: VerificationReport | null): { nodes: TaskNodeType[]; edges: Edge[] } {
  const operationMap = new Map(spec.operations.map(operation => [operation.id, operation]))
  const levelCache = new Map<string, number>()
  const level = (id: string): number => {
    if (levelCache.has(id)) return levelCache.get(id)!
    const op = operationMap.get(id)
    const depth = op ? Math.max(...op.inputs.map(level)) + 1 : 0
    levelCache.set(id, depth)
    return depth
  }
  const items = [
    ...spec.sources.map(source => ({ id: source.id, kind: 'source', columns: source.input_schema.columns.length })),
    ...spec.operations.map(op => ({ id: op.id, kind: op.kind, columns: op.output_schema.columns.length })),
  ]
  const counts = new Map<number, number>()
  const nodes: TaskNodeType[] = items.map(item => {
    const depth = level(item.id)
    const index = counts.get(depth) || 0
    counts.set(depth, index + 1)
    const checks = report?.checks.filter(check => check.task_ids.includes(item.id)) || []
    const status = checks.some(check => check.status === 'violation') ? 'violation'
      : checks.some(check => check.status === 'infrastructure_error') ? 'infrastructure_error'
        : checks.some(check => check.status === 'passed') ? 'passed' : null
    return {
      id: item.id, type: 'task', position: { x: 30 + depth * 260, y: 48 + index * 132 },
      data: { label: item.id, kind: item.kind, subtitle: `${item.columns} столбц.`,
        status, isTarget: item.id === spec.target.operation_id },
      draggable: false, selectable: true,
    }
  })
  const edges: Edge[] = spec.dependencies.map((dependency, index) => ({
    id: `e-${dependency.upstream}-${dependency.downstream}-${index}`,
    source: dependency.upstream, target: dependency.downstream,
    type: 'smoothstep', animated: false,
  }))
  return { nodes, edges }
}

export function PipelineGraph({ spec, report, selectedNode, onSelect }: {
  spec: PipelineSpec; report?: VerificationReport | null;
  selectedNode?: string | null; onSelect?: (nodeId: string) => void
}) {
  const graph = useMemo(() => buildGraph(spec, report), [spec, report])
  const nodes = useMemo(() => graph.nodes.map(node => ({ ...node, selected: node.id === selectedNode })), [graph.nodes, selectedNode])
  return <><div className="pipeline-canvas" role="region" aria-label="Граф конвейера">
    <div className="canvas-label"><WandSparkles size={14} /> Логический DAG <span>{spec.operations.length} операций</span></div>
    <ReactFlow nodes={nodes} edges={graph.edges} nodeTypes={nodeTypes}
      fitView fitViewOptions={{ padding: 0.2 }} minZoom={0.35} maxZoom={1.35}
      nodesDraggable={false} nodesConnectable={false} elementsSelectable
      onNodeClick={(_event, node) => onSelect?.(node.id)}>
      <Background variant={BackgroundVariant.Dots} gap={20} size={1} />
      <Controls showInteractive={false} />
    </ReactFlow>
    </div>
    {onSelect && <details className="graph-step-picker"><summary>Выбрать шаг из списка</summary><div>{graph.nodes.map(node => <button key={node.id} className="button button-secondary button-small" aria-pressed={node.id === selectedNode} onClick={() => onSelect(node.id)}>{operationLabels[node.data.kind] || node.data.kind} · {node.id}</button>)}</div></details>}
  </>
}
