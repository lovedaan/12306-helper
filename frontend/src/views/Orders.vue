<template>
  <div class="page-card">
    <h3 class="page-title">订单记录</h3>
    <el-table :data="orders" size="large" v-loading="loading">
      <el-table-column prop="order_id" label="订单号" width="180" />
      <el-table-column prop="train_date" label="乘车日期" width="110" />
      <el-table-column prop="train_code" label="车次" width="90" />
      <el-table-column label="区间" min-width="160">
        <template #default="{ row }">{{ row.from_station_name }} → {{ row.to_station_name }}</template>
      </el-table-column>
      <el-table-column label="席别" width="110">
        <template #default="{ row }"><el-tag size="small" v-for="s in row.seat_types" :key="s" style="margin-right:4px">{{ s }}</el-tag></template>
      </el-table-column>
      <el-table-column label="乘车人" width="140">
        <template #default="{ row }">{{ (row.passengers || []).join('、') }}</template>
      </el-table-column>
      <el-table-column prop="status" label="状态" width="100">
        <template #default="{ row }"><el-tag type="warning" size="small">{{ row.status }}</el-tag></template>
      </el-table-column>
      <el-table-column prop="message" label="信息" min-width="150" show-overflow-tooltip />
    </el-table>
    <el-empty v-if="!loading && !orders.length" description="暂无订单记录，抢票成功后会显示在这里" />
    <el-alert type="info" :closable="false" style="margin-top: 16px"
      title="抢票成功后请在 30 分钟内登录 12306 官网或 App 完成支付，超时订单将自动取消。" />
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { getOrders } from '../api'

const orders = ref([])
const loading = ref(false)

onMounted(async () => {
  loading.value = true
  try {
    const r = await getOrders()
    orders.value = r.data
  } finally {
    loading.value = false
  }
})
</script>
