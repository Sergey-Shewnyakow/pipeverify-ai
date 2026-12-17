import type { ReactNode } from 'react'

export function DataTable({ rows, columns, empty = 'Нет строк для отображения' }: {
  rows: Record<string, unknown>[]; columns?: string[]; empty?: string
}) {
  const keys = columns || (rows[0] ? Object.keys(rows[0]) : [])
  if (!rows.length) return <div className="table-empty">{empty}</div>
  return <div className="table-scroll" role="region" aria-label="Таблица данных, прокручивается по горизонтали" tabIndex={0}><table className="data-table">
    <thead><tr><th scope="col" className="row-number">#</th>{keys.map(key => <th scope="col" key={key}>{key}</th>)}</tr></thead>
    <tbody>{rows.map((row, index) => <tr key={index}>
      <td className="row-number">{String(index + 1).padStart(2, '0')}</td>
      {keys.map(key => <td key={key}>{formatCell(row[key])}</td>)}
    </tr>)}</tbody>
  </table></div>
}

function formatCell(value: unknown): ReactNode {
  if (value === null || value === undefined) return <span className="muted italic">NULL</span>
  if (typeof value === 'object') return <code>{JSON.stringify(value)}</code>
  return String(value)
}
