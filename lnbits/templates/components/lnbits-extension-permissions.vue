<template id="lnbits-extension-permissions">
  <q-list bordered separator>
    <q-expansion-item
      v-for="permission of displayItems"
      :key="permission.id"
      dense
      expand-separator
      class="q-pt-xs"
    >
      <template v-slot:header>
        <q-item-section>
          <div class="row items-center q-col-gutter-x-md q-row-gutter-sm">
            <q-item-label
              class="text-weight-medium col-auto"
              style="max-width: 100%"
            >
              <span v-text="permission.label"></span>
              <q-badge
                v-if="
                  [
                    'extension.api.request',
                    'websocket.connect_internal'
                  ].includes(permission.id)
                "
                class="q-ml-xs"
                label="WASM"
              ></q-badge>
            </q-item-label>
            <div
              v-if="
                isConfigurable(permission) ||
                permission.risk.level !== 'low' ||
                permission.badges.length
              "
              class="row items-center q-gutter-xs col-auto q-mb-xs"
              style="max-width: 100%"
            >
              <q-badge v-if="isConfigurable(permission)" color="blue-8">
                <q-icon name="settings" size="14px" class="q-mr-xs"></q-icon>
                <span v-text="$t('extension_permission_configure')"></span>
              </q-badge>
              <q-badge
                v-for="badge of permission.badges"
                :key="badge.key"
                outline
                color="primary"
                v-text="badge.label"
              ></q-badge>
              <q-badge
                v-if="permission.risk.level !== 'low'"
                :color="permission.risk.color"
                v-text="permission.risk.label"
              ></q-badge>
            </div>
          </div>
        </q-item-section>
      </template>

      <div class="q-px-md q-pb-sm">
        <div
          v-if="permission.risk.warning"
          class="row items-center text-negative text-caption q-mb-xs"
        >
          <q-icon name="warning" size="16px" class="q-mr-xs"></q-icon>
          <span v-text="permission.risk.warning"></span>
        </div>
        <p
          v-for="description of permission.descriptions"
          :key="description"
          class="text-caption q-mb-xs"
          v-text="description"
        ></p>
        <ul
          v-if="
            ['scheduler.user', 'scheduler.extension'].includes(permission.id)
          "
          class="q-my-sm q-pl-md"
        >
          <li
            v-for="(policy, index) of permissions.find(
              item => item.id === permission.id
            )?.policies || []"
            :key="index"
            class="q-mb-sm"
          >
            <div>Handler: <code v-text="policy?.handler"></code></div>
            <div>Cron: <code v-text="policy?.cron_expression"></code></div>
            <div>
              Timezone: <span v-text="policy?.timezone || 'UTC'"></span>
            </div>
            <template v-if="permission.id === 'scheduler.user'">
              <div
                v-if="editableSchedulerUserLimits"
                class="lnbits__permission-config q-my-sm"
              >
                <q-input
                  v-model.number="policy.max_jobs_per_user"
                  type="number"
                  dense
                  outlined
                  style="max-width: 240px"
                  :min="1"
                  :label="
                    $t('extension_permission_scheduler_max_jobs_per_user')
                  "
                ></q-input>
              </div>
              <div v-else>
                <span
                  v-text="
                    $t('extension_permission_scheduler_max_jobs_per_user')
                  "
                ></span
                >:
                <span v-text="policy?.max_jobs_per_user ?? 10"></span>
              </div>
            </template>
          </li>
        </ul>
        <p
          v-for="policy of permission.invoicePolicies"
          :key="policy.table + ':' + policy.walletField"
          class="text-caption q-mb-xs"
          v-text="publicInvoicePolicySentence(policy)"
        ></p>
        <ul v-if="permission.fieldGroups.length" class="q-my-sm q-pl-md">
          <li v-for="group of permission.fieldGroups" :key="group.table">
            <div class="row items-center q-gutter-xs">
              <span v-text="group.table"></span>
              <template v-if="group.sourceIdField">
                <q-badge
                  color="warning"
                  text-color="dark"
                  v-text="group.sourceIdField"
                ></q-badge>
                <span
                  class="text-caption text-grey"
                  v-text="
                    $t(
                      'extension_permission_ext_storage_read_public_source_required'
                    )
                  "
                ></span>
              </template>
            </div>
            <ul v-if="group.fields.length" class="q-pl-md">
              <li
                v-for="field of group.fields"
                :key="group.table + ':' + field"
                v-text="field"
              ></li>
            </ul>
          </li>
        </ul>
        <div v-if="permission.appendPolicies.length" class="q-mt-sm">
          <div
            class="text-caption text-grey"
            v-text="
              $t('extension_permission_ext_storage_append_public_sources')
            "
          ></div>
          <ul class="q-my-sm q-pl-md">
            <li
              v-for="policy of permission.appendPolicies"
              :key="
                policy.table +
                ':' +
                policy.sourceTable +
                ':' +
                policy.sourceIdField
              "
            >
              <span v-text="publicAppendPolicySentence(policy)"></span>
              <div
                v-if="editableAppendPublicLimits"
                class="lnbits__permission-config q-my-sm"
              >
                <q-input
                  v-model.number="policy.rawPolicy.max_rows_per_source"
                  type="number"
                  dense
                  outlined
                  style="max-width: 240px"
                  :min="1"
                  :max="maxRowsPerSourceLimit"
                  :label="
                    $t(
                      'extension_permission_ext_storage_append_public_max_rows_per_source'
                    )
                  "
                ></q-input>
              </div>
              <ul v-if="policy.allowedFields.length" class="q-pl-md">
                <li
                  v-for="field of policy.allowedFields"
                  :key="policy.table + ':' + field"
                  v-text="field"
                ></li>
              </ul>
            </li>
          </ul>
        </div>
        <div v-if="permission.websocketPublishPolicies.length" class="q-mt-sm">
          <div
            class="text-caption text-grey"
            v-text="$t('extension_permission_websocket_publish_limits')"
          ></div>
          <div
            v-for="(policy, index) of permission.websocketPublishPolicies"
            :key="'websocket-publish:' + index"
            class="q-mt-xs"
          >
            <span
              class="text-caption"
              v-text="websocketPublishPolicySentence(policy)"
            ></span>
            <div
              v-if="editableWebsocketPublishLimits"
              class="lnbits__permission-config q-my-sm"
            >
              <q-input
                v-model.number="policy.rawPolicy.max_messages_per_second"
                type="number"
                dense
                outlined
                style="max-width: 240px"
                :min="1"
                :max="maxMessagesPerSecondLimit"
                :label="
                  $t(
                    'extension_permission_websocket_publish_max_messages_per_second'
                  )
                "
              ></q-input>
            </div>
          </div>
        </div>
        <div
          v-if="
            permission.id === 'websocket.connect_internal' &&
            internalTargets.length
          "
          class="lnbits__permission-config q-my-sm"
        >
          <q-checkbox
            v-for="target in internalTargets"
            :key="target"
            class="q-mr-md"
            :model-value="permission.badges.some(badge => badge.key === target)"
            :label="target"
            @update:model-value="enabled => setInternalTarget(target, enabled)"
          ></q-checkbox>
        </div>
        <div v-if="permission.extensionAccess.length" class="q-mt-sm">
          <div
            class="text-caption text-grey"
            v-text="$t('extension_permission_extension_api_request_extensions')"
          ></div>
          <div
            v-for="target of permission.extensionAccess"
            :key="target.id"
            class="row items-center q-gutter-xs q-mt-xs"
          >
            <span class="text-caption" v-text="target.name"></span>
            <q-badge
              v-for="access of target.access"
              :key="target.id + access"
              color="grey-7"
              v-text="permissionAccessLabel(access)"
            ></q-badge>
          </div>
        </div>
        <div
          v-if="permission.id === 'http.request'"
          class="q-mt-sm"
          :class="{'lnbits__permission-config': editableHttpHosts}"
        >
          <q-checkbox
            v-if="editableHttpHosts || permission.allowAnyHttps"
            dense
            class="q-mb-sm"
            :disable="!editableHttpHosts"
            :model-value="permission.allowAnyHttps"
            :label="$t('extension_permission_http_allow_any')"
            @update:model-value="setAllowAnyHttps"
          ></q-checkbox>
          <div
            class="text-caption text-grey"
            v-text="
              $t(
                permission.allowAnyHttps
                  ? 'extension_permission_http_inactive_hosts'
                  : 'extension_permission_http_request_hosts'
              )
            "
          ></div>
          <ul
            class="q-my-sm q-pl-md"
            :class="{disabled: permission.allowAnyHttps}"
          >
            <li v-for="host of permission.httpHosts" :key="host">
              <span class="text-wrap" v-text="host"></span>
              <q-btn
                v-if="editableHttpHosts"
                flat
                round
                dense
                size="sm"
                color="negative"
                icon="close"
                :disable="permission.allowAnyHttps"
                :aria-label="
                  $t('extension_permission_http_remove_host', {host})
                "
                @click="removeHttpHost(host)"
              ></q-btn>
            </li>
          </ul>
          <q-btn
            v-if="editableHttpHosts"
            :disable="permission.allowAnyHttps"
            flat
            dense
            color="primary"
            icon="add"
            :label="$t('extension_permission_http_add_host')"
            @click="addHttpHost"
          ></q-btn>
        </div>
      </div>
    </q-expansion-item>
  </q-list>
</template>
