window.app.component('lnbits-language-dropdown', {
  template: '#lnbits-language-dropdown',
  props: {compact: Boolean},
  computed: {
    nativeFlags() {
      const canvas = document.createElement('canvas')
      canvas.width = 128
      canvas.height = 40
      const ctx = canvas.getContext('2d')
      if (!ctx) return {}
      ctx.font = '24px sans-serif'
      function draw(text) {
        ctx.clearRect(0, 0, 128, 40)
        ctx.fillText(text, 0, 30)
        return canvas.toDataURL()
      }
      const supported = {}
      for (const lang of this.langs) {
        const [flag] = lang.display.split(' ')
        const characters = Array.from(flag)
        const glyph = draw(flag)
        supported[lang.value] =
          glyph !== draw(characters.join('\u200b')) &&
          glyph !== draw(characters[0])
      }
      return supported
    },
    currentLanguage() {
      return (
        this.langs.find(lang => lang.value === window.i18n.global.locale) || {
          value: 'en',
          label: 'English',
          display: '🇬🇧 EN'
        }
      )
    }
  },
  methods: {
    activeLanguage(lang) {
      return window.i18n.global.locale === lang
    },
    changeLanguage(newValue) {
      this.g.locale = newValue
      window.i18n.global.locale = newValue
      this.$q.localStorage.set('lnbits.lang', newValue)
      this.$emit('language-changed', newValue)
    }
  },
  data() {
    return {
      langs: [
        {value: 'en', label: 'English', display: '🇬🇧 EN'},
        {value: 'de', label: 'Deutsch', display: '🇩🇪 DE'},
        {value: 'es', label: 'Español', display: '🇪🇸 ES'},
        {value: 'jp', label: '日本語', display: '🇯🇵 JP'},
        {value: 'cn', label: '中文', display: '🇨🇳 CN'},
        {value: 'fr', label: 'Français', display: '🇫🇷 FR'},
        {value: 'it', label: 'Italiano', display: '🇮🇹 IT'},
        {value: 'pi', label: 'Pirate', display: '🏴‍☠️ PI'},
        {value: 'nl', label: 'Nederlands', display: '🇳🇱 NL'},
        {value: 'we', label: 'Cymraeg', display: '🏴󠁧󠁢󠁷󠁬󠁳󠁿 CY'},
        {value: 'pl', label: 'Polski', display: '🇵🇱 PL'},
        {value: 'pt', label: 'Português', display: '🇵🇹 PT'},
        {value: 'br', label: 'Português do Brasil', display: '🇧🇷 BR'},
        {value: 'cs', label: 'Česky', display: '🇨🇿 CS'},
        {value: 'sk', label: 'Slovensky', display: '🇸🇰 SK'},
        {value: 'kr', label: '한국어', display: '🇰🇷 KR'},
        {value: 'fi', label: 'Suomi', display: '🇫🇮 FI'},
        {value: 'fo', label: 'Føroyskt', display: '🇫🇴 FO'}
      ]
    }
  }
})
