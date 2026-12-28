const TOKEN_KEY = 'memory-vault-token'
// Set for the reload that follows a refused token.
const REFUSED_KEY = 'mv.token.refused'

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token)
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

/** A token is visible ASCII; anything else can't go into a request header. */
export function canBeSent(token: string): boolean {
  return /^[\x21-\x7e]+$/.test(token)
}

export function noteRefusedToken(): void {
  try {
    sessionStorage.setItem(REFUSED_KEY, '1')
  } catch {
    // sessionStorage disabled — the form comes back without the message
  }
}

export function wasTokenRefused(): boolean {
  try {
    return sessionStorage.getItem(REFUSED_KEY) !== null
  } catch {
    return false
  }
}

export function forgetRefusedToken(): void {
  try {
    sessionStorage.removeItem(REFUSED_KEY)
  } catch {
    // sessionStorage disabled — nothing was noted
  }
}
