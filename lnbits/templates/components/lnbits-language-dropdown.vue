<template id="lnbits-language-dropdown">
  <q-btn-dropdown
    dense
    flat
    rounded
    size="md"
    class="q-pl-md"
    :aria-label="currentLanguage.label"
  >
    <template v-slot:label>
      <q-item-section>
        <q-item-label>
          <span
            v-if="nativeFlags[currentLanguage.value]"
            aria-hidden="true"
            v-text="currentLanguage.display.split(' ')[0]"
          ></span>
          <img
            v-else
            :src="
              '/static/images/language-flags/' + currentLanguage.value + '.svg'
            "
            width="22"
            height="16"
            alt=""
            class="vertical-middle"
          />
          <span
            v-if="!compact"
            v-text="currentLanguage.display.split(' ')[1]"
          ></span>
        </q-item-label>
        <q-tooltip><span v-text="currentLanguage.label"></span></q-tooltip>
      </q-item-section>
    </template>
    <q-list v-for="(lang, index) in langs" :key="index">
      <q-item
        clickable
        v-close-popup
        :active="activeLanguage(lang.value)"
        @click="changeLanguage(lang.value)"
      >
        <q-item-section>
          <q-item-label>
            <span
              v-if="nativeFlags[lang.value]"
              aria-hidden="true"
              v-text="lang.display.split(' ')[0]"
            ></span>
            <img
              v-else
              :src="'/static/images/language-flags/' + lang.value + '.svg'"
              width="22"
              height="16"
              alt=""
              class="vertical-middle"
            />
            <span v-text="lang.display.split(' ')[1]"></span>
          </q-item-label>
          <q-tooltip><span v-text="lang.label"></span></q-tooltip>
        </q-item-section>
      </q-item>
    </q-list>
  </q-btn-dropdown>
</template>
