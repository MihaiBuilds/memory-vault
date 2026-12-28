const QUERY_LIMIT = 8000

/** Why `text` is too long to send as a question or a search, or null. */
export function tooLong(text: string): string | null {
  // Code points, as the server counts them: an emoji is one.
  const length = [...text.trim()].length
  if (length <= QUERY_LIMIT) return null
  return `This text has ${length} characters. The limit is ${QUERY_LIMIT}.`
}
