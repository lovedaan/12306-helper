<template>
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
    <el-alert type="info" :closable="false"
      title="QQ邮箱：设置→账户→开启SMTP服务获取授权码；163邮箱：设置→POP3/SMTP开启并获取授权码" />
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { getNotifySettings, saveNotifySettings, testNotify } from '../api'

const f = ref({
  enabled: false, smtp_host: '', smtp_port: 465, use_ssl: true,
  username: '', password: '', sender: '', receiver: '',
})
const saving = ref(false)
const testing = ref(false)

onMounted(async () => {
  const r = await getNotifySettings()
  f.value = { ...f.value, ...r.data }
})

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
