<template>
  <div>
    <el-row :gutter="16">
      <el-col :span="8">
        <div class="page-card stat-card">
          <div class="stat-icon" :style="{ background: loggedIn ? '#f0f9eb' : '#fef0f0' }">
            <el-icon :size="26" :color="loggedIn ? '#67c23a' : '#f56c6c'"><User /></el-icon>
          </div>
          <div>
            <div class="stat-label">12306 账号</div>
            <div class="stat-value">{{ loggedIn ? username : '未登录' }}</div>
          </div>
        </div>
      </el-col>
      <el-col :span="8">
        <div class="page-card stat-card">
          <div class="stat-icon" style="background: #ecf5ff">
            <el-icon :size="26" color="#409eff"><AlarmClock /></el-icon>
          </div>
          <div>
            <div class="stat-label">抢票任务</div>
            <div class="stat-value">{{ runningCount }} 运行中 <span class="stat-sub">/ 共 {{ tasks.length }}</span></div>
          </div>
        </div>
      </el-col>
      <el-col :span="8">
        <div class="page-card stat-card">
          <div class="stat-icon" style="background: #fdf6ec">
            <el-icon :size="26" color="#e6a23c"><Tickets /></el-icon>
          </div>
          <div>
            <div class="stat-label">抢到订单</div>
            <div class="stat-value">{{ orders.length }} 单</div>
          </div>
        </div>
      </el-col>
    </el-row>

    <div class="page-card" style="margin-top: 16px">
      <div class="flex-between">
        <h3 class="page-title" style="margin: 0">快速开始</h3>
        <span class="clock-hint" v-if="clock.synced">🖥️ 12306 服务器时间: {{ clock.server_now }}</span>
      </div>
      <el-steps :active="activeStep" align-center style="margin-top: 24px">
        <el-step title="扫码登录" description="手机 12306 App 扫码" />
        <el-step title="查询余票" description="选择日期、车站、车次" />
        <el-step title="创建任务" description="选乘车人和席别，一键抢票" />
        <el-step title="等待结果" description="30 分钟内完成支付" />
      </el-steps>
      <div style="text-align: center; margin-top: 28px">
        <el-button v-if="!loggedIn" type="primary" size="large" @click="$router.push('/login')">去扫码登录</el-button>
        <template v-else>
          <el-button type="primary" size="large" @click="$router.push('/query')">查询余票</el-button>
          <el-button size="large" @click="$router.push('/tasks')">管理抢票任务</el-button>
        </template>
      </div>
    </div>

    <div class="page-card" style="margin-top: 16px">
      <h3 class="page-title">运行中的任务</h3>
      <el-table :data="runningTasks" v-if="runningTasks.length" size="large">
        <el-table-column prop="name" label="任务" min-width="220" />
        <el-table-column prop="train_date" label="乘车日期" width="110" />
        <el-table-column prop="mode" label="模式" width="110">
          <template #default="{ row }">
            <el-tag :type="row.mode === 'at_release' ? 'warning' : 'info'" size="small">
              {{ row.mode === 'at_release' ? '准点抢票' : '轮询刷票' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="message" label="状态" min-width="180" />
      </el-table>
      <el-empty v-else description="暂无运行中的任务" :image-size="80" />
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { User, AlarmClock, Tickets } from '@element-plus/icons-vue'
import { getLoginStatus, getTasks, getOrders, getClockStatus } from '../api'

const loggedIn = ref(false)
const username = ref('')
const tasks = ref([])
const orders = ref([])
const clock = ref({})
let timer = null

const runningTasks = computed(() => tasks.value.filter((t) => t.status === 'running'))
const runningCount = computed(() => runningTasks.value.length)
const activeStep = computed(() => {
  if (!loggedIn.value) return 0
  if (!tasks.value.length) return 1
  if (!orders.value.length) return 2
  return 4
})

async function loadAll() {
  try {
    const [s, t, o, c] = await Promise.allSettled([getLoginStatus(), getTasks(), getOrders(), getClockStatus()])
    if (s.status === 'fulfilled') {
      loggedIn.value = s.value.data.logged_in
      username.value = s.value.data.username || ''
    }
    if (t.status === 'fulfilled') tasks.value = t.value.data
    if (o.status === 'fulfilled') orders.value = o.value.data
    if (c.status === 'fulfilled') clock.value = c.value.data || {}
  } catch (e) { /* ignore */ }
}

onMounted(() => {
  loadAll()
  timer = setInterval(loadAll, 5000)
})
onBeforeUnmount(() => clearInterval(timer))
</script>

<style scoped>
.stat-card { display: flex; align-items: center; gap: 16px; padding: 20px; }
.stat-icon { width: 56px; height: 56px; border-radius: 12px; display: flex; align-items: center; justify-content: center; }
.stat-label { color: #909399; font-size: 13px; }
.stat-value { font-size: 20px; font-weight: 600; color: #1f2d3d; margin-top: 4px; }
.stat-sub { font-size: 13px; color: #909399; font-weight: 400; }
.clock-hint { color: #909399; font-size: 13px; }
</style>
