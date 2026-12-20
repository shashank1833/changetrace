const API = import.meta.env.VITE_API_URL ?? ''

export class ApiError extends Error {
  constructor(status, message) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function request(path, init) {
  const headers = init?.body
    ? { 'Content-Type': 'application/json', ...init?.headers }
    : { ...init?.headers }
  const response = await fetch(`${API}${path}`, {
    ...init,
    credentials: 'include',
    headers,
  })
  if (!response.ok) {
    const body = await response.json().catch(() => ({ detail: `Request failed: ${response.status}` }))
    const msg = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
    throw new ApiError(response.status, msg)
  }
  if (response.status === 204 || response.headers.get('content-length') === '0') {
    return undefined
  }
  return response.json()
}

export const api = {
  loginUrl: `${API}/api/v1/auth/github/login`,
  me: () => request('/api/v1/auth/me'),
  logout: () => request('/api/v1/auth/logout', { method: 'POST' }),
  repositories: () => request('/api/v1/repositories'),
  createRepository: (body) =>
    request('/api/v1/repositories', { method: 'POST', body: JSON.stringify(body) }),
  syncRepository: (id) =>
    request(`/api/v1/repositories/${id}/sync`, { method: 'POST' }),
  createChange: (body) =>
    request('/api/v1/changes', { method: 'POST', body: JSON.stringify(body) }),
  analyze: (id) => request(`/api/v1/changes/${id}/analyze`, { method: 'POST' }),
  job: (id) => request(`/api/v1/jobs/${id}`),
  analysis: (id) => request(`/api/v1/analyses/${id}`),
  feedback: (analysisId, findingId, decision) => request(
    `/api/v1/analyses/${analysisId}/findings/${findingId}/feedback`,
    { method: 'POST', body: JSON.stringify({ decision }) },
  ),
  report: (analysisId, format) =>
    request(`/api/v1/analyses/${analysisId}/report?format=${format}`),
  feedbackMetrics: () => request('/api/v1/feedback/metrics'),
  feedbackSummary: () => request('/api/v1/feedback/summary'),
}
