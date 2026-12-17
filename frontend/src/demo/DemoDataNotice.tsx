import { DEMO_DATA_NOTICE_TRANSLATIONS } from './demoDataNoticeTranslations'

/**
 * Shown for as long as the backend says the session is a free-tier demo
 * (session_ready.demo_data_notice, bd polyglot-pdf-7wxkb). Rendered once by
 * SchemaForm, so both overlays get it. It cannot be dismissed, and it sits
 * above the disclaimer modal so it is readable before the user first speaks.
 */
export function DemoDataNotice({ visible, language }: { visible: boolean; language?: string }) {
	if (!visible) return null
	const text = DEMO_DATA_NOTICE_TRANSLATIONS[language ?? 'English']
		?? DEMO_DATA_NOTICE_TRANSLATIONS.English
	return (
		<div
			role="status"
			dir="auto"
			data-testid="demo-data-notice"
			style={{
				position: 'fixed',
				top: 0,
				left: '50%',
				transform: 'translateX(-50%)',
				width: 'max-content',
				maxWidth: '100%',
				boxSizing: 'border-box',
				borderRadius: '0 0 8px 8px',
				zIndex: 2147483647,
				padding: '6px 12px',
				background: '#7a4100',
				color: '#ffffff',
				fontSize: '14px',
				lineHeight: 1.35,
				textAlign: 'center',
				pointerEvents: 'none',
			}}
		>
			{text}
		</div>
	)
}
