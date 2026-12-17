<template>
  <div>
    <div class="page-card">
      <div class="flex-between">
        <h3 class="page-title" style="margin: 0">抢票任务</h3>
        <el-button type="primary" @click="openCreate">新建任务</el-button>
      </div>

      <el-table :data="tasks" size="large" style="margin-top: 16px" v-loading="loading">
        <el-table-column label="ID" width="72" align="center">
          <template #default="{ row }">
            <span class="task-id" :title="`点击复制任务ID ${row.id}`" @click="copyId(row.id)">{{ row.id }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="name" label="任务" min-width="200" show-overflow-tooltip />
        <el-table-column prop="train_date" label="日期" width="100" />
        <el-table-column label="车次" width="170" show-overflow-tooltip>
          <template #default="{ row }">
            <template v-if="row.train_codes && row.train_codes.length">
              <el-tag v-for="c in row.train_codes" :key="c" size="small" style="margin-right:4px">{{ c }}</el-tag>
            </template>
            <el-tag v-else size="small" type="info">{{ row.time_start }}-{{ row.time_end }} 发车</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="模式" width="190">
          <template #default="{ row }">
            <el-tag :type="row.mode === 'at_release' ? 'warning' : 'info'" size="small">
              {{ row.mode === 'at_release' ? '准点抢票' : '轮询刷票' }}
            </el-tag>
            <el-tooltip v-if="row.allow_candidate" :content="`无票 ${row.candidate_delay} 分钟后提交候补`" placement="top">
              <el-tag size="small" type="warning" style="margin-left: 4px">+候补</el-tag>
            </el-tooltip>
            <el-tooltip v-if="row.extend_destination" content="直达到站无票时尝试买到更远的车站" placement="top">
              <el-tag size="small" style="margin-left: 4px">买长</el-tag>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="120">
          <template #default="{ row }">
            <el-tag :type="statusType(row.status)" size="small">{{ statusLabel(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="message" label="消息" min-width="160" show-overflow-tooltip />
        <el-table-column label="操作" width="200" fixed="right">
          <template #default="{ row }">
            <el-button v-if="row.status !== 'running'" type="success" link @click="start(row)">启动</el-button>
            <el-button v-else type="warning" link @click="stop(row)">停止</el-button>
            <el-button type="primary" link @click="showLogs(row)">日志</el-button>
            <el-popconfirm title="确认删除该任务？" @confirm="remove(row)">
              <template #reference><el-button type="danger" link>删除</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 日志抽屉 -->
    <el-drawer v-model="logsVisible" :title="`任务日志 · ${logTaskName}`" size="45%">
      <div class="log-box" ref="logBox">
        <div v-for="(l, i) in logs" :key="i" class="log-line">
          <span class="time">{{ l.time }}</span>
          <span :class="`level-${l.level}`">[{{ l.level.toUpperCase() }}]</span>
          {{ l.message }}
        </div>
      </div>
    </el-drawer>

    <TaskDialog ref="taskDialog" :seat-labels="seatLabels" @created="loadTasks" />
  </div>
</template>

<script setup>
import { onBeforeUnmount, onMounted, nextTick, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { getTasks, deleteTask, startTask, stopTask, getTaskLogs, getSeatLabels } from '../api'
import TaskDialog from './TaskDialog.vue'

const tasks = ref([])
const loading = ref(false)
const seatLabels = ref({})
const taskDialog = ref(null)
const logs = ref([])
const logsVisible = ref(false)
const logTaskName = ref('')
const logBox = ref(null)
let timer = null
let logTimer = null

const STATUS = {
  pending: ['待启动', 'info'], running: ['运行中', 'success'], paused: ['已暂停', 'warning'],
  success: ['已成功', 'success'], failed: ['已失败', 'danger'], stopped: ['已停止', 'info'],
}
const statusLabel = (s) => STATUS[s]?.[0] || s
const statusType = (s) => STATUS[s]?.[1] || 'info'

async function loadTasks() {
  const r = await getTasks()
  tasks.value = r.data
}

function openCreate() { taskDialog.value.open(null) }

async function start(row) { await startTask(row.id); loadTasks() }
async function stop(row) { await stopTask(row.id); loadTasks() }
async function remove(row) { await deleteTask(row.id); loadTasks() }

async function copyId(id) {
  const text = String(id)
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    ElMessage.success(`已复制任务ID ${id}`)
  } catch (e) {
    ElMessage.warning(`复制失败，任务ID：${id}`)
  }
}

async function showLogs(row) {
  logsVisible.value = true
  logTaskName.value = row.name
  const taskId = row.id
  const fetchLogs = async () => {
    try {
      const r = await getTaskLogs(taskId)
      logs.value = r.data || []
      await nextTick()
      if (logBox.value) logBox.value.scrollTop = logBox.value.scrollHeight
    } catch (e) { /* ignore */ }
  }
  await fetchLogs()
  if (logTimer) clearInterval(logTimer)
  logTimer = setInterval(fetchLogs, 2000)
}

onMounted(async () => {
  await loadTasks()
  getSeatLabels().then((r) => (seatLabels.value = r.data))
  timer = setInterval(loadTasks, 4000)
})
onBeforeUnmount(() => { clearInterval(timer); if (logTimer) clearInterval(logTimer) })
</script>

<style scoped>
.task-id {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
  color: #409eff;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  user-select: none;
}
.task-id:hover {
  background: #ecf5ff;
  color: #337ecc;
}
</style>
