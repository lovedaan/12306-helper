<template>
  <div class="login-page">
    <div class="login-card">
      <h2>🚄 12306 购票助手</h2>
      <p class="subtitle">使用手机「铁路12306」App 扫码登录</p>

      <div class="qr-area" v-loading="loading">
        <template v-if="qrImage">
          <img :src="'data:image/png;base64,' + qrImage" class="qr-img" :class="{ expired: status === 'expired' }" />
          <div class="status" :style="{ color: statusColor }">{{ statusText }}</div>
          <el-button v-if="status === 'expired' || status === 'error'" type="primary" plain @click="refreshQR" style="margin-top: 12px">
            刷新二维码
          </el-button>
        </template>
        <el-empty v-else-if="!loading" description="点击下方按钮获取二维码" />
      </div>

      <el-button type="primary" size="large" style="width: 100%" :loading="loading" @click="refreshQR">
        {{ qrImage ? '重新获取' : '获取登录二维码' }}
      </el-button>

      <p class="tips">扫码后请在手机上点击「确认登录」</p>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { createQRCode, getQRStatus } from '../api'

const router = useRouter()
const loading = ref(false)
const qrImage = ref('')
const challengeId = ref('')
const status = ref('init')
let timer = null

const statusMap = {
  init: ['等待获取二维码', '#909399'],
  waiting: ['请使用 12306 App 扫码', '#e6a23c'],
  scanned: ['已扫码，请在手机上确认', '#409eff'],
  confirmed: ['登录成功！正在跳转...', '#67c23a'],
  expired: ['二维码已过期', '#f56c6c'],
  error: ['系统异常，请重试', '#f56c6c'],
}
const statusText = computed(() => statusMap[status.value]?.[0] || status.value)
const statusColor = computed(() => statusMap[status.value]?.[1] || '#909399')

async function refreshQR() {
  stopPoll()
  loading.value = true
  status.value = 'init'
  try {
    const r = await createQRCode()
    qrImage.value = r.data.image
    challengeId.value = r.data.challenge_id
    status.value = 'waiting'
    startPoll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function startPoll() {
  timer = setInterval(async () => {
    if (!challengeId.value) return
    try {
      const r = await getQRStatus(challengeId.value)
      const d = r.data
      status.value = d.status
      if (d.status === 'confirmed') {
        stopPoll()
        localStorage.setItem('token', d.token)
        localStorage.setItem('username', d.username)
        ElMessage.success(`欢迎您，${d.username}`)
        router.push('/dashboard')
      } else if (d.status === 'expired') {
        stopPoll()
      }
    } catch (e) {
      stopPoll()
    }
  }, 2000)
}

function stopPoll() {
  if (timer) { clearInterval(timer); timer = null }
}

onBeforeUnmount(stopPoll)
</script>

<style scoped>
.login-page {
  height: 100vh; display: flex; align-items: center; justify-content: center;
  background: linear-gradient(135deg, #1e3a8a 0%, #3b82f6 55%, #60a5fa 100%);
}
.login-card {
  width: 380px; background: #fff; border-radius: 16px; padding: 36px 32px;
  text-align: center; box-shadow: 0 20px 50px rgba(0, 0, 0, 0.25);
}
h2 { margin: 0 0 6px; color: #1f2d3d; }
.subtitle { color: #909399; font-size: 13px; margin: 0 0 20px; }
.qr-area { min-height: 230px; display: flex; flex-direction: column; align-items: center; justify-content: center; margin-bottom: 20px; }
.qr-img { width: 200px; height: 200px; border-radius: 8px; transition: filter 0.3s; }
.qr-img.expired { filter: blur(4px) grayscale(0.8); }
.status { margin-top: 10px; font-size: 14px; font-weight: 500; }
.tips { color: #c0c4cc; font-size: 12px; margin: 14px 0 0; }
</style>
