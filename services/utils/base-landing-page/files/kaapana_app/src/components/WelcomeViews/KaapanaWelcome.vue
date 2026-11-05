
<template lang="pug">
  v-layout(row='')
    v-flex.text-xs-left(sm8, d-flex)
      v-card
        v-card-text.text-xs-left
          v-layout
            v-flex(xs12, py-1)
              div(style={'margin': '9px', 'margin-top': '10px'})
                img(src='../../assets/img/racoon_kaapana.png', alt='Vuetify', width='70%')
                h1 RACOON JIP - The AI platform in RACOON
    v-flex.text-xs-left(sm4 d-flex)
      v-card(width='100%')
        v-card-text.text-xs-left()
          div
            h2 Welcome {{ currentUser.username }}!
            p Join us on Mattermost or drop us an email!
            hr.my-2
        v-card-text
          v-layout(row='', wrap='')
            v-flex( py-1)
              v-card(href="https://chat.firemetrics.ai/signup_user_complete/?id=59b9ib68k7fg7qjajt6ao5wbge&md=link&sbr=su", target="_blank" elevation=0)
                v-card-title.justify-center
                  v-icon(x-large) mdi-slack
                v-card-text
                  span Mattermost
            v-flex(py-1)
              v-card(href="mailto:racoon-team@lists.dkfz.de?subject=RACOON%20JIP%20Support%20Question" elevation=0)
                v-card-title.justify-center
                  v-icon(x-large) mdi-email
                v-card-text
                  span racoon-team@lists.dkfz.de
            v-flex(py-1)
              v-card(to="/web/system/Documentation" elevation=0)
                v-card-title.justify-center
                  v-icon(x-large) mdi-book-open
                v-card-text
                  span Documentation
        v-card-text
          v-layout(row='', justify-center='')
            v-flex(xs6, py-1, px-1)
              img(src='../../assets/img/dkfz.png', alt='DKFZ Logo', style='max-width: 100%; height: auto; margin-right: 12px;')
            v-flex(xs6, py-1, px-1)
              img(src='../../assets/img/mic_logo.webp', alt='MIC Logo', style='max-width: 100%; height: auto; margin-left: 12px;')
</template>

<script>
import { mapGetters } from "vuex";

export default {
  name: 'KaapanaWelcome',
  props: {

  },
  computed: {
    ...mapGetters(["commonData", "currentUser"])
  },
  methods:{
    refreshIFrame: function(event){
      this.$refs.iframe.src = this.$refs.iframe.src
    }
  }
}
</script>

<!-- Add "scoped" attribute to limit CSS to this component only -->
<style scoped lang="scss">

</style>
