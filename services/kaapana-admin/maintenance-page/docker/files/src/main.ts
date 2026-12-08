import { createApp } from 'vue'
import { createPinia } from 'pinia'
import router from './router'
import vuetify from './plugins/vuetify'
import App from './App.vue'

import '@fontsource/roboto/300.css'
import '@fontsource/roboto/400.css'
import '@fontsource/roboto/500.css'
import 'vuetify/styles'
import '@mdi/font/css/materialdesignicons.css'

createApp(App).use(createPinia()).use(router).use(vuetify).mount('#app')
