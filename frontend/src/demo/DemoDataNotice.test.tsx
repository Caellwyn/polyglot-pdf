/** The free-tier demo notice (bd polyglot-pdf-7wxkb). */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { cleanup, render } from '@testing-library/react'
import { DemoDataNotice } from './DemoDataNotice'
import { DEMO_DATA_NOTICE_TRANSLATIONS } from './demoDataNoticeTranslations'
import { SPOKEN_LANGUAGES } from '../shared/languages'
import { WebFormConnection } from '../webFormConnection'
import type { FormSchema } from '../schema-forms/types/schema'

afterEach(() => {
	cleanup()
	vi.unstubAllGlobals()
})

describe('DemoDataNotice', () => {
	it('renders nothing for an ordinary session', () => {
		expect(render(<DemoDataNotice visible={false} />).container.innerHTML).toBe('')
	})

	it.each(SPOKEN_LANGUAGES.map((l) => l.name))('shows its own text in %s', (language) => {
		const { getByTestId } = render(<DemoDataNotice visible language={language} />)
		expect(getByTestId('demo-data-notice').textContent)
			.toBe(DEMO_DATA_NOTICE_TRANSLATIONS[language])
	})

	it.each([undefined, 'Klingon'])('falls back to English for %s', (language) => {
		const { getByTestId } = render(<DemoDataNotice visible language={language} />)
		expect(getByTestId('demo-data-notice').textContent)
			.toBe(DEMO_DATA_NOTICE_TRANSLATIONS.English)
	})
})

describe('session_ready -> onDemoDataNoticeChange', () => {
	let socket: { onmessage?: (e: { data: string }) => void }
	const SCHEMA = {
		source: 'web',
		fields: [{ id: 'f1', name: 'f1', spoken_name: 'F1', type: 'text' }],
		sections: [{ id: 's1', label: 'S1', order: 1, fields: ['f1'] }],
	} as unknown as FormSchema

	beforeEach(() => {
		class MockWebSocket {
			static OPEN = 1
			static CLOSED = 3
			readyState = 1
			onopen?: () => void
			onmessage?: (e: { data: string }) => void
			constructor() {
				socket = this
				queueMicrotask(() => this.onopen?.())
			}
			send() {}
			close() {}
		}
		vi.stubGlobal('WebSocket', MockWebSocket)
		sessionStorage.clear()
	})

	// Only a literal true shows it, and a later Vertex session clears it.
	it.each([[true, true], [false, false], [undefined, false], ['yes', false]])(
		'demo_data_notice=%s -> %s', async (sent, shown) => {
			const onDemoDataNoticeChange = vi.fn()
			const conn = new WebFormConnection(SCHEMA, { onDemoDataNoticeChange })
			await conn.connect('wss://example/ws/fill')
			socket.onmessage?.({ data: JSON.stringify({
				type: 'session_ready', session_id: 's', ephemeral: true, demo_data_notice: sent,
			}) })
			expect(onDemoDataNoticeChange).toHaveBeenLastCalledWith(shown)
		})
})
