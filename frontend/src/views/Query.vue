<template>
  <div>
    <div class="page-card">
      <div class="flex-between">
        <h3 class="page-title" style="margin: 0">余票查询</h3>
        <el-radio-group v-model="activeTab">
          <el-radio-button value="direct">直达</el-radio-button>
          <el-radio-button value="transfer">中转</el-radio-button>
        </el-radio-group>
      </div>

      <el-form inline style="margin-top: 16px">
        <el-form-item label="出发站">
          <el-select-v2 v-model="form.from_station" :options="stationOptions" filterable placeholder="输入站名/拼音" style="width: 160px" />
        </el-form-item>
        <el-form-item>
          <el-button circle @click="swapStations"><el-icon><Sort /></el-icon></el-button>
        </el-form-item>
        <el-form-item label="到达站">
          <el-select-v2 v-model="form.to_station" :options="stationOptions" filterable placeholder="输入站名/拼音" style="width: 160px" />
        </el-form-item>
        <el-form-item>
          <el-checkbox v-model="onlyHasTicket">只看有票</el-checkbox>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="loading" @click="doQuery">查询</el-button>
        </el-form-item>
      </el-form>

      <!-- 12306 风格日期条 -->
      <div class="date-strip">
        <div
          v-for="(d, i) in dateDays"
          :key="i"
          class="day-item"
          :class="{ 'day-active': form.train_date === fmtDay(d), 'day-disabled': i > 14 }"
          @click="onDayClick(d, i)"
        >
          <div class="day-title">{{ dayTitle(d, i) }}</div>
          <div class="day-date">{{ fmtDay(d).slice(5) }}</div>
        </div>
      </div>
      <div class="date-tip">预售期 15 天（含乘车日）；灰色日期暂不可购，点击查看起售时间</div>

      <!-- 直达结果 -->
      <template v-if="activeTab === 'direct'">
        <div class="filter-row" v-if="fromOptions.length > 1 || toOptions.length > 1">
          <div class="filter-line" v-if="fromOptions.length > 1">
            <span class="filter-label">出发车站：</span>
            <el-checkbox-group v-model="fromFilter">
              <el-checkbox-button v-for="s in fromOptions" :key="s" :value="s">{{ s }}</el-checkbox-button>
            </el-checkbox-group>
          </div>
          <div class="filter-line" v-if="toOptions.length > 1">
            <span class="filter-label">到达车站：</span>
            <el-checkbox-group v-model="toFilter">
              <el-checkbox-button v-for="s in toOptions" :key="s" :value="s">{{ s }}</el-checkbox-button>
            </el-checkbox-group>
          </div>
        </div>

        <div class="batch-bar" v-if="selectedRows.length">
          已选 <b>{{ selectedRows.length }}</b> 个车次：
          <el-tag v-for="r in selectedRows" :key="r.train_no" size="small" style="margin-right: 4px">{{ r.train_code }}</el-tag>
          <el-button type="primary" size="small" style="margin-left: 12px" @click="batchGrab">一起抢票</el-button>
          <el-button size="small" @click="clearSelection">清空</el-button>
        </div>

        <el-table
          ref="tableRef"
          :data="filteredTrains"
          v-loading="loading"
          size="large"
          :max-height="560"
          :default-sort="{ prop: 'start_time' }"
          @selection-change="onSelectionChange"
        >
          <el-table-column type="selection" width="40" fixed />
          <el-table-column prop="train_code" label="车次" width="92" fixed>
            <template #default="{ row }">
              <el-tooltip content="点击查看完整经停线路" placement="top">
                <span class="train-code-link" @click.stop="showRoute(row)">{{ row.train_code }}</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column prop="start_time" label="出发" width="80" sortable />
          <el-table-column prop="arrive_time" label="到达" width="80" />
          <el-table-column prop="duration" label="历时" width="88" />
          <el-table-column prop="from_station" label="出发站" width="108" />
          <el-table-column prop="to_station" label="到达站" width="108" />
          <el-table-column v-for="k in SEAT_ORDER" :key="k" :label="mergedSeatLabels[k] || k" min-width="76">
            <template #default="{ row }">
              <span class="seat-cell" :class="seatDisplay(row, k).cls">{{ seatDisplay(row, k).text }}</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="96" fixed="right">
            <template #default="{ row }">
              <el-button type="primary" link :disabled="!row.can_buy && !row.can_candidate" @click="createTaskFromTrain(row)">抢票</el-button>
            </template>
          </el-table-column>
        </el-table>
      </template>

      <!-- 中转结果 -->
      <template v-else>
        <el-table :data="transfers" v-loading="loading" size="large">
          <el-table-column label="出发 → 到达" width="130">
            <template #default="{ row }">
              <div>{{ row.start_time }}</div>
              <div class="sub-line">{{ row.arrive_time }}<span v-if="row.arrive_date !== row.train_date" class="next-day">次日</span></div>
            </template>
          </el-table-column>
          <el-table-column prop="total_duration" label="总历时" width="86" />
          <el-table-column label="换乘路线" min-width="210">
            <template #default="{ row }">
              <div class="route-line">
                {{ row.from_station }} → <span class="middle-station">{{ row.middle_station }}</span> → {{ row.to_station }}
              </div>
              <div class="sub-line">
                <el-tag size="small" :type="row.same_station ? 'success' : 'warning'" effect="plain">
                  {{ row.same_train ? '同车换乘' : row.same_station ? '同站换乘' : '换站换乘' }}
                </el-tag>
                <span v-if="row.wait_time" style="margin-left: 6px">等待 {{ row.wait_time }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="第一程" min-width="220">
            <template #default="{ row }">
              <div class="seg-line" v-if="row.segments[0]">
                <b>{{ row.segments[0].train_code }}</b>
                {{ row.segments[0].from_station }}→{{ row.segments[0].to_station }}
                {{ row.segments[0].start_time }}-{{ row.segments[0].arrive_time }}
                <div class="seat-chips">
                  <span v-for="c in segSeatChips(row.segments[0])" :key="c.label" class="chip" :class="{ 'chip-none': !c.ok }">
                    {{ c.label }} {{ c.text }}
                  </span>
                </div>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="第二程" min-width="220">
            <template #default="{ row }">
              <div class="seg-line" v-if="row.segments[1]">
                <b>{{ row.segments[1].train_code }}</b>
                {{ row.segments[1].from_station }}→{{ row.segments[1].to_station }}
                {{ row.segments[1].start_time }}-{{ row.segments[1].arrive_time }}
                <div class="seat-chips">
                  <span v-for="c in segSeatChips(row.segments[1])" :key="c.label" class="chip" :class="{ 'chip-none': !c.ok }">
                    {{ c.label }} {{ c.text }}
                  </span>
                </div>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="110" fixed="right">
            <template #default="{ row }">
              <el-button type="primary" link size="small" @click="goDirect(row, 0)">查第一程</el-button>
              <el-button type="primary" link size="small" @click="goDirect(row, 1)">查第二程</el-button>
            </template>
          </el-table-column>
        </el-table>
      </template>
    </div>

    <TaskDialog ref="taskDialog" :seat-labels="mergedSeatLabels" :pretrain="pretrain" />
    <TrainRouteDialog ref="routeDialog" />
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { Sort } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { searchStations, queryTickets, queryTransfer, getSeatLabels } from '../api'
import TaskDialog from './TaskDialog.vue'
import TrainRouteDialog from './TrainRouteDialog.vue'

const stationOptions = ref([])
const stationNameMap = ref({})
const seatLabels = ref({})
const trains = ref([])
const transfers = ref([])
const loading = ref(false)
const taskDialog = ref(null)
const routeDialog = ref(null)
const tableRef = ref(null)
const pretrain = ref(null)
const selectedRows = ref([])
const onlyHasTicket = ref(false)
const activeTab = ref('direct')
const fromFilter = ref([])
const toFilter = ref([])
const form = ref({
  from_station: '',
  to_station: '',
  train_date: fmtDay(new Date()),
})

// 与后端 seats 字典对齐的席别顺序 / 候补席别代码
const SEAT_ORDER = [
  'business', 'premier_first', 'first', 'second', 'advanced_soft_sleep',
  'soft_sleep', 'hard_sleep', 'soft_seat', 'hard_seat', 'no_seat',
]
const SEAT_CODE_OF = {
  business: ['9'], premier_first: ['P', 'D'], first: ['M'], second: ['O'],
  advanced_soft_sleep: ['6', 'A'], soft_sleep: ['4', 'I', 'F'], hard_sleep: ['3', 'J'],
  soft_seat: ['2'], hard_seat: ['1'], no_seat: ['O', 'W'],
}

// 前端兜底映射：标签接口加载失败时表头仍显示中文（与后端 SEAT_KEY_LABELS 一致）
const FALLBACK_SEAT_LABELS = {
  business: '商务座', premier_first: '优选一等座', first: '一等座', second: '二等座',
  advanced_soft_sleep: '高级软卧', soft_sleep: '软卧/一等卧', hard_sleep: '硬卧/二等卧',
  soft_seat: '软座', hard_seat: '硬座', no_seat: '无座',
}
const mergedSeatLabels = computed(() => ({ ...FALLBACK_SEAT_LABELS, ...seatLabels.value }))

// ---- 日期条：今天起 17 格，前 15 格可选（预售期15天），后 2 格置灰提示起售时间 ----
const dateDays = computed(() =>
  Array.from({ length: 17 }, (_, i) => {
    const d = new Date()
    d.setHours(0, 0, 0, 0)
    d.setDate(d.getDate() + i)
    return d
  })
)

function fmtDay(d) {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function dayTitle(d, i) {
  const wd = '日一二三四五六'[d.getDay()]
  if (i === 0) return `今天周${wd}`
  if (i === 1) return `明天周${wd}`
  return `周${wd}`
}

function onDayClick(d, i) {
  if (i <= 14) {
    form.value.train_date = fmtDay(d)
    return
  }
  const sale = new Date(d)
  sale.setDate(sale.getDate() - 14)
  ElMessage.info(
    `「${fmtDay(d).slice(5)}」的车票已超过 15 天预售期，将于「${fmtDay(sale).slice(5)}」起售（各车站起售时刻以 12306 公布为准，一般为 8:00~18:00 整点/半点分批放票），届时可回来查询抢票`
  )
}

// ---- 直达：站点筛选 + 席别展示 ----
const fromOptions = computed(() => [...new Set(trains.value.map((t) => t.from_station))])
const toOptions = computed(() => [...new Set(trains.value.map((t) => t.to_station))])
const filteredTrains = computed(() =>
  trains.value.filter(
    (t) =>
      (fromFilter.value.length === 0 || fromFilter.value.includes(t.from_station)) &&
      (toFilter.value.length === 0 || toFilter.value.includes(t.to_station))
  )
)

function seatDisplay(row, key) {
  const v = row.seats?.[key]
  if (v === '有') return { text: '有', cls: 'count-plenty' }
  if (v && /^\d+$/.test(v) && Number(v) > 0) {
    return { text: v, cls: Number(v) <= 5 ? 'count-few' : 'count-plenty' }
  }
  // 未开通的席别（'--'）永远灰色，不显示候补
  if (v === '--' || !v) return { text: '--', cls: 'count-none' }
  // 无票：该席别代码与候补席别码串有交集 → 候补；但排队已满的显示灰色候补
  const codes = row.candidate_seat_codes || ''
  const able = row.can_candidate && (SEAT_CODE_OF[key] || []).some((c) => codes.includes(c))
  if (able) {
    const full = (row.full_seats || []).some((c) => (SEAT_CODE_OF[key] || []).includes(c))
    if (full) return { text: '候补', cls: 'count-candidate-full' }
    return { text: '候补', cls: 'count-candidate' }
  }
  return { text: '无', cls: 'count-none' }
}

// ---- 线路弹窗 ----
function showRoute(row) {
  // 行数据没有 train_date（查询日期是页面级参数），必须带上页面选择的日期
  routeDialog.value.open({ ...row, train_date: form.value.train_date })
}

// ---- 多选批量抢票 ----
function onSelectionChange(rows) {
  selectedRows.value = rows
}

function clearSelection() {
  tableRef.value?.clearSelection()
  selectedRows.value = []
}

function batchGrab() {
  if (!selectedRows.value.length) return
  const trainCodes = selectedRows.value.map((r) => r.train_code)
  pretrain.value = {
    train_codes: trainCodes,
    train_date: form.value.train_date,
    from_code: form.value.from_station,
    from_name: stationNameMap.value[form.value.from_station] || form.value.from_station,
    to_code: form.value.to_station,
    to_name: stationNameMap.value[form.value.to_station] || form.value.to_station,
    seats_hint: selectedRows.value[0]?.seats || {},
  }
  taskDialog.value.openMulti(pretrain.value)
}

// ---- 中转 ----
function numOk(n) {
  if (n === '有') return true
  const v = parseInt(n)
  return !isNaN(v) && v > 0
}

function segSeatChips(seg) {
  return SEAT_ORDER.filter((k) => seg.seats?.[k]).map((k) => {
    const s = seg.seats[k]
    const ok = numOk(s.num)
    return { label: mergedSeatLabels.value[k] || k, ok, text: ok ? (s.num === '有' ? '有' : s.num) : '无' }
  })
}

function swapStations() {
  const a = form.value.from_station
  form.value.from_station = form.value.to_station
  form.value.to_station = a
}

async function loadStations() {
  const r = await searchStations('', 3000)
  stationOptions.value = r.data.map((s) => ({ value: s.code, label: s.name }))
  const map = {}
  r.data.forEach((s) => (map[s.code] = s.name))
  stationNameMap.value = map
}

async function doQuery() {
  if (!form.value.from_station || !form.value.to_station) {
    return ElMessage.warning('请选择出发站和到达站')
  }
  loading.value = true
  try {
    if (activeTab.value === 'direct') {
      const r = await queryTickets({
        from_station: form.value.from_station,
        to_station: form.value.to_station,
        train_date: form.value.train_date,
        only_has_ticket: onlyHasTicket.value,
      })
      trains.value = r.data
      fromFilter.value = []
      toFilter.value = []
      selectedRows.value = []
    } else {
      const r = await queryTransfer({
        from_station: form.value.from_station,
        to_station: form.value.to_station,
        train_date: form.value.train_date,
      })
      transfers.value = r.data
      if (!r.data.length) ElMessage.info('未查到可换乘的中转方案')
    }
  } finally {
    loading.value = false
  }
}

function createTaskFromTrain(row) {
  pretrain.value = {
    ...row,
    train_date: form.value.train_date,
    from_name: row.from_station,
    to_name: row.to_station,
    from_code: form.value.from_station,
    to_code: form.value.to_station,
  }
  // 传入 pretrain（含页面搜索日期），保证弹窗日期与页面一致
  taskDialog.value.open(pretrain.value)
}

/** 中转行 → 跳转直达查询对应程次 */
function goDirect(row, segIndex) {
  const seg = row.segments?.[segIndex]
  if (!seg) return
  activeTab.value = 'direct'
  form.value.from_station = seg.from_telecode
  form.value.to_station = seg.to_telecode
  const d = seg.date || ''
  if (/^\d{8}$/.test(d)) {
    form.value.train_date = `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`
  }
  ElMessage.success(`已切换到直达查询：${seg.from_station} → ${seg.to_station} ${form.value.train_date}，请点击查询`)
}

onMounted(async () => {
  await Promise.allSettled([
    loadStations(),
    getSeatLabels()
      .then((r) => (seatLabels.value = r.data))
      .catch(() => {}),
  ])
  // 席别标签加载失败时（如后端瞬时重启）自动重试一次
  if (!Object.keys(seatLabels.value).length) {
    setTimeout(async () => {
      try {
        const r = await getSeatLabels()
        seatLabels.value = r.data
      } catch (e) {
        /* 已有前端兜底映射 */
      }
    }, 1500)
  }
})
</script>

<style scoped>
/* 日期条 */
.date-strip {
  display: flex;
  gap: 4px;
  overflow-x: auto;
  padding: 2px;
}
.day-item {
  flex: 1;
  min-width: 76px;
  text-align: center;
  border: 1px solid #e4e7ed;
  border-radius: 6px;
  padding: 8px 4px;
  cursor: pointer;
  transition: all 0.2s;
  background: #fff;
}
.day-item:hover { border-color: #409eff; }
.day-title { font-size: 13px; color: #606266; }
.day-date { font-size: 15px; font-weight: 600; color: #1f2d3d; margin-top: 2px; }
.day-active {
  background: #409eff;
  border-color: #409eff;
}
.day-active .day-title,
.day-active .day-date { color: #fff; }
.day-disabled {
  background: #f5f7fa;
  color: #c0c4cc;
  cursor: not-allowed;
}
.day-disabled .day-title { color: #c0c4cc; }
.day-disabled .day-date { color: #c0c4cc; font-weight: 400; }
.date-tip { color: #c0c4cc; font-size: 12px; margin: 8px 0 16px; }

/* 站点筛选 */
.filter-row { margin-bottom: 14px; display: flex; flex-direction: column; gap: 8px; }
.filter-line { display: flex; align-items: center; flex-wrap: wrap; gap: 4px; }
.filter-label { color: #909399; font-size: 13px; white-space: nowrap; }

/* 多选批量条 */
.batch-bar {
  background: #ecf5ff;
  border: 1px solid #d9ecff;
  border-radius: 6px;
  padding: 8px 14px;
  margin-bottom: 12px;
  font-size: 13px;
  color: #606266;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}

/* 车次点击 */
.train-code-link {
  font-weight: 600;
  color: #409eff;
  cursor: pointer;
}
.train-code-link:hover { text-decoration: underline; }

/* 席别单元格 */
.seat-cell { font-weight: 600; }
.count-plenty { color: #67c23a; }
.count-few { color: #e6a23c; }
.count-none { color: #c0c4cc; }
.count-candidate {
  color: #409eff;
  background: #ecf5ff;
  border: 1px solid #d9ecff;
  border-radius: 4px;
  padding: 1px 6px;
  font-size: 12px;
}
.count-candidate-full {
  color: #c0c4cc;
  background: #f4f4f5;
  border: 1px solid #e9e9eb;
  border-radius: 4px;
  padding: 1px 6px;
  font-size: 12px;
  text-decoration: line-through;
}

/* 表头不换行，保持紧凑 */
:deep(.el-table th .cell) { white-space: nowrap; }

/* 中转 */
.sub-line { color: #909399; font-size: 12px; margin-top: 2px; }
.next-day { color: #e6a23c; margin-left: 4px; font-weight: 600; }
.middle-station { color: #409eff; font-weight: 600; }
.route-line { font-size: 14px; }
.seg-line { font-size: 13px; line-height: 1.6; }
.seat-chips { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.chip {
  font-size: 12px;
  border-radius: 4px;
  padding: 0 6px;
  background: #f0f9eb;
  color: #67c23a;
  border: 1px solid #e1f3d8;
}
.chip-none { background: #f4f4f5; color: #c0c4cc; border-color: #e9e9eb; }
</style>
