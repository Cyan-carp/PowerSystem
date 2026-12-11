<script setup lang="ts">
import PredictionQuality from '../components/PredictionQuality.vue'
import PredictionReview from '../components/PredictionReview.vue'
import { useCachedPage } from '../lib/page-cache'

/* 两个面板各自取数、各自带「刷新」按钮；这里只做缓存，不自动刷新（TTL 0） */
defineOptions({ name: 'ModelQualityView' })
useCachedPage('ModelQualityView')
</script>

<template>
  <!-- 独立页面：模型质量关注「模型准不准、要不要换」，与线上故障预测是两件事。
       组件本身自带卡片布局与页签内状态，这里不再包一层容器，避免双层面板边框。 -->
  <PredictionQuality />
  <PredictionReview />
</template>
