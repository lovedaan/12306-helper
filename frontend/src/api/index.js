import axios from 'axios'
import { ElMessage } from 'element-plus'

const api = axios.create({
  baseURL: '/api/v1',
  timeout: 60000,
})

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

api.interceptors.response.use(
  (resp) => resp.data,
  (err) => {
    // FastAPI 校验错误返回数组型 detail（如缺参数），转成可读文案
    let detail = err.response?.data?.detail ?? err.message
    if (Array.isArray(detail)) {
      detail = detail
        .map((d) => `${(d.loc || []).slice(-1)[0] || '参数'}: ${d.msg}`)
        .join('; ')
    }
    if (err.response?.status === 401) {
      localStorage.removeItem('token')
      localStorage.removeItem('username')
      if (!location.hash.startsWith('#/login')) {
        location.hash = '#/login'
      }
    }
    ElMessage.error(String(detail))
    return Promise.reject(err)
  }
)

// ---- 认证 ----
export const getLoginStatus = () => api.get('/auth/status')
export const createQRCode = () => api.post('/auth/qrcode')
export const getQRStatus = (id) => api.get(`/auth/qrcode/${id}/status`)
export const getMe = () => api.get('/auth/me')
export const logout = () => api.post('/auth/logout')
export const getPassengers = () => api.get('/auth/passengers')

// ---- 车票查询 ----
export const searchStations = (keyword, limit = 30) =>
  api.get('/trains/stations/search', { params: { keyword, limit } })
export const queryTickets = (params) => api.get('/trains/query', { params })
export const queryTransfer = (params) => api.get('/trains/transfer', { params })
export const getTrainRoute = (params) => api.get('/trains/route', { params })
export const getSeatLabels = () => api.get('/trains/seats')

// ---- 任务 ----
export const getTasks = () => api.get('/tasks')
export const createTask = (data) => api.post('/tasks', data)
export const updateTask = (id, data) => api.put(`/tasks/${id}`, data)
export const deleteTask = (id) => api.delete(`/tasks/${id}`)
export const startTask = (id) => api.post(`/tasks/${id}/start`)
export const stopTask = (id) => api.post(`/tasks/${id}/stop`)
export const getTaskLogs = (id) => api.get(`/tasks/${id}/logs`)
export const getClockStatus = () => api.get('/tasks/clock/status')

// ---- 订单 ----
export const getOrders = () => api.get('/orders')

// ---- 通知 ----
export const getNotifySettings = () => api.get('/notify/settings')
export const saveNotifySettings = (data) => api.post('/notify/settings', data)
export const testNotify = () => api.post('/notify/test')

// ---- IP 管理 ----
export const getIpStatus = () => api.get('/ip/status')
export const getIpSettings = () => api.get('/ip/settings')
export const saveIpSettings = (data) => api.post('/ip/settings', data)
export const probeCdn = () => api.post('/ip/probe')
export const probeProxy = () => api.post('/ip/probe_proxy')

export default api
