import { createServer } from 'node:http'
import { randomUUID } from 'node:crypto'
import { z } from 'zod'

export interface CodexBrowserTool {
  name: string
  description?: string
  inputSchema: z.ZodRawShape
  handler: (args: Record<string, unknown>, extra: unknown) => Promise<unknown>
}

/** 실행 중인 채팅의 도구만 노출한다. 외부 브릿지 세션을 열거나 권한을 높이지 않는다. */
export async function startCodexToolsServer(tools: CodexBrowserTool[], signal: AbortSignal) {
  const path = `/mcp/${randomUUID()}`
  let closed = false
  let busy = false
  const schemas = tools.map((tool) => ({
    name: tool.name,
    description: tool.description ?? '',
    inputSchema: z.toJSONSchema(z.object(tool.inputSchema), { unrepresentable: 'any' })
  }))
  const server = createServer(async (req, res) => {
    const send = (status: number, value?: unknown): void => {
      res.writeHead(status, { 'Content-Type': 'application/json' })
      res.end(value === undefined ? undefined : JSON.stringify(value))
    }
    if (req.url !== path || req.headers.origin) return send(403)
    if (closed || signal.aborted) return send(503)
    if (req.method !== 'POST') return send(405)
    let id: unknown = null
    try {
      const chunks: Buffer[] = []
      let size = 0
      for await (const chunk of req) {
        size += chunk.length
        if (size > 1024 * 1024) return send(413)
        chunks.push(Buffer.from(chunk))
      }
      const message = JSON.parse(Buffer.concat(chunks).toString('utf8'))
      id = message.id ?? null
      const reply = (result: unknown): void => send(200, { jsonrpc: '2.0', id, result })
      if (message.jsonrpc !== '2.0') throw new Error('Invalid JSON-RPC request')
      if (message.id === undefined) return send(202)
      if (message.method === 'initialize') {
        return reply({
          protocolVersion: message.params?.protocolVersion ?? '2025-03-26',
          capabilities: { tools: {} },
          serverInfo: { name: 'samba', version: '0.1.0' }
        })
      }
      if (message.method === 'ping') return reply({})
      if (message.method === 'tools/list') return reply({ tools: schemas })
      if (message.method === 'tools/call') {
        const tool = tools.find((t) => t.name === message.params?.name)
        if (!tool) throw new Error('Unknown tool')
        if (busy) throw new Error('Another browser tool is running')
        const args = z.object(tool.inputSchema).parse(message.params?.arguments ?? {})
        // 중단된 실행은 이후 도구 호출을 시작하지 않는다.
        if (closed || signal.aborted) return send(503)
        busy = true
        try {
          return reply(await tool.handler(args, {}))
        } finally {
          busy = false
        }
      }
      send(200, { jsonrpc: '2.0', id, error: { code: -32601, message: 'Method not found' } })
    } catch (error) {
      send(200, {
        jsonrpc: '2.0',
        id,
        error: { code: -32602, message: error instanceof Error ? error.message : 'Invalid request' }
      })
    }
  })
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('MCP server failed to bind')
  const close = (): void => {
    closed = true
    signal.removeEventListener('abort', close)
    server.close()
    server.closeAllConnections()
  }
  signal.addEventListener('abort', close, { once: true })
  if (signal.aborted) close()
  return { url: `http://127.0.0.1:${address.port}${path}`, close }
}
