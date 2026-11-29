import React, { useRef, useState } from 'react'
import { registerWithEmail, signInWithChildCode, signInWithEmail } from './api.js'
import { Icon, Overlay } from './ui.jsx'

function BirthDateInput({ disabled }) {
  return <label>Date of birth<input name="date_of_birth" type="date" autoComplete="bday" required
    max={new Date().toISOString().slice(0, 10)} disabled={disabled} /></label>
}

export function DateOfBirthForm({ busy, onSubmit }) {
  return <form className="birth-date-form" onSubmit={(event) => {
    event.preventDefault()
    onSubmit(new FormData(event.currentTarget).get('date_of_birth'))
  }}>
    <BirthDateInput disabled={busy} />
    <button disabled={busy}>Save and continue</button>
  </form>
}

export function AuthModal({ busy, onClose, onAuthenticated }) {
  const [mode, setMode] = useState('login')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [code, setCode] = useState('')
  const [name, setName] = useState('')
  const [needsName, setNeedsName] = useState(false)
  const inFlight = useRef(false)
  const disabled = busy || submitting
  const registering = mode === 'register'
  const childMode = mode === 'child'
  const heading = childMode ? 'Child sign-in' : registering ? 'Create an account' : 'Sign in to FamilyCart'

  function changeMode(next) {
    setMode(next)
    setError('')
  }

  async function complete(action, onError = (issue) => setError(issue.message)) {
    if (inFlight.current) return
    inFlight.current = true
    setSubmitting(true)
    setError('')
    try {
      await onAuthenticated(await action())
    } catch (issue) {
      onError(issue)
    } finally {
      setSubmitting(false)
      inFlight.current = false
    }
  }

  function submitEmail(event) {
    event.preventDefault()
    const fields = Object.fromEntries(new FormData(event.currentTarget))
    return complete(() => registering ? registerWithEmail(fields) : signInWithEmail(fields))
  }

  function submitChild(event) {
    event.preventDefault()
    return complete(() => signInWithChildCode(code.trim(), needsName ? name.trim() : null), (issue) => {
      if (issue.code === 'CHILD_NAME_REQUIRED') setNeedsName(true)
      else setError(issue.message)
    })
  }

  return <Overlay kind="dialog auth" label={heading} onClose={() => { if (!disabled) onClose() }}>
    {(leave) => <>
      <button className="icon-button overlay-close" aria-label="Close sign-in" onClick={leave} disabled={disabled}><Icon name="close" /></button>
      <div className="auth-logo" aria-hidden="true"><Icon name="cart" size={30} /></div>
      <h1>{heading}</h1>
      {childMode ? <form className="birth-date-form" onSubmit={submitChild}>
        <label>Child code<input required autoFocus autoComplete="one-time-code" autoCapitalize="none" spellCheck={false}
          minLength={6} maxLength={100} disabled={disabled} value={code} placeholder="6-character code"
          onChange={(event) => { setCode(event.target.value); setNeedsName(false); setError('') }} /></label>
        {needsName && <label>Your name<input required autoFocus autoComplete="nickname" maxLength={100} value={name}
          onChange={(event) => setName(event.target.value)} disabled={disabled} /></label>}
        <button disabled={disabled || code.trim().length < 6 || (needsName && !name.trim())}>{needsName ? 'Join household' : 'Continue'}</button>
      </form> : <form key={mode} className="birth-date-form" onSubmit={submitEmail}>
        {registering && <label>Your name<input name="display_name" autoComplete="name" required maxLength={100} disabled={disabled} /></label>}
        <label>Email<input name="email" type="email" autoComplete="username" required maxLength={254}
          autoCapitalize="none" spellCheck={false} disabled={disabled} /></label>
        <label>Password<input name="password" type="password" autoComplete={registering ? 'new-password' : 'current-password'}
          required minLength={registering ? 15 : undefined} maxLength={128} disabled={disabled}
          aria-describedby={registering ? 'signup-password-hint' : undefined} /></label>
        {registering && <>
          <small id="signup-password-hint" className="muted">Use at least 15 characters.</small>
          <BirthDateInput disabled={disabled} />
        </>}
        <button disabled={disabled}>{registering ? 'Create account' : 'Sign in'}</button>
      </form>}
      {error && <p className="notice error" role="alert">{error}</p>}
      {mode === 'login' ? <>
        <button type="button" className="text-button" disabled={disabled} onClick={() => changeMode('register')}>Create an account</button>
        <button type="button" className="secondary" disabled={disabled} onClick={() => changeMode('child')}>Use a child code</button>
      </> : <button type="button" className="text-button" disabled={disabled} onClick={() => changeMode('login')}>Back to sign-in</button>}
      <small className="muted">By continuing, you agree to our Terms of service and Privacy policy.</small>
    </>}
  </Overlay>
}
