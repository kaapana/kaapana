import axios, { AxiosError } from 'axios'
import { ref } from 'vue'

export const sessionExpired = ref(false)

export const http = axios.create({ timeout: 20_000 })

http.interceptors.response.use(
  (response) => {
    const type = String(response.headers['content-type'] ?? '')
    if (response.config.responseType !== 'text' && type.includes('text/html')) {
      sessionExpired.value = true
      return Promise.reject(
        new AxiosError(
          'The session has expired',
          'ERR_SESSION',
          response.config,
          response.request,
          response,
        ),
      )
    }
    return response
  },
  (error: AxiosError) => {
    if (error.response?.status === 401) sessionExpired.value = true
    return Promise.reject(error)
  },
)

export interface ErrorDetail {
  status?: number
  url?: string
  message: string
  body?: string
}

export function errorDetail(error: unknown): ErrorDetail {
  if (axios.isAxiosError(error)) {
    const data = error.response?.data
    let body: string | undefined
    if (typeof data === 'string') body = data
    else if (data !== undefined) body = JSON.stringify(data, null, 2)
    return {
      status: error.response?.status,
      url: error.config?.url,
      message: error.message,
      body,
    }
  }
  return { message: String(error) }
}

export function backendMessage(error: unknown): string | undefined {
  if (!axios.isAxiosError(error)) return undefined
  const data = error.response?.data as unknown
  if (typeof data === 'string' && data.length > 0 && data.length < 300) return data
  if (data && typeof data === 'object' && 'detail' in data && typeof data.detail === 'string') {
    return data.detail
  }
  return undefined
}
