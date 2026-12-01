import { describe, it, expect, vi } from 'vitest'
import { z } from 'zod'
import { startCodexToolsServer } from '../src/main/agent/codex-tools-server'
import { buildCodexArgs } from '../src/main/agent/provider-codex'

describe('Codex browser tools', () => {
  it('현재 실행의 도구를 검색하고 검증된 인자로 호출한다', async () => {
    const handler = vi.fn(async ({ query }) => ({
      content: [{ type: 'text', text: `book:${query}` }]
    }))
    const abort = new AbortController()
    const server = await startCodexToolsServer(
      [
        {
          name: 'get_page',
          description: 'Read current tab',
          inputSchema: { query: z.string() },
          handler
        }
      ],
      abort.signal
    )
    const call = async (method: string, params = {}) => {
      const r = await fetch(server.url, {
        method: 'POST',
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params })
      })
      return r.json()
    }
    try {
      const init = await call('initialize', { protocolVersion: '2025-03-26' })
      expect(init.result.capabilities).toEqual({ tools: {} })
      const list = await call('tools/list')
      expect(list.result.tools[0].inputSchema.required).toEqual(['query'])
      expect(
        (await call('tools/call', { name: 'get_page', arguments: { query: '4' } })).result
          .content[0].text
      ).toBe('book:4')
      expect(
        (await call('tools/call', { name: 'get_page', arguments: { query: 4 } })).error
      ).toBeDefined()
      expect((await call('tools/call', { name: 'unknown' })).error).toBeDefined()
      expect(handler).toHaveBeenCalledTimes(1)
      expect(
        (await fetch(server.url, { method: 'POST', headers: { Origin: 'https://example.com' } }))
          .status
      ).toBe(403)
      expect(
        (await fetch(server.url.replace(/mcp\/.+/, 'mcp/wrong'), { method: 'POST' })).status
      ).toBe(403)
      expect(
        buildCodexArgs({
          model: 'gpt-6.2-sol',
          mcpServer: { name: 'samba', url: server.url }
        }).join(' ')
      ).toContain(`mcp_servers.samba={url="${server.url}"}`)
    } finally {
      server.close()
    }
  })

  it('중단하면 연결을 닫아 이후 실행에서 도구를 사용할 수 없다', async () => {
    const abort = new AbortController()
    const server = await startCodexToolsServer([], abort.signal)
    abort.abort()
    await expect(fetch(server.url, { method: 'POST' })).rejects.toThrow()
    server.close()
  })
})
