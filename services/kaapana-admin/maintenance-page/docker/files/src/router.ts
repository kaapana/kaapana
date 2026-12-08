import { createRouter, createWebHashHistory } from 'vue-router'

export default createRouter({
  history: createWebHashHistory(),
  routes: [
    {
      path: '/platforms',
      name: 'platforms',
      component: () => import('@/views/PlatformsView.vue'),
      meta: { title: 'Platforms' },
    },
    {
      path: '/extensions',
      name: 'extensions',
      component: () => import('@/views/ExtensionsView.vue'),
      meta: { title: 'Extensions' },
    },
    { path: '/:pathMatch(.*)*', redirect: '/platforms' },
  ],
})
