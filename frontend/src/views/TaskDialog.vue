<template>
  <el-dialog v-model="visible" title="创建抢票任务" width="640px" :close-on-click-modal="false">
    <el-form label-width="90px">
      <el-row :gutter="12">
        <el-col :span="12"><el-form-item label="乘车日期"><el-date-picker v-model="f.train_date" type="date" value-format="YYYY-MM-DD" style="width: 100%" :disabled-date="disabledDate" /></el-form-item></el-col>
        <el-col :span="12">
          <el-form-item label="抢票模式">
            <el-radio-group v-model="f.mode">
              <el-radio-button value="poll">轮询刷票</el-radio-button>
              <el-radio-button value="at_release">准点抢票</el-radio-button>
            </el-radio-group>
          </el-form-item>
        </el-col>
      </el-row>

      <el-form-item v-if="f.mode === 'at_release'" label="开售时间">
        <el-date-picker v-model="f.release_time" type="datetime" value-format="YYYY-MM-DD HH:mm:ss" format="YYYY-MM-DD HH:mm:ss" placeholder="如 2026-01-05 15:00:00" style="width: 100%" />
        <div class="hint">开售前 3 分钟自动复查登录，前 1 分钟自动校准服务器时间，开售瞬间 0.25s 高频抢票</div>
      </el-form-item>

      <el-form-item label="截止时间">
        <el-date-picker v-model="f.stop_time" type="datetime" value-format="YYYY-MM-DD HH:mm:ss" format="YYYY-MM-DD HH:mm:ss" placeholder="可选，到点自动停止任务" style="width: 100%" />
        <div class="hint">到达截止时间后任务自动停止并通知（防止无限轮询）；12306 夜间维护时段（23:00-06:30）会自动暂停</div>
      </el-form-item>

      <el-form-item label="车次">
        <el-select v-model="f.train_codes" multiple filterable allow-create placeholder="输入或从查询页带入车次，可多选（顺序=优先级）" style="width: 100%">
          <el-option v-for="t in candidateTrains" :key="t" :label="t" :value="t" />
        </el-select>
      </el-form-item>

      <el-form-item label="席别优先">
        <el-select v-model="f.seat_types" multiple placeholder="多选，顺序=优先级（先抢排前的）" style="width: 100%">
          <el-option v-for="(label, key) in seatLabelMap" :key="key" :label="label" :value="key" />
        </el-select>
      </el-form-item>

      <el-form-item label="乘车人">
        <el-select v-model="selectedPassengers" multiple placeholder="加载账号乘车人后选择" style="width: 100%" v-loading="loadingPassengers">
          <el-option v-for="p in passengers" :key="p.id_no" :label="p.name" :value="p.id_no">
            <span>{{ p.name }}<el-tag size="small" style="margin-left: 8px">{{ p.ticket_type === '3' ? '学生' : '成人' }}</el-tag></span>
          </el-option>
        </el-select>
        <div class="hint" v-if="!passengers.length">未能加载乘车人，请确认已登录后重试</div>
      </el-form-item>

      <el-form-item label="自动候补">
        <el-switch v-model="f.allow_candidate" active-text="无票时自动提交候补订单" />
        <div class="hint" style="margin-left: 12px">开启后：命中余票优先直接下单；无票或下单失败自动将多个车次合并提交候补，12306 有票后自动兑现。需账号已完成人证核验并激活铁路畅行会员</div>
      </el-form-item>

      <el-row :gutter="12">
        <el-col :span="12">
          <el-form-item v-if="f.mode === 'poll'" label="查询间隔">
            <el-input-number v-model="f.query_interval" :min="1" :max="60" :step="0.5" style="width: 100%" />
          </el-form-item>
          <el-form-item v-else label="自动提交">
            <el-switch v-model="f.auto_submit" active-text="自动下单" />
          </el-form-item>
        </el-col>
        <el-col :span="12">
          <el-form-item v-if="f.mode === 'poll'" label="自动提交">
            <el-switch v-model="f.auto_submit" active-text="自动下单" />
          </el-form-item>
          <el-form-item v-else label="最大重试">
            <el-input-number v-model="f.max_retry" :min="0" :max="10000" style="width: 100%" />
            <div class="hint">0 = 无限重试</div>
          </el-form-item>
        </el-col>
      </el-row>
    </el-form>

    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="submitting" @click="submit">创建并启动任务</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { createTask, getPassengers, startTask } from '../api'

const props = defineProps({ seatLabels: { type: Object, default: () => ({}) }, pretrain: { type: Object, default: null } })
const emit = defineEmits(['created'])

// 前端兜底映射：保证弹窗席别选项与 tag 始终显示中文（与后端 SEAT_KEY_LABELS 一致）
const FALLBACK_SEAT_LABELS = {
  business: '商务座', premier_first: '优选一等座', first: '一等座', second: '二等座',
  advanced_soft_sleep: '高级软卧', soft_sleep: '软卧/一等卧', hard_sleep: '硬卧/二等卧',
  soft_seat: '软座', hard_seat: '硬座', no_seat: '无座',
}
const seatLabelMap = computed(() => ({ ...FALLBACK_SEAT_LABELS, ...(props.seatLabels || {}) }))

const visible = ref(false)
const submitting = ref(false)
const passengers = ref([])
const loadingPassengers = ref(false)
const selectedPassengers = ref([])
const candidateTrains = ref([])

const f = ref({
  train_date: '', mode: 'poll', release_time: null, stop_time: null, train_codes: [], seat_types: ['second'],
  auto_submit: true, allow_candidate: false, query_interval: 2, max_retry: 0,
})

function localToday() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

function disabledDate(d) {
  const today = new Date(); today.setHours(0, 0, 0, 0)
  const max = new Date(today); max.setDate(max.getDate() + 14)
  return d < today || d > max
}

async function open(train) {
  visible.value = true
  passengers.value = []
  selectedPassengers.value = []
  candidateTrains.value = []
  // 优先用页面查询带入的日期（pretrain），否则用本地"今天"（避免 toISOString 的 UTC 偏移）
  f.value.train_date = train?.train_date || localToday()
  if (train) {
    f.value.train_codes = [train.train_code]
    candidateTrains.value = [train.train_code]
  }
  f.value.release_time = null
  // 依次建议席别：根据查询结果里有票的席别
  if (train?.seats) {
    const available = Object.entries(train.seats).filter(([k, v]) => v === '有' || (parseInt(v) > 0)).map(([k]) => k)
    if (available.length) f.value.seat_types = available.slice(0, 3)
  }
  // 所选席别全部无票且可候补 → 默认开启自动候补
  f.value.allow_candidate = false
  if (train?.can_candidate) {
    const chosen = f.value.seat_types
    const noTicket = chosen.every((k) => {
      const v = train.seats?.[k]
      return !v || v === '--' || v === '无' || v === '*' || parseInt(v) === 0
    })
    f.value.allow_candidate = noTicket
  }
  loadPassengers()
}

/** 多车次模式（列表勾选多行一起抢票）：info = {train_codes, train_date, from_code, from_name, to_code, to_name, seats_hint} */
async function openMulti(info) {
  visible.value = true
  passengers.value = []
  selectedPassengers.value = []
  candidateTrains.value = [...(info.train_codes || [])]
  f.value.train_date = info.train_date || localToday()
  f.value.train_codes = [...(info.train_codes || [])]
  f.value.release_time = null
  f.value.allow_candidate = false
  // 席别建议：取首个车次有票的席别，否则默认二等座
  const hint = info.seats_hint || {}
  const available = Object.entries(hint)
    .filter(([k, v]) => v === '有' || parseInt(v) > 0)
    .map(([k]) => k)
  f.value.seat_types = available.length ? available.slice(0, 3) : ['second']
  loadPassengers()
}

async function loadPassengers() {
  loadingPassengers.value = true
  try {
    const r = await getPassengers()
    passengers.value = r.data || []
  } catch (e) {
    passengers.value = []
  } finally {
    loadingPassengers.value = false
  }
}

async function submit() {
  if (!f.value.train_codes.length) return ElMessage.warning('请至少选择一个车次')
  if (!f.value.seat_types.length) return ElMessage.warning('请至少选择一个席别')
  if (!selectedPassengers.value.length) return ElMessage.warning('请至少选择一个乘车人')
  if (f.value.mode === 'at_release' && !f.value.release_time) return ElMessage.warning('请填写开售时间')

  const chosen = passengers.value.filter((p) => selectedPassengers.value.includes(p.id_no))
  const train = props.pretrain || {}
  submitting.value = true
  try {
    const r = await createTask({
      name: `${train.from_name || ''}→${train.to_name || ''} ${f.value.train_date}`,
      mode: f.value.mode,
      from_station: train.from_code || train.from_station_code || '',
      from_station_name: train.from_name || train.from_station || '',
      to_station: train.to_code || train.to_station_code || '',
      to_station_name: train.to_name || train.to_station || '',
      train_date: f.value.train_date,
      release_time: f.value.release_time,
      stop_time: f.value.stop_time,
      train_codes: f.value.train_codes,
      seat_types: f.value.seat_types,
      passengers: chosen.map((p) => ({
        name: p.name, id_no: p.id_no, id_type_code: p.id_type_code,
        mobile: p.mobile, ticket_type: p.ticket_type,
      })),
      auto_submit: f.value.auto_submit,
      allow_candidate: f.value.allow_candidate,
      query_interval: f.value.query_interval,
      max_retry: f.value.max_retry,
    })
    await startTask(r.data.id)
    ElMessage.success('任务创建成功，开始抢票！')
    visible.value = false
    emit('created')
  } finally {
    submitting.value = false
  }
}

defineExpose({ open, openMulti })
</script>

<style scoped>
.hint { color: #c0c4cc; font-size: 12px; line-height: 1.4; margin-top: 4px; }
</style>
