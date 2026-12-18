<template id="lnbits-admin-notifications">
  <q-card-section class="q-pa-none">
    <h6 class="q-my-none q-mb-sm">
      <span v-text="$t('notifications_configure')"></span>
      <q-btn
        round
        flat
        @click="hideInputsToggle()"
        :icon="hideInputToggle ? 'visibility_off' : 'visibility'"
      ></q-btn>
    </h6>

    <div class="row q-col-gutter-md">
      <div class="col-12 col-md-6">
        <h6
          class="q-my-none q-mb-sm"
          v-text="$t('notifications_nostr_config')"
        ></h6>
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notifications_enable_nostr')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notifications_enable_nostr_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section avatar>
            <q-toggle
              size="md"
              v-model="formData.lnbits_nostr_notifications_enabled"
              checked-icon="check"
              color="green"
              unchecked-icon="clear"
            />
          </q-item-section>
        </q-item>
        <q-item>
          <q-item-section>
            <q-item-label>Nostr message format</q-item-label>
            <q-item-label caption>
              Used for Nostr notifications and extension messages.
            </q-item-label>
          </q-item-section>
          <q-item-section>
            <q-select
              dense
              filled
              emit-value
              map-options
              aria-label="Nostr message format"
              v-model="formData.lnbits_nostr_notifications_protocol"
              :options="[
                {label: 'NIP-17', value: 'nip17'},
                {label: 'NIP-04', value: 'nip04'}
              ]"
            />
          </q-item-section>
        </q-item>
        <q-item>
          <q-item-section>
            <q-item-label>Extension DM relays</q-item-label>
            <q-item-label caption>
              Enter up to 10 public wss:// relay URLs for messages to npubs.
              Leave empty to disable extension DMs.
            </q-item-label>
          </q-item-section>
          <q-item-section>
            <q-select
              dense
              filled
              multiple
              use-input
              use-chips
              hide-dropdown-icon
              new-value-mode="add-unique"
              :max-values="10"
              aria-label="Extension DM relays"
              v-model="formData.lnbits_nostr_messaging_relays"
            />
          </q-item-section>
        </q-item>
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notifications_nostr_private_key')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notifications_nostr_private_key_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section>
            <q-input
              dense
              :type="showNostrPrivateKey ? 'text' : 'password'"
              autocomplete="off"
              filled
              v-model="formData.lnbits_nostr_notifications_private_key"
            >
              <template v-slot:append>
                <q-btn
                  dense
                  flat
                  round
                  :icon="showNostrPrivateKey ? 'visibility_off' : 'visibility'"
                  :aria-label="
                    showNostrPrivateKey
                      ? 'Hide Nostr private key'
                      : 'Show Nostr private key'
                  "
                  :aria-pressed="showNostrPrivateKey"
                  @click.stop="showNostrPrivateKey = !showNostrPrivateKey"
                />
              </template>
            </q-input>
          </q-item-section>
        </q-item>

        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notifications_nostr_identifiers')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notifications_nostr_identifiers_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section>
            <q-input
              dense
              filled
              v-model="nostrNotificationIdentifier"
              @keydown.enter="addNostrNotificationIdentifier"
            >
              <q-btn
                @click="addNostrNotificationIdentifier()"
                dense
                flat
                icon="add"
              ></q-btn>
            </q-input>
          </q-item-section>
        </q-item>
        <div>
          <q-chip
            v-for="identifier in formData.lnbits_nostr_notifications_identifiers"
            :key="identifier"
            removable
            @remove="removeNostrNotificationIdentifier(identifier)"
            color="primary"
            text-color="white"
            class="ellipsis"
            :label="identifier"
            ><q-tooltip
              v-if="identifier"
              anchor="top middle"
              self="bottom middle"
              ><span v-text="identifier"></span></q-tooltip
          ></q-chip>
        </div>
      </div>

      <div class="col-12 col-md-6">
        <h6
          class="q-my-none q-mb-sm"
          v-text="$t('notifications_telegram_config')"
        ></h6>
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notifications_enable_telegram')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notifications_enable_telegram_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section avatar>
            <q-toggle
              size="md"
              v-model="formData.lnbits_telegram_notifications_enabled"
              checked-icon="check"
              color="green"
              unchecked-icon="clear"
            />
          </q-item-section>
        </q-item>
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notifications_telegram_access_token')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notifications_telegram_access_token_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section>
            <q-input
              dense
              :type="hideInputToggle ? 'password' : 'text'"
              autocomplete="off"
              filled
              v-model="formData.lnbits_telegram_notifications_access_token"
            />
          </q-item-section>
        </q-item>
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label v-text="$t('notifications_chat_id')"></q-item-label>
            <q-item-label
              caption
              v-text="$t('notifications_chat_id_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section>
            <q-input
              dense
              filled
              v-model="formData.lnbits_telegram_notifications_chat_id"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-separator class="q-mb-lg q-mt-md"></q-separator>
      </div>
      <div class="col-12">
        <h6
          class="q-my-none q-mb-sm"
          v-text="$t('notifications_email_config')"
        ></h6>
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notifications_enable_email')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notifications_enable_email_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section avatar>
            <q-toggle
              size="md"
              v-model="formData.lnbits_email_notifications_enabled"
              checked-icon="check"
              color="green"
              unchecked-icon="clear"
            />
          </q-item-section>
        </q-item>

        <div v-if="formData.lnbits_email_notifications_enabled" class="row">
          <div class="col">
            <q-item tag="label" v-ripple>
              <q-item-section>
                <q-item-label
                  v-text="$t('notifications_send_email')"
                ></q-item-label>
                <q-item-label
                  caption
                  v-text="$t('notifications_send_email_desc')"
                ></q-item-label>
              </q-item-section>
              <q-item-section>
                <q-input
                  dense
                  type="email"
                  autocomplete="off"
                  filled
                  v-model="formData.lnbits_email_notifications_email"
                />
              </q-item-section>
            </q-item>
            <q-item tag="label" v-ripple>
              <q-item-section>
                <q-item-label
                  v-text="$t('notifications_send_email_username')"
                ></q-item-label>
                <q-item-label
                  caption
                  v-text="$t('notifications_send_email_username_desc')"
                ></q-item-label>
              </q-item-section>
              <q-item-section>
                <q-input
                  dense
                  type="text"
                  autocomplete="off"
                  filled
                  v-model="formData.lnbits_email_notifications_username"
                />
              </q-item-section>
            </q-item>
            <q-item tag="label" v-ripple>
              <q-item-section>
                <q-item-label
                  v-text="$t('notifications_send_email_password')"
                ></q-item-label>
                <q-item-label
                  caption
                  v-text="$t('notifications_send_email_password_desc')"
                ></q-item-label>
              </q-item-section>
              <q-item-section>
                <q-input
                  dense
                  :type="hideInputToggle ? 'password' : 'text'"
                  autocomplete="off"
                  filled
                  v-model="formData.lnbits_email_notifications_password"
                />
              </q-item-section>
            </q-item>
            <q-item>
              <q-btn
                @click="sendTestEmail()"
                :label="$t('notifications_send_test_email')"
                color="primary"
                class="q-mt-md"
              ></q-btn>
            </q-item>
          </div>

          <div class="col">
            <q-item tag="label" v-ripple>
              <q-item-section>
                <q-item-label
                  v-text="$t('notifications_send_to_emails')"
                ></q-item-label>
                <q-item-label
                  caption
                  v-text="$t('notifications_send_to_emails_desc')"
                ></q-item-label>
              </q-item-section>
              <q-item-section>
                <q-input
                  dense
                  filled
                  v-model="emailNotificationAddress"
                  @keydown.enter="addEmailNotificationAddress"
                >
                  <q-btn
                    @click="addEmailNotificationAddress()"
                    dense
                    flat
                    icon="add"
                  ></q-btn>
                </q-input>
                <div>
                  <q-chip
                    v-for="to_email in formData.lnbits_email_notifications_to_emails"
                    :key="to_email"
                    removable
                    @remove="removeEmailNotificationAddress(to_email)"
                    color="primary"
                    text-color="white"
                    ><span class="ellipsis" v-text="to_email"></span
                  ></q-chip>
                </div>
              </q-item-section>
            </q-item>
            <q-item tag="label" v-ripple>
              <q-item-section>
                <q-item-label
                  v-text="$t('notifications_send_email_server_port')"
                ></q-item-label>
                <q-item-label
                  caption
                  v-text="$t('notifications_send_email_server_port_desc')"
                ></q-item-label>
              </q-item-section>
              <q-item-section>
                <q-input
                  dense
                  type="number"
                  filled
                  v-model="formData.lnbits_email_notifications_port"
                />
              </q-item-section>
            </q-item>
            <q-item tag="label" v-ripple>
              <q-item-section>
                <q-item-label
                  v-text="$t('notifications_send_email_server')"
                ></q-item-label>
                <q-item-label
                  caption
                  v-text="$t('notifications_send_email_server_desc')"
                ></q-item-label>
              </q-item-section>
              <q-item-section>
                <q-input
                  dense
                  type="text"
                  filled
                  v-model="formData.lnbits_email_notifications_server"
                />
              </q-item-section>
            </q-item>
          </div>
        </div>
      </div>
    </div>
    <q-separator class="q-mb-lg q-mt-md"></q-separator>
    <h6 class="q-my-none q-mb-sm">
      <span v-text="$t('notifications')"></span>
    </h6>
    <div class="row q-col-gutter-md">
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_settings_update')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_settings_update_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section avatar>
            <q-toggle
              size="md"
              v-model="formData.lnbits_notification_settings_update"
              checked-icon="check"
              color="green"
              unchecked-icon="clear"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_credit_debit')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_credit_debit_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section avatar>
            <q-toggle
              size="md"
              v-model="formData.lnbits_notification_credit_debit"
              checked-icon="check"
              color="green"
              unchecked-icon="clear"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_server_start_stop')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_server_start_stop_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section avatar>
            <q-toggle
              size="md"
              v-model="formData.lnbits_notification_server_start_stop"
              checked-icon="check"
              color="green"
              unchecked-icon="clear"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_balance_delta_changed')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_balance_delta_changed_desc')"
            ></q-item-label>
          </q-item-section>

          <q-item-section avatar>
            <q-input
              dense
              class="flow-right"
              type="number"
              min="0"
              filled
              v-model="formData.notification_balance_delta_threshold_sats"
              :suffix="$t('sats')"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_watchdog_limit')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_watchdog_limit_desc')"
            ></q-item-label>
          </q-item-section>
          <q-item-section avatar>
            <q-toggle
              size="md"
              v-model="formData.lnbits_notification_watchdog"
              checked-icon="check"
              color="green"
              unchecked-icon="clear"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_server_status')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_server_status_desc')"
            ></q-item-label>
          </q-item-section>

          <q-item-section avatar>
            <q-input
              dense
              class="flow-right"
              type="number"
              min="0"
              filled
              v-model="formData.lnbits_notification_server_status_hours"
              :suffix="$t('hours')"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_incoming_payment')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_incoming_payment_desc')"
            ></q-item-label>
          </q-item-section>

          <q-item-section avatar>
            <q-input
              dense
              class="flow-right"
              type="number"
              min="0"
              filled
              v-model="
                formData.lnbits_notification_incoming_payment_amount_sats
              "
              :suffix="$t('sats')"
            />
          </q-item-section>
        </q-item>
      </div>
      <div class="col-12">
        <q-item tag="label" v-ripple>
          <q-item-section>
            <q-item-label
              v-text="$t('notification_outgoing_payment')"
            ></q-item-label>
            <q-item-label
              caption
              v-text="$t('notification_outgoing_payment_desc')"
            ></q-item-label>
          </q-item-section>

          <q-item-section avatar>
            <q-input
              dense
              class="flow-right"
              type="number"
              min="0"
              filled
              v-model="
                formData.lnbits_notification_outgoing_payment_amount_sats
              "
              :suffix="$t('sats')"
            />
          </q-item-section>
        </q-item>
      </div>
    </div>
  </q-card-section>
</template>
