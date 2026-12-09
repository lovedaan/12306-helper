<template>
  <el-dialog v-model="visible" :title="title" width="520px" :close-on-click-modal="true">
    <div v-loading="loading" class="route-wrap">
      <div class="route-meta" v-if="meta.total">
        全程 {{ meta.total }} 站 · 查询区间
        <el-tag size="small" type="success" style="margin: 0 4px">{{ fromName }}</el-tag>
        →
        <el-tag size="small" type="success" style="margin-left: 4px">{{ toName }}</el-tag>
        （绿色为你的上下车站，区间内高亮显示）
      </div>

      <el-table :data="route" size="small" :max-height="420" :row-class-name="rowClass" v-if="route.length">
        <el-table-column label="车站" width="140">
          <template #default="{ row }">
            <span class="station-name">{{ row.station_name }}</span>
            <el-tag v-if="row.role" size="small" :type="row.role === '上车' ? 'success' : 'warning'" effect="dark" style="margin-left: 6px">
              {{ row.role }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="到达时间" width="110">
          <template #default="{ row }">{{ row.arrive_time }}</template>
        </el-table-column>
        <el-table-column label="出发时间" width="110">
          <template #default="{ row }">{{ row.start_time }}</template>
        </el-table-column>
        <el-table-column label="停留" width="90">
          <template #default="{ row }">{{ row.stopover }}</template>
        </el-table-column>
        <el-table-column label="历时">
          <template #default="{ row }">{{ row.lishi }}</template>
        </el-table-column>
      </el-table>
      <el-empty v-else-if="!loading" description="未获取到经停信息" :image-size="70" />
    </div>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { getTrainRoute } from '../api'

const visible = ref(false)
const loading = ref(false)
const route = ref([])
const meta = ref({ total: 0 })
const title = ref('车次线路')
const fromName = ref('')
const toName = ref('')

async function open(row) {
  visible.value = true
  loading.value = true
  route.value = []
  meta.value = { total: 0 }
  title.value = `车次线路 · ${row.train_code}（${row.train_date}）`
  fromName.value = row.from_station
  toName.value = row.to_station
  try {
    const r = await getTrainRoute({
      train_no: row.train_no,
      train_date: row.train_date,
      from_station: row.from_station,
      to_station: row.to_station,
    })
    route.value = r.data.route
    meta.value = r.data
  } catch (e) {
    ElMessage.error('经停线路查询失败')
  } finally {
    loading.value = false
  }
}

function rowClass({ row }) {
  return row.in_range ? 'row-in-range' : 'row-out-range'
}

defineExpose({ open })
</script>

<style scoped>
.route-wrap { min-height: 200px; }
.route-meta { font-size: 13px; color: #606266; margin-bottom: 10px; }
.station-name { font-weight: 600; }

:deep(.el-table .row-in-range) {
  background: #ecf5ff;
}
:deep(.el-table .row-in-range .station-name) { color: #409eff; }
:deep(.el-table .row-out-range) {
  opacity: 0.42;
}
:deep(.el-table .row-out-range td) { color: #909399; }
</style>
