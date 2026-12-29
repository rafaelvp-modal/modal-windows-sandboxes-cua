import '@fontsource-variable/inter/wght.css'
import '@fontsource/fira-mono/400.css'
import './tokens.css'
import './app.css'
import { createRoot } from 'react-dom/client'
import { App } from './App'

// Take the invite key out of the address bar before anything else runs.
let inviteKey: string | null = null
if (location.hash.startsWith('#key=')) {
  inviteKey = new URLSearchParams(location.hash.slice(1)).get('key')
  history.replaceState(null, '', location.pathname + location.search)
}

createRoot(document.getElementById('root')!).render(<App inviteKey={inviteKey} />)
