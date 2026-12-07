<template>
  <el-container class="layout">
    <el-aside width="220px" class="aside">
      <div class="logo">
        <el-icon :size="22"><Van /></el-icon>
        <span>12306 购票助手</span>
      </div>
      <el-menu :default-active="$route.path" router background-color="#1c2333" text-color="#b6c0d3" active-text-color="#ffffff">
        <el-menu-item index="/dashboard"><el-icon><Odometer /></el-icon>仪表盘</el-menu-item>
        <el-menu-item index="/query"><el-icon><Search /></el-icon>余票查询</el-menu-item>
        <el-menu-item index="/tasks"><el-icon><AlarmClock /></el-icon>抢票任务</el-menu-item>
        <el-menu-item index="/orders"><el-icon><Tickets /></el-icon>订单记录</el-menu-item>
        <el-menu-item index="/settings"><el-icon><Bell /></el-icon>通知设置</el-menu-item>
      </el-menu>
    </el-aside>
    <el-container>
      <el-header class="header">
        <div class="user-info" v-if="username">
          <el-icon><User /></el-icon>
          <span>{{ username }}</span>
          <el-divider direction="vertical" />
          <el-button link type="danger" @click="doLogout">退出登录</el-button>
        </div>
      </el-header>
      <el-main class="main">
        <router-view />
        <el-backtop target=".el-main" :right="28" :bottom="60" />
      </el-main>
    </el-container>
  </el-container>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { Van, Odometer, Search, AlarmClock, Tickets, Bell, User } from '@element-plus/icons-vue'
import { logout } from '../api'

const router = useRouter()
const username = ref(localStorage.getItem('username') || '')

async function doLogout() {
  try { await logout() } catch (e) { /* ignore */ }
  localStorage.removeItem('token')
  localStorage.removeItem('username')
  router.push('/login')
}
</script>

<style scoped>
.layout { height: 100vh; }
.aside { background: #1c2333; }
.logo {
  color: #fff; height: 60px; display: flex; align-items: center; gap: 10px;
  padding-left: 24px; font-size: 16px; font-weight: 600; letter-spacing: 1px;
}
.aside .el-menu { border-right: none; }
.header {
  background: #fff; display: flex; align-items: center; justify-content: flex-end;
  box-shadow: 0 1px 4px rgba(31, 45, 61, 0.08); z-index: 1;
}
.user-info { display: flex; align-items: center; gap: 8px; color: #606266; }
.main { padding: 20px; overflow-y: auto; }
</style>
