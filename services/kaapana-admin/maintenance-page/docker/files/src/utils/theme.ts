import type { ThemeDefinition } from 'vuetify'

export const THEME_LIGHT = 'kaapanaThemeLight'
export const THEME_DARK = 'kaapanaThemeDark'

function relativeLuminance(hex: string): number {
  const channel = (v: number) => {
    const c = v / 255
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  }
  const h = hex.replace('#', '')
  const [r, g, b] = [0, 2, 4].map((i) => channel(parseInt(h.slice(i, i + 2), 16)))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrastRatio(background: string, foreground: string): number {
  const [a, b] = [relativeLuminance(background), relativeLuminance(foreground)]
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
}

function contrastingColor(background: string): string {
  return contrastRatio(background, '#000000') >= contrastRatio(background, '#FFFFFF')
    ? '#000000'
    : '#FFFFFF'
}

function withForegrounds(theme: ThemeDefinition): ThemeDefinition {
  const colors = { ...theme.colors } as Record<string, string>
  for (const [key, value] of Object.entries(theme.colors ?? {})) {
    if (!key.startsWith('on-')) colors[`on-${key}`] = contrastingColor(value as string)
  }
  return { ...theme, colors }
}

export const themeLight: ThemeDefinition = withForegrounds({
  dark: false,
  colors: {
    primary: '#005BA0',
    secondary: '#5A696E',
    background: '#EEEEEE',
    surface: '#FFFFFF',
    'surface-light': '#F5F5F5',
    'surface-bright': '#FFFFFF',
    'surface-variant': '#424242',
    error: '#C62828',
    warning: '#EF6C00',
    success: '#2E7D32',
    info: '#0277BD',
    accent: '#000000',
  },
})

export const themeDark: ThemeDefinition = withForegrounds({
  dark: true,
  colors: {
    primary: '#42A5F5',
    secondary: '#5A696E',
    background: '#121212',
    surface: '#1E1E1E',
    'surface-light': '#383838',
    'surface-bright': '#424242',
    'surface-variant': '#C8C8C8',
    error: '#EF5350',
    warning: '#FFA726',
    success: '#66BB6A',
    info: '#29B6F6',
    accent: '#FFFFFF',
  },
})
