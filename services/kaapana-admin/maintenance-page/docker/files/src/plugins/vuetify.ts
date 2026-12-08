import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import * as directives from 'vuetify/directives'
import { aliases, mdi } from 'vuetify/iconsets/mdi'
import { THEME_DARK, THEME_LIGHT, themeDark, themeLight } from '@/utils/theme'

export default createVuetify({
  components,
  directives,
  theme: {
    defaultTheme: THEME_LIGHT,
    themes: { [THEME_LIGHT]: themeLight, [THEME_DARK]: themeDark },
  },
  icons: { defaultSet: 'mdi', aliases, sets: { mdi } },
})
