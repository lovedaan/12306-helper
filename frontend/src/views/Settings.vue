<template>
  <div>
    <!-- IP 管理（防封） -->
    <div class="page-card" style="max-width: 720px; margin-bottom: 16px">
      <div class="flex-between">
        <h3 class="page-title" style="margin: 0">IP 管理（防封）</h3>
        <el-button size="small" :loading="probing" @click="probeCdnNow">立即优选 CDN</el-button>
      </div>

      <el-alert type="info" :closable="false" style="margin: 12px 0"
        title="余票查询走 CDN 节点/代理分散来源 IP，登录与下单始终走 12306 主站保证会话稳定；查询失败自动回退主站。" />

      <el-form label-width="110px" size="default">
        <el-form-item label="CDN 优选">
          <el-switch v-model="ip.cdn_enabled" />
          <span class="ip-status">
            种子 {{ ipStatus.cdn?.seeds || 0 }} · 可用 <b :style="{ color: (ipStatus.cdn?.available || 0) > 0 ? '#67c23a' : '#f56c6c' }">{{ ipStatus.cdn?.available || 0 }}</b> ·
            {{ ipStatus.cdn?.probing ? '测速中...' : (ipStatus.cdn?.ready ? '已就绪' : '未就绪(回退直连)') }}
          </span>
        </el-form-item>
        <el-form-item label="可用节点">
          <div class="ip-list">
            <el-tag v-for="t in ipStatus.cdn?.top || []" :key="t.ip" size="small" style="margin-right: 6px">
              {{ t.ip }} · {{ t.latency }}ms
            </el-tag>
            <span v-if="!(ipStatus.cdn?.top || []).length" class="ip-hint">暂无，点击右上角「立即优选」开始测速</span>
          </div>
        </el-form-item>
        <el-form-item label="代理池">
          <el-switch v-model="ip.proxy_enabled" />
          <span class="ip-status">健康 {{ ipStatus.proxy?.healthy || 0 }} / 已配置 {{ ipStatus.proxy?.configured || 0 }}</span>
        </el-form-item>
        <el-form-item label="代理列表">
          <el-input v-model="proxyText" type="textarea" :rows="4"
            placeholder="每行一个代理，支持 http/socks5，如：&#10;http://127.0.0.1:7890&#10;socks5://user:pass@host:port" />
        </el-form-item>
        <el-form-item label="查询最小间隔">
          <el-input-number v-model="ip.query_interval_min" :min="0.2" :max="60" :step="0.5" /> 秒
          <span class="ip-status">全局节流：所有任务的查询请求共享此下限（跨任务防叠加限流）</span>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="savingIp" @click="saveIp">保存 IP 设置</el-button>
          <el-button :loading="probingProxy" @click="probeProxyNow">测试代理连通性</el-button>
        </el-form-item>
      </el-form>
    </div>

    <!-- 邮件通知 -->
    <div class="page-card" style="max-width: 560px">
      <h3 class="page-title">邮件通知设置</h3>
      <el-form label-width="100px">
        <el-form-item label="启用通知">
          <el-switch v-model="f.enabled" />
        </el-form-item>
        <el-form-item label="SMTP 服务器">
          <el-input v-model="f.smtp_host" placeholder="如 smtp.qq.com" />
        </el-form-item>
        <el-form-item label="端口">
          <el-input-number v-model="f.smtp_port" :min="1" :max="65535" style="width: 180px" />
          <el-checkbox v-model="f.use_ssl" label="SSL" style="margin-left: 16px" />
        </el-form-item>
        <el-form-item label="发件邮箱">
          <el-input v-model="f.username" placeholder="发件邮箱账号" />
        </el-form-item>
        <el-form-item label="授权码">
          <el-input v-model="f.password" type="password" show-password placeholder="邮箱 SMTP 授权码（非登录密码）" />
        </el-form-item>
        <el-form-item label="收件邮箱">
          <el-input v-model="f.receiver" placeholder="接收抢票结果通知的邮箱" />
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="saving" @click="save">保存设置</el-button>
          <el-button :loading="testing" @click="test">发送测试邮件</el-button>
        </el-form-item>
      </el-form>
      <el-divider />
      <h3 class="page-title">微信推送（Server酱）</h3>
      <el-form label-width="100px">
        <el-form-item label="启用推送">
          <el-switch v-model="f.serverchan_enabled" />
        </el-form-item>
        <el-form-item label="SendKey">
          <el-input v-model="f.serverchan_key" placeholder="在 https://sct.ftqq.com 免费获取" />
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="saving" @click="save">保存设置</el-button>
          <span class="hint">开启后：发现余票 / 抢票成功 / 候补下单成功 / 截止停止 都会同时推送到微信</span>
        </el-form-item>
      </el-form>
      <el-alert type="info" :closable="false"
        title="QQ邮箱：设置→账户→开启SMTP服务获取授权码；Server酱：sct.ftqq.com 微信扫码登录后复制 SendKey" />
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { getNotifySettings, saveNotifySettings, testNotify, getIpStatus, getIpSettings, saveIpSettings, probeCdn, probeProxy } from '../api'

// ---- 邮件 ----
const f = ref({
  enabled: false, smtp_host: '', smtp_port: 465, use_ssl: true,
  username: '', password: '', sender: '', receiver: '',
  serverchan_enabled: false, serverchan_key: '',
})
const saving = ref(false)
const testing = ref(false)

// ---- IP 管理 ----
const ip = ref({ cdn_enabled: true, proxy_enabled: false, proxies: [], query_interval_min: 1 })
const ipStatus = ref({})
const proxyText = ref('')
const savingIp = ref(false)
const probing = ref(false)
const probingProxy = ref(false)
let statusTimer = null

onMounted(async () => {
  const [notify, ipSet] = await Promise.allSettled([getNotifySettings(), getIpSettings()])
  if (notify.status === 'fulfilled') f.value = { ...f.value, ...notify.value.data }
  if (ipSet.status === 'fulfilled') {
    ip.value = { ...ip.value, ...ipSet.value.data }
    proxyText.value = (ip.value.proxies || []).join('\n')
  }
  await refreshIpStatus()
  statusTimer = setInterval(refreshIpStatus, 4000)
})

async function refreshIpStatus() {
  try {
    const r = await getIpStatus()
    ipStatus.value = r.data || {}
  } catch (e) { /* ignore */ }
}

async function saveIp() {
  savingIp.value = true
  try {
    const proxies = proxyText.value.split('\n').map((s) => s.trim()).filter(Boolean)
    await saveIpSettings({ ...ip.value, proxies })
    ElMessage.success('IP 设置已保存')
    await refreshIpStatus()
  } finally {
    savingIp.value = false
  }
}

async function probeCdnNow() {
  probing.value = true
  try {
    await probeCdn()
    ElMessage.success('CDN 测速已启动，稍后刷新查看可用节点')
  } finally {
    probing.value = false
  }
}

async function probeProxyNow() {
  probingProxy.value = true
  try {
    await probeProxy()
    ElMessage.success('代理连通性测试完成')
    await refreshIpStatus()
  } finally {
    probingProxy.value = false
  }
}

onBeforeUnmount(() => clearInterval(statusTimer))

async function save() {
  saving.value = true
  try {
    await saveNotifySettings(f.value)
    ElMessage.success('保存成功')
  } finally {
    saving.value = false
  }
}

async function test() {
  testing.value = true
  try {
    await testNotify()
    ElMessage.success('测试邮件已发送，请查收')
  } finally {
    testing.value = false
  }
}
</script>

<style scoped>
.ip-status { color: #909399; font-size: 12px; margin-left: 12px; }
.ip-hint { color: #c0c4cc; font-size: 12px; }
.ip-list { display: flex; flex-wrap: wrap; gap: 4px; }
.hint { color: #909399; font-size: 12px; margin-left: 12px; }
</style>

