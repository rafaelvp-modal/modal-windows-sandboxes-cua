import { useLayoutEffect, useRef, useState } from 'react'
import { Icon } from './Icon'

/** MAX_MESSAGE_CHARS in windows_cua/config.py. */
const MAX_CHARS = 2000

interface Props {
  disabled: boolean
  running: boolean
  stopping: boolean
  onSend: (message: string) => void
  onStop: () => void
}

export function Composer({ disabled, running, stopping, onSend, onStop }: Props) {
  const [text, setText] = useState('')
  const box = useRef<HTMLTextAreaElement>(null)

  useLayoutEffect(() => {
    const el = box.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${el.scrollHeight}px`
  }, [text])

  const submit = () => {
    const message = text.trim()
    if (!message || disabled) return
    onSend(message)
    setText('')
    box.current?.focus()
  }

  return (
    <form
      className="composer"
      onSubmit={(e) => {
        e.preventDefault()
        submit()
      }}
    >
      <textarea
        ref={box}
        rows={1}
        maxLength={MAX_CHARS}
        value={text}
        aria-label="Message"
        placeholder={running ? 'Add a follow-up' : 'Where do you want to fly?'}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing) return
          e.preventDefault()
          submit()
        }}
      />
      <div className="composer-actions">
        {running && (
          <button type="button" className="btn" onClick={onStop} disabled={stopping}>
            <Icon name="stop" />
            {stopping ? 'Stopping…' : 'Stop'}
          </button>
        )}
        <button className="btn btn-accent btn-icon" aria-label="Send" title="Send" disabled={disabled || !text.trim()}>
          <Icon name="up" />
        </button>
      </div>
    </form>
  )
}
